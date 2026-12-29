"""Configuration and domain constants for firefly-receipts (stdlib only)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Mapping

CANONICAL_CATEGORIES: tuple[str, ...] = (
    "Mieszkanie i rachunki",
    "Studia i edukacja",
    "Jedzenie bazowe",
    "Przekąski, słodycze i gotowce",
    "Energetyki i napoje słodzone",
    "Jedzenie na mieście i dostawy",
    "Alkohol",
    "Auto i paliwo",
    "Dom, chemia i higiena",
    "Zdrowie, sport i wygląd",
    "Hobby, elektronika i rozrywka",
    "Ubrania i obuwie",
    "Prezenty i okazje",
    "Subskrypcje i usługi cyfrowe",
)

SOURCE_ACCOUNTS: tuple[str, ...] = (
    "Konto Pekao",
    "Portfel",
    "Skrytka na oszczędności",
)

DEFAULT_SOURCE_ACCOUNT = "Konto Pekao"
SETTLE_UP_ACCOUNT = "Należności (Settle Up)"
DEPOSIT_RETURN_CATEGORY = "Jedzenie bazowe"
DEFAULT_CATEGORY = "Jedzenie bazowe"
PARTICIPANT_KEYS: tuple[str, str, str] = ("owner", "p1", "p2")
DEFAULT_PARTICIPANT_LABELS: tuple[str, str, str] = ("Ja", "Współlokator 1", "Współlokator 2")
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.1-flash-lite", "gemini-flash-lite-latest")
DEFAULT_GEMINI_RETRY_SECONDS = 60.0
MAX_IMAGES_PER_RECEIPT = 4
MAX_IMAGE_BYTES = 15 * 1024 * 1024


@dataclass(frozen=True)
class Participant:
    key: str
    label: str
    is_owner: bool

    def to_dict(self) -> dict[str, object]:
        return {"key": self.key, "label": self.label, "is_owner": self.is_owner}


def parse_participants(raw: str | None) -> tuple[Participant, Participant, Participant]:
    """Parse 3 participant labels from env.

    Supports either:
    - Comma-separated labels: "Ja,Osoba A,Osoba B"
    - Keyed pairs: "owner:Ja,p1:Osoba A,p2:Osoba B"
    Falls back to neutral defaults when empty or incomplete.
    """
    labels = list(DEFAULT_PARTICIPANT_LABELS)
    cleaned = (raw or "").strip()
    if cleaned:
        parts = [item.strip() for item in cleaned.split(",") if item.strip()]
        if any(":" in item for item in parts):
            key_to_idx = {key: idx for idx, key in enumerate(PARTICIPANT_KEYS)}
            for item in parts:
                if ":" not in item:
                    continue
                key, value = item.split(":", 1)
                key = key.strip().lower()
                value = value.strip()
                if key in key_to_idx and value:
                    labels[key_to_idx[key]] = value[:40]
        else:
            for idx, value in enumerate(parts[:3]):
                if value:
                    labels[idx] = value[:40]

    return (
        Participant(key="owner", label=labels[0], is_owner=True),
        Participant(key="p1", label=labels[1], is_owner=False),
        Participant(key="p2", label=labels[2], is_owner=False),
    )


def parse_gemini_fallback_models(raw: str | None, primary_model: str) -> tuple[str, ...]:
    """Parse comma-separated Gemini fallback models, excluding primary and duplicates.

    - None: return DEFAULT_GEMINI_FALLBACK_MODELS (excluding primary).
    - Empty/whitespace string: explicitly disable fallback models.
    """
    candidates = DEFAULT_GEMINI_FALLBACK_MODELS if raw is None else raw.split(",")
    result: list[str] = []
    seen = {primary_model.strip()}
    for item in candidates:
        model = item.strip()
        if not model or model in seen:
            continue
        seen.add(model)
        result.append(model)
    return tuple(result)


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    pending_dir: Path
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    public_base_url: str
    firefly_public_url: str
    firefly_internal_url: str
    firefly_token: str
    gemini_api_key: str
    gemini_model: str
    gemini_fallback_models: tuple[str, ...]
    gemini_retry_seconds: float
    ntfy_internal_url: str
    ntfy_token: str
    ntfy_topic: str
    ntfy_alerts_topic: str
    api_token: str
    action_secret: str
    participants: tuple[Participant, Participant, Participant]

    def db_connect_kwargs(self) -> dict[str, object]:
        return {
            "host": self.db_host,
            "port": self.db_port,
            "dbname": self.db_name,
            "user": self.db_user,
            "password": self.db_password,
            "connect_timeout": 10,
        }

    @property
    def firefly_configured(self) -> bool:
        return bool(self.firefly_internal_url and self.firefly_token)

    @property
    def gemini_configured(self) -> bool:
        return bool(self.gemini_api_key and self.gemini_model)

    @property
    def ntfy_configured(self) -> bool:
        return bool(self.ntfy_internal_url and self.ntfy_token and self.ntfy_topic)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build runtime Settings from environment variables."""
    env = os.environ if environ is None else environ
    data_dir = Path(env.get("FIREFLY_RECEIPTS_DATA_DIR", "/data"))
    raw_port = env.get("FIREFLY_RECEIPTS_DB_PORT", "5432").strip() or "5432"
    try:
        db_port = int(raw_port)
    except ValueError:
        db_port = 5432
    gemini_model = env.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    gemini_fallback_models = parse_gemini_fallback_models(env.get("GEMINI_FALLBACK_MODELS"), gemini_model)
    raw_retry_seconds = env.get("GEMINI_RETRY_SECONDS", str(DEFAULT_GEMINI_RETRY_SECONDS)).strip()
    try:
        gemini_retry_seconds = float(raw_retry_seconds)
    except ValueError:
        gemini_retry_seconds = DEFAULT_GEMINI_RETRY_SECONDS
    gemini_retry_seconds = max(0.0, min(180.0, gemini_retry_seconds))
    return Settings(
        data_dir=data_dir,
        pending_dir=data_dir / "pending",
        db_host=env.get("FIREFLY_RECEIPTS_DB_HOST", "firefly-db").strip() or "firefly-db",
        db_port=db_port,
        db_name=env.get("FIREFLY_RECEIPTS_DB_NAME", "firefly_receipts").strip() or "firefly_receipts",
        db_user=env.get("FIREFLY_RECEIPTS_DB_USER", "firefly_receipts").strip() or "firefly_receipts",
        db_password=env.get("FIREFLY_RECEIPTS_DB_PASSWORD", ""),
        public_base_url=env.get("FIREFLY_RECEIPTS_PUBLIC_URL", "https://receipts.home.konzi.dev").rstrip("/"),
        firefly_public_url=env.get("FIREFLY_PUBLIC_URL", "https://budget.home.konzi.dev").rstrip("/"),
        firefly_internal_url=env.get("FIREFLY_INTERNAL_URL", "http://firefly:8080").rstrip("/"),
        firefly_token=env.get("FIREFLY_RECEIPTS_FIREFLY_TOKEN", "").strip(),
        gemini_api_key=env.get("GEMINI_API_KEY", "").strip(),
        gemini_model=gemini_model,
        gemini_fallback_models=gemini_fallback_models,
        gemini_retry_seconds=gemini_retry_seconds,
        ntfy_internal_url=env.get("NTFY_INTERNAL_URL", "http://ntfy:8080").rstrip("/"),
        ntfy_token=env.get("NTFY_TOKEN", "").strip(),
        ntfy_topic=env.get("NTFY_TOPIC", "jobs").strip() or "jobs",
        ntfy_alerts_topic=env.get("NTFY_ALERTS_TOPIC", "alerts").strip() or "alerts",
        api_token=env.get("FIREFLY_RECEIPTS_API_TOKEN", "").strip(),
        action_secret=env.get("FIREFLY_RECEIPTS_ACTION_SECRET", "").strip(),
        participants=parse_participants(env.get("FIREFLY_RECEIPTS_PARTICIPANTS")),
    )
