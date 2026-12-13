//! Child-process supervisor: spawn, readiness, NDJSON pumping, graceful
//! shutdown, bounded exponential restart with a circuit breaker.
//!
//! Orphan safety: children get piped stdin and exit on EOF, so they stop even
//! if the gateway is killed hard; `kill_on_drop` covers normal exits.

use crate::protocol::{self, Envelope, Line};
use crate::{error, info, warn};
use std::collections::VecDeque;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::Command;
use tokio::sync::{mpsc, watch};

pub struct Spec {
    pub name: &'static str,
    pub program: PathBuf,
    pub args: Vec<String>,
    pub cwd: Option<PathBuf>,
    pub ready_type: &'static str,
    pub ready_timeout: Duration,
    pub max_restarts: usize,
    pub restart_window: Duration,
}

#[derive(Debug)]
pub enum Event {
    Ready(Envelope),
    Message(Envelope),
    Down,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, serde::Serialize)]
pub enum State {
    Starting,
    Up,
    Backoff,
    Failed,
    Stopped,
}

/// Handle used by the hub and chat actors to talk to a child.
#[derive(Clone)]
pub struct Handle {
    tx: mpsc::Sender<Envelope>,
    pub state: watch::Receiver<State>,
    pub restarts: Arc<AtomicU32>,
    pub pid: Arc<AtomicU32>,
}

impl Handle {
    pub fn is_up(&self) -> bool {
        *self.state.borrow() == State::Up
    }

    /// Non-blocking send: the hub never waits on a child. Returns false when the
    /// child is down or its queue is full (backpressure); callers must report it.
    pub fn send(&self, env: Envelope) -> bool {
        if !self.is_up() {
            return false;
        }
        self.tx.try_send(env).is_ok()
    }
}

