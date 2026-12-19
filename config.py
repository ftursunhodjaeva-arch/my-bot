"""Загрузка настроек из .env, sources.yaml и template.md."""
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная {name} в файле .env (см. .env.example)")
    return value


@dataclass
class Sources:
    telegram_channels: list[str] = field(default_factory=list)
    rss_feeds: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    stop_words: list[str] = field(default_factory=list)
    max_age_days: int = 3
    min_length: int = 200
    candidates_for_ai: int = 15


def load_sources() -> Sources:
    data = yaml.safe_load((BASE_DIR / "sources.yaml").read_text(encoding="utf-8")) or {}
    s = Sources(**{k: v for k, v in data.items() if k in Sources.__dataclass_fields__})
    s.telegram_channels = [c.lstrip("@").strip() for c in s.telegram_channels or []]
    s.keywords = [k.lower() for k in s.keywords or []]
    s.stop_words = [w.lower() for w in s.stop_words or []]
    return s


def load_template() -> str:
    return (BASE_DIR / "template.md").read_text(encoding="utf-8")


@dataclass
class Settings:
    bot_token: str
    admin_id: int
    channel_id: str
    check_interval_hours: float
    db_path: Path = BASE_DIR / "bot.db"
    model: str = "claude-opus-5-5"


def load_settings() -> Settings:
    # ANTHROPIC_API_KEY необязателен: без него бот работает в режиме без ИИ (см. ai.available)
    return Settings(
        bot_token=_required("BOT_TOKEN"),
        admin_id=int(_required("ADMIN_ID")),
        channel_id=_required("CHANNEL_ID"),
        check_interval_hours=float(os.getenv("CHECK_INTERVAL_HOURS", "6") or 0),
    )
