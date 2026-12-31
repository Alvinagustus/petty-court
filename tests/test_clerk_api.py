"""Tests for clerk SQLite store, rate limiting, outbox recovery, and FastAPI routes."""

import base64
from pathlib import Path

import pytest

from clerk.db import CourtDB
from clerk.outbox_worker import drain_due_outbox_once


def test_sqlite_rate_limit_and_outbox_recovery(tmp_path: Path):
    db = CourtDB(tmp_path / "court.db")

    for _ in range(5):
        ok, err = db.check_and_record_rate_limit("1.2.3.4", ip_limit=5, now=1000.0)
        assert ok is True
        assert err is None
    blocked, msg = db.check_and_record_rate_limit("1.2.3.4", ip_limit=5, now=1050.0)
    assert blocked is False
    assert "5 live filings" in (msg or "")

    # Different IP is allowed until global cap.
    ok_other, _ = db.check_and_record_rate_limit("5.6.7.8", ip_limit=5, now=1050.0)
    assert ok_other is True

    db.save_case({
        "case_id": "PC-OUTBOX-1",
        "title": "Outbox Recovery Case",
        "plaintiff_claim": "Claim text",
        "defendant_rebuttal": "Rebuttal text",
        "verdict": "MUTUAL_PETTINESS",
        "penalty": "Share fries.",
        "ruling_summary": "Both parties are petty.",
        "evidence": [],
        "facts_verified": 2,
        "ungrounded_demoted": 0,
        "local_sha256": "a" * 64,
        "box_status": "PENDING_BOX_COMMIT",
        "tts_status": "BROWSER_FALLBACK",
        "telemetry": {"wake_ms": 120},
    })
    files = [
        {
            "name": "verdict.json",
            "mime": "application/json",
            "content_b64": base64.b64encode(b"{}").decode("ascii"),
        }
    ]
    job_id = db.enqueue_box_outbox("PC-OUTBOX-1", 0, files)
    assert db.count_pending_outbox_jobs() == 1

    # Simulate job being due and retrying successfully.
    with db._connect() as conn:
        conn.execute("UPDATE box_outbox SET next_retry_at = 0 WHERE id = ?", (job_id,))

    class FakeBailiff:
        async def box_commit(self, case_id, appeal_number, files, box_folder_id=None):
            assert case_id == "PC-OUTBOX-1"
            assert appeal_number == 0
            return {
                "status": "COMMITTED",
                "box_folder_id": "555",
                "box_file_id": "777",
                "box_etag": "0",
                "box_sha1": "def456",
            }

    import asyncio

    committed = asyncio.run(drain_due_outbox_once(db, FakeBailiff()))
    assert committed == 1
    assert db.count_pending_outbox_jobs() == 0

    case = db.get_case("PC-OUTBOX-1")
    assert case is not None
    assert case["box_status"] == "COMMITTED"
    assert case["box_file_id"] == "777"


def test_appeal_increments_count_and_preserves_prior_case(tmp_path: Path):
    db = CourtDB(tmp_path / "court.db")
    db.save_case({
        "case_id": "PC-APP-1",
        "title": "Charger Case",
        "plaintiff_claim": "My charger.",
        "defendant_rebuttal": "My bag.",
        "verdict": "GUILTY",
        "penalty": "Return it.",
        "ruling_summary": "Return the charger.",
        "evidence": [],
        "local_sha256": "b" * 64,
        "box_status": "COMMITTED",
        "box_folder_id": "321",
        "box_file_id": "654",
        "tts_status": "DEEPGRAM_OK",
        "telemetry": {},
    })
    db.save_appeal({
        "case_id": "PC-APP-1",
        "appeal_number": 2,
        "rebuttal_text": "I brought a new cable.",
        "verdict": "DISMISSED",
        "penalty": "Case closed.",
        "ruling_summary": "Replaced with equal cable.",
        "evidence": [],
        "box_folder_id": "321",
        "box_file_id": "987",
        "local_sha256": "c" * 64,
        "box_status": "COMMITTED",
    })
    detail = db.get_case("PC-APP-1")
    assert detail is not None
    assert detail["appeal_count"] == 1
    assert len(detail["appeals"]) == 1
    assert detail["appeals"][0]["box_file_id"] == "987"
    assert detail["box_file_id"] == "654"


