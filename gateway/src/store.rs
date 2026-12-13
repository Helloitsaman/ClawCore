//! Gateway-owned SQLite database (WAL): dedup, approvals, turn metrics.
//! Only the gateway process opens this file.

use rusqlite::{Connection, OptionalExtension, params};
use std::path::Path;
use std::sync::Mutex;

const MIGRATIONS: &[&str] = &[
    // v1
    "CREATE TABLE seen_messages(
        chat_id TEXT NOT NULL, message_id TEXT NOT NULL, seen_at INTEGER NOT NULL,
        PRIMARY KEY(chat_id, message_id));
     CREATE TABLE approvals(
        proposal_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, tool TEXT NOT NULL,
        args TEXT NOT NULL, digest TEXT NOT NULL, preview TEXT NOT NULL, code TEXT NOT NULL,
        prompt_ref TEXT, prompt_msg_id TEXT, status TEXT NOT NULL,
        created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, decided_at INTEGER, result TEXT);
     CREATE INDEX approvals_chat ON approvals(chat_id, status);
     CREATE TABLE turn_metrics(
        id INTEGER PRIMARY KEY, at INTEGER NOT NULL, route TEXT NOT NULL, status TEXT NOT NULL,
        debounce_ms INTEGER, queue_ms INTEGER, model_ms INTEGER, tool_ms INTEGER, total_ms INTEGER NOT NULL);",
];

#[derive(Debug, Clone, PartialEq)]
pub struct Approval {
    pub proposal_id: String,
    pub chat_id: String,
    pub tool: String,
    pub args: String,
    pub digest: String,
    pub preview: String,
    pub code: String,
    pub prompt_msg_id: Option<String>,
    pub status: String,
    pub expires_at: i64,
}

pub struct TurnMetric<'a> {
    pub route: &'a str,
    pub status: &'a str,
    pub debounce_ms: i64,
    pub queue_ms: i64,
    pub model_ms: i64,
    pub tool_ms: i64,
    pub total_ms: i64,
}

pub struct Store {
    conn: Mutex<Connection>,
}

pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

