"""Реестр ботов-зеркал: владелец, токен, статус.

Postgres-таблица рядом с документами магазина, без базы — локальный JSON.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

from app.services.postgres_store import PostgresDocumentStore

logger = logging.getLogger(__name__)

REGISTRY_FILE = "storage/shop_bots.json"
_file_lock = threading.RLock()
_schema_ready = False


def _table() -> str:
    base = PostgresDocumentStore.TABLE_NAME
    if base.endswith("documents"):
        return base[: -len("documents")] + "shop_bots"
    return f"{base}_shop_bots"


def _use_table() -> bool:
    return PostgresDocumentStore.is_enabled()


def constructor_tenant() -> str:
    """Идентификатор сервиса-владельца созданных ботов.

    Бот, подключённый на одном Railway-сервисе, не должен опрашиваться соседним
    сервисом с чужими RATECORE_API_KEY. Реплики одного сервиса делят tenant.
    Несколько сервисов одного магазина можно склеить через CONSTRUCTOR_TENANT.
    """
    explicit = (os.getenv("CONSTRUCTOR_TENANT") or "").strip()
    if explicit:
        return explicit[:120]
    service_id = (os.getenv("RAILWAY_SERVICE_ID") or "").strip()
    if service_id:
        return f"railway:{service_id}"[:120]
    service_name = (
        os.getenv("RAILWAY_SERVICE_NAME")
        or os.getenv("RENDER_SERVICE_NAME")
        or ""
    ).strip()
    if service_name:
        project = (os.getenv("RAILWAY_PROJECT_ID") or "").strip()
        raw = f"service:{project}:{service_name}" if project else f"service:{service_name}"
        return raw[:120]
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if token:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:20]
        return f"token:{digest}"
    return "local"


def _row_tenant(row: dict[str, Any] | None) -> str:
    return str((row or {}).get("tenant_id") or "").strip()


def _belongs_here(row: dict[str, Any] | None, tenant: str | None = None) -> bool:
    current = tenant if tenant is not None else constructor_tenant()
    stored = _row_tenant(row)
    return (not stored) or stored == current


def ensure_schema() -> None:
    global _schema_ready
    if _schema_ready or not _use_table():
        return
    table = _table()
    with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
        with conn.cursor() as cur:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {table} (
                    owner_telegram_id BIGINT PRIMARY KEY,
                    owner_username TEXT NOT NULL DEFAULT '',
                    bot_telegram_id BIGINT NOT NULL UNIQUE,
                    bot_username TEXT NOT NULL DEFAULT '',
                    bot_token TEXT NOT NULL,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT ''"
            )
    _schema_ready = True


def _load_file() -> list[dict[str, Any]]:
    with _file_lock:
        if not os.path.exists(REGISTRY_FILE):
            return []
        try:
            with open(REGISTRY_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            logger.exception("shop bots registry is unreadable")
            return []
    bots = data.get("bots") if isinstance(data, dict) else None
    return [item for item in bots or [] if isinstance(item, dict) and item.get("bot_token")]


def _save_file(bots: list[dict[str, Any]]) -> None:
    with _file_lock:
        os.makedirs(os.path.dirname(REGISTRY_FILE) or ".", exist_ok=True)
        tmp = REGISTRY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"bots": bots}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, REGISTRY_FILE)


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "owner_telegram_id": int(row.get("owner_telegram_id") or 0),
        "owner_username": str(row.get("owner_username") or ""),
        "bot_telegram_id": int(row.get("bot_telegram_id") or 0),
        "bot_username": str(row.get("bot_username") or ""),
        "is_active": bool(row.get("is_active", True)),
        "created_at": str(row.get("created_at") or ""),
        "tenant_id": _row_tenant(row),
    }


def list_active() -> list[dict[str, Any]]:
    """Активные зеркала этого сервиса вместе с токенами — только для движка."""
    tenant = constructor_tenant()
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT owner_telegram_id, owner_username, bot_telegram_id, bot_username,
                           bot_token, tenant_id
                    FROM {_table()}
                    WHERE is_active = TRUE AND tenant_id = %s
                    ORDER BY created_at
                    """,
                    (tenant,),
                )
                rows = cur.fetchall()
        return [
            {
                "owner_telegram_id": int(row[0]),
                "owner_username": row[1] or "",
                "bot_telegram_id": int(row[2]),
                "bot_username": row[3] or "",
                "bot_token": str(row[4] or "").strip(),
                "tenant_id": str(row[5] or "").strip(),
            }
            for row in rows
            if row and row[4]
        ]
    return [
        dict(item)
        for item in _load_file()
        if item.get("is_active", True) and _row_tenant(item) == tenant
    ]


