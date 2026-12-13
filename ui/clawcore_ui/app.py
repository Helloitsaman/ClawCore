"""ClawCore desktop control panel (Tkinter, stdlib only)."""

from __future__ import annotations

import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import core
from . import pixel as px
from .core import STEP_TITLES, WizardState, secretstore

EFFORTS = ["low", "medium", "high", "xhigh", "max"]
STATE_WORDS = {
    "Up": "Running",
    "Starting": "Starting…",
    "Backoff": "Restarting…",
    "Failed": "Stopped after repeated crashes",
    "Stopped": "Stopped",
}
LINK_WORDS = {
    "connected": "Connected",
    "disconnected": "Disconnected (reconnecting)",
    "pairing_required": "Not linked",
    "logged_out": "Logged out by WhatsApp",
    "replaced": "Taken over by another client",
    "simulator": "Simulator (no WhatsApp)",
    "starting": "Connecting…",
}


def reduced_motion() -> bool:
    if os.environ.get("CLAWCORE_REDUCED_MOTION") == "1":
        return True
    if sys.platform == "win32":
        import ctypes

        on = ctypes.c_int(1)
        # SPI_GETCLIENTAREAANIMATION: Windows "Show animations" setting
        if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0):
            return not on.value
    return False


class Services:
    """Everything with side effects, so tests can swap in fakes."""

    prerequisites = staticmethod(core.prerequisites)
    run_cli = staticmethod(core.run_cli)
    save_config = staticmethod(core.save_config)
    load_config = staticmethod(core.load_config)
    list_tools = staticmethod(core.list_tools)
    check_key = staticmethod(core.check_key)
    key_status = staticmethod(core.key_status)
    discover_models = staticmethod(core.discover_models)
    store = secretstore
    pairing = core.Pairing
    config = core.CONFIG

    def ask(self, title: str, text: str) -> bool:
        return messagebox.askyesno(title, text)

    def info(self, title: str, text: str) -> None:
        messagebox.showinfo(title, text)


class ScrollFrame(ttk.Frame):
    """Vertical scrolling so every screen stays usable in a small window."""

    def __init__(self, parent):
        super().__init__(parent, style="Body.TFrame")
        self.canvas = tk.Canvas(self, bg=px.NAVY, highlightthickness=0)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas, style="Body.TFrame", padding=(20, 14))
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(win, width=e.width))
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")


