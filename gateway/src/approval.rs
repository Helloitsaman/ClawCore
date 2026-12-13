//! Pure approval policy: what counts as an approval, the payload digest, codes.

use crate::store::Approval;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

#[derive(Debug, PartialEq)]
pub enum Decision {
    Approve,
    Deny,
    /// Looks like an approval command but matches no pending proposal.
    Stale,
    /// Not an approval at all: handle as a normal message.
    Unrelated,
}

const YES: &[&str] = &[
    "yes", "y", "approve", "approved", "ok", "confirm", "haan", "ha",
];
const NO: &[&str] = &["no", "n", "deny", "cancel", "reject", "nahi", "mat"];

/// An approval must be bound to the proposal: either a quoted reply to the
/// approval prompt, or "approve CODE" / "deny CODE" with the proposal's code.
/// A bare "yes" with no reply context never approves.
pub fn decide(text: &str, reply_to: Option<&str>, pending: Option<&Approval>) -> Decision {
    let norm = text.trim().trim_end_matches(['.', '!']).to_lowercase();
    let words: Vec<&str> = norm.split_whitespace().collect();
    if let Some(p) = pending {
        let replied = reply_to.is_some() && reply_to == p.prompt_msg_id.as_deref();
        if replied && words.len() == 1 {
            if YES.contains(&words[0]) {
                return Decision::Approve;
            }
            if NO.contains(&words[0]) {
                return Decision::Deny;
            }
        }
        if words.len() == 2 && words[1] == p.code.to_lowercase() {
            if YES.contains(&words[0]) {
                return Decision::Approve;
            }
            if NO.contains(&words[0]) {
                return Decision::Deny;
            }
        }
    }
    if words.len() == 2 && (YES.contains(&words[0]) || NO.contains(&words[0])) && is_code(words[1])
    {
        return Decision::Stale;
    }
    Decision::Unrelated
}

fn is_code(w: &str) -> bool {
    w.len() == 6 && w.chars().all(|c| c.is_ascii_alphanumeric())
}

/// sha256 over canonical JSON {"args":..,"tool":..} (sorted keys, compact).
/// The worker computes the same digest; see worker/clawcore_worker/tools.py.
pub fn digest(tool: &str, args: &Value) -> String {
    let canon = serde_json::to_string(&json!({"tool": tool, "args": args})).expect("json");
    Sha256::digest(canon.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// 6-char code without ambiguous characters (no 0/O/1/I/L).
pub fn new_code() -> String {
    const A: &[u8] = b"ABCDEFGHJKMNPQRSTUVWXYZ23456789";
    uuid::Uuid::new_v4().as_bytes()[..6]
        .iter()
        .map(|b| A[*b as usize % A.len()] as char)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pending() -> Approval {
        Approval {
            proposal_id: "p".into(),
            chat_id: "c".into(),
            tool: "save_note".into(),
            args: "{}".into(),
            digest: "d".into(),
            preview: "x".into(),
            code: "K7F2Q9".into(),
            prompt_msg_id: Some("prompt-1".into()),
            status: "pending".into(),
            expires_at: i64::MAX,
        }
    }

    #[test]
    fn unrelated_yes_never_approves() {
        let p = pending();
        assert_eq!(decide("yes", None, Some(&p)), Decision::Unrelated);
        assert_eq!(
            decide("yes", Some("other-msg"), Some(&p)),
            Decision::Unrelated
        );
        assert_eq!(
            decide("yes please do it", Some("prompt-1"), Some(&p)),
            Decision::Unrelated
        );
        assert_eq!(decide("approve AAAAAA", None, Some(&p)), Decision::Stale);
        assert_eq!(decide("approve K7F2Q9", None, None), Decision::Stale);
        assert_eq!(decide("hello there", None, None), Decision::Unrelated);
    }

    #[test]
    fn bound_replies_decide() {
        let p = pending();
        assert_eq!(
            decide("Yes!", Some("prompt-1"), Some(&p)),
            Decision::Approve
        );
        assert_eq!(decide("no", Some("prompt-1"), Some(&p)), Decision::Deny);
        assert_eq!(decide("approve k7f2q9", None, Some(&p)), Decision::Approve);
        assert_eq!(decide("deny K7F2Q9", None, Some(&p)), Decision::Deny);
    }

    #[test]
    fn digest_is_canonical() {
        let a = digest("save_note", &json!({"text": "milk", "b": 1}));
        let b = digest(
            "save_note",
            &serde_json::from_str::<Value>(r#"{"b":1,"text":"milk"}"#).unwrap(),
        );
        assert_eq!(a, b);
        assert_ne!(a, digest("save_note", &json!({"text": "milk!", "b": 1})));
        // shared vector with worker/tests/test_tools.py (python json.dumps sort_keys, compact, ensure_ascii=False)
        assert_eq!(
            digest("save_note", &json!({"text": "milk é/\n", "n": 3})),
            "63f5dc2fb407207b56c374db961d4b386c8af6e4524656ef199997d2ff5ad75d"
        );
        assert_eq!(new_code().len(), 6);
    }
}
