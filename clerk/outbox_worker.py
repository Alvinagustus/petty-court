"""Durable background retry worker draining petty-clerk's box_outbox table."""

from __future__ import annotations

import asyncio
import json
import logging

from typing import Callable

from .bailiff_client import BailiffClient
from .db import CourtDB

logger = logging.getLogger("petty_court.outbox")


async def _commit_one(
    db: CourtDB,
    bailiff: BailiffClient,
    job: dict,
) -> int:
    job_id = int(job["id"])
    case_id = str(job["case_id"])
    appeal_number = int(job["appeal_number"])
    attempts = int(job["attempts"])
    box_folder_id = job.get("box_folder_id")
    try:
        files = json.loads(job["payload_json"])
        result = await bailiff.box_commit(
            case_id=case_id,
            appeal_number=appeal_number,
            files=files,
            box_folder_id=box_folder_id,
        )
        status = str(result.get("status") or "").upper()
        if status == "COMMITTED":
            db.mark_outbox_committed(job_id, case_id, appeal_number, result)
            return 1
        if status == "FAILED":
            db.mark_outbox_failed(
                job_id,
                case_id,
                appeal_number,
                str(result.get("error") or "Permanent archive failure"),
            )
            return 0
        db.mark_outbox_retry(
            job_id,
            attempts,
            str(result.get("error") or status or "PENDING_BOX_COMMIT"),
            case_id=case_id,
            appeal_number=appeal_number,
        )
    except Exception as exc:
        logger.warning("Outbox job %s retry %s failed: %s", job_id, attempts + 1, exc)
        db.mark_outbox_retry(
            job_id,
            attempts,
            str(exc),
            case_id=case_id,
            appeal_number=appeal_number,
        )
    return 0


async def drain_due_outbox_once(
    db: CourtDB,
    bailiff: BailiffClient,
    bailiff_lock: asyncio.Lock | None = None,
) -> int:
    """Process due PENDING_BOX_COMMIT jobs once. Returns number of committed jobs."""
    jobs = db.fetch_due_outbox_jobs(limit=3)
    committed = 0
    for job in jobs:
        if bailiff_lock is not None:
            async with bailiff_lock:
                committed += await _commit_one(db, bailiff, job)
        else:
            committed += await _commit_one(db, bailiff, job)
    return committed


async def outbox_loop(
    db: CourtDB,
    bailiff: BailiffClient,
    stop_event: asyncio.Event,
    bailiff_lock_getter: Callable[[], asyncio.Lock] | None = None,
) -> None:
    """Poll SQLite outbox every 10 seconds until stopped."""
    while not stop_event.is_set():
        try:
            if db.count_pending_outbox_jobs() > 0:
                lock = bailiff_lock_getter() if bailiff_lock_getter else None
                await drain_due_outbox_once(db, bailiff, bailiff_lock=lock)
        except Exception as exc:
            logger.warning("Outbox loop error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            continue
