"""Tests for deterministic Thermal Receipt SVG generation and XSS escaping."""

import re
import xml.etree.ElementTree as ET

import pytest

from clerk.receipt_svg import render_receipt_svg


def _row(svg, label):
    return re.search(rf">{label}</text><text[^>]*>([^<]*)<", svg).group(1)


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
    assert ">GUILTY<" in svg1
    assert "Channel 47 public access" in svg1
    assert ">1.4 s<" in svg1
    assert ">Flagged<" in svg1
    assert _row(svg1, "Env secrets") == "Not recorded"
    # The full hash is printed so it can be compared with Box.
    assert svg1.count(f">{'deadbeef' * 4}<") == 2


def test_receipt_env_secret_line_uses_recorded_count():
    case = {"case_id": "PC-1", "telemetry": {"env_secret_count": 0}}
    assert _row(render_receipt_svg(case), "Env secrets") == "0"
    case["telemetry"]["env_secret_count"] = 2
    assert _row(render_receipt_svg(case), "Env secrets") == "2"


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


def test_opinion_excerpt_ends_on_a_whole_sentence():
    ruling = " ".join(f"Sentence number {n} is about ramen and regret." for n in range(12))
    svg = render_receipt_svg({"case_id": "PC-1", "ruling_summary": ruling})
    texts = re.findall(r">([^<]+)</text>", svg)
    excerpt = texts[texts.index("From the ruling") + 1 : texts.index("Box archive")]
    assert excerpt[-1].endswith("regret.") and len(excerpt) <= 7


@pytest.mark.parametrize("status,label", [
    ("COMMITTED", "Saved"), ("PENDING_BOX_COMMIT", "Waiting to save"), ("FAILED", "Not saved")])
def test_archive_status_reads_plainly(status, label):
    assert _row(render_receipt_svg({"case_id": "PC-1", "box_status": status}), "Box archive") == label


def test_sparse_and_longest_records_still_render():
    ET.fromstring(render_receipt_svg({}))
    longest = {
        "case_id": "PC-1", "title": "W" * 140, "penalty": "w" * 160, "ruling_summary": "w" * 900,
        "verdict": "MUTUAL_PETTINESS", "created_at": "not a date", "local_sha256": "a" * 64,
    }
    root = ET.fromstring(render_receipt_svg(longest))
    tags = [el for el in root.iter() if el.tag.endswith("text")]
    assert all(len(el.text) * float(el.get("font-size")) * 0.61 <= 312 for el in tags)
