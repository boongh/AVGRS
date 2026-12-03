"""Persist provider-reported token usage and query dashboard summaries."""

import argparse
import random
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar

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
    cached_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS token_events_source ON token_events(synthetic, id);
CREATE INDEX IF NOT EXISTS token_events_batch ON token_events(synthetic, batch_id, id);
"""
INSERT = """
INSERT INTO token_events (recorded_at, synthetic, batch_id, workflow_id, harness, role,
    assignment, experiment, model, provider, input_tokens, output_tokens, cached_tokens)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
TOTALS = """COUNT(*) AS events, COALESCE(SUM(input_tokens), 0) AS input_tokens,
    COALESCE(SUM(output_tokens), 0) AS output_tokens,
    SUM(cached_tokens) AS cached_tokens,
    SUM(input_tokens IS NULL OR output_tokens IS NULL) AS incomplete"""
PAGE_SIZE = 50
current_recorder = ContextVar("token_recorder", default=None)


def count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


@contextmanager
def record_for(state_dir, log, *, batch_id, workflow_id, harness, role, assignment, experiment=None):
    def record(model, provider, input_tokens, output_tokens, cached_tokens=None):
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(state_dir / "token_stats.db")) as conn, conn:
                conn.executescript(SCHEMA)
                conn.execute(INSERT, (time.time(), 0, batch_id, workflow_id, harness, role, assignment,
                                      experiment, model, provider, count(input_tokens),
                                      count(output_tokens), count(cached_tokens)))
        except (OSError, sqlite3.Error) as exc:
            log(f"Could not record token usage: {exc}")

    token = current_recorder.set(record)
    try:
        yield
    finally:
        current_recorder.reset(token)


def snapshot(state_dir, *, source="auto", batch="", before=None):
    result = {"source": "sample" if source == "sample" else "live", "batches": [], "roles": [],
              "events": [], "next": None}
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
            "SELECT batch_id, MAX(recorded_at) AS latest FROM token_events" + where
            + " GROUP BY batch_id ORDER BY latest DESC, batch_id", args)]
        if batch:
            where += " AND batch_id = ?"
            args.append(batch)
        result["roles"] = [dict(row) for row in conn.execute(
            f"SELECT role, {TOTALS} FROM token_events{where} GROUP BY role ORDER BY role", args)]
        if before is not None:
            where += " AND id < ?"
            args.append(before)
        rows = conn.execute(f"SELECT * FROM token_events{where} ORDER BY id DESC LIMIT ?",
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
                for request in range(requests):
                    input_tokens = rng.randint(1800, 7600) * (2 if role == "worker" else 1)
                    rows.append((started + 180 * phase + slot * 6 + request * 11, 1, batch, batch, harness,
                                 role, f"Slot {slot}", None if phase == 0 else f"sample-exp-{index}{slot}",
                                 model, provider, input_tokens, rng.randint(300, 2100), input_tokens // 3))
    with closing(sqlite3.connect(state_dir / "token_stats.db")) as conn, conn:
        conn.executescript(SCHEMA)
        conn.execute("DELETE FROM token_events WHERE synthetic = 1")
        conn.executemany(INSERT, sorted(rows))
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=seed_sample.__doc__)
    parser.add_argument("--workspace")
    options = parser.parse_args()
    print(f"Seeded {seed_sample(load_config(options.workspace)['paths']['state_dir'])} sample token events.")
