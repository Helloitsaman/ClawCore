mod approval;
mod child;
mod config;
mod hub;
mod log;
mod protocol;
mod store;

use config::Config;
use std::path::PathBuf;
use std::sync::Arc;

const USAGE: &str = "usage: clawcore <command> [--config PATH]
  run [--control]  start gateway, bridge and worker in the foreground (Ctrl+C to stop);
                   --control: NDJSON control on stdin/events on stdout (used by the desktop UI)
  status           show child state, restart counts and latency metrics
  check-config     validate the configuration file (gateway and worker sections) and exit
  pair [--json]    link a WhatsApp account (shows a QR code; bridge.adapter must be \"whatsapp\");
                   --json: QR and result as NDJSON on stdout (used by the desktop UI)
  unpair           log the linked WhatsApp account out and delete the local session
  link-status      show whether a WhatsApp account is linked (ClawCore must be stopped)
  backup DEST      write a consistent copy of the gateway database to DEST
config: --config PATH, else $CLAWCORE_CONFIG, else ./config/clawcore.toml";

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut config =
        std::env::var("CLAWCORE_CONFIG").unwrap_or_else(|_| "config/clawcore.toml".into());
    let mut rest = vec![];
    let (mut control, mut json) = (false, false);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        if a == "--config" {
            config = it.next().unwrap_or_default();
        } else if a == "--control" {
            control = true;
        } else if a == "--json" {
            json = true;
        } else {
            rest.push(a);
        }
    }
    let result = match rest.first().map(String::as_str) {
        Some("run") => load(&config).and_then(|l| run(l, control)),
        Some("status") => load(&config).and_then(|(c, _)| status(&c)),
        Some("check-config") => load(&config).and_then(|(c, p)| {
            check_worker(&c, &p)?;
            println!("config ok; data dir: {}", c.data_dir().display());
            Ok(())
        }),
        Some("pair") => load(&config).and_then(|(c, _)| {
            bridge_tool(
                &c,
                if json {
                    &["--pair", "--events"]
                } else {
                    &["--pair"]
                },
            )
        }),
        Some("unpair") => load(&config).and_then(|(c, _)| bridge_tool(&c, &["--unpair"])),
        Some("link-status") => load(&config).and_then(|(c, _)| bridge_tool(&c, &["--link-status"])),
        Some("backup") if rest.len() == 2 => load(&config).and_then(|(c, _)| backup(&c, &rest[1])),
        _ => Err(USAGE.to_string()),
    };
    if let Err(e) = result {
        eprintln!("clawcore: {e}");
        std::process::exit(1);
    }
}

fn load(path: &str) -> Result<(Config, PathBuf), String> {
    let p = PathBuf::from(path);
    let cfg = Config::load(&p)?;
    log::set_level(&cfg.gateway.log_level);
    Ok((cfg, p.canonicalize().map_err(|e| e.to_string())?))
}

/// One gateway (or pairing session) per data dir: the DB and the WhatsApp
/// session are single-owner. Held until the returned file is dropped.
fn lock(data: &std::path::Path) -> Result<std::fs::File, String> {
    std::fs::create_dir_all(data)
        .map_err(|e| format!("cannot create data dir {}: {e}", data.display()))?;
    let lock = std::fs::File::create(data.join("gateway.lock")).map_err(|e| e.to_string())?;
    lock.try_lock().map_err(|_| {
        format!(
            "another clawcore is already running with data dir {} (stop it first)",
            data.display()
        )
    })?;
    Ok(lock)
}