// shortcut: one mutex-guarded connection used inline from async tasks; queries are
// tiny and single-user. Move to spawn_blocking or a DB thread if latency shows up.
impl Store {
    pub fn open(path: &Path) -> Result<Store, String> {
        let conn = Connection::open(path)
            .map_err(|e| format!("cannot open gateway db {}: {e}", path.display()))?;
        let check: String = conn
            .query_row("PRAGMA quick_check", [], |r| r.get(0))
            .map_err(|e| format!("gateway db {} unreadable ({e}); restore it from a backup (see docs/OPERATIONS.md)", path.display()))?;
        if check != "ok" {
            return Err(format!(
                "gateway db {} failed integrity check ({check}); restore it from a backup (see docs/OPERATIONS.md)",
                path.display()
            ));
        }
        conn.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;",
        )
        .map_err(|e| e.to_string())?;
        let store = Store {
            conn: Mutex::new(conn),
        };
        store.migrate()?;
        Ok(store)
    }

    pub fn open_readonly(path: &Path) -> Result<Store, String> {
        let conn = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
            .map_err(|e| e.to_string())?;
        Ok(Store {
            conn: Mutex::new(conn),
        })
    }

    fn migrate(&self) -> Result<(), String> {
        let mut c = self.conn.lock().unwrap();
        let current: i64 = c
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .map_err(|e| e.to_string())?;
        if current as usize > MIGRATIONS.len() {
            return Err(format!(
                "gateway db schema v{current} is newer than this build (v{}); upgrade ClawCore or restore a matching backup",
                MIGRATIONS.len()
            ));
        }
        for (i, sql) in MIGRATIONS.iter().enumerate().skip(current as usize) {
            let tx = c.transaction().map_err(|e| e.to_string())?;
            tx.execute_batch(sql)
                .map_err(|e| format!("migration v{} failed: {e}; database left at v{i}", i + 1))?;
            tx.pragma_update(None, "user_version", (i + 1) as i64)
                .map_err(|e| e.to_string())?;
            tx.commit().map_err(|e| e.to_string())?;
        }
        Ok(())
    }

    /// Returns false if (chat, message) was already seen.
    pub fn mark_seen(&self, chat: &str, msg: &str) -> bool {
        let c = self.conn.lock().unwrap();
        c.execute(
            "INSERT OR IGNORE INTO seen_messages VALUES (?1, ?2, ?3)",
            params![chat, msg, now_ms()],
        )
        .map(|n| n == 1)
        .unwrap_or(false) // fail closed: a DB error drops the message rather than double-processing
    }

    pub fn prune(&self, dedup_before: i64) {
        let c = self.conn.lock().unwrap();
        let _ = c.execute(
            "DELETE FROM seen_messages WHERE seen_at < ?1",
            [dedup_before],
        );
        let _ = c.execute(
            "DELETE FROM turn_metrics WHERE at < ?1",
            [now_ms() - 30 * 86_400_000],
        );
    }

    /// Insert a new pending approval; any older pending one in the chat is superseded.
    pub fn insert_approval(&self, a: &Approval, prompt_ref: &str) -> Result<(), String> {
        let mut c = self.conn.lock().unwrap();
        let tx = c.transaction().map_err(|e| e.to_string())?;
        tx.execute("UPDATE approvals SET status='superseded', decided_at=?2 WHERE chat_id=?1 AND status='pending'", params![a.chat_id, now_ms()])
            .map_err(|e| e.to_string())?;
        tx.execute(
            "INSERT INTO approvals(proposal_id, chat_id, tool, args, digest, preview, code, prompt_ref, status, created_at, expires_at)
             VALUES (?1,?2,?3,?4,?5,?6,?7,?8,'pending',?9,?10)",
            params![a.proposal_id, a.chat_id, a.tool, a.args, a.digest, a.preview, a.code, prompt_ref, now_ms(), a.expires_at],
        )
        .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())
    }

    pub fn set_prompt_msg_id(&self, prompt_ref: &str, msg_id: &str) {
        let c = self.conn.lock().unwrap();
        let _ = c.execute(
            "UPDATE approvals SET prompt_msg_id=?2 WHERE prompt_ref=?1 AND prompt_msg_id IS NULL",
            params![prompt_ref, msg_id],
        );
    }

    /// Latest pending approval for a chat; expired ones are marked expired and skipped.
    pub fn pending_for_chat(&self, chat: &str) -> Option<Approval> {
        let c = self.conn.lock().unwrap();
        let _ = c.execute("UPDATE approvals SET status='expired', decided_at=?2 WHERE chat_id=?1 AND status='pending' AND expires_at <= ?2", params![chat, now_ms()]);
        c.query_row(
            "SELECT proposal_id, chat_id, tool, args, digest, preview, code, prompt_msg_id, status, expires_at
             FROM approvals WHERE chat_id=?1 AND status='pending' ORDER BY created_at DESC LIMIT 1",
            [chat],
            |r| {
                Ok(Approval {
                    proposal_id: r.get(0)?,
                    chat_id: r.get(1)?,
                    tool: r.get(2)?,
                    args: r.get(3)?,
                    digest: r.get(4)?,
                    preview: r.get(5)?,
                    code: r.get(6)?,
                    prompt_msg_id: r.get(7)?,
                    status: r.get(8)?,
                    expires_at: r.get(9)?,
                })
            },
        )
        .optional()
        .unwrap_or(None) // fail closed: unreadable state means nothing is approvable
    }

    /// Atomic compare-and-set; true only if exactly this row moved `from` -> `to`.
    pub fn transition(
        &self,
        proposal_id: &str,
        chat: &str,
        from: &str,
        to: &str,
        result: Option<&str>,
    ) -> bool {
        let c = self.conn.lock().unwrap();
        let expiry_guard = if from == "pending" {
            now_ms()
        } else {
            i64::MIN
        };
        c.execute(
            "UPDATE approvals SET status=?4, decided_at=?5, result=COALESCE(?6, result)
             WHERE proposal_id=?1 AND chat_id=?2 AND status=?3 AND expires_at > ?7",
            params![proposal_id, chat, from, to, now_ms(), result, expiry_guard],
        )
        .map(|n| n == 1)
        .unwrap_or(false)
    }

    /// After a gateway restart nothing in flight is trusted: pending -> cancelled,
    /// approved-but-unconfirmed -> uncertain (never re-executed).
    pub fn recover_on_start(&self) -> (usize, usize) {
        let c = self.conn.lock().unwrap();
        let now = now_ms();
        let p = c.execute("UPDATE approvals SET status='cancelled_restart', decided_at=?1 WHERE status='pending'", [now]).unwrap_or(0);
        let u = c
            .execute(
                "UPDATE approvals SET status='uncertain', decided_at=?1 WHERE status='approved'",
                [now],
            )
            .unwrap_or(0);
        (p, u)
    }

    pub fn record_turn(&self, m: &TurnMetric) {
        let c = self.conn.lock().unwrap();
        let _ = c.execute(
            "INSERT INTO turn_metrics(at, route, status, debounce_ms, queue_ms, model_ms, tool_ms, total_ms) VALUES (?1,?2,?3,?4,?5,?6,?7,?8)",
            params![now_ms(), m.route, m.status, m.debounce_ms, m.queue_ms, m.model_ms, m.tool_ms, m.total_ms],
        );
    }

    /// Human-readable summary for `clawcore status`.
    pub fn report(&self) -> Result<String, String> {
        let c = self.conn.lock().unwrap();
        let mut out = String::new();
        let mut routes = c.prepare("SELECT route, total_ms FROM turn_metrics WHERE status='ok' ORDER BY route, total_ms").map_err(|e| e.to_string())?;
        let rows: Vec<(String, i64)> = routes
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .map_err(|e| e.to_string())?
            .filter_map(Result::ok)
            .collect();
        out.push_str(
            "end-to-end turn latency (status=ok, from first debounced message to reply):\n",
        );
        let mut i = 0;
        while i < rows.len() {
            let route = &rows[i].0;
            let v: Vec<i64> = rows[i..]
                .iter()
                .take_while(|r| &r.0 == route)
                .map(|r| r.1)
                .collect();
            let pct = |p: f64| v[((v.len() as f64 - 1.0) * p).round() as usize];
            out.push_str(&format!(
                "  {route:<8} n={:<5} p50={}ms p95={}ms\n",
                v.len(),
                pct(0.5),
                pct(0.95)
            ));
            i += v.len();
        }
        let mut st = c
            .prepare("SELECT status, COUNT(*) FROM turn_metrics GROUP BY status")
            .map_err(|e| e.to_string())?;
        for r in st
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))
            .map_err(|e| e.to_string())?
            .flatten()
        {
            out.push_str(&format!("  turns {}: {}\n", r.0, r.1));
        }
        let mut ap = c
            .prepare("SELECT status, COUNT(*) FROM approvals GROUP BY status")
            .map_err(|e| e.to_string())?;
        for r in ap
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))
            .map_err(|e| e.to_string())?
            .flatten()
        {
            out.push_str(&format!("  approvals {}: {}\n", r.0, r.1));
        }
        Ok(out)
    }

    pub fn backup(&self, dest: &Path) -> Result<(), String> {
        let c = self.conn.lock().unwrap();
        c.execute("VACUUM INTO ?1", [dest.to_string_lossy()])
            .map(|_| ())
            .map_err(|e| e.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn approval(id: &str, chat: &str, ttl_ms: i64) -> Approval {
        Approval {
            proposal_id: id.into(),
            chat_id: chat.into(),
            tool: "save_note".into(),
            args: "{}".into(),
            digest: "d".into(),
            preview: "p".into(),
            code: "ABC234".into(),
            prompt_msg_id: None,
            status: "pending".into(),
            expires_at: now_ms() + ttl_ms,
        }
    }

    #[test]
    fn approval_lifecycle_is_one_time_and_chat_bound() {
        let dir = tempfile::tempdir().unwrap();
        let s = Store::open(&dir.path().join("g.db")).unwrap();
        s.insert_approval(&approval("p1", "c1", 60_000), "ref1")
            .unwrap();
        s.set_prompt_msg_id("ref1", "wa-1");
        assert_eq!(
            s.pending_for_chat("c1").unwrap().prompt_msg_id.as_deref(),
            Some("wa-1")
        );
        assert!(s.pending_for_chat("c2").is_none());
        assert!(
            !s.transition("p1", "c2", "pending", "approved", None),
            "wrong chat"
        );
        assert!(s.transition("p1", "c1", "pending", "approved", None));
        assert!(
            !s.transition("p1", "c1", "pending", "approved", None),
            "duplicate approval"
        );
        assert!(s.pending_for_chat("c1").is_none());
    }

    #[test]
    fn expiry_supersede_and_restart_fail_closed() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("g.db");
        let s = Store::open(&path).unwrap();
        s.insert_approval(&approval("old", "c1", -1), "r0").unwrap();
        assert!(s.pending_for_chat("c1").is_none(), "expired is not pending");
        assert!(
            !s.transition("old", "c1", "pending", "approved", None),
            "expired cannot approve"
        );
        s.insert_approval(&approval("a", "c1", 60_000), "r1")
            .unwrap();
        s.insert_approval(&approval("b", "c1", 60_000), "r2")
            .unwrap();
        assert_eq!(s.pending_for_chat("c1").unwrap().proposal_id, "b");
        assert!(
            !s.transition("a", "c1", "pending", "approved", None),
            "superseded"
        );
        s.insert_approval(&approval("c", "c2", 60_000), "r3")
            .unwrap();
        assert!(s.transition("c", "c2", "pending", "approved", None));
        drop(s);
        let s = Store::open(&path).unwrap();
        assert_eq!(s.recover_on_start(), (1, 1));
        assert!(s.pending_for_chat("c1").is_none());
        assert!(!s.transition("b", "c1", "pending", "approved", None));
        assert!(
            !s.transition("c", "c2", "approved", "executed", None),
            "uncertain is never executed"
        );
    }

    #[test]
    fn dedup_and_migration_idempotent() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("g.db");
        let s = Store::open(&path).unwrap();
        assert!(s.mark_seen("c", "m1"));
        assert!(!s.mark_seen("c", "m1"));
        assert!(s.mark_seen("c2", "m1"));
        drop(s);
        Store::open(&path).unwrap();
    }
}
