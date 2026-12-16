"""Durable job state and transactional transitions."""

from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from uuid import uuid4


from .config import Settings
from .event_log import event


class InvalidTransition(ValueError):
    pass


class QueueFull(ValueError):
    pass


ACTIVE = ("queued", "held_night_window", "prompting", "submitted", "running")
WAITING = ("queued", "held_night_window")
IN_COMFYUI = ("submitted", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
    job_id TEXT NOT NULL, token_id TEXT NOT NULL, rating TEXT NOT NULL,
    note TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calls (
    ts TEXT NOT NULL, token_id TEXT, client_name TEXT, client_version TEXT,
    tool TEXT, outcome TEXT NOT NULL, error_detail TEXT, job_id TEXT,
    args_json TEXT, duration_ms INTEGER, remote_addr TEXT
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls (ts);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    token_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    model TEXT NOT NULL,
    box TEXT NOT NULL,
    family TEXT NOT NULL,
    brief TEXT NOT NULL,
    final_prompt TEXT,
    prompt_fallback INTEGER NOT NULL DEFAULT 0,
    params_json TEXT NOT NULL,
    client_tag TEXT,
    status TEXT NOT NULL,
    comfy_prompt_id TEXT,
    outputs_json TEXT,
    outputs_expired INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    submitted_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    submit_failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS character_uploads (
    box TEXT NOT NULL,
    sha TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (box, sha)
);
CREATE TABLE IF NOT EXISTS window_frees (
    box TEXT PRIMARY KEY,
    boundary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rewrite_usage (
    job_id TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rewrite_usage_ts ON rewrite_usage (ts);
CREATE INDEX IF NOT EXISTS jobs_box_status_created ON jobs (box, status, created_at);
"""


def _timestamp(now=None):
    return (now if now is not None else datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


class JobStore:
    def __init__(self, state_dir: str | Path | None = None, *, per_box_cap=5, global_cap=50):
        state_dir = state_dir if state_dir is not None else Settings.state_path()
        if state_dir is None:
            raise ValueError("FRONT_DOOR_STATE_DIR is required")
        directory = Path(state_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.per_box_cap = per_box_cap
        self.global_cap = global_cap
        self.path = directory / "jobs.db"
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        with self._write() as db:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
            for column in ("client_name", "prompting_at"):
                if column not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")
            if "outputs_expired" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN outputs_expired INTEGER NOT NULL DEFAULT 0")

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def add_feedback(self, job_id, token_id, rating, note):
        with self._write() as db:
            return db.execute("""
                INSERT INTO feedback (job_id, token_id, rating, note, ts)
                SELECT id, token_id, ?, ?, ? FROM jobs WHERE id = ? AND token_id = ?
            """, (rating, note, _timestamp(), job_id, token_id)).rowcount

    def record_call(self, outcome, *, token_id=None, client_name=None, client_version=None,
                    tool=None, error_detail=None, job_id=None, args=None, duration_ms=None, remote_addr=None):
        try:
            with self._write() as db:
                db.execute("""
                    INSERT INTO calls (ts, token_id, client_name, client_version, tool, outcome,
                                       error_detail, job_id, args_json, duration_ms, remote_addr)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (_timestamp(), token_id, client_name, client_version, tool, outcome, error_detail,
                      job_id, json.dumps(args) if args is not None else None, duration_ms, remote_addr))
        except sqlite3.Error:
            # A logging failure must not turn a queued job into an apparent rejection.
            event("store_error", job_id=job_id, token_id=token_id)

    def record_rewrite_usage(self, job_id, model, usage):
        """Ledger row for the tokens a rewrite consumed. Best effort: a logging
        failure must not affect the job, and no row means no reported usage.
        Usage is kept even when the response was rejected, because the gateway
        consumed those tokens either way."""
        if not usage:
            return
        try:
            with self._write() as db:
                db.execute("""
                    INSERT INTO rewrite_usage (job_id, model, prompt_tokens, completion_tokens, ts)
                    VALUES (?, ?, ?, ?, ?)
                """, (job_id, model, usage.get("prompt_tokens"), usage.get("completion_tokens"), _timestamp()))
        except sqlite3.Error:
            event("store_error", job_id=job_id)

    def create_job(self, *, token_id, tool, model, box, family, brief, params, client_tag=None,
                   client_name=None, now=None, held=False):
        job_id = str(uuid4())
        timestamp = _timestamp(now)
        with self._write() as db:
            active = ",".join("?" for _ in ACTIVE)
            per_box = db.execute(
                f"SELECT count(*) FROM jobs WHERE token_id = ? AND box = ? AND status IN ({active})",
                (token_id, box, *ACTIVE),
            ).fetchone()[0]
            if per_box >= self.per_box_cap:
                raise QueueFull(f"queue_full: token has {per_box}/{self.per_box_cap} active jobs on {box}")
            total = db.execute(f"SELECT count(*) FROM jobs WHERE status IN ({active})", ACTIVE).fetchone()[0]
            if total >= self.global_cap:
                raise QueueFull(f"queue_full: {total}/{self.global_cap} active jobs globally")
            db.execute("""
                INSERT INTO jobs
                    (id, token_id, tool, model, box, family, brief, params_json, client_tag,
                     status, reason, created_at, queued_at, client_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (job_id, token_id, tool, model, box, family, brief, json.dumps(params),
                      client_tag, "held_night_window" if held else "queued",
                      "held_night_window" if held else None, timestamp, timestamp, client_name))
        return job_id

    def get_job(self, job_id: str, token_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT job.*, CASE WHEN job.status = 'queued' THEN (
                    SELECT count(*) FROM jobs AS ahead
                    WHERE ahead.box = job.box AND ahead.status = 'queued'
                      AND (ahead.created_at, ahead.rowid) <= (job.created_at, job.rowid)
                ) END AS queue_position
                FROM jobs AS job WHERE job.id = ? AND job.token_id = ?
                """, (job_id, token_id)).fetchone()
        return dict(row) if row is not None else None

    def active_on_box(self, box):
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM jobs WHERE box = ?
                    AND status IN ('queued', 'held_night_window', 'prompting', 'submitted', 'running')
                ORDER BY created_at, rowid
                """, (box,))]

    def last_dispatch(self, box):
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT family, model FROM jobs WHERE box = ? AND comfy_prompt_id IS NOT NULL
                ORDER BY submitted_at DESC, rowid DESC LIMIT 1
                """, (box,)).fetchone()
        return dict(row) if row else None

    def character_upload(self, box, sha):
        with closing(self._connect()) as db:
            row = db.execute("SELECT name FROM character_uploads WHERE box = ? AND sha = ?", (box, sha)).fetchone()
        return row["name"] if row else None

    def save_character_upload(self, box, sha, name):
        with self._write() as db:
            db.execute("INSERT OR REPLACE INTO character_uploads VALUES (?, ?, ?)", (box, sha, name))

    def last_window_free(self, box):
        with closing(self._connect()) as db:
            row = db.execute("SELECT boundary FROM window_frees WHERE box = ?", (box,)).fetchone()
        return row["boundary"] if row else None

    def save_window_free(self, box, boundary):
        with self._write() as db:
            db.execute("INSERT OR REPLACE INTO window_frees VALUES (?, ?)", (box, boundary))

    def expired_candidates(self, before):
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM jobs WHERE status = 'done' AND outputs_expired = 0
                    AND finished_at < ? AND outputs_json IS NOT NULL
                """, (_timestamp(before),))]

    def expire_outputs(self, job_id):
        with self._write() as db:
            self._require(db, job_id, ("done",))
            self._set(db, job_id, outputs_expired=1)

    def jobs_for_recovery(self) -> list[dict]:
        """Internal dispatcher scan across owners."""
        with closing(self._connect()) as db:
            return [
                dict(row) for row in db.execute("""
                    SELECT * FROM jobs WHERE status IN ('prompting', 'submitted', 'running')
                    ORDER BY created_at, rowid
                    """)
            ]

    @staticmethod
    def _require(db, job_id, states):
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or row["status"] not in states:
            raise InvalidTransition(f"{job_id}: expected state in {states}, got {row['status'] if row else 'missing'}")
        return row

    @staticmethod
    def _set(db, job_id, **values):
        if values.get("status") in ("submitted", "failed"):
            db.execute("UPDATE jobs SET params_json = json_remove(params_json, '$.image', '$.last_image') WHERE id = ?", (job_id,))
        assignments = ", ".join(f"{key} = ?" for key in values)
        db.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*values.values(), job_id))

    def _transition(self, job_id, states, status, *, reason=None, **values):
        with self._write() as db:
            self._require(db, job_id, states)
            self._set(db, job_id, status=status, reason=reason, **values)

    def set_reason(self, job_id, reason):
        with self._write() as db:
            self._require(db, job_id, ACTIVE)
            self._set(db, job_id, reason=reason)

    def hold(self, job_id):
        self._transition(job_id, ("queued",), "held_night_window", reason="held_night_window")

    def release(self, job_id, *, now=None):
        self._transition(job_id, ("held_night_window",), "queued", queued_at=_timestamp(now))

    def fail_stale(self, job_id, *, now=None):
        now = now if now is not None else datetime.now(UTC)
        with self._write() as db:
            row = self._require(db, job_id, WAITING)
            if row["created_at"] >= _timestamp(now - timedelta(hours=24)):
                raise InvalidTransition(f"{job_id}: job has not waited more than 24 hours")
            self._set(db, job_id, status="failed", reason=None, error="stale", finished_at=_timestamp(now))

    def start_prompting(self, job_id, *, now=None):
        self._transition(job_id, ("queued",), "prompting", prompting_at=_timestamp(now))

    def record_submit_intent(self, job_id, final_prompt, prompt_fallback, *, now=None):
        with self._write() as db:
            row = self._require(db, job_id, ("prompting",))
            if row["submitted_at"] is not None:
                raise InvalidTransition(f"{job_id}: submit intent already recorded")
            self._set(db, job_id, attempts=row["attempts"] + 1, submitted_at=_timestamp(now),
                      final_prompt=final_prompt, prompt_fallback=int(prompt_fallback), reason=None)

    def set_final_prompt(self, job_id, prompt, fallback):
        with self._write() as db:
            self._require_intent(db, job_id)
            self._set(db, job_id, final_prompt=prompt, prompt_fallback=int(fallback))

    def mark_submitted(self, job_id, comfy_prompt_id):
        """Confirm a prompt id from the submit response or recovery lookup."""
        with self._write() as db:
            self._require_intent(db, job_id)
            self._set(db, job_id, status="submitted", comfy_prompt_id=comfy_prompt_id,
                      submit_failures=0, reason=None)

    def _require_intent(self, db, job_id):
        row = self._require(db, job_id, ("prompting",))
        if row["submitted_at"] is None:
            raise InvalidTransition(f"{job_id}: submit intent required")
        return row

    def submit_connection_failed(self, job_id, *, now=None):
        timestamp = _timestamp(now)
        with self._write() as db:
            row = self._require_intent(db, job_id)
            failures = row["submit_failures"] + 1
            if failures >= 3:
                self._set(db, job_id, status="failed", reason=None, submit_failures=failures,
                          error=f"comfy_error: box {row['box']} unreachable on 3 consecutive submits",
                          finished_at=timestamp)
            else:
                self._set(db, job_id, status="queued", reason="box_unreachable", submit_failures=failures,
                          submitted_at=None, queued_at=timestamp)

    def submit_rejected(self, job_id, message, *, now=None):
        with self._write() as db:
            self._require_intent(db, job_id)
            self._set(db, job_id, status="failed", reason=None, error=f"comfy_error: {message}",
                      finished_at=_timestamp(now), submit_failures=0)

    def requeue_prompting(self, job_id, *, now=None, reason=None):
        """Recovery has no intent to reconcile, or found no matching prompt."""
        self._transition(job_id, ("prompting",), "queued", submitted_at=None, queued_at=_timestamp(now), reason=reason)

    def mark_running(self, job_id, *, now=None):
        self._transition(job_id, ("submitted",), "running", started_at=_timestamp(now))

    def mark_done(self, job_id, outputs, *, now=None):
        self._transition(job_id, IN_COMFYUI, "done", outputs_json=json.dumps(outputs), finished_at=_timestamp(now))

    def fail_execution(self, job_id, error, *, now=None):
        self._transition(job_id, IN_COMFYUI, "failed", error=error, finished_at=_timestamp(now))

    def fail_lost(self, job_id, *, now=None):
        self._transition(job_id, IN_COMFYUI, "failed", error="lost_by_comfyui", finished_at=_timestamp(now))

    def fail_timeout(self, job_id, timeout_s, *, now=None):
        now = now if now is not None else datetime.now(UTC)
        with self._write() as db:
            row = self._require(db, job_id, IN_COMFYUI)
            deadline = datetime.fromisoformat(row["submitted_at"]) + timedelta(seconds=timeout_s)
            if now < deadline:
                raise InvalidTransition(f"{job_id}: timeout has not elapsed")
            self._set(db, job_id, status="failed", reason=None, error="timeout", finished_at=_timestamp(now))
