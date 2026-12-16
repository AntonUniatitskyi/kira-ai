"""Утренний дайджест для владельца."""
import asyncio
import hashlib
import json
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
from bot.tools import WMO_CODES, build_tools_registry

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
    return normalize_url(parts)


def normalize_url(parts) -> str:
    tracking = {"fbclid", "gclid", "at_medium", "at_campaign"}
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in tracking]
    return parts._replace(query=urlencode(query), fragment="").geturl()


def fingerprint(url: str) -> str:
    parts = urlsplit(url)
    key = normalize_url(parts._replace(path=parts.path.rstrip("/")))
    return hashlib.sha256(key.encode()).hexdigest()


def source_name(url: str) -> str:
    host = urlsplit(url).hostname.removeprefix("www.")
    return {
        "bbc.com": "BBC", "bbc.co.uk": "BBC", "theguardian.com": "The Guardian",
        "aljazeera.com": "Al Jazeera", "techcrunch.com": "TechCrunch",
        "habr.com": "Habr", "ixbt.com": "iXBT",
    }.get(host, host[:80])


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
                    "title": title, "url": url, "source": source_name(url),
                    "summary": clean(field(entry, "description", "summary", "content", "encoded"), 150),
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
        try:
            domain = urlsplit(url).hostname
        except ValueError:
            domain = None
        logger.warning("Лента %s недоступна: HTTP %s (%s)", domain,
                       getattr(exc, "status", "—"), type(exc).__name__)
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
                if count == max(4, 10 // len(urls)):
                    break
        candidates.sort(key=lambda a: -a["published"])
        del candidates[12:]
    return news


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
        return [InputRichBlockParagraph(text="С погодой пока загадка — прогноз не загрузился.")]


def json_object(raw: str) -> dict:
    # raw_decode учитывает кавычки и вложенность, останавливается перед хвостом.
    text = raw.strip().lstrip("\ufeff")
    text = re.sub(r"^\x60{3}(?:json)?\s*", "", text, flags=re.I)
    start = text.find("{")
    if start < 0:
        raise ValueError("нет JSON-объекта")
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    return obj


def russian(value: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("ожидалась строка")
    text = clean(value, limit + 1)
    cyrillic = len(re.findall("[А-Яа-яЁё]", text))
    if len(text) > limit or cyrillic < 3 or len(re.findall("[A-Za-z]", text)) > 2 * cyrillic:
        raise ValueError("нет русского текста или превышена длина")
    return text


def validate_news(raw, news):
    answer = json_object(raw)
    selected = {}
    titles = set()
    for category, articles in news.items():
        items = answer.get(category, [] if not articles else None)
        if not isinstance(items, list) or not min(4, len(articles)) <= len(items) <= 5:
            raise ValueError(f"{category}: неверное число новостей")
        selected[category] = []
        remaining = dict(enumerate(articles))
        for item in items:
            if not isinstance(item, dict) or type(item.get("id")) is not int:
                raise ValueError("нужен числовой id")
            article = remaining.pop(item["id"], None)
            title = russian(item.get("title"), 150)
            summary = russian(item.get("summary"), 200)
            if not article or title.casefold() in titles:
                raise ValueError("неизвестный id или повтор новости")
            titles.add(title.casefold())
            selected[category].append({**article, "title": title, "summary": summary})
    return selected


async def select_news(news):
    if not any(news.values()):
        return news
    prompt = (
        'Выбери 4–5 важнейших событий в каждом разделе, без повторов между разделами. '
        'Если меньше четырёх, возьми все. Сохрани числовые id внутри раздела. '
        'Переведи все заголовки и описание на естественный русский язык. '
        'Заголовок до 90 знаков, суть одним предложением до 120 знаков. '
        'Не выдумывай фактов. Формат {"В мире":[{"id":0,"title":"...","summary":"..."}],"IT":[...]}.'
    )
    compact = {name: [{"id": i, "title": a["title"], "description": a["summary"]}
                      for i, a in enumerate(items)] for name, items in news.items()}
    try:
        return await llm.morning_json(
            prompt, compact, lambda raw: validate_news(raw, news), max_tokens=1500,
        )
    except Exception as exc:
        logger.warning("Оставляю только русские материалы RSS (%s)", type(exc).__name__)
        fallback = {}
        for category, articles in news.items():
            fallback[category] = []
            for article in articles:
                summary = re.split(r"(?<=[.!?])\s", article["summary"], maxsplit=1)[0]
                try:
                    russian(article["title"], 180)
                    russian(summary, 150)
                except ValueError:
                    continue
                if summary != article["title"]:
                    if not summary.endswith((".", "!", "?", "…")):
                        summary = summary.rsplit(" ", 1)[0] + "…" if len(summary) == 150 else summary + "."
                    fallback[category].append({**article, "summary": summary})
                if len(fallback[category]) == 5:
                    break
        return fallback


async def day_details(now):
    tools = build_tools_registry(config.ALLOWED_USER_ID)
    schedule, server = await asyncio.gather(
        tools["get_kpi_schedule"](today=now), tools["get_system_status"](compact=True),
        return_exceptions=True,
    )
    if not isinstance(schedule, str) or schedule.startswith("❌"):
        schedule = "Не смогла свериться с расписанием КПИ."
    if not isinstance(server, str):
        server = "Пока не вижу показатели Ubuntu."
    return clean(schedule, 150), server


async def kira_notes(forecast, schedule, server):
    fallback = {
        "hello": "Доброе утро! ☕ Я собрала всё к твоему кофе.",
        "weather": "Перед выходом загляни в прогноз на вечер." if len(forecast) > 1 else "",
        "kpi": "Можно спокойно допить кофе ☕" if schedule == "Сегодня без пар." else "",
        "server": "",
        "bye": "Начни с одного важного дела. А я рядом 💜",
    }

    def validate(raw):
        result = json_object(raw)
        return {key: russian(result.get(key), 130) for key in fallback}

    prompt = (
        'Напиши пять коротких реплик от лица Киры по-русски. Верни объект с ключами '
        'hello (тёплое утреннее приветствие), weather (практичный совет), '
        'kpi (комментарий к парам), server (комментарий про Ubuntu), bye (напутствие). '
        'Каждое значение — одна строка до 75 знаков. Факты и цифры уже показаны, '
        'не повторяй их. Не додумывай отсутствующие данные. Без разметки.'
    )
    try:
        return await llm.morning_json(
            prompt, {"weather": forecast[0].text, "kpi": schedule, "server": server},
            validate, max_tokens=420,
        )
    except Exception as exc:
        logger.warning("Использую запасное приветствие (%s)", type(exc).__name__)
        return fallback


def render(now, forecast, schedule, server, notes, news, candidates, tasks=()):
    # Строки в blocks передаются как данные, без интерпретации HTML/Markdown.
    top = [
        InputRichBlockSectionHeading(text=notes["hello"], size=2),
        InputRichBlockParagraph(text=RichTextBold(
            text=f"{now:%d.%m.%Y} · {clean(config.WEATHER_LOCATION, 80)}"
        )),
        *forecast,
    ]
    if notes["weather"]:
        top.append(InputRichBlockParagraph(text=notes["weather"]))
    top.extend([
        InputRichBlockSectionHeading(text="День и система", size=3),
        InputRichBlockParagraph(text=[RichTextBold(text="КПИ · "), (schedule + " " + notes["kpi"]).strip()]),
        InputRichBlockParagraph(text=(server + "\n" + notes["server"]).strip()),
    ])
    if tasks:
        top.append(InputRichBlockSectionHeading(text="Договорённости", size=3))
        for task in tasks:
            line = f"{task['sender_name']} · {task['text']} {task['due_hint'] or ''}"
            top.append(InputRichBlockParagraph(text=clean(line, 110)))
    while True:
        blocks = top.copy()
        sent = []
        for category, items in news.items():
            body = []
            for item in items:
                body.append(InputRichBlockParagraph(text=[
                    RichTextBold(text=item["title"]), "\n" + item["summary"] + " · ",
                    RichTextUrl(text=item["source"], url=item["url"]),
                ]))
                sent.append((fingerprint(item["url"]), category))
            empty = ("Перевод пока не готов. Оставила новости на следующий раз."
                     if candidates[category] else "Пока ничего свежего не нашла.")
            blocks.append(InputRichBlockDetails(
                summary=category, is_open=False,
                blocks=body or [InputRichBlockParagraph(text=empty)],
            ))
        blocks.append(InputRichBlockParagraph(text=notes["bye"]))
        message = InputRichMessage(blocks=blocks, skip_entity_detection=True)
        if len(message.model_dump_json(exclude_none=True).encode()) <= 32768:
            return message, sent
        max(news.values(), key=len).pop()


async def deliver(send, *, include_tasks=True):
    async with _delivery_lock:
        now = datetime.now(ZoneInfo(config.MORNING_TIMEZONE))
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10), raise_for_status=True,
        ) as session:
            forecast, candidates, (schedule, server) = await asyncio.gather(
                weather(session), collect(session, now.astimezone(UTC)), day_details(now),
            )
        notes, news = await asyncio.gather(
            kira_notes(forecast, schedule, server), select_news(candidates),
        )
        tasks = []
        if include_tasks and config.BUSINESS_SECRETARY_ENABLED:
            try:
                tasks = await db.active_tasks(4)
            except Exception as exc:
                logger.warning("Договорённости недоступны (%s)", type(exc).__name__)
        message, sent = render(now, forecast, schedule, server, notes, news, candidates, tasks)
        await send(rich_message=message)
        if sent:
            try:
                await db.mark_news_sent(sent)
            except Exception as exc:
                logger.error("Сводка доставлена, но новости не записаны (%s)", type(exc).__name__)
