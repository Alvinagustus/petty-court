"""Filings must finish even when the browser leaves before the ruling."""

import asyncio

import pytest

import clerk.background as background
import clerk.clerk_app as clerk_mod
from clerk.db import CourtDB


class SlowBailiff:
    def __init__(self):
        self.restores = 0

    async def stream_ndjson(self, path, payload):
        yield {"event": "wake", "boot_id": "b"}
        yield {"event": "checkpoint", "golden_checkpoint_id": "v2"}
        yield {"event": "box_commit", "box_status": "COMMITTED"}
        await asyncio.sleep(0.05)
        yield {
            "event": "complete", "verdict": "GUILTY", "penalty": "One apology.",
            "ruling_summary": "Petty.", "local_sha256": "a" * 64,
            "box_status": "COMMITTED", "box_file_id": "1",
        }

    async def restore_and_measure(self, golden_id=None, old_boot_id=None):
        await asyncio.sleep(0.05)
        self.restores += 1
        return {"ok": True, "ms": 1}


class JsonRequest:
    client = None

    def __init__(self, body):
        self.headers = {"content-type": "application/json"}
        self._body = body

    async def json(self):
        return self._body


async def _leave_after(response, marker):
    stream = response.body_iterator
    async for chunk in stream:
        if marker in chunk:
            await stream.aclose()
            return


@pytest.mark.parametrize("marker", [b"event: wake", b"event: box_commit", b"event: complete"])
def test_filing_and_appeal_survive_disconnect(tmp_path, monkeypatch, marker):
    db = CourtDB(tmp_path / "court.db")
    bailiff = SlowBailiff()
    monkeypatch.setattr(clerk_mod, "db", db)
    monkeypatch.setattr(clerk_mod, "bailiff", bailiff)

    async def scenario():
        filing = JsonRequest({"title": "t", "plaintiff_claim": "a", "defendant_rebuttal": "b"})
        await _leave_after(await clerk_mod.file_case(filing), marker)
        await background.wait_for_running()
        case_id = db.list_docket()[0]["case_id"]
        assert bailiff.restores == 1

        appeal = JsonRequest({"rebuttal_text": "New evidence."})
        await _leave_after(await clerk_mod.appeal_case(case_id, appeal), marker)
        await background.wait_for_running()
        assert db.get_case(case_id)["appeal_count"] == 1
        assert bailiff.restores == 2

    asyncio.run(scenario())
    assert not background._running


def test_unexpected_failure_reaches_client_as_error_event():
    async def broken():
        yield b"event: wake\n\n"
        raise RuntimeError("disk full at /home/sprite")

    async def collect():
        return b"".join([chunk async for chunk in background.stream_detached(broken())])

    body = asyncio.run(collect())
    assert b"event: error" in body
    assert b"/home/sprite" not in body


def test_sprite_hold_is_created_and_released(monkeypatch):
    calls = []

    async def record(method, name):
        calls.append((method, name))

    monkeypatch.setattr(background, "_call_tasks_api", record)

    async def scenario():
        async with background.hold_sprite_awake():
            assert [m for m, _ in calls] == ["PUT"]

    asyncio.run(scenario())
    assert [m for m, _ in calls] == ["PUT", "DELETE"]
    assert calls[0][1] == calls[1][1]
