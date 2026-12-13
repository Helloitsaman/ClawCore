//! Routing hub and per-chat actors.
//!
//! Each chat is a single task owning its state (debounce buffer, active turn,
//! queue, executing action), so turns in one chat never overlap and chats never
//! block each other. Every terminal state goes through `finish`, which stops
//! the typing indicator and cleans up media.

use crate::approval::{self, Decision};
use crate::child::{self, Handle};
use crate::config::Config;
use crate::log::redact;
use crate::protocol::{Envelope, new_id};
use crate::store::{Approval, Store, TurnMetric, now_ms};
use crate::{debug, error, info, warn};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{mpsc, watch};
use tokio::time::{Instant, sleep_until};

const MAX_REPLY_CHARS: usize = 8000;

pub struct Ctx {
    pub store: Arc<Store>,
    pub bridge: Handle,
    pub worker: Handle,
    pub media_dir: PathBuf,
    pub debounce: Duration,
    pub debounce_max: Duration,
    pub turn_timeout: Duration,
    pub exec_timeout: Duration,
    pub approval_ttl_ms: i64,
    /// turns in flight across all chats (the UI confirms before stopping them)
    pub active_turns: std::sync::atomic::AtomicUsize,
}

#[derive(Debug, Clone)]
pub struct Inbound {
    pub message_id: String,
    pub sender: String,
    pub text: String,
    pub reply_to: Option<String>,
    pub media: Option<Value>,
    pub received: Instant,
}

#[derive(Debug)]
pub enum ChatIn {
    Inbound(Inbound),
    Typing,
    Worker(Envelope),
    WorkerDown,
}

