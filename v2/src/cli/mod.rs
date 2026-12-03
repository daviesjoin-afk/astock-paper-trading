//! CLI subcommands for operational tooling previously hosted in Python.
//! Keeps `domain/` pure and preserves bare `astock-v2` (HTTP server) as default.

use std::{
    fs,
    io::{self, Write},
    path::Path,
};

use crate::intraday::IntradayStore;

mod backfill;
pub mod db_tool;
mod feed;
pub(crate) mod http;
mod ingest;
mod intraday_replay;
mod live_loop;
mod live_watch;
mod paper_daemon;
pub mod price_set;
pub mod quotes;
pub mod sha256;

// The watchdog allows seven minutes: two default three-minute polls plus one
// minute of slack. Keep the same fixed ceiling even if --interval is longer.
const LIVE_GRACE: chrono::TimeDelta = chrono::TimeDelta::minutes(7);

const LIVE_COMPACT_USAGE: &str = "usage: astock-v2 live-compact --db <path>";

fn live_db_file_bytes(path: &Path) -> io::Result<u64> {
    let db_bytes = fs::metadata(path)?.len();
    let mut wal_path = path.as_os_str().to_owned();
    wal_path.push("-wal");
    let wal_bytes = match fs::metadata(wal_path) {
        Ok(metadata) => metadata.len(),
        Err(error) if error.kind() == io::ErrorKind::NotFound => 0,
        Err(error) => return Err(error),
    };
    db_bytes
        .checked_add(wal_bytes)
        .ok_or_else(|| io::Error::other("database file sizes overflow"))
}

fn compact_live_db(path: &Path) -> Result<serde_json::Value, Box<dyn std::error::Error>> {
    // Require the database to exist so a mistyped path cannot compact a fresh ledger.
    let bytes_before = live_db_file_bytes(path)?;
    let store = IntradayStore::open(path)?;
    store.compact()?;
    drop(store);
    let bytes_after = live_db_file_bytes(path)?;
    let reclaimed_bytes = i64::try_from(i128::from(bytes_before) - i128::from(bytes_after))?;
    Ok(serde_json::json!({
        "status": "ok",
        "db": path,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "reclaimed_bytes": reclaimed_bytes,
    }))
}

fn run_live_compact(args: &[String], mut stdout: impl Write, mut stderr: impl Write) -> i32 {
    let result = match args {
        [flag] if matches!(flag.as_str(), "-h" | "--help") => {
            writeln!(stdout, "{LIVE_COMPACT_USAGE}").map_err(Into::into)
        }
        [flag, path] if flag == "--db" && !path.is_empty() && !path.starts_with('-') => {
            compact_live_db(Path::new(path))
                .and_then(|report| writeln!(stdout, "{report}").map_err(Into::into))
        }
        _ => {
            let _ = writeln!(stderr, "{LIVE_COMPACT_USAGE}");
            return 2;
        }
    };
    match result {
        Ok(()) => 0,
        Err(error) => {
            let _ = writeln!(stderr, "error: live-compact: {error}");
            1
        }
    }
}

