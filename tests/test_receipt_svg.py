"""Tests for deterministic Thermal Receipt SVG generation and XSS escaping."""

from clerk.receipt_svg import render_receipt_svg


def test_receipt_svg_escapes_html_and_is_deterministic():
    case = {
        "case_id": "PC-20261231-ABC123",
        "title": "<script>alert(1)</script> Ramen Theft",
        "verdict": "GUILTY",
        "penalty": 'Buy <b>2 packets</b> & write "sorry"',
        "ruling_summary": "Verified facts show <img src=x onerror=alert(1)> occurred.",
        "facts_verified": 3,
        "ungrounded_demoted": 1,
        "appeal_count": 0,
        "injection_detected": True,
        "box_status": "COMMITTED",
        "box_file_id": "2688597270146",
        "local_sha256": "deadbeef" * 8,
        "telemetry": {"scratch_restore_ms": 1420},
        "created_at": "2026-12-31T01:00:00+00:00",
    }
    svg1 = render_receipt_svg(case)
    svg2 = render_receipt_svg(case)
    assert svg1 == svg2
    assert svg1.startswith("<svg ")
    assert "<script>" not in svg1
    assert "<img " not in svg1
    assert "&lt;script&gt;" in svg1
    assert "VERDICT: GUILTY" in svg1
    assert "CH. 47 PUBLIC ACCESS BROADCAST" in svg1
    assert "CH. 98" not in svg1
    assert "1420 ms" in svg1
    assert "FLAGGED" in svg1
    assert "ENV SECRETS : NOT RECORDED" in svg1


def test_receipt_env_secret_line_uses_recorded_count():
    case = {"case_id": "PC-1", "telemetry": {"env_secret_count": 0}}
    assert "ENV SECRETS : 0<" in render_receipt_svg(case)
    case["telemetry"]["env_secret_count"] = 2
    assert "ENV SECRETS : 2<" in render_receipt_svg(case)


def test_receipt_svg_no_double_escape_and_non_hex_sha():
    case = {
        "case_id": "PC&1",
        "title": "A & B",
        "verdict": "DISMISSED",
        "penalty": "None",
        "ruling_summary": "Fine",
        "box_status": "PENDING_&_RETRY",
        "box_file_id": "N/A",
        "local_sha256": "zzzz-non-hex-seed",
        "telemetry": {},
        "created_at": "2026-12-31T01:00:00+00:00",
    }
    svg = render_receipt_svg(case)
    assert "&amp;amp;" not in svg
    assert "PC&amp;1" in svg
