from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Dict, Optional, Set, Tuple

import discord
from redbot.core import commands

from .serverlogger_v4 import ServerLogger as BaseServerLogger

Action = discord.AuditLogAction


class _AuditSlot:
    """Una voce del registro attivita' e quanti eventi puo' ancora spiegare."""

    __slots__ = ("entry", "received", "remaining")

    def __init__(self, entry: discord.AuditLogEntry, remaining: int):
        self.entry = entry
        self.received = time.monotonic()
        self.remaining = remaining


def _entry_count(entry) -> int:
    return max(1, int(getattr(entry.extra, "count", None) or 1))


class ServerLogger(BaseServerLogger):
    """ServerLogger v1.9: lo staffer arriva in tempo reale dal gateway, senza interrogare Discord."""

    __version__ = "1.9.0"
    # Quanto aspettare la voce del registro: se non arriva, l'azione non e' di uno staffer.
    AUDIT_WAIT_SECONDS = 0.8
    AUDIT_MATCH_SECONDS = 5.0
    DELETE_RECOUNT_SECONDS = 600.0
    # Voci senza un bersaglio certo o cumulative: ognuna spiega un numero limitato di eventi,
    # altrimenti chi esce da solo subito dopo risulterebbe disconnesso dallo staffer.
    CONSUMABLE = {
        Action.message_delete,
        Action.message_bulk_delete,
        Action.member_move,
        Action.member_disconnect,
    }
    WEBHOOK_ACTIONS = {Action.webhook_create, Action.webhook_update, Action.webhook_delete}

    def __init__(self, bot):
        super().__init__(bot)
        self._audit_slots: Dict[int, deque] = {}
        self._audit_waiters: Dict[int, Set[asyncio.Event]] = {}
        # (server, autore, canale) -> {id voce: (conteggio, ultimo aggiornamento)}
        self._delete_counts: Dict[Tuple[int, int, int], Dict[int, Tuple[int, float]]] = {}
        self._recount_locks: Dict[int, asyncio.Lock] = {}

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        self._store_entry(entry, _entry_count(entry))

    def _store_entry(self, entry: discord.AuditLogEntry, remaining: int) -> None:
        guild_id = entry.guild.id
        self._audit_slots.setdefault(guild_id, deque(maxlen=100)).append(_AuditSlot(entry, remaining))
        if entry.action is Action.message_delete:
            now = time.monotonic()
            for key, known in list(self._delete_counts.items()):
                if all(now - seen > self.DELETE_RECOUNT_SECONDS for _count, seen in known.values()):
                    del self._delete_counts[key]
            key = (guild_id, self._object_id(entry.target), self._object_id(getattr(entry.extra, "channel", None)))
            self._delete_counts.setdefault(key, {})[entry.id] = (_entry_count(entry), now)
        for waiter in self._audit_waiters.get(guild_id, ()):
            waiter.set()

    def _match_entry(self, guild_id, actions, target_id, channel_id) -> Optional[discord.AuditLogEntry]:
        now = time.monotonic()
        for slot in reversed(self._audit_slots.get(guild_id, ())):
            if now - slot.received > self.AUDIT_MATCH_SECONDS:
                break
            entry = slot.entry
            if entry.action not in actions or slot.remaining <= 0:
                continue
            entry_target = self._object_id(entry.target)
            if target_id is not None and entry_target not in (None, target_id):
                continue
            if channel_id is not None and entry.action not in self.WEBHOOK_ACTIONS:
                extra_id = self._object_id(getattr(entry.extra, "channel", None))
                if channel_id not in (extra_id, entry_target):
                    continue
            if entry.action in self.CONSUMABLE:
                slot.remaining -= 1
            return entry
        return None

    async def _wait_entry(self, guild, actions, *, target_id=None, channel_id=None):
        if (
            guild.me is None
            or not guild.me.guild_permissions.view_audit_log
            or not self.bot.intents.moderation
        ):
            return None

        waiter = asyncio.Event()
        waiters = self._audit_waiters.setdefault(guild.id, set())
        waiters.add(waiter)
        deadline = time.monotonic() + self.AUDIT_WAIT_SECONDS
        try:
            while True:
                waiter.clear()
                entry = self._match_entry(guild.id, actions, target_id, channel_id)
                if entry is not None:
                    return entry
                try:
                    await asyncio.wait_for(waiter.wait(), max(0, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    return None
        finally:
            waiters.discard(waiter)

    async def _recount_deletes(self, guild, target_id, channel_id):
        """Discord somma le eliminazioni ravvicinate in una voce esistente, senza avvisare.

        Solo se una voce simile e' recente vale la pena rileggere il conteggio.
        """
        key = (guild.id, target_id, channel_id)
        if key not in self._delete_counts:
            return None
        async with self._recount_locks.setdefault(guild.id, asyncio.Lock()):
            entry = self._match_entry(guild.id, {Action.message_delete}, target_id, channel_id)
            if entry is not None:
                return entry
            now = time.monotonic()
            known = self._delete_counts.get(key, {})
            if all(now - seen > self.DELETE_RECOUNT_SECONDS for _count, seen in known.values()):
                return None
            try:
                async for entry in guild.audit_logs(limit=10, action=Action.message_delete):
                    old = known.get(entry.id)
                    added = _entry_count(entry) - old[0] if old else 0
                    if added > 0:
                        self._store_entry(entry, added)
            except discord.HTTPException:
                return None
            return self._match_entry(guild.id, {Action.message_delete}, target_id, channel_id)

    @staticmethod
    def _entry_user(entry):
        if entry is None:
            return None
        if entry.user is not None:
            return entry.user
        return discord.Object(id=entry.user_id) if entry.user_id else None

    async def _find_audit_actor(self, guild, action, *, target_id=None, channel_id=None):
        entry = await self._wait_entry(guild, {action}, target_id=target_id, channel_id=channel_id)
        if entry is None and action is Action.message_delete and target_id is not None:
            entry = await self._recount_deletes(guild, target_id, channel_id)
        return self._entry_user(entry)

    async def _find_recent_audit_actor(self, guild, actions, *, target_id=None, channel_id=None):
        entry = await self._wait_entry(guild, set(actions), target_id=target_id, channel_id=channel_id)
        return self._entry_user(entry), entry.action if entry is not None else None

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        actor, action = await self._find_recent_audit_actor(
            member.guild, (Action.ban, Action.kick, Action.member_prune), target_id=member.id
        )
        if action is Action.ban:
            return  # Lo registra gia' on_member_ban.
        await self._emit(
            member.guild,
            "Kick dal server" if actor else "Uscita dal server",
            staffer=actor,
            user=member,
        )
