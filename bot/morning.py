"""Утренний дайджест для владельца."""
import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import aiohttp
from aiogram.types import (
    InputRichBlockDetails, InputRichBlockParagraph, InputRichBlockSectionHeading,
    InputRichBlockTable, InputRichMessage, RichBlockTableCell, RichTextBold, RichTextUrl,
)

from bot import config, db, llm
from bot.tools import WMO_CODES

logger = logging.getLogger("kira.morning")
_delivery_lock = asyncio.Lock()


def clean(value: str, limit: int) -> str:
    text = re.sub(r"<[^>]+>", " ", unescape(value[:4096]))
    return " ".join(text.encode("utf-8", "replace").decode().split())[:limit]


def article_url(base: str, link: str) -> str:
    if not link or len(link) > 1000 or re.search(r'[\s<>"\\\x00-\x1f]', link):
        raise ValueError
    parts = urlsplit(urljoin(base, link))
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError
    return parts._replace(fragment="").geturl()


def fingerprint(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
    key = parts._replace(query=urlencode(query), path=parts.path.rstrip("/")).geturl()
    return hashlib.sha256(key.encode()).hexdigest()


def field(entry, *names: str) -> str:
    for name in names:
        node = entry.find("{*}" + name)
        if node is not None:
            value = " ".join(node.itertext()).strip()
            if value:
                return value
    return ""


def parse_feed(raw: bytes, base: str, now: datetime) -> list[dict]:
    if b"<!DOCTYPE" in raw.upper():
        raise ValueError("DTD")
    root = ET.fromstring(raw)
    articles = []
    for entry in root.iter():
        if entry.tag.split("}")[-1] not in {"item", "entry"}:
            continue
        try:
            date = field(entry, "pubDate", "published", "date", "updated")
            try:
                published = datetime.fromisoformat(date)
            except ValueError:
                published = parsedate_to_datetime(date)
            if published.tzinfo is None:
                published = published.replace(tzinfo=UTC)
            if not timedelta(0) <= now - published <= timedelta(hours=36):
                continue
            link = next((node.get("href") for node in entry.findall("{*}link")
                         if node.get("rel", "alternate") == "alternate" and node.get("href")),
                        field(entry, "link", "guid"))
            url = article_url(base, link)
            title = clean(field(entry, "title"), 180)
            if title:
                articles.append({
                    "title": title, "url": url, "source": urlsplit(url).hostname[:80],
                    "summary": clean(field(entry, "description", "summary", "content", "encoded"), 320),
                    "published": published.timestamp(),
                })
        except (ValueError, OverflowError, TypeError):
            continue
    return articles


async def fetch_feed(session, url, now):
    try:
        async with session.get(url) as response:
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > 3_000_000:
                    raise ValueError("RSS too large")
            return parse_feed(bytes(data), str(response.url), now)
    except Exception as exc:
        logger.warning("Лента недоступна (%s)", type(exc).__name__)
        return []


async def collect(session, now):
    feeds = list(dict.fromkeys(url for urls in config.MORNING_FEEDS.values() for url in urls))
    results = await asyncio.gather(*(fetch_feed(session, url, now) for url in feeds))
    by_url = dict(zip(feeds, results))
    seen = await db.sent_news(list({fingerprint(a["url"]) for group in results for a in group}))
    titles = set()
    news = {}
    for category, urls in config.MORNING_FEEDS.items():
        candidates = news[category] = []
        for url in urls:
            count = 0
            for article in sorted(by_url[url], key=lambda a: -a["published"]):
                key = fingerprint(article["url"])
                title = re.sub(r"\W+", "", article["title"].casefold())
                if key in seen or title in titles:
                    continue
                seen.add(key)
                titles.add(title)
                candidates.append(article)
                count += 1
                if count == 10:
                    break
        candidates.sort(key=lambda a: -a["published"])
        del candidates[40:]
    return news


async def select_news(news):
    if not any(news.values()):
        return news
    try:
        answer = await llm.summarize_news(news)
        selected = {}
        titles = set()
        for category, articles in news.items():
            original = {a["url"]: a for a in articles}
            items = answer[category]
            if not isinstance(items, list) or not min(5, len(articles)) <= len(items) <= 7:
                raise ValueError
            selected[category] = []
            for item in items:
                article = original.pop(item["url"])
                title = clean(item["title"], 160)
                summary = clean(item["summary"], 300)
                if (not title or not summary or title.casefold() in titles
                        or item["source"] != article["source"]):
                    raise ValueError
                titles.add(title.casefold())
                selected[category].append({**article, "title": title, "summary": summary})
        return selected
    except Exception as exc:
        logger.warning("Использую заголовки RSS (%s)", type(exc).__name__)
        return {name: [{**a, "summary": ""} for a in articles[:7]]
                for name, articles in news.items()}


def weather_blocks(data):
    current, daily, hourly = data["current"], data["daily"], data["hourly"]
    condition = WMO_CODES.get(current["weather_code"], "Нет описания")
    summary = (
        f"{condition} · {current['temperature_2m']:.0f} °C, "
        f"ощущается как {current['apparent_temperature']:.0f} °C · "
        f"ветер {current['wind_speed_10m']:.0f} м/с\n"
        f"За день от {daily['temperature_2m_min'][0]:.0f} до "
        f"{daily['temperature_2m_max'][0]:.0f} °C · "
        f"вероятность осадков до {daily['precipitation_probability_max'][0]:.0f}%"
    )
    rows = [("Период", "°C", "Осадки", "Ветер, м/с")]
    # Берём местные часы, включая ночь следующих суток.
    for period, start in zip(("Утро", "День", "Вечер", "Ночь"), (6, 12, 18, 24)):
        indices = [i for i, stamp in enumerate(hourly["time"])
                   if start <= int(stamp[11:13]) + 24 * (stamp[:10] != daily["time"][0]) < start + 6]
        temps = [hourly["temperature_2m"][i] for i in indices]
        rain = max(hourly["precipitation_probability"][i] for i in indices)
        wind = max(hourly["wind_speed_10m"][i] for i in indices)
        rows.append((period, f"{min(temps):.0f}…{max(temps):.0f}", f"{rain:.0f}%", f"{wind:.0f}"))
    table = InputRichBlockTable(is_striped=True, is_compact=True, cells=[
        [RichBlockTableCell(text=value, align="left", valign="middle", is_header=i == 0)
         for value in row] for i, row in enumerate(rows)
    ])
    return [InputRichBlockParagraph(text=summary), table]


async def weather(session):
    try:
        lat, lon = config.WEATHER_LAT, config.WEATHER_LON
        if not (lat and lon):
            async with session.get("https://geocoding-api.open-meteo.com/v1/search", params={
                "name": config.WEATHER_LOCATION, "count": 1, "language": "ru",
            }) as response:
                location = (await response.json())["results"][0]
                lat, lon = location["latitude"], location["longitude"]
        async with session.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": float(lat), "longitude": float(lon), "timezone": config.MORNING_TIMEZONE,
            "wind_speed_unit": "ms", "forecast_days": 2,
            "current": "temperature_2m,apparent_temperature,wind_speed_10m,weather_code",
            "daily": "temperature_2m_min,temperature_2m_max,precipitation_probability_max",
            "hourly": "temperature_2m,precipitation_probability,wind_speed_10m",
        }) as response:
            return weather_blocks(await response.json())
    except Exception as exc:
        logger.warning("Погода недоступна (%s)", type(exc).__name__)
        return [InputRichBlockParagraph(text="Прогноз временно недоступен.")]


