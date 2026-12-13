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

const USAGE: &str = "usage: clawcore <run|status|check-config|pair|backup DEST> [--config PATH]
  run           start gateway, bridge and worker in the foreground (Ctrl+C to stop)
  status        show child state, restart counts and latency metrics
  check-config  validate the configuration file and exit
  pair          link a WhatsApp account (shows a QR code; bridge.adapter must be \"whatsapp\")
  backup DEST   write a consistent copy of the gateway database to DEST
config: --config PATH, else $CLAWCORE_CONFIG, else ./config/clawcore.toml";

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut config =
        std::env::var("CLAWCORE_CONFIG").unwrap_or_else(|_| "config/clawcore.toml".into());
    let mut rest = vec![];
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        if a == "--config" {
            config = it.next().unwrap_or_default();
        } else {
            rest.push(a);
        }
    }
    let result = match rest.first().map(String::as_str) {
        Some("run") => load(&config).and_then(run),
        Some("status") => load(&config).and_then(|(c, _)| status(&c)),
        Some("check-config") => {
            load(&config).map(|(c, _)| println!("config ok; data dir: {}", c.data_dir().display()))
        }
        Some("pair") => load(&config).and_then(|(c, _)| pair(&c)),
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

fn run((cfg, path): (Config, PathBuf)) -> Result<(), String> {
    let data = cfg.data_dir();
    std::fs::create_dir_all(&data)
        .map_err(|e| format!("cannot create data dir {}: {e}", data.display()))?;
    // one gateway per data dir: the DB and child sessions are single-owner
    let lock = std::fs::File::create(data.join("gateway.lock")).map_err(|e| e.to_string())?;
    lock.try_lock().map_err(|_| {
        format!(
            "another clawcore is already running with data dir {}",
            data.display()
        )
    })?;
    let store = Arc::new(store::Store::open(&data.join("gateway.db"))?);
    let (p, u) = store.recover_on_start();
    if p + u > 0 {
        warn!("approvals_recovered", "cancelled_pending" => p, "marked_uncertain" => u);
    }
    store.prune(store::now_ms() - cfg.gateway.dedup_retention_days as i64 * 86_400_000);
    info!("gateway_start", "adapter" => cfg.bridge.adapter, "provider" => cfg.worker.provider, "data_dir" => data.display().to_string());
    let rt = tokio::runtime::Runtime::new().map_err(|e| e.to_string())?;
    rt.block_on(hub::run(cfg, path, store))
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

fn pair(cfg: &Config) -> Result<(), String> {
    if cfg.bridge.adapter != "whatsapp" {
        return Err("set bridge.adapter = \"whatsapp\" in the config before pairing".into());
    }
    let dir = cfg.data_dir().join("bridge");
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let mut cmd = std::process::Command::new(cfg.resolve_program(&cfg.bridge.command[0]));
    cmd.args(&cfg.bridge.command[1..])
        .args(["--adapter", "whatsapp", "--pair", "--data-dir"])
        .arg(&dir);
    if let Some(cwd) = cfg.resolve_cwd(&cfg.bridge.cwd) {
        cmd.current_dir(cwd);
    }
    let status = cmd
        .status()
        .map_err(|e| format!("cannot start bridge: {e}"))?;
    if !status.success() {
        return Err(format!("pairing failed ({status})"));
    }
    Ok(())
}
