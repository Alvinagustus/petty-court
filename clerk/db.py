"""Durable WAL-mode SQLite store for petty-clerk (never restored).

Stores committed cases, append-only appeals, PENDING_BOX_COMMIT outbox jobs,
and per-IP / global daily rate limits.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path("/home/sprite/app/data/petty_court.db")
IP_HOURLY_LIMIT = int(os.environ.get("IP_HOURLY_LIMIT", "25"))
GLOBAL_DAILY_LIMIT = int(os.environ.get("GLOBAL_DAILY_LIMIT", "150"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _current_ruling(case: dict[str, Any], appeal: dict[str, Any] | None) -> dict[str, Any]:
    """Return the ruling that stands: the latest appeal, or the original when there is none."""
    source = appeal or case
    fields = ("verdict", "penalty", "ruling_summary", "ungrounded_demoted", "box_file_id", "local_sha256", "box_status")
    return {"appeal_number": appeal["appeal_number"] if appeal else None, **{name: source[name] for name in fields}}


class CourtDB:
    """Thread-safe SQLite repository for PETTY COURT durable state."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cases (
                    case_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    exhibit_slug TEXT,
                    plaintiff_claim TEXT NOT NULL,
                    defendant_rebuttal TEXT NOT NULL,
                    voice_transcript TEXT,
                    verdict TEXT NOT NULL,
                    penalty TEXT NOT NULL,
                    ruling_summary TEXT NOT NULL,
                    spoken_verdict TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL,
                    facts_verified INTEGER NOT NULL DEFAULT 0,
                    hearsay_count INTEGER NOT NULL DEFAULT 0,
                    hyperbole_count INTEGER NOT NULL DEFAULT 0,
                    ungrounded_demoted INTEGER NOT NULL DEFAULT 0,
                    injection_detected INTEGER NOT NULL DEFAULT 0,
                    box_folder_id TEXT,
                    box_file_id TEXT,
                    box_etag TEXT,
                    box_sha1 TEXT,
                    local_sha256 TEXT NOT NULL,
                    box_status TEXT NOT NULL,
                    tts_status TEXT NOT NULL,
                    tts_http_status INTEGER,
                    audio_path TEXT,
                    voice_audio_path TEXT,
                    voice_audio_mime TEXT,
                    box_files_json TEXT,
                    telemetry_json TEXT NOT NULL,
                    appeal_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS appeals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    case_id TEXT NOT NULL REFERENCES cases(case_id),
                    appeal_number INTEGER NOT NULL,
                    rebuttal_text TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    penalty TEXT NOT NULL,
                    ruling_summary TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    ungrounded_demoted INTEGER NOT NULL DEFAULT 0,
                    box_file_id TEXT,
                    box_etag TEXT,
                    box_sha1 TEXT,
                    local_sha256 TEXT NOT NULL,
                    box_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(case_id, appeal_number)
                );

                CREATE TABLE IF NOT EXISTS box_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    case_id TEXT NOT NULL,
                    appeal_number INTEGER NOT NULL DEFAULT 0,
                    box_folder_id TEXT,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL,
                    last_error TEXT,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rate_limits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_ip TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            existing_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(cases)").fetchall()
            }
            if "voice_audio_path" not in existing_cols:
                conn.execute("ALTER TABLE cases ADD COLUMN voice_audio_path TEXT")
            if "voice_audio_mime" not in existing_cols:
                conn.execute("ALTER TABLE cases ADD COLUMN voice_audio_mime TEXT")
            if "box_files_json" not in existing_cols:
                conn.execute("ALTER TABLE cases ADD COLUMN box_files_json TEXT")

    def check_and_record_rate_limit(
        self,
        client_ip: str,
        *,
        ip_limit: int = IP_HOURLY_LIMIT,
        global_limit: int = GLOBAL_DAILY_LIMIT,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        ts = now if now is not None else time.time()
        hour_ago = ts - 3600.0
        day_ago = ts - 86400.0
        ip = (client_ip or "unknown").strip()[:64]

        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM rate_limits WHERE created_at < ?", (day_ago,))
            ip_count = conn.execute(
                "SELECT COUNT(*) FROM rate_limits WHERE client_ip = ? AND created_at >= ?",
                (ip, hour_ago),
            ).fetchone()[0]
            if ip_count >= ip_limit:
                return False, f"Court recess: max {ip_limit} live filings per hour per visitor."

            global_count = conn.execute(
                "SELECT COUNT(*) FROM rate_limits WHERE created_at >= ?",
                (day_ago,),
            ).fetchone()[0]
            if global_count >= global_limit:
                return False, f"Court recess: daily docket cap ({global_limit}/day) reached."

            conn.execute(
                "INSERT INTO rate_limits (client_ip, created_at) VALUES (?, ?)",
                (ip, ts),
            )
            return True, None

    def save_case(self, data: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cases (
                    case_id, title, exhibit_slug, plaintiff_claim, defendant_rebuttal,
                    voice_transcript, verdict, penalty, ruling_summary, spoken_verdict,
                    evidence_json, facts_verified, hearsay_count, hyperbole_count,
                    ungrounded_demoted, injection_detected, box_folder_id, box_file_id,
                    box_etag, box_sha1, local_sha256, box_status, tts_status,
                    tts_http_status, audio_path, voice_audio_path, voice_audio_mime,
                    box_files_json, telemetry_json, appeal_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    data["case_id"],
                    data["title"],
                    data.get("exhibit_slug"),
                    data["plaintiff_claim"],
                    data["defendant_rebuttal"],
                    data.get("voice_transcript"),
                    data["verdict"],
                    data["penalty"],
                    data["ruling_summary"],
                    data.get("spoken_verdict", ""),
                    json.dumps(data.get("evidence", [])),
                    int(data.get("facts_verified", 0)),
                    int(data.get("hearsay_count", 0)),
                    int(data.get("hyperbole_count", 0)),
                    int(data.get("ungrounded_demoted", 0)),
                    1 if data.get("injection_detected") else 0,
                    data.get("box_folder_id"),
                    data.get("box_file_id"),
                    data.get("box_etag"),
                    data.get("box_sha1"),
                    data["local_sha256"],
                    data["box_status"],
                    data["tts_status"],
                    data.get("tts_http_status"),
                    data.get("audio_path"),
                    data.get("voice_audio_path"),
                    data.get("voice_audio_mime"),
                    json.dumps(data.get("box_files") or []),
                    json.dumps(data.get("telemetry", {})),
                    data.get("created_at") or _utc_now(),
                ),
            )

    def update_case_restore_ms(self, case_id: str, restore_ms: int) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT telemetry_json FROM cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            if not row:
                return
            telemetry = json.loads(row["telemetry_json"])
            telemetry["scratch_restore_ms"] = restore_ms
            conn.execute(
                "UPDATE cases SET telemetry_json = ? WHERE case_id = ?",
                (json.dumps(telemetry), case_id),
            )

    def next_appeal_number(self, case_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(appeal_number), 1) + 1 FROM appeals WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            return int(row[0]) if row else 2

    def save_appeal(self, data: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO appeals (
                    case_id, appeal_number, rebuttal_text, verdict, penalty,
                    ruling_summary, evidence_json, ungrounded_demoted,
                    box_file_id, box_etag, box_sha1, local_sha256, box_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["case_id"],
                    int(data["appeal_number"]),
                    data["rebuttal_text"],
                    data["verdict"],
                    data["penalty"],
                    data["ruling_summary"],
                    json.dumps(data.get("evidence", [])),
                    int(data.get("ungrounded_demoted", 0)),
                    data.get("box_file_id"),
                    data.get("box_etag"),
                    data.get("box_sha1"),
                    data["local_sha256"],
                    data["box_status"],
                    data.get("created_at") or _utc_now(),
                ),
            )
            conn.execute(
                "UPDATE cases SET appeal_count = appeal_count + 1, box_folder_id = COALESCE(?, box_folder_id) WHERE case_id = ?",
                (data.get("box_folder_id"), data["case_id"]),
            )

    def enqueue_box_outbox(
        self,
        case_id: str,
        appeal_number: int,
        files: list[dict[str, str]],
        box_folder_id: str | None = None,
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO box_outbox (
                    case_id, appeal_number, box_folder_id, payload_json,
                    attempts, next_retry_at, status, created_at
                ) VALUES (?, ?, ?, ?, 0, ?, 'PENDING', ?)
                """,
                (
                    case_id,
                    appeal_number,
                    box_folder_id,
                    json.dumps(files),
                    time.time() + 10.0,
                    _utc_now(),
                ),
            )
            return int(cur.lastrowid)

    def fetch_due_outbox_jobs(self, limit: int = 5, now: float | None = None) -> list[dict[str, Any]]:
        ts = now if now is not None else time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM box_outbox
                WHERE status = 'PENDING' AND next_retry_at <= ?
                ORDER BY id ASC LIMIT ?
                """,
                (ts, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_pending_outbox_jobs(self) -> int:
        with self._lock, self._connect() as conn:
            return int(
                conn.execute("SELECT COUNT(*) FROM box_outbox WHERE status = 'PENDING'").fetchone()[0]
            )

    def mark_outbox_committed(
        self,
        job_id: int,
        case_id: str,
        appeal_number: int,
        result: dict[str, Any],
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE box_outbox SET status = 'COMMITTED', last_error = NULL WHERE id = ?",
                (job_id,),
            )
            if appeal_number == 0:
                conn.execute(
                    """
                    UPDATE cases
                    SET box_status = 'COMMITTED',
                        box_folder_id = ?,
                        box_file_id = ?,
                        box_etag = ?,
                        box_sha1 = ?,
                        box_files_json = ?
                    WHERE case_id = ?
                    """,
                    (
                        result.get("box_folder_id"),
                        result.get("box_file_id"),
                        result.get("box_etag"),
                        result.get("box_sha1"),
                        json.dumps(result.get("files") or []),
                        case_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE appeals
                    SET box_status = 'COMMITTED',
                        box_file_id = ?,
                        box_etag = ?,
                        box_sha1 = ?
                    WHERE case_id = ? AND appeal_number = ?
                    """,
                    (
                        result.get("box_file_id"),
                        result.get("box_etag"),
                        result.get("box_sha1"),
                        case_id,
                        appeal_number,
                    ),
                )
                if result.get("box_folder_id"):
                    conn.execute(
                        "UPDATE cases SET box_folder_id = COALESCE(box_folder_id, ?) WHERE case_id = ?",
                        (result.get("box_folder_id"), case_id),
                    )

    def mark_outbox_failed(
        self,
        job_id: int,
        case_id: str,
        appeal_number: int,
        error: str,
        status: str = "FAILED",
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE box_outbox SET status = ?, last_error = ? WHERE id = ?",
                (status, error[:240], job_id),
            )
            if appeal_number == 0:
                conn.execute(
                    "UPDATE cases SET box_status = 'FAILED' WHERE case_id = ?",
                    (case_id,),
                )
            else:
                conn.execute(
                    "UPDATE appeals SET box_status = 'FAILED' WHERE case_id = ? AND appeal_number = ?",
                    (case_id, appeal_number),
                )

    def mark_outbox_retry(
        self,
        job_id: int,
        attempts: int,
        error: str,
        max_attempts: int = 10,
        *,
        case_id: str | None = None,
        appeal_number: int = 0,
    ) -> None:
        new_attempts = attempts + 1
        if new_attempts >= max_attempts:
            status = "EXHAUSTED"
            next_retry = time.time()
        else:
            status = "PENDING"
            backoff = min(10.0 * (2 ** min(new_attempts - 1, 3)), 60.0)
            next_retry = time.time() + backoff
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE box_outbox
                SET attempts = ?, next_retry_at = ?, last_error = ?, status = ?
                WHERE id = ?
                """,
                (new_attempts, next_retry, error[:240], status, job_id),
            )
            if status == "EXHAUSTED":
                target_case_id = case_id
                target_appeal_no = appeal_number
                if target_case_id is None:
                    row = conn.execute(
                        "SELECT case_id, appeal_number FROM box_outbox WHERE id = ?",
                        (job_id,),
                    ).fetchone()
                    if row:
                        target_case_id = str(row["case_id"])
                        target_appeal_no = int(row["appeal_number"])
                if target_case_id:
                    if target_appeal_no == 0:
                        conn.execute(
                            "UPDATE cases SET box_status = 'FAILED' WHERE case_id = ?",
                            (target_case_id,),
                        )
                    else:
                        conn.execute(
                            "UPDATE appeals SET box_status = 'FAILED' WHERE case_id = ? AND appeal_number = ?",
                            (target_case_id, target_appeal_no),
                        )

    def list_docket(self, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 100))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT case_id, title, exhibit_slug, verdict, penalty, ruling_summary,
                       facts_verified, ungrounded_demoted, injection_detected,
                       box_folder_id, box_file_id, box_etag, box_sha1, local_sha256,
                       box_status, tts_status, tts_http_status, audio_path,
                       voice_audio_path, telemetry_json, appeal_count, created_at
                FROM cases ORDER BY created_at DESC LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            latest_appeals = {
                row["case_id"]: dict(row)
                for row in conn.execute("SELECT * FROM appeals ORDER BY appeal_number ASC")
            }
        items: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            d["injection_detected"] = bool(d["injection_detected"])
            d["has_audio"] = bool(d.pop("audio_path", None))
            d["has_voice_audio"] = bool(d.pop("voice_audio_path", None))
            d["telemetry"] = json.loads(d.pop("telemetry_json"))
            d["current_ruling"] = _current_ruling(d, latest_appeals.get(d["case_id"]))
            items.append(d)
        return items

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
            if not row:
                return None
            appeals_rows = conn.execute(
                "SELECT * FROM appeals WHERE case_id = ? ORDER BY appeal_number ASC",
                (case_id,),
            ).fetchall()
        d = dict(row)
        d["injection_detected"] = bool(d["injection_detected"])
        d["has_audio"] = bool(d.get("audio_path"))
        d["has_voice_audio"] = bool(d.get("voice_audio_path"))
        d["box_files"] = json.loads(d.pop("box_files_json", None) or "[]")
        d["evidence"] = json.loads(d.pop("evidence_json"))
        d["telemetry"] = json.loads(d.pop("telemetry_json"))
        appeals: list[dict[str, Any]] = []
        for ar in appeals_rows:
            ad = dict(ar)
            ad["evidence"] = json.loads(ad.pop("evidence_json"))
            appeals.append(ad)
        d["appeals"] = appeals
        d["current_ruling"] = _current_ruling(d, appeals[-1] if appeals else None)
        if appeals:
            evidence = appeals[-1]["evidence"]
            d["current_ruling"]["evidence"] = evidence
            d["current_ruling"]["facts_verified"] = sum(e.get("category") == "FACT" for e in evidence)
        return d
