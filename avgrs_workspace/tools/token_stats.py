"""Persist provider-reported token usage and query dashboard summaries."""

import argparse
import json
import random
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from heapq import nlargest

from ._common import load_config

SCHEMA = """
CREATE TABLE IF NOT EXISTS token_events (
    id INTEGER PRIMARY KEY,
    recorded_at REAL NOT NULL,
    synthetic INTEGER NOT NULL,
    batch_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    role TEXT NOT NULL,
    assignment TEXT NOT NULL,
    experiment TEXT,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_tokens INTEGER,
    reasoning_effort TEXT
);
CREATE INDEX IF NOT EXISTS token_events_source ON token_events(synthetic, id);
CREATE INDEX IF NOT EXISTS token_events_batch ON token_events(synthetic, batch_id, id);
"""
INSERT = """
INSERT INTO token_events (recorded_at, synthetic, batch_id, workflow_id, harness, role,
    assignment, experiment, model, provider, input_tokens, output_tokens, cached_tokens, reasoning_effort)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
TOTALS = """COUNT(*) AS events, COALESCE(SUM(input_tokens), 0) AS input_tokens,
    COALESCE(SUM(output_tokens), 0) AS output_tokens,
    SUM(cached_tokens) AS cached_tokens,
    COALESCE(SUM(CASE WHEN cached_tokens IS NOT NULL THEN input_tokens END), 0) AS cached_base,
    SUM(input_tokens IS NULL OR output_tokens IS NULL) AS incomplete"""
TIMELINE_STEPS_MIN = (2, 5, 10, 15, 30, 60, 120, 240, 480, 1440)
TIMELINE_MAX_BUCKETS = 48
EXPERIMENT_LIMIT = 12
PAGE_SIZE = 50
current_recorder = ContextVar("token_recorder", default=None)


def shadow_decisions(artifacts_dir, *, batch=""):
    """Read the latest shadow results from experiment logs, including earlier revisions."""
    labels = ("ready", "blocker_visible", "insufficient_evidence")
    fields = (
        "recorded_at", "exp_id", "iteration", "commit_hash", "requested_model",
        "model", "provider", "status", "http_status", "choice", "verifier_status",
    )

    def records():
        for path in artifacts_dir.glob("*/shadow_decisions.jsonl"):
            try:
                with path.open(encoding="utf-8", errors="replace") as log:
                    for line in log:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(row, dict) or (batch and row.get("batch_id") != batch):
                            continue
                        when = row.get("recorded_at")
                        if type(when) not in (float, int) or not 0 <= when < 10**11:
                            continue
                        result = {key: row.get(key) for key in fields}
                        probabilities = row.get("probabilities")
                        result["probabilities"] = {
                            label: value for label, value in probabilities.items()
                            if label in labels and type(value) in (int, float) and 0 <= value <= 1
                        } if isinstance(probabilities, dict) else {}
                        yield result
            except OSError:
                continue

    return nlargest(PAGE_SIZE, records(), key=lambda row: row["recorded_at"])


def count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def has_reasoning_effort(conn):
    return any(column[1] == "reasoning_effort" for column in conn.execute("PRAGMA table_info(token_events)"))


def prepare_write(conn):
    conn.executescript(SCHEMA)
    # Serialize the migration with other writers and keep it in the same transaction as the write.
    conn.execute("BEGIN IMMEDIATE")
    if not has_reasoning_effort(conn):
        conn.execute("ALTER TABLE token_events ADD COLUMN reasoning_effort TEXT")


@contextmanager
def record_for(state_dir, log, *, batch_id, workflow_id, harness, role, assignment, experiment=None):
    def record(model, provider, input_tokens, output_tokens, cached_tokens=None, *, reasoning_effort=None):
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(state_dir / "token_stats.db")) as conn, conn:
                prepare_write(conn)
                conn.execute(INSERT, (time.time(), 0, batch_id, workflow_id, harness, role, assignment,
                                      experiment, model, provider, count(input_tokens),
                                      count(output_tokens), count(cached_tokens), reasoning_effort))
        except (OSError, sqlite3.Error) as exc:
            log(f"Could not record token usage: {exc}")

    token = current_recorder.set(record)
    try:
        yield
    finally:
        current_recorder.reset(token)


def snapshot(state_dir, *, source="auto", batch="", before=None):
    result = {"source": "sample" if source == "sample" else "live", "batches": [], "roles": [],
              "events": [], "next": None,
              "models": [], "experiments": [], "timeline": None}
    path = state_dir / "token_stats.db"
    if not path.is_file():
        return result
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'token_events'").fetchone():
            return result
        if source == "auto" and not conn.execute("SELECT 1 FROM token_events WHERE synthetic = 0 LIMIT 1").fetchone():
            source = "sample"
        result["source"] = "sample" if source == "sample" else "live"
        args = [int(source == "sample")]
        where = " WHERE synthetic = ?"
        result["batches"] = [dict(row) for row in conn.execute(
            f"SELECT batch_id, MAX(recorded_at) AS latest, MIN(recorded_at) AS earliest, MIN(harness) AS harness, {TOTALS}"
            " FROM token_events" + where + " GROUP BY batch_id ORDER BY latest DESC, batch_id", args)]
        if batch:
            where += " AND batch_id = ?"
            args.append(batch)
        result["roles"] = [dict(row) for row in conn.execute(
            f"SELECT role, {TOTALS} FROM token_events{where} GROUP BY role ORDER BY role", args)]
        tokens = lambda row: row["input_tokens"] + row["output_tokens"]
        result["models"] = sorted((dict(row) for row in conn.execute(
            f"SELECT model, provider, harness, {TOTALS} FROM token_events{where}"
            " GROUP BY model, provider, harness", args)), key=tokens, reverse=True)
        result["experiments"] = sorted((dict(row) for row in conn.execute(
            f"SELECT experiment, {TOTALS} FROM token_events{where}"
            " AND experiment IS NOT NULL AND experiment != '' GROUP BY experiment", args)),
            key=tokens, reverse=True)[:EXPERIMENT_LIMIT]
        first, last = conn.execute(f"SELECT MIN(recorded_at), MAX(recorded_at) FROM token_events{where}", args).fetchone()
        if first is not None:
            minutes = (last - first) / 60
            step = 60 * next((s for s in TIMELINE_STEPS_MIN if minutes / s <= TIMELINE_MAX_BUCKETS), 2880)
            result["timeline"] = {"step_sec": step, "buckets": [dict(row) for row in conn.execute(
                "SELECT CAST(recorded_at / ? AS INTEGER) * ? AS t, role, COUNT(*) AS events,"
                " COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) AS tokens"
                f" FROM token_events{where} GROUP BY t, role ORDER BY t, role", (step, step, *args))]}
        if before is not None:
            where += " AND id < ?"
            args.append(before)
        columns = "*" if has_reasoning_effort(conn) else "*, NULL AS reasoning_effort"
        rows = conn.execute(f"SELECT {columns} FROM token_events{where} ORDER BY id DESC LIMIT ?",
                            (*args, PAGE_SIZE + 1)).fetchall()
        result["events"] = [dict(row) for row in rows[:PAGE_SIZE]]
        if len(rows) > PAGE_SIZE:
            result["next"] = rows[PAGE_SIZE - 1]["id"]
    return result


def seed_sample(state_dir):
    """Replace the local preview rows without touching live telemetry."""
    state_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(46)
    rows = []
    now = time.time()
    for index, harness in enumerate(("api", "codex", "api"), start=1):
        batch = f"sample-batch-{index:02d}"
        provider = "OpenRouter" if harness == "api" else "Codex App Server"
        started = now - (4 - index) * 3600
        for slot in range(1, 5):
            for phase, role, requests in ((0, "researcher", 4), (1, "worker", 5),
                                          (2, "verifier", 1), (3, "synthesizer", 1)):
                model = ("DeepSeek V4.1 Flash" if role == "worker" else "GPT-5.4 Mini") if harness == "api" else (
                    "GPT-6.1 Terra" if role == "worker" else "GPT-6.2 Sol"
                )
                effort = ("high", "low", "medium", "medium")[phase]
                for request in range(requests):
                    input_tokens = rng.randint(1800, 7600) * (2 if role == "worker" else 1)
                    rows.append((started + 180 * phase + slot * 6 + request * 11, 1, batch, batch, harness,
                                 role, f"Slot {slot}", None if phase == 0 else f"sample-exp-{index}{slot}",
                                 model, provider, input_tokens, rng.randint(300, 2100), input_tokens // 3, effort))
    with closing(sqlite3.connect(state_dir / "token_stats.db")) as conn, conn:
        prepare_write(conn)
        conn.execute("DELETE FROM token_events WHERE synthetic = 1")
        conn.executemany(INSERT, sorted(rows))
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=seed_sample.__doc__)
    parser.add_argument("--workspace")
    options = parser.parse_args()
    print(f"Seeded {seed_sample(load_config(options.workspace)['paths']['state_dir'])} sample token events.")