/// `control`: the caller is a local parent process (the desktop UI). stdin carries
/// NDJSON control commands and stdout carries NDJSON events instead of the
/// human simulator console. Only the parent holds these pipes.
pub async fn run(
    cfg: Config,
    config_path: PathBuf,
    store: Arc<Store>,
    control: bool,
) -> Result<(), String> {
    let data = cfg.data_dir();
    let media_dir = cfg.media_dir();
    for d in [data.join("bridge"), data.join("worker"), media_dir.clone()] {
        std::fs::create_dir_all(&d).map_err(|e| format!("cannot create {}: {e}", d.display()))?;
    }
    let media_dir = media_dir.canonicalize().map_err(|e| e.to_string())?;
    let g = &cfg.gateway;
    let (ev_tx, mut ev_rx) = mpsc::channel(1024);
    let (sd_tx, sd_rx) = watch::channel(false);
    let restart = |name, program: &str, args: Vec<String>, cwd: &str, ready| child::Spec {
        name,
        program: cfg.resolve_program(program),
        args,
        cwd: cfg.resolve_cwd(cwd),
        ready_type: ready,
        ready_timeout: Duration::from_millis(g.ready_timeout_ms),
        max_restarts: g.max_restarts,
        restart_window: Duration::from_secs(g.restart_window_secs),
    };
    let mut bargs: Vec<String> = cfg.bridge.command[1..].to_vec();
    bargs.extend([
        "--adapter".into(),
        cfg.bridge.adapter.clone(),
        "--data-dir".into(),
        data.join("bridge").display().to_string(),
        "--media-dir".into(),
        media_dir.display().to_string(),
        "--media-retention-hours".into(),
        cfg.bridge.media_retention_hours.to_string(),
        "--max-media-bytes".into(),
        cfg.bridge.max_media_bytes.to_string(),
        "--allow".into(),
        g.allowed_chats.join(","),
    ]);
    let mut wargs: Vec<String> = cfg.worker.command[1..].to_vec();
    wargs.extend([
        "--config".into(),
        config_path.display().to_string(),
        "--data-dir".into(),
        data.join("worker").display().to_string(),
        "--media-dir".into(),
        media_dir.display().to_string(),
    ]);
    let (bridge, bt) = child::spawn(
        restart(
            "bridge",
            &cfg.bridge.command[0],
            bargs,
            &cfg.bridge.cwd,
            "bridge.ready",
        ),
        ev_tx.clone(),
        sd_rx.clone(),
    );
    let (worker, wt) = child::spawn(
        restart(
            "worker",
            &cfg.worker.command[0],
            wargs,
            &cfg.worker.cwd,
            "worker.ready",
        ),
        ev_tx.clone(),
        sd_rx.clone(),
    );

    let ctx = Arc::new(Ctx {
        store: store.clone(),
        bridge: bridge.clone(),
        worker: worker.clone(),
        media_dir: media_dir.clone(),
        debounce: Duration::from_millis(g.debounce_ms),
        debounce_max: Duration::from_millis(g.debounce_max_ms),
        turn_timeout: Duration::from_millis(g.turn_timeout_ms),
        exec_timeout: Duration::from_millis(g.tool_exec_timeout_ms),
        approval_ttl_ms: g.approval_ttl_secs as i64 * 1000,
        active_turns: Default::default(),
    });
    let sim = cfg.bridge.adapter == "sim";
    let (con_tx, mut con_rx) = mpsc::channel::<String>(64);
    let console = sim || control;
    if console {
        // dedicated thread: blocking stdin reads must not hold a runtime worker
        std::thread::spawn(move || {
            for line in std::io::stdin().lines() {
                let Ok(l) = line else { break };
                if con_tx.blocking_send(l).is_err() {
                    break;
                }
            }
        });
        if !control {
            println!(
                "ClawCore simulator. Type a message (\"@name text\" for another chat, \"^text\" to reply to the last bot message, /quit to exit)."
            );
        }
    } else {
        drop(con_tx);
    }

    let mut hub = Hub {
        ctx,
        allowed: g.allowed_chats.clone(),
        chats: HashMap::new(),
        last_out: HashMap::new(),
        control,
        sim,
        link: json!({"state": if sim { "simulator" } else { "starting" }}),
    };
    let status_path = data.join("status.json");
    let mut status_tick = tokio::time::interval(Duration::from_secs(if control { 1 } else { 5 }));
    loop {
        tokio::select! {
            Some((name, ev)) = ev_rx.recv() => hub.on_child(name, ev),
            line = con_rx.recv(), if console => match line {
                Some(l) if control => if !hub.on_control(&l) { break },
                Some(l) if l.trim() == "/quit" => break,
                Some(l) => hub.on_console(&l),
                None => break,
            },
            _ = status_tick.tick() => hub.write_status(&status_path),
            _ = tokio::signal::ctrl_c() => break,
        }
    }
    info!("gateway_shutdown");
    let _ = sd_tx.send(true);
    let _ = tokio::time::timeout(Duration::from_secs(10), async {
        let _ = bt.await;
        let _ = wt.await;
    })
    .await;
    hub.write_status(&status_path);
    Ok(())
}

struct Hub {
    ctx: Arc<Ctx>,
    allowed: Vec<String>,
    chats: HashMap<String, mpsc::Sender<ChatIn>>,
    last_out: HashMap<String, String>,
    control: bool,
    sim: bool,
    /// last bridge link status (no secrets: state and the linked account's chat ID)
    link: Value,
}

impl Hub {
    /// One NDJSON event to the controlling parent. Unused outside control mode.
    fn emit(&self, kind: &str, payload: Value) {
        if self.control {
            let mut v = json!({"version": 1, "type": kind, "timestamp": now_ms()});
            v["payload"] = payload;
            println!("{v}");
        }
    }

    /// Control commands from the parent process. Returns false to shut down.
    fn on_control(&mut self, line: &str) -> bool {
        let v: Value = match serde_json::from_str(line) {
            Ok(v) => v,
            Err(_) => {
                warn!("control_invalid");
                return true;
            }
        };
        match v["type"].as_str() {
            Some("shutdown") => return false,
            Some("console") if self.sim => {
                if let Some(l) = v["line"].as_str() {
                    self.on_console(l);
                }
            }
            Some("console") => self.emit(
                "control.error",
                json!({"message": "the simulator console needs bridge.adapter = \"sim\""}),
            ),
            _ => warn!("control_unknown"),
        }
        true
    }

