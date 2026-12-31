"""Public FastAPI server for petty-clerk (zero connectors, zero provider secrets).

Serves the courtroom UI, durable SQLite docket, background Box outbox retry loop,
Thermal Receipt SVG, cached gavel audio, live Box integrity verifier, and SSE streams
that trigger post-commit golden-checkpoint restores on petty-bailiff.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import sqlite3
import time
import uuid
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .background import stream_detached, wait_for_running
from .bailiff_client import BailiffClient
from .chambers_gate import ChambersGate
from .db import CourtDB
from .exhibits import EXHIBITS_BY_SLUG, QUICK_EXHIBITS
from .outbox_worker import outbox_loop
from .receipt_svg import render_receipt_svg

logger = logging.getLogger("petty_court.clerk")

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
AUDIO_DIR = Path(os.environ.get("AUDIO_DIR", "/home/sprite/app/data/audio"))
DB_PATH = Path(os.environ.get("DB_PATH", "/home/sprite/app/data/petty_court.db"))
MAX_CLAIM_CHARS = 1000
MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_CASE_BODY_BYTES = 6 * 1024 * 1024
MAX_APPEAL_BODY_BYTES = 64 * 1024
AUDIO_MIME_TO_EXT = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "mp4",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mp3": "mp3",
}
ALLOWED_AUDIO_MIMES = set(AUDIO_MIME_TO_EXT.keys())
DEFAULT_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
# Sprites URLs append two public proxy hops after the visitor in X-Forwarded-For.
TRUSTED_PROXY_HOPS = 2
CHAMBERS_LOST = "The court lost contact with chambers. Please file again."
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
APPEAL_PATH_RE = re.compile(r"^/api/cases/[^/]+/appeal$")

_SECRET_ENV_PATTERN = re.compile(
    r"(API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY|BOX_CLIENT|DEEPGRAM|NEBIUS_KEY|OPENAI_KEY|FLY_API)",
    re.IGNORECASE,
)

STARTED_AT = time.monotonic()

db: CourtDB | None = None
bailiff = BailiffClient()
_bailiff_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_bailiff_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _bailiff_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _bailiff_locks[loop] = lock
    return lock


_chambers_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, ChambersGate] = weakref.WeakKeyDictionary()


def _get_chambers_gate() -> ChambersGate:
    loop = asyncio.get_running_loop()
    gate = _chambers_gates.get(loop)
    if gate is None:
        gate = ChambersGate()
        _chambers_gates[loop] = gate
    return gate


class _PayloadTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject oversized POST bodies early before Starlette buffers them into memory."""

    def __init__(self, app: Any) -> None:
        self.app = app

    @staticmethod
    def _limit_for(method: str, path: str) -> int | None:
        if method != "POST":
            return None
        if path == "/api/cases":
            return MAX_CASE_BODY_BYTES
        if APPEAL_PATH_RE.fullmatch(path):
            return MAX_APPEAL_BODY_BYTES
        return None

    @staticmethod
    async def _send_413(send: Any, limit_bytes: int) -> None:
        body = json.dumps(
            {"detail": f"Request body exceeds {limit_bytes} byte limit."}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit_for(str(scope.get("method", "")).upper(), str(scope.get("path", "")))
        if limit is None:
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        raw_len = headers.get(b"content-length")
        if raw_len is not None:
            try:
                if int(raw_len.decode("ascii").strip()) > limit:
                    await self._send_413(send, limit)
                    return
            except (UnicodeDecodeError, ValueError):
                pass

        total_seen = 0
        response_started = False

        async def guarded_receive() -> dict[str, Any]:
            nonlocal total_seen
            message = await receive()
            if message.get("type") == "http.request":
                total_seen += len(message.get("body") or b"")
                if total_seen > limit:
                    raise _PayloadTooLargeError()
            return message

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, tracked_send)
        except _PayloadTooLargeError:
            if not response_started:
                await self._send_413(send, limit)
            else:
                raise


def get_db() -> CourtDB:
    global db
    if db is None:
        db = CourtDB(Path(os.environ.get("DB_PATH", str(DB_PATH))))
    return db


