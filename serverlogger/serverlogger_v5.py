from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Callable, Dict, Optional, Set, Tuple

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
    """ServerLogger v2.0: distingue chi agisce da solo da chi subisce l'azione di uno staffer."""

    __version__ = "2.0.0"
    # Quanto aspettare la voce del registro: se non arriva, l'azione non e' di uno staffer.
    AUDIT_WAIT_SECONDS = 0.8
    AUDIT_MATCH_SECONDS = 5.0
    # Una voce in ritardo entro questo tempo corregge il log gia' inviato.
    AUDIT_LATE_SECONDS = 4.0
    RECOUNT_SECONDS = 600.0
    # Voci senza un bersaglio certo o cumulative: ognuna spiega un numero limitato di eventi,
    # altrimenti chi esce da solo subito dopo risulterebbe disconnesso dallo staffer.
    CONSUMABLE = {
        Action.message_delete,
        Action.member_move,
        Action.member_disconnect,
    }
    WEBHOOK_ACTIONS = {Action.webhook_create, Action.webhook_update, Action.webhook_delete}

    def __init__(self, bot):
        super().__init__(bot)
        self._audit_slots: Dict[int, deque] = {}
        self._audit_waiters: Dict[int, Set[asyncio.Event]] = {}
        # (server, azione, bersaglio, canale) -> {id voce: (conteggio, ultimo aggiornamento)}
        self._entry_counts: Dict[tuple, Dict[int, Tuple[int, float]]] = {}
        self._recount_locks: Dict[int, asyncio.Lock] = {}
        # Ritardo minimo osservato tra creazione e arrivo delle voci (orologi compresi).
        self._audit_offset = float("inf")
        self._late_checks: Set[asyncio.Task] = set()

    async def cog_unload(self) -> None:
        for task in self._late_checks:
            task.cancel()
        await super().cog_unload()

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        self._audit_offset = min(self._audit_offset, time.time() - entry.created_at.timestamp())
        self._store_entry(entry, _entry_count(entry))

    def _count_key(self, guild_id, action, target_id, channel_id) -> tuple:
        if action is Action.member_disconnect:
            return (guild_id, action, None, None)
        return (guild_id, action, None if action is Action.member_move else target_id, channel_id)

    def _store_entry(self, entry: discord.AuditLogEntry, remaining: int) -> None:
        guild_id = entry.guild.id
        self._audit_slots.setdefault(guild_id, deque(maxlen=100)).append(_AuditSlot(entry, remaining))
        if entry.action in self.CONSUMABLE:
            now = time.monotonic()
            for key, known in list(self._entry_counts.items()):
                if all(now - seen > self.RECOUNT_SECONDS for _count, seen in known.values()):
                    del self._entry_counts[key]
            key = self._count_key(
                guild_id,
                entry.action,
                self._object_id(entry.target),
                self._object_id(getattr(entry.extra, "channel", None)),
            )
            self._entry_counts.setdefault(key, {})[entry.id] = (_entry_count(entry), now)
        for waiter in self._audit_waiters.get(guild_id, ()):
            waiter.set()

    def _match_entry(
        self, guild_id, actions, target_id, channel_id, created_before=None
    ) -> Optional[discord.AuditLogEntry]:
        now = time.monotonic()
        for slot in reversed(self._audit_slots.get(guild_id, ())):
            if now - slot.received > self.AUDIT_MATCH_SECONDS:
                break
            entry = slot.entry
            if entry.action not in actions or slot.remaining <= 0:
                continue
            if created_before is not None and entry.created_at.timestamp() > created_before:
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

    def _can_see_actors(self, guild) -> bool:
        return bool(
            guild.me is not None
            and guild.me.guild_permissions.view_audit_log
            and self.bot.intents.moderation
        )

    async def _wait_entry(
        self, guild, actions, *, target_id=None, channel_id=None, seconds=None, created_before=None
    ):
        if not self._can_see_actors(guild):
            return None

        waiter = asyncio.Event()
        waiters = self._audit_waiters.setdefault(guild.id, set())
        waiters.add(waiter)
        deadline = time.monotonic() + (self.AUDIT_WAIT_SECONDS if seconds is None else seconds)
        try:
            while True:
                waiter.clear()
                entry = self._match_entry(guild.id, actions, target_id, channel_id, created_before)
                if entry is not None:
                    return entry
                try:
                    await asyncio.wait_for(waiter.wait(), max(0, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    return None
        finally:
            waiters.discard(waiter)

    async def _recount_entries(self, guild, action, target_id, channel_id):
        """Discord somma azioni ravvicinate uguali in una voce esistente, senza avvisare.

        Se una voce simile e' recente si rilegge il conteggio, due volte perche' puo' tardare.
        """
        key = self._count_key(guild.id, action, target_id, channel_id)
        for delay in (0, 0.8):
            await asyncio.sleep(delay)
            async with self._recount_locks.setdefault(guild.id, asyncio.Lock()):
                entry = self._match_entry(guild.id, {action}, target_id, channel_id)
                if entry is not None:
                    return entry
                now = time.monotonic()
                known = dict(self._entry_counts.get(key, {}))
                if all(now - seen > self.RECOUNT_SECONDS for _count, seen in known.values()):
                    return None
                try:
                    async for entry in guild.audit_logs(limit=10, action=action):
                        old = known.get(entry.id)
                        added = _entry_count(entry) - old[0] if old else 0
                        if added > 0:
                            self._store_entry(entry, added)
                except discord.HTTPException:
                    return None
                entry = self._match_entry(guild.id, {action}, target_id, channel_id)
                if entry is not None:
                    return entry
        return None

    @staticmethod
    def _entry_user(entry):
        if entry is None:
            return None
        if entry.user is not None:
            return entry.user
        return discord.Object(id=entry.user_id) if entry.user_id else None

    async def _find_audit_actor(self, guild, action, *, target_id=None, channel_id=None):
        return self._entry_user(
            await self._find_entry(guild, {action}, target_id=target_id, channel_id=channel_id)
        )

    async def _find_entry(self, guild, actions, *, target_id=None, channel_id=None):
        entry = await self._wait_entry(guild, actions, target_id=target_id, channel_id=channel_id)
        if entry is None and self._can_see_actors(guild):
            for action in self.CONSUMABLE.intersection(actions):
                entry = await self._recount_entries(guild, action, target_id, channel_id)
                if entry is not None:
                    break
        return entry

    async def _log_with_actor(
        self, guild, actions, build: Callable[[Optional[discord.AuditLogEntry]], Optional[dict]],
        *, target_id=None, channel_id=None,
    ) -> None:
        """Registra l'evento e, se la voce dello staffer arriva in ritardo, corregge il log."""
        when = discord.utils.utcnow()
        happened = time.time()
        entry = await self._find_entry(guild, actions, target_id=target_id, channel_id=channel_id)
        data = build(entry)
        if data is None:
            return
        record = await self._emit(guild, when=when, **data)
        if entry is not None or record is None or not self._can_see_actors(guild):
            return

        async def late_check():
            # Solo voci create quando e' successo l'evento: una nuova azione dello staffer
            # nello stesso canale non deve essere attribuita a questa.
            late = await self._wait_entry(
                guild, actions, target_id=target_id, channel_id=channel_id,
                seconds=self.AUDIT_LATE_SECONDS,
                created_before=happened - self._audit_offset + 0.5,
            )
            corrected = build(late) if late is not None else None
            if corrected is not None:
                await self._correct_log(record, guild, when=when, **corrected)

        task = asyncio.create_task(late_check())
        self._late_checks.add(task)
        task.add_done_callback(self._late_checks.discard)

    def _actor_line(self, guild, action, staffer_id, user_id) -> str:
        unsure = {"Uscita dal server", "Uscita dalla vocale", "Cambio canale vocale", "Messaggio eliminato"}
        if not staffer_id and action in unsure and not self._can_see_actors(guild):
            return "**Staffer:** non verificabile (manca Visualizza registro attività)"
        return super()._actor_line(guild, action, staffer_id, user_id)

    async def _find_recent_audit_actor(self, guild, actions, *, target_id=None, channel_id=None):
        entry = await self._wait_entry(guild, set(actions), target_id=target_id, channel_id=channel_id)
        return self._entry_user(entry), entry.action if entry is not None else None

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        def build(entry):
            if entry is not None and entry.action is Action.ban:
                # Lo registra gia' on_member_ban.
                return None
            return {
                "action": "Uscita dal server" if entry is None else "Kick dal server",
                "staffer": self._entry_user(entry),
                "user": member,
            }

        await self._log_with_actor(
            member.guild, {Action.ban, Action.kick, Action.member_prune}, build, target_id=member.id
        )

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None:
            return
        cached = payload.cached_message
        if cached is not None and cached.author.bot:
            return
        stored = await self._pop_cached_message(payload.message_id)
        channel = guild.get_channel(payload.channel_id) or guild.get_thread(payload.channel_id)
        channel = channel or discord.Object(id=payload.channel_id)

        author, content, files = None, "", []
        if cached is not None:
            author, content = cached.author, cached.content
            files = [item.filename for item in cached.attachments]
        elif stored is not None:
            author = discord.Object(id=int(stored["author_id"]))
            content = stored["content"]

        def build(entry):
            actor = self._entry_user(entry)
            # Se il messaggio non era in memoria, l'autore lo dice il registro attivita'.
            user = author or (discord.Object(id=entry.target.id) if entry is not None and entry.target else None)
            if actor is not None and self._object_id(actor) != self._object_id(user):
                member = guild.get_member(actor.id)
                is_bot = member is not None and member.bot
                action = "Messaggio eliminato da un bot" if is_bot else "Messaggio eliminato dallo staff"
            elif user is not None and (actor is not None or self._can_see_actors(guild)):
                # Discord non registra chi elimina un proprio messaggio.
                action = "Messaggio eliminato dall'utente"
            else:
                action = "Messaggio eliminato"
            return {
                "action": action,
                "staffer": actor,
                "user": user,
                "channel": channel,
                "details": {
                    "Messaggio ID": payload.message_id,
                    "Contenuto": self._clean_text(content, 450),
                    "Allegati": ", ".join(files),
                },
            }

        await self._log_with_actor(
            guild,
            {Action.message_delete},
            build,
            target_id=self._object_id(author),
            channel_id=payload.channel_id,
        )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        # I messaggi in memoria li gestisce on_message_edit; qui quelli precedenti al riavvio.
        content = payload.data.get("content")
        if payload.cached_message is not None or not payload.data.get("edited_timestamp") or content is None:
            return
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None:
            return
        stored = await self._replace_cached_content(payload.message_id, content)
        if stored is None or (stored["content"] or "") == content:
            return
        await self._emit(
            guild,
            "Messaggio modificato",
            user=discord.Object(id=int(stored["author_id"])),
            channel=discord.Object(id=payload.channel_id),
            details={
                "Messaggio ID": payload.message_id,
                "Prima": self._clean_text(stored["content"], 400),
                "Dopo": self._clean_text(content, 400),
            },
        )

    async def _replace_cached_content(self, message_id, content):
        def replace():
            with self._connect() as db:
                row = db.execute("SELECT * FROM message_cache WHERE message_id = ?", (message_id,)).fetchone()
                db.execute("UPDATE message_cache SET content = ? WHERE message_id = ?", (content, message_id))
                return row

        async with self._db_lock:
            return await asyncio.to_thread(replace)

    async def _log_voice_change(self, member, before, after):
        left = after.channel is None

        def build(entry):
            if left:
                return {
                    "action": "Uscita dalla vocale" if entry is None else "Disconnesso dalla vocale",
                    "staffer": self._entry_user(entry),
                    "user": member,
                    "channel": before.channel,
                }
            return {
                "action": "Cambio canale vocale" if entry is None else "Spostato in un altro canale vocale",
                "staffer": self._entry_user(entry),
                "user": member,
                "channel": after.channel,
                "details": {"Da": before.channel.mention, "A": after.channel.mention},
            }

        await self._log_with_actor(
            member.guild,
            {Action.member_disconnect if left else Action.member_move},
            build,
            channel_id=None if left else after.channel.id,
        )