    fn chat(&mut self, chat: &str) -> &mpsc::Sender<ChatIn> {
        self.chats.entry(chat.to_string()).or_insert_with(|| {
            let (tx, rx) = mpsc::channel(256);
            tokio::spawn(Chat::new(chat.to_string(), self.ctx.clone()).run(rx));
            tx
        })
    }

    fn deliver(&mut self, chat: &str, msg: ChatIn) {
        if self.chat(chat).try_send(msg).is_err() {
            warn!("chat_queue_full", "chat" => redact(chat));
        }
    }

    fn on_child(&mut self, name: &'static str, ev: child::Event) {
        match (name, ev) {
            (_, child::Event::Ready(env)) => {
                info!("child_ready_payload", "child" => name, "payload" => Value::Object(env.payload))
            }
            ("worker", child::Event::Down) => {
                for tx in self.chats.values() {
                    let _ = tx.try_send(ChatIn::WorkerDown);
                }
            }
            (_, child::Event::Down) => warn!("child_down", "child" => name),
            (_, child::Event::Failed) => error!("child_failed", "child" => name),
            ("bridge", child::Event::Message(env)) => self.on_bridge(env),
            (_, child::Event::Message(env)) => self.on_worker(env),
        }
    }

    fn on_bridge(&mut self, env: Envelope) {
        let chat = env.chat_id.clone().unwrap_or_default();
        match env.kind.as_str() {
            "message.inbound" => {
                if !self.allowed.contains(&chat) {
                    warn!("chat_rejected", "chat" => redact(&chat));
                    return;
                }
                let Some(mid) = env
                    .str("message_id")
                    .filter(|m| !m.is_empty() && m.len() <= 128)
                else {
                    warn!("inbound_invalid", "reason" => "message_id");
                    return;
                };
                if !self.ctx.store.mark_seen(&chat, mid) {
                    info!("inbound_duplicate", "chat" => redact(&chat));
                    return;
                }
                let media = env
                    .payload
                    .get("media")
                    .filter(|m| m.is_object())
                    .and_then(|m| self.validate_media(m));
                let text: String = env.str("text").unwrap_or("").chars().take(16_000).collect();
                if text.trim().is_empty() && media.is_none() {
                    return;
                }
                let msg = Inbound {
                    message_id: mid.to_string(),
                    sender: env.str("sender").unwrap_or("").to_string(),
                    text,
                    reply_to: env.str("reply_to").map(str::to_string),
                    media,
                    received: Instant::now(),
                };
                debug!("inbound", "chat" => redact(&chat), "len" => msg.text.len());
                self.deliver(&chat, ChatIn::Inbound(msg));
            }
            "presence.typing"
                if self.allowed.contains(&chat) && env.str("state") == Some("composing") =>
            {
                self.deliver(&chat, ChatIn::Typing)
            }
            "presence.typing" => {}
            "delivery.status" => {
                if let (Some(r), Some(m)) = (env.str("ref"), env.str("message_id")) {
                    self.ctx.store.set_prompt_msg_id(r, m);
                }
                if env.str("status") == Some("failed") {
                    warn!("delivery_failed", "chat" => redact(&chat), "error" => env.str("error"));
                }
            }
            "sim.outbound" => {
                if let Some(m) = env.str("message_id") {
                    self.last_out.insert(chat.clone(), m.to_string());
                }
                if self.control {
                    self.emit(
                        "sim.outbound",
                        json!({"chat_id": chat, "text": env.str("text").unwrap_or("")}),
                    );
                } else {
                    println!("[{chat}] bot: {}", env.str("text").unwrap_or(""));
                }
            }
            "bridge.status" => {
                let state = env.str("state").unwrap_or("");
                self.link = json!({"state": state, "account": env.str("account")});
                if state == "pairing_required" {
                    error!("bridge_not_paired", "hint" => "run `clawcore pair` to link a WhatsApp account");
                } else {
                    info!("bridge_status", "state" => state);
                }
            }
            "error" => {
                warn!("bridge_error", "code" => env.str("code"), "message" => env.str("message"))
            }
            other => debug!("ipc_unknown_type", "child" => "bridge", "type" => other),
        }
    }