def _count_env_secrets() -> int:
    return sum(1 for k, v in os.environ.items() if v and _SECRET_ENV_PATTERN.search(k))


async def _probe_gateway_connectors() -> int:
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            resp = await client.get("http://sprite.internal/v1/gateway/list")
        if resp.status_code == 200:
            data = resp.json()
            return len(data) if isinstance(data, list) else -1
    except Exception:
        return 0
    return 0


def _is_private_or_loopback(ip_str: str) -> bool:
    raw = (ip_str or "").strip()
    if not raw:
        return True
    if raw.lower().startswith(("127.", "::1", "10.", "192.168.", "fdaa:")):
        return True
    try:
        addr = ipaddress.ip_address(raw)
        return addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
    except ValueError:
        return False


def _client_ip(request: Request) -> str:
    fly_ip = (request.headers.get("fly-client-ip") or "").strip()
    if fly_ip:
        return fly_ip.split(",")[0].strip()
    peer_host = request.client.host if request.client else ""
    if peer_host and _is_private_or_loopback(peer_host):
        xff = request.headers.get("x-forwarded-for") or ""
        if xff:
            candidates = [part.strip() for part in xff.split(",") if part.strip()]
            public = [c for c in candidates if not _is_private_or_loopback(c)]
            if public:
                return public[max(0, len(public) - 1 - TRUSTED_PROXY_HOPS)]
    return peer_host or "unknown"


def _sse(event: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


def _generate_case_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"PC-{stamp}-{uuid.uuid4().hex[:6].upper()}"


def _save_audio_mp3(case_id: str, audio_b64: str) -> str | None:
    if not audio_b64:
        return None
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    raw = base64.b64decode(audio_b64)
    target = AUDIO_DIR / f"{case_id}.mp3"
    target.write_bytes(raw)
    return str(target)


def _save_voice_rant(case_id: str, audio_b64: str | None, audio_mime: str) -> tuple[str | None, str | None]:
    if not audio_b64:
        return None, None
    norm_mime = (audio_mime or "audio/webm").split(";")[0].strip().lower()
    ext = AUDIO_MIME_TO_EXT.get(norm_mime)
    if not ext or not SAFE_ID_RE.fullmatch(case_id):
        return None, None
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    raw = base64.b64decode(audio_b64)
    target = (AUDIO_DIR / f"{case_id}-rant.{ext}").resolve()
    if not target.is_relative_to(AUDIO_DIR.resolve()):
        raise ValueError("Resolved voice rant path escapes AUDIO_DIR")
    target.write_bytes(raw)
    return str(target), norm_mime


def _validate_claim_text(value: Any, label: str, *, optional: bool = False) -> str:
    text = str(value or "").strip()
    if not text and optional:
        return ""
    if not text:
        raise HTTPException(status_code=400, detail=f"{label} cannot be empty.")
    if len(text) > MAX_CLAIM_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"{label} exceeds {MAX_CLAIM_CHARS} character limit.",
        )
    return text