pub fn spawn(
    spec: Spec,
    events: mpsc::Sender<(&'static str, Event)>,
    shutdown: watch::Receiver<bool>,
) -> (Handle, tokio::task::JoinHandle<()>) {
    let (tx, rx) = mpsc::channel(256);
    let (state_tx, state_rx) = watch::channel(State::Starting);
    let handle = Handle {
        tx,
        state: state_rx,
        restarts: Arc::new(AtomicU32::new(0)),
        pid: Arc::new(AtomicU32::new(0)),
    };
    let h2 = handle.clone();
    let task = tokio::spawn(supervise(spec, rx, events, shutdown, state_tx, h2));
    (handle, task)
}

async fn supervise(
    spec: Spec,
    mut outbox: mpsc::Receiver<Envelope>,
    events: mpsc::Sender<(&'static str, Event)>,
    mut shutdown: watch::Receiver<bool>,
    state: watch::Sender<State>,
    handle: Handle,
) {
    let name = spec.name;
    let mut history: VecDeque<Instant> = VecDeque::new();
    loop {
        let _ = state.send(State::Starting);
        let graceful = run_once(&spec, &mut outbox, &events, &mut shutdown, &state, &handle).await;
        handle.pid.store(0, Ordering::Relaxed);
        let _ = events.send((name, Event::Down)).await;
        while outbox.try_recv().is_ok() {} // never deliver stale requests to a fresh child
        if graceful || *shutdown.borrow() {
            let _ = state.send(State::Stopped);
            return;
        }
        let now = Instant::now();
        history.push_back(now);
        while history
            .front()
            .is_some_and(|t| now.duration_since(*t) > spec.restart_window)
        {
            history.pop_front();
        }
        if history.len() > spec.max_restarts {
            error!("child_circuit_open", "child" => name, "restarts" => history.len(),
                "hint" => "child keeps failing; check its stderr above, fix, then restart clawcore");
            let _ = state.send(State::Failed);
            let _ = events.send((name, Event::Failed)).await;
            let _ = stopped(&mut shutdown).await;
            let _ = state.send(State::Stopped);
            return;
        }
        let backoff = Duration::from_millis((500u64 << history.len().min(6)).min(30_000));
        handle.restarts.fetch_add(1, Ordering::Relaxed);
        warn!("child_restart_scheduled", "child" => name, "backoff_ms" => backoff.as_millis() as u64);
        let _ = state.send(State::Backoff);
        tokio::select! {
            _ = tokio::time::sleep(backoff) => {}
            _ = stopped(&mut shutdown) => { let _ = state.send(State::Stopped); return; }
        }
    }
}

/// Run the child once. Returns true if it ended because we asked it to.
async fn run_once(
    spec: &Spec,
    outbox: &mut mpsc::Receiver<Envelope>,
    events: &mpsc::Sender<(&'static str, Event)>,
    shutdown: &mut watch::Receiver<bool>,
    state: &watch::Sender<State>,
    handle: &Handle,
) -> bool {
    let name = spec.name;
    let mut cmd = Command::new(&spec.program);
    cmd.args(&spec.args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    if let Some(cwd) = &spec.cwd {
        cmd.current_dir(cwd);
    }
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            error!("child_spawn_failed", "child" => name, "program" => spec.program.display().to_string(), "error" => e.to_string());
            return false;
        }
    };
    handle.pid.store(child.id().unwrap_or(0), Ordering::Relaxed);
    let mut stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    let stderr = child.stderr.take().unwrap();

    // stderr: relay child logs verbatim (children log JSON themselves)
    tokio::spawn(async move {
        let mut lines = BufReader::new(stderr).lines();
        while let Ok(Some(l)) = lines.next_line().await {
            eprintln!("{l}");
        }
    });
    // stdout: validated protocol lines only; malformed lines are logged and dropped
    let (in_tx, mut in_rx) = mpsc::channel::<Envelope>(256);
    tokio::spawn(async move {
        let mut r = BufReader::new(stdout);
        loop {
            match protocol::read_capped_line(&mut r).await {
                Ok(Line::Ok(l)) if l.trim().is_empty() => {}
                Ok(Line::Ok(l)) => match protocol::parse_line(&l) {
                    Ok(env) => {
                        if in_tx.send(env).await.is_err() {
                            return;
                        }
                    }
                    Err(e) => warn!("ipc_malformed", "child" => name, "error" => e.to_string()),
                },
                Ok(Line::TooLong) => {
                    warn!("ipc_malformed", "child" => name, "error" => "line too long")
                }
                Ok(Line::Eof) | Err(_) => return,
            }
        }
    });

    // readiness
    let deadline = tokio::time::sleep(spec.ready_timeout);
    tokio::pin!(deadline);
    loop {
        tokio::select! {
            m = in_rx.recv() => match m {
                Some(env) if env.kind == spec.ready_type => {
                    info!("child_ready", "child" => name, "pid" => child.id());
                    let _ = state.send(State::Up);
                    let _ = events.send((name, Event::Ready(env))).await;
                    break;
                }
                Some(env) => { let _ = events.send((name, Event::Message(env))).await; }
                None => { warn!("child_exited_before_ready", "child" => name); let _ = child.wait().await; return false; }
            },
            _ = &mut deadline => {
                error!("child_ready_timeout", "child" => name);
                let _ = child.kill().await;
                return false;
            }
            _ = stopped(shutdown) => { let _ = child.kill().await; return true; }
        }
    }

    loop {
        tokio::select! {
            Some(env) = outbox.recv() => {
                let line = env.to_line() + "\n";
                let ok = tokio::time::timeout(Duration::from_secs(5), async {
                    stdin.write_all(line.as_bytes()).await?;
                    stdin.flush().await
                }).await;
                if !matches!(ok, Ok(Ok(()))) {
                    error!("child_write_failed", "child" => name);
                    let _ = child.kill().await;
                    return false;
                }
            }
            m = in_rx.recv() => match m {
                Some(env) => { let _ = events.send((name, Event::Message(env))).await; }
                None => {
                    let status = tokio::time::timeout(Duration::from_secs(5), child.wait()).await;
                    warn!("child_exited", "child" => name, "status" => format!("{status:?}"));
                    let _ = child.kill().await;
                    return false;
                }
            },
            _ = stopped(shutdown) => {
                let bye = Envelope::new("shutdown", None, serde_json::json!({})).to_line() + "\n";
                let _ = stdin.write_all(bye.as_bytes()).await;
                let _ = stdin.flush().await;
                drop(stdin);
                if tokio::time::timeout(Duration::from_secs(5), child.wait()).await.is_err() {
                    warn!("child_kill_after_shutdown_timeout", "child" => name);
                    let _ = child.kill().await;
                }
                info!("child_stopped", "child" => name);
                return true;
            }
        }
    }
}

/// Resolves once shutdown is requested (wrapped so no watch guard is held across awaits).
async fn stopped(rx: &mut watch::Receiver<bool>) {
    let _ = rx.wait_for(|s| *s).await;
}
