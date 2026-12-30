"""All settings in one place. Secrets come from the environment only."""
import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))

# The business date is frozen so date windows give the same answer on any day the demo is opened.
TODAY = date.fromisoformat(os.getenv("OPS_TODAY", "2026-12-30"))

# --- LLM ---
MODEL = os.getenv("MODEL", "claude-opus-5-6")
EFFORT = os.getenv("EFFORT", "low")
MAX_TOKENS = 8000
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
MAX_AGENT_STEPS = 8          # hard cap on LLM calls inside one user turn
MAX_TURNS_PER_SESSION = 30
MAX_LLM_CALLS_PER_DAY = int(os.getenv("MAX_LLM_CALLS_PER_DAY", "500"))  # protects a public key
# USD per 1M tokens: (input, output, cache write, cache read)
PRICES = {
    "claude-opus-5-6": (4.00, 20.00, 5.00, 0.20),
    "claude-sonnet-5-6": (2.00, 10.00, 2.50, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}

# --- Retrieval ---
RETRIEVAL = os.getenv("RETRIEVAL", "hybrid")  # hybrid | keyword
EMBED_REPO = "minishlab/potion-base-8M"
EMBED_REVISION = "bf8b056651a2c21b8d2565580b8569da283cab23"
EMBED_DIR = Path(os.getenv("EMBED_DIR", ROOT / "models" / "potion-base-8M"))

# --- Backend calls ---
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = float(os.getenv("BACKOFF_SECONDS", "0.4"))  # 0.4s, 0.8s, ...
STUCK_AFTER_SECONDS = 30     # an action still 'executing' after this is recovered


def llm_configured() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))