async def _parse_case_submission(request: Request) -> dict[str, Any]:
    content_type = (request.headers.get("content-type") or "").lower()
    audio_b64: str | None = None
    audio_mime = "audio/webm"
    exhibit_slug: str | None = None
    title = ""
    plaintiff = ""
    defendant = ""

    if "multipart/form-data" in content_type:
        form = await request.form()
        exhibit_slug = str(form.get("exhibit_slug") or "").strip() or None
        title = str(form.get("title") or "").strip()
        plaintiff = str(form.get("plaintiff_claim") or "")
        defendant = str(form.get("defendant_rebuttal") or "")
        upload = form.get("audio")
        if upload is not None and hasattr(upload, "read"):
            raw_audio = await upload.read(MAX_AUDIO_BYTES + 1)
            if len(raw_audio) > MAX_AUDIO_BYTES:
                raise HTTPException(status_code=413, detail="Voice rant exceeds 5 MB limit.")
            if raw_audio:
                audio_mime = (getattr(upload, "content_type", None) or "audio/webm").split(";")[0].strip().lower()
                if audio_mime not in ALLOWED_AUDIO_MIMES:
                    raise HTTPException(status_code=400, detail=f"Unsupported audio type: {audio_mime}")
                audio_b64 = base64.b64encode(raw_audio).decode("ascii")
    else:
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request body.") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object.")
        exhibit_slug = str(body.get("exhibit_slug") or "").strip() or None
        title = str(body.get("title") or "").strip()
        plaintiff = str(body.get("plaintiff_claim") or "")
        defendant = str(body.get("defendant_rebuttal") or "")

    if exhibit_slug:
        exhibit = EXHIBITS_BY_SLUG.get(exhibit_slug)
        if not exhibit:
            raise HTTPException(status_code=400, detail="Unknown Quick-File Exhibit.")
        title = title or exhibit["title"]
        plaintiff = plaintiff.strip() or exhibit["plaintiff_claim"]
        defendant = defendant.strip() or exhibit["defendant_rebuttal"]

    # A recording can stand in for the written sides.
    has_recording = audio_b64 is not None
    plaintiff_clean = _validate_claim_text(plaintiff, "Plaintiff claim", optional=has_recording)
    defendant_clean = _validate_claim_text(defendant, "Defendant rebuttal", optional=has_recording)
    title_clean = (title or plaintiff_clean[:72]).strip()[:140]

    return {
        "exhibit_slug": exhibit_slug,
        "title": title_clean,
        "plaintiff_claim": plaintiff_clean,
        "defendant_rebuttal": defendant_clean,
        "audio_b64": audio_b64,
        "audio_mime": audio_mime,
    }


@asynccontextmanager
async def lifespan(_app: FastAPI):
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    stop_event = asyncio.Event()
    worker = asyncio.create_task(
        outbox_loop(get_db(), bailiff, stop_event, bailiff_lock_getter=_get_bailiff_lock)
    )
    try:
        yield
    finally:
        await wait_for_running()
        stop_event.set()
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


app = FastAPI(title="PETTY COURT", lifespan=lifespan)
app.add_middleware(BodySizeLimitMiddleware)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
async def index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="UI shell missing")
    return FileResponse(index_path)


@app.get("/api/exhibits")
async def get_exhibits() -> dict[str, Any]:
    return {"exhibits": QUICK_EXHIBITS}


@app.get("/api/health")
async def health() -> dict[str, Any]:
    reachable, b_info = await bailiff.health(timeout_s=5.0)
    connector_count = await _probe_gateway_connectors()
    return {
        "status": "ok" if reachable else "degraded",
        "clerk_env_secret_count": _count_env_secrets(),
        "clerk_gateway_connectors": connector_count,
        "bailiff_reachable": reachable,
        "bailiff_boot_id": (b_info or {}).get("boot_id"),
        "bailiff_env_secret_count": (b_info or {}).get("env_secret_count"),
        "bailiff_golden_checkpoint_id": (b_info or {}).get("golden_checkpoint_id"),
        "model": (b_info or {}).get("model", DEFAULT_MODEL),
        "pending_outbox_jobs": get_db().count_pending_outbox_jobs(),
        "uptime_s": int(time.monotonic() - STARTED_AT),
    }


@app.get("/api/docket")
async def get_docket(limit: int = Query(default=50, ge=1, le=100)) -> dict[str, Any]:
    return {"cases": get_db().list_docket(limit=limit)}