def list_unscoped_active() -> list[dict[str, Any]]:
    """Старые зеркала без tenant: оставляем как были, без перепривязки."""
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT owner_telegram_id, owner_username, bot_telegram_id, bot_username,
                           bot_token, tenant_id
                    FROM {_table()}
                    WHERE is_active = TRUE AND coalesce(tenant_id, '') = ''
                    ORDER BY created_at
                    """
                )
                rows = cur.fetchall()
        return [
            {
                "owner_telegram_id": int(row[0]),
                "owner_username": row[1] or "",
                "bot_telegram_id": int(row[2]),
                "bot_username": row[3] or "",
                "bot_token": str(row[4] or "").strip(),
                "tenant_id": str(row[5] or "").strip(),
            }
            for row in rows
            if row and row[4]
        ]
    return [
        dict(item)
        for item in _load_file()
        if item.get("is_active", True) and not _row_tenant(item)
    ]


def list_for_admin() -> list[dict[str, Any]]:
    tenant = constructor_tenant()
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT owner_telegram_id, owner_username, bot_telegram_id, bot_username,
                           is_active, created_at, tenant_id
                    FROM {_table()}
                    WHERE tenant_id = %s OR coalesce(tenant_id, '') = ''
                    ORDER BY created_at
                    """,
                    (tenant,),
                )
                rows = cur.fetchall()
        return [
            _public(
                {
                    "owner_telegram_id": row[0],
                    "owner_username": row[1],
                    "bot_telegram_id": row[2],
                    "bot_username": row[3],
                    "is_active": row[4],
                    "created_at": row[5].strftime("%d.%m.%Y %H:%M") if row[5] else "",
                    "tenant_id": row[6],
                }
            )
            for row in rows
        ]
    return [_public(item) for item in _load_file() if _belongs_here(item, tenant)]


def get_owner_bot(owner_telegram_id: int) -> dict[str, Any] | None:
    owner = int(owner_telegram_id)
    tenant = constructor_tenant()
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT owner_telegram_id, owner_username, bot_telegram_id, bot_username,
                           is_active, created_at, tenant_id
                    FROM {_table()} WHERE owner_telegram_id = %s
                    """,
                    (owner,),
                )
                row = cur.fetchone()
        if not row:
            return None
        public = _public(
            {
                "owner_telegram_id": row[0],
                "owner_username": row[1],
                "bot_telegram_id": row[2],
                "bot_username": row[3],
                "is_active": row[4],
                "created_at": row[5].strftime("%d.%m.%Y %H:%M") if row[5] else "",
                "tenant_id": row[6],
            }
        )
        if public.get("is_active") and not _belongs_here(public, tenant):
            return None
        return public
    for item in _load_file():
        if int(item.get("owner_telegram_id") or 0) == owner:
            if item.get("is_active", True) and not _belongs_here(item, tenant):
                return None
            return _public(item)
    return None


def register(
    owner_telegram_id: int,
    owner_username: str,
    bot_telegram_id: int,
    bot_username: str,
    bot_token: str,
) -> tuple[bool, str]:
    token = (bot_token or "").strip()
    owner = int(owner_telegram_id)
    bot_id = int(bot_telegram_id)
    tenant = constructor_tenant()
    if not token:
        return False, "Пустой токен."
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT owner_telegram_id, tenant_id FROM {_table()} WHERE bot_telegram_id = %s",
                    (bot_id,),
                )
                existing = cur.fetchone()
                if existing and int(existing[0]) != owner:
                    return False, "Этот бот уже подключён другим человеком."
                cur.execute(
                    f"""
                    INSERT INTO {_table()}
                        (owner_telegram_id, owner_username, bot_telegram_id, bot_username, bot_token, is_active, tenant_id)
                    VALUES (%s, %s, %s, %s, %s, TRUE, %s)
                    ON CONFLICT (owner_telegram_id) DO UPDATE SET
                        owner_username = EXCLUDED.owner_username,
                        bot_telegram_id = EXCLUDED.bot_telegram_id,
                        bot_username = EXCLUDED.bot_username,
                        bot_token = EXCLUDED.bot_token,
                        is_active = TRUE,
                        tenant_id = EXCLUDED.tenant_id
                    """,
                    (owner, owner_username or "", bot_id, bot_username or "", token, tenant),
                )
        return True, "Бот подключён."

    bots = _load_file()
    for item in bots:
        if int(item.get("bot_telegram_id") or 0) == bot_id and int(item.get("owner_telegram_id") or 0) != owner:
            return False, "Этот бот уже подключён другим человеком."
    row = {
        "owner_telegram_id": owner,
        "owner_username": owner_username or "",
        "bot_telegram_id": bot_id,
        "bot_username": bot_username or "",
        "bot_token": token,
        "is_active": True,
        "tenant_id": tenant,
        "created_at": datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M"),
    }
    kept = [item for item in bots if int(item.get("owner_telegram_id") or 0) != owner]
    kept.append(row)
    _save_file(kept)
    return True, "Бот подключён."


def deactivate_owner(owner_telegram_id: int) -> str | None:
    """Выключает бота владельца и возвращает его токен, чтобы снять с движка."""
    owner = int(owner_telegram_id)
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {_table()} SET is_active = FALSE
                    WHERE owner_telegram_id = %s AND is_active = TRUE
                    RETURNING bot_token
                    """,
                    (owner,),
                )
                row = cur.fetchone()
        return str(row[0]).strip() if row and row[0] else None
    bots = _load_file()
    token = None
    for item in bots:
        if int(item.get("owner_telegram_id") or 0) == owner and item.get("is_active", True):
            item["is_active"] = False
            token = str(item.get("bot_token") or "").strip() or None
    if token:
        _save_file(bots)
    return token


