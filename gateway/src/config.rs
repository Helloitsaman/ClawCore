//! Validated configuration. The gateway validates the whole file; the worker
//! re-reads its own [worker] section. See config/clawcore.example.toml.

use serde::Deserialize;
use std::path::{Path, PathBuf};

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub gateway: Gateway,
    pub bridge: Bridge,
    pub worker: Worker,
    #[serde(skip)]
    pub dir: PathBuf,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Gateway {
    #[serde(default)]
    pub data_dir: String,
    #[serde(default = "d_info")]
    pub log_level: String,
    pub allowed_chats: Vec<String>,
    #[serde(default = "d_1500")]
    pub debounce_ms: u64,
    #[serde(default = "d_5000")]
    pub debounce_max_ms: u64,
    #[serde(default = "d_120000")]
    pub turn_timeout_ms: u64,
    #[serde(default = "d_300")]
    pub approval_ttl_secs: u64,
    #[serde(default = "d_30000")]
    pub tool_exec_timeout_ms: u64,
    #[serde(default = "d_15000")]
    pub ready_timeout_ms: u64,
    #[serde(default = "d_5")]
    pub max_restarts: usize,
    #[serde(default = "d_300")]
    pub restart_window_secs: u64,
    #[serde(default = "d_7")]
    pub dedup_retention_days: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Bridge {
    pub command: Vec<String>,
    #[serde(default)]
    pub cwd: String,
    #[serde(default = "d_sim")]
    pub adapter: String,
    #[serde(default = "d_24")]
    pub media_retention_hours: u64,
    #[serde(default = "d_20mb")]
    pub max_media_bytes: u64,
}

#[derive(Debug, Deserialize)]
pub struct Worker {
    pub command: Vec<String>,
    #[serde(default)]
    pub cwd: String,
    pub provider: String,
    // remaining keys belong to the worker and are validated there
    #[serde(flatten)]
    pub _rest: toml::Table,
}

fn d_info() -> String {
    "info".into()
}
fn d_sim() -> String {
    "sim".into()
}
fn d_1500() -> u64 {
    1500
}
fn d_5000() -> u64 {
    5000
}
fn d_120000() -> u64 {
    120_000
}
fn d_300() -> u64 {
    300
}
fn d_30000() -> u64 {
    30_000
}
fn d_15000() -> u64 {
    15_000
}
fn d_5() -> usize {
    5
}
fn d_7() -> u64 {
    7
}
fn d_24() -> u64 {
    24
}
fn d_20mb() -> u64 {
    20 * 1024 * 1024
}

impl Config {
    pub fn load(path: &Path) -> Result<Config, String> {
        let text = std::fs::read_to_string(path)
            .map_err(|e| format!("cannot read config {}: {e}", path.display()))?;
        let mut cfg: Config =
            toml::from_str(&text).map_err(|e| format!("invalid config {}: {e}", path.display()))?;
        cfg.dir = path
            .canonicalize()
            .map_err(|e| e.to_string())?
            .parent()
            .unwrap()
            .to_path_buf();
        cfg.validate()?;
        Ok(cfg)
    }

    fn validate(&self) -> Result<(), String> {
        let g = &self.gateway;
        if g.allowed_chats.is_empty() {
            return Err("gateway.allowed_chats is empty: add the chat IDs allowed to talk to the assistant (e.g. \"sim:me\" or \"wa:<number>@s.whatsapp.net\")".into());
        }
        if g.debounce_ms > g.debounce_max_ms || g.debounce_max_ms > 60_000 {
            return Err("need gateway.debounce_ms <= gateway.debounce_max_ms <= 60000".into());
        }
        if g.turn_timeout_ms < 1000 || g.approval_ttl_secs < 10 || g.approval_ttl_secs > 86_400 {
            return Err(
                "gateway.turn_timeout_ms must be >= 1000 and approval_ttl_secs in 10..=86400"
                    .into(),
            );
        }
        if !["error", "warn", "info", "debug"].contains(&g.log_level.as_str()) {
            return Err("gateway.log_level must be error|warn|info|debug".into());
        }
        if !["sim", "whatsapp"].contains(&self.bridge.adapter.as_str()) {
            return Err("bridge.adapter must be \"sim\" or \"whatsapp\"".into());
        }
        if self.bridge.command.is_empty() || self.worker.command.is_empty() {
            return Err("bridge.command and worker.command must not be empty".into());
        }
        if !["fake", "anthropic", "openai_compatible"].contains(&self.worker.provider.as_str()) {
            return Err("worker.provider must be fake, anthropic, or openai_compatible".into());
        }
        Ok(())
    }

    pub fn data_dir(&self) -> PathBuf {
        if self.gateway.data_dir.is_empty() {
            dirs::data_local_dir()
                .unwrap_or_else(std::env::temp_dir)
                .join("ClawCore")
        } else {
            self.dir.join(&self.gateway.data_dir)
        }
    }

    pub fn media_dir(&self) -> PathBuf {
        self.data_dir().join("media")
    }

    /// Resolve a command's program: paths containing a separator are relative to
    /// the config file; bare names are looked up on PATH by the OS.
    pub fn resolve_program(&self, program: &str) -> PathBuf {
        if !(program.contains('/') || program.contains('\\')) {
            return PathBuf::from(program);
        }
        let p = self.dir.join(program);
        if cfg!(windows) && p.extension().is_none() && p.with_extension("exe").exists() {
            return p.with_extension("exe");
        }
        p
    }

    pub fn resolve_cwd(&self, cwd: &str) -> Option<PathBuf> {
        (!cwd.is_empty()).then(|| self.dir.join(cwd))
    }
}
