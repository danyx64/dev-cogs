import asyncio
import logging
from collections import defaultdict

import discord
from redbot.core import Config, commands
from .admin_check import admin_only

LOG = logging.getLogger("red.quarantena")


class Quarantena(commands.Cog):
    """Quarantena automatica con parole configurabili."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=918423735521, force_registration=True)
        self.config.register_guild(enabled=False, words=[], role_id=0, counter=0, isolated=[])
        self._locks = defaultdict(asyncio.Lock)
        self._sweeping = set()

    @staticmethod
    def matches(text, words):
        text = (text or "").casefold()
        return any(w.casefold() in text for w in words if w.strip())

    def name_matches(self, member, words):
        return any(self.matches(s, words) for s in (member.nick, member.name, member.global_name))

    async def isolate(self, member, reason):
        guild = member.guild
        if member.bot or member == guild.owner or member.guild_permissions.administrator:
            return
        async with self._locks[guild.id]:
            cfg = self.config.guild(guild)
            data = await cfg.all()
            if not data["enabled"]:
                return
            role = guild.get_role(data["role_id"])
            me = guild.me
            if not role or not me or not me.guild_permissions.manage_roles:
                LOG.warning("Quarantena: ruolo o permessi mancanti in %s", guild.id)
                return
            if role >= me.top_role or member.top_role >= me.top_role:
                return
            number = data["counter"] + 1
            await cfg.counter.set(number)
            if me.guild_permissions.manage_nicknames:
                try:
                    await member.edit(nick=f"User{number}", reason=reason)
                except (discord.Forbidden, discord.HTTPException):
                    LOG.exception("Rinomina fallita per %s", member.id)
            # discord.py Member.edit does not accept a roles argument.
            # Use add_roles/remove_roles, and retry even for previously isolated users.
            removable = [
                existing for existing in member.roles
                if existing != guild.default_role
                and existing != role
                and not existing.managed
                and existing < me.top_role
            ]
            try:
                if role not in member.roles:
                    await member.add_roles(role, reason=reason)
                if removable:
                    await member.remove_roles(*removable, reason=reason)
            except (discord.Forbidden, discord.HTTPException):
                LOG.exception("Aggiornamento ruoli fallito per %s", member.id)
                return
            retained = [
                existing for existing in member.roles
                if existing != guild.default_role and existing != role
                and (existing.managed or existing >= me.top_role)
            ]
            if retained:
                LOG.warning("Ruoli non rimovibili per %s: %s", member.id, [r.id for r in retained])
            async with cfg.isolated() as isolated:
                if member.id not in isolated:
                    isolated.append(member.id)
        await self.delete_history(member)

    async def delete_history(self, member):
        guild = member.guild
        key = (guild.id, member.id)
        if key in self._sweeping:
            return  # Una pulizia completa e' gia' in corso per questo membro.
        self._sweeping.add(key)
        try:
            for channel in [*guild.text_channels, *guild.threads]:
                perms = channel.permissions_for(guild.me)
                if not (perms.view_channel and perms.read_message_history and perms.manage_messages):
                    continue
                try:
                    # purge elimina i messaggi recenti a blocchi di 100 invece che uno alla volta.
                    await channel.purge(
                        limit=None,
                        check=lambda msg: msg.author.id == member.id,
                        reason="Quarantena",
                    )
                except (discord.Forbidden, discord.HTTPException):
                    LOG.warning("Pulizia non completata in %s", channel.id)
        finally:
            self._sweeping.discard(key)

    async def check_message(self, message):
        if not message.guild or not isinstance(message.author, discord.Member) or message.author.bot:
            return  # Altrimenti il bot eliminerebbe le proprie risposte, come la lista delle parole.
        data = await self.config.guild(message.guild).all()
        if data["enabled"] and self.matches(message.content, data["words"]):
            # Delete the violating message immediately, even if the user
            # was previously quarantined or the history sweep cannot run.
            try:
                await message.delete()
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException):
                LOG.warning("Cannot delete violating message %s", message.id)
            await self.isolate(message.author, "Parola vietata nel messaggio")

    @commands.Cog.listener()
    async def on_message(self, message):
        await self.check_message(message)

    @commands.Cog.listener()
    async def on_message_edit(self, before, after):
        if before.content != after.content:
            await self.check_message(after)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        if not payload.guild_id or "content" not in payload.data:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return
        data = await self.config.guild(guild).all()
        if not data["enabled"] or not self.matches(payload.data.get("content"), data["words"]):
            return
        channel = guild.get_channel(payload.channel_id) or self.bot.get_channel(payload.channel_id)
        if not channel:
            return
        try:
            msg = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
            return
        await self.check_message(msg)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        data = await self.config.guild(member.guild).all()
        if data["enabled"] and self.name_matches(member, data["words"]):
            await self.isolate(member, "Nome vietato all'ingresso")

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if (before.nick, before.name, before.global_name) == (after.nick, after.name, after.global_name):
            return
        data = await self.config.guild(after.guild).all()
        if not data["enabled"]:
            return
        # Chi e' gia' isolato ha un nickname assegnato da noi: se si ricontrollasse anche lo
        # username, ogni rinomina farebbe ripartire la quarantena all'infinito.
        if any(role.id == data["role_id"] for role in after.roles):
            found = after.nick is not None and self.matches(after.nick, data["words"])
        else:
            found = self.name_matches(after, data["words"])
        if found:
            await self.isolate(after, "Nome o nickname vietato")

    @commands.group(name="quarantena", invoke_without_command=True)
    @commands.guild_only()
    @admin_only()
    async def quarantena(self, ctx):
        embed = discord.Embed(title="Quarantena | Comandi",
            description="Gestione della quarantena: comandi amministrativi.", colour=discord.Colour.orange())
        embed.add_field(name="Utenti", value=(
            ".quarantena isola @utente - mette subito un membro in quarantena\n"
            ".quarantena libera @utente - rimuove ruolo e ID dalla lista"), inline=False)
        embed.add_field(name="Parole", value=(
            ".quarantena aggiungi <frase> / .quarantena rimuovi <frase>\n"
            ".quarantena lista"), inline=False)
        embed.add_field(name="Impostazioni", value=(
            ".quarantena ruolo <ID>\n.quarantena attiva / .quarantena disattiva\n"
            ".quarantena stato"), inline=False)
        embed.add_field(name="Canali", value=(
            ".quarantena blocca <ID ruolo> <ID canale>\n"
            ".quarantena sblocca <ID ruolo> <ID canale>\n"
            ".quarantena consenti <ID ruolo> <ID canale>"), inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @quarantena.command(name="isola", aliases=["isolate"])
    async def manual_isolate(self, ctx, member: discord.Member):
        """Applica subito la quarantena a un membro."""
        if not await self.config.guild(ctx.guild).enabled():
            return await ctx.send("Attiva prima con .quarantena attiva.")
        if member.bot or member.id == ctx.guild.owner_id or member.guild_permissions.administrator:
            return await ctx.send("Bot, proprietario e amministratori sono esclusi.")
        role = ctx.guild.get_role(await self.config.guild(ctx.guild).role_id())
        me = ctx.guild.me
        if (me is None or role is None or role.is_default() or role.managed
                or not me.guild_permissions.manage_roles or role >= me.top_role
                or member.top_role >= me.top_role):
            return await ctx.send("Ruolo o gerarchia non validi: controlla Gestire ruoli.")
        await self.isolate(member, f"Quarantena manuale da {ctx.author.id}")
        saved = await self.config.guild(ctx.guild).isolated()
        try:
            fresh = await ctx.guild.fetch_member(member.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            fresh = None
        if member.id not in saved or fresh is None or role not in fresh.roles:
            problems = []
            if member.id not in saved:
                problems.append("ID non registrato")
            if fresh is None:
                problems.append("lettura membro Discord fallita")
            elif role not in fresh.roles:
                problems.append("ruolo quarantena assente sul membro")
            return await ctx.send("Quarantena non completata: " + ", ".join(problems) + ". Verifica gerarchia e log.")
        await ctx.send(f"Utente {member.id} messo in quarantena. ID registrato.")

    @quarantena.command(name="libera", aliases=["release", "deisola"])
    async def manual_release(self, ctx, member: discord.Member):
        """Rimuove il ruolo quarantena e dimentica la relativa voce."""
        cfg = self.config.guild(ctx.guild)
        role = ctx.guild.get_role(await cfg.role_id())
        me = ctx.guild.me
        if role and role in member.roles:
            if me is None or not me.guild_permissions.manage_roles or role.managed or role >= me.top_role:
                return await ctx.send("Gerarchia o permessi insufficienti per togliere il ruolo.")
            try:
                await member.remove_roles(role, reason=f"Fine quarantena manuale da {ctx.author.id}")
            except (discord.Forbidden, discord.HTTPException):
                return await ctx.send("Discord ha rifiutato la rimozione del ruolo: ID conservato.")
        async with cfg.isolated() as ids:
            if member.id in ids:
                ids.remove(member.id)
        await ctx.send(
            f"Quarantena rimossa da {member.id}. I ruoli precedenti non vengono ripristinati. "
            "Se nome/nickname contiene parole vietate, potrebbe essere isolato nuovamente."
        )
    @quarantena.command(name="ruolo")
    async def role(self, ctx, role_id: int):
        role = ctx.guild.get_role(role_id)
        if not role:
            return await ctx.send("Ruolo non trovato.")
        await self.config.guild(ctx.guild).role_id.set(role_id)
        await ctx.send(f"Ruolo impostato: {role.mention}")

    @quarantena.command(name="aggiungi")
    async def add(self, ctx, *, word: str):
        word = word.strip()
        if not 1 <= len(word) <= 100:
            return await ctx.send("La parola o frase deve contenere 1-100 caratteri.")
        async with self.config.guild(ctx.guild).words() as words:
            if any(w.casefold() == word.casefold() for w in words):
                return await ctx.send("Parola gia presente.")
            words.append(word)
        await ctx.send("Parola aggiunta.")

    @quarantena.command(name="rimuovi")
    async def remove(self, ctx, *, word: str):
        async with self.config.guild(ctx.guild).words() as words:
            found = next((w for w in words if w.casefold() == word.strip().casefold()), None)
            if found is None:
                return await ctx.send("Parola assente dalla lista.")
            words.remove(found)
        await ctx.send("Parola rimossa.")

    @quarantena.command(name="lista")
    async def list_words(self, ctx):
        words = await self.config.guild(ctx.guild).words()
        listing = ", ".join(discord.utils.escape_markdown(w) for w in words)[:1750] if words else "(vuota)"
        await ctx.send("Parole vietate: " + listing)

    @quarantena.command(name="attiva")
    async def enable(self, ctx):
        if not await self.config.guild(ctx.guild).role_id():
            return await ctx.send("Imposta prima il ruolo con quarantena ruolo <ID>.")
        await self.config.guild(ctx.guild).enabled.set(True)
        await ctx.send("Quarantena attiva.")

    @quarantena.command(name="disattiva")
    async def disable(self, ctx):
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("Quarantena disattivata.")

    @quarantena.command(name="blocca")
    async def block_channel(self, ctx, role_id: int, channel_id: int):
        guild = ctx.guild
        role = guild.get_role(role_id)
        channel = guild.get_channel(channel_id)
        if not role or role.is_default():
            return await ctx.send("Ruolo non valido (non usare @everyone).")
        if not channel:
            return await ctx.send("Canale o categoria non trovato.")
        me = guild.me
        if not me or not me.guild_permissions.manage_roles or role >= me.top_role:
            return await ctx.send("Il bot non ha permessi o gerarchia sufficienti.")
        if not channel.permissions_for(me).manage_roles:
            return await ctx.send("Il bot non puo modificare questo canale.")
        overwrite = channel.overwrites_for(role)
        for name, enabled in discord.Permissions.all_channel():
            if enabled:
                setattr(overwrite, name, False)
        try:
            await channel.set_permissions(role, overwrite=overwrite, reason=f"Quarantena: {ctx.author.id}")
        except (discord.Forbidden, discord.HTTPException):
            return await ctx.send("Non riesco a impostare i permessi.")
        await ctx.send(f"Permessi di {role.mention} negati su {channel.name}. Altri ruoli possono consentire l'accesso.")

    @quarantena.command(name="sblocca")
    async def unblock_channel(self, ctx, role_id: int, channel_id: int):
        """Remove the channel-specific denies set for a role."""
        role = ctx.guild.get_role(role_id)
        channel = ctx.guild.get_channel(channel_id)
        if role is None or role.is_default() or channel is None:
            return await ctx.send("ID ruolo o canale non valido.")
        me = ctx.guild.me
        if not me or not channel.permissions_for(me).manage_roles:
            return await ctx.send("Il bot non ha Gestisci ruoli su questo canale.")
        overwrite = channel.overwrites_for(role)
        for name, _ in discord.Permissions.all_channel():
            setattr(overwrite, name, None)
        try:
            await channel.set_permissions(
                role, overwrite=overwrite, reason=f"Quarantena sblocca: {ctx.author.id}"
            )
        except (discord.Forbidden, discord.HTTPException):
            return await ctx.send("Non riesco a ripristinare i permessi: verifica i permessi del bot.")
        await ctx.send(
            f"Permessi espliciti di {role.mention} azzerati su {channel.name}. "
            "Ora eredita quelli da @everyone e dagli altri ruoli."
        )

    @quarantena.command(name="consenti")
    async def allow_channel(self, ctx, role_id: int, channel_id: int):
        """Allow standard access and chat for a role on one channel."""
        role = ctx.guild.get_role(role_id)
        channel = ctx.guild.get_channel(channel_id)
        if role is None or role.is_default() or channel is None:
            return await ctx.send("ID ruolo o canale non valido.")
        me = ctx.guild.me
        if not me or not channel.permissions_for(me).manage_roles:
            return await ctx.send("Il bot non ha Gestisci ruoli su questo canale.")
        overwrite = channel.overwrites_for(role)
        for name, _ in discord.Permissions.all_channel():
            setattr(overwrite, name, None)
        overwrite.view_channel = True
        if isinstance(channel, (discord.TextChannel, discord.CategoryChannel)):
            overwrite.send_messages = True
            overwrite.read_message_history = True
        if isinstance(channel, discord.VoiceChannel):
            overwrite.connect = True
            overwrite.speak = True
        try:
            await channel.set_permissions(
                role, overwrite=overwrite, reason=f"Quarantena consenti: {ctx.author.id}"
            )
        except (discord.Forbidden, discord.HTTPException):
            return await ctx.send("Non riesco a concedere accesso: verifica i permessi del bot.")
        await ctx.send(f"Accesso standard consentito a {role.mention} su {channel.name}.")

    @quarantena.command(name="stato")
    async def status(self, ctx):
        data = await self.config.guild(ctx.guild).all()
        await ctx.send(f"Attiva: {data['enabled']} | Ruolo: {data['role_id']} | Parole: {len(data['words'])} | Prossimo nick: User{data['counter']+1} | Isolati: {len(data['isolated'])}")
