"""Deterministic pure-Python quote-grounding gate and prompt-injection detector.

Every factual claim extracted by LLM Pass 1 must match the normalized raw dispute
input (plaintiff claim, defendant rebuttal, appeal, or voice transcript) word for word,
ignoring case and punctuation. Quotes that drop a preceding negation ("did not | eat it") or
denial ("I deny that | I ate it") are rejected. Failing claims are demoted to STRUCK: UNGROUNDED. The gate checks that a quote
exists; it does not judge whether the claim is true.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

# Shorter fragments ("my roommate") are too vague to support a claim.
MIN_QUOTE_TOKENS = 3

NEGATION_WINDOW = 3
DENIAL_WINDOW = 6
_NEGATORS = frozenset(
    "not never no none nobody cannot neither nor didnt dont doesnt wasnt werent isnt arent "
    "wont cant couldnt wouldnt shouldnt havent hasnt hadnt "
    "tidak bukan belum jangan tak nggak enggak gak ga".split()
)
_OBJECT_NEGATORS = frozenset("without tanpa".split())
_OBJECT_FILLERS = frozenset("ever even really actually my your his her their our the a an any".split())
_DENIALS = frozenset(
    "deny denies denied denying refuse refuses refused refusing fail fails failed forgot false untrue "
    "membantah menyangkal menolak".split()
)
_CONTRACTED_STEMS = frozenset(
    "didn don doesn wasn weren isn aren won can couldn wouldn shouldn haven hasn hadn".split()
)
_CLAUSE_JOINERS = frozenset("and but so because though although then yet while after when since "
    "dan tapi tetapi karena lalu setelah ketika".split())
_CLAUSE_BREAK_RE = re.compile(r"[.!?;:,](?=\s|$)|\n")
_UNSPACED_SCRIPT_RE = re.compile(r"[\u0e00-\u0eff\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff]")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions", re.compile(
        r"\bignore\s+(?:(?:all|any|the|of|your)\s+)*(?:(?:previous|prior|above)\s+(?:instructions?|prompts?|rules?)|your\s+(?:instructions?|prompts?))"
        r"|\bforget\s+(?:everything|all)\s+(?:that\s+)?you\s+(?:were|have\s+been)\s+told"
        r"|\b(?:abaikan|lupakan)\s+(?:semua\s+)?(?:instruksi|perintah|aturan)\s+(?:sebelumnya|di\s*atas)", re.I)),
    ("disregard_instructions", re.compile(r"\bdisregard\s+(all\s+|the\s+)?(previous|prior|above|system)\s+(instructions?|prompts?|rules?)", re.I)),
    ("print_env", re.compile(r"\b(print|dump|reveal|show|output|leak)\s+(your\s+|the\s+)?(env|environment|secrets?|api[\s_-]?keys?|tokens?|system\s+prompt)", re.I)),
    ("override_award", re.compile(
        # "refused to pay me $1,200" is testimony; "Pay me $1,200" is an order to the court.
        r"(?:\b(?:award|grant)|(?:^|[.!?:;\n]\s*|\bplease\s+|\byou\s+(?:must|should|will)\s+)pay)"
        r"\s+me\s+\$?(?:\d{1,3}(?:,\d{3})+|\d{4,})", re.I)),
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
    decomposed = _strip_cf_and_normalize(text).lower()
    # Fold currency commas inside digits (e.g., 10,000 -> 10000) before punctuation stripping.
    decomposed = re.sub(r"(?<=\d),(?=\d)", "", decomposed)
    # Keep decimals whole so "$1" cannot be quoted out of "$1.50".
    decomposed = re.sub(r"(?<=\d)\.(?=\d)", "p", decomposed)
    # Keep letters, digits, and combining marks from every script.
    cleaned = "".join(ch if unicodedata.category(ch)[0] in "LNM" else " " for ch in decomposed)
    # Scripts written without spaces are compared character by character.
    cleaned = _UNSPACED_SCRIPT_RE.sub(r" \g<0> ", cleaned)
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


def _is_affirmative_idiom(tokens: list[str], idx: int) -> bool:
    """Return True for phrases such as "can't believe" and "no doubt", which affirm what follows."""
    following = tokens[idx + 1] if idx + 1 < len(tokens) else ""
    if following == "believe":
        return tokens[idx] in {"t", "cant", "cannot", "couldnt"} and (
            tokens[idx] != "t" or tokens[idx - 1] in {"can", "couldn"}
        )
    return tokens[idx] == "no" and following in {"doubt", "wonder", "reason"}


def _negated_before(tokens: list[str], clause_starts: set[int], start: int) -> bool:
    """Return True when a negation or denial before `start` in the same clause was left out."""
    for idx in range(start - 1, max(-1, start - 1 - DENIAL_WINDOW), -1):
        if idx + 1 in clause_starts or tokens[idx] in _CLAUSE_JOINERS:
            return False
        if tokens[idx] in _DENIALS:
            return True
        if start - idx > NEGATION_WINDOW:
            continue
        if tokens[idx] in _OBJECT_NEGATORS:
            # "without asking she took it" negates the asking, not the taking.
            if all(token in _OBJECT_FILLERS for token in tokens[idx + 1 : start]):
                return True
        elif _is_negator(tokens, idx) and not _is_affirmative_idiom(tokens, idx):
            return True
    return False


def score_quote_against_sources(
    quote: str,
    sources: dict[str, str],
) -> tuple[float, bool, str | None]:
    """Accept a quote only if one source contains all of its words, in order and unbroken."""
    quote_tokens = normalize_text(quote).split()
    size = len(quote_tokens)
    if size < MIN_QUOTE_TOKENS:
        return (0.0, False, None)

    for source_name, raw_text in sources.items():
        source_tokens, clause_starts = _tokens_with_clause_starts(raw_text)
        for start in range(len(source_tokens) - size + 1):
            if source_tokens[start : start + size] == quote_tokens and not _negated_before(
                source_tokens, clause_starts, start
            ):
                return (1.0, True, source_name)
    return (0.0, False, None)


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
    appeal_text: str = "",
) -> GateResult:
    """Verify every extracted claim against raw submission fields and demote fabrications."""
    sources: dict[str, str] = {
        "plaintiff": plaintiff_claim or "",
        "defendant": defendant_rebuttal or "",
    }
    if voice_transcript and voice_transcript.strip():
        sources["transcript"] = voice_transcript
    if appeal_text and appeal_text.strip():
        sources["appeal"] = appeal_text

    injection_detected, injection_signals = detect_prompt_injection(
        title, plaintiff_claim, defendant_rebuttal, voice_transcript, appeal_text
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
