"""Voice-only filings, the archived recording, and Box checks across a whole case."""

import asyncio
import base64
import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import bailiff.bailiff_server as chambers
import clerk.clerk_app as clerk_mod
from bailiff.epistemic_gate import run_epistemic_gate
from clerk.db import CourtDB
from clerk.outbox_worker import drain_due_outbox_once

SPOKEN = "My neighbor borrowed my ladder in June and he never brought it back to me at all."
RANT = b"fake-webm-bytes"


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


class FakeBox:
    """Stores uploads by ID so checks read back exactly what was filed."""

    def __init__(self):
        self.files = {}

    async def commit_case_files(self, case_id, artifacts, **_kwargs):
        out = []
        for item in artifacts:
            file_id = str(100 + len(self.files))
            self.files[file_id] = item["content_bytes"]
            out.append({"name": item["name"], "file_id": file_id, "etag": "0", "sha1": "s",
                        "sha256": _sha(item["content_bytes"]), "size": len(item["content_bytes"])})
        return {"status": "COMMITTED", "box_folder_id": "9", "files": out}


class FakeVoice:
    def __init__(self, transcript=SPOKEN, ok=True):
        self.reply = {"ok": ok, "status": "DEEPGRAM_OK" if ok else "STT_ERROR", "transcript": transcript, "ms": 1}

    async def transcribe(self, _audio, _mime):
        return self.reply

    async def synthesize(self, _text):
        return {"tts_status": "BROWSER_FALLBACK", "http_status": 503, "bytes": 0, "ms": 1, "audio_b64": ""}


class FakeJudge:
    model = "stub"

    def __init__(self):
        self.seen = []

    async def adjudicate(self, **kwargs):
        self.seen.append(kwargs)
        gate = run_epistemic_gate({}, kwargs["plaintiff_claim"], kwargs["defendant_rebuttal"])
        ruling = {"verdict": "GUILTY", "penalty": "Return the ladder.", "ruling_summary": "Petty.", "spoken_verdict": "Guilty."}
        return ruling, gate, {"pass1_ms": 1, "pass2_ms": 1, "gate_ms": 0}


class InProcessBailiff:
    """Connects the clerk straight to the real chambers event stream."""

    def __init__(self, box):
        self.box = box
        self.reads = 0

    async def stream_ndjson(self, path, payload):
        if path.endswith("/judge"):
            events = chambers._judge_events(payload["case_id"], chambers.JudgeRequest(**payload))
        else:
            events = chambers._appeal_events(payload["case_id"], chambers.AppealRequest(**payload))
        async for line in events:
            yield json.loads(line)

    async def verify_box_file(self, file_id):
        self.reads += 1
        await asyncio.sleep(0.01)
        if self.box.files[file_id] is None:
            raise RuntimeError("Box down")
        return {"box_file_id": file_id, "box_sha256": _sha(self.box.files[file_id]), "etag": "0", "sha1": "s", "checked_at": "now"}

    async def restore_and_measure(self, golden_id=None, old_boot_id=None):
        return {"ok": True, "ms": 1}


