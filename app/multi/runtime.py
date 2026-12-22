"""Движок зеркал: основной бот и все подключённые боты в одном polling.

aiogram опрашивает список ботов одним start_polling, поэтому при подключении
или отключении зеркала polling перезапускается с новым списком.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Callable

from aiogram import Bot, Dispatcher

from app.multi import registry, routing

logger = logging.getLogger(__name__)

_hub: "MirrorHub | None" = None


def get_hub() -> "MirrorHub | None":
    return _hub


def set_hub(hub: "MirrorHub | None") -> None:
    global _hub
    _hub = hub


class MirrorHub:
    def __init__(
        self,
        dp: Dispatcher,
        primary: Bot,
        make_bot: Callable[[str], Bot],
        start_workers: Callable[[Bot], list[asyncio.Task]] | None = None,
        *,
        mirrors_enabled: bool = True,
    ) -> None:
        self._dp = dp
        self._primary = primary
        self._make_bot = make_bot
        self._start_workers = start_workers
        self.mirrors_enabled = mirrors_enabled
        self._mirrors: dict[str, Bot] = {}
        self._workers: dict[str, list[asyncio.Task]] = {}
        self._primary_alive = True
        self._leader = False
        self._legacy_leader = False
        self._owner = (
            os.getenv("RAILWAY_REPLICA_ID")
            or f"{os.getenv('RAILWAY_SERVICE_NAME') or 'local'}:{os.getpid()}"
        )
        self._reload_requested = False
        self._lock = asyncio.Lock()
        self._closing = False

    @property
    def primary(self) -> Bot:
        return self._primary

    @property
    def is_leader(self) -> bool:
        return self._leader

    def mirror_tokens(self) -> list[str]:
        return list(self._mirrors)

    def is_primary_token(self, token: str) -> bool:
        return (token or "").strip() == self._primary.token

    def make_probe(self, token: str) -> Bot:
        return self._make_bot(token)

    async def _probe(self, token: str) -> bool:
        bot = self._make_bot(token)
        try:
            await bot.get_me()
            return True
        except Exception as exc:
            logger.warning("mirror token …%s is dead: %s", token[-6:], exc)
            return False
        finally:
            try:
                await bot.session.close()
            except Exception:
                pass

    def _add(self, token: str) -> Bot:
        bot = self._make_bot(token)
        self._mirrors[token] = bot
        routing.register_bot(bot)
        if self._start_workers is not None:
            self._workers[token] = self._start_workers(bot)
        return bot

    async def _remove(self, token: str) -> None:
        bot = self._mirrors.pop(token, None)
        for task in self._workers.pop(token, []):
            task.cancel()
        if bot is None:
            return
        routing.unregister_bot(bot.id)
        try:
            await bot.session.close()
        except Exception:
            pass

    async def load_from_registry(self) -> int:
        if not self.mirrors_enabled:
            return 0
        try:
            rows = registry.list_active()
        except Exception:
            logger.exception("Failed to load mirror bots registry")
            return 0
        for row in rows:
            token = str(row.get("bot_token") or "").strip()
            if not token or token in self._mirrors or self.is_primary_token(token):
                continue
            if not await self._probe(token):
                registry.deactivate_token(token)
                continue
            self._add(token)
        logger.info("Mirror bots loaded: %s", len(self._mirrors))
        return len(self._mirrors)

    async def attach(self, token: str) -> bool:
        token = (token or "").strip()
        if not self.mirrors_enabled or not token or self.is_primary_token(token):
            return False
        if not self._leader:
            return False
        if token not in self._mirrors:
            bot = self._add(token)
            try:
                await bot.delete_webhook(drop_pending_updates=True)
            except Exception:
                logger.warning("deleteWebhook failed for mirror …%s", token[-6:])
        await self.request_reload()
        return True

    async def detach(self, token: str) -> None:
        token = (token or "").strip()
        if token not in self._mirrors:
            return
        bot = self._mirrors.get(token)
        for task in self._workers.pop(token, []):
            task.cancel()
        if bot is not None:
            routing.unregister_bot(bot.id)
        self._mirrors.pop(token, None)
        await self.request_reload()
        if bot is not None:
            try:
                await bot.session.close()
            except Exception:
                pass

    async def request_reload(self) -> None:
        async with self._lock:
            self._reload_requested = True
            try:
                await self._dp.stop_polling()
            except RuntimeError:
                pass

    async def refresh_primary(self) -> bool:
        """Основной бот могли удалить в BotFather. Зеркала от этого не зависят."""
        alive = await self._probe(self._primary.token)
        self._primary_alive = alive
        routing.set_primary_alive(alive)
        if not alive:
            logger.error(
                "Primary bot token is dead. Created bots keep polling without it (%s mirror(s)).",
                len(self._mirrors),
            )
        return alive

    async def sync_mirrors(self) -> None:
        """Опрос созданных ботов — только у сервиса, где их подключили.

        Соседний Railway-сервис со своим Ratecore API эти зеркала не забирает.
        Реплики одного сервиса выбирают лидера между собой.
        """
        if not self.mirrors_enabled or self._closing:
            return
        leader = registry.claim_leader(self._owner)
        legacy_leader = registry.claim_legacy_leader(self._owner)
        if not leader and not legacy_leader:
            if self._leader or self._legacy_leader or self._mirrors:
                logger.info("Another service polls created bots. This one only accepts new tokens.")
                for token in list(self._mirrors):
                    await self._remove(token)
                self._leader = False
                self._legacy_leader = False
                await self.request_reload()
            return
        became = (leader and not self._leader) or (legacy_leader and not self._legacy_leader)
        self._leader = leader
        self._legacy_leader = legacy_leader
        try:
            rows = registry.list_active() if leader else []
            if legacy_leader:
                rows.extend(registry.list_unscoped_active())
        except Exception:
            logger.exception("Failed to load mirror bots registry")
            return
        desired: list[str] = []
        for row in rows:
            token = str(row.get("bot_token") or "").strip()
            if token and not self.is_primary_token(token) and token not in desired:
                desired.append(token)
        desired_set = set(desired)
        changed = False
        for token in list(self._mirrors):
            if token not in desired_set:
                await self._remove(token)
                changed = True
        for token in desired:
            if token in self._mirrors:
                continue
            if not await self._probe(token):
                registry.deactivate_token(token)
                continue
            bot = self._add(token)
            try:
                await bot.delete_webhook(drop_pending_updates=True)
            except Exception:
                logger.warning("deleteWebhook failed for mirror …%s", token[-6:])
            changed = True
        if changed or (became and self._mirrors):
            logger.info("This service polls %s created bot(s)", len(self._mirrors))
            await self.request_reload()

    async def leader_loop(self) -> None:
        while not self._closing:
            try:
                await self.sync_mirrors()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Created-bot leader sync failed")
            await asyncio.sleep(10)

    def poll_bots(self) -> list[Bot]:
        bots: list[Bot] = []
        if self._primary_alive:
            bots.append(self._primary)
        bots.extend(self._mirrors.values())
        return bots

    async def _prune_dead(self) -> None:
        await self.refresh_primary()
        for token in list(self._mirrors):
            if not await self._probe(token):
                registry.deactivate_token(token)
                await self._remove(token)

    async def run(self) -> None:
        while not self._closing:
            await self.refresh_primary()
            bots = self.poll_bots()
            if not bots:
                logger.error("No live bots to poll. Retrying in 30 seconds.")
                await asyncio.sleep(30)
                continue
            self._reload_requested = False
            try:
                await self._dp.start_polling(*bots, close_bot_session=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Polling crashed, checking bot tokens")
                await self._prune_dead()
                await asyncio.sleep(3)
                continue
            if not self._reload_requested:
                break
            logger.info(
                "Polling restarted: primary=%s mirrors=%s",
                "up" if self._primary_alive else "deleted",
                len(self._mirrors),
            )

    async def close(self) -> None:
        self._closing = True
        registry.release_leader(self._owner)
        for token in list(self._mirrors):
            await self._remove(token)
