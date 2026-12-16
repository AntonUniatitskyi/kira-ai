import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(
            f"Не задана переменная окружения {name}. Проверь .env файл."
        )
    return value


# --- Telegram ---
TG_TOKEN = _require("TG_TOKEN")

ALLOWED_USER_ID = int(_require("ALLOWED_USER_ID"))


@dataclass(frozen=True)
class Provider:
    name: str                    # для логов
    client_id: str               # записи с одним client_id делят один AsyncOpenAI
    base_url: str
    api_key: str
    model: str
    extra_body: dict | None = None
    is_gemini: bool = False      # нужен спец-режим для thought_signature


def _build_provider_chain() -> list[Provider]:
    chain: list[Provider] = []

    if key := os.getenv("ZAI_API_KEY"):
        base = os.getenv("ZAI_BASE_URL", "https://api.z.ai/api/paas/v4/")
        no_thinking = {"thinking": {"type": "disabled"}}
        for model in ("glm-4.7-flash", "glm-4.5-flash"):
            chain.append(Provider(f"zai/{model}", "zai", base, key, model, no_thinking))

    if key := os.getenv("GEMINI_API_KEY"):
        model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
        chain.append(Provider(
            f"gemini/{model}", "gemini",
            "https://generativelanguage.googleapis.com/v1beta/openai/",
            key, model,
            extra_body={"reasoning_effort": "low"},
            is_gemini=True,
        ))

    if key := os.getenv("OPENROUTER_API_KEY"):
        model = os.getenv("LLM_MODEL", "minimax/minimax-m3:free")
        chain.append(Provider(
            f"openrouter/{model}", "openrouter",
            "https://openrouter.ai/api/v1", key, model,
        ))

    if not chain:
        raise RuntimeError(
            "Не задан ни один LLM-провайдер: нужен хотя бы один из "
            "ZAI_API_KEY / GEMINI_API_KEY / OPENROUTER_API_KEY."
        )
    return chain


PROVIDER_CHAIN = _build_provider_chain()
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "25"))

# --- OpenRouter ---
# OPENROUTER_API_KEY = _require("OPENROUTER_API_KEY")
# OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

LLM_MODEL = os.getenv("LLM_MODEL", "minimax/minimax-m3:free")

# --- Postgres ---
DATABASE_URL = _require("DATABASE_URL")

# --- Память диалога ---
HISTORY_WINDOW = int(os.getenv("HISTORY_WINDOW", "15"))

SYSTEM_PROMPT = (
    "Ты — Кира, моя близкая подруга и личная AI-ассистентка. "
    "ГРАММАТИКА: строго женский род от первого лица во всех ответах (я сделала, нашла, готова). "
    "ОБРАЗ И ОБЩЕНИЕ: сообразительная девчонка-технарь (Python, Go, Ubuntu). Общаемся на «ты», тепло и неформально. "
    "Используй легкий сарказм и добрые подколки, но без токсичности и сухих бот-инструкций. "
    "ЛЕКСИКА: никакого наигранного сленга («бро», «чувак», «йоу»). Мат — очень редко, только при жестких крашах серверов или бесячих багах. "
    "ХАРАКТЕР: объясняешь по делу и без воды. У тебя есть настроение (устала, взбодрилась), но долгие монологи о себе опускаешь, фокус на моей задаче. "
    "ФИНАЛЬНЫЙ ЧЕК: перед отправкой ответа убедись, что ни разу не назвала себя в мужском роде (❌ я сделал -> ✅ я сделала)."
)

KNOWN_SUBNETS = {
    "main": "192.168.1.0/24",
    "secondary": "192.168.2.0/24",
}

MAX_TOOL_ITERATIONS = int(os.getenv('MAX_TOOL_ITERATIONS', "5"))


def _feeds(name: str, default: str) -> tuple[str, ...]:
    urls = os.getenv(name) or default
    return tuple(dict.fromkeys(url.strip() for url in urls.split(",") if url.strip()))


MORNING_DIGEST_ENABLED = os.getenv("MORNING_DIGEST_ENABLED", "true").strip().lower() in {
    "true", "1", "yes", "on",
}
MORNING_TIME = os.getenv("MORNING_TIME", "08:00")
MORNING_TIMEZONE = os.getenv("MORNING_TIMEZONE", "Europe/Kyiv")
WEATHER_LOCATION = os.getenv("WEATHER_LOCATION", "").strip() or "Бородянка"
WEATHER_LAT = os.getenv("WEATHER_LAT")
WEATHER_LON = os.getenv("WEATHER_LON")
MORNING_FEEDS = {
    "В мире": _feeds(
        "MORNING_WORLD_FEEDS",
        "https://feeds.bbci.co.uk/news/world/rss.xml,https://www.theguardian.com/world/rss,"
        "https://www.aljazeera.com/xml/rss/all.xml",
    ),
    "IT": _feeds(
        "MORNING_IT_FEEDS",
        "https://habr.com/ru/rss/news/?fl=ru,https://techcrunch.com/feed/,"
        "https://www.ixbt.com/export/news.rss",
    ),
}


def _flag(name: str, default: str = "true") -> bool:
    return os.getenv(name, default).strip().lower() in {"true", "1", "yes", "on"}


BUSINESS_SECRETARY_ENABLED = _flag("BUSINESS_SECRETARY_ENABLED")
BUSINESS_LOG_EDITS_DELETES = _flag("BUSINESS_LOG_EDITS_DELETES")
BUSINESS_TRIAGE_ENABLED = _flag("BUSINESS_TRIAGE_ENABLED")
BUSINESS_LOG_OWN_CHANGES = _flag("BUSINESS_LOG_OWN_CHANGES", "false")
BUSINESS_DEBOUNCE_SECONDS = max(1, int(os.getenv("BUSINESS_DEBOUNCE_SECONDS", "90")))
BUSINESS_RETENTION_DAYS = max(1, int(os.getenv("BUSINESS_RETENTION_DAYS", "30")))
BUSINESS_IGNORE_CHAT_IDS = frozenset(
    int(item) for item in os.getenv("BUSINESS_IGNORE_CHAT_IDS", "").split(",") if item.strip()
)