def render(now, forecast, news):
    # В blocks строки сериализуются как данные JSON без разбора HTML/Markdown.
    # Максимум 3 верхних блока, 2 секции и 14 абзацев.
    heading = InputRichBlockSectionHeading(
        text=f"{now:%d.%m.%Y} · {clean(config.WEATHER_LOCATION, 80)}", size=2
    )
    while True:
        blocks = [heading, *forecast]
        sent = []
        for category, items in news.items():
            body = []
            for item in items:
                text = [RichTextBold(text=item["title"]), "\n"]
                if item["summary"]:
                    text.append(item["summary"] + " · ")
                text.append(RichTextUrl(text=item["source"], url=item["url"]))
                body.append(InputRichBlockParagraph(text=text))
                sent.append((fingerprint(item["url"]), category))
            blocks.append(InputRichBlockDetails(
                summary=category, is_open=True,
                blocks=body or [InputRichBlockParagraph(text="Свежих новостей нет.")],
            ))
        message = InputRichMessage(blocks=blocks, skip_entity_detection=True)
        if len(message.model_dump_json(exclude_none=True).encode()) <= 32768:
            return message, sent
        max(news.values(), key=len).pop()


async def deliver(send):
    async with _delivery_lock:
        now = datetime.now(ZoneInfo(config.MORNING_TIMEZONE))
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10), raise_for_status=True,
        ) as session:
            forecast, news = await asyncio.gather(weather(session), collect(session, now.astimezone(UTC)))
        message, sent = render(now, forecast, await select_news(news))
        await send(rich_message=message)
        if sent:
            await db.mark_news_sent(sent)
