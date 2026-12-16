# 💜 Kira AI - Personal Telegram Assistant

A personal asynchronous AI assistant built with Python (`aiogram 3` + `openai`). 
Kira is not just a chatbot; she is a digital companion with long-term memory and native access to server tools (Docker, System Stats).

## 🚀 Features
- **Long-term Memory**: Saves chat history and important user facts in PostgreSQL (`asyncpg`).
- **Tool Calling**: Capable of managing the server by executing tools to fetch OS and Docker data.
- **Security Gateway**: Strict Whitelist-middleware. Ignores everyone except the owner to prevent scanning and spam.
- **Live UX**: Simulates typing (`send_chat_action`) dynamically during long server operations.

## 🛠 Tech Stack
- Python 3.13+
- `aiogram` 3.x
- `openai` (works via OpenRouter or local Ollama)
- PostgreSQL + `asyncpg`
- Docker & Docker Compose

## ⚙️ Quick Start

1. Clone the repository:
```bash
git clone [https://github.com/your-username/kira-ai.git](https://github.com/your-username/kira-ai.git)
cd kira-ai
```

2. Copy the environment template and fill in your tokens:
```bash
cp .env.example .env
```

3. Start the bot and database using Docker Compose:
```bash
docker compose up -d --build
```

## 📂 Project Structure
- `bot/llm.py` — Core LLM logic, tool calling loop, and context management.
- `bot/db.py` — Database queries (PostgreSQL) for history and stateful memory.
- `bot/tools.py` — Server interaction tools and function factory.
- `bot/security.py` — Whitelist middleware.
- `main.py` — Telegram entry point and event loop.

## Утренний дайджест

Кира отправляет владельцу (`ALLOWED_USER_ID`) одно Rich Message ежедневно в 08:00
по Киеву. Время задают `MORNING_TIME` (ЧЧ:ММ) и `MORNING_TIMEZONE` (Europe/Kyiv).
`MORNING_DIGEST_ENABLED=false` отключает расписание. Команда `/morning` доступна
владельцу в любое время. После доставки новости исключаются из следующих
выпусков, включая ручные. Фразы «утро» и «доброе утро» запускают ту же сводку
с погодой, парами КПИ, показателями Ubuntu и двумя свёрнутыми разделами новостей.

Для прогноза Open-Meteo задайте `WEATHER_LOCATION` (по умолчанию Бородянка).
При наличии пары `WEATHER_LAT` и `WEATHER_LON` прогноз строится по координатам,
а название используется в заголовке. В таблице показаны диапазон температур,
максимальная вероятность осадков и максимальная скорость ветра за каждые
шесть часов начиная с 06:00, включая следующую ночь.

Списки RSS/Atom в `MORNING_WORLD_FEEDS` и `MORNING_IT_FEEDS` разделяются запятыми.
Примеры есть в `.env.example`. Учитываются записи за последние 36 часов.
Кира выбирает до пяти событий на раздел. Если перевод недоступен, в выпуск
попадают только материалы с русскоязычными заголовками и описаниями.
Пропущенные статьи не отмечаются как отправленные.