@app.get("/api/cases/{case_id}")
async def get_case_detail(case_id: str) -> dict[str, Any]:
    if not SAFE_ID_RE.fullmatch(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    record = get_db().get_case(case_id)
    if not record:
        raise HTTPException(status_code=404, detail="Case not found")
    return record


@app.post("/api/cases")
async def file_case(request: Request) -> StreamingResponse:
    submission = await _parse_case_submission(request)
    allowed, reason = get_db().check_and_record_rate_limit(_client_ip(request))
    if not allowed:
        raise HTTPException(status_code=429, detail=reason)

    case_id = _generate_case_id()

    async def event_stream() -> AsyncIterator[bytes]:
        t_start = time.monotonic()
        wake_ms: int | None = None
        wake_boot_id: str | None = None
        completed: dict[str, Any] | None = None
        golden_id: str | None = None

        payload: dict[str, Any] = {
            "case_id": case_id,
            "title": submission["title"],
            "plaintiff_claim": submission["plaintiff_claim"],
            "defendant_rebuttal": submission["defendant_rebuttal"],
            "audio_mime": submission["audio_mime"],
        }
        if submission["audio_b64"]:
            payload["audio_b64"] = submission["audio_b64"]

        async with _get_bailiff_lock():
            try:
                async for evt in bailiff.stream_ndjson("/internal/judge", payload):
                    kind = str(evt.get("event") or "message")
                    if wake_ms is None:
                        wake_ms = int((time.monotonic() - t_start) * 1000)
                    if kind == "wake":
                        evt["wake_ms"] = wake_ms
                        evt["case_id"] = case_id
                        if evt.get("boot_id"):
                            wake_boot_id = str(evt["boot_id"])
                    elif kind == "checkpoint":
                        golden_id = evt.get("golden_checkpoint_id")
                    elif kind == "tts":
                        # Strip large base64 audio from SSE; served via /audio.mp3.
                        evt = {k: v for k, v in evt.items() if k != "audio_b64"}
                        evt["audio_url"] = f"/api/cases/{case_id}/audio.mp3" if evt.get("tts_status") == "DEEPGRAM_OK" else None
                    elif kind == "complete":
                        completed = evt
                        continue
                    elif kind == "error":
                        yield _sse("error", evt)
                        return
                    yield _sse(kind, evt)
            except Exception as exc:
                logger.warning("Judge stream failed for %s: %s", case_id, exc)
                yield _sse("error", {"stage": "bailiff_stream", "message": CHAMBERS_LOST})
                return

            if not completed:
                yield _sse("error", {"stage": "complete", "message": "Chambers ended stream before verdict."})
                return

            # Persist case, audio, and any PENDING_BOX_COMMIT outbox job to Clerk SQLite BEFORE restore.
            audio_b64 = completed.pop("audio_b64", "")
            pending_files = completed.pop("pending_files", [])
            audio_path = _save_audio_mp3(case_id, audio_b64) if completed.get("tts_status") == "DEEPGRAM_OK" else None
            voice_audio_path, voice_audio_mime = _save_voice_rant(
                case_id,
                submission["audio_b64"],
                submission["audio_mime"],
            )

            # Chambers fills these in from the transcript when the filing was spoken only.
            title = completed.get("title") or submission["title"] or "Voice filing"
            plaintiff_claim = completed.get("plaintiff_claim") or submission["plaintiff_claim"]

            timings = dict(completed.get("timings") or {})
            timings["wake_ms"] = wake_ms or 0

            case_row = {
                "case_id": case_id,
                "title": title,
                "exhibit_slug": submission["exhibit_slug"],
                "plaintiff_claim": plaintiff_claim,
                "defendant_rebuttal": submission["defendant_rebuttal"],
                "voice_transcript": completed.get("voice_transcript"),
                "verdict": completed["verdict"],
                "penalty": completed["penalty"],
                "ruling_summary": completed["ruling_summary"],
                "spoken_verdict": completed.get("spoken_verdict", ""),
                "evidence": completed.get("evidence", []),
                "facts_verified": completed.get("facts_verified", 0),
                "hearsay_count": completed.get("hearsay_count", 0),
                "hyperbole_count": completed.get("hyperbole_count", 0),
                "ungrounded_demoted": completed.get("ungrounded_demoted", 0),
                "injection_detected": completed.get("injection_detected", False),
                "box_folder_id": completed.get("box_folder_id"),
                "box_file_id": completed.get("box_file_id"),
                "box_etag": completed.get("box_etag"),
                "box_sha1": completed.get("box_sha1"),
                "local_sha256": completed["local_sha256"],
                "box_status": completed["box_status"],
                "tts_status": completed.get("tts_status", "BROWSER_FALLBACK"),
                "tts_http_status": completed.get("tts_http_status"),
                "audio_path": audio_path,
                "voice_audio_path": voice_audio_path,
                "voice_audio_mime": voice_audio_mime,
                "box_files": completed.get("box_files", []),
                "telemetry": {
                    **timings,
                    "golden_checkpoint_id": golden_id or completed.get("golden_checkpoint_id"),
                    "env_secret_count": completed.get("env_secret_count", 0),
                    "model": completed.get("model", DEFAULT_MODEL),
                },
                "created_at": completed.get("created_at"),
            }
            get_db().save_case(case_row)
            if completed["box_status"] == "PENDING_BOX_COMMIT" and pending_files:
                get_db().enqueue_box_outbox(case_id, 0, pending_files, completed.get("box_folder_id"))

            client_complete = {
                **completed,
                "case_id": case_id,
                "title": title,
                "exhibit_slug": submission["exhibit_slug"],
                "plaintiff_claim": plaintiff_claim,
                "defendant_rebuttal": submission["defendant_rebuttal"],
                "appeal_count": 0,
                "appeals": [],
                "has_audio": audio_path is not None,
                "audio_url": f"/api/cases/{case_id}/audio.mp3" if audio_path else None,
                "has_voice_audio": voice_audio_path is not None,
                "voice_audio_url": f"/api/cases/{case_id}/voice-rant" if voice_audio_path else None,
                "receipt_url": f"/api/cases/{case_id}/receipt.svg",
                "verify_url": f"/api/cases/{case_id}/verify",
                "telemetry": case_row["telemetry"],
            }
            yield _sse("complete", client_complete)

            # Trigger post-commit golden-checkpoint restore and emit real measured latency.
            async with _get_chambers_gate().reset():
                restore_res = await bailiff.restore_and_measure(golden_id=golden_id, old_boot_id=wake_boot_id)
            if restore_res.get("ok") and restore_res.get("ms") is not None:
                get_db().update_case_restore_ms(case_id, int(restore_res["ms"]))
            yield _sse("scratch_restore", restore_res)

    return StreamingResponse(
        stream_detached(event_stream()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/cases/{case_id}/appeal")
async def appeal_case(case_id: str, request: Request) -> StreamingResponse:
    if not SAFE_ID_RE.fullmatch(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    existing = get_db().get_case(case_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Case not found")

    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request body.") from exc
    rebuttal = _validate_claim_text(body.get("rebuttal_text") if isinstance(body, dict) else "", "Appeal rebuttal")

    allowed, reason = get_db().check_and_record_rate_limit(_client_ip(request))
    if not allowed:
        raise HTTPException(status_code=429, detail=reason)

    async def event_stream() -> AsyncIterator[bytes]:
        t_start = time.monotonic()
        wake_ms: int | None = None
        wake_boot_id: str | None = None
        completed: dict[str, Any] | None = None
        golden_id: str | None = None

        async with _get_bailiff_lock():
            latest = get_db().get_case(case_id)
            if not latest:
                yield _sse("error", {"stage": "lookup", "message": "Case not found."})
                return
            appeal_number = get_db().next_appeal_number(case_id)
            transcript = str(latest.get("voice_transcript") or "")[:5000]
            payload = {
                "case_id": case_id,
                "appeal_number": appeal_number,
                "box_folder_id": latest.get("box_folder_id"),
                "original_title": latest["title"],
                "plaintiff_claim": latest["plaintiff_claim"],
                "defendant_rebuttal": latest.get("defendant_rebuttal") or "",
                # A voice-only case already uses its transcript as the claim.
                "voice_transcript": "" if transcript[:1000] == latest["plaintiff_claim"] else transcript,
                "prior_verdict": latest["current_ruling"]["verdict"],
                "prior_penalty": str(latest["current_ruling"]["penalty"] or "")[:400],
                "prior_ruling_summary": str(latest["current_ruling"]["ruling_summary"] or "")[:1000],
                "rebuttal_text": rebuttal,
            }

            try:
                async for evt in bailiff.stream_ndjson("/internal/appeal", payload):
                    kind = str(evt.get("event") or "message")
                    if wake_ms is None:
                        wake_ms = int((time.monotonic() - t_start) * 1000)
                    if kind == "wake":
                        evt["wake_ms"] = wake_ms
                        if evt.get("boot_id"):
                            wake_boot_id = str(evt["boot_id"])
                    elif kind == "checkpoint":
                        golden_id = evt.get("golden_checkpoint_id")
                    elif kind == "complete":
                        completed = evt
                        continue
                    elif kind == "error":
                        yield _sse("error", evt)
                        return
                    yield _sse(kind, evt)
            except Exception as exc:
                logger.warning("Appeal stream failed for %s: %s", case_id, exc)
                yield _sse("error", {"stage": "bailiff_appeal", "message": CHAMBERS_LOST})
                return

            if not completed:
                yield _sse("error", {"stage": "complete", "message": "Appeal stream ended early."})
                return

            pending_files = completed.pop("pending_files", [])
            try:
                get_db().save_appeal({
                    "case_id": case_id,
                    "appeal_number": appeal_number,
                    "rebuttal_text": rebuttal,
                    "verdict": completed["verdict"],
                    "penalty": completed["penalty"],
                    "ruling_summary": completed["ruling_summary"],
                    "evidence": completed.get("evidence", []),
                    "ungrounded_demoted": completed.get("ungrounded_demoted", 0),
                    "box_folder_id": completed.get("box_folder_id"),
                    "box_file_id": completed.get("box_file_id"),
                    "box_etag": completed.get("box_etag"),
                    "box_sha1": completed.get("box_sha1"),
                    "local_sha256": completed["local_sha256"],
                    "box_status": completed["box_status"],
                    "created_at": completed.get("created_at"),
                })
            except sqlite3.IntegrityError:
                yield _sse("error", {"stage": "save_appeal", "message": "Concurrent appeal conflict; please retry."})
                return
            except Exception as exc:
                yield _sse("error", {"stage": "save_appeal", "message": f"Failed to persist appeal: {str(exc)[:180]}"})
                return

            if completed["box_status"] == "PENDING_BOX_COMMIT" and pending_files:
                get_db().enqueue_box_outbox(case_id, appeal_number, pending_files, completed.get("box_folder_id"))

            yield _sse("complete", completed)
            async with _get_chambers_gate().reset():
                restore_res = await bailiff.restore_and_measure(golden_id=golden_id, old_boot_id=wake_boot_id)
            yield _sse("scratch_restore", restore_res)

    return StreamingResponse(
        stream_detached(event_stream()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


VERIFY_CONCURRENCY = 4
_verify_running: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}


def _expected_box_files(record: dict[str, Any]) -> list[dict[str, Any]]:
    """List every archived file with the SHA-256 recorded when it was filed, verdict first."""
    files = [
        {"name": f["name"], "box_file_id": f["file_id"], "local_sha256": f["sha256"]}
        for f in record.get("box_files") or []
    ]
    if not files:
        # Cases filed before per-file hashes were kept only have the verdict on record.
        files = [{
            "name": "verdict.json",
            "box_file_id": record["box_file_id"],
            "local_sha256": record["local_sha256"],
        }]
    files.sort(key=lambda f: f["name"] != "verdict.json")
    for appeal in record.get("appeals") or []:
        files.append({
            "name": f"appeal_v{appeal['appeal_number']}.json",
            "box_file_id": appeal.get("box_file_id"),
            "local_sha256": appeal["local_sha256"],
        })
    return files


async def _verify_case_files(record: dict[str, Any]) -> list[dict[str, Any]]:
    slots = asyncio.Semaphore(VERIFY_CONCURRENCY)

    async def check(expected: dict[str, Any]) -> dict[str, Any]:
        if not expected["box_file_id"]:
            return {**expected, "box_sha256": None, "status": "PENDING"}
        try:
            async with slots:
                live = await bailiff.verify_box_file(str(expected["box_file_id"]))
        except Exception as exc:
            logger.warning("Verification failed for %s in %s: %s", expected["name"], record["case_id"], exc)
            return {**expected, "box_sha256": None, "status": "UNAVAILABLE"}
        box_sha256 = str(live["box_sha256"])
        return {
            **expected,
            "box_sha256": box_sha256,
            "etag": live.get("etag", ""),
            "sha1": live.get("sha1", ""),
            "checked_at": live.get("checked_at"),
            "status": "MATCH" if box_sha256 == expected["local_sha256"] else "MISMATCH",
        }

    async with _get_chambers_gate().read():
        return list(await asyncio.gather(*(check(f) for f in _expected_box_files(record))))


@app.get("/api/cases/{case_id}/verify")
async def verify_case(case_id: str) -> JSONResponse:
    if not SAFE_ID_RE.fullmatch(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    record = get_db().get_case(case_id)
    if not record:
        raise HTTPException(status_code=404, detail="Case not found")
    box_file_id = record.get("box_file_id")
    if not box_file_id:
        return JSONResponse(
            status_code=409,
            content={
                "case_id": case_id,
                "box_status": record.get("box_status", "PENDING_BOX_COMMIT"),
                "verified": False,
                "message": "Case is awaiting permanent archive commit. Retry shortly.",
            },
        )
    # Visitors checking the same case at once share one set of Box reads.
    task = _verify_running.get(case_id)
    if task is None:
        task = asyncio.create_task(_verify_case_files(record))
        _verify_running[case_id] = task
        task.add_done_callback(lambda _done: _verify_running.pop(case_id, None))
    files = await asyncio.shield(task)

    if not any(f["status"] in ("MATCH", "MISMATCH") for f in files):
        raise HTTPException(
            status_code=502,
            detail="Box could not be reached for this check. Try again in a moment.",
        )
    verdict = files[0]
    return JSONResponse(
        content={
            "case_id": case_id,
            "box_file_id": verdict["box_file_id"],
            "local_sha256": verdict["local_sha256"],
            "box_sha256": verdict["box_sha256"],
            "etag": verdict.get("etag", ""),
            "sha1": verdict.get("sha1", ""),
            "verified": all(f["status"] == "MATCH" for f in files),
            "checked_at": next((f["checked_at"] for f in files if f.get("checked_at")), None),
            "files": files,
        }
    )


@app.get("/api/cases/{case_id}/receipt.svg")
async def get_receipt_svg(case_id: str) -> Response:
    if not SAFE_ID_RE.fullmatch(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    record = get_db().get_case(case_id)
    if not record:
        raise HTTPException(status_code=404, detail="Case not found")
    svg = render_receipt_svg(record)
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/cases/{case_id}/audio.mp3")
async def get_audio(case_id: str) -> FileResponse:
    if not SAFE_ID_RE.fullmatch(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    record = get_db().get_case(case_id)
    if not record or not record.get("audio_path"):
        raise HTTPException(status_code=404, detail="Spoken audio unavailable for this case")
    audio_path = Path(str(record["audio_path"])).resolve()
    audio_root = AUDIO_DIR.resolve()
    if not audio_path.is_relative_to(audio_root) or not audio_path.is_file():
        raise HTTPException(status_code=404, detail="Audio file not found")
    return FileResponse(audio_path, media_type="audio/mpeg")


@app.get("/api/cases/{case_id}/voice-rant")
async def get_voice_rant(case_id: str) -> FileResponse:
    if not SAFE_ID_RE.fullmatch(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    record = get_db().get_case(case_id)
    if not record or not record.get("voice_audio_path"):
        raise HTTPException(status_code=404, detail="Voice rant audio unavailable for this case")
    rant_path = Path(str(record["voice_audio_path"])).resolve()
    audio_root = AUDIO_DIR.resolve()
    if not rant_path.is_relative_to(audio_root) or not rant_path.is_file():
        raise HTTPException(status_code=404, detail="Voice rant file not found")
    media_type = str(record.get("voice_audio_mime") or "").strip().lower()
    if media_type not in ALLOWED_AUDIO_MIMES:
        media_type = "audio/webm"
    return FileResponse(rant_path, media_type=media_type)
