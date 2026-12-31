"""Live HTTP smoke & zero-trust verification script for PETTY COURT."""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET

import httpx

CLERK_URL = "https://petty-court-b6wzq.sprites.app"
BAILIFF_URL = "https://petty-bailiff-b6wzq.sprites.app"


def main() -> int:
    errors: list[str] = []
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        # 1. Static assets
        for path in ("/", "/static/styles.css", "/static/app.js", "/static/assets/hero-chambers.jpg", "/static/assets/wiretap-bg.jpg"):
            r = client.get(f"{CLERK_URL}{path}")
            print(f"GET {path} -> HTTP {r.status_code} ({len(r.content)} bytes)")
            if r.status_code != 200:
                errors.append(f"{path} returned {r.status_code}")

        # 2. Health invariants
        hr = client.get(f"{CLERK_URL}/api/health")
        print(f"GET /api/health -> HTTP {hr.status_code} {hr.text}")
        if hr.status_code != 200:
            errors.append(f"/api/health returned {hr.status_code}")
        else:
            h = hr.json()
            if h.get("clerk_env_secret_count") != 0:
                errors.append(f"clerk_env_secret_count={h.get('clerk_env_secret_count')} != 0")
            if h.get("bailiff_env_secret_count") != 0:
                errors.append(f"bailiff_env_secret_count={h.get('bailiff_env_secret_count')} != 0")
            if h.get("clerk_gateway_connectors") != 0:
                errors.append(f"clerk_gateway_connectors={h.get('clerk_gateway_connectors')} != 0")

        # 3. Bailiff without X-Court-Seal -> 403
        br = client.get(f"{BAILIFF_URL}/internal/health")
        print(f"GET bailiff /internal/health (no seal) -> HTTP {br.status_code} {br.text}")
        if br.status_code != 403:
            errors.append(f"bailiff /internal/health without seal returned {br.status_code}, expected 403")

        # 4. Docket + Exhibits
        er = client.get(f"{CLERK_URL}/api/exhibits")
        print(f"GET /api/exhibits -> HTTP {er.status_code} count={len(er.json().get('exhibits', []))}")
        if er.status_code != 200 or len(er.json().get("exhibits", [])) != 3:
            errors.append("Expected 3 Quick-File Exhibits")

        dr = client.get(f"{CLERK_URL}/api/docket")
        print(f"GET /api/docket -> HTTP {dr.status_code}")
        if dr.status_code != 200:
            errors.append(f"/api/docket returned {dr.status_code}")
        else:
            cases = dr.json().get("cases", [])
            print(f"DOCKET COUNT: {len(cases)}")
            for c in cases[:3]:
                print(f"  - {c['case_id']} | {c['verdict']} | box_status={c['box_status']} | box_file_id={c.get('box_file_id')}")
            if cases:
                cid = cases[0]["case_id"]
                det = client.get(f"{CLERK_URL}/api/cases/{cid}")
                print(f"GET /api/cases/{cid} -> HTTP {det.status_code}")
                if det.status_code != 200:
                    errors.append(f"Case detail {cid} returned {det.status_code}")
                svg_r = client.get(f"{CLERK_URL}/api/cases/{cid}/receipt.svg")
                print(f"GET /api/cases/{cid}/receipt.svg -> HTTP {svg_r.status_code} ({len(svg_r.content)} bytes)")
                if svg_r.status_code != 200:
                    errors.append(f"Receipt SVG {cid} returned {svg_r.status_code}")
                else:
                    ET.fromstring(svg_r.text)
                    print("  Receipt SVG parsed as valid XML.")
                ver_r = client.get(f"{CLERK_URL}/api/cases/{cid}/verify")
                print(f"GET /api/cases/{cid}/verify -> HTTP {ver_r.status_code} {ver_r.text}")
                if ver_r.status_code == 200:
                    v = ver_r.json()
                    if not v.get("verified"):
                        errors.append(f"Box verify returned verified=False for {cid}")
                else:
                    errors.append(f"Verify {cid} returned {ver_r.status_code}")

        # 5. Live traversal check
        tr = client.get(f"{CLERK_URL}/api/cases/bad$id/receipt.svg")
        print(f"GET /api/cases/bad$id/receipt.svg -> HTTP {tr.status_code}")
        if tr.status_code not in (400, 404):
            errors.append(f"Invalid case_id returned {tr.status_code}")

    if errors:
        print("\nLIVE VERIFICATION ERRORS:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("\nALL LIVE HTTP CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
