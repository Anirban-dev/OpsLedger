"""All settings in one place. Secrets come from .env or the environment, never from code."""
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")     # real environment variables win, so a host's settings are never overridden
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))

# The business date is frozen so date windows give the same answer on any day the demo is opened.
TODAY = date.fromisoformat(os.getenv("OPS_TODAY", "2026-12-30"))

# --- LLM ---
# Any provider with an OpenAI-compatible API. All three are set only in .env, or in the host's settings.
API_KEY = os.getenv("AI_API_KEY", "")
BASE_URL = os.getenv("AI_BASE_URL", "")
MODEL = os.getenv("MODEL", "")
EFFORT = os.getenv("EFFORT", "")     # sent only if set, because some models reject it
MAX_TOKENS = 8000
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
MAX_AGENT_STEPS = 8          # hard cap on LLM calls inside one user turn
MAX_TURNS_PER_SESSION = 30
MAX_LLM_CALLS_PER_DAY = int(os.getenv("MAX_LLM_CALLS_PER_DAY", "500"))  # protects a public key
# USD per 1M tokens: (input, output, cached input)
MODEL_PRICES = tuple(float(p) for p in os.getenv("MODEL_PRICES", "").split(",") if p.strip())
if len(MODEL_PRICES) not in (0, 3):
    raise ValueError("MODEL_PRICES needs 3 numbers: input,output,cached input. Leave it empty to hide costs.")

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
    return bool(API_KEY and BASE_URL and MODEL)
