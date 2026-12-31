"""Append-only Box API client operating strictly through the Sprites host gateway.

Hard invariants:
- Uploads always hit /upload/files/content with multipart `attributes` BEFORE `file`.
- Zero removal operations exist anywhere in this module.
- Live filings use a 15s cutoff and fall back cleanly to PENDING_BOX_COMMIT.
- Outbox retries use bounded exponential backoff up to 90s per invocation.
- Integrity verification downloads live bytes and recomputes SHA-256 alongside etag/sha1.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .connectors import BOX_GATEWAY_URL

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
LIVE_CUTOFF_SECONDS = 15.0
OUTBOX_RETRY_BUDGET_SECONDS = 90.0
BOX_ID_RE = re.compile(r"^\d{1,32}$")


def _validate_box_id(value: str, label: str = "box_id") -> str:
    cleaned = str(value or "").strip()
    if not BOX_ID_RE.fullmatch(cleaned):
        raise BoxPermanentError(f"Invalid {label}")
    return cleaned


class BoxTransientError(RuntimeError):
    """Retryable Box gateway error (e.g., oauth_unreachable, 429, 5xx, timeout)."""


class BoxPermanentError(RuntimeError):
    """Non-retryable Box client or size-limit error."""


@dataclass
class BoxFileRecord:
    name: str
    file_id: str
    etag: str
    sha1: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "file_id": self.file_id,
            "etag": self.etag,
            "sha1": self.sha1,
            "sha256": self.sha256,
            "size": self.size,
        }


def build_upload_multipart(
    filename: str,
    folder_id: str,
    content: bytes,
    mime_type: str,
) -> list[tuple[str, tuple[str | None, Any, str]]]:
    """Build multipart form parts with `attributes` strictly BEFORE `file`."""
    if len(content) > MAX_UPLOAD_BYTES:
        raise BoxPermanentError(f"File {filename} exceeds 50 MiB limit")
    attributes_json = json.dumps(
        {"name": filename, "parent": {"id": folder_id}},
        separators=(",", ":"),
    )
    return [
        ("attributes", (None, attributes_json, "application/json")),
        ("file", (filename, content, mime_type)),
    ]


def _extract_conflict_id(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    conflicts = body.get("context_info", {}).get("conflicts")
    if isinstance(conflicts, list) and conflicts and isinstance(conflicts[0], dict):
        cid = conflicts[0].get("id")
        return str(cid) if cid is not None else None
    if isinstance(conflicts, dict) and conflicts.get("id") is not None:
        return str(conflicts["id"])
    return None


def _is_transient_status(status_code: int, body_text: str) -> bool:
    if status_code in (408, 425, 429) or status_code >= 500:
        return True
    lower = body_text.lower()
    return "oauth_unreachable" in lower or "temporarily unavailable" in lower


class BoxClient:
    """Append-only Box client using zero Authorization headers (gateway-injected)."""

    def __init__(
        self,
        base_url: str = BOX_GATEWAY_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self._folder_cache: dict[tuple[str, str], str] = {}

    def _new_client(self, timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=min(timeout_s, 10.0)),
            transport=self._transport,
        )

    async def _request_with_backoff(
        self,
        method: str,
        path: str,
        *,
        deadline: float,
        json_body: dict[str, Any] | None = None,
        files: list[tuple[str, tuple[str | None, Any, str]]] | None = None,
        allow_409: bool = False,
        stream_bytes: bool = False,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        delay = 1.0
        last_exc: Exception | None = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                raise BoxTransientError(f"Box gateway budget exhausted for {path}: {last_exc}")

            timeout_s = max(1.0, min(remaining, 15.0))
            try:
                async with self._new_client(timeout_s) as client:
                    if stream_bytes:
                        async with client.stream(method, url) as resp:
                            if resp.status_code == 200:
                                chunks: list[bytes] = []
                                total = 0
                                async for chunk in resp.aiter_bytes():
                                    total += len(chunk)
                                    if total > MAX_DOWNLOAD_BYTES:
                                        raise BoxPermanentError("Box download exceeds 64 MiB limit")
                                    chunks.append(chunk)
                                body = b"".join(chunks)
                                return httpx.Response(
                                    status_code=200,
                                    headers=resp.headers,
                                    content=body,
                                    request=resp.request,
                                )
                            text = (await resp.aread()).decode("utf-8", errors="replace")
                            if _is_transient_status(resp.status_code, text):
                                raise BoxTransientError(f"HTTP {resp.status_code}: {text[:240]}")
                            raise BoxPermanentError(f"HTTP {resp.status_code}: {text[:240]}")

                    resp = await client.request(
                        method,
                        url,
                        json=json_body,
                        files=files,
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    raise BoxTransientError(f"Box transport timeout for {path}: {exc}") from exc
                await asyncio.sleep(min(delay, remaining - 0.1))
                delay = min(delay * 2.0, 12.0)
                continue

            if resp.status_code in (200, 201):
                return resp
            if allow_409 and resp.status_code == 409:
                return resp

            text = resp.text[:300]
            if _is_transient_status(resp.status_code, text):
                last_exc = BoxTransientError(f"HTTP {resp.status_code}: {text}")
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    raise last_exc
                await asyncio.sleep(min(delay, remaining - 0.1))
                delay = min(delay * 2.0, 12.0)
                continue

            raise BoxPermanentError(f"Box HTTP {resp.status_code} on {path}: {text}")

    async def ensure_folder(self, parent_id: str, name: str, deadline: float) -> str:
        safe_parent = _validate_box_id(parent_id, "parent_id")
        cache_key = (safe_parent, name)
        if cache_key in self._folder_cache:
            return self._folder_cache[cache_key]

        resp = await self._request_with_backoff(
            "POST",
            "/2.0/folders",
            deadline=deadline,
            json_body={"name": name, "parent": {"id": safe_parent}},
            allow_409=True,
        )
        if resp.status_code == 201:
            folder_id = str(resp.json()["id"])
            self._folder_cache[cache_key] = folder_id
            return folder_id

        conflict_id = _extract_conflict_id(resp)
        if conflict_id:
            self._folder_cache[cache_key] = conflict_id
            return conflict_id

        items_resp = await self._request_with_backoff(
            "GET",
            f"/2.0/folders/{safe_parent}/items?limit=1000",
            deadline=deadline,
        )
        for entry in items_resp.json().get("entries", []):
            if entry.get("type") == "folder" and entry.get("name") == name:
                folder_id = str(entry["id"])
                self._folder_cache[cache_key] = folder_id
                return folder_id

        raise BoxPermanentError(f"Unable to resolve existing folder {name} under {safe_parent}")

    async def ensure_case_folder(self, case_id: str, deadline: float) -> str:
        root_id = await self.ensure_folder("0", "PettyCourt", deadline)
        cases_id = await self.ensure_folder(root_id, "cases", deadline)
        return await self.ensure_folder(cases_id, case_id, deadline)

    async def upload_file_append_only(
        self,
        folder_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        deadline: float,
    ) -> BoxFileRecord:
        safe_folder = _validate_box_id(folder_id, "folder_id")
        sha256_hex = hashlib.sha256(content).hexdigest()
        local_sha1 = hashlib.sha1(content).hexdigest().lower()
        parts = build_upload_multipart(filename, safe_folder, content, mime_type)

        resp = await self._request_with_backoff(
            "POST",
            "/upload/files/content",
            deadline=deadline,
            files=parts,
            allow_409=True,
        )
        if resp.status_code == 201:
            entry = resp.json()["entries"][0]
            return BoxFileRecord(
                name=filename,
                file_id=str(entry["id"]),
                etag=str(entry.get("etag") or ""),
                sha1=str(entry.get("sha1") or ""),
                sha256=sha256_hex,
                size=len(content),
            )

        conflict_id = _extract_conflict_id(resp)
        if not conflict_id:
            items_resp = await self._request_with_backoff(
                "GET",
                f"/2.0/folders/{safe_folder}/items?limit=1000",
                deadline=deadline,
            )
            for entry in items_resp.json().get("entries", []):
                if entry.get("type") == "file" and entry.get("name") == filename:
                    conflict_id = str(entry["id"])
                    break

        if not conflict_id:
            raise BoxPermanentError(f"Box 409 conflict without resolvable file id for {filename}")

        safe_conflict_id = _validate_box_id(conflict_id, "conflict_id")
        meta_resp = await self._request_with_backoff(
            "GET",
            f"/2.0/files/{safe_conflict_id}?fields=id,name,etag,sha1,size",
            deadline=deadline,
        )
        meta = meta_resp.json()
        remote_sha1 = str(meta.get("sha1") or "").strip().lower()
        if not remote_sha1 or remote_sha1 != local_sha1:
            raise BoxPermanentError("Filename conflict with mismatched content")
        return BoxFileRecord(
            name=filename,
            file_id=str(meta["id"]),
            etag=str(meta.get("etag") or ""),
            sha1=str(meta.get("sha1") or ""),
            sha256=sha256_hex,
            size=int(meta.get("size") or len(content)),
        )

    async def commit_case_files(
        self,
        case_id: str,
        files: list[dict[str, Any]],
        *,
        box_folder_id: str | None = None,
        budget_seconds: float = LIVE_CUTOFF_SECONDS,
    ) -> dict[str, Any]:
        """Upload one or more case artifacts append-only within a bounded time budget."""
        deadline = time.monotonic() + budget_seconds
        folder_id = (
            _validate_box_id(box_folder_id, "box_folder_id")
            if box_folder_id is not None
            else await self.ensure_case_folder(case_id, deadline)
        )

        uploaded: list[dict[str, Any]] = []
        for item in files:
            name = str(item["name"])
            raw = item["content_bytes"]
            mime = str(item.get("mime", "application/json"))
            record = await self.upload_file_append_only(folder_id, name, raw, mime, deadline)
            uploaded.append(record.to_dict())

        return {
            "status": "COMMITTED",
            "box_folder_id": folder_id,
            "files": uploaded,
        }

    async def verify_file(self, file_id: str, budget_seconds: float = 30.0) -> dict[str, Any]:
        """Fetch Box metadata and live file bytes, computing SHA-256 directly from bytes."""
        safe_file_id = _validate_box_id(file_id, "file_id")
        deadline = time.monotonic() + budget_seconds
        meta_resp = await self._request_with_backoff(
            "GET",
            f"/2.0/files/{safe_file_id}?fields=id,name,etag,sha1,size",
            deadline=deadline,
        )
        meta = meta_resp.json()
        content_resp = await self._request_with_backoff(
            "GET",
            f"/2.0/files/{safe_file_id}/content",
            deadline=deadline,
            stream_bytes=True,
        )
        raw_bytes = content_resp.content
        computed_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        return {
            "box_file_id": str(meta["id"]),
            "name": str(meta.get("name") or ""),
            "box_sha256": computed_sha256,
            "etag": str(meta.get("etag") or ""),
            "sha1": str(meta.get("sha1") or ""),
            "size": len(raw_bytes),
        }
