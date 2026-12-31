"""Sealed Chambers FastAPI server for petty-bailiff (Sprites 1).

Holds exclusive access to Box, Deepgram, and Nebius connectors via the Sprites
host gateway with zero provider keys in environment variables. Every endpoint
requires a valid X-Court-Seal header read from /home/sprite/.court_seal.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from .box_client import (
    LIVE_CUTOFF_SECONDS,
    OUTBOX_RETRY_BUDGET_SECONDS,
    BoxClient,
    BoxPermanentError,
    BoxTransientError,
)
from .connectors import (
    count_env_secrets,
    get_nebius_model,
    load_court_seal,
    load_golden_checkpoint_id,
)
from .deepgram_client import DeepgramClient
from .nebius_judge import JUDGE_UNAVAILABLE, NebiusJudge

logger = logging.getLogger("petty_court.bailiff")

app = FastAPI(title="PETTY COURT Bailiff", docs_url=None, redoc_url=None, openapi_url=None)

STARTED_AT = time.monotonic()
BOOT_ID = str(uuid.uuid4())
SCRATCH_ROOT = Path("/home/sprite/app/scratch")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
BOX_ID_RE = re.compile(r"^\d{1,32}$")
CHECKPOINT_ID_RE = re.compile(r"^v\d+$")
VOICE_FILE_EXT = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "mp4",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}
MAX_TITLE_FROM_SPEECH = 72
_active_jobs = 0

box_client = BoxClient()
deepgram_client = DeepgramClient()
nebius_judge = NebiusJudge()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ndjson(event: str, payload: dict[str, Any]) -> bytes:
    row = {"event": event, "ts": _utc_now(), **payload}
    return (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")


def _safe_case_id(case_id: str) -> str:
    cleaned = case_id.strip()
    if not SAFE_ID_RE.fullmatch(cleaned):
        raise HTTPException(status_code=400, detail="Invalid case identifier")
    return cleaned


def _require_seal(x_court_seal: str | None = Header(default=None, alias="X-Court-Seal")) -> None:
    expected = load_court_seal()
    if not expected:
        raise HTTPException(status_code=503, detail="Chambers seal not configured")
    if not x_court_seal or not hmac.compare_digest(x_court_seal.strip(), expected):
        raise HTTPException(status_code=403, detail="Invalid chambers seal")


def _title_from_speech(transcript: str) -> str:
    if len(transcript) <= MAX_TITLE_FROM_SPEECH:
        return transcript
    return transcript[:MAX_TITLE_FROM_SPEECH].rsplit(" ", 1)[0] + "..."


def _build_ruling_markdown(
    case_id: str,
    title: str,
    plaintiff_claim: str,
    defendant_rebuttal: str,
    transcript: str,
    ruling: dict[str, Any],
    gate_dict: dict[str, Any],
    created_at: str,
) -> str:
    lines = [
        f"# PETTY COURT Ruling: {case_id}",
        "",
        f"**Title**: {title}",
        f"**Filed**: {created_at}",
        f"**Verdict**: {ruling['verdict']}",
        f"**Penalty**: {ruling['penalty']}",
        "",
        "## Ruling Summary",
        ruling["ruling_summary"],
        "",
        "## Epistemic Gate Audit",
        f"- Facts with a matching quote: {gate_dict['facts_verified']}",
        f"- Hearsay items: {gate_dict['hearsay_count']}",
        f"- Hyperbole items: {gate_dict['hyperbole_count']}",
        f"- Struck ungrounded: {gate_dict['ungrounded_demoted']}",
        f"- Prompt injection flagged: {gate_dict['injection_detected']}",
        "",
        "## Original Filings",
        f"**Plaintiff**: {plaintiff_claim}",
        "",
        f"**Defendant**: {defendant_rebuttal or 'No rebuttal was filed.'}",
    ]
    if transcript:
        lines.extend(["", f"**Voice Transcript**: {transcript}"])
    return "\n".join(lines) + "\n"


def _write_scratch_files(case_id: str, artifacts: list[dict[str, Any]]) -> Path:
    scratch_dir = SCRATCH_ROOT / case_id
    scratch_dir.mkdir(parents=True, exist_ok=True)
    for item in artifacts:
        target = scratch_dir / item["name"]
        target.write_bytes(item["content_bytes"])
    return scratch_dir


def _encode_pending_files(artifacts: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "name": item["name"],
            "mime": item["mime"],
            "content_b64": base64.b64encode(item["content_bytes"]).decode("ascii"),
        }
        for item in artifacts
    ]


class JudgeRequest(BaseModel):
    case_id: str
    title: str = Field(default="", max_length=140)
    plaintiff_claim: str = Field(default="", max_length=1000)
    defendant_rebuttal: str = Field(default="", max_length=1000)
    audio_b64: str | None = Field(default=None, max_length=7_000_000)
    audio_mime: str = "audio/webm"

    @model_validator(mode="after")
    def _text_or_recording(self) -> "JudgeRequest":
        """Written filings need a title and both sides. A recording can stand alone."""
        written = (self.title, self.plaintiff_claim, self.defendant_rebuttal)
        if not self.audio_b64 and not all(part.strip() for part in written):
            raise ValueError("A filing needs both written sides or a recording")
        return self


class AppealRequest(BaseModel):
    case_id: str
    appeal_number: int = Field(ge=2, le=50)
    box_folder_id: str | None = None
    original_title: str = Field(min_length=1, max_length=140)
    plaintiff_claim: str = Field(min_length=1, max_length=1000)
    defendant_rebuttal: str = Field(default="", max_length=1000)
    voice_transcript: str = Field(default="", max_length=5000)
    prior_verdict: str = Field(max_length=40)
    prior_penalty: str = Field(default="", max_length=400)
    prior_ruling_summary: str = Field(default="", max_length=1000)
    rebuttal_text: str = Field(min_length=1, max_length=1000)

    @field_validator("box_folder_id")
    @classmethod
    def _check_box_folder_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not BOX_ID_RE.fullmatch(cleaned):
            raise ValueError("Invalid box_folder_id")
        return cleaned


class VerifyRequest(BaseModel):
    box_file_id: str = Field(min_length=1, max_length=64)


class CommitFileItem(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    content_b64: str = Field(max_length=7_000_000)
    mime: str = "application/json"

    @field_validator("name")
    @classmethod
    def _check_filename(cls, value: str) -> str:
        if value in (".", "..") or not SAFE_FILENAME_RE.fullmatch(value):
            raise ValueError("Invalid artifact filename")
        return value


class BoxCommitRequest(BaseModel):
    case_id: str
    appeal_number: int = Field(default=0, ge=0, le=50)
    box_folder_id: str | None = None
    files: list[CommitFileItem] = Field(min_length=1, max_length=10)

    @field_validator("box_folder_id")
    @classmethod
    def _check_box_folder_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not BOX_ID_RE.fullmatch(cleaned):
            raise ValueError("Invalid box_folder_id")
        return cleaned


class RestoreRequest(BaseModel):
    golden_id: str | None = None


@app.get("/internal/health", dependencies=[Depends(_require_seal)])
async def internal_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "role": "bailiff",
        "boot_id": BOOT_ID,
        "env_secret_count": count_env_secrets(),
        "golden_checkpoint_id": load_golden_checkpoint_id() or None,
        "model": get_nebius_model(),
        "connectors": ["box", "deepgram", "nebius-llm"],
        "uptime_s": int(time.monotonic() - STARTED_AT),
    }


@app.post("/internal/judge", dependencies=[Depends(_require_seal)])
async def internal_judge(body: JudgeRequest) -> StreamingResponse:
    global _active_jobs
    case_id = _safe_case_id(body.case_id)
    _active_jobs += 1

    async def stream() -> AsyncIterator[bytes]:
        global _active_jobs
        try:
            async for chunk in _judge_events(case_id, body):
                yield chunk
        finally:
            _active_jobs = max(0, _active_jobs - 1)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


async def _judge_events(case_id: str, body: JudgeRequest) -> AsyncIterator[bytes]:
    if True:
        env_secrets = count_env_secrets()
        golden_id = load_golden_checkpoint_id() or "unset"
        created_at = _utc_now()

        yield _ndjson("wake", {"env_secret_count": env_secrets, "role": "bailiff", "boot_id": BOOT_ID})
        yield _ndjson("checkpoint", {"golden_checkpoint_id": golden_id})

        title = body.title.strip()
        plaintiff = body.plaintiff_claim.strip()
        defendant = body.defendant_rebuttal.strip()
        audio_bytes = b""
        transcript = ""
        stt_ms = 0
        if body.audio_b64:
            try:
                audio_bytes = base64.b64decode(body.audio_b64, validate=True)
                stt_res = await deepgram_client.transcribe(audio_bytes, body.audio_mime)
            except Exception as exc:
                stt_res = {
                    "ok": False,
                    "status": "STT_ERROR",
                    "http_status": 400,
                    "transcript": "",
                    "transcript_chars": 0,
                    "ms": 0,
                    "error": str(exc)[:180],
                }
            transcript = stt_res.get("transcript", "")
            stt_ms = int(stt_res.get("ms", 0))
            yield _ndjson("stt", {
                "ok": bool(stt_res.get("ok")),
                "status": stt_res.get("status", "STT_ERROR"),
                "http_status": stt_res.get("http_status"),
                "transcript_chars": len(transcript),
                "transcript": transcript,
                "ms": stt_ms,
            })
            if not plaintiff and not transcript:
                heard = bool(stt_res.get("ok"))
                yield _ndjson("error", {
                    "stage": "stt",
                    "message": "No speech was heard in that recording. Record again or type your claim."
                    if heard
                    else "The recording could not be transcribed. Try again or type your claim.",
                })
                return

        # Without a written claim, the spoken words are the claim.
        spoken_claim = not plaintiff
        if spoken_claim:
            plaintiff = transcript[:1000]
        title = title or _title_from_speech(plaintiff)

        try:
            ruling, gate_result, llm_timings = await nebius_judge.adjudicate(
                title=title,
                plaintiff_claim=plaintiff,
                defendant_rebuttal=defendant,
                voice_transcript="" if spoken_claim else transcript,
            )
        except Exception as exc:
            logger.warning("Adjudication failed for %s: %s", case_id, exc)
            yield _ndjson("error", {"stage": "llm_audit", "message": JUDGE_UNAVAILABLE})
            return

        gate_dict = gate_result.to_dict()
        yield _ndjson("llm_audit", {
            "model": nebius_judge.model,
            "pass1_ms": llm_timings["pass1_ms"],
            "pass2_ms": llm_timings["pass2_ms"],
            "ms": llm_timings["pass1_ms"] + llm_timings["pass2_ms"],
        })
        yield _ndjson("epistemic_gate", {
            "facts_verified": gate_dict["facts_verified"],
            "hearsay_count": gate_dict["hearsay_count"],
            "hyperbole_count": gate_dict["hyperbole_count"],
            "ungrounded_demoted": gate_dict["ungrounded_demoted"],
            "injection_detected": gate_dict["injection_detected"],
            "injection_signals": gate_dict["injection_signals"],
            "evidence": gate_dict["evidence"],
            "ms": llm_timings["gate_ms"],
        })

        exhibit_payload = {
            "case_id": case_id,
            "title": title,
            "plaintiff_claim": plaintiff,
            "defendant_rebuttal": defendant or None,
            "voice_transcript": transcript or None,
            "voice_recording_sha256": hashlib.sha256(audio_bytes).hexdigest() if audio_bytes else None,
            "created_at": created_at,
        }
        verdict_payload = {
            "case_id": case_id,
            "title": title,
            "verdict": ruling["verdict"],
            "penalty": ruling["penalty"],
            "ruling_summary": ruling["ruling_summary"],
            "spoken_verdict": ruling["spoken_verdict"],
            "epistemic_gate": {
                "facts_verified": gate_dict["facts_verified"],
                "hearsay_count": gate_dict["hearsay_count"],
                "hyperbole_count": gate_dict["hyperbole_count"],
                "ungrounded_demoted": gate_dict["ungrounded_demoted"],
                "injection_detected": gate_dict["injection_detected"],
                "injection_signals": gate_dict["injection_signals"],
            },
            "evidence": gate_dict["evidence"],
            "model": nebius_judge.model,
            "created_at": created_at,
        }
        exhibit_bytes = json.dumps(exhibit_payload, indent=2, sort_keys=True).encode("utf-8")
        verdict_bytes = json.dumps(verdict_payload, indent=2, sort_keys=True).encode("utf-8")
        ruling_md_bytes = _build_ruling_markdown(
            case_id,
            title,
            plaintiff,
            defendant,
            "" if spoken_claim else transcript,
            ruling,
            gate_dict,
            created_at,
        ).encode("utf-8")
        local_sha256 = hashlib.sha256(verdict_bytes).hexdigest()

        artifacts = [
            {"name": "exhibit.json", "mime": "application/json", "content_bytes": exhibit_bytes},
            {"name": "verdict.json", "mime": "application/json", "content_bytes": verdict_bytes},
            {"name": "ruling.md", "mime": "text/markdown", "content_bytes": ruling_md_bytes},
        ]
        if audio_bytes:
            voice_mime = body.audio_mime.split(";")[0].strip().lower()
            artifacts.append({
                "name": f"voice-rant.{VOICE_FILE_EXT.get(voice_mime, 'webm')}",
                "mime": voice_mime if voice_mime in VOICE_FILE_EXT else "audio/webm",
                "content_bytes": audio_bytes,
            })
        _write_scratch_files(case_id, artifacts)

        t_box = time.monotonic()
        box_status = "PENDING_BOX_COMMIT"
        box_folder_id: str | None = None
        box_file_id: str | None = None
        box_etag: str | None = None
        box_sha1: str | None = None
        box_error: str | None = None
        pending_files: list[dict[str, str]] = []
        uploaded_files: list[dict[str, Any]] = []

        try:
            commit = await box_client.commit_case_files(
                case_id,
                artifacts,
                budget_seconds=LIVE_CUTOFF_SECONDS,
            )
            box_status = commit["status"]
            box_folder_id = commit["box_folder_id"]
            uploaded_files = commit["files"]
            verdict_rec = next((f for f in uploaded_files if f["name"] == "verdict.json"), uploaded_files[0])
            box_file_id = verdict_rec["file_id"]
            box_etag = verdict_rec["etag"]
            box_sha1 = verdict_rec["sha1"]
        except (BoxTransientError, BoxPermanentError) as exc:
            box_status = "PENDING_BOX_COMMIT"
            box_error = str(exc)[:240]
            pending_files = _encode_pending_files(artifacts)

        box_ms = int((time.monotonic() - t_box) * 1000)
        yield _ndjson("box_commit", {
            "box_status": box_status,
            "box_folder_id": box_folder_id,
            "box_file_id": box_file_id,
            "box_etag": box_etag,
            "box_sha1": box_sha1,
            "local_sha256": local_sha256,
            "files": uploaded_files,
            "error": box_error,
            "ms": box_ms,
        })

        tts_res = await deepgram_client.synthesize(ruling["spoken_verdict"])
        yield _ndjson("tts", {
            "tts_status": tts_res["tts_status"],
            "http_status": tts_res["http_status"],
            "bytes": tts_res["bytes"],
            "ms": tts_res["ms"],
            "audio_b64": tts_res["audio_b64"],
        })

        yield _ndjson("complete", {
            "case_id": case_id,
            "title": title,
            "plaintiff_claim": plaintiff,
            "defendant_rebuttal": defendant,
            "voice_transcript": transcript or None,
            "verdict": ruling["verdict"],
            "penalty": ruling["penalty"],
            "ruling_summary": ruling["ruling_summary"],
            "spoken_verdict": ruling["spoken_verdict"],
            "evidence": gate_dict["evidence"],
            "facts_verified": gate_dict["facts_verified"],
            "hearsay_count": gate_dict["hearsay_count"],
            "hyperbole_count": gate_dict["hyperbole_count"],
            "ungrounded_demoted": gate_dict["ungrounded_demoted"],
            "injection_detected": gate_dict["injection_detected"],
            "injection_signals": gate_dict["injection_signals"],
            "box_status": box_status,
            "box_folder_id": box_folder_id,
            "box_file_id": box_file_id,
            "box_etag": box_etag,
            "box_sha1": box_sha1,
            "local_sha256": local_sha256,
            "box_files": uploaded_files,
            "pending_files": pending_files,
            "tts_status": tts_res["tts_status"],
            "tts_http_status": tts_res["http_status"],
            "audio_b64": tts_res["audio_b64"],
            "golden_checkpoint_id": golden_id,
            "env_secret_count": env_secrets,
            "model": nebius_judge.model,
            "timings": {
                "stt_ms": stt_ms,
                "pass1_ms": llm_timings["pass1_ms"],
                "gate_ms": llm_timings["gate_ms"],
                "pass2_ms": llm_timings["pass2_ms"],
                "box_ms": box_ms,
                "tts_ms": tts_res["ms"],
            },
            "created_at": created_at,
        })


@app.post("/internal/appeal", dependencies=[Depends(_require_seal)])
async def internal_appeal(body: AppealRequest) -> StreamingResponse:
    global _active_jobs
    case_id = _safe_case_id(body.case_id)
    _active_jobs += 1

    async def stream() -> AsyncIterator[bytes]:
        global _active_jobs
        try:
            async for chunk in _appeal_events(case_id, body):
                yield chunk
        finally:
            _active_jobs = max(0, _active_jobs - 1)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


async def _appeal_events(case_id: str, body: AppealRequest) -> AsyncIterator[bytes]:
    if True:
        env_secrets = count_env_secrets()
        golden_id = load_golden_checkpoint_id() or "unset"
        created_at = _utc_now()
        appeal_filename = f"appeal_v{body.appeal_number}.json"

        yield _ndjson("wake", {"env_secret_count": env_secrets, "role": "bailiff", "boot_id": BOOT_ID})
        yield _ndjson("checkpoint", {"golden_checkpoint_id": golden_id})

        try:
            ruling, gate_result, llm_timings = await nebius_judge.adjudicate(
                title=f"APPEAL #{body.appeal_number}: {body.original_title}",
                plaintiff_claim=body.plaintiff_claim,
                defendant_rebuttal=body.defendant_rebuttal,
                voice_transcript=body.voice_transcript,
                appeal_text=body.rebuttal_text,
                prior_ruling={
                    "verdict": body.prior_verdict,
                    "penalty": body.prior_penalty,
                    "ruling_summary": body.prior_ruling_summary,
                },
            )
        except Exception as exc:
            logger.warning("Adjudication failed for %s: %s", case_id, exc)
            yield _ndjson("error", {"stage": "llm_audit", "message": JUDGE_UNAVAILABLE})
            return

        gate_dict = gate_result.to_dict()
        yield _ndjson("epistemic_gate", {
            "facts_verified": gate_dict["facts_verified"],
            "ungrounded_demoted": gate_dict["ungrounded_demoted"],
            "injection_detected": gate_dict["injection_detected"],
            "evidence": gate_dict["evidence"],
            "ms": llm_timings["gate_ms"],
        })

        appeal_payload = {
            "case_id": case_id,
            "appeal_number": body.appeal_number,
            "rebuttal_text": body.rebuttal_text,
            "verdict": ruling["verdict"],
            "penalty": ruling["penalty"],
            "ruling_summary": ruling["ruling_summary"],
            "evidence": gate_dict["evidence"],
            "ungrounded_demoted": gate_dict["ungrounded_demoted"],
            "model": nebius_judge.model,
            "created_at": created_at,
        }
        appeal_bytes = json.dumps(appeal_payload, indent=2, sort_keys=True).encode("utf-8")
        local_sha256 = hashlib.sha256(appeal_bytes).hexdigest()
        artifacts = [{"name": appeal_filename, "mime": "application/json", "content_bytes": appeal_bytes}]
        _write_scratch_files(case_id, artifacts)

        t_box = time.monotonic()
        box_status = "PENDING_BOX_COMMIT"
        box_folder_id = body.box_folder_id
        box_file_id: str | None = None
        box_etag: str | None = None
        box_sha1: str | None = None
        box_error: str | None = None
        pending_files: list[dict[str, str]] = []

        try:
            commit = await box_client.commit_case_files(
                case_id,
                artifacts,
                box_folder_id=body.box_folder_id,
                budget_seconds=LIVE_CUTOFF_SECONDS,
            )
            box_status = commit["status"]
            box_folder_id = commit["box_folder_id"]
            rec = commit["files"][0]
            box_file_id = rec["file_id"]
            box_etag = rec["etag"]
            box_sha1 = rec["sha1"]
        except (BoxTransientError, BoxPermanentError) as exc:
            box_status = "PENDING_BOX_COMMIT"
            box_error = str(exc)[:240]
            pending_files = _encode_pending_files(artifacts)

        box_ms = int((time.monotonic() - t_box) * 1000)
        yield _ndjson("box_commit", {
            "box_status": box_status,
            "box_folder_id": box_folder_id,
            "box_file_id": box_file_id,
            "box_etag": box_etag,
            "box_sha1": box_sha1,
            "local_sha256": local_sha256,
            "filename": appeal_filename,
            "error": box_error,
            "ms": box_ms,
        })

        yield _ndjson("complete", {
            "case_id": case_id,
            "appeal_number": body.appeal_number,
            "rebuttal_text": body.rebuttal_text,
            "verdict": ruling["verdict"],
            "penalty": ruling["penalty"],
            "ruling_summary": ruling["ruling_summary"],
            "evidence": gate_dict["evidence"],
            "ungrounded_demoted": gate_dict["ungrounded_demoted"],
            "box_status": box_status,
            "box_folder_id": box_folder_id,
            "box_file_id": box_file_id,
            "box_etag": box_etag,
            "box_sha1": box_sha1,
            "local_sha256": local_sha256,
            "pending_files": pending_files,
            "filename": appeal_filename,
            "golden_checkpoint_id": golden_id,
            "env_secret_count": env_secrets,
            "created_at": created_at,
        })


@app.post("/internal/verify", dependencies=[Depends(_require_seal)])
async def internal_verify(body: VerifyRequest) -> dict[str, Any]:
    global _active_jobs
    if not BOX_ID_RE.fullmatch(body.box_file_id.strip()):
        raise HTTPException(status_code=400, detail="Invalid box_file_id")
    _active_jobs += 1
    try:
        result = await box_client.verify_file(body.box_file_id.strip(), budget_seconds=30.0)
    except (BoxTransientError, BoxPermanentError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:240]) from exc
    finally:
        _active_jobs = max(0, _active_jobs - 1)
    return {**result, "checked_at": _utc_now()}


@app.post("/internal/box_commit", dependencies=[Depends(_require_seal)])
async def internal_box_commit(body: BoxCommitRequest) -> dict[str, Any]:
    global _active_jobs
    case_id = _safe_case_id(body.case_id)
    artifacts: list[dict[str, Any]] = []
    for item in body.files:
        safe_name = Path(item.name).name
        if not safe_name or safe_name != item.name or safe_name in (".", ".."):
            raise HTTPException(status_code=400, detail="Invalid artifact filename")
        try:
            raw = base64.b64decode(item.content_b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid base64 payload") from exc
        artifacts.append({"name": safe_name, "mime": item.mime, "content_bytes": raw})

    _active_jobs += 1
    try:
        commit = await box_client.commit_case_files(
            case_id,
            artifacts,
            box_folder_id=body.box_folder_id,
            budget_seconds=OUTBOX_RETRY_BUDGET_SECONDS,
        )
    except BoxTransientError as exc:
        return {"status": "PENDING_BOX_COMMIT", "error": str(exc)[:240]}
    except BoxPermanentError as exc:
        return {"status": "FAILED", "error": str(exc)[:240]}
    finally:
        _active_jobs = max(0, _active_jobs - 1)

    uploaded = commit["files"]
    anchor = next((f for f in uploaded if f["name"] == "verdict.json"), uploaded[0])
    return {
        "status": "COMMITTED",
        "box_folder_id": commit["box_folder_id"],
        "box_file_id": anchor["file_id"],
        "box_etag": anchor["etag"],
        "box_sha1": anchor["sha1"],
        "local_sha256": anchor["sha256"],
        "files": uploaded,
    }


@app.post("/internal/restore", status_code=202, dependencies=[Depends(_require_seal)])
async def internal_restore(body: RestoreRequest | None = None) -> JSONResponse:
    if _active_jobs > 0:
        return JSONResponse(
            status_code=409,
            content={"ack": False, "error": "Chambers busy with active job", "active_jobs": _active_jobs},
        )
    disk_golden = load_golden_checkpoint_id()
    requested = (body.golden_id or "").strip() if body else ""
    gid = requested or disk_golden

    if not gid or not CHECKPOINT_ID_RE.fullmatch(gid):
        raise HTTPException(status_code=400, detail="Missing or invalid golden checkpoint ID")
    if disk_golden and gid != disk_golden:
        raise HTTPException(status_code=400, detail="Restore target must match golden checkpoint")

    # Trigger async restore after returning 202 so the HTTP response flushes cleanly.
    subprocess.Popen(
        ["bash", "-c", 'sleep 0.25 && exec /.sprite/bin/sprite-env checkpoints restore "$1"', "--", gid],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return JSONResponse(
        status_code=202,
        content={"ack": True, "golden_checkpoint_id": gid},
    )
