import asyncio
import logging
import re
from typing import Dict, Optional, Set, Tuple

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.views import ConfirmView
from .admin_check import admin_only, is_admin_or_owner


log = logging.getLogger("red.danyx64.membercounter")

# Attese tra un tentativo e l'altro quando Discord o la rete non rispondono; un nuovo
# ingresso o uscita fa riprovare subito. I limiti di velocita' (429) li gestisce discord.py,
# che riprova nell'istante esatto indicato da Discord.
RETRY_DELAYS = (1, 5, 10, 20, 60, 300)
CounterKey = Tuple[int, str]


COUNTER_DEFAULTS = {
    "total": {
        "enabled": False,
        "channel_id": None,
        "channel_type": "voice",
        "template": "👥 Totale: {count}",
        "last_count": None,
        "last_name": None,
    },
    "members": {
        "enabled": False,
        "channel_id": None,
        "channel_type": "voice",
        "template": "🧑 Membri: {count}",
        "last_count": None,
        "last_name": None,
    },
    "bots": {
        "enabled": False,
        "channel_id": None,
        "channel_type": "voice",
        "template": "🤖 Bot: {count}",
        "last_count": None,
        "last_name": None,
    },
}

COUNTER_LABELS = {
    "total": "Totale",
    "members": "Membri",
    "bots": "Bot",
}


