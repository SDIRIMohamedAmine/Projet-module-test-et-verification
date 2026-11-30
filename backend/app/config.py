import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = BASE_DIR.parent
STORAGE_DIR = ROOT_DIR / "storage"
EVIDENCE_DIR = STORAGE_DIR / "evidence"
REPORTS_DIR = STORAGE_DIR / "reports"

load_dotenv(BASE_DIR / ".env")


def _int_env(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret")
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg2://postgres:postgres@localhost:5432/agent_e2e",
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    JSON_SORT_KEYS = False

    GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
    GROQ_MODEL = os.environ.get("GROQ_MODEL", "mimo-v2.6-flash")
    GROQ_BASE_URL = os.environ.get(
        "GROQ_BASE_URL", "https://api.groq.com/openai/v1"
    )

    # Lecture du code source de la cible (dépôt GitHub ou dossier local).
    # Dossiers parents autorisés pour la lecture locale, séparés par « ; » sous Windows.
    LOCAL_SOURCE_ROOTS = os.environ.get("LOCAL_SOURCE_ROOTS", "")
    # Budgets en octets envoyés à Groq. Réduisez-les en cas de limite de débit (HTTP 429).
    GENERATION_PROMPT_BYTES = _int_env("GENERATION_PROMPT_BYTES", 20_000)
    SOURCE_CONTEXT_BYTES = _int_env("SOURCE_CONTEXT_BYTES", 10_000)
    SOURCE_MAP_BYTES = _int_env("SOURCE_MAP_BYTES", 5_000)
    SOURCE_INDEX_BYTES = _int_env("SOURCE_INDEX_BYTES", 3_000)
    SOURCE_CHUNK_BYTES = _int_env("SOURCE_CHUNK_BYTES", 3_000)
    SOURCE_READ_ROUNDS = _int_env("SOURCE_READ_ROUNDS", 3)
    SOURCE_READS_PER_ROUND = _int_env("SOURCE_READS_PER_ROUND", 3)

    EVIDENCE_DIR = str(EVIDENCE_DIR)
    REPORTS_DIR = str(REPORTS_DIR)

    DEFAULT_EXPLORATION_LIMITS = {
        "max_pages": 15,
        "max_depth": 3,
        "max_duration_seconds": 120,
        "max_actions": 100,
        "action_timeout_ms": 8000,
    }


for _dir in (EVIDENCE_DIR, REPORTS_DIR):
    _dir.mkdir(parents=True, exist_ok=True)
