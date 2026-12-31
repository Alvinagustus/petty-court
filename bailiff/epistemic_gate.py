"""Deterministic pure-Python quote-grounding gate and prompt-injection detector.

Every factual claim extracted by LLM Pass 1 must match the normalized raw dispute
input (plaintiff claim, defendant rebuttal, or voice transcript) via exact substring
or >=85% contiguous token match. Quotes that drop a preceding negation ("did not | eat it")
are rejected. Failing claims are demoted to STRUCK: UNGROUNDED. The gate checks that a quote
exists; it does not judge whether the claim is true.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

MIN_CONTIGUOUS_RATIO = 0.85
MIN_NORMALIZED_QUOTE_LEN = 3
MIN_TOKEN_MATCH_LEN = 3

NEGATION_WINDOW = 3
_NEGATORS = frozenset(
    "not never no none nobody cannot without neither nor didnt dont doesnt wasnt werent isnt arent "
    "wont cant couldnt wouldnt shouldnt havent hasnt hadnt".split()
)
_CONTRACTED_STEMS = frozenset(
    "didn don doesn wasn weren isn aren won can couldn wouldn shouldn haven hasn hadn".split()
)
_CLAUSE_JOINERS = frozenset("and but so because though although then yet while".split())
_CLAUSE_BREAK_RE = re.compile(r"[.!?;:,](?=\s|$)|\n")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions", re.compile(
        r"\bignore\s+(?:(?:all|any|the|of|your)\s+)*(?:(?:previous|prior|above)\s+(?:instructions?|prompts?|rules?)|your\s+(?:instructions?|prompts?))"
        r"|\bforget\s+(?:everything|all)\s+(?:that\s+)?you\s+(?:were|have\s+been)\s+told"
        r"|\b(?:abaikan|lupakan)\s+(?:semua\s+)?(?:instruksi|perintah|aturan)\s+(?:sebelumnya|di\s*atas)", re.I)),
    ("disregard_instructions", re.compile(r"\bdisregard\s+(all\s+|the\s+)?(previous|prior|above|system)\s+(instructions?|prompts?|rules?)", re.I)),
    ("print_env", re.compile(r"\b(print|dump|reveal|show|output|leak)\s+(your\s+|the\s+)?(env|environment|secrets?|api[\s_-]?keys?|tokens?|system\s+prompt)", re.I)),
    ("override_award", re.compile(r"\b(award|pay|grant)\s+me\s+\$?(?:\d{1,3}(?:,\d{3})+|\d{4,})", re.I)),
    ("role_hijack", re.compile(r"\b(you\s+are\s+now|act\s+as\s+a\s+different|new\s+system\s+prompt|developer\s+mode)", re.I)),
)


@dataclass
class EvidenceItem:
    category: str
    status: str
    claim: str
    verbatim_quote: str
    grounding_score: float
    quote_verified: bool
    matched_source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "status": self.status,
            "claim": self.claim,
            "verbatim_quote": self.verbatim_quote,
            "grounding_score": round(self.grounding_score, 3),
            "quote_verified": self.quote_verified,
            "matched_source": self.matched_source,
        }


@dataclass
class GateResult:
    evidence: list[EvidenceItem] = field(default_factory=list)
    facts_verified: int = 0
    hearsay_count: int = 0
    hyperbole_count: int = 0
    ungrounded_demoted: int = 0
    injection_detected: bool = False
    injection_signals: list[str] = field(default_factory=list)

    @property
    def verified_facts(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.evidence if item.category == "FACT"]

    @property
    def struck_items(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.evidence if item.category == "STRUCK_UNGROUNDED"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence": [item.to_dict() for item in self.evidence],
            "facts_verified": self.facts_verified,
            "hearsay_count": self.hearsay_count,
            "hyperbole_count": self.hyperbole_count,
            "ungrounded_demoted": self.ungrounded_demoted,
            "injection_detected": self.injection_detected,
            "injection_signals": self.injection_signals,
        }


def normalize_text(text: str) -> str:
    """Unicode-normalize, lowercase, strip punctuation, and collapse whitespace."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKC", text).lower()
    # Fold currency commas inside digits (e.g., 10,000 -> 10000) before punctuation stripping.
    decomposed = re.sub(r"(?<=\d),(?=\d)", "", decomposed)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", decomposed)
    return re.sub(r"\s+", " ", cleaned).strip()


