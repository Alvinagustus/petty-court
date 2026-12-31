"""Deterministic, XSS-escaped dot-matrix Thermal Receipt SVG generator."""

from __future__ import annotations

import html
import textwrap
from typing import Any


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _wrap(text: str, width: int = 38, max_lines: int = 4) -> list[str]:
    clean = " ".join(str(text or "").split())
    if not clean:
        return ["-"]
    lines = textwrap.wrap(clean, width=width, break_long_words=True)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: max(1, width - 3)] + "..."
    return lines


def render_receipt_svg(case: dict[str, Any]) -> str:
    """Render a crisp, screenshot-ready 1998 thermal printer receipt SVG."""
    case_id_raw = str(case.get("case_id", "UNKNOWN"))
    case_id_attr = _esc(case_id_raw)
    title_lines = _wrap(str(case.get("title", "Petty Dispute")), width=36, max_lines=2)
    verdict = str(case.get("verdict", "PENDING")).replace("_", " ")
    penalty_lines = _wrap(str(case.get("penalty", "None")), width=36, max_lines=3)
    summary_lines = _wrap(str(case.get("ruling_summary", "")), width=40, max_lines=4)
    facts_verified = int(case.get("facts_verified", 0))
    ungrounded = int(case.get("ungrounded_demoted", 0))
    appeals = int(case.get("appeal_count", 0))
    injection = bool(case.get("injection_detected", False))
    box_status = str(case.get("box_status", "PENDING_BOX_COMMIT"))
    box_file_id = str(case.get("box_file_id") or "PENDING")
    sha256_full = str(case.get("local_sha256") or "")
    sha_prefix = sha256_full[:18] + "..." if len(sha256_full) > 18 else (sha256_full or "N/A")
    telemetry = case.get("telemetry") or {}
    restore_ms = telemetry.get("scratch_restore_ms")
    restore_label = f"{restore_ms} ms" if restore_ms is not None else "PENDING"
    created_at = str(case.get("created_at", ""))[:19].replace("T", " ") + " UTC"

    verdict_bg = "#1b4332" if verdict == "NOT GUILTY" else ("#7f1d1d" if verdict == "GUILTY" else "#78350f")

    width = 400
    y = 32
    parts: list[str] = []

    def add_line(text: str, *, size: int = 12, weight: str = "400", color: str = "#1c1917", anchor: str = "start", x: int = 24, dy: int = 17) -> None:
        nonlocal y
        parts.append(
            f'<text x="{x}" y="{y}" font-family="ui-monospace, Menlo, Consolas, monospace" '
            f'font-size="{size}" font-weight="{weight}" fill="{color}" text-anchor="{anchor}">'
            f'{_esc(text)}</text>'
        )
        y += dy

    def add_rule(char: str = "-") -> None:
        add_line(char * 44, size=11, color="#78716c", dy=15)

    # Header
    add_line("PETTY COURT OF SMALL CLAIMS", size=14, weight="700", anchor="middle", x=200, dy=18)
    add_line("CH. 47 PUBLIC ACCESS BROADCAST", size=11, color="#57534e", anchor="middle", x=200, dy=16)
    add_line("ZERO-TRUST DOCKET RECEIPT", size=10, color="#78716c", anchor="middle", x=200, dy=16)
    add_rule("=")

    add_line(f"CASE ID : {case_id_raw}", size=11, weight="700", dy=16)
    add_line(f"FILED   : {created_at}", size=10, color="#44403c", dy=16)
    add_line("MATTER  :", size=10, color="#57534e", dy=14)
    for line in title_lines:
        add_line(f"  {line}", size=11, weight="600", dy=15)

    y += 4
    parts.append(f'<rect x="24" y="{y}" width="352" height="36" rx="3" fill="{verdict_bg}" />')
    parts.append(
        f'<text x="200" y="{y + 24}" font-family="ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="16" font-weight="700" fill="#fef3c7" text-anchor="middle" letter-spacing="2">'
        f'VERDICT: {_esc(verdict)}</text>'
    )
    y += 48

    add_line("SENTENCE / PENALTY", size=10, weight="700", color="#57534e", dy=14)
    for line in penalty_lines:
        add_line(line, size=11, weight="600", dy=15)
    y += 4
    add_line("OPINION EXCERPT", size=10, weight="700", color="#57534e", dy=14)
    for line in summary_lines:
        add_line(line, size=10, color="#292524", dy=14)

    y += 4
    add_rule("-")
    add_line(f"QUOTES MATCHED   : {facts_verified}", size=11, dy=15)
    add_line(f"STRUCK UNGROUNDED: {ungrounded}", size=11, color="#991b1b" if ungrounded else "#1c1917", dy=15)
    add_line(f"PROMPT INJECTION : {'FLAGGED' if injection else 'NONE'}", size=11, dy=15)
    add_line(f"APPEALS FILED    : {appeals}", size=11, dy=15)

    add_rule("-")
    add_line(f"BOX STATUS  : {box_status}", size=10, dy=14)
    add_line(f"BOX FILE ID : {box_file_id}", size=10, dy=14)
    add_line(f"SHA-256     : {sha_prefix}", size=10, dy=14)
    add_line(f"RESET LATENCY: {restore_label}", size=10, dy=14)
    env_secrets = telemetry.get("env_secret_count")
    secrets_label = "NOT RECORDED" if env_secrets is None else str(int(env_secrets))
    secrets_color = "#57534e" if env_secrets is None else ("#991b1b" if int(env_secrets) else "#166534")
    add_line(f"ENV SECRETS : {secrets_label}", size=10, weight="700", color=secrets_color, dy=16)

    # Decorative deterministic barcode strip derived from SHA-256.
    y += 4
    seed = sha256_full or "0123456789abcdef" * 4
    bx = 36
    for idx, ch in enumerate(seed[:54]):
        bar_w = 2 if (ord(ch) % 2 == 0) else 3
        if idx % 3 != 0:
            parts.append(f'<rect x="{bx}" y="{y}" width="{bar_w}" height="28" fill="#1c1917" />')
        bx += bar_w + 3
        if bx > 362:
            break
    y += 38

    add_line("APPEND-ONLY ARCHIVE - ZERO DELETES", size=9, color="#57534e", anchor="middle", x=200, dy=14)
    add_line("* * * KEEP FOR YOUR RECORDS * * *", size=10, weight="700", anchor="middle", x=200, dy=20)

    total_height = y + 18

    # Serrated bottom edge path
    teeth: list[str] = [f"M 0 0 L {width} 0 L {width} {total_height - 10}"]
    step = 16
    cur_x = width
    while cur_x > 0:
        next_x = max(0, cur_x - step)
        mid_x = (cur_x + next_x) / 2
        teeth.append(f"L {mid_x:.1f} {total_height} L {next_x} {total_height - 10}")
        cur_x = next_x
    teeth.append("Z")
    paper_path = " ".join(teeth)

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{total_height}" '
        f'viewBox="0 0 {width} {total_height}" role="img" '
        f'aria-label="Thermal verdict receipt for case {case_id_attr}">'
        f'<defs><filter id="paperShadow" x="-4%" y="-2%" width="108%" height="106%">'
        f'<feDropShadow dx="0" dy="3" stdDeviation="3" flood-color="#000000" flood-opacity="0.22"/></filter></defs>'
        f'<path d="{paper_path}" fill="#faf6ec" stroke="#d6d3d1" stroke-width="1" filter="url(#paperShadow)"/>'
        f'<circle cx="14" cy="14" r="3" fill="#d6d3d1"/>'
        f'<circle cx="{width - 14}" cy="14" r="3" fill="#d6d3d1"/>'
        + "".join(parts)
        + "</svg>"
    )