/// Dispatch CLI subcommands when invoked with arguments.
/// Returns `None` when the process should boot the HTTP server (`serve` or no args).
pub fn maybe_run(args: &[String]) -> Option<i32> {
    let first = args.first()?.as_str();
    match first {
        "serve" => match &args[1..] {
            [] => None,
            [flag] if matches!(flag.as_str(), "-h" | "--help") => {
                println!("usage: astock-v2 serve");
                Some(0)
            }
            _ => {
                eprintln!("usage: astock-v2 serve");
                Some(2)
            }
        },
        "db" => Some(db_tool::run(&args[1..])),
        "price-set" => Some(price_set::run(&args[1..])),
        "live-feed" => Some(feed::run(&args[1..])),
        "live-loop" => Some(live_loop::run(&args[1..])),
        "live-watch" => Some(live_watch::run(&args[1..])),
        "live-compact" => Some(run_live_compact(&args[1..], io::stdout(), io::stderr())),
        "replay-intraday" => Some(intraday_replay::run(&args[1..])),
        "ingest" => Some(ingest::run(&args[1..])),
        "backfill-halted" => Some(backfill::run(&args[1..])),
        "paper-daemon" => Some(paper_daemon::run(&args[1..])),
        "-h" | "--help" | "help" => {
            println!(
                "astock-v2 [serve | db <backup|restore|verify> | price-set ... | live-feed ... | live-loop ... | live-watch ... | live-compact --db <path> | replay-intraday | ingest ... | backfill-halted ... | paper-daemon ...]"
            );
            Some(0)
        }
        other => {
            eprintln!("error: unknown command: {other}");
            Some(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_bare_serve_starts_the_server() {
        let run = |args: &[&str]| {
            super::maybe_run(&args.iter().map(|arg| (*arg).to_owned()).collect::<Vec<_>>())
        };
        assert_eq!(run(&[]), None);
        assert_eq!(run(&["serve"]), None);
        assert_eq!(run(&["--help"]), Some(0));
        assert_eq!(run(&["serve", "--help"]), Some(0));
        assert_eq!(run(&["serve", "--unknown"]), Some(2));
    }

    #[test]
    fn live_compact_reports_reclaimed_bytes() {
        let path = std::env::temp_dir().join(format!(
            "astock-v2 live-compact-{}.sqlite3",
            std::process::id()
        ));
        let store = IntradayStore::open(&path).unwrap();
        store
            .conn
            .execute_batch(
                "CREATE TABLE compaction_fixture(payload BLOB);
                 INSERT INTO compaction_fixture VALUES (zeroblob(131072));
                 DELETE FROM compaction_fixture;",
            )
            .unwrap();
        let free_pages: u64 = store
            .conn
            .pragma_query_value(None, "freelist_count", |row| row.get(0))
            .unwrap();
        assert!(free_pages > 0);
        let wal_bytes = fs::metadata(path.with_extension("sqlite3-wal")).unwrap().len();
        assert!(wal_bytes > 0);
        assert_eq!(
            live_db_file_bytes(&path).unwrap(),
            fs::metadata(&path).unwrap().len() + wal_bytes
        );
        drop(store);

        let before = fs::metadata(&path).unwrap().len();
        let mut stdout = Vec::new();
        let mut stderr = Vec::new();
        let args = ["--db".to_owned(), path.to_str().unwrap().to_owned()];
        assert_eq!(run_live_compact(&args, &mut stdout, &mut stderr), 0);
        assert!(stderr.is_empty());
        let after = fs::metadata(&path).unwrap().len();
        let report: serde_json::Value = serde_json::from_slice(&stdout).unwrap();
        assert_eq!(report["status"], "ok");
        assert_eq!(report["db"], path.to_str().unwrap());
        assert_eq!(report["bytes_before"].as_u64(), Some(before));
        assert_eq!(report["bytes_after"].as_u64(), Some(after));
        let reclaimed = report["reclaimed_bytes"].as_i64().unwrap();
        assert!(reclaimed > 0);
        assert_eq!(reclaimed, (before - after) as i64);
        fs::remove_file(path).unwrap();
    }

    #[test]
    fn live_compact_distinguishes_help_bad_args_and_runtime_errors() {
        let run = |args: &[&str]| {
            let args: Vec<_> = args.iter().map(|arg| (*arg).to_owned()).collect();
            let mut out = Vec::new();
            let mut err = Vec::new();
            let code = run_live_compact(&args, &mut out, &mut err);
            (
                code,
                String::from_utf8(out).unwrap(),
                String::from_utf8(err).unwrap(),
            )
        };
        for flag in ["-h", "--help"] {
            let (code, out, err) = run(&[flag]);
            assert_eq!(code, 0);
            assert_eq!(out.trim(), LIVE_COMPACT_USAGE);
            assert!(err.is_empty());
        }
        for args in [&[][..], &["--db"][..], &["--db", "--force"][..]] {
            let (code, out, err) = run(args);
            assert_eq!(code, 2);
            assert!(out.is_empty());
            assert_eq!(err.trim(), LIVE_COMPACT_USAGE);
        }
        let missing = std::env::temp_dir().join(format!(
            "astock-v2-live-compact-missing-{}.sqlite3",
            std::process::id()
        ));
        let (code, out, err) = run(&["--db", missing.to_str().unwrap()]);
        assert_eq!(code, 1);
        assert!(out.is_empty());
        assert!(err.starts_with("error: live-compact:"));
        assert!(!missing.exists());
    }
}
