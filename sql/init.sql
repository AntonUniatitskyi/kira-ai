
CREATE TABLE IF NOT EXISTS messages (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content     TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Индекс под самый частый запрос: "последние N сообщений конкретного юзера"
CREATE INDEX IF NOT EXISTS idx_messages_user_created
    ON messages (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_facts (
    user_id     BIGINT NOT NULL,
    key         VARCHAR(255) NOT NULL,
    value       TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS morning_sent_news (
    url_hash TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS business_connections (
    business_connection_id TEXT PRIMARY KEY,
    user_chat_id BIGINT NOT NULL,
    owner_id BIGINT NOT NULL,
    can_reply BOOLEAN NOT NULL,
    is_enabled BOOLEAN NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS business_messages (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    business_connection_id TEXT NOT NULL,
    sender_id BIGINT,
    sender_name TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('in','out')),
    media_type TEXT,
    text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    edited_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS business_messages_created ON business_messages(created_at);

CREATE TABLE IF NOT EXISTS business_tasks (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    sender_name TEXT NOT NULL,
    text TEXT NOT NULL,
    due_hint TEXT,
    source_message_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','done')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS business_active ON business_tasks(id) WHERE status='active';

CREATE TABLE IF NOT EXISTS business_drafts (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    business_connection_id TEXT NOT NULL,
    reply_to_message_id BIGINT NOT NULL,
    draft_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','dismissed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS business_draft_group ON business_drafts(chat_id, reply_to_message_id);
CREATE INDEX IF NOT EXISTS business_draft_created ON business_drafts(created_at);
