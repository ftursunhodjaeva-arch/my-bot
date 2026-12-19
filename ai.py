"""Работа с Claude: выбор лучшего поста и переписывание под шаблон канала."""
import json
import logging
import os

import anthropic

from collector import Post

log = logging.getLogger(__name__)
_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
client = anthropic.AsyncAnthropic(api_key=_API_KEY) if _API_KEY else None
_unavailable_reason = None if client else "ключ ИИ не задан"
MODEL = "claude-opus-5-5"

SELECT_SCHEMA = {
    "type": "object",
    "properties": {
        "best_index": {"type": "integer", "description": "Номер лучшего поста; -1 если ни один не подходит"},
        "reason": {"type": "string"},
        "rejected": {
            "type": "array",
            "description": "Номера постов, которые точно не подходят (реклама, недостоверно, не по теме)",
            "items": {"type": "integer"},
        },
    },
    "required": ["best_index", "reason", "rejected"],
    "additionalProperties": False,
}

REWRITE_SCHEMA = {
    "type": "object",
    "properties": {"post": {"type": "string", "description": "Готовый текст поста в HTML-разметке Telegram"}},
    "required": ["post"],
    "additionalProperties": False,
}

SELECT_SYSTEM = """Ты — редактор Telegram-канала о правильном питании и здоровом образе жизни.
Из списка постов других источников выбери ОДИН лучший для адаптации в нашем канале.

Критерии (по убыванию важности):
1. Достоверность: опирается на научный консенсус, нет опасных или сомнительных советов,
   нет «чудо-диет», детоксов, лечения болезней едой, продажи БАДов.
2. Польза: конкретный, применимый совет или интересный факт.
3. Тема: питание, сон, движение, привычки, рецепты ПП.
4. Не реклама и не розыгрыш.
5. Вовлечённость (просмотры) — как вспомогательный сигнал.

Если ни один пост не проходит по пунктам 1–4, верни best_index = -1."""

REWRITE_SYSTEM = """Ты — автор Telegram-канала о правильном питании и ЗОЖ.
Перепиши исходный материал своими словами строго по шаблону канала.

Требования:
- Следуй структуре, тону, эмодзи и хэштегам из шаблона. Комментарии шаблона (строки с #) — это правила, их не выводи.
- Пиши заново, не копируй фразы исходника, не упоминай исходный канал или сайт.
- Сохраняй только достоверные факты; убери сомнительное. Никаких медицинских обещаний.
- Разметка — только HTML-теги Telegram: <b>, <i>, <u>, <s>, <a href="...">, <code>. Без Markdown.
- Пост должен быть не длиннее 3500 символов.
- Язык поста — русский, даже если исходник на другом языке."""


class AIError(Exception):
    pass


class AIUnavailable(AIError):
    """ИИ не подключён или ключ неверный: бот переходит в режим без ИИ."""


def available() -> bool:
    return client is not None and _unavailable_reason is None


def unavailable_reason() -> str:
    return _unavailable_reason or ""


async def _ask(system: str, user: str, schema: dict, effort: str) -> dict:
    global _unavailable_reason
    if not available():
        raise AIUnavailable(f"ИИ не подключён: {unavailable_reason()}")
    try:
        response = await client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError as e:
        _unavailable_reason = "неверный ANTHROPIC_API_KEY"
        log.warning("Ключ Claude отклонён — дальше работаю без ИИ")
        raise AIUnavailable("ИИ не подключён: неверный ANTHROPIC_API_KEY") from e
    except anthropic.RateLimitError as e:
        raise AIError("Лимит запросов Claude исчерпан, попробуйте позже") from e
    except anthropic.APIStatusError as e:
        raise AIError(f"Ошибка Claude API ({e.status_code}): {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise AIError("Нет связи с Claude API") from e

    if response.stop_reason == "refusal":
        raise AIError("Claude отказался обрабатывать этот материал")
    if response.stop_reason == "max_tokens":
        raise AIError("Ответ Claude обрезан по длине")
    text = next((b.text for b in response.content if b.type == "text"), None)
    if not text:
        raise AIError("Пустой ответ Claude")
    return json.loads(text)


def _format_candidates(posts: list[Post]) -> str:
    parts = []
    for i, p in enumerate(posts):
        date = p.published.strftime("%Y-%m-%d") if p.published else "?"
        parts.append(f"### Пост {i}\nИсточник: {p.source} | дата: {date} | просмотры: {p.views}\n{p.text[:2500]}")
    return "\n\n".join(parts)


async def pick_best(posts: list[Post]) -> tuple[int, str, list[int]]:
    data = await _ask(SELECT_SYSTEM, _format_candidates(posts), SELECT_SCHEMA, effort="medium")
    idx = data["best_index"]
    if idx >= len(posts):
        idx = -1
    return idx, data["reason"], [i for i in data["rejected"] if 0 <= i < len(posts)]


async def rewrite(source_text: str, template: str, feedback: str | None = None, previous: str | None = None) -> str:
    user = f"<template>\n{template}\n</template>\n\n<source>\n{source_text}\n</source>"
    if previous and feedback:
        user += f"\n\n<previous_draft>\n{previous}\n</previous_draft>\n\nПожелания редактора к новой версии: {feedback}"
    elif previous:
        user += f"\n\n<previous_draft>\n{previous}\n</previous_draft>\n\nНапиши другой вариант, заметно отличающийся от предыдущего."
    data = await _ask(REWRITE_SYSTEM, user, REWRITE_SCHEMA, effort="medium")
    return data["post"].strip()
