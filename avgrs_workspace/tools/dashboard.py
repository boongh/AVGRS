"""Serve the AVGRS live dashboard on the loopback interface."""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools._common import load_config


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
EXP_ID = re.compile(r"exp_[0-9]+")
RUN_FILE = re.compile(r"[0-9a-f]{32}\.json")
ACTIVE = ("PROPOSED", "IN_PROGRESS", "IMPL_READY", "QUEUED", "RUNNING")
HISTORY_LIMIT = 60
RUN_LIMIT = 20
BRANCH_LIMIT = 100
RUN_TTL = 120


def number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    return None


def timestamp(value):
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
            return date.replace(tzinfo=date.tzinfo or UTC).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return number(value)


def age(value, now):
    stamp = timestamp(value)
    return None if stamp is None or stamp > now + 5 or stamp <= 0 else round(max(0, now - stamp), 1)


def short_text(value, limit=120):
    return value[:limit] if isinstance(value, str) else ""


def read_file(path, limit):
    """Read only small regular files from the configured state directories."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular state file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("State file exceeds the read limit")
    return data


def read_object(path, limit):
    payload = json.loads(read_file(path, limit))
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    return payload


def daemon_status(path, ttl, now):
    try:
        data = read_file(path, 4096).decode("utf-8").strip()
        if data.startswith("{"):
            payload = json.loads(data)
            stamp = next((payload[key] for key in ("epoch", "ts", "timestamp") if key in payload), None)
        elif data:
            try:
                stamp = float(data)
            except ValueError:
                stamp = data
        else:
            stamp = path.stat().st_mtime  # Older deployments used a touched file.
        elapsed = age(stamp, now)
        if elapsed is None:
            return {"health": "invalid", "age_sec": None}
        return {"health": "stale" if elapsed > ttl else "live", "age_sec": elapsed}
    except FileNotFoundError:
        return {"health": "missing", "age_sec": None}
    except (OSError, ValueError, RecursionError):
        return {"health": "unreadable", "age_sec": None}


def experiment_rows(path):
    values = ", ".join("?" for _ in ACTIVE)
    try:
        path.stat()
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            in_flight = [dict(row) for row in conn.execute(
                "SELECT exp_id, status, updated_at FROM experiments WHERE status IN ('QUEUED', 'RUNNING')",
            )]
            count = conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
            rows = [dict(row) for row in conn.execute(
                f"""SELECT exp_id, title, status, updated_at, worker_attempts, primary_score, tier_reached,
                           wall_clock_sec, peak_vram_mb, telemetry_path IS NOT NULL AS has_telemetry
                    FROM experiments ORDER BY status IN ({values}) DESC, updated_at DESC, exp_id DESC
                    LIMIT ?""",
                (*ACTIVE, HISTORY_LIMIT),
            )]
        return ("ready" if count else "empty"), rows, in_flight, count
    except FileNotFoundError:
        return "missing", [], [], 0
    except (OSError, sqlite3.Error):
        return "unavailable", [], None, None


def pending_status(directory, jobs, now):
    try:
        pending = {
            path.stem: path for path in directory.iterdir()
            if path.suffix == ".json" and EXP_ID.fullmatch(path.stem)
        }
        health = "ready"
    except FileNotFoundError:
        pending, health = {}, "missing"
    except OSError:
        pending, health = None, "unavailable"
    if jobs is None:
        return {"health": health, "waiting": None, "running": None, "running_count": None,
                "oldest_wait_sec": None}

    waiting = [job["exp_id"] for job in jobs if job["status"] == "QUEUED"]
    running = [{"exp_id": job["exp_id"], "age_sec": age(job["updated_at"], now)}
               for job in jobs if job["status"] == "RUNNING"]
    ages = []
    inconsistencies = 0
    if pending is not None:
        inconsistencies = len(pending.keys() - {job["exp_id"] for job in jobs})
        for exp_id in waiting:
            try:
                ticket = read_object(pending[exp_id], 64 * 1024)
                elapsed = age(ticket.get("submitted_at"), now)
                if ticket.get("exp_id") == exp_id and elapsed is not None:
                    ages.append(elapsed)
                else:
                    inconsistencies += 1
            except (KeyError, OSError, ValueError, RecursionError):
                inconsistencies += 1
    return {
        "health": "inconsistent" if inconsistencies else health,
        "waiting": len(waiting),
        "running": running[:HISTORY_LIMIT],
        "running_count": len(running),
        "oldest_wait_sec": max(ages) if ages and len(ages) == len(waiting) else None,
    }


def benchmark_mode(row, artifacts):
    if row["status"] == "SYNTHETIC":
        return "synthetic"
    if row["status"] in ACTIVE:
        return None
    if row.pop("has_telemetry") and EXP_ID.fullmatch(row["exp_id"]):
        try:
            directory = artifacts / row["exp_id"]
            if directory.resolve().parent == artifacts.resolve():
                mode = read_object(directory / "telemetry.json", 2 * 1024 * 1024).get("benchmark_mode")
                if mode in ("real", "synthetic"):
                    return mode
        except (OSError, ValueError, RecursionError):
            pass
        return "unknown"
    return "unknown" if row["status"] in ("COMPLETED", "ABORTED") else None


def swarm_runs(directory, now):
    try:
        entries = []
        invalid = 0
        for path in directory.iterdir():
            if not RUN_FILE.fullmatch(path.name):
                continue
            try:
                entries.append((path.lstat().st_mtime, path))
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return {"health": "missing", "runs": []}
    except OSError:
        return {"health": "unavailable", "runs": []}

    runs = []
    for _, path in sorted(entries, reverse=True)[:RUN_LIMIT]:
        try:
            data = read_object(path, 2 * 1024 * 1024)
            elapsed = age(data.get("heartbeat_at"), now)
            state = data.get("state")
            branches = data.get("branches")
            if (data.get("version") != 1 or data.get("run_id") != path.stem or elapsed is None
                    or state not in ("active", "finished", "failed", "interrupted", "deferred")
                    or not isinstance(branches, list)):
                raise ValueError("Invalid run snapshot")
            runs.append({
                "run_id": path.stem, "harness": short_text(data.get("harness"), 30),
                "mode": short_text(data.get("mode"), 30),
                "phase": short_text(data.get("phase")), "age_sec": elapsed,
                "state": "stale" if state == "active" and elapsed > RUN_TTL else state,
                "started_at": timestamp(data.get("started_at")), "branch_count": len(branches),
                "branches": [
                    {"slot": number(b.get("slot")), "stage": short_text(b.get("stage"), 40),
                     "strategy": short_text(b.get("strategy"), 60), "exp_id": short_text(b.get("exp_id"), 30)}
                    for b in branches[:BRANCH_LIMIT] if isinstance(b, dict)
                ],
            })
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            invalid += 1
    runs.sort(key=lambda run: run["state"] != "active")
    return {"health": "partial" if invalid else "ready", "runs": runs, "invalid": invalid}


def snapshot(config, now=None):
    now = time.time() if now is None else now
    paths = config["paths"]
    database, rows, in_flight, count = experiment_rows(paths["db_path"])
    for row in rows:
        row["benchmark_mode"] = benchmark_mode(row, paths["experiments_artifacts_dir"])
        row.pop("has_telemetry", None)
        row["title"] = short_text(row["title"], 240)
        row["age_sec"] = age(row.pop("updated_at"), now)
        for key in ("primary_score", "tier_reached", "worker_attempts", "wall_clock_sec", "peak_vram_mb"):
            row[key] = number(row[key])
    return {
        "observed_at": now,
        "database": {"health": database, "experiment_count": count},
        "daemon": daemon_status(paths["heartbeat_path"], float(config["heartbeat_ttl_sec"]), now),
        "queue": pending_status(paths["queue_pending_dir"], in_flight, now),
        "workflows": swarm_runs(paths["state_dir"] / "runs", now),
        "experiments": rows,
    }


def make_server(config, port):
    asset_dir = Path(__file__).with_name("dashboard")
    assets = {route: ((asset_dir / filename).read_bytes(), mime)
              for route, (filename, mime) in ASSETS.items()}

    class DashboardHandler(BaseHTTPRequestHandler):
        timeout = 10

        def respond(self, status, body, content_type="text/plain; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            host = self.headers.get("Host", "").lower()
            # An SSH tunnel may use a different local port.
            if not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", host):
                self.respond(403, b"Use the local dashboard address.")
                return
            try:
                request = urlsplit(self.path)
            except ValueError:
                self.respond(400, b"Invalid request")
                return
            if request.netloc or request.scheme:
                self.respond(400, b"Invalid request")
            elif request.path == "/api/snapshot":
                body = json.dumps(snapshot(config), allow_nan=False).encode("utf-8")
                self.respond(200, body, "application/json; charset=utf-8")
            elif request.path in assets:
                self.respond(200, *assets[request.path])
            else:
                self.respond(404, b"Not found")

        do_HEAD = do_GET

        def log_message(self, *_args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="Path to avgrs_workspace")
    parser.add_argument("--port", type=int, default=8765, help="Local port (default 8765)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        config = load_config(args.workspace)
        ttl = float(config["heartbeat_ttl_sec"])
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("heartbeat_ttl_sec must be finite and positive")
        with make_server(config, args.port) as server:
            print(f"AVGRS dashboard at http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError) as exc:
        print(f"Dashboard: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
