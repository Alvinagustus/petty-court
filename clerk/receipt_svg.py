"""Deterministic, XSS-escaped thermal receipt SVG generator."""

from __future__ import annotations

import html
import re
import textwrap
from datetime import datetime
from typing import Any

WIDTH = 360
MARGIN = 26
RIGHT = WIDTH - MARGIN
CENTER = WIDTH // 2
TOOTH = 10
INK = "#1c1917"
FADED = "#57534e"
PAPER = "#fdfcf8"
FONT = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'DejaVu Sans Mono', monospace"


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _wrap(text: str, width: int, max_lines: int) -> list[str]:
    clean = " ".join(str(text or "").split())
    if not clean:
        return ["None"]
    lines = textwrap.wrap(clean, width=width, break_long_words=True)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: width - 3].rstrip(" ,.;") + "..."
    return lines


def _wrap_sentences(text: str, width: int, max_lines: int) -> list[str]:
    """Keep only the whole sentences that fit, so an excerpt never stops mid-thought."""
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(str(text or "").split()))
    kept = _wrap(sentences[0], width, max_lines)
    for count in range(2, len(sentences) + 1):
        lines = textwrap.wrap(" ".join(sentences[:count]), width=width)
        if len(lines) > max_lines:
            break
        kept = lines
    return kept


def _filed_label(value: Any) -> str:
    try:
        return datetime.fromisoformat(str(value)).strftime("%d %b %Y, %H:%M UTC")
    except ValueError:
        return "Date not recorded"


def _box_label(status: str) -> str:
    if status == "COMMITTED":
        return "Saved"
    return "Not saved" if "FAIL" in status else "Waiting to save"


def _torn_edge(height: int) -> str:
    """Outline a strip of paper torn off along the top and bottom."""
    half = TOOTH / 2
    teeth = WIDTH // TOOTH
    top = [f"L {i * TOOTH + half:g} 0 L {(i + 1) * TOOTH} {half:g}" for i in range(teeth)]
    bottom = [
        f"L {WIDTH - i * TOOTH - half:g} {height} L {WIDTH - (i + 1) * TOOTH} {height - half:g}"
        for i in range(teeth)
    ]
    return " ".join([f"M 0 {half:g}", *top, f"L {WIDTH} {height - half:g}", *bottom, "Z"])


def render_receipt_svg(case: dict[str, Any]) -> str:
    """Render a single-ink thermal receipt: the verdict is the total, the penalty is what is owed."""
    ruling = case.get("current_ruling") or {}
    appeal_number = ruling.get("appeal_number")
    # The ruling that stands goes on the receipt, with the Box file that proves it.
    case = {**case, **ruling}
    case_id = str(case.get("case_id", "UNKNOWN"))
    verdict = str(case.get("verdict", "PENDING")).replace("_", " ").upper()
    telemetry = case.get("telemetry") or {}
    restore_ms = telemetry.get("scratch_restore_ms")
    env_secrets = telemetry.get("env_secret_count")
    sha256 = str(case.get("local_sha256") or "")
    parts: list[str] = []
    y = 46

    def text(value: str, *, x: int = MARGIN, size: int = 12, weight: int = 400, fill: str = INK, anchor: str = "start", extra: str = "") -> None:
        parts.append(
            f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" '
            f'fill="{fill}" text-anchor="{anchor}"{extra}>{_esc(value)}</text>'
        )

    def lines(values: list[str], *, step: int, **style: Any) -> None:
        nonlocal y
        for value in values:
            text(value, **style)
            y += step

    def row(label: str, value: Any, *, weight: int = 400) -> None:
        nonlocal y
        text(label, fill=FADED)
        text(str(value), x=RIGHT, anchor="end", weight=weight)
        y += 20

    def rule() -> None:
        nonlocal y
        parts.append(
            f'<line x1="{MARGIN}" y1="{y}" x2="{RIGHT}" y2="{y}" stroke="{INK}" stroke-width="1.5" stroke-dasharray="2 4"/>'
        )
        y += 26

    # Letterhead
    text("PETTY COURT", x=CENTER, size=28, weight=700, anchor="middle", extra=' letter-spacing="1"')
    y += 21
    text("Channel 47 public access", x=CENTER, fill=FADED, anchor="middle")
    y += 22
    rule()

    # The dispute
    lines(_wrap(str(case.get("title") or "Petty dispute"), 34, 3), step=20, size=15, weight=700)
    y += 4
    lines([case_id, _filed_label(case.get("created_at"))], step=18, fill=FADED)
    y += 2
    rule()

    # Line items
    struck = int(case.get("ungrounded_demoted") or 0)
    row("Quotes matched", int(case.get("facts_verified") or 0))
    row("Claims struck", struck, weight=700 if struck else 400)
    if case.get("injection_detected"):
        row("Prompt injection", "Flagged", weight=700)
    row("Appeals", int(case.get("appeal_count") or 0))

    # Total
    y += 2
    parts.append(f'<rect x="{MARGIN}" y="{y - 10}" width="{RIGHT - MARGIN}" height="58" fill="{INK}"/>')
    y += 29
    size = min(32, int((RIGHT - MARGIN - 24) / (max(len(verdict), 1) * 0.62)))
    text(verdict, x=CENTER, size=size, weight=700, fill=PAPER, anchor="middle")
    y += 48

    text("Penalty due", fill=FADED)
    y += 21
    lines(_wrap(str(case.get("penalty") or "None"), 34, 6), step=20, size=15, weight=700)
    y += 8
    text(f"From the ruling on appeal {appeal_number}" if appeal_number else "From the ruling", fill=FADED)
    y += 19
    lines(_wrap_sentences(str(case.get("ruling_summary") or ""), 41, 7), step=17)
    y += 4
    rule()

    # Proof
    row("Box archive", _box_label(str(case.get("box_status") or "")))
    row("Box file", case.get("box_file_id") or "Not assigned")
    row("Judge reset", f"{int(restore_ms) / 1000:.1f} s" if restore_ms is not None else "Not recorded")
    row("Env secrets", "Not recorded" if env_secrets is None else int(env_secrets), weight=700 if env_secrets else 400)
    text(f"Appeal {appeal_number} SHA-256" if appeal_number else "Verdict SHA-256", fill=FADED)
    y += 18
    lines(textwrap.wrap(sha256, 32) or ["Not recorded"], step=17)

    # Barcode drawn from the verdict hash, so every receipt has its own.
    y += 4
    seed = sha256 or "0123456789abcdef" * 4
    bars = [(1 + ord(ch) % 3, 2 + ord(ch) // 3 % 2) for ch in (seed * 4)[:64]]
    scale = (RIGHT - MARGIN) / (sum(ink + gap for ink, gap in bars) - bars[-1][1])
    x = float(MARGIN)
    for ink, gap in bars:
        parts.append(f'<rect x="{x:.2f}" y="{y}" width="{ink * scale:.2f}" height="44" fill="{INK}"/>')
        x += (ink + gap) * scale
    y += 68
    text("Court is adjourned. Keep this receipt.", x=CENTER, fill=FADED, anchor="middle")
    height = y + 28

    label = _esc(f"Receipt for case {case_id}. Verdict: {verdict.lower()}.")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" '
        f'viewBox="0 0 {WIDTH} {height}" role="img" aria-label="{label}" font-family="{FONT}">'
        f'<path d="{_torn_edge(height)}" fill="{PAPER}"/>' + "".join(parts) + "</svg>"
    )