class App(tk.Tk):
    SCREENS = [
        ("home", "Home"),
        ("setup", "Setup"),
        ("simulator", "Simulator"),
        ("whatsapp", "WhatsApp"),
        ("provider", "Provider"),
        ("tools", "Tools"),
        ("activity", "Activity"),
        ("settings", "Settings"),
    ]

    def __init__(
        self, services: Services | None = None, daemon: core.Daemon | None = None, state_path: Path | None = None
    ):
        super().__init__()
        self.svc = services or Services()
        self.daemon = daemon or core.Daemon(self.svc.config)
        self.state_path = state_path
        self.wiz = WizardState.load(state_path)
        self.motion = not reduced_motion()
        self.ui_q: queue.Queue = queue.Queue()
        self.activity: collections.deque = collections.deque(maxlen=500)
        self.transcript: list[tuple[str, str, str]] = []  # (chat, who, text): memory only
        self.pairing: core.Pairing | None = None
        self.pair_view: dict = {}
        self.screen = ""
        self.refreshers: list = []
        self.title("ClawCore")
        self.geometry("980x680")
        self.minsize(720, 500)
        self.configure(bg=px.NAVY)
        self._style()
        self._layout()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind_all("<MouseWheel>", self._wheel)
        self.show("home" if self.wiz.completed else "setup")
        self.jobs: set[str] = set()
        self.later(150, self.poll)

    def later(self, ms: int, fn) -> None:
        """`after` that is cancelled when the window closes."""

        def run():
            self.jobs.discard(job)
            fn()

        job = self.after(ms, run)
        self.jobs.add(job)

    def destroy(self) -> None:
        for j in list(self.jobs):
            self.after_cancel(j)
        super().destroy()

    # ------------------------------------------------------------ chrome

    def _style(self) -> None:
        s = ttk.Style(self)
        s.theme_use("clam")
        base = ("Segoe UI", 10)
        self.option_add("*Font", base)
        s.configure(".", background=px.NAVY, foreground=px.TEXT, fieldbackground=px.SURFACE2, font=base)
        s.configure("Body.TFrame", background=px.NAVY)
        s.configure("Card.TFrame", background=px.SURFACE, relief="solid", bordercolor=px.BORDER, borderwidth=1)
        s.configure("CardIn.TFrame", background=px.SURFACE)
        s.configure("Side.TFrame", background=px.SURFACE)
        s.configure("TLabel", background=px.NAVY, foreground=px.TEXT)
        s.configure("Card.TLabel", background=px.SURFACE, foreground=px.TEXT)
        s.configure("Muted.TLabel", background=px.NAVY, foreground=px.MUTED)
        s.configure("CardMuted.TLabel", background=px.SURFACE, foreground=px.MUTED)
        s.configure("H.TLabel", background=px.NAVY, foreground=px.TEXT, font=("Segoe UI Semibold", 13))
        s.configure("CardH.TLabel", background=px.SURFACE, foreground=px.TEXT, font=("Segoe UI Semibold", 11))
        s.configure("Ok.TLabel", background=px.SURFACE, foreground=px.CYAN, font=("Segoe UI Semibold", 10))
        s.configure("Bad.TLabel", background=px.SURFACE, foreground=px.PINK, font=("Segoe UI Semibold", 10))
        s.configure("Error.TLabel", background=px.NAVY, foreground=px.PINK)
        s.configure("Good.TLabel", background=px.NAVY, foreground=px.CYAN)
        common = dict(focusthickness=2, focuscolor=px.YELLOW, padding=(12, 6), borderwidth=1)
        s.configure("TButton", background=px.SURFACE2, foreground=px.TEXT, bordercolor=px.BORDER, **common)
        s.map(
            "TButton",
            background=[("disabled", px.SURFACE), ("active", px.BORDER)],
            foreground=[("disabled", "#6b7aa6")],
        )
        s.configure("Primary.TButton", background=px.YELLOW, foreground=px.DARK_TEXT, bordercolor=px.ORANGE, **common)
        s.map("Primary.TButton", background=[("disabled", "#6b6340"), ("active", "#ffe27a")])
        s.configure("Danger.TButton", background="#4a1830", foreground=px.TEXT, bordercolor=px.PINK, **common)
        s.map("Danger.TButton", background=[("active", "#6a2040")])
        s.configure(
            "Nav.TButton", background=px.SURFACE, foreground=px.MUTED, anchor="w", bordercolor=px.SURFACE, **common
        )
        s.map("Nav.TButton", background=[("active", px.SURFACE2)], foreground=[("active", px.TEXT)])
        s.configure(
            "NavOn.TButton", background=px.SURFACE2, foreground=px.YELLOW, anchor="w", bordercolor=px.CYAN, **common
        )
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            s.configure(w, fieldbackground=px.SURFACE2, foreground=px.TEXT, insertcolor=px.TEXT, bordercolor=px.BORDER)
            s.map(w, bordercolor=[("focus", px.YELLOW)], lightcolor=[("focus", px.YELLOW)])
        for w in ("TCheckbutton", "TRadiobutton"):
            s.configure(w, background=px.NAVY, foreground=px.TEXT, indicatorcolor=px.SURFACE2, focuscolor=px.YELLOW)
            s.map(w, indicatorcolor=[("selected", px.CYAN)], background=[("active", px.NAVY)])
            s.configure("Card." + w, background=px.SURFACE)
            s.map("Card." + w, indicatorcolor=[("selected", px.CYAN)], background=[("active", px.SURFACE)])

    def _layout(self) -> None:
        side = ttk.Frame(self, style="Side.TFrame", padding=(10, 12))
        side.pack(side="left", fill="y")
        logo = tk.Canvas(side, width=150, height=34, bg=px.SURFACE, highlightthickness=0)
        px.draw_text(logo, 4, 6, "CLAWCORE", px=2)
        logo.pack(pady=(0, 12))
        self.nav = {}
        for key, label in self.SCREENS:
            b = ttk.Button(side, text=label, style="Nav.TButton", command=lambda k=key: self.show(k))
            b.pack(fill="x", pady=2)
            self.nav[key] = b
        self.side_status = ttk.Label(side, text="", style="CardMuted.TLabel", wraplength=140, justify="left")
        self.side_status.pack(side="bottom", fill="x", pady=8)
        self.body = ttk.Frame(self, style="Body.TFrame")
        self.body.pack(side="left", fill="both", expand=True)

    def show(self, key: str) -> None:
        for k, b in self.nav.items():
            b.configure(style="NavOn.TButton" if k == key else "Nav.TButton")
        for w in self.body.winfo_children():
            w.destroy()
        self.refreshers = []
        self.screen = key
        sf = ScrollFrame(self.body)
        sf.pack(fill="both", expand=True)
        self.scroller = sf
        getattr(self, f"screen_{key}")(sf.inner)
        self.refresh()

    def _wheel(self, e) -> None:
        # text boxes scroll themselves; everything else scrolls the screen
        if not isinstance(e.widget, tk.Text | tk.Listbox) and str(e.widget).startswith(str(self.scroller)):
            self.scroller.canvas.yview_scroll(int(-e.delta / 120), "units")

    def heading(self, parent, title: str, subtitle: str = "") -> None:
        c = tk.Canvas(parent, height=28, bg=px.NAVY, highlightthickness=0)
        px.draw_text(c, 0, 4, title, px=3)
        c.configure(width=px.text_width(title, 3) + 6)
        c.pack(anchor="w")
        if subtitle:
            ttk.Label(parent, text=subtitle, style="Muted.TLabel", wraplength=640, justify="left").pack(
                anchor="w", pady=(4, 10)
            )

    def card(self, parent, title: str = "") -> ttk.Frame:
        f = ttk.Frame(parent, style="Card.TFrame", padding=12)
        f.pack(fill="x", pady=6)
        if title:
            ttk.Label(f, text=title, style="CardH.TLabel").pack(anchor="w", pady=(0, 6))
        return f

    def msg(self, parent, text: str = "", style: str = "Muted.TLabel") -> ttk.Label:
        lab = ttk.Label(parent, text=text, style=style, wraplength=620, justify="left")
        lab.pack(anchor="w", pady=2)
        return lab

    def bg(self, fn, done) -> None:
        """Run blocking work off the Tk thread; `done(result)` runs on it."""

        def work():
            try:
                r = fn()
            except Exception as e:  # surfaced to the user, never silently dropped
                r = e
            self.ui_q.put((done, r))

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ event loop

    def poll(self) -> None:
        try:
            while True:
                done, r = self.ui_q.get_nowait()
                try:
                    done(r)
                except tk.TclError:
                    pass  # the screen that asked was closed before the result arrived
        except queue.Empty:
            pass
        changed = False
        try:
            while True:
                kind, p = self.daemon.events.get_nowait()
                changed = True
                if kind == "sim.outbound":
                    self.add_line(p.get("chat_id", ""), "bot", p.get("text", ""))
                elif kind == "log":
                    if p.get("level") in ("warn", "error") or p.get("event") in core.EXPLAIN:
                        self.activity.append((time.strftime("%H:%M:%S"), p.get("level", "info"), core.explain(p)))
                elif kind == "control.error":
                    self.activity.append((time.strftime("%H:%M:%S"), "warn", p.get("message", "")))
                elif kind == "exit":
                    code = p.get("code")
                    self.activity.append((time.strftime("%H:%M:%S"), "info", f"ClawCore stopped (exit code {code})."))
        except queue.Empty:
            pass
        self.poll_pairing()
        if changed:
            self.refresh()
        self.later(150, self.poll)

    def refresh(self) -> None:
        running = self.daemon.running
        st = self.daemon.status
        kids = st.get("children", {})
        up = running and all(kids.get(k, {}).get("state") == "Up" for k in ("bridge", "worker"))
        self.side_status.configure(
            text=("● Running" if up else "● Starting…" if running else "○ Stopped")
            + (f"\n{self.daemon.last_error}" if self.daemon.last_error else "")
        )
        for f in self.refreshers:
            f()

    def on_close(self) -> None:
        if self.daemon.running and not self.svc.ask(
            "Close ClawCore?", "ClawCore is running from this window and will stop when it closes. Stop it and close?"
        ):
            return
        if self.pairing:
            self.pairing.cancel()
        if self.daemon.running:
            self.daemon.stop()
        self.destroy()

    # ------------------------------------------------------------ home

    def screen_home(self, root) -> None:
        hero = tk.Canvas(root, height=190, bg=px.NAVY, highlightthickness=1, highlightbackground=px.BORDER)
        hero.pack(fill="x")
        hero.bind("<Configure>", lambda e: self.draw_hero(hero))
        self.hero = hero
        self.twinkle(hero)
        row = ttk.Frame(root, style="Body.TFrame")
        row.pack(fill="x", pady=(10, 4))
        self.btn_start = ttk.Button(row, text="Start", style="Primary.TButton", command=self.start)
        self.btn_stop = ttk.Button(row, text="Stop", command=self.stop)
        self.btn_restart = ttk.Button(row, text="Restart", command=self.restart)
        logs = ttk.Button(row, text="Open logs", command=self.open_logs)
        for b in (self.btn_start, self.btn_stop, self.btn_restart, logs):
            b.pack(side="left", padx=(0, 8))
        self.home_note = self.msg(root)
        grid = ttk.Frame(root, style="Body.TFrame")
        grid.pack(fill="x")
        cards = {}
        for i, (k, label) in enumerate(
            [("gateway", "Gateway"), ("bridge", "Messaging bridge"), ("worker", "Assistant worker")]
        ):
            f = ttk.Frame(grid, style="Card.TFrame", padding=10)
            f.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 6, 0))
            grid.columnconfigure(i, weight=1)
            ttk.Label(f, text=label, style="CardH.TLabel").pack(anchor="w")
            cards[k] = (ttk.Label(f, style="Ok.TLabel"), ttk.Label(f, style="CardMuted.TLabel"))
            for w in cards[k]:
                w.pack(anchor="w")
        info = self.card(root, "Configuration")
        cfg_lab = ttk.Label(info, style="Card.TLabel", justify="left", wraplength=620)
        cfg_lab.pack(anchor="w")
        err = self.msg(root, style="Error.TLabel")

        def refresh():
            running, st = self.daemon.running, self.daemon.status
            kids = st.get("children", {})
            self.btn_start.state(["disabled"] if running else ["!disabled"])
            self.btn_stop.state(["!disabled"] if running else ["disabled"])
            self.btn_restart.state(["!disabled"] if running else ["disabled"])
            g = "Running" if running and st else "Starting…" if running else "Stopped"
            cards["gateway"][0].configure(text=g, style="Ok.TLabel" if running else "Bad.TLabel")
            cards["gateway"][1].configure(
                text=f"Replies in progress: {st.get('active_turns', 0)} · chats seen: {st.get('chats', 0)}"
                if running
                else "Not running"
            )
            for k in ("bridge", "worker"):
                c = kids.get(k, {})
                state = c.get("state", "Stopped") if running else "Stopped"
                cards[k][0].configure(
                    text=STATE_WORDS.get(state, state), style="Ok.TLabel" if state == "Up" else "Bad.TLabel"
                )
                cards[k][1].configure(text=f"restarts: {c.get('restarts', 0)}")
            cfg = self.svc.load_config()
            w, b = cfg.get("worker", {}), cfg.get("bridge", {})
            link = st.get("link", {})
            if not cfg:
                cfg_lab.configure(text="No configuration yet. Open Setup to create one.")
            else:
                route = (
                    "Test provider (no AI)"
                    if w.get("provider") == "fake"
                    else f"{w.get('api_profile', w.get('provider', 'AI'))} · fast: {w.get('fast_model')} "
                    f"({w.get('fast_effort', 'low')}) · heavy: {w.get('heavy_model')} "
                    f"({w.get('heavy_effort', 'medium')})"
                )
                cfg_lab.configure(
                    text=f"Mode: {'Simulator' if b.get('adapter') == 'sim' else 'WhatsApp'}"
                    + (
                        f" · {LINK_WORDS.get(link.get('state'), link.get('state'))}"
                        if running and link and b.get("adapter") != "sim"
                        else ""
                    )
                    + f"\nProvider: {route}\nAllowed chats: {len(cfg.get('gateway', {}).get('allowed_chats', []))}"
                )
            self.home_note.configure(
                text="" if self.wiz.completed else "Setup is not finished. Open Setup to continue where you left off."
            )
            err.configure(text=f"Last problem: {self.daemon.last_error}" if self.daemon.last_error else "")
            self.draw_hero(self.hero)

        self.refreshers.append(refresh)

    def all_ready(self) -> bool:
        kids = self.daemon.status.get("children", {})
        return (
            self.wiz.completed
            and self.daemon.running
            and all(kids.get(k, {}).get("state") == "Up" for k in ("bridge", "worker"))
        )

    def draw_hero(self, c) -> None:
        if not c.winfo_exists():
            return
        c.delete("all")
        w, h = max(c.winfo_width(), 400), 190
        px.starfield(c, w, h, n=w // 14)
        px.skyline(c, w, h)
        ready = self.all_ready()
        title = "ALL SYSTEMS READY" if ready else "READY TO START" if self.wiz.completed else "SETUP NEEDED"
        size = 4 if w > 640 else 3
        px.draw_text(c, (w - px.text_width(title, size)) // 2, 22, title, px=size)
        if ready:
            px.trophy(c, w // 2 - 28, 86, px=4)

    def twinkle(self, c) -> None:
        if not self.motion or not c.winfo_exists():
            return
        stars = c.find_withtag("star")
        for i in stars[:: max(1, len(stars) // 6)]:
            c.itemconfigure(i, fill=[px.CYAN, px.TEXT, px.PINK, px.YELLOW][int(time.time() * 3 + i) % 4])
        self.later(700, lambda: self.twinkle(c))

    def start(self) -> None:
        if not self.svc.config.exists():
            self.svc.info("No configuration", "Finish Setup first: it writes the configuration ClawCore needs.")
            return
        if self.pairing:
            self.svc.info("Pairing in progress", "Finish or cancel WhatsApp linking first.")
            return
        self.daemon.start()
        self.refresh()

    def stop(self) -> bool:
        busy = self.daemon.status.get("active_turns", 0)
        if busy and not self.svc.ask(
            "Stop ClawCore?", f"{busy} reply is in progress and will be cancelled. Stop anyway?"
        ):
            return False
        self.bg(self.daemon.stop, lambda r: self.refresh())
        return True

    def restart(self) -> None:
        link = self.daemon.status.get("link", {})
        if link.get("state") == "connected" and not self.svc.ask(
            "Restart ClawCore?", "WhatsApp will reconnect. Messages sent during the restart arrive afterwards. Restart?"
        ):
            return
        busy = self.daemon.status.get("active_turns", 0)
        if busy and not self.svc.ask("Restart ClawCore?", f"{busy} reply in progress will be cancelled. Restart?"):
            return

        def work():
            self.daemon.stop()
            self.daemon.start()

        self.bg(work, lambda r: self.refresh())

    def open_logs(self) -> None:
        self.daemon.log_path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(self.daemon.log_path.parent)  # noqa: S606 (opens a folder in Explorer)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(self.daemon.log_path.parent)])

    # ------------------------------------------------------------ setup wizard

    def save_wiz(self) -> None:
        self.wiz.save(self.state_path)

    def screen_setup(self, root) -> None:
        self.heading(root, "SETUP", "A few steps. You can close this window at any time and continue later.")
        steps = self.wiz.steps()
        if self.wiz.step not in steps:
            self.wiz.step = steps[0]
        bar = ttk.Frame(root, style="Body.TFrame")
        bar.pack(fill="x", pady=(0, 8))
        for i, s in enumerate(steps):
            cur = s == self.wiz.step
            lab = ttk.Label(bar, text=f"{i + 1}. {STEP_TITLES[s]}", style="Good.TLabel" if cur else "Muted.TLabel")
            if cur:
                lab.configure(font=("Segoe UI Semibold", 10))
            lab.pack(side="left", padx=(0, 14))
        body = ttk.Frame(root, style="Body.TFrame")
        body.pack(fill="x")
        getattr(self, f"step_{self.wiz.step}")(body)
        nav = ttk.Frame(root, style="Body.TFrame")
        nav.pack(fill="x", pady=(14, 0))
        self.wiz_err = ttk.Label(nav, text="", style="Error.TLabel", wraplength=600)
        if self.wiz.step != steps[0]:
            ttk.Button(nav, text="Back", command=lambda: self.wiz_move(-1)).pack(side="left")
        if self.wiz.step != steps[-1]:
            ttk.Button(nav, text="Next", style="Primary.TButton", command=lambda: self.wiz_move(1)).pack(side="right")
        self.wiz_err.pack(side="left", padx=12)

    def wiz_move(self, delta: int) -> None:
        if delta > 0 and (why := self.wiz.blocker()):
            self.wiz_err.configure(text=why)
            return
        self.wiz.move(delta)
        self.save_wiz()
        self.show("setup")

    def step_welcome(self, root) -> None:
        c = self.card(root, "What runs where")
        for t in [
            "Everything runs on this computer: a gateway, a messaging bridge, and an assistant worker. "
            "They talk to each other privately; nothing listens on the network.",
            "Simulator mode needs no account, no key and no internet: try ClawCore safely first.",
            "WhatsApp mode connects to WhatsApp and sends your messages to the AI provider (Anthropic) "
            "over the internet.",
        ]:
            ttk.Label(c, text="• " + t, style="Card.TLabel", wraplength=620, justify="left").pack(anchor="w", pady=1)
        pc = self.card(root, "Prerequisites")
        table = ttk.Frame(pc, style="CardIn.TFrame")
        table.pack(fill="x")
        out = ttk.Label(pc, text="", style="CardMuted.TLabel", wraplength=620, justify="left")

        def fill(items):
            for w in table.winfo_children():
                w.destroy()
            if isinstance(items, Exception):
                out.configure(text=f"Could not check: {items}")
                return
            for r, p in enumerate(items):
                ttk.Label(table, text="✓" if p.ok else "✗", style="Ok.TLabel" if p.ok else "Bad.TLabel").grid(
                    row=r, column=0, sticky="w", padx=(0, 8)
                )
                ttk.Label(table, text=p.name, style="Card.TLabel").grid(row=r, column=1, sticky="w")
                ttk.Label(
                    table,
                    text=(p.detail if p.ok else f"{p.fix}  (needed for {p.needed_for})"),
                    style="CardMuted.TLabel",
                    wraplength=420,
                ).grid(row=r, column=2, sticky="w", padx=8)

        self.bg(self.svc.prerequisites, fill)
        row = ttk.Frame(pc, style="CardIn.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Check again", command=lambda: self.bg(self.svc.prerequisites, fill)).pack(side="left")
        ttk.Button(row, text="Build ClawCore", command=lambda: self.build(out, fill)).pack(side="left", padx=8)
        out.pack(anchor="w", pady=4)

    def build(self, out, then) -> None:
        if not self.svc.ask(
            "Build ClawCore?", "This compiles the gateway (Rust) and bridge (Go). It can take a few minutes. Continue?"
        ):
            return
        out.configure(text="Building… (this can take a few minutes)")

        def work():
            r = subprocess.run(
                [sys.executable, str(core.ROOT / "scripts" / "dev.py"), "build"],
                capture_output=True,
                text=True,
                creationflags=core.NO_WINDOW,
            )
            tail = (r.stdout + r.stderr).strip().splitlines()[-6:]
            return r.returncode, "\n".join(tail)

        def done(r):
            if isinstance(r, Exception):
                out.configure(text=f"Build could not start: {r}")
                return
            out.configure(text="Build finished." if r[0] == 0 else f"Build failed:\n{r[1]}")
            self.bg(self.svc.prerequisites, then)

        self.bg(work, done)

    def step_mode(self, root) -> None:
        var = tk.StringVar(value=self.wiz.mode)

        def pick():
            self.wiz.set_mode(var.get())
            self.save_wiz()

        for value, title, text in [
            (
                "simulator",
                "Simulator",
                "Chat with a test assistant in this window. No WhatsApp account, API key or internet.",
            ),
            (
                "whatsapp",
                "WhatsApp + AI",
                "Link a WhatsApp account and choose an AI provider. Needs a provider API key and a phone to scan a QR code.",
            ),
        ]:
            c = self.card(root)
            ttk.Radiobutton(c, text=title, value=value, variable=var, command=pick, style="Card.TRadiobutton").pack(
                anchor="w"
            )
            ttk.Label(c, text=text, style="CardMuted.TLabel", wraplength=600).pack(anchor="w", padx=24)

    def step_provider(self, root) -> None:
        c = self.card(root, "AI provider")
        ttk.Label(
            c,
            text="After setup, open the Provider screen to choose Anthropic, OpenAI, OpenRouter, Gemini, "
            "Groq, DeepSeek, or a custom OpenAI-compatible API. ClawCore can fetch the models available "
            "to that key. The provider and endpoint must be selected because an API key alone does not "
            "identify its service.",
            style="CardMuted.TLabel",
            wraplength=620,
        ).pack(anchor="w")
        ttk.Label(
            c,
            text="You can finish setup in Simulator mode without a key, then configure your provider later.",
            style="Card.TLabel",
            wraplength=620,
        ).pack(anchor="w", pady=(8, 0))

    def model_fields(self, parent, cfg: dict | None = None) -> list[tk.StringVar]:
        w = (cfg or {}).get("worker", {})
        out = []
        self.model_widgets = []
        for key, label, default in [
            ("fast_model", "Model for quick replies", self.wiz.fast_model),
            ("heavy_model", "Model for long or complex messages", self.wiz.heavy_model),
        ]:
            ttk.Label(parent, text=label, style="Card.TLabel").pack(anchor="w", pady=(6, 0))
            v = tk.StringVar(value=w.get(key, default))
            widget = ttk.Combobox(parent, textvariable=v, width=48, state="normal")
            widget.pack(anchor="w")
            self.model_widgets.append(widget)
            out.append(v)
        return out

    def key_panel(self, root, profile_var, endpoint_var) -> None:
        c = self.card(root, "Provider API key")
        status = ttk.Label(c, text="", style="Card.TLabel", wraplength=620)
        status.pack(anchor="w")
        ttk.Label(c, text="Paste a new key (hidden while typing)", style="Card.TLabel").pack(anchor="w", pady=(8, 0))
        key = tk.StringVar()
        entry = ttk.Entry(c, textvariable=key, show="•", width=48)
        entry.pack(anchor="w")
        self.key_entry = entry
        consent = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            c,
            text="Allow ClawCore to contact this provider and list models",
            variable=consent,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=4)
        result = ttk.Label(c, text="", style="CardMuted.TLabel", wraplength=620)
        row = ttk.Frame(c, style="CardIn.TFrame")
        row.pack(fill="x")

        def selected_profile():
            return core.API_PRESETS[profile_var.get()][1]

        def show_status(*_args):
            status.configure(text=self.svc.key_status(selected_profile()))

        profile_var.trace_add("write", show_status)

        def check():
            if not consent.get():
                result.configure(text="Allow the provider check above first.", style="Bad.TLabel")
                return
            profile = selected_profile()
            candidate = key.get().strip()
            if not candidate:
                try:
                    candidate, _ = secretstore.provider_key(profile)
                except (secretstore.SecretStoreError, ValueError):
                    candidate = None
            if not candidate:
                result.configure(text="Enter and save an API key first.", style="Bad.TLabel")
                return
            result.configure(text="Fetching models…", style="CardMuted.TLabel")
            self.bg(
                lambda: self.svc.discover_models(profile, endpoint_var.get().strip(), candidate),
                lambda r: self._models_discovered(result, r, profile, endpoint_var.get().strip().rstrip("/")),
            )

        def save():
            candidate = key.get().strip()
            profile = selected_profile()
            if p := self.svc.store.looks_like_key(candidate, profile):
                result.configure(text=p, style="Bad.TLabel")
                return
            try:
                self.svc.store.put(candidate, secretstore.key_name(profile))
            except (self.svc.store.SecretStoreError, ValueError) as e:
                result.configure(text=str(e), style="Bad.TLabel")
                return
            key.set("")
            result.configure(text="Key saved securely. Select Fetch models to check it.", style="Ok.TLabel")
            show_status()

        def remove():
            profile = selected_profile()
            if not self.svc.ask(
                "Remove key?", f"Remove the stored {profile_var.get()} key from Windows Credential Manager?"
            ):
                return
            try:
                gone = self.svc.store.delete(secretstore.key_name(profile))
            except (self.svc.store.SecretStoreError, ValueError) as e:
                result.configure(text=str(e), style="Bad.TLabel")
                return
            result.configure(text="Removed." if gone else "No key was stored.", style="CardMuted.TLabel")
            show_status()

        ttk.Button(row, text="Fetch models", command=check).pack(side="left")
        save_btn = ttk.Button(row, text="Save key", style="Primary.TButton", command=save)
        save_btn.pack(side="left", padx=8)
        rm = ttk.Button(row, text="Remove stored key", style="Danger.TButton", command=remove)
        rm.pack(side="left")
        if not self.svc.store.available():
            ttk.Label(
                c,
                text=(
                    "Secure storage is unavailable here. Use ANTHROPIC_API_KEY for Anthropic or "
                    "CLAWCORE_API_KEY for OpenAI-compatible services."
                ),
                style="CardMuted.TLabel",
                wraplength=620,
            ).pack(anchor="w", pady=4)
            save_btn.state(["disabled"])
            rm.state(["disabled"])
        result.pack(anchor="w", pady=4)
        show_status()

    def _models_discovered(self, label, result, profile=None, endpoint=None) -> None:
        if isinstance(result, dict) and result.get("ok"):
            ids = result["models"]
            self.discovered_models = ids
            self.discovered_profile = profile
            self.discovered_endpoint = endpoint
            for widget in getattr(self, "model_widgets", []):
                current = widget.get().strip()
                widget.configure(values=ids)
                if current not in ids:
                    widget.set(ids[0])
            label.configure(
                text=f"Found {len(ids)} models. Choose fast and heavy models, then Save.", style="Ok.TLabel"
            )
        else:
            label.configure(
                text=result.get("error", "Model discovery failed.") if isinstance(result, dict) else str(result),
                style="Bad.TLabel",
            )

    def step_whatsapp(self, root) -> None:
        c = self.card(root, "How linking works")
        for t in [
            "ClawCore links to WhatsApp as a 'linked device', like WhatsApp Web.",
            "On your phone: WhatsApp > Settings > Linked devices > Link a device, then scan the code shown here.",
            "Note: ClawCore uses whatsmeow, an unofficial client. WhatsApp may change things that break it, "
            "and may restrict accounts that use unofficial clients. Consider a secondary or test account.",
        ]:
            ttk.Label(c, text="• " + t, style="Card.TLabel", wraplength=620, justify="left").pack(anchor="w", pady=1)
        if self.wiz.paired:
            self.msg(root, f"Linked: {self.wiz.account}", "Good.TLabel")
        self.pair_panel(root, relink=self.wiz.paired)

    def pair_panel(self, root, relink: bool = False) -> None:
        c = self.card(root, "Link a WhatsApp account")
        status = ttk.Label(c, text="", style="Card.TLabel", wraplength=600)
        canvas = tk.Canvas(c, width=10, height=10, bg=px.SURFACE, highlightthickness=0)
        row = ttk.Frame(c, style="CardIn.TFrame")
        row.pack(anchor="w")
        go = ttk.Button(
            row,
            text="Link a different account…" if relink else "Link WhatsApp",
            style="Primary.TButton",
            command=lambda: self.pair_start(relink),
        )
        go.pack(side="left")
        cancel = ttk.Button(row, text="Cancel", command=self.pair_cancel)
        cancel.pack(side="left", padx=8)
        status.pack(anchor="w", pady=6)
        canvas.pack(anchor="w")
        self.pair_view = {"status": status, "canvas": canvas, "go": go, "cancel": cancel}
        self.pair_sync()

    def pair_sync(self) -> None:
        v = self.pair_view
        if not v or not v["go"].winfo_exists():
            return
        busy = self.pairing is not None
        v["go"].state(["disabled"] if busy else ["!disabled"])
        v["cancel"].state(["!disabled"] if busy else ["disabled"])

    def pair_start(self, relink: bool = False) -> None:
        if relink and not self.svc.ask(
            "Link a different account?",
            "This first unlinks the current account (logs it out and deletes the local session). Continue?",
        ):
            return
        if self.daemon.running:
            if not self.svc.ask("Stop ClawCore?", "ClawCore must be stopped while linking. Stop it now?"):
                return
            self.daemon.stop()
        cfg = core.pairing_config(self.svc.load_config())
        path = self.svc.config.with_name(".pairing.toml")
        path.write_text(core.toml_dump(cfg), encoding="utf-8")
        self.pair_cfg = path
        self.pair_view["go"].state(["disabled"])
        if not relink:
            self.pair_begin(path)
            return
        self.pair_status("Unlinking the current account…")

        def done(r):
            rc, out = r if isinstance(r, tuple) else (1, str(r))
            if rc != 0:
                path.unlink(missing_ok=True)
                self.pair_status(f"Could not unlink: {out}", "Bad.TLabel")
                self.pair_sync()
                return
            self.wiz.paired, self.wiz.account = False, ""
            self.save_wiz()
            self.pair_begin(path)

        self.bg(lambda: self.svc.run_cli("unpair", config=path, timeout=60), done)

    def pair_begin(self, path: Path) -> None:
        self.pairing = self.svc.pairing(path)
        self.pair_status("Starting… a code will appear here.")
        self.pair_sync()

    def pair_cancel(self) -> None:
        if self.pairing:
            self.pairing.cancel()

    def pair_status(self, text: str, style: str = "Card.TLabel") -> None:
        if self.pair_view and self.pair_view["status"].winfo_exists():
            self.pair_view["status"].configure(text=text, style=style)

    def poll_pairing(self) -> None:
        if not self.pairing:
            return
        try:
            while True:
                kind, p = self.pairing.events.get_nowait()
                if kind == "qr":
                    if self.pair_view and self.pair_view["canvas"].winfo_exists():
                        px.qr(self.pair_view["canvas"], p.get("rows", []), 300)
                    self.pair_status(
                        f"Scan this code with WhatsApp on your phone (Linked devices > Link a device). "
                        f"A new code appears every {p.get('timeout_secs', 20)} seconds."
                    )
                elif kind == "syncing":
                    self.pair_status("Linked! Finishing the first sync (about 10 seconds)…", "Ok.TLabel")
                    if self.pair_view and self.pair_view["canvas"].winfo_exists():
                        self.pair_view["canvas"].delete("all")
                elif kind == "linked":
                    self.wiz.account, self.wiz.paired = p.get("account", ""), True
                    self.save_wiz()
                    self.pair_status(
                        f"Linked account: {self.wiz.account}. Next, choose which chats may talk to the assistant.",
                        "Ok.TLabel",
                    )
                elif kind == "failed":
                    self.pair_status(f"Linking did not complete: {p.get('reason')}. Try again.", "Bad.TLabel")
                elif kind == "exit":
                    if p.get("code") and p.get("message"):
                        self.pair_status(f"Linking stopped: {p['message']}", "Bad.TLabel")
                    elif p.get("code") and not self.wiz.paired:
                        self.pair_status("Linking was cancelled or failed. Try again.", "Bad.TLabel")
                    self.pair_cfg.unlink(missing_ok=True)
                    self.pairing = None
                    self.pair_sync()
                    if self.wiz.paired and self.screen == "setup":
                        self.show("setup")
                    return
        except queue.Empty:
            pass

    def step_chats(self, root) -> None:
        self.chat_editor(root, self.wiz.chats, self.wiz.mode, on_change=self.save_wiz)

    def chat_editor(self, root, chats: list[str], mode: str, on_change) -> None:
        c = self.card(root, "Allowed chats")
        ttk.Label(
            c,
            text="Only these chats can talk to the assistant. Messages from every other chat are ignored. "
            + (
                'Simulator chats are named "sim:<name>".'
                if mode == "simulator"
                else 'WhatsApp chat IDs look like "wa:15551234567@s.whatsapp.net" (country code and number, no +).'
            ),
            style="CardMuted.TLabel",
            wraplength=620,
        ).pack(anchor="w")
        lb = tk.Listbox(
            c,
            height=5,
            bg=px.SURFACE2,
            fg=px.TEXT,
            selectbackground=px.BLUE,
            highlightcolor=px.YELLOW,
            highlightthickness=2,
            relief="flat",
            activestyle="dotbox",
        )
        lb.pack(fill="x", pady=6)
        err = ttk.Label(c, text="", style="Bad.TLabel", wraplength=600)

        def redraw():
            lb.delete(0, "end")
            for ch in chats:
                lb.insert("end", ch)

        row = ttk.Frame(c, style="CardIn.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Chat ID", style="Card.TLabel").pack(side="left")
        new = tk.StringVar()
        ent = ttk.Entry(row, textvariable=new, width=40)
        ent.pack(side="left", padx=6)
        self.chat_entry = ent

        def add(value: str | None = None):
            v = (value or new.get()).strip()
            if p := core.chat_problem(v, mode):
                err.configure(text=p)
                return
            if v not in chats:
                chats.append(v)
            new.set("")
            err.configure(text="")
            redraw()
            on_change()

        def remove():
            for i in reversed(lb.curselection()):
                del chats[i]
            redraw()
            on_change()

        ttk.Button(row, text="Add", command=add).pack(side="left")
        ttk.Button(row, text="Remove selected", command=remove).pack(side="left", padx=6)
        ent.bind("<Return>", lambda e: add())
        err.pack(anchor="w", pady=4)
        self.chat_err = err
        account = self.wiz.account
        if mode == "whatsapp" and account and account not in chats:
            mine = ttk.Frame(c, style="CardIn.TFrame")
            mine.pack(fill="x", pady=4)
            ttk.Label(mine, text=f"Pairing reported your own chat: {account}", style="Card.TLabel").pack(side="left")

            def add_mine():
                if self.svc.ask(
                    "Allow your own chat?",
                    f"Allow {account} (your 'message yourself' chat) to talk to the assistant?",
                ):
                    add(account)
                    mine.destroy()

            ttk.Button(mine, text="Allow my own chat…", command=add_mine).pack(side="left", padx=8)
        redraw()

    def step_review(self, root) -> None:
        w = self.wiz
        c = self.card(root, "Summary")
        lines = [
            f"Mode: {'Simulator (test provider, no internet)' if w.mode == 'simulator' else 'WhatsApp + Anthropic'}",
            f"Allowed chats: {', '.join(w.chats) or 'none'}",
        ]
        if w.mode == "whatsapp":
            lines += [
                f"Linked WhatsApp account: {w.account or 'not linked'}",
                f"Models: {w.fast_model} (quick), {w.heavy_model} (complex)",
                f"API key: {self.svc.key_status()}",
            ]
        lines.append("Tools: read-only by default (current time, search past messages). Change on the Tools screen.")
        for t in lines:
            ttk.Label(c, text=t, style="Card.TLabel", wraplength=620, justify="left").pack(anchor="w", pady=1)
        ttk.Label(c, text="Use Back to change anything.", style="CardMuted.TLabel").pack(anchor="w", pady=(6, 0))
        out = self.msg(root)
        row = ttk.Frame(root, style="Body.TFrame")
        row.pack(fill="x", pady=4)
        start = ttk.Button(
            row, text="Start ClawCore", style="Primary.TButton", command=lambda: (self.start(), self.show("home"))
        )

        def finish():
            w.completed = False
            if why := w.finish_problem():
                out.configure(text=why, style="Error.TLabel")
                return
            data = core.build_config(w.mode, w.chats, self.svc.load_config())
            if w.mode == "whatsapp":
                data["worker"]["fast_model"], data["worker"]["heavy_model"] = w.fast_model, w.heavy_model
            out.configure(text="Validating…", style="Muted.TLabel")
            self.bg(lambda: self.svc.save_config(data), done)

        def done(r):
            ok, text = r if isinstance(r, tuple) else (False, str(r))
            w.completed = ok
            self.save_wiz()
            if ok:
                out.configure(text="Saved and validated. Setup complete!", style="Good.TLabel")
                start.pack(side="left", padx=8)
            else:
                out.configure(text=f"Not saved: {text}", style="Error.TLabel")

        ttk.Button(row, text="Save and validate", command=finish).pack(side="left")
        if w.completed:
            start.pack(side="left", padx=8)

    # ------------------------------------------------------------ simulator

    def add_line(self, chat: str, who: str, text: str) -> None:
        self.transcript.append((chat, who, text))
        del self.transcript[:-300]
        t = getattr(self, "sim_text", None)
        if t is not None and t.winfo_exists():
            self.render_line(t, chat, who, text)

    def render_line(self, t, chat, who, text) -> None:
        t.configure(state="normal")
        t.insert("end", f"{'you' if who == 'you' else 'ClawCore'} [{chat}]\n", ("who_" + who,))
        t.insert("end", text + "\n\n", ("msg",))
        t.configure(state="disabled")
        t.see("end")

    def screen_simulator(self, root) -> None:
        self.heading(
            root, "SIMULATOR", "Chat with ClawCore without WhatsApp. Uses the test provider unless you changed it."
        )
        cfg = self.svc.load_config()
        if cfg.get("bridge", {}).get("adapter") != "sim":
            self.msg(root, "The simulator needs Simulator mode. Choose it in Setup (step 2).", "Error.TLabel")
            return
        top = ttk.Frame(root, style="Body.TFrame")
        top.pack(fill="x")
        chats = [c for c in cfg.get("gateway", {}).get("allowed_chats", []) if c.startswith("sim:")] or ["sim:me"]
        ttk.Label(top, text="Chat as").pack(side="left")
        chat = tk.StringVar(value=chats[0])
        ttk.Combobox(top, textvariable=chat, values=chats + ["sim:stranger"], width=16).pack(side="left", padx=6)
        start = ttk.Button(top, text="Start simulator", style="Primary.TButton", command=self.start)
        start.pack(side="left", padx=6)
        t = tk.Text(
            root,
            height=16,
            bg=px.SURFACE,
            fg=px.TEXT,
            wrap="word",
            relief="flat",
            padx=10,
            pady=8,
            highlightthickness=1,
            highlightbackground=px.BORDER,
            state="disabled",
        )
        t.tag_configure("who_you", foreground=px.YELLOW, font=("Segoe UI Semibold", 9))
        t.tag_configure("who_bot", foreground=px.CYAN, font=("Segoe UI Semibold", 9))
        t.pack(fill="both", expand=True, pady=8)
        self.sim_text = t
        for line in self.transcript:
            self.render_line(t, *line)
        row = ttk.Frame(root, style="Body.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Message").pack(side="left")
        msg = tk.StringVar()
        ent = ttk.Entry(row, textvariable=msg)
        ent.pack(side="left", fill="x", expand=True, padx=6)
        reply = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Reply to last ClawCore message", variable=reply).pack(side="left")
        note = self.msg(
            root,
            'Try: "what time is it", "save a note: buy milk" (needs save_note enabled on Tools), then approve by '
            'ticking Reply and sending "yes", or send "approve CODE". '
            '"sim:stranger" is not allowed, so it gets no reply.',
        )

        def send(_e=None):
            text = msg.get().strip()
            if not text:
                return
            name = chat.get().removeprefix("sim:")
            line = ("" if chat.get() == "sim:me" else f"@{name} ") + ("^" if reply.get() else "") + text
            if not self.daemon.say(line):
                note.configure(text="The simulator is not running. Click Start simulator.", style="Error.TLabel")
                return
            self.add_line(chat.get(), "you", text)
            msg.set("")

        ent.bind("<Return>", send)
        ttk.Button(row, text="Send", style="Primary.TButton", command=send).pack(side="left", padx=6)
        self.refreshers.append(lambda: start.state(["disabled"] if self.daemon.running else ["!disabled"]))
        ent.focus_set()

    # ------------------------------------------------------------ whatsapp

    def screen_whatsapp(self, root) -> None:
        self.heading(root, "WHATSAPP", "Linking, connection and allowed chats.")
        cfg = self.svc.load_config()
        if cfg.get("bridge", {}).get("adapter") != "whatsapp":
            self.msg(
                root, "WhatsApp is off: ClawCore is in Simulator mode. Choose WhatsApp in Setup to link an account."
            )
            ttk.Button(root, text="Open Setup", command=lambda: self.show("setup")).pack(anchor="w")
            return
        c = self.card(root, "Connection")
        state = ttk.Label(c, style="Card.TLabel", wraplength=600, justify="left")
        state.pack(anchor="w")
        row = ttk.Frame(c, style="CardIn.TFrame")
        row.pack(anchor="w", pady=6)

        def check():
            state.configure(text="Checking…")

            def done(r):
                rc, out = r if isinstance(r, tuple) else (1, str(r))
                try:
                    v = json.loads(out.splitlines()[-1])
                    if v.get("account"):
                        self.wiz.account = v["account"]
                        self.save_wiz()
                    state.configure(text=f"Linked: {v['account']}" if v.get("linked") else "No account is linked.")
                except (ValueError, IndexError, KeyError):
                    state.configure(text=out or "Could not read the link status.")

            self.bg(lambda: self.svc.run_cli("link-status"), done)

        def unlink():
            if self.daemon.running:
                self.svc.info("Stop first", "Stop ClawCore on the Home screen before unlinking.")
                return
            if not self.svc.ask(
                "Unlink WhatsApp?",
                "This logs ClawCore out of WhatsApp and deletes the local session. You can link again later. Continue?",
            ):
                return
            state.configure(text="Unlinking…")

            def done(r):
                rc, out = r if isinstance(r, tuple) else (1, str(r))
                if rc == 0:
                    self.wiz.paired, self.wiz.account = False, ""
                    self.save_wiz()
                state.configure(text=out)

            self.bg(lambda: self.svc.run_cli("unpair", timeout=60), done)

        ttk.Button(row, text="Check link status", command=check).pack(side="left")
        ttk.Button(row, text="Unlink…", style="Danger.TButton", command=unlink).pack(side="left", padx=8)

        def refresh():
            link = self.daemon.status.get("link", {})
            if self.daemon.running and link:
                acct = link.get("account") or self.wiz.account
                state.configure(
                    text=f"{LINK_WORDS.get(link.get('state'), link.get('state'))}"
                    + (f" · account {acct}" if acct else "")
                )
            elif not state.cget("text"):
                state.configure(
                    text=(f"Last linked account: {self.wiz.account}. " if self.wiz.account else "")
                    + "ClawCore is stopped; use 'Check link status' to look at the saved session."
                )

        self.refreshers.append(refresh)
        chats = cfg.get("gateway", {}).get("allowed_chats", [])
        ac = self.card(root, "Allowed chats")
        for ch in chats:
            ttk.Label(ac, text="• " + ch, style="Card.TLabel").pack(anchor="w")
        ttk.Button(ac, text="Edit allowed chats", command=lambda: self.show("settings")).pack(anchor="w", pady=4)
        self.pair_panel(root, relink=bool(self.wiz.account))

    # ------------------------------------------------------------ provider

    def screen_provider(self, root) -> None:
        self.heading(root, "PROVIDER", "Choose an AI service, discover its models, and manage its key.")
        cfg = self.svc.load_config()
        if not cfg:
            self.msg(root, "No configuration yet. Finish Setup first.", "Error.TLabel")
            return
        w = cfg["worker"]
        self.discovered_models = []
        self.discovered_profile = None
        self.discovered_endpoint = None
        c = self.card(root, "Provider and model endpoint")
        current_profile = w.get("api_profile", "anthropic")
        names = list(core.API_PRESETS)
        selected_name = next(
            (n for n, (_, profile, _) in core.API_PRESETS.items() if profile == current_profile),
            "Custom OpenAI-compatible",
        )
        profile_name = tk.StringVar(value=selected_name)
        ttk.Label(c, text="Service", style="Card.TLabel").pack(anchor="w")
        picker = ttk.Combobox(c, textvariable=profile_name, values=names, state="readonly", width=34)
        picker.pack(anchor="w")
        endpoint = tk.StringVar(value=w.get("api_base_url", core.API_PRESETS[selected_name][2]))
        ttk.Label(c, text="API base URL", style="Card.TLabel").pack(anchor="w", pady=(8, 0))
        endpoint_entry = ttk.Entry(c, textvariable=endpoint, width=64)
        endpoint_entry.pack(anchor="w")
        ttk.Label(
            c,
            text="Use a provider preset or choose Custom and enter its OpenAI-compatible base URL. "
            "An API key alone does not identify its service.",
            style="CardMuted.TLabel",
            wraplength=620,
        ).pack(anchor="w", pady=5)

        def preset_changed(_event=None):
            _, _, url = core.API_PRESETS[profile_name.get()]
            self.discovered_models = []
            self.discovered_profile = None
            self.discovered_endpoint = None
            if url:
                endpoint.set(url)

        picker.bind("<<ComboboxSelected>>", preset_changed)

        models = self.model_fields(c, cfg)
        efforts = []
        for key, label in [
            ("fast_effort", "Effort for quick replies"),
            ("heavy_effort", "Effort for complex messages"),
        ]:
            ttk.Label(c, text=label, style="Card.TLabel").pack(anchor="w", pady=(6, 0))
            v = tk.StringVar(value=w.get(key, "low" if key == "fast_effort" else "medium"))
            ttk.Combobox(c, textvariable=v, values=EFFORTS, state="readonly", width=12).pack(anchor="w")
            efforts.append(v)
        out = ttk.Label(c, text="", style="CardMuted.TLabel", wraplength=600)

        def save():
            data = self.svc.load_config()
            ww = data["worker"]
            kind, profile, _ = core.API_PRESETS[profile_name.get()]
            selected_models = [m.get().strip() for m in models]
            if kind == "openai_compatible" and (
                self.discovered_profile != profile
                or self.discovered_endpoint != endpoint.get().strip().rstrip("/")
                or any(m not in self.discovered_models for m in selected_models)
            ):
                out.configure(
                    text="Fetch models for this service and choose both models before saving.", style="Bad.TLabel"
                )
                return
            ww["provider"] = kind
            ww["api_profile"] = profile
            ww["api_base_url"] = endpoint.get().strip() if kind == "openai_compatible" else ""
            ww["fast_model"], ww["heavy_model"] = selected_models
            ww["fast_effort"], ww["heavy_effort"] = (e.get() for e in efforts)
            ww["command"] = core.worker_command()
            out.configure(text="Validating…", style="CardMuted.TLabel")
            self.bg(lambda: self.svc.save_config(data), lambda r: self.saved(out, r))

        ttk.Button(c, text="Save", style="Primary.TButton", command=save).pack(anchor="w", pady=8)
        out.pack(anchor="w")
        self.key_panel(root, profile_name, endpoint)

    def saved(self, label, r) -> None:
        ok, text = r if isinstance(r, tuple) else (False, str(r))
        if ok:
            label.configure(
                text="Saved." + (" Restart ClawCore to apply." if self.daemon.running else ""), style="Ok.TLabel"
            )
        else:
            label.configure(text=f"Not saved: {text}", style="Bad.TLabel")

    # ------------------------------------------------------------ tools

    def screen_tools(self, root) -> None:
        self.heading(
            root,
            "TOOLS",
            "Tools the assistant may use. Everything not ticked is unavailable (default deny). "
            "WRITE tools never run without your approval, which you give in the chat itself; "
            "this window cannot approve actions.",
        )
        cfg = self.svc.load_config()
        if not cfg:
            self.msg(root, "No configuration yet. Finish Setup first.", "Error.TLabel")
            return
        c = self.card(root, "Registered tools")
        loading = ttk.Label(c, text="Loading…", style="CardMuted.TLabel")
        loading.pack(anchor="w")
        out = ttk.Label(root, text="", style="Muted.TLabel", wraplength=600)
        enabled = set(cfg["worker"].get("enabled_tools", []))
        self.tool_vars: dict[str, tk.BooleanVar] = {}

        def fill(tools):
            loading.destroy()
            if isinstance(tools, Exception) or not tools:
                ttk.Label(c, text="Could not list the tools. Is Python set up?", style="Bad.TLabel").pack(anchor="w")
                return
            for t in tools:
                r = ttk.Frame(c, style="CardIn.TFrame")
                r.pack(fill="x", pady=2)
                v = tk.BooleanVar(value=t["name"] in enabled)
                self.tool_vars[t["name"]] = v

                def toggled(v=v, t=t):
                    if (
                        v.get()
                        and t["kind"] == "write"
                        and not self.svc.ask(
                            "Enable a WRITE tool?",
                            f"'{t['name']}' can change things. Each use is proposed in the chat and runs only after "
                            "you approve that exact action there before it expires. Enable it?",
                        )
                    ):
                        v.set(False)

                ttk.Checkbutton(r, text=t["name"], variable=v, command=toggled, style="Card.TCheckbutton").pack(
                    side="left"
                )
                ttk.Label(
                    r,
                    text=t["kind"].upper(),
                    style="Bad.TLabel" if t["kind"] == "write" else "Ok.TLabel",
                ).pack(side="left", padx=8)
                ttk.Label(r, text=t["description"], style="CardMuted.TLabel").pack(side="left")
            ttk.Button(c, text="Save", style="Primary.TButton", command=save).pack(anchor="w", pady=8)

        def save():
            data = self.svc.load_config()
            # only registered names can be written; the worker rejects any other
            data["worker"]["enabled_tools"] = [n for n, v in self.tool_vars.items() if v.get()]
            out.configure(text="Validating…")
            self.bg(lambda: self.svc.save_config(data), lambda r: self.saved(out, r))

        self.bg(self.svc.list_tools, fill)
        out.pack(anchor="w")

    # ------------------------------------------------------------ activity

    def screen_activity(self, root) -> None:
        self.heading(root, "ACTIVITY", "Recent events in plain language. Message text is never recorded.")
        t = tk.Text(
            root,
            height=14,
            bg=px.SURFACE,
            fg=px.TEXT,
            relief="flat",
            padx=10,
            pady=8,
            wrap="word",
            highlightthickness=1,
            highlightbackground=px.BORDER,
        )
        t.tag_configure("error", foreground=px.PINK)
        t.tag_configure("warn", foreground=px.ORANGE)
        t.pack(fill="both", expand=True)

        def refresh():
            t.configure(state="normal")
            t.delete("1.0", "end")
            for ts, level, text in self.activity:
                t.insert("end", f"{ts}  {text}\n", (level,))
            if not self.activity:
                t.insert("end", "Nothing yet. Events appear here while ClawCore runs from this window.")
            t.configure(state="disabled")
            t.see("end")

        self.refreshers.append(refresh)
        row = ttk.Frame(root, style="Body.TFrame")
        row.pack(fill="x", pady=8)
        stats = self.msg(root)
        stats.configure(font=("Consolas", 9))

        def latency():
            stats.configure(text="Loading…")
            self.bg(
                lambda: self.svc.run_cli("status"),
                lambda r: stats.configure(text=r[1] if isinstance(r, tuple) else str(r)),
            )

        ttk.Button(row, text="Status and latency", command=latency).pack(side="left")
        ttk.Button(row, text="Open logs folder", command=self.open_logs).pack(side="left", padx=8)
        ttk.Button(row, text="Export diagnostics…", command=self.export_diagnostics).pack(side="left")

    def export_diagnostics(self) -> None:
        files = core.diagnostics(self.svc.config, self.daemon.log_path)
        win = tk.Toplevel(self, bg=px.NAVY)
        win.title("Diagnostics preview")
        win.geometry("760x520")
        ttk.Label(
            win,
            text="This is everything the bundle contains. It has no API keys, message text or WhatsApp session data. "
            "Review it, then save.",
            wraplength=720,
        ).pack(anchor="w", padx=12, pady=8)
        t = tk.Text(win, bg=px.SURFACE, fg=px.TEXT, relief="flat", font=("Consolas", 9))
        for name, text in files.items():
            t.insert("end", f"===== {name} =====\n{text}\n\n")
        t.configure(state="disabled")
        t.pack(fill="both", expand=True, padx=12)

        def save():
            dest = filedialog.asksaveasfilename(
                parent=win,
                defaultextension=".zip",
                initialfile="clawcore-diagnostics.zip",
                filetypes=[("Zip", "*.zip")],
            )
            if dest:
                core.write_bundle(files, Path(dest))
                win.destroy()
                self.svc.info("Saved", f"Diagnostics saved to {dest}")

        row = ttk.Frame(win, style="Body.TFrame")
        row.pack(fill="x", padx=12, pady=8)
        ttk.Button(row, text="Save bundle…", style="Primary.TButton", command=save).pack(side="left")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="left", padx=8)

    # ------------------------------------------------------------ settings

    FIELDS = [
        ("gateway", "debounce_ms", "Wait for more messages before replying (ms)", 1500),
        ("gateway", "debounce_max_ms", "Longest wait while someone keeps typing (ms)", 5000),
        ("gateway", "turn_timeout_ms", "Stop a reply that takes longer than (ms)", 120000),
        ("gateway", "approval_ttl_secs", "Approval requests expire after (seconds)", 300),
        ("bridge", "media_retention_hours", "Delete downloaded media after (hours)", 24),
        ("worker", "memory_retention_days", "Forget chat history after (days)", 90),
    ]

    def screen_settings(self, root) -> None:
        self.heading(
            root, "SETTINGS", "Changes are checked before saving; the previous file is kept as clawcore.toml.bak."
        )
        cfg = self.svc.load_config()
        if not cfg:
            self.msg(root, "No configuration yet. Finish Setup first.", "Error.TLabel")
            return
        mode = "simulator" if cfg["bridge"].get("adapter") == "sim" else "whatsapp"
        chats = list(cfg["gateway"].get("allowed_chats", []))
        self.chat_editor(root, chats, mode, on_change=lambda: None)
        c = self.card(root, "Timing and retention")
        grid = ttk.Frame(c, style="CardIn.TFrame")
        grid.pack(fill="x")
        vars_ = {}
        for r, (sec, key, label, default) in enumerate(self.FIELDS):
            ttk.Label(grid, text=label, style="Card.TLabel").grid(row=r, column=0, sticky="w", pady=2)
            v = tk.StringVar(value=str(cfg.get(sec, {}).get(key, default)))
            ttk.Entry(grid, textvariable=v, width=10).grid(row=r, column=1, sticky="w", padx=8)
            vars_[(sec, key)] = v
        ttk.Label(grid, text="Log detail", style="Card.TLabel").grid(row=len(self.FIELDS), column=0, sticky="w")
        level = tk.StringVar(value=cfg["gateway"].get("log_level", "info"))
        ttk.Combobox(
            grid, textvariable=level, values=["error", "warn", "info", "debug"], state="readonly", width=8
        ).grid(row=len(self.FIELDS), column=1, sticky="w", padx=8)
        out = ttk.Label(root, text="", style="Muted.TLabel", wraplength=600)

        def save():
            data = self.svc.load_config()
            for (sec, key), v in vars_.items():
                try:
                    n = int(v.get().strip())
                    if n < 0:
                        raise ValueError
                except ValueError:
                    out.configure(text=f"'{key}' must be a whole number of zero or more.", style="Error.TLabel")
                    return
                data.setdefault(sec, {})[key] = n
            if not chats:
                out.configure(text="Keep at least one allowed chat.", style="Error.TLabel")
                return
            data["gateway"]["allowed_chats"] = list(chats)
            data["gateway"]["log_level"] = level.get()
            out.configure(text="Validating…", style="Muted.TLabel")
            self.bg(lambda: self.svc.save_config(data), lambda r: self.saved(out, r))

        row = ttk.Frame(root, style="Body.TFrame")
        row.pack(fill="x", pady=8)
        ttk.Button(row, text="Save", style="Primary.TButton", command=save).pack(side="left")
        ttk.Button(row, text="Back up database…", command=self.backup).pack(side="left", padx=8)
        ttk.Button(row, text="Advanced: edit raw config…", command=self.raw_editor).pack(side="left")
        out.pack(anchor="w")

    def backup(self) -> None:
        dest = filedialog.asksaveasfilename(defaultextension=".db", initialfile="clawcore-backup.db")
        if dest:
            self.bg(
                lambda: self.svc.run_cli("backup", dest),
                lambda r: self.svc.info("Backup", r[1] if isinstance(r, tuple) else str(r)),
            )

    def raw_editor(self) -> None:
        win = tk.Toplevel(self, bg=px.NAVY)
        win.title("Advanced: raw configuration")
        win.geometry("760x560")
        ttk.Label(
            win,
            text="For experts. The file is validated with `clawcore check-config` before it is saved. "
            "Never put API keys here.",
            wraplength=720,
        ).pack(anchor="w", padx=12, pady=8)
        t = tk.Text(win, bg=px.SURFACE, fg=px.TEXT, insertbackground=px.TEXT, relief="flat", font=("Consolas", 10))
        t.insert("1.0", self.svc.config.read_text(encoding="utf-8") if self.svc.config.exists() else "")
        t.pack(fill="both", expand=True, padx=12)
        out = ttk.Label(win, text="", wraplength=720)

        def save():
            out.configure(text="Validating…", style="TLabel")
            self.bg(lambda: self.svc.save_config(t.get("1.0", "end")), lambda r: self.saved(out, r))

        ttk.Button(win, text="Validate and save", style="Primary.TButton", command=save).pack(
            anchor="w", padx=12, pady=6
        )
        out.pack(anchor="w", padx=12, pady=(0, 8))


def main() -> None:
    App().mainloop()