    /// Media must be a regular file inside the managed media dir (no traversal or
    /// symlink escape). Invalid media is dropped, never passed on.
    fn validate_media(&self, m: &Value) -> Option<Value> {
        let path = PathBuf::from(m.get("path")?.as_str()?);
        let ok = path
            .canonicalize()
            .ok()
            .filter(|p| p.starts_with(&self.ctx.media_dir) && p.is_file());
        match ok {
            Some(p) => {
                let mut m = m.clone();
                m["path"] = json!(p.display().to_string());
                Some(m)
            }
            None => {
                warn!("media_rejected", "reason" => "path outside media dir or missing");
                None
            }
        }
    }

    fn on_worker(&mut self, env: Envelope) {
        match env.kind.as_str() {
            "turn.progress" | "turn.result" | "tool.result" => match env.chat_id.clone() {
                Some(c) if self.chats.contains_key(&c) => self.deliver(&c, ChatIn::Worker(env)),
                _ => warn!("worker_unroutable", "type" => env.kind),
            },
            "error" => {
                warn!("worker_error", "code" => env.str("code"), "message" => env.str("message"))
            }
            other => debug!("ipc_unknown_type", "child" => "worker", "type" => other),
        }
    }

    /// Simulator console: drives the Go sim adapter through `sim.inject`.
    fn on_console(&mut self, line: &str) {
        let mut rest = line.trim();
        let mut chat = "sim:me".to_string();
        if let Some(r) = rest.strip_prefix('@') {
            let (name, tail) = r.split_once(' ').unwrap_or((r, ""));
            chat = format!("sim:{name}");
            rest = tail.trim();
        }
        let mut p = json!({"chat_id": chat, "sender": chat, "text": rest});
        if let Some(t) = rest.strip_prefix('^') {
            p["text"] = json!(t.trim());
            p["reply_to"] = json!(self.last_out.get(&chat));
        } else if let Some(raw) = rest.strip_prefix("!raw ") {
            p = json!({"raw": raw});
        } else if let Some(t) = rest.strip_prefix("!dup ") {
            p["text"] = json!(t);
            p["duplicate"] = json!(true);
        } else if rest == "!typing" {
            p["typing"] = json!(true);
        } else if rest == "!crash" {
            p = json!({"crash": true});
        } else if let Some(t) = rest.strip_prefix("!media ") {
            let (file, text) = t.split_once(' ').unwrap_or((t, ""));
            p["media_file"] = json!(file);
            p["text"] = json!(text);
        }
        if !self.ctx.bridge.send(Envelope::new("sim.inject", None, p)) {
            if self.control {
                self.emit(
                    "control.error",
                    json!({"message": "the bridge is not running"}),
                );
            } else {
                println!("(bridge is not running)");
            }
        }
    }

    fn write_status(&self, path: &PathBuf) {
        let child = |h: &Handle| json!({"state": *h.state.borrow(), "restarts": h.restarts.load(std::sync::atomic::Ordering::Relaxed), "pid": h.pid.load(std::sync::atomic::Ordering::Relaxed)});
        let s = json!({
            "pid": std::process::id(),
            "updated_at_ms": now_ms(),
            "children": {"bridge": child(&self.ctx.bridge), "worker": child(&self.ctx.worker)},
            "chats": self.chats.len(),
            "active_turns": self.ctx.active_turns.load(std::sync::atomic::Ordering::Relaxed),
            "link": self.link,
        });
        let tmp = path.with_extension("tmp");
        if std::fs::write(&tmp, s.to_string()).is_ok() {
            let _ = std::fs::rename(&tmp, path);
        }
        self.emit("status", s);
    }
}

