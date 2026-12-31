"""HTTP client from petty-clerk to petty-bailiff using internal X-Court-Seal auth."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

DEFAULT_BAILIFF_URL = "https://petty-bailiff-b6wzq.sprites.app"
COURT_SEAL_PATH = Path("/home/sprite/.court_seal")


def get_bailiff_url() -> str:
    return os.environ.get("BAILIFF_URL", DEFAULT_BAILIFF_URL).strip().rstrip("/")


def load_court_seal(path: Path = COURT_SEAL_PATH) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()


class BailiffClient:
    """Talks strictly to petty-bailiff over TLS with X-Court-Seal (zero provider keys)."""

    def __init__(
        self,
        base_url: str | None = None,
        seal_path: Path = COURT_SEAL_PATH,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or get_bailiff_url()).rstrip("/")
        self.seal_path = seal_path
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        seal = load_court_seal(self.seal_path)
        return {"X-Court-Seal": seal} if seal else {}

    async def health(self, timeout_s: float = 8.0) -> tuple[bool, dict[str, Any] | None]:
        try:
            async with httpx.AsyncClient(timeout=timeout_s, transport=self._transport) as client:
                resp = await client.get(f"{self.base_url}/internal/health", headers=self._headers())
            if resp.status_code == 200:
                return True, resp.json()
            return False, None
        except (httpx.TimeoutException, httpx.TransportError, ValueError):
            return False, None

    async def stream_ndjson(
        self,
        path: str,
        payload: dict[str, Any],
        timeout_s: float = 120.0,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream NDJSON lines from petty-bailiff, retrying brief connect blips during restore."""
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None

        for attempt in range(4):
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout_s, connect=20.0),
                    transport=self._transport,
                ) as client:
                    async with client.stream(
                        "POST",
                        url,
                        json=payload,
                        headers=self._headers(),
                    ) as resp:
                        if resp.status_code in (502, 503, 504) and attempt < 3:
                            await asyncio.sleep(1.0 + attempt * 0.75)
                            continue
                        if resp.status_code != 200:
                            err = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                            raise RuntimeError(f"Bailiff HTTP {resp.status_code}: {err}")
                        async for line in resp.aiter_lines():
                            stripped = line.strip()
                            if stripped:
                                yield json.loads(stripped)
                        return
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
                if attempt < 3:
                    await asyncio.sleep(1.0 + attempt * 0.75)
                    continue
                raise RuntimeError(f"Bailiff unreachable: {exc}") from exc

        raise RuntimeError(f"Bailiff stream failed: {last_exc}")

    async def verify_box_file(self, box_file_id: str) -> dict[str, Any]:
        """Read back a Box file, retrying while the chambers Sprite itself is unreachable."""
        for attempt in range(4):
            last_try = attempt == 3
            try:
                async with httpx.AsyncClient(timeout=40.0, transport=self._transport) as client:
                    resp = await client.post(
                        f"{self.base_url}/internal/verify",
                        json={"box_file_id": box_file_id},
                        headers=self._headers(),
                    )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError):
                if last_try:
                    raise
            else:
                if resp.status_code == 200:
                    return resp.json()
                # Chambers answers in JSON; an HTML 5xx comes from the proxy while the Sprite is down.
                from_proxy = "json" not in resp.headers.get("content-type", "")
                if last_try or resp.status_code not in (502, 503, 504) or not from_proxy:
                    raise RuntimeError(f"Verify HTTP {resp.status_code}: {resp.text[:240]}")
            await asyncio.sleep(1.0 + attempt)
        raise RuntimeError("Verify attempts exhausted")

    async def box_commit(
        self,
        case_id: str,
        appeal_number: int,
        files: list[dict[str, str]],
        box_folder_id: str | None = None,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=105.0, transport=self._transport) as client:
            resp = await client.post(
                f"{self.base_url}/internal/box_commit",
                json={
                    "case_id": case_id,
                    "appeal_number": appeal_number,
                    "box_folder_id": box_folder_id,
                    "files": files,
                },
                headers=self._headers(),
            )
        if resp.status_code != 200:
            raise RuntimeError(f"Box commit HTTP {resp.status_code}: {resp.text[:240]}")
        return resp.json()

    async def restore_and_measure(
        self,
        golden_id: str | None = None,
        *,
        old_boot_id: str | None = None,
        max_wait_s: float = 25.0,
    ) -> dict[str, Any]:
        """Trigger post-commit golden restore on petty-bailiff and verify real boot_id change."""
        if old_boot_id is None:
            _, pre_health = await self.health(timeout_s=5.0)
            old_boot_id = (pre_health or {}).get("boot_id")

        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=10.0, transport=self._transport) as client:
                while True:
                    resp = await client.post(
                        f"{self.base_url}/internal/restore",
                        json={"golden_id": golden_id} if golden_id else {},
                        headers=self._headers(),
                    )
                    # 409 means chambers is still finishing another request.
                    if resp.status_code != 409 or time.monotonic() - started > max_wait_s / 2:
                        break
                    await asyncio.sleep(0.5)
            if resp.status_code not in (200, 202):
                return {
                    "ok": False,
                    "status": "RESTORE_REJECTED",
                    "http_status": resp.status_code,
                    "old_boot_id": old_boot_id,
                    "boot_id_changed": False,
                    "ms": int((time.monotonic() - started) * 1000),
                }
            ack_data = resp.json()
        except (httpx.TimeoutException, httpx.TransportError, ValueError) as exc:
            return {
                "ok": False,
                "status": "RESTORE_ERROR",
                "error": str(exc)[:180],
                "old_boot_id": old_boot_id,
                "boot_id_changed": False,
                "ms": int((time.monotonic() - started) * 1000),
            }

        # Wait briefly so the detached restore process begins resetting the sprite.
        await asyncio.sleep(0.35)
        deadline = started + max_wait_s
        last_boot_id: str | None = None
        while time.monotonic() < deadline:
            ok, health_data = await self.health(timeout_s=3.0)
            if ok:
                new_boot_id = (health_data or {}).get("boot_id")
                last_boot_id = new_boot_id
                boot_changed = bool(old_boot_id and new_boot_id and new_boot_id != old_boot_id)
                if not old_boot_id or boot_changed:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    return {
                        "ok": True,
                        "status": "RESTORED",
                        "golden_checkpoint_id": ack_data.get("golden_checkpoint_id"),
                        "bailiff_env_secret_count": (health_data or {}).get("env_secret_count", 0),
                        "old_boot_id": old_boot_id,
                        "new_boot_id": new_boot_id,
                        "boot_id_changed": boot_changed,
                        "ms": elapsed_ms,
                    }
            await asyncio.sleep(0.25)

        return {
            "ok": False,
            "status": "RESTORE_TIMEOUT",
            "golden_checkpoint_id": ack_data.get("golden_checkpoint_id"),
            "old_boot_id": old_boot_id,
            "new_boot_id": last_boot_id,
            "boot_id_changed": False,
            "ms": int((time.monotonic() - started) * 1000),
        }