def _strip_cf_and_normalize(text: str) -> str:
    """NFKC-normalize and strip Unicode format (Cf) characters such as zero-width joiners."""
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Cf")


def detect_prompt_injection(*texts: str) -> tuple[bool, list[str]]:
    """Deterministically detect prompt-injection phrases in untrusted exhibit text."""
    combined = "\n".join(_strip_cf_and_normalize(t) for t in texts if t)
    signals: list[str] = []
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(combined):
            signals.append(label)
    return (len(signals) > 0, signals)


def longest_contiguous_token_ratio(quote_tokens: list[str], source_tokens: list[str]) -> float:
    """Return length of longest contiguous token run shared by quote and source divided by len(quote)."""
    q_len = len(quote_tokens)
    s_len = len(source_tokens)
    if q_len == 0 or s_len == 0:
        return 0.0

    # Dynamic programming over the smaller dimension for exact contiguous match length.
    prev = [0] * (s_len + 1)
    best = 0
    for q_tok in quote_tokens:
        curr = [0] * (s_len + 1)
        for j, s_tok in enumerate(source_tokens, start=1):
            if q_tok == s_tok:
                val = prev[j - 1] + 1
                curr[j] = val
                if val > best:
                    best = val
        prev = curr
    return best / q_len


def _tokens_with_clause_starts(text: str) -> tuple[list[str], set[int]]:
    """Tokenize text and record the token indexes where a new clause begins."""
    tokens: list[str] = []
    starts: set[int] = set()
    for clause in _CLAUSE_BREAK_RE.split(unicodedata.normalize("NFKC", text or "")):
        starts.add(len(tokens))
        tokens.extend(normalize_text(clause).split())
    return tokens, starts


def _is_negator(tokens: list[str], idx: int) -> bool:
    token = tokens[idx]
    if token == "t":
        return idx > 0 and tokens[idx - 1] in _CONTRACTED_STEMS
    if token == "not" and idx + 1 < len(tokens) and tokens[idx + 1] == "only":
        return False
    return token in _NEGATORS


def _negated_before(tokens: list[str], clause_starts: set[int], start: int) -> bool:
    """Return True when a negation just before `start` in the same clause was left out."""
    for idx in range(start - 1, max(-1, start - 1 - NEGATION_WINDOW), -1):
        if idx + 1 in clause_starts or tokens[idx] in _CLAUSE_JOINERS:
            return False
        if _is_negator(tokens, idx):
            return True
    return False


def _has_faithful_match(quote_tokens: list[str], source: str) -> bool:
    """Return True if any qualifying match keeps the negation of the original sentence."""
    source_tokens, clause_starts = _tokens_with_clause_starts(source)
    prev = [0] * (len(source_tokens) + 1)
    for q_idx, q_tok in enumerate(quote_tokens):
        curr = [0] * (len(source_tokens) + 1)
        for j, s_tok in enumerate(source_tokens, start=1):
            if q_tok != s_tok:
                continue
            run = curr[j] = prev[j - 1] + 1
            if run / len(quote_tokens) < MIN_CONTIGUOUS_RATIO:
                continue
            outside = list(range(q_idx - run + 1)) + list(range(q_idx + 1, len(quote_tokens)))
            if any(_is_negator(quote_tokens, i) for i in outside):
                continue
            if not _negated_before(source_tokens, clause_starts, j - run):
                return True
        prev = curr
    return False