def test_clerk_api_routes_sse_order_and_validation(tmp_path: Path, monkeypatch):
    import os
    from fastapi.testclient import TestClient
    import clerk.clerk_app as clerk_mod

    for key in list(os.environ.keys()):
        if clerk_mod._SECRET_ENV_PATTERN.search(key):
            monkeypatch.delenv(key, raising=False)

    test_db = CourtDB(tmp_path / "api.db")
    monkeypatch.setattr(clerk_mod, "db", test_db)
    monkeypatch.setattr(clerk_mod, "AUDIO_DIR", tmp_path / "audio")

    class StubBailiff:
        async def health(self, timeout_s=5.0):
            return True, {"env_secret_count": 0, "golden_checkpoint_id": "v2", "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017"}

        async def stream_ndjson(self, path, payload, timeout_s=120.0):
            yield {"event": "wake", "env_secret_count": 0}
            yield {"event": "checkpoint", "golden_checkpoint_id": "v2"}
            yield {"event": "epistemic_gate", "facts_verified": 1, "ungrounded_demoted": 1, "evidence": []}
            yield {"event": "box_commit", "box_status": "COMMITTED", "box_file_id": "111", "local_sha256": "d" * 64}
            yield {"event": "tts", "tts_status": "BROWSER_FALLBACK", "http_status": 503, "bytes": 0, "ms": 120, "audio_b64": ""}
            yield {
                "event": "complete",
                "verdict": "MUTUAL_PETTINESS",
                "penalty": "Share noodles.",
                "ruling_summary": "Both guilty.",
                "spoken_verdict": "Share noodles.",
                "evidence": [],
                "facts_verified": 1,
                "hearsay_count": 0,
                "hyperbole_count": 0,
                "ungrounded_demoted": 1,
                "injection_detected": False,
                "box_status": "COMMITTED",
                "box_folder_id": "10",
                "box_file_id": "111",
                "box_etag": "0",
                "box_sha1": "abc",
                "local_sha256": "d" * 64,
                "tts_status": "BROWSER_FALLBACK",
                "tts_http_status": 503,
                "audio_b64": "",
                "timings": {"pass1_ms": 200, "pass2_ms": 180, "gate_ms": 2, "box_ms": 300, "tts_ms": 120},
            }

        async def verify_box_file(self, box_file_id):
            return {
                "box_file_id": box_file_id,
                "box_sha256": "d" * 64,
                "etag": "0",
                "sha1": "abc",
                "checked_at": "2026-12-31T01:00:00+00:00",
            }

        async def restore_and_measure(self, golden_id=None, old_boot_id=None):
            return {"ok": True, "status": "RESTORED", "golden_checkpoint_id": golden_id, "ms": 1150}

    monkeypatch.setattr(clerk_mod, "bailiff", StubBailiff())

    with TestClient(clerk_mod.app) as client:
        assert client.get("/api/health").json()["clerk_env_secret_count"] == 0
        assert client.post("/api/cases", json={"plaintiff_claim": "   ", "defendant_rebuttal": "x"}).status_code == 400
        assert client.post("/api/cases", json={"plaintiff_claim": "a" * 1001, "defendant_rebuttal": "x"}).status_code == 400

        resp = client.post("/api/cases", json={"exhibit_slug": "emergency-ramen"})
        assert resp.status_code == 200
        events = [
            line.split(":", 1)[1].strip()
            for line in resp.text.splitlines()
            if line.startswith("event:")
        ]
        assert events.index("complete") < events.index("scratch_restore")

        docket = client.get("/api/docket").json()["cases"]
        assert len(docket) == 1
        cid = docket[0]["case_id"]
        assert docket[0]["telemetry"]["scratch_restore_ms"] == 1150

        svg_resp = client.get(f"/api/cases/{cid}/receipt.svg")
        assert svg_resp.status_code == 200
        assert "image/svg+xml" in svg_resp.headers["content-type"]

        verify = client.get(f"/api/cases/{cid}/verify").json()
        assert verify["verified"] is True
        assert verify["local_sha256"] == verify["box_sha256"]

        # GET /api/cases/{id} returns full case detail + rejects unknown/invalid IDs.
        detail_resp = client.get(f"/api/cases/{cid}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["case_id"] == cid
        assert detail["plaintiff_claim"]
        assert detail["defendant_rebuttal"]
        assert isinstance(detail["appeals"], list)
        assert client.get("/api/cases/NO-SUCH-CASE-999").status_code == 404
        assert client.get("/api/cases/bad$id").status_code == 400

        # Static Swiss Editorial UI shell assets are served cleanly.
        idx = client.get("/")
        assert idx.status_code == 200
        assert "/static/styles.css" in idx.text
        assert "/static/app.js" in idx.text
        assert "Petty Court" in idx.text
        assert client.get("/static/styles.css").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/assets/hero-chambers.jpg").status_code == 200
        assert client.get("/static/assets/wiretap-bg.jpg").status_code == 200


def test_restore_and_measure_waits_for_boot_id_change(tmp_path: Path):
    import asyncio
    import httpx
    from clerk.bailiff_client import BailiffClient

    seal_file = tmp_path / "seal"
    seal_file.write_text("test-seal", encoding="utf-8")

    # Sequence: pre-restore health (old), restore POST (202), stale health (old), restarted health (new).
    health_boots = ["boot-old-1111", "boot-old-1111", "boot-new-2222"]
    health_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_calls
        if request.url.path == "/internal/health":
            boot = health_boots[min(health_calls, len(health_boots) - 1)]
            health_calls += 1
            return httpx.Response(200, json={"status": "ok", "boot_id": boot, "env_secret_count": 0})
        if request.url.path == "/internal/restore":
            return httpx.Response(202, json={"ack": True, "golden_checkpoint_id": "v2"})
        return httpx.Response(404)

    client = BailiffClient(
        base_url="http://bailiff.test",
        seal_path=seal_file,
        transport=httpx.MockTransport(handler),
    )
    res = asyncio.run(client.restore_and_measure(golden_id="v2", max_wait_s=5.0))
    assert res["ok"] is True
    assert res["status"] == "RESTORED"
    assert res["old_boot_id"] == "boot-old-1111"
    assert res["new_boot_id"] == "boot-new-2222"
    assert res["boot_id_changed"] is True
    assert health_calls == 3

    # Timeout case when boot_id never changes.
    def stuck_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/health":
            return httpx.Response(200, json={"status": "ok", "boot_id": "boot-stuck", "env_secret_count": 0})
        if request.url.path == "/internal/restore":
            return httpx.Response(202, json={"ack": True, "golden_checkpoint_id": "v2"})
        return httpx.Response(404)

    stuck_client = BailiffClient(
        base_url="http://bailiff.test",
        seal_path=seal_file,
        transport=httpx.MockTransport(stuck_handler),
    )
    timeout_res = asyncio.run(stuck_client.restore_and_measure(golden_id="v2", max_wait_s=0.8))
    assert timeout_res["ok"] is False
    assert timeout_res["status"] == "RESTORE_TIMEOUT"
    assert timeout_res["old_boot_id"] == "boot-stuck"
    assert timeout_res["new_boot_id"] == "boot-stuck"
    assert timeout_res["boot_id_changed"] is False


def test_bailiff_health_and_wake_expose_boot_id(tmp_path: Path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    import bailiff.bailiff_server as b_mod
    from bailiff.epistemic_gate import GateResult

    monkeypatch.setattr(b_mod, "load_court_seal", lambda: "seal-abc")
    monkeypatch.setattr(b_mod, "load_golden_checkpoint_id", lambda: "v2")

    async def fake_adjudicate(**kwargs):
        return (
            {"verdict": "GUILTY", "penalty": "Buy coffee.", "ruling_summary": "Guilty.", "spoken_verdict": "Guilty."},
            GateResult(),
            {"pass1_ms": 10, "gate_ms": 1, "pass2_ms": 10},
        )

    class FakeBox:
        async def commit_case_files(self, *args, **kwargs):
            return {
                "status": "COMMITTED",
                "box_folder_id": "1",
                "files": [{"name": "verdict.json", "file_id": "2", "etag": "0", "sha1": "s", "sha256": "h"}],
            }

    class FakeDeepgram:
        async def synthesize(self, text):
            return {"tts_status": "BROWSER_FALLBACK", "http_status": 503, "bytes": 0, "ms": 5, "audio_b64": ""}

    monkeypatch.setattr(b_mod.nebius_judge, "adjudicate", fake_adjudicate)
    monkeypatch.setattr(b_mod, "box_client", FakeBox())
    monkeypatch.setattr(b_mod, "deepgram_client", FakeDeepgram())
    monkeypatch.setattr(b_mod, "SCRATCH_ROOT", tmp_path / "scratch")

    with TestClient(b_mod.app) as client:
        h = client.get("/internal/health", headers={"X-Court-Seal": "seal-abc"})
        assert h.status_code == 200
        boot_id = h.json()["boot_id"]
        assert boot_id == b_mod.BOOT_ID
        assert len(boot_id) >= 32

        resp = client.post(
            "/internal/judge",
            headers={"X-Court-Seal": "seal-abc"},
            json={
                "case_id": "PC-BOOT-TEST",
                "title": "Boot ID Test",
                "plaintiff_claim": "Claim",
                "defendant_rebuttal": "Rebuttal",
            },
        )
        assert resp.status_code == 200
        first_event = json.loads(resp.text.splitlines()[0])
        assert first_event["event"] == "wake"
        assert first_event["boot_id"] == boot_id


def test_bailiff_restore_returns_409_when_job_active(monkeypatch):
    from fastapi.testclient import TestClient
    import bailiff.bailiff_server as b_mod

    monkeypatch.setattr(b_mod, "load_court_seal", lambda: "seal-abc")
    monkeypatch.setattr(b_mod, "load_golden_checkpoint_id", lambda: "v2")
    monkeypatch.setattr(b_mod, "_active_jobs", 1)

    with TestClient(b_mod.app) as client:
        resp = client.post("/internal/restore", headers={"X-Court-Seal": "seal-abc"}, json={"golden_id": "v2"})
        assert resp.status_code == 409
        assert resp.json()["active_jobs"] == 1


def test_outbox_terminal_failure_stops_retrying(tmp_path: Path):
    import asyncio
    db = CourtDB(tmp_path / "fail.db")
    db.save_case({
        "case_id": "PC-FAIL-1",
        "title": "Permanent Box Failure",
        "plaintiff_claim": "Claim",
        "defendant_rebuttal": "Rebuttal",
        "verdict": "DISMISSED",
        "penalty": "None",
        "ruling_summary": "Dismissed.",
        "evidence": [],
        "local_sha256": "f" * 64,
        "box_status": "PENDING_BOX_COMMIT",
        "tts_status": "BROWSER_FALLBACK",
        "telemetry": {},
    })
    files = [{"name": "verdict.json", "mime": "application/json", "content_b64": base64.b64encode(b"{}").decode("ascii")}]
    job_id = db.enqueue_box_outbox("PC-FAIL-1", 0, files)
    with db._connect() as conn:
        conn.execute("UPDATE box_outbox SET next_retry_at = 0 WHERE id = ?", (job_id,))

    class FailingBailiff:
        async def box_commit(self, case_id, appeal_number, files, box_folder_id=None):
            return {"status": "FAILED", "error": "Filename conflict with mismatched content"}

    committed = asyncio.run(drain_due_outbox_once(db, FailingBailiff()))
    assert committed == 0
    assert db.count_pending_outbox_jobs() == 0
    case = db.get_case("PC-FAIL-1")
    assert case is not None
    assert case["box_status"] == "FAILED"


def test_body_size_limit_middleware_and_client_ip(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import clerk.clerk_app as clerk_mod

    test_db = CourtDB(tmp_path / "limit.db")
    monkeypatch.setattr(clerk_mod, "db", test_db)
    monkeypatch.setattr(clerk_mod, "AUDIO_DIR", tmp_path / "audio")

    with TestClient(clerk_mod.app) as client:
        # Exceed 64 KiB on appeal endpoint -> early 413.
        big_appeal = b'{"rebuttal_text":"' + (b"a" * (70 * 1024)) + b'"}'
        r_appeal = client.post(
            "/api/cases/PC-TEST-1/appeal",
            content=big_appeal,
            headers={"content-type": "application/json"},
        )
        assert r_appeal.status_code == 413

        # Exceed 6 MiB on /api/cases -> early 413.
        big_case = b'{"plaintiff_claim":"' + (b"b" * (6 * 1024 * 1024 + 100)) + b'"}'
        r_case = client.post(
            "/api/cases",
            content=big_case,
            headers={"content-type": "application/json"},
        )
        assert r_case.status_code == 413

    class FakeReq:
        def __init__(self, headers, peer):
            self.headers = headers
            self.client = type("C", (), {"host": peer})()

    # fly-client-ip takes precedence.
    assert clerk_mod._client_ip(FakeReq({"fly-client-ip": "93.184.216.34", "x-forwarded-for": "1.1.1.1"}, "127.0.0.1")) == "93.184.216.34"
    # When peer is loopback/private, pick rightmost non-private XFF (ignores spoofed leftmost).
    live_chain = "34.237.144.53, 169.155.48.226, 172.16.32.42"
    assert clerk_mod._client_ip(FakeReq({"x-forwarded-for": f"93.184.216.77, {live_chain}"}, "10.0.0.2")) == "93.184.216.77"
    # A value the visitor prepends is ignored.
    assert clerk_mod._client_ip(FakeReq({"x-forwarded-for": f"1.2.3.4, 93.184.216.77, {live_chain}"}, "10.0.0.2")) == "93.184.216.77"
    # When peer is public, ignore spoofable XFF.
    assert clerk_mod._client_ip(FakeReq({"x-forwarded-for": "1.2.3.4"}, "93.184.216.99")) == "93.184.216.99"


def test_audio_path_containment_blocks_escape(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import clerk.clerk_app as clerk_mod

    test_db = CourtDB(tmp_path / "audio_sec.db")
    secret = tmp_path / "outside.mp3"
    secret.write_bytes(b"secret")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    test_db.save_case({
        "case_id": "PC-AUDIO-ESC",
        "title": "Escape",
        "plaintiff_claim": "p",
        "defendant_rebuttal": "d",
        "verdict": "DISMISSED",
        "penalty": "none",
        "ruling_summary": "r",
        "evidence": [],
        "local_sha256": "a" * 64,
        "box_status": "COMMITTED",
        "tts_status": "DEEPGRAM_OK",
        "audio_path": str(secret),
        "telemetry": {},
    })
    monkeypatch.setattr(clerk_mod, "db", test_db)
    monkeypatch.setattr(clerk_mod, "AUDIO_DIR", audio_dir)

    with TestClient(clerk_mod.app) as client:
        assert client.get("/api/cases/PC-AUDIO-ESC/audio.mp3").status_code == 404


def test_concurrent_appeals_allocate_unique_numbers(tmp_path: Path, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient
    import clerk.clerk_app as clerk_mod

    test_db = CourtDB(tmp_path / "conc.db")
    test_db.save_case({
        "case_id": "PC-CONC-1",
        "title": "Concurrent Appeals",
        "plaintiff_claim": "p",
        "defendant_rebuttal": "d",
        "verdict": "GUILTY",
        "penalty": "x",
        "ruling_summary": "r",
        "evidence": [],
        "local_sha256": "a" * 64,
        "box_status": "COMMITTED",
        "box_folder_id": "10",
        "box_file_id": "11",
        "tts_status": "BROWSER_FALLBACK",
        "telemetry": {},
    })
    monkeypatch.setattr(clerk_mod, "db", test_db)
    monkeypatch.setattr(clerk_mod, "AUDIO_DIR", tmp_path / "audio")

    class SlowBailiff:
        async def stream_ndjson(self, path, payload, timeout_s=120.0):
            yield {"event": "wake", "env_secret_count": 0, "boot_id": "b1"}
            await asyncio.sleep(0.05)
            yield {
                "event": "complete",
                "appeal_number": payload["appeal_number"],
                "verdict": "DISMISSED",
                "penalty": "none",
                "ruling_summary": "ok",
                "evidence": [],
                "ungrounded_demoted": 0,
                "box_status": "COMMITTED",
                "box_folder_id": "10",
                "box_file_id": str(100 + payload["appeal_number"]),
                "local_sha256": "b" * 64,
            }

        async def restore_and_measure(self, golden_id=None, old_boot_id=None):
            return {"ok": True, "status": "RESTORED", "ms": 50, "old_boot_id": old_boot_id}

    monkeypatch.setattr(clerk_mod, "bailiff", SlowBailiff())

    async def fire_two():
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=clerk_mod.app), base_url="http://test") as ac:
            r1, r2 = await asyncio.gather(
                ac.post("/api/cases/PC-CONC-1/appeal", json={"rebuttal_text": "first"}, headers={"fly-client-ip": "10.0.0.1"}),
                ac.post("/api/cases/PC-CONC-1/appeal", json={"rebuttal_text": "second"}, headers={"fly-client-ip": "10.0.0.2"}),
            )
            return r1.status_code, r2.status_code

    s1, s2 = asyncio.run(fire_two())
    assert s1 == 200 and s2 == 200
    detail = test_db.get_case("PC-CONC-1")
    assert detail is not None
    assert [a["appeal_number"] for a in detail["appeals"]] == [2, 3]


def test_restore_and_measure_uses_provided_old_boot_id(tmp_path: Path):
    import asyncio
    import httpx
    from clerk.bailiff_client import BailiffClient

    seal_file = tmp_path / "seal"
    seal_file.write_text("test-seal", encoding="utf-8")
    health_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_calls
        if request.url.path == "/internal/health":
            health_calls += 1
            return httpx.Response(200, json={"status": "ok", "boot_id": "boot-after", "env_secret_count": 0})
        if request.url.path == "/internal/restore":
            return httpx.Response(202, json={"ack": True, "golden_checkpoint_id": "v2"})
        return httpx.Response(404)

    client = BailiffClient(base_url="http://bailiff.test", seal_path=seal_file, transport=httpx.MockTransport(handler))
    res = asyncio.run(client.restore_and_measure(golden_id="v2", old_boot_id="boot-from-wake", max_wait_s=5.0))
    assert res["ok"] is True
    assert res["old_boot_id"] == "boot-from-wake"
    assert res["new_boot_id"] == "boot-after"
    assert health_calls == 1


def test_voice_rant_upload_playback_validation_and_migration(tmp_path: Path, monkeypatch):
    import json
    import sqlite3
    from fastapi.testclient import TestClient
    import clerk.clerk_app as clerk_mod

    # Simulate legacy DB lacking voice_audio_path and voice_audio_mime columns.
    legacy_db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db_path))
    conn.execute(
        """
        CREATE TABLE cases (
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
            telemetry_json TEXT NOT NULL,
            appeal_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO cases VALUES (
            'PC-LEGACY-1', 'Legacy Case', NULL, 'Old claim', 'Old rebuttal', NULL,
            'GUILTY', 'Buy tea.', 'Ruling stands.', '', '[]', 1, 0, 0, 0, 0,
            '1', '2', '0', 's', ?, 'COMMITTED', 'BROWSER_FALLBACK', NULL, NULL,
            '{}', 0, '2026-01-01T00:00:00+00:00'
        )
        """,
        ("a" * 64,),
    )
    conn.commit()
    conn.close()

    test_db = CourtDB(legacy_db_path)
    legacy_row = test_db.get_case("PC-LEGACY-1")
    assert legacy_row is not None
    assert legacy_row["title"] == "Legacy Case"
    assert legacy_row["has_voice_audio"] is False

    audio_dir = tmp_path / "audio"
    monkeypatch.setattr(clerk_mod, "db", test_db)
    monkeypatch.setattr(clerk_mod, "AUDIO_DIR", audio_dir)

    class StubBailiff:
        async def stream_ndjson(self, path, payload, timeout_s=120.0):
            yield {"event": "wake", "env_secret_count": 0, "boot_id": "b1"}
            yield {"event": "checkpoint", "golden_checkpoint_id": "v2"}
            yield {
                "event": "complete",
                "verdict": "GUILTY",
                "penalty": "Replace the mug.",
                "ruling_summary": "Audio evidence confirmed the crack.",
                "spoken_verdict": "Guilty.",
                "voice_transcript": "He cracked my favorite mug.",
                "evidence": [],
                "facts_verified": 1,
                "hearsay_count": 0,
                "hyperbole_count": 0,
                "ungrounded_demoted": 0,
                "injection_detected": False,
                "box_status": "COMMITTED",
                "box_folder_id": "10",
                "box_file_id": "222",
                "box_etag": "0",
                "box_sha1": "abc",
                "local_sha256": "e" * 64,
                "tts_status": "BROWSER_FALLBACK",
                "tts_http_status": 503,
                "audio_b64": "",
                "timings": {},
            }

        async def restore_and_measure(self, golden_id=None, old_boot_id=None):
            return {"ok": True, "status": "RESTORED", "ms": 42}

    monkeypatch.setattr(clerk_mod, "bailiff", StubBailiff())

    rant_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
    with TestClient(clerk_mod.app) as client:
        # Legacy case with no voice rant returns 404.
        assert client.get("/api/cases/PC-LEGACY-1/voice-rant").status_code == 404
        # Invalid case_id returns 400.
        assert client.get("/api/cases/bad$id/voice-rant").status_code == 400
        # Missing case returns 404.
        assert client.get("/api/cases/PC-DOES-NOT-EXIST/voice-rant").status_code == 404

        resp = client.post(
            "/api/cases",
            data={
                "title": "Cracked Mug Rant",
                "plaintiff_claim": "Defendant cracked my mug.",
                "defendant_rebuttal": "It slipped.",
            },
            files={"audio": ("rant.wav", rant_bytes, "audio/wav")},
        )
        assert resp.status_code == 200

        complete_payload = None
        current_event = None
        for line in resp.text.splitlines():
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and current_event == "complete":
                complete_payload = json.loads(line.split(":", 1)[1].strip())
        assert complete_payload is not None
        assert complete_payload["has_voice_audio"] is True

        cid = complete_payload["case_id"]
        assert (audio_dir / f"{cid}-rant.wav").is_file()

        detail = client.get(f"/api/cases/{cid}").json()
        assert detail["has_voice_audio"] is True

        rant_resp = client.get(f"/api/cases/{cid}/voice-rant")
        assert rant_resp.status_code == 200
        assert rant_resp.content == rant_bytes
        assert rant_resp.headers["content-type"].startswith("audio/wav")

        # UI contains the rant player element.
        assert 'id="verdict-rant-audio"' in client.get("/").text

    # Path containment blocks escape outside AUDIO_DIR.
    outside = tmp_path / "escape-rant.webm"
    outside.write_bytes(b"secret-rant")
    test_db.save_case({
        "case_id": "PC-RANT-ESC",
        "title": "Escape Rant",
        "plaintiff_claim": "p",
        "defendant_rebuttal": "d",
        "verdict": "DISMISSED",
        "penalty": "none",
        "ruling_summary": "r",
        "evidence": [],
        "local_sha256": "a" * 64,
        "box_status": "COMMITTED",
        "tts_status": "BROWSER_FALLBACK",
        "voice_audio_path": str(outside),
        "voice_audio_mime": "audio/webm",
        "telemetry": {},
    })
    with TestClient(clerk_mod.app) as client:
        assert client.get("/api/cases/PC-RANT-ESC/voice-rant").status_code == 404
