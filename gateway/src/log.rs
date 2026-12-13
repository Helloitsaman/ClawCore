//! Structured JSON logs on stderr. Never pass message text or secrets here;
//! use `redact` for chat IDs (phone numbers).

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::sync::atomic::{AtomicU8, Ordering};

static LEVEL: AtomicU8 = AtomicU8::new(2);

pub fn set_level(name: &str) {
    LEVEL.store(rank(name), Ordering::Relaxed);
}

fn rank(name: &str) -> u8 {
    match name {
        "error" => 0,
        "warn" => 1,
        "info" => 2,
        _ => 3,
    }
}

pub fn log(level: &str, event: &str, fields: Value) {
    if rank(level) > LEVEL.load(Ordering::Relaxed) {
        return;
    }
    let mut obj = json!({
        "ts": humantime::format_rfc3339_millis(std::time::SystemTime::now()).to_string(),
        "level": level,
        "component": "gateway",
        "event": event,
    });
    if let (Some(o), Value::Object(f)) = (obj.as_object_mut(), fields) {
        o.extend(f);
    }
    eprintln!("{obj}");
}

/// Stable short pseudonym for an identifier, safe to log.
pub fn redact(id: &str) -> String {
    let h = Sha256::digest(id.as_bytes());
    h[..4].iter().map(|b| format!("{b:02x}")).collect()
}

#[macro_export]
macro_rules! info { ($ev:expr $(, $k:literal => $v:expr)* $(,)?) => { $crate::log::log("info", $ev, serde_json::json!({ $($k: $v),* })) }; }
#[macro_export]
macro_rules! warn { ($ev:expr $(, $k:literal => $v:expr)* $(,)?) => { $crate::log::log("warn", $ev, serde_json::json!({ $($k: $v),* })) }; }
#[macro_export]
macro_rules! error { ($ev:expr $(, $k:literal => $v:expr)* $(,)?) => { $crate::log::log("error", $ev, serde_json::json!({ $($k: $v),* })) }; }
#[macro_export]
macro_rules! debug { ($ev:expr $(, $k:literal => $v:expr)* $(,)?) => { $crate::log::log("debug", $ev, serde_json::json!({ $($k: $v),* })) }; }
