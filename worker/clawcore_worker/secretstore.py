"""OS-backed secret storage for the model API key.

Windows: Credential Manager (generic credential, this user, this machine), via
advapi32 so no extra dependency is needed. Other platforms: not available yet;
callers fall back to the ANTHROPIC_API_KEY environment variable or an
`ant auth login` profile.

Secrets never go to config files, logs, or command-line arguments.
"""

from __future__ import annotations

import os
import sys

ANTHROPIC_KEY = "ClawCore:anthropic_api_key"
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


class SecretStoreError(Exception):
    pass


def available() -> bool:
    # shortcut: Windows Credential Manager only; add macOS Keychain / Secret Service
    # when the UI is run on those platforms.
    return sys.platform == "win32"


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes as wt

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wt.DWORD),
            ("Type", wt.DWORD),
            ("TargetName", wt.LPWSTR),
            ("Comment", wt.LPWSTR),
            ("LastWritten", wt.FILETIME),
            ("CredentialBlobSize", wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wt.DWORD),
            ("AttributeCount", wt.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wt.LPWSTR),
            ("UserName", wt.LPWSTR),
        ]

    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _adv.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL), wt.DWORD]
    _adv.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
    _adv.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
    _adv.CredFree.argtypes = [ctypes.c_void_p]


def _fail(action: str) -> SecretStoreError:
    # only the Windows error code, never the secret
    return SecretStoreError(f"Credential Manager could not {action} (error {ctypes.get_last_error()})")


def get(name: str = ANTHROPIC_KEY) -> str | None:
    if not available():
        return None
    p = ctypes.POINTER(_CREDENTIAL)()
    if not _adv.CredReadW(name, _CRED_TYPE_GENERIC, 0, ctypes.byref(p)):
        if ctypes.get_last_error() == _ERROR_NOT_FOUND:
            return None
        raise _fail("read the key")
    try:
        c = p.contents
        return bytes(c.CredentialBlob[: c.CredentialBlobSize]).decode("utf-8")
    finally:
        _adv.CredFree(p)


def put(value: str, name: str = ANTHROPIC_KEY) -> None:
    if not available():
        raise SecretStoreError(
            "no secure store on this platform; use the ANTHROPIC_API_KEY environment variable"
        )
    blob = value.encode("utf-8")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    c = _CREDENTIAL(
        Type=_CRED_TYPE_GENERIC,
        TargetName=name,
        Comment="ClawCore model API key",
        CredentialBlobSize=len(blob),
        CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)),
        Persist=_CRED_PERSIST_LOCAL_MACHINE,
        UserName="clawcore",
    )
    if not _adv.CredWriteW(ctypes.byref(c), 0):
        raise _fail("save the key")


def delete(name: str = ANTHROPIC_KEY) -> bool:
    """True if a key was removed, False if none was stored."""
    if not available():
        return False
    if _adv.CredDeleteW(name, _CRED_TYPE_GENERIC, 0):
        return True
    if ctypes.get_last_error() == _ERROR_NOT_FOUND:
        return False
    raise _fail("remove the key")


def anthropic_key() -> tuple[str | None, str]:
    """(key, source). The environment wins so CI and power users keep control;
    then the OS store. (None, "profile") lets the SDK use `ant auth login`."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"], "environment"
    try:
        key = get()
    except SecretStoreError:
        key = None
    return (key, "credential_store") if key else (None, "profile")


def key_name(profile: str) -> str:
    if profile == "anthropic":
        return ANTHROPIC_KEY
    if not profile or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for ch in profile):
        raise ValueError("invalid provider profile")
    return f"ClawCore:{profile}:api_key"


def provider_key(profile: str) -> tuple[str | None, str]:
    env_name = "ANTHROPIC_API_KEY" if profile == "anthropic" else "CLAWCORE_API_KEY"
    if os.environ.get(env_name):
        return os.environ[env_name], "environment"
    try:
        value = get(key_name(profile))
    except SecretStoreError:
        value = None
    if value:
        return value, "credential_store"
    if profile == "anthropic":
        return anthropic_key()
    return None, "missing"


def looks_like_key(value: str, profile: str = "anthropic") -> str | None:
    """Validate only whitespace; key formats vary by provider."""
    v = value.strip()
    if not v:
        return "Paste your API key."
    if any(ch.isspace() for ch in v):
        return "The key must not contain spaces or line breaks."
    if profile == "anthropic" and (not v.startswith("sk-ant-") or len(v) < 24):
        return 'Anthropic keys usually start with "sk-ant-". Check that you copied the full key.'
    return None