class CounterView(discord.ui.View):
    def __init__(self, cog: "MemberCounter", guild: discord.Guild, author_id: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.guild = guild
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Questo pannello non e' tuo.", ephemeral=True)
            return False
        if not await is_admin_or_owner(self.cog.bot, interaction.user):
            await interaction.response.send_message("Serve il permesso Amministratore.", ephemeral=True)
            return False
        return True

    async def _toggle(self, interaction: discord.Interaction, counter_type: str):
        await interaction.response.defer(ephemeral=True)
        enabled = await self.cog.toggle_counter(self.guild, counter_type)
        self.cog.refresh_all(self.guild)
        await interaction.followup.send(
            f"{COUNTER_LABELS[counter_type]}: **{'attivo' if enabled else 'disattivato'}**.",
            ephemeral=True,
        )

    @discord.ui.button(label="Totale", style=discord.ButtonStyle.primary, emoji="👥")
    async def total(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "total")

    @discord.ui.button(label="Membri", style=discord.ButtonStyle.primary, emoji="🧑")
    async def members(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "members")

    @discord.ui.button(label="Bot", style=discord.ButtonStyle.primary, emoji="🤖")
    async def bots(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "bots")

    @discord.ui.button(label="Aggiorna ora", style=discord.ButtonStyle.secondary, emoji="🔄", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        self.cog.refresh_all(self.guild)
        await interaction.followup.send("Aggiornamento avviato.", ephemeral=True)


class MemberCounter(commands.Cog):
    """Crea e mantiene canali contatore per membri, utenti e bot."""

    __author__ = "danyx64"
    __version__ = "1.1.0"

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=731946205884114322, force_registration=True)
        self.config.register_guild(
            category_id=None,
            counters=COUNTER_DEFAULTS,
        )
        self._locks: Dict[int, asyncio.Lock] = {}
        self._wake: Dict[CounterKey, asyncio.Event] = {}
        self._workers: Dict[CounterKey, asyncio.Task] = {}
        # Nomi scritti da noi: Discord li conferma con un attimo di ritardo.
        self._sent_names: Dict[CounterKey, Set[str]] = {}
        self._background_task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self._background_task = asyncio.create_task(self._periodic_refresh())

    def cog_unload(self):
        if self._background_task:
            self._background_task.cancel()
        for worker in self._workers.values():
            worker.cancel()

    def _lock_for(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    async def _periodic_refresh(self):
        await self.bot.wait_until_red_ready()
        while True:
            for guild in list(self.bot.guilds):
                self.refresh_all(guild)
            await asyncio.sleep(300)

    @staticmethod
    def _counts(guild: discord.Guild) -> Dict[str, int]:
        bots = sum(1 for member in guild.members if member.bot)
        total = guild.member_count if guild.member_count is not None else len(guild.members)
        return {"total": total, "members": max(0, total - bots), "bots": bots}

    @staticmethod
    def _derive_template(current_name: str, previous_count: Optional[int]) -> Optional[str]:
        if previous_count is not None:
            pattern = re.compile(rf"(?<!\d){re.escape(str(previous_count))}(?!\d)")
            matches = list(pattern.finditer(current_name))
            if matches:
                match = matches[-1]
                return current_name[:match.start()] + "{count}" + current_name[match.end():]

        matches = list(re.finditer(r"\d+", current_name))
        if matches:
            match = matches[-1]
            return current_name[:match.start()] + "{count}" + current_name[match.end():]
        return None

    async def _get_category(self, guild: discord.Guild) -> Optional[discord.CategoryChannel]:
        category_id = await self.config.guild(guild).category_id()
        if category_id:
            category = guild.get_channel(category_id)
            if isinstance(category, discord.CategoryChannel):
                return category
        return None

    async def _ensure_category(self, guild: discord.Guild) -> discord.CategoryChannel:
        category = await self._get_category(guild)
        if category:
            return category
        category = await guild.create_category("📊 Server Stats", reason="MemberCounter setup")
        await self.config.guild(guild).category_id.set(category.id)
        return category

    async def _create_counter_channel(self, guild: discord.Guild, counter_type: str, name: str, channel_type: str):
        async with self._lock_for(guild.id):
            category = await self._ensure_category(guild)
        everyone = guild.default_role

        if channel_type == "text":
            overwrites = {
                everyone: discord.PermissionOverwrite(view_channel=True, send_messages=False, add_reactions=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
            }
            return await guild.create_text_channel(
                name=name,
                category=category,
                overwrites=overwrites,
                reason=f"MemberCounter {counter_type}",
            )

        overwrites = {
            everyone: discord.PermissionOverwrite(view_channel=True, connect=False, speak=False, stream=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True),
        }
        return await guild.create_voice_channel(
            name=name,
            category=category,
            overwrites=overwrites,
            reason=f"MemberCounter {counter_type}",
        )

    async def _delete_counter_channel(self, guild: discord.Guild, counter_type: str):
        async with self.config.guild(guild).counters() as counters:
            data = counters[counter_type]
            channel = guild.get_channel(data.get("channel_id") or 0)
            data.update(channel_id=None, last_count=None, last_name=None)
        if channel:
            try:
                await channel.delete(reason=f"MemberCounter {counter_type} disabilitato")
            except discord.HTTPException:
                pass

    async def toggle_counter(self, guild: discord.Guild, counter_type: str) -> bool:
        async with self.config.guild(guild).counters() as counters:
            data = counters[counter_type]
            new_state = not data.get("enabled", False)
            data["enabled"] = new_state
        if not new_state:
            await self._delete_counter_channel(guild, counter_type)
        return new_state

    def refresh_all(self, guild: discord.Guild) -> None:
        """Chiede l'aggiornamento e torna subito: ogni contatore ha il suo worker,
        cosi' un canale limitato da Discord non blocca gli altri."""
        for counter_type in COUNTER_DEFAULTS:
            key = (guild.id, counter_type)
            wake = self._wake.setdefault(key, asyncio.Event())
            wake.set()
            worker = self._workers.get(key)
            if worker is None or worker.done():
                self._workers[key] = asyncio.create_task(self._run_counter(guild.id, counter_type, wake))

    async def _run_counter(self, guild_id: int, counter_type: str, wake: asyncio.Event) -> None:
        failures = 0
        while True:
            wake.clear()
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return
            try:
                await self._update_counter(guild, counter_type)
            except discord.Forbidden:
                log.warning("Permessi mancanti per il contatore %s in %s", counter_type, guild_id)
                return
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                delay = RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)]
                failures += 1
                log.info("Contatore %s in %s: riprovo tra %ss (%s)", counter_type, guild_id, delay, exc)
                try:
                    await asyncio.wait_for(wake.wait(), delay)
                except asyncio.TimeoutError:
                    pass
                continue
            except Exception:
                log.exception("Errore nel contatore %s in %s", counter_type, guild_id)
                return
            failures = 0
            if not wake.is_set():
                return

    async def _update_counter(self, guild: discord.Guild, counter_type: str) -> None:
        # Durante un'interruzione di Discord i canali mancano dalla cache: non ricrearli.
        if guild.unavailable or guild.me is None or not guild.me.guild_permissions.manage_channels:
            return
        counters = await self.config.guild(guild).counters()
        data = counters[counter_type]
        if not data.get("enabled", False):
            return
        if not guild.chunked and self.bot.intents.members:
            await guild.chunk()  # Senza l'elenco completo i bot sarebbero contati male.

        key = (guild.id, counter_type)
        sent = self._sent_names.setdefault(key, set())
        count = self._counts(guild)[counter_type]
        channel_id = data.get("channel_id")
        channel = guild.get_channel(channel_id or 0)
        template = data.get("template") or COUNTER_DEFAULTS[counter_type]["template"]
        new_template = None
        current = None

        if channel is not None:
            last_name = data.get("last_name")
            current = last_name if last_name and channel.name in sent else channel.name
            if last_name and current != last_name:
                # Rinominato a mano: il nuovo nome diventa il modello.
                new_template = self._derive_template(channel.name, data.get("last_count"))
                template = new_template or template

        if "{count}" not in template:
            template = new_template = template.rstrip() + " {count}"
        desired = template.replace("{count}", str(count))[:100]

        if channel is None:
            channel = await self._create_counter_channel(
                guild, counter_type, desired, data.get("channel_type", "voice")
            )
            actual = channel.name
        elif current != desired:
            previous = channel.name
            sent.add(desired)
            edited = await channel.edit(name=desired, reason=f"MemberCounter update {counter_type}")
            actual = edited.name if edited is not None else desired
            sent.update((previous, actual))
        else:
            actual = current

        if actual != desired:
            # Nei canali testuali Discord riscrive il nome (minuscole, trattini).
            new_template = self._derive_template(actual, count) or new_template

        async with self.config.guild(guild).counters() as counters:
            stored = counters[counter_type]
            keep = stored.get("enabled", False) and stored.get("channel_id") == channel_id
            if keep:
                stored.update(channel_id=channel.id, last_count=count, last_name=actual)
                if new_template:
                    stored["template"] = new_template
        if not keep and channel.id != channel_id:
            # Disattivato mentre lo stavamo creando.
            await channel.delete(reason="MemberCounter disabilitato")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        self.refresh_all(member.guild)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        # Arriva anche per chi non era nella cache, a differenza di on_member_remove.
        guild = self.bot.get_guild(payload.guild_id)
        if guild is not None:
            self.refresh_all(guild)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        if before.name == after.name:
            return
        counters = await self.config.guild(after.guild).counters()
        for counter_type, data in counters.items():
            if data.get("channel_id") != after.id:
                continue
            sent = self._sent_names.setdefault((after.guild.id, counter_type), set())
            if after.name in sent:
                sent.intersection_update({after.name})
            else:
                self.refresh_all(after.guild)

    @commands.group(name="counter", aliases=["membercounter", "statscounter"], invoke_without_command=True)
    @commands.guild_only()
    async def counter(self, ctx: commands.Context):
        """Gestisce i canali contatore del server."""
        await ctx.send_help(ctx.command)

    @counter.command(name="menu")
    @admin_only()
    async def counter_menu(self, ctx: commands.Context):
        """Apre il menu con pulsanti per attivare o disattivare i contatori."""
        counters = await self.config.guild(ctx.guild).counters()
        description = []
        for key in ("total", "members", "bots"):
            data = counters[key]
            description.append(
                f"{'✅' if data.get('enabled') else '❌'} **{COUNTER_LABELS[key]}** — "
                f"`{data.get('template')}` — `{data.get('channel_type', 'voice')}`"
            )
        embed = discord.Embed(
            title="📊 MemberCounter",
            description="\n".join(description),
            colour=discord.Colour.blurple(),
        )
        embed.set_footer(text="I vocali sono visibili ma bloccati per @everyone.")
        await ctx.send(embed=embed, view=CounterView(self, ctx.guild, ctx.author.id))

    @counter.command(name="setup")
    @admin_only()
    async def counter_setup(self, ctx: commands.Context):
        """Crea la categoria dei contatori e apre il menu di configurazione."""
        await self._ensure_category(ctx.guild)
        await ctx.invoke(self.counter_menu)

    @counter.command(name="enable")
    @admin_only()
    async def counter_enable(self, ctx: commands.Context, counter_type: str):
        """Attiva un contatore: total, members oppure bots."""
        counter_type = counter_type.lower()
        if counter_type not in COUNTER_DEFAULTS:
            return await ctx.send("Tipo valido: `total`, `members`, `bots`.")
        async with self.config.guild(ctx.guild).counters() as counters:
            counters[counter_type]["enabled"] = True
        self.refresh_all(ctx.guild)
        await ctx.send(f"Contatore **{COUNTER_LABELS[counter_type]}** attivato.")

    @counter.command(name="disable")
    @admin_only()
    async def counter_disable(self, ctx: commands.Context, counter_type: str):
        """Disattiva un contatore e rimuove il relativo canale."""
        counter_type = counter_type.lower()
        if counter_type not in COUNTER_DEFAULTS:
            return await ctx.send("Tipo valido: `total`, `members`, `bots`.")
        async with self.config.guild(ctx.guild).counters() as counters:
            counters[counter_type]["enabled"] = False
        await self._delete_counter_channel(ctx.guild, counter_type)
        await ctx.send(f"Contatore **{COUNTER_LABELS[counter_type]}** disattivato.")

    @counter.command(name="name")
    @admin_only()
    async def counter_name(self, ctx: commands.Context, counter_type: str, *, template: str):
        """Imposta il nome di un contatore. Usa {count} dove deve comparire il numero."""
        counter_type = counter_type.lower()
        if counter_type not in COUNTER_DEFAULTS:
            return await ctx.send("Tipo valido: `total`, `members`, `bots`.")
        template = template.strip()
        if not template:
            return await ctx.send("Inserisci un nome.")
        if "{count}" not in template:
            template += " {count}"
        async with self.config.guild(ctx.guild).counters() as counters:
            counters[counter_type]["template"] = template[:100]
        self.refresh_all(ctx.guild)
        await ctx.send(f"Nome **{COUNTER_LABELS[counter_type]}** impostato su `{template[:100]}`.")

    @counter.command(name="type")
    @admin_only()
    async def counter_type(self, ctx: commands.Context, counter_type: str, channel_type: str):
        """Imposta il tipo di canale del contatore: voice oppure text."""
        counter_type = counter_type.lower()
        channel_type = channel_type.lower()
        if counter_type not in COUNTER_DEFAULTS:
            return await ctx.send("Tipo contatore valido: `total`, `members`, `bots`.")
        if channel_type not in {"voice", "text"}:
            return await ctx.send("Tipo canale valido: `voice` oppure `text`.")

        async with self.config.guild(ctx.guild).counters() as counters:
            data = counters[counter_type]
            old_channel = ctx.guild.get_channel(data.get("channel_id") or 0)
            data.update(channel_type=channel_type, channel_id=None, last_name=None, last_count=None)

        if old_channel:
            try:
                await old_channel.delete(reason="MemberCounter cambio tipo canale")
            except discord.HTTPException:
                pass

        self.refresh_all(ctx.guild)
        await ctx.send(f"**{COUNTER_LABELS[counter_type]}** ora usa un canale `{channel_type}`.")

    @counter.command(name="category")
    @admin_only()
    async def counter_category(self, ctx: commands.Context, category: discord.CategoryChannel):
        """Imposta la categoria dove devono stare i canali contatore."""
        await self.config.guild(ctx.guild).category_id.set(category.id)
        counters = await self.config.guild(ctx.guild).counters()
        for data in counters.values():
            channel = ctx.guild.get_channel(data.get("channel_id") or 0)
            if channel and channel.category_id != category.id:
                try:
                    await channel.edit(category=category, reason="MemberCounter cambio categoria")
                except discord.HTTPException:
                    pass
        await ctx.send(f"Categoria impostata su **{category.name}**.")

    @counter.command(name="update")
    @admin_only()
    async def counter_update(self, ctx: commands.Context):
        """Forza subito l'aggiornamento di tutti i contatori."""
        self.refresh_all(ctx.guild)
        await ctx.send("Aggiornamento avviato.")

    @counter.command(name="status")
    async def counter_status(self, ctx: commands.Context):
        """Mostra configurazione e stato dei contatori del server."""
        counters = await self.config.guild(ctx.guild).counters()
        lines = []
        for key in ("total", "members", "bots"):
            data = counters[key]
            channel = ctx.guild.get_channel(data.get("channel_id") or 0)
            lines.append(
                f"{'✅' if data.get('enabled') else '❌'} **{COUNTER_LABELS[key]}**\n"
                f"Canale: {channel.mention if channel else '`non creato`'}\n"
                f"Tipo: `{data.get('channel_type', 'voice')}`\n"
                f"Nome: `{data.get('template')}`"
            )
        await ctx.send("\n\n".join(lines))

    @counter.command(name="reset")
    @admin_only()
    async def counter_reset(self, ctx: commands.Context):
        """Elimina tutti i canali contatore e ripristina la configurazione iniziale."""
        view = ConfirmView(ctx.author, timeout=30)
        message = await ctx.send("Vuoi eliminare tutti i contatori e resettare la configurazione?", view=view)
        await view.wait()
        if not view.result:
            return await message.edit(content="Reset annullato.", view=None)

        counters = await self.config.guild(ctx.guild).counters()
        # Prima la config: altrimenti i contatori ricreano i canali appena eliminati.
        await self.config.guild(ctx.guild).clear()
        for data in counters.values():
            channel = ctx.guild.get_channel(data.get("channel_id") or 0)
            if channel:
                try:
                    await channel.delete(reason="MemberCounter reset")
                except discord.HTTPException:
                    pass
        await message.edit(content="MemberCounter resettato.", view=None)
