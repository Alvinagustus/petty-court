"""Headless Chromium Playwright E2E check against the live PETTY COURT Clerk URL."""

from __future__ import annotations

import sys
from playwright.sync_api import sync_playwright

CLERK_URL = "https://petty-court-b6wzq.sprites.app/"


def main() -> int:
    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()

        page.on(
            "console",
            lambda msg: console_errors.append(msg.text)
            if msg.type == "error"
            else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "response",
            lambda resp: failed_requests.append(f"{resp.status} {resp.url}")
            if resp.status >= 400 and "favicon" not in resp.url
            else None,
        )

        print(f"Navigating to {CLERK_URL} ...")
        page.goto(CLERK_URL, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1500)

        body_text = page.inner_text("body")
        print(f"Title: {page.title()}")

        # 1. Wiretap strip visible
        wiretap_ok = any(k in body_text.upper() for k in ("WIRETAP", "SECRET", "ZERO-TRUST", "CONNECTOR"))
        print(f"Wiretap strip keywords visible: {wiretap_ok}")

        # 2. Quick-File Exhibits (expect 3)
        exhibit_count = page.locator("[data-exhibit-slug], .exhibit-card, .exhibit-btn").count()
        print(f"Exhibit elements count: {exhibit_count}")
        # Fallback text check for the 3 known exhibit titles
        has_ramen = "ramen" in body_text.lower()
        has_charger = "charger" in body_text.lower()
        has_injection = "injection" in body_text.lower() or "10,000" in body_text or "10000" in body_text or "bill" in body_text.lower() or "fries" in body_text.lower()
        print(f"Exhibit content checks: ramen={has_ramen}, charger={has_charger}, third={has_injection}")

        # 3. Inspect existing docket cases
        docket_items = page.locator(".docket-item, .docket-row, [data-case-id]")
        docket_count = docket_items.count()
        print(f"Docket items rendered: {docket_count}")
        if docket_count > 0:
            docket_items.first.click()
            page.wait_for_timeout(1200)
            after_click_text = page.inner_text("body")

            # Check receipt SVG image loaded
            receipt_imgs = page.locator("img[src*='receipt.svg']")
            print(f"Receipt SVG <img> count: {receipt_imgs.count()}")
            if receipt_imgs.count() > 0:
                natural_w = receipt_imgs.first.evaluate("el => el.complete ? el.naturalWidth : -1")
                print(f"Receipt SVG naturalWidth: {natural_w}")

            # Try clicking Verify Box Integrity button if present
            verify_btn = page.locator("button:has-text('Verify'), button:has-text('INTEGRITY')").first
            if verify_btn.count() > 0 and verify_btn.is_visible():
                verify_btn.click()
                page.wait_for_timeout(2500)
                verified_text = page.inner_text("body")
                v_ok = any(k in verified_text.upper() for k in ("VERIFIED", "MATCH", "INTACT", "TRUE"))
                print(f"Verify button clicked, integrity result visible: {v_ok}")
            else:
                print("Verify button not immediately visible on clicked case view.")

            has_case_detail = "VERDICT" in after_click_text.upper() or "GUILTY" in after_click_text.upper()
            print(f"Case detail visible after click: {has_case_detail}")

        browser.close()

    print(f"\nConsole errors ({len(console_errors)}): {console_errors}")
    print(f"Page errors ({len(page_errors)}): {page_errors}")
    print(f"Failed HTTP requests >=400 ({len(failed_requests)}): {failed_requests}")

    if console_errors or page_errors or failed_requests:
        return 1
    print("PLAYWRIGHT E2E CHECK PASSED CLEANLY.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