def deactivate_token(bot_token: str) -> bool:
    token = (bot_token or "").strip()
    if not token:
        return False
    if _use_table():
        ensure_schema()
        with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {_table()} SET is_active = FALSE WHERE bot_token = %s",
                    (token,),
                )
                return cur.rowcount > 0
    bots = _load_file()
    changed = False
    for item in bots:
        if str(item.get("bot_token") or "").strip() == token and item.get("is_active", True):
            item["is_active"] = False
            changed = True
    if changed:
        _save_file(bots)
    return changed


def _leader_table() -> str:
    bots = _table()
    suffix = "shop_bots"
    if bots.endswith(suffix):
        return bots[: -len(suffix)] + "constructor_leaders"
    return f"{bots}_leaders"


def _claim_lock(lock_id: str, owner: str, ttl_seconds: int) -> bool:
    table = _leader_table()
    with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
        with conn.cursor() as cur:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {table} (
                    tenant_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    until TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                INSERT INTO {table} (tenant_id, owner, until)
                VALUES (%s, %s, NOW() + make_interval(secs => %s))
                ON CONFLICT (tenant_id) DO UPDATE
                    SET owner = EXCLUDED.owner,
                        until = EXCLUDED.until
                WHERE {table}.until < NOW() OR {table}.owner = EXCLUDED.owner
                RETURNING owner
                """,
                (lock_id, owner, int(ttl_seconds)),
            )
            row = cur.fetchone()
    return bool(row and str(row[0]) == owner)


def claim_leader(owner: str, ttl_seconds: int = 30) -> bool:
    """Один процесс этого сервиса держит опрос созданных здесь ботов.

    Соседний Railway-сервис со своими RATECORE_* ведёт свой lock и свои зеркала.
    Без Postgres каждый сервис видит только свой файл и сам себе ведущий.
    """
    owner = (owner or "").strip()
    if not owner:
        return False
    if not _use_table():
        return True
    ensure_schema()
    return _claim_lock(constructor_tenant(), owner, ttl_seconds)


def claim_legacy_leader(owner: str, ttl_seconds: int = 30) -> bool:
    """Один процесс на базу опрашивает старые зеркала без tenant."""
    owner = (owner or "").strip()
    if not owner:
        return False
    if not _use_table():
        return True
    ensure_schema()
    return _claim_lock("__unscoped__", owner, ttl_seconds)


def _release_lock(lock_id: str, owner: str) -> None:
    table = _leader_table()
    with PostgresDocumentStore._connection() as conn:  # noqa: SLF001
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {table}
                SET until = NOW() - INTERVAL '1 second'
                WHERE tenant_id = %s AND owner = %s
                """,
                (lock_id, owner),
            )


def release_leader(owner: str) -> None:
    if not _use_table():
        return
    try:
        _release_lock(constructor_tenant(), owner)
        _release_lock("__unscoped__", owner)
    except Exception:
        logger.exception("Failed to release constructor leader lock")
