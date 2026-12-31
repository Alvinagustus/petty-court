"""Connector gateway URLs and zero-secret environment checks for petty-bailiff.

All credentials are held off-Sprite by Fly.io Connectors and injected by the host
gateway. Application code sends zero Authorization headers for upstream services.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

BOX_GATEWAY_URL = "https://api.sprites.dev/v1/gateway/box/ght5bIVe5Y4xFtSn67SB-g"
DEEPGRAM_GATEWAY_URL = "https://api.sprites.dev/v1/gateway/deepgram/CMrHlmpv5mle6Hkcpo9F0Q"
NEBIUS_GATEWAY_URL = "https://api.sprites.dev/v1/gateway/custom_api/6GEw7Y1NBf-C01j4X6GljA"

DEFAULT_NEBIUS_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
COURT_SEAL_PATH = Path("/home/sprite/.court_seal")
GOLDEN_CHECKPOINT_PATH = Path("/home/sprite/app/golden_checkpoint.txt")

_SECRET_ENV_PATTERN = re.compile(
    r"(API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY|BOX_CLIENT|DEEPGRAM|NEBIUS_KEY|OPENAI_KEY|FLY_API)",
    re.IGNORECASE,
)


def get_nebius_model() -> str:
    return os.environ.get("NEBIUS_MODEL", DEFAULT_NEBIUS_MODEL).strip() or DEFAULT_NEBIUS_MODEL


def count_env_secrets() -> int:
    """Count environment variables that look like provider credentials or secrets."""
    return sum(
        1
        for key, value in os.environ.items()
        if value and _SECRET_ENV_PATTERN.search(key)
    )


def load_court_seal(path: Path = COURT_SEAL_PATH) -> str:
    """Read the shared internal seal from disk (never stored in env)."""
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()


def load_golden_checkpoint_id(path: Path = GOLDEN_CHECKPOINT_PATH) -> str:
    """Read the deploy-time golden checkpoint ID (e.g., v1)."""
    if not path.is_file():
        return ""
    value = path.read_text(encoding="utf-8").strip()
    return value if re.fullmatch(r"v\d+", value) else ""