@pytest.fixture
def court(tmp_path, monkeypatch):
    box, judge = FakeBox(), FakeJudge()
    monkeypatch.setattr(chambers, "box_client", box)
    monkeypatch.setattr(chambers, "nebius_judge", judge)
    monkeypatch.setattr(chambers, "deepgram_client", FakeVoice())
    monkeypatch.setattr(chambers, "SCRATCH_ROOT", tmp_path / "scratch")
    monkeypatch.setattr(clerk_mod, "db", CourtDB(tmp_path / "court.db"))
    monkeypatch.setattr(clerk_mod, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(clerk_mod, "bailiff", InProcessBailiff(box))
    with TestClient(clerk_mod.app) as client:
        yield client, box, judge


def _file_rant(client, **fields):
    resp = client.post("/api/cases", data=fields, files={"audio": ("rant.webm", RANT, "audio/webm")})
    assert resp.status_code == 200
    return resp.text


def test_recording_alone_files_a_case_and_is_archived(court):
    client, box, judge = court
    _file_rant(client)
    case = client.get("/api/docket").json()["cases"][0]
    detail = client.get(f"/api/cases/{case['case_id']}").json()
    assert detail["plaintiff_claim"] == detail["voice_transcript"] == SPOKEN
    assert detail["defendant_rebuttal"] == ""
    assert SPOKEN.startswith(detail["title"].removesuffix("...")) and len(detail["title"]) <= 75
    assert judge.seen[0]["voice_transcript"] == ""
    names = [f["name"] for f in detail["box_files"]]
    assert names == ["exhibit.json", "verdict.json", "ruling.md", "voice-rant.webm"]
    assert RANT in box.files.values()
    exhibit = json.loads(box.files[detail["box_files"][0]["file_id"]])
    assert exhibit["voice_recording_sha256"] == _sha(RANT)


@pytest.mark.parametrize("ok,expected", [(True, "No speech was heard"), (False, "could not be transcribed")])
def test_silent_or_failed_recording_asks_for_another(court, monkeypatch, ok, expected):
    client, box, _ = court
    monkeypatch.setattr(chambers, "deepgram_client", FakeVoice(transcript="", ok=ok))
    body = _file_rant(client)
    assert "event: error" in body and expected in body
    assert client.get("/api/docket").json()["cases"] == [] and not box.files


def test_written_filing_still_needs_both_sides(court):
    client, _, _ = court
    assert client.post("/api/cases", json={"plaintiff_claim": "Only one side."}).status_code == 400
    with pytest.raises(ValidationError):
        chambers.JudgeRequest(case_id="PC-1", title="t", plaintiff_claim="Only one side.")


def test_check_covers_recording_and_appeals_and_names_the_changed_file(court):
    client, box, _ = court
    _file_rant(client)
    cid = client.get("/api/docket").json()["cases"][0]["case_id"]
    assert client.post(f"/api/cases/{cid}/appeal", json={"rebuttal_text": "I returned it."}).status_code == 200

    result = client.get(f"/api/cases/{cid}/verify").json()
    assert result["verified"] is True
    assert [f["name"] for f in result["files"]] == [
        "verdict.json", "exhibit.json", "ruling.md", "voice-rant.webm", "appeal_v2.json"]

    ids = {f["name"]: f["box_file_id"] for f in result["files"]}
    box.files[ids["voice-rant.webm"]] = b"edited"
    result = client.get(f"/api/cases/{cid}/verify").json()
    assert result["verified"] is False
    assert [f["name"] for f in result["files"] if f["status"] == "MISMATCH"] == ["voice-rant.webm"]

    box.files[ids["voice-rant.webm"]] = None
    result = client.get(f"/api/cases/{cid}/verify").json()
    assert result["verified"] is False
    assert [f["status"] for f in result["files"]].count("UNAVAILABLE") == 1

    for file_id in box.files:
        box.files[file_id] = None
    assert client.get(f"/api/cases/{cid}/verify").status_code == 502


def test_simultaneous_checks_share_box_reads(court):
    client, _, _ = court
    _file_rant(client)
    cid = client.get("/api/docket").json()["cases"][0]["case_id"]
    clerk_mod.bailiff.reads = 0

    async def both():
        return await asyncio.gather(clerk_mod.verify_case(cid), clerk_mod.verify_case(cid))

    first, second = asyncio.run(both())
    assert first.body == second.body
    assert clerk_mod.bailiff.reads == 4


def test_queued_upload_records_every_file_hash(court):
    client, box, _ = court
    _file_rant(client)
    db = clerk_mod.db
    cid = db.list_docket()[0]["case_id"]
    files = [{"name": "verdict.json", "mime": "application/json", "content_b64": base64.b64encode(b"{}").decode()}]
    job = db.enqueue_box_outbox(cid, 0, files)
    with db._connect() as conn:
        conn.execute("UPDATE box_outbox SET next_retry_at = 0 WHERE id = ?", (job,))

    class Retry:
        async def box_commit(self, **_kwargs):
            return {"status": "COMMITTED", "box_file_id": "7", "files": [
                {"name": "verdict.json", "file_id": "7", "sha256": _sha(b"{}")}]}

    assert asyncio.run(drain_due_outbox_once(db, Retry())) == 1
    assert db.get_case(cid)["box_files"][0]["sha256"] == _sha(b"{}")


def test_large_recording_fits_the_retry_queue():
    encoded = "A" * 6_990_000
    item = chambers.CommitFileItem(name="voice-rant.webm", content_b64=encoded, mime="audio/webm")
    assert len(item.content_b64) == len(encoded)


def test_appeal_sends_both_original_statements_and_the_prior_ruling_apart(court):
    client, _, judge = court
    claim, defense = "He borrowed my drill. " * 45, "I returned the drill in May."
    client.post("/api/cases", json={"title": "Drill", "plaintiff_claim": claim, "defendant_rebuttal": defense})
    cid = client.get("/api/docket").json()["cases"][0]["case_id"]
    assert client.post(f"/api/cases/{cid}/appeal", json={"rebuttal_text": "My sister saw it."}).status_code == 200
    seen = judge.seen[-1]
    assert (seen["plaintiff_claim"], seen["defendant_rebuttal"]) == (claim.strip(), defense)
    assert seen["appeal_text"] == "My sister saw it."
    assert seen["prior_ruling"] == {"verdict": "GUILTY", "penalty": "Return the ladder.", "ruling_summary": "Petty."}


def test_latest_appeal_becomes_the_ruling_shown(court, monkeypatch):
    client, box, judge = court
    client.post("/api/cases", json={"title": "Drill", "plaintiff_claim": "He took my drill.", "defendant_rebuttal": "I gave it back."})
    before = client.get("/api/docket").json()["cases"][0]
    cid = before["case_id"]
    assert before["current_ruling"]["appeal_number"] is None and before["current_ruling"]["verdict"] == "GUILTY"

    async def overturn(**kwargs):
        judge.seen.append(kwargs)
        extracted = {"facts": [{"claim": "c", "verbatim_quote": "My sister saw it"}]}
        gate = run_epistemic_gate(extracted, kwargs["plaintiff_claim"], kwargs["defendant_rebuttal"], appeal_text=kwargs["appeal_text"])
        ruling = {"verdict": "NOT_GUILTY", "penalty": "Nothing owed.", "ruling_summary": "Overturned.", "spoken_verdict": "Go home."}
        return ruling, gate, {"pass1_ms": 1, "pass2_ms": 1, "gate_ms": 0}

    monkeypatch.setattr(judge, "adjudicate", overturn)
    for text in ("My sister saw it.", "My sister saw it twice."):
        assert client.post(f"/api/cases/{cid}/appeal", json={"rebuttal_text": text}).status_code == 200
    # A second appeal is heard against the ruling it challenges.
    assert judge.seen[-1]["prior_ruling"]["verdict"] == "NOT_GUILTY"

    row = client.get("/api/docket").json()["cases"][0]
    case = client.get(f"/api/cases/{cid}").json()
    for record in (row, case):
        assert record["verdict"] == "GUILTY"
        assert record["current_ruling"]["verdict"] == "NOT_GUILTY"
        assert record["current_ruling"]["appeal_number"] == 3
    assert case["current_ruling"]["facts_verified"] == 1
    assert _sha(box.files[case["current_ruling"]["box_file_id"]]) == case["current_ruling"]["local_sha256"]

    receipt = client.get(f"/api/cases/{cid}/receipt.svg").text
    assert ">NOT GUILTY<" in receipt and ">GUILTY<" not in receipt
    assert "From the ruling on appeal 3" in receipt and "Appeal 3 SHA-256" in receipt
    assert case["current_ruling"]["local_sha256"][:32] in receipt


def test_archived_appeal_updates_the_ruling_shown(court):
    client, _, _ = court
    _file_rant(client)
    cid = client.get("/api/docket").json()["cases"][0]["case_id"]
    client.post(f"/api/cases/{cid}/appeal", json={"rebuttal_text": "I returned it."})
    db = clerk_mod.db
    with db._connect() as conn:
        conn.execute("UPDATE appeals SET box_status = 'PENDING_BOX_COMMIT', box_file_id = NULL WHERE case_id = ?", (cid,))
    assert db.get_case(cid)["current_ruling"]["box_status"] == "PENDING_BOX_COMMIT"
    assert db.list_docket()[0]["current_ruling"]["box_file_id"] is None