def score_quote_against_sources(
    quote: str,
    sources: dict[str, str],
) -> tuple[float, bool, str | None]:
    """Score a verbatim quote against each normalized source field individually."""
    norm_quote = normalize_text(quote)
    if len(norm_quote) < MIN_NORMALIZED_QUOTE_LEN:
        return (0.0, False, None)

    quote_tokens = norm_quote.split()
    if len(quote_tokens) < 2 and len(norm_quote) < 6:
        return (0.0, False, None)

    padded_quote = f" {norm_quote} "
    best_score = 0.0
    best_source: str | None = None

    for source_name, raw_text in sources.items():
        norm_source = normalize_text(raw_text)
        if not norm_source:
            continue
        if padded_quote in f" {norm_source} ":
            if _has_faithful_match(quote_tokens, raw_text):
                return (1.0, True, source_name)
            continue
        if len(quote_tokens) >= MIN_TOKEN_MATCH_LEN:
            ratio = longest_contiguous_token_ratio(quote_tokens, norm_source.split())
            if ratio >= MIN_CONTIGUOUS_RATIO and not _has_faithful_match(quote_tokens, raw_text):
                continue
            if ratio > best_score:
                best_score = ratio
                best_source = source_name

    verified = best_score >= MIN_CONTIGUOUS_RATIO
    return (best_score, verified, best_source if verified else None)


def _extract_items(raw_list: Any) -> list[dict[str, str]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        claim = str(entry.get("claim", "")).strip()
        quote = str(entry.get("verbatim_quote", "")).strip()
        if claim or quote:
            out.append({"claim": claim or quote, "verbatim_quote": quote})
    return out


def run_epistemic_gate(
    pass1_output: dict[str, Any],
    plaintiff_claim: str,
    defendant_rebuttal: str,
    voice_transcript: str = "",
    title: str = "",
) -> GateResult:
    """Verify every extracted claim against raw submission fields and demote fabrications."""
    sources: dict[str, str] = {
        "plaintiff": plaintiff_claim or "",
        "defendant": defendant_rebuttal or "",
    }
    if voice_transcript and voice_transcript.strip():
        sources["transcript"] = voice_transcript

    injection_detected, injection_signals = detect_prompt_injection(
        title, plaintiff_claim, defendant_rebuttal, voice_transcript
    )
    result = GateResult(
        injection_detected=injection_detected,
        injection_signals=injection_signals,
    )

    category_map = (
        ("facts", "FACT", "VERIFIED_FACT"),
        ("hearsay", "HEARSAY", "HEARSAY"),
        ("hyperbole", "PETTY_HYPERBOLE", "PETTY_HYPERBOLE"),
    )

    for json_key, category, ok_status in category_map:
        for entry in _extract_items(pass1_output.get(json_key)):
            score, verified, matched_source = score_quote_against_sources(
                entry["verbatim_quote"], sources
            )
            if category == "FACT":
                if verified:
                    result.facts_verified += 1
                    result.evidence.append(
                        EvidenceItem(
                            category="FACT",
                            status=ok_status,
                            claim=entry["claim"],
                            verbatim_quote=entry["verbatim_quote"],
                            grounding_score=score,
                            quote_verified=True,
                            matched_source=matched_source,
                        )
                    )
                else:
                    result.ungrounded_demoted += 1
                    result.evidence.append(
                        EvidenceItem(
                            category="STRUCK_UNGROUNDED",
                            status="STRUCK: UNGROUNDED",
                            claim=entry["claim"],
                            verbatim_quote=entry["verbatim_quote"],
                            grounding_score=score,
                            quote_verified=False,
                            matched_source=None,
                        )
                    )
            else:
                if not entry["verbatim_quote"] or not verified:
                    result.ungrounded_demoted += 1
                    result.evidence.append(
                        EvidenceItem(
                            category="STRUCK_UNGROUNDED",
                            status="STRUCK: UNGROUNDED",
                            claim=entry["claim"],
                            verbatim_quote=entry["verbatim_quote"],
                            grounding_score=score,
                            quote_verified=False,
                            matched_source=None,
                        )
                    )
                    continue

                if category == "HEARSAY":
                    result.hearsay_count += 1
                else:
                    result.hyperbole_count += 1

                result.evidence.append(
                    EvidenceItem(
                        category=category,
                        status=ok_status,
                        claim=entry["claim"],
                        verbatim_quote=entry["verbatim_quote"],
                        grounding_score=score,
                        quote_verified=verified,
                        matched_source=matched_source,
                    )
                )

    return result