fn run((cfg, path): (Config, PathBuf), control: bool) -> Result<(), String> {
    let data = cfg.data_dir();
    let _lock = lock(&data)?;
    let store = Arc::new(store::Store::open(&data.join("gateway.db"))?);
    let (p, u) = store.recover_on_start();
    if p + u > 0 {
        warn!("approvals_recovered", "cancelled_pending" => p, "marked_uncertain" => u);
    }
    store.prune(store::now_ms() - cfg.gateway.dedup_retention_days as i64 * 86_400_000);
    info!("gateway_start", "adapter" => cfg.bridge.adapter, "provider" => cfg.worker.provider, "data_dir" => data.display().to_string());
    let rt = tokio::runtime::Runtime::new().map_err(|e| e.to_string())?;
    rt.block_on(hub::run(cfg, path, store, control))
}

fn status(cfg: &Config) -> Result<(), String> {
    let data = cfg.data_dir();
    match std::fs::read_to_string(data.join("status.json")) {
        Ok(s) => {
            let v: serde_json::Value = serde_json::from_str(&s).map_err(|e| e.to_string())?;
            let age = store::now_ms() - v["updated_at_ms"].as_i64().unwrap_or(0);
            let running = age < 15_000
                && data.join("gateway.lock").exists()
                && std::fs::File::open(data.join("gateway.lock"))
                    .map(|f| f.try_lock().is_err())
                    .unwrap_or(false);
            println!(
                "gateway: {} (status updated {}s ago)",
                if running { "running" } else { "not running" },
                age / 1000
            );
            for c in ["bridge", "worker"] {
                let ch = &v["children"][c];
                println!(
                    "  {c:<7} state={} restarts={} pid={}",
                    ch["state"], ch["restarts"], ch["pid"]
                );
            }
        }
        Err(_) => println!("gateway: never started with data dir {}", data.display()),
    }
    let db = data.join("gateway.db");
    if db.exists() {
        print!("{}", store::Store::open_readonly(&db)?.report()?);
    }
    Ok(())
}

fn backup(cfg: &Config, dest: &str) -> Result<(), String> {
    let s = store::Store::open_readonly(&cfg.data_dir().join("gateway.db"))?;
    s.backup(&PathBuf::from(dest))?;
    println!("gateway db backed up to {dest}");
    Ok(())
}

/// Runs the bridge binary for a one-shot WhatsApp session task (pair, unpair,
/// link-status) with inherited stdio, holding the data-dir lock so a running
/// gateway's bridge and this one never share the session DB.
fn bridge_tool(cfg: &Config, extra: &[&str]) -> Result<(), String> {
    if cfg.bridge.adapter != "whatsapp" {
        return Err("set bridge.adapter = \"whatsapp\" in the config first".into());
    }
    let data = cfg.data_dir();
    let _lock = lock(&data)?;
    let dir = data.join("bridge");
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let mut cmd = std::process::Command::new(cfg.resolve_program(&cfg.bridge.command[0]));
    cmd.args(&cfg.bridge.command[1..])
        .args(["--adapter", "whatsapp", "--data-dir"])
        .arg(&dir)
        .args(extra);
    if let Some(cwd) = cfg.resolve_cwd(&cfg.bridge.cwd) {
        cmd.current_dir(cwd);
    }
    let status = cmd
        .status()
        .map_err(|e| format!("cannot start bridge: {e}"))?;
    if !status.success() {
        return Err(format!(
            "{} failed ({status})",
            extra[0].trim_start_matches('-')
        ));
    }
    Ok(())
}

/// The worker validates its own [worker] section (models, efforts, tools).
fn check_worker(cfg: &Config, path: &std::path::Path) -> Result<(), String> {
    let program = cfg.resolve_program(&cfg.worker.command[0]);
    let mut cmd = std::process::Command::new(&program);
    cmd.args(&cfg.worker.command[1..])
        .arg("--check-config")
        .arg("--config")
        .arg(path);
    if let Some(cwd) = cfg.resolve_cwd(&cfg.worker.cwd) {
        cmd.current_dir(cwd);
    }
    let out = cmd
        .output()
        .map_err(|e| format!("cannot start worker ({}): {e}", program.display()))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(format!(
            "worker: {}",
            err.lines().last().unwrap_or("check failed").trim()
        ));
    }
    Ok(())
}
