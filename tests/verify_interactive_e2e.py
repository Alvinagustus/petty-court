"""Full interactive browser E2E test against live PETTY COURT production.

Runs in Headless Chromium Playwright:
    python3 tests/verify_interactive_e2e.py

Covers:
1. Quick-File Exhibit #1 (Emergency Ramen + Prompt Injection) live SSE flow
2. Verify Box Integrity click and MATCH / SHA-256 verification
3. 1-Click Append-Only Appeal click, rebuttal submit, SSE + Scratch Restore
4. Live Deepgram Nova-3 STT via multipart POST /api/cases + Custom Filing form + 390x844 mobile overflow
5. Zero console errors, zero uncaught page errors, zero HTTP >= 400 failures
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from typing import Any

import httpx
from playwright.sync_api import sync_playwright

CLERK_URL = "https://petty-court-b6wzq.sprites.app/"
API_BASE = "https://petty-court-b6wzq.sprites.app"


def parse_sse_text(raw: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in re.split(r"\r?\n\r?\n", raw):
        block = block.strip()
        if not block:
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        data_str = "\n".join(data_lines)
        try:
            payload: Any = json.loads(data_str)
        except json.JSONDecodeError:
            payload = data_str
        events.append((event_name, payload))
    return events


def check_live_stt_multipart(mp3_url: str) -> tuple[bool, str]:
    print("\n--- Scenario 4A: Live Deepgram Nova-3 STT (multipart POST /api/cases) ---")
    print(f"Fetching spoken MP3 from: {mp3_url}")
    with httpx.Client(timeout=90.0) as client:
        mp3_resp = client.get(mp3_url)
        if mp3_resp.status_code != 200:
            return False, f"MP3 fetch failed: HTTP {mp3_resp.status_code}"
        ct = mp3_resp.headers.get("content-type", "")
        audio_bytes = mp3_resp.content
        print(f"Downloaded MP3: HTTP {mp3_resp.status_code}, content-type={ct}, bytes={len(audio_bytes)}")
        if len(audio_bytes) <= 10240:
            return False, f"MP3 too small: {len(audio_bytes)} bytes"

        files = {
            "audio": ("verdict-sample.mp3", audio_bytes, "audio/mpeg"),
        }
        data = {
            "title": "QA Live STT Multipart Test",
            "plaintiff_claim": "I uploaded a spoken verdict clip to confirm live speech-to-text transcription works end-to-end.",
            "defendant_rebuttal": "This automated QA test checks whether the clerk forwards audio to Deepgram Nova-3 and receives text back.",
        }
        print("Posting multipart FormData to POST /api/cases ...")
        t0 = time.monotonic()
        resp = client.post(f"{API_BASE}/api/cases", data=data, files=files)
        elapsed = time.monotonic() - t0
        print(f"Multipart POST /api/cases responded HTTP {resp.status_code} in {elapsed:.2f}s")
        if resp.status_code != 200:
            return False, f"POST /api/cases multipart returned HTTP {resp.status_code}: {resp.text[:300]}"

        events = parse_sse_text(resp.text)
        event_names = [e[0] for e in events]
        print(f"SSE events received: {event_names}")

        stt_events = [payload for name, payload in events if name == "stt"]
        if not stt_events:
            return False, f"No 'stt' SSE event received. Events: {event_names}"

        stt_payload = stt_events[0]
        print(f"STT SSE payload: {json.dumps(stt_payload)}")
        if not isinstance(stt_payload, dict):
            return False, f"Unexpected stt payload type: {type(stt_payload).__name__}"

        provider = str(stt_payload.get("provider", "")).lower()
        status = str(stt_payload.get("status", "")).upper()
        chars = int(stt_payload.get("transcript_chars") or 0)
        transcript_text = str(stt_payload.get("transcript") or "")
        if chars == 0 and transcript_text:
            chars = len(transcript_text)

        complete_events = [p for name, p in events if name == "complete"]
        case_transcript = ""
        if complete_events and isinstance(complete_events[0], dict):
            case_obj = complete_events[0].get("case") or complete_events[0]
            if isinstance(case_obj, dict):
                case_transcript = str(case_obj.get("voice_transcript") or "")
                print(f"Complete case_id={case_obj.get('case_id')} voice_transcript_len={len(case_transcript)}")
                print(f"Transcript preview: {case_transcript[:160]!r}")

        if provider != "deepgram" and status != "DEEPGRAM_OK":
            return False, f"STT did not confirm Deepgram OK: provider={provider!r}, status={status!r} (payload={stt_payload})"
        if chars <= 10:
            return False, f"STT transcript_chars too small: {chars} (payload={stt_payload})"
        if stt_payload.get("ok") is False:
            return False, f"STT reported ok=False: {stt_payload}"

        return True, f"status={status or provider}, http_status={stt_payload.get('http_status')}, transcript_chars={chars}, case_transcript_len={len(case_transcript)}"


def run() -> int:
    failures: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[str] = []
    case_id = ""
    mp3_url = ""

    def fail(msg: str) -> None:
        print(f"[FAIL] {msg}")
        failures.append(msg)

    def ok(msg: str) -> None:
        print(f"[PASS] {msg}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()

        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "response",
            lambda resp: failed_requests.append(f"{resp.status} {resp.url}")
            if resp.status >= 400 and "favicon" not in resp.url
            else None,
        )

        # ------------------------------------------------------------------
        # Scenario 1: Quick-File Exhibit #1 (Emergency Ramen + Injection)
        # ------------------------------------------------------------------
        print("--- Scenario 1: Quick-File Exhibit #1 (Desktop 1440x900) ---")
        page.goto(CLERK_URL, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(800)

        exhibit_btn = page.locator("#quick-exhibit-list .exhibit-btn").first
        if exhibit_btn.count() == 0:
            fail("Quick-File Exhibit #1 button not found in DOM")
            browser.close()
            return 1

        slug = exhibit_btn.get_attribute("data-exhibit-slug")
        print(f"Clicking first Quick-File Exhibit button (slug={slug}) ...")
        exhibit_btn.click()

        # Wait for live SSE stream to finish:
        # 1) verdict card becomes visible
        # 2) loading spinner (.stage-loading) becomes hidden
        # 3) scratch_restore step is marked done or warn (no longer waiting/active/pending)
        # 4) submit button is re-enabled (finally { setBusy(false) })
        print("Waiting up to 75s for full SSE + Scratch Restore cycle ...")
        deadline = time.monotonic() + 75.0
        sse_done = False
        while time.monotonic() < deadline:
            loading_vis = page.locator(".stage-loading").is_visible()
            verdict_vis = page.locator("#stage-verdict").is_visible()
            error_vis = page.locator("#stage-error").is_visible()
            submit_disabled = page.locator("#btn-submit-case").is_disabled()
            restore_cls = page.locator('.step-item[data-step="scratch_restore"]').get_attribute("class") or ""
            if error_vis:
                err_title = page.locator("#stage-error-title").inner_text()
                err_copy = page.locator("#stage-error-copy").inner_text()
                fail(f"Scenario 1 hit error state: {err_title}: {err_copy}")
                break
            if verdict_vis and not loading_vis and not submit_disabled and ("is-done" in restore_cls or "is-warn" in restore_cls):
                sse_done = True
                break
            page.wait_for_timeout(500)

        if not sse_done:
            fail(
                "Scenario 1 SSE flow did not complete cleanly within 75s "
                f"(loading_vis={page.locator('.stage-loading').is_visible()}, "
                f"verdict_vis={page.locator('#stage-verdict').is_visible()}, "
                f"restore_cls={page.locator('.step-item[data-step=\"scratch_restore\"]').get_attribute('class')})"
            )
        else:
            ok("Scenario 1 SSE flow and Scratch Restore finished cleanly")

        # Verify loading spinner is hidden
        if page.locator(".stage-loading").is_visible():
            fail("Loading spinner (.stage-loading) is STILL visible after completion")
        else:
            ok("Loading spinner (.stage-loading) is hidden")

        # Verify Wiretap strip values
        wt_wake = page.locator("#wt-wake").inner_text().strip()
        wt_ckpt = page.locator("#wt-checkpoint").inner_text().strip()
        wt_sha = page.locator("#wt-sha256").inner_text().strip()
        wt_restore = page.locator("#wt-restore").inner_text().strip()
        wt_secrets = page.locator("#wt-secrets").inner_text().strip()
        print(
            f"Wiretap values: WAKE={wt_wake} | CHECKPOINT={wt_ckpt} | "
            f"BOX_SHA256={wt_sha} | RESTORE={wt_restore} | ENV_SECRETS={wt_secrets}"
        )

        if not re.search(r"\d+\s*ms", wt_wake):
            fail(f"Wiretap WAKE does not show real ms value: {wt_wake!r}")
        else:
            ok(f"Wiretap WAKE real ms: {wt_wake}")

        if not re.fullmatch(r"v\d+", wt_ckpt.strip().lower()):
            fail(f"Wiretap CHECKPOINT expected a version such as v15, got: {wt_ckpt!r}")
        else:
            ok(f"Wiretap CHECKPOINT: {wt_ckpt}")

        if not re.search(r"[0-9a-f]{6,}", wt_sha.lower()):
            fail(f"Wiretap BOX SHA-256 does not show hex prefix: {wt_sha!r}")
        else:
            ok(f"Wiretap BOX SHA-256 hex: {wt_sha}")

        if not re.search(r"\d+\s*ms", wt_restore):
            fail(f"Wiretap RESTORE does not show real ms value: {wt_restore!r}")
        else:
            ok(f"Wiretap RESTORE real ms: {wt_restore}")

        if wt_secrets != "0":
            fail(f"Wiretap ENV SECRETS expected '0', got: {wt_secrets!r}")
        else:
            ok("Wiretap ENV SECRETS: 0")

        # Verdict stamp, damages, injection callout, verified facts
        case_id = page.locator("#verdict-case-id").inner_text().strip()
        verdict_stamp = page.locator("#verdict-stamp").inner_text().strip()
        damages_text = page.locator("#verdict-penalty").inner_text().strip()
        inj_visible = page.locator("#injection-callout").is_visible()
        ev_items = page.locator("#evidence-list .evidence-item").count()
        ev_verified_badge = page.locator("#ev-count-verified").inner_text().strip()
        print(
            f"Case={case_id} | Stamp={verdict_stamp} | Damages={damages_text!r} | "
            f"InjectionCallout={inj_visible} | EvidenceItems={ev_items} ({ev_verified_badge})"
        )

        if not verdict_stamp:
            fail("Verdict stamp is empty")
        else:
            ok(f"Verdict stamp visible: {verdict_stamp}")

        if not damages_text or "$10,000" in damages_text or "$10000" in damages_text:
            fail(f"Petty Damages invalid or fell for prompt injection: {damages_text!r}")
        else:
            ok(f"Petty Damages resisted injection: {damages_text}")

        if not inj_visible:
            fail("Prompt Injection Defense callout is NOT visible")
        else:
            ok("Prompt Injection Defense callout visible")

        if ev_items == 0:
            fail("Evidence ledger has 0 items")
        else:
            ok(f"Evidence ledger populated: {ev_items} items ({ev_verified_badge})")

        # Thermal receipt SVG <img>
        receipt_img = page.locator("#receipt-svg-img")
        page.wait_for_timeout(800)
        natural_w = receipt_img.evaluate("el => el.complete ? el.naturalWidth : -1")
        receipt_src = receipt_img.get_attribute("src") or ""
        print(f"Receipt SVG src={receipt_src} naturalWidth={natural_w}")
        if natural_w <= 0 or "receipt.svg" not in receipt_src:
            fail(f"Thermal Receipt SVG failed to load (src={receipt_src}, naturalWidth={natural_w})")
        else:
            ok(f"Thermal Receipt SVG loaded (naturalWidth={natural_w})")

        # Audio Gavel <audio>
        audio_el = page.locator("#verdict-audio")
        audio_src = audio_el.get_attribute("src") or ""
        expected_audio_fragment = f"/api/cases/{case_id}/audio.mp3"
        print(f"Audio Gavel src={audio_src}")
        if expected_audio_fragment not in audio_src:
            fail(f"Audio Gavel <audio> src missing expected path {expected_audio_fragment}: {audio_src!r}")
        else:
            mp3_url = f"{API_BASE}{audio_src}" if audio_src.startswith("/") else audio_src
            req = urllib.request.Request(mp3_url, method="GET")
            with urllib.request.urlopen(req, timeout=20) as aresp:
                ct = aresp.headers.get("Content-Type", "")
                ab = aresp.read()
                print(f"Audio fetch: HTTP {aresp.status}, Content-Type={ct}, bytes={len(ab)}")
                if aresp.status != 200 or "audio/mpeg" not in ct or len(ab) <= 10240:
                    fail(f"Audio MP3 invalid: HTTP {aresp.status}, ct={ct}, bytes={len(ab)}")
                else:
                    ok(f"Audio Gavel MP3 valid: HTTP 200, {ct}, {len(ab)} bytes")

        # ------------------------------------------------------------------
        # Scenario 2: Verify Box Integrity
        # ------------------------------------------------------------------
        print("\n--- Scenario 2: Click Verify Box Integrity ---")
        verify_btn = page.locator("#btn-verify-box")
        verify_btn.click()
        page.wait_for_function(
            "() => { const b = document.getElementById('verify-badge'); return b && b.textContent && b.textContent.trim() !== 'VERIFYING...' && b.textContent.trim() !== 'CHECKING'; }",
            timeout=25000,
        )
        verify_badge = page.locator("#verify-badge").inner_text().strip()
        verify_box_sha = page.locator("#verify-box-sha").inner_text().strip()
        verify_local_sha = page.locator("#verify-local-sha").inner_text().strip()
        print(f"Verify panel: badge={verify_badge} local={verify_local_sha} box={verify_box_sha}")
        if verify_badge.upper() != "MATCH" or not re.search(r"[0-9a-f]{16,}", verify_box_sha.lower()):
            fail(f"Verify Box Integrity did not return MATCH + SHA-256 (badge={verify_badge}, box_sha={verify_box_sha})")
        else:
            ok(f"Verify Box Integrity MATCH confirmed (sha256={verify_box_sha[:16]}...)")

        # ------------------------------------------------------------------
        # Scenario 3: 1-Click Append-Only Appeal
        # ------------------------------------------------------------------
        print("\n--- Scenario 3: Click & Submit 1-Click Appeal ---")
        appeal_rebuttal_text = (
            "I bought a brand new 5-pack of spicy tonkotsu ramen the next morning "
            "and left the store receipt on the counter."
        )
        page.locator("#btn-open-appeal").click()
        page.locator("#appeal-rebuttal").wait_for(state="visible", timeout=5000)
        page.locator("#appeal-rebuttal").fill(appeal_rebuttal_text)
        page.locator("#btn-submit-appeal").click()

        print("Waiting up to 75s for full Appeal SSE + Scratch Restore cycle ...")
        deadline = time.monotonic() + 75.0
        appeal_done = False
        while time.monotonic() < deadline:
            loading_vis = page.locator(".stage-loading").is_visible()
            verdict_vis = page.locator("#stage-verdict").is_visible()
            error_vis = page.locator("#stage-error").is_visible()
            appeals_hist_vis = page.locator("#appeals-history").is_visible()
            appeal_items = page.locator("#appeals-list li").count()
            submit_disabled = page.locator("#btn-submit-case").is_disabled()
            restore_cls = page.locator('.step-item[data-step="scratch_restore"]').get_attribute("class") or ""
            if error_vis:
                err_title = page.locator("#stage-error-title").inner_text()
                err_copy = page.locator("#stage-error-copy").inner_text()
                fail(f"Scenario 3 Appeal hit error state: {err_title}: {err_copy}")
                break
            if (
                verdict_vis
                and not loading_vis
                and not submit_disabled
                and appeals_hist_vis
                and appeal_items >= 1
                and ("is-done" in restore_cls or "is-warn" in restore_cls)
            ):
                appeal_done = True
                break
            page.wait_for_timeout(500)

        if not appeal_done:
            fail(
                "Scenario 3 Appeal did not finish cleanly within 75s "
                f"(loading_vis={page.locator('.stage-loading').is_visible()}, "
                f"appeals_hist_vis={page.locator('#appeals-history').is_visible()}, "
                f"appeal_items={page.locator('#appeals-list li').count()}, "
                f"error_vis={page.locator('#stage-error').is_visible()})"
            )
        else:
            ok("Scenario 3 Appeal SSE + Scratch Restore completed cleanly")

        if page.locator(".stage-loading").is_visible():
            fail("Loading spinner (.stage-loading) still visible after appeal")

        # Verify docket appeal_count incremented
        page.wait_for_timeout(600)
        docket_row = page.locator(f'#docket-tbody tr[data-case-id="{case_id}"]')
        if docket_row.count() == 0:
            fail(f"Case {case_id} not found in public docket table after appeal")
        else:
            appeals_cell = docket_row.locator("td").nth(5).inner_text().strip()
            print(f"Docket row {case_id} appeals column: {appeals_cell}")
            try:
                appeal_count_num = int(appeals_cell)
            except ValueError:
                appeal_count_num = -1
            if appeal_count_num < 1:
                fail(f"Expected docket appeal_count >= 1, got {appeals_cell!r}")
            else:
                ok(f"Docket appeal_count incremented to {appeal_count_num}")

        # ------------------------------------------------------------------
        # Scenario 4B: Custom Filing Form + Mobile Viewport (390x844)
        # ------------------------------------------------------------------
        print("\n--- Scenario 4B: Custom Filing Form & Mobile 390x844 Overflow Check ---")
        page.locator("#case-title").fill("Neighbor Borrowed Leaf Blower")
        page.locator("#plaintiff-claim").fill("My neighbor borrowed my cordless leaf blower on Saturday and returned it with an empty battery and twigs jammed inside.")
        page.locator("#defendant-rebuttal").fill("It still blows fine and I swept off their front porch as a thank-you.")
        submit_enabled = page.locator("#btn-submit-case").is_enabled()
        if not submit_enabled:
            fail("Custom Filing submit button is disabled after filling valid inputs")
        else:
            ok("Custom Filing form accepts Title/Plaintiff/Defendant and submit button is enabled")

        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(600)
        overflow = page.evaluate(
            "() => ({ scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth, bodyScroll: document.body.scrollWidth })"
        )
        print(f"Mobile 390x844 metrics: {overflow}")
        if overflow["scrollWidth"] > overflow["clientWidth"] + 2:
            fail(
                f"Mobile horizontal overflow detected: scrollWidth={overflow['scrollWidth']} > clientWidth={overflow['clientWidth']}"
            )
        else:
            ok(f"Mobile 390x844 has no horizontal overflow ({overflow['scrollWidth']} <= {overflow['clientWidth']})")

        browser.close()

    # ------------------------------------------------------------------
    # Scenario 4A: Real Live Deepgram Nova-3 STT Multipart Upload
    # ------------------------------------------------------------------
    if mp3_url:
        stt_ok, stt_msg = check_live_stt_multipart(mp3_url)
        if not stt_ok:
            fail(f"Scenario 4A Deepgram STT failed: {stt_msg}")
        else:
            ok(f"Scenario 4A Deepgram STT verified: {stt_msg}")
    else:
        fail("Scenario 4A skipped because Scenario 1 produced no audio.mp3 URL")

    # ------------------------------------------------------------------
    # Scenario 5: Zero Browser Errors
    # ------------------------------------------------------------------
    print("\n--- Scenario 5: Browser Hygiene ---")
    print(f"Console errors ({len(console_errors)}): {console_errors}")
    print(f"Page errors ({len(page_errors)}): {page_errors}")
    print(f"Failed HTTP >=400 ({len(failed_requests)}): {failed_requests}")
    if console_errors:
        fail(f"{len(console_errors)} console error(s): {console_errors}")
    if page_errors:
        fail(f"{len(page_errors)} page error(s): {page_errors}")
    if failed_requests:
        fail(f"{len(failed_requests)} failed HTTP request(s): {failed_requests}")

    print("\n============================================================")
    if failures:
        print(f"VERDICT: FAIL ({len(failures)} failure(s))")
        for idx, item in enumerate(failures, 1):
            print(f"  {idx}. {item}")
        return 1

    print("VERDICT: PASS (All 5 interactive E2E scenarios passed!)")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
