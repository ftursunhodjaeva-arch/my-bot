"""Сбор постов из публичных Telegram-каналов и RSS-лент + предварительный фильтр."""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import feedparser
import httpx
from bs4 import BeautifulSoup

from config import Sources

log = logging.getLogger(__name__)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; content-digest-bot/1.0)"}


@dataclass
class Post:
    uid: str            # уникальный id, например tg:channel/123 или rss:<link>
    source: str         # название источника
    url: str
    text: str
    published: datetime | None
    views: int = 0      # просмотры (только для Telegram)
    score: float = 0.0  # оценка предварительного фильтра


def _parse_views(raw: str) -> int:
    raw = raw.strip().upper().replace(",", ".")
    mult = 1
    if raw.endswith("K"):
        mult, raw = 1_000, raw[:-1]
    elif raw.endswith("M"):
        mult, raw = 1_000_000, raw[:-1]
    try:
        return int(float(raw) * mult)
    except ValueError:
        return 0


def parse_telegram_page(channel: str, html: str) -> list[Post]:
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    for msg in soup.select("div.tgme_widget_message[data-post]"):
        text_el = msg.select_one("div.tgme_widget_message_text")
        if not text_el:
            continue
        text = text_el.get_text("\n", strip=True)
        data_post = msg["data-post"]  # "channel/123"
        views_el = msg.select_one("span.tgme_widget_message_views")
        time_el = msg.select_one("time[datetime]")
        published = None
        if time_el:
            try:
                published = datetime.fromisoformat(time_el["datetime"])
            except ValueError:
                pass
        posts.append(
            Post(
                uid=f"tg:{data_post}",
                source=f"@{channel}",
                url=f"https://t.me/{data_post}",
                text=text,
                published=published,
                views=_parse_views(views_el.get_text()) if views_el else 0,
            )
        )
    return posts


async def fetch_telegram(client: httpx.AsyncClient, channel: str) -> list[Post]:
    try:
        r = await client.get(f"https://t.me/s/{channel}")
        r.raise_for_status()
        posts = parse_telegram_page(channel, r.text)
        log.info("Telegram @%s: %d постов", channel, len(posts))
        return posts
    except Exception as e:  # один сломанный источник не должен ронять весь сбор
        log.warning("Не удалось прочитать @%s: %s", channel, e)
        return []


async def fetch_rss(client: httpx.AsyncClient, url: str) -> list[Post]:
    try:
        r = await client.get(url)
        r.raise_for_status()
        feed = feedparser.parse(r.content)
        posts = []
        for e in feed.entries:
            summary = BeautifulSoup(e.get("summary", "") or "", "html.parser").get_text(" ", strip=True)
            text = f"{e.get('title', '')}\n\n{summary}".strip()
            published = None
            if e.get("published_parsed"):
                published = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
            link = e.get("link", url)
            posts.append(Post(uid=f"rss:{link}", source=feed.feed.get("title", url), url=link,
                              text=text, published=published))
        log.info("RSS %s: %d записей", url, len(posts))
        return posts
    except Exception as e:
        log.warning("Не удалось прочитать RSS %s: %s", url, e)
        return []


async def collect(sources: Sources) -> list[Post]:
    async with httpx.AsyncClient(headers=HEADERS, timeout=20, follow_redirects=True) as client:
        tasks = [fetch_telegram(client, c) for c in sources.telegram_channels]
        tasks += [fetch_rss(client, u) for u in sources.rss_feeds]
        results = await asyncio.gather(*tasks)
    return [p for chunk in results for p in chunk]


def _normalize(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()[:200]


def prefilter(posts: list[Post], sources: Sources, is_seen) -> list[Post]:
    """Отсев без ИИ: возраст, длина, ключевые слова, стоп-слова, дубли, уже виденные.
    Возвращает кандидатов, отсортированных по оценке (лучшие первыми)."""
    now = datetime.now(timezone.utc)
    min_date = now - timedelta(days=sources.max_age_days)
    result, fingerprints = [], set()

    # нормируем просмотры внутри каждого канала, чтобы большие каналы не забивали всё
    max_views: dict[str, int] = {}
    for p in posts:
        max_views[p.source] = max(max_views.get(p.source, 0), p.views)

    for p in posts:
        low = p.text.lower()
        if is_seen(p.uid):
            continue
        if len(p.text) < sources.min_length:
            continue
        if p.published and p.published < min_date:
            continue
        if any(w in low for w in sources.stop_words):
            continue
        hits = sum(1 for k in sources.keywords if k in low)
        if sources.keywords and hits == 0:
            continue
        fp = _normalize(p.text)
        if fp in fingerprints:
            continue
        fingerprints.add(fp)

        engagement = p.views / max_views[p.source] if max_views.get(p.source) else 0.5
        freshness = 1.0
        if p.published:
            freshness = max(0.0, 1 - (now - p.published).total_seconds() / (sources.max_age_days * 86400))
        p.score = min(hits, 5) / 5 * 0.4 + engagement * 0.4 + freshness * 0.2
        result.append(p)

    result.sort(key=lambda p: p.score, reverse=True)
    return result[: sources.candidates_for_ai]