struct Active {
    turn_id: String,
    started: Instant,
    deadline: Instant,
    debounce_ms: i64,
    queue_ms: i64,
    progress_sent: bool,
    media: Vec<String>,
}

struct Chat {
    id: String,
    ctx: Arc<Ctx>,
    buf: Vec<Inbound>,
    first_at: Option<Instant>,
    deadline: Option<Instant>,
    active: Option<Active>,
    queue: Vec<Inbound>,
    executing: Option<(String, Instant)>,
}

impl Chat {
    fn new(id: String, ctx: Arc<Ctx>) -> Chat {
        Chat {
            id,
            ctx,
            buf: vec![],
            first_at: None,
            deadline: None,
            active: None,
            queue: vec![],
            executing: None,
        }
    }

    // shortcut: idle chat actors live for the process lifetime; fine for a personal
    // allowlist of a few chats. Add idle eviction if allowlists grow large.
    async fn run(mut self, mut rx: mpsc::Receiver<ChatIn>) {
        let far = Instant::now() + Duration::from_secs(86_400 * 365);
        let mut presence = tokio::time::interval(Duration::from_secs(8));
        presence.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            let debounce_at = self.deadline.filter(|_| self.active.is_none());
            let turn_at = self.active.as_ref().map(|a| a.deadline);
            let exec_at = self.executing.as_ref().map(|e| e.1);
            tokio::select! {
                m = rx.recv() => match m {
                    None => break,
                    Some(ChatIn::Inbound(m)) => self.on_inbound(m),
                    Some(ChatIn::Typing) => self.extend_debounce(),
                    Some(ChatIn::Worker(env)) => self.on_worker(env),
                    Some(ChatIn::WorkerDown) => self.on_worker_down(),
                },
                _ = sleep_until(debounce_at.unwrap_or(far)), if debounce_at.is_some() => {
                    self.start_turn();
                    presence.reset(); // next refresh 8s after the turn's initial "composing"
                }
                _ = sleep_until(turn_at.unwrap_or(far)), if turn_at.is_some() => self.on_turn_timeout(),
                _ = sleep_until(exec_at.unwrap_or(far)), if exec_at.is_some() => self.on_exec_timeout(),
                _ = presence.tick(), if self.active.is_some() => self.presence("composing"),
            }
        }
    }

    fn send_text(&self, text: &str) -> String {
        let text: String = text.chars().take(MAX_REPLY_CHARS).collect();
        let env = Envelope::new("message.send", Some(&self.id), json!({"text": text}));
        let id = env.id.clone();
        if !self.ctx.bridge.send(env) {
            warn!("reply_dropped", "chat" => redact(&self.id), "reason" => "bridge down or busy");
        }
        id
    }

    fn presence(&self, state: &str) {
        info!("presence_set", "chat" => redact(&self.id), "state" => state);
        self.ctx.bridge.send(Envelope::new(
            "presence.set",
            Some(&self.id),
            json!({"state": state}),
        ));
    }

    fn on_inbound(&mut self, m: Inbound) {
        let norm = m.text.trim().to_lowercase();
        if norm == "/cancel" || norm == "cancel" || norm == "stop" {
            return self.cancel();
        }
        let pending = self.ctx.store.pending_for_chat(&self.id);
        match approval::decide(&m.text, m.reply_to.as_deref(), pending.as_ref()) {
            Decision::Approve => return self.approve(pending.expect("approve implies pending")),
            Decision::Deny => {
                let p = pending.expect("deny implies pending");
                if self
                    .ctx
                    .store
                    .transition(&p.proposal_id, &self.id, "pending", "denied", None)
                {
                    info!("approval_denied", "chat" => redact(&self.id));
                    self.send_text("Okay, cancelled. Nothing was done.");
                }
                return;
            }
            Decision::Stale => {
                self.send_text("No pending action matches that. It may have expired, been replaced, or already been handled.");
                return;
            }
            Decision::Unrelated => {}
        }
        if self.active.is_some() {
            self.queue.push(m);
            return;
        }
        self.buffer(m);
    }

    fn buffer(&mut self, m: Inbound) {
        let now = Instant::now();
        let first = *self.first_at.get_or_insert(now);
        self.buf.push(m);
        self.deadline = Some((now + self.ctx.debounce).min(first + self.ctx.debounce_max));
    }

    fn extend_debounce(&mut self) {
        if let (Some(first), None, false) = (self.first_at, &self.active, self.buf.is_empty()) {
            self.deadline =
                Some((Instant::now() + self.ctx.debounce).min(first + self.ctx.debounce_max));
        }
    }

    fn start_turn(&mut self) {
        let msgs = std::mem::take(&mut self.buf);
        self.deadline = None;
        let first_at = self.first_at.take().unwrap_or_else(Instant::now);
        let media: Vec<String> = msgs
            .iter()
            .filter_map(|m| m.media.as_ref()?.get("path")?.as_str().map(str::to_string))
            .collect();
        if !self.ctx.worker.is_up() {
            self.send_text("The assistant is restarting. Please send that again in a moment.");
            self.cleanup_media(&media);
            return;
        }
        let now = Instant::now();
        let earliest = msgs.iter().map(|m| m.received).min().unwrap_or(now);
        let turn_id = new_id();
        let payload = json!({
            "turn_id": turn_id,
            "messages": msgs.iter().map(|m| json!({
                "message_id": m.message_id, "sender": m.sender, "text": m.text,
                "reply_to": m.reply_to, "media": m.media,
            })).collect::<Vec<_>>(),
        });
        if !self
            .ctx
            .worker
            .send(Envelope::new("turn.request", Some(&self.id), payload))
        {
            self.send_text("The assistant is busy. Please try again in a moment.");
            self.cleanup_media(&media);
            return;
        }
        self.presence("composing");
        self.ctx
            .active_turns
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        self.active = Some(Active {
            turn_id,
            started: now,
            deadline: now + self.ctx.turn_timeout,
            debounce_ms: now.duration_since(first_at).as_millis() as i64,
            queue_ms: first_at.saturating_duration_since(earliest).as_millis() as i64,
            progress_sent: false,
            media,
        });
    }

    fn on_worker(&mut self, env: Envelope) {
        let current = self.active.as_ref().map(|a| a.turn_id.as_str());
        match env.kind.as_str() {
            "turn.progress" if env.str("turn_id") == current && current.is_some() => {
                let a = self.active.as_mut().unwrap();
                if !a.progress_sent {
                    a.progress_sent = true;
                    if let Some(t) = env.str("text") {
                        self.send_text(t);
                    }
                }
            }
            "turn.result" if env.str("turn_id") == current && current.is_some() => {
                let a = self.active.take().unwrap();
                if let Some(t) = env.str("text").filter(|t| !t.trim().is_empty()) {
                    self.send_text(t);
                }
                if let Some(p) = env.payload.get("proposal").filter(|p| p.is_object()) {
                    self.store_proposal(p);
                }
                let m = env.payload.get("metrics").cloned().unwrap_or(json!({}));
                let ms = |k: &str| m.get(k).and_then(Value::as_i64).unwrap_or(0);
                let route = m
                    .get("route")
                    .and_then(Value::as_str)
                    .unwrap_or("unknown")
                    .to_string();
                self.finish(
                    a,
                    env.str("status").unwrap_or("error"),
                    &route,
                    ms("model_ms"),
                    ms("tool_ms"),
                );
            }
            "tool.result" => {
                let pid = env.str("proposal_id").unwrap_or("");
                if self.executing.as_ref().map(|e| e.0.as_str()) != Some(pid) {
                    warn!("tool_result_unexpected", "chat" => redact(&self.id));
                    return;
                }
                self.executing = None;
                let ok = env.payload.get("ok").and_then(Value::as_bool) == Some(true);
                let text = env.str("text").unwrap_or("");
                self.ctx.store.transition(
                    pid,
                    &self.id,
                    "approved",
                    if ok { "executed" } else { "failed" },
                    Some(text),
                );
                info!("approval_executed", "chat" => redact(&self.id), "ok" => ok);
                self.send_text(if text.is_empty() {
                    if ok { "Done." } else { "That action failed." }
                } else {
                    text
                });
            }
            _ => debug!("stale_worker_event", "type" => env.kind),
        }
    }

    fn store_proposal(&mut self, p: &Value) {
        let s = |k: &str| p.get(k).and_then(Value::as_str).unwrap_or("").to_string();
        let (pid, tool, digest, preview) = (s("proposal_id"), s("tool"), s("digest"), s("preview"));
        let args = p.get("args").cloned().unwrap_or(Value::Null);
        let valid = !pid.is_empty()
            && pid.len() <= 128
            && !tool.is_empty()
            && args.is_object()
            && preview.len() <= 1000;
        if !valid || approval::digest(&tool, &args) != digest {
            warn!("proposal_rejected", "chat" => redact(&self.id), "reason" => "invalid or digest mismatch");
            self.send_text("I couldn't prepare that action safely, so nothing was done.");
            return;
        }
        let code = approval::new_code();
        let ttl_min = (self.ctx.approval_ttl_ms / 60_000).max(1);
        let text = format!(
            "Approval needed: {preview}\n\nReply to this message with \"yes\" to approve or \"no\" to cancel, or send \"approve {code}\". Expires in {ttl_min} min."
        );
        let env = Envelope::new("message.send", Some(&self.id), json!({"text": text}));
        let a = Approval {
            proposal_id: pid,
            chat_id: self.id.clone(),
            tool,
            args: args.to_string(),
            digest,
            preview,
            code,
            prompt_msg_id: None,
            status: "pending".into(),
            expires_at: now_ms() + self.ctx.approval_ttl_ms,
        };
        if let Err(e) = self.ctx.store.insert_approval(&a, &env.id) {
            error!("approval_store_failed", "error" => e);
            self.send_text("I couldn't record that action for approval, so nothing was done.");
            return;
        }
        info!("approval_requested", "chat" => redact(&self.id), "tool" => a.tool);
        if !self.ctx.bridge.send(env) {
            warn!("reply_dropped", "chat" => redact(&self.id));
        }
    }

    fn approve(&mut self, p: Approval) {
        if self.executing.is_some() {
            self.send_text("Another approved action is still running; try again when it finishes.");
            return;
        }
        if !self.ctx.worker.is_up() {
            self.send_text("The assistant is restarting, so nothing was run. Please ask again.");
            return;
        }
        if !self
            .ctx
            .store
            .transition(&p.proposal_id, &self.id, "pending", "approved", None)
        {
            self.send_text("That approval expired or was already used. Nothing was run.");
            return;
        }
        let args: Value = serde_json::from_str(&p.args).unwrap_or(Value::Null);
        let env = Envelope::new(
            "tool.execute",
            Some(&self.id),
            json!({"proposal_id": p.proposal_id, "tool": p.tool, "args": args, "digest": p.digest}),
        );
        if !self.ctx.worker.send(env) {
            self.ctx.store.transition(
                &p.proposal_id,
                &self.id,
                "approved",
                "failed",
                Some("not delivered"),
            );
            self.send_text("The assistant is busy, so nothing was run. Please ask again.");
            return;
        }
        info!("approval_granted", "chat" => redact(&self.id), "tool" => p.tool);
        self.executing = Some((p.proposal_id, Instant::now() + self.ctx.exec_timeout));
    }

    fn cancel(&mut self) {
        if let Some(a) = self.active.take() {
            self.ctx.worker.send(Envelope::new(
                "turn.cancel",
                Some(&self.id),
                json!({"turn_id": a.turn_id}),
            ));
            self.queue.clear();
            self.send_text("Cancelled.");
            self.finish(a, "cancelled", "unknown", 0, 0);
        } else if !self.buf.is_empty() {
            let media: Vec<String> = self
                .buf
                .drain(..)
                .filter_map(|m| m.media?.get("path")?.as_str().map(str::to_string))
                .collect();
            self.cleanup_media(&media);
            self.deadline = None;
            self.first_at = None;
            self.send_text("Cancelled.");
        } else if let Some(p) = self.ctx.store.pending_for_chat(&self.id) {
            self.ctx
                .store
                .transition(&p.proposal_id, &self.id, "pending", "cancelled", None);
            self.send_text("Pending action cancelled. Nothing was done.");
        } else {
            self.send_text("Nothing to cancel.");
        }
    }

    fn on_turn_timeout(&mut self) {
        if let Some(a) = self.active.take() {
            warn!("turn_timeout", "chat" => redact(&self.id));
            self.ctx.worker.send(Envelope::new(
                "turn.cancel",
                Some(&self.id),
                json!({"turn_id": a.turn_id}),
            ));
            self.send_text("Sorry, that took too long and was stopped.");
            self.finish(a, "timeout", "unknown", 0, 0);
        }
    }

    fn on_exec_timeout(&mut self) {
        if let Some((pid, _)) = self.executing.take() {
            self.ctx
                .store
                .transition(&pid, &self.id, "approved", "uncertain", Some("timeout"));
            self.send_text("The approved action timed out; its outcome is unknown. Please check before retrying.");
        }
    }

    fn on_worker_down(&mut self) {
        if let Some(a) = self.active.take() {
            self.send_text("The assistant restarted while working on that. Please send it again.");
            self.finish(a, "worker_down", "unknown", 0, 0);
        }
        if let Some((pid, _)) = self.executing.take() {
            self.ctx.store.transition(
                &pid,
                &self.id,
                "approved",
                "uncertain",
                Some("worker exited"),
            );
            self.send_text("The assistant restarted during the approved action; its outcome is unknown. Please check before retrying.");
        }
    }

    /// Single exit path for every turn: typing off, media cleaned, metrics
    /// recorded, queued messages released into a fresh debounce window.
    fn finish(&mut self, a: Active, status: &str, route: &str, model_ms: i64, tool_ms: i64) {
        self.presence("paused");
        self.ctx
            .active_turns
            .fetch_sub(1, std::sync::atomic::Ordering::Relaxed);
        self.cleanup_media(&a.media);
        let worker_ms = a.started.elapsed().as_millis() as i64;
        self.ctx.store.record_turn(&TurnMetric {
            route,
            status,
            debounce_ms: a.debounce_ms,
            queue_ms: a.queue_ms,
            model_ms,
            tool_ms,
            total_ms: a.queue_ms + a.debounce_ms + worker_ms,
        });
        info!("turn_finished", "chat" => redact(&self.id), "status" => status, "route" => route,
            "debounce_ms" => a.debounce_ms, "queue_ms" => a.queue_ms, "model_ms" => model_ms,
            "tool_ms" => tool_ms, "worker_ms" => worker_ms, "total_ms" => a.queue_ms + a.debounce_ms + worker_ms);
        for m in std::mem::take(&mut self.queue) {
            self.buffer(m);
        }
    }

    fn cleanup_media(&self, paths: &[String]) {
        for p in paths {
            self.ctx.bridge.send(Envelope::new(
                "media.cleanup",
                Some(&self.id),
                json!({"path": p}),
            ));
        }
    }
}
