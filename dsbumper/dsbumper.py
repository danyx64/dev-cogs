import asyncio
import logging
import random
import time
from datetime import datetime
from typing import List, Optional

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

log = logging.getLogger("red.dsbumper")

API = "https://discord.com/api/v9"
DISBOARD_APP_ID = "302050872383242240"
DISBOARD_BUMP_ID = "947088344167366698"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DISCORD_EPOCH = 1420070400000


def _mask(token: Optional[str]) -> str:
    if not token:
        return "non impostato"
    return f"{token[:6]}…{token[-4:]}" if len(token) > 12 else "••••"


def _nonce() -> str:
    return str((int(time.time() * 1000) - DISCORD_EPOCH) << 22)


class BumpError(Exception):
    pass


# --------------------------------------------------------------------- UI ---


class SetupModal(discord.ui.Modal, title="Configura DS Bumper"):
    def __init__(self, cog: "DSBumper", current: dict):
        super().__init__(timeout=300)
        self.cog = cog
        self.token = discord.ui.TextInput(
            label="Token account utente",
            placeholder="Lascia vuoto per tenere quello salvato",
            required=False,
            max_length=200,
        )
        self.channels = discord.ui.TextInput(
            label="ID canali (separati da virgola)",
            default=", ".join(current["channels"]) or None,
            placeholder="1234567890, 9876543210",
            max_length=400,
        )
        self.command_id = discord.ui.TextInput(
            label="ID del comando (o nome, es. bump)",
            default=current["command_id"] or DISBOARD_BUMP_ID,
            max_length=25,
        )
        self.interval = discord.ui.TextInput(
            label="Ogni quanti minuti",
            default=str(current["interval"]),
            max_length=5,
        )
        self.attempts = discord.ui.TextInput(
            label="Tentativi: minuti prima, minuti dopo",
            default=f"{current['before']}, {current['after']}",
            placeholder="2, 2",
            max_length=7,
        )
        for item in (self.token, self.channels, self.command_id, self.interval, self.attempts):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if not await self.cog.bot.is_owner(interaction.user):
            return await interaction.response.send_message("Solo l'owner del bot.", ephemeral=True)

        channels = [c.strip() for c in str(self.channels.value).replace(" ", ",").split(",") if c.strip()]
        cmd_id = str(self.command_id.value).strip()
        try:
            interval = int(str(self.interval.value).strip())
        except ValueError:
            interval = 0
        if not channels or not all(c.isdigit() for c in channels):
            return await interaction.response.send_message("ID canali non validi.", ephemeral=True)
        if not cmd_id:
            return await interaction.response.send_message("ID comando mancante.", ephemeral=True)
        if interval < 1:
            return await interaction.response.send_message("L'intervallo deve essere almeno 1 minuto.", ephemeral=True)
        try:
            before, after = (int(x) for x in str(self.attempts.value).replace(",", " ").split())
        except ValueError:
            return await interaction.response.send_message(
                "Tentativi: scrivi due numeri, minuti prima e minuti dopo (es. `2, 2`).", ephemeral=True
            )
        if before < 0 or after < 0 or before + after >= interval:
            return await interaction.response.send_message(
                "Tentativi non validi: prima + dopo deve restare sotto l'intervallo.", ephemeral=True
            )

        conf = self.cog.config
        new_token = str(self.token.value).strip().strip('"')
        if new_token:
            await conf.token.set(new_token)
        await conf.channels.set(channels)
        await conf.command_id.set(cmd_id)
        await conf.interval.set(interval)
        await conf.before.set(before)
        await conf.after.set(after)
        self.cog.restart_loop()

        await interaction.response.send_message(
            f"Salvato. Token: `{_mask(await conf.token())}` · canali: {len(channels)} · "
            f"comando: `{cmd_id}` · ogni {interval} min, tentativi da −{before} a +{after} min.",
            ephemeral=True,
        )


class PanelView(discord.ui.View):
    def __init__(self, cog: "DSBumper"):
        super().__init__(timeout=600)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await self.cog.bot.is_owner(interaction.user):
            return True
        await interaction.response.send_message("Solo l'owner del bot può usare questo pannello.", ephemeral=True)
        return False

    @discord.ui.button(label="Configura", style=discord.ButtonStyle.primary)
    async def setup_btn(self, interaction: discord.Interaction, _):
        current = await self.cog.config.all()
        await interaction.response.send_modal(SetupModal(self.cog, current))

    @discord.ui.button(label="Mostra token", style=discord.ButtonStyle.secondary)
    async def token_btn(self, interaction: discord.Interaction, _):
        token = await self.cog.config.token()
        msg = f"||{token}||" if token else "Nessun token salvato."
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="Avvia", style=discord.ButtonStyle.success)
    async def start_btn(self, interaction: discord.Interaction, _):
        await self.cog.config.enabled.set(True)
        self.cog.restart_loop()
        await interaction.response.send_message("Bumper avviato.", ephemeral=True)

    @discord.ui.button(label="Ferma", style=discord.ButtonStyle.danger)
    async def stop_btn(self, interaction: discord.Interaction, _):
        await self.cog.config.enabled.set(False)
        self.cog.stop_loop()
        await interaction.response.send_message("Bumper fermato.", ephemeral=True)

    @discord.ui.button(label="Bump ora", style=discord.ButtonStyle.secondary)
    async def now_btn(self, interaction: discord.Interaction, _):
        await interaction.response.defer(ephemeral=True, thinking=True)
        report = await self.cog.bump_all()
        await interaction.followup.send(report, ephemeral=True)


# -------------------------------------------------------------------- COG ---


class DSBumper(commands.Cog):
    """Port di DS Bumper: invia un comando slash (es. /bump di Disboard) da un account utente a intervalli regolari."""

    __author__ = "danyx64"
    __version__ = "1.1.0"

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=736201948573620194, force_registration=True)
        self.config.register_global(
            enabled=False,
            token=None,
            channels=[],
            command_id=DISBOARD_BUMP_ID,
            interval=30,
            before=2,
            after=2,
            last_run=None,
            last_report=None,
        )
        self._session: Optional[aiohttp.ClientSession] = None
        self._task: Optional[asyncio.Task] = None
        self._first_pending = True

    async def red_delete_data_for_user(self, **kwargs):
        return

    async def cog_load(self):
        self._session = aiohttp.ClientSession()
        if await self.config.enabled():
            self.restart_loop()

    async def cog_unload(self):
        self.stop_loop()
        if self._session:
            await self._session.close()

    # ---------------------------------------------------------- loop ---

    def stop_loop(self):
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    def restart_loop(self):
        self.stop_loop()
        self._first_pending = True
        self._task = asyncio.create_task(self._runner())

    async def _runner(self):
        """Non bumpa mai appena parte: il primo tentativo e' sempre all'orario
        spaccato (es. :00 o :30). Da li' in poi, attorno a ogni orario spaccato
        fa un tentativo al minuto, da `before` minuti prima a `after` minuti dopo
        (es. 20:28, 20:29, 20:30, 20:31, 20:32), nel caso Disboard sia in ritardo."""
        await self.bot.wait_until_red_ready()
        while True:
            conf = await self.config.all()
            if not conf["enabled"]:
                return
            await asyncio.sleep(self._seconds_to_next_attempt(conf, self._first_pending))
            conf = await self.config.all()
            if not conf["enabled"]:
                return
            self._first_pending = False
            if conf["token"] and conf["channels"]:
                report = await self.bump_all()
                log.info(report.replace("\n", " | "))

    def _seconds_to_next_attempt(self, conf: dict, sharp_only: bool) -> float:
        now = datetime.now().astimezone()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return self._wait_seconds(
            (now - midnight).total_seconds(), conf["interval"], conf["before"], conf["after"], sharp_only
        )

    @staticmethod
    def _wait_seconds(elapsed: float, interval_min: int, before: int, after: int, sharp_only: bool = False) -> float:
        """Secondi fino al prossimo tentativo. Gli orari spaccati sono i multipli
        dell'intervallo contati dalla mezzanotte locale (30 → :00 e :30, 60 → ogni
        ora piena); i tentativi cadono a ±N minuti da ciascuno. Con `sharp_only`
        conta solo l'orario spaccato esatto."""
        step = interval_min * 60
        offsets = [0] if sharp_only else [k * 60 for k in range(-before, after + 1)]
        base = (elapsed // step) * step
        waits = [
            slot + off - elapsed
            for slot in (base, base + step, base + 2 * step)
            for off in offsets
            if slot + off - elapsed >= 2  # troppo vicino: passa al tentativo successivo
        ]
        return min(waits)

    # ---------------------------------------------------------- HTTP ---

    def _headers(self, token: str) -> dict:
        return {
            "Authorization": token,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        }

    async def _get(self, token: str, path: str):
        async with self._session.get(API + path, headers=self._headers(token)) as r:
            if r.status == 401:
                raise BumpError("token non valido (401)")
            if r.status >= 400:
                raise BumpError(f"GET {path} → {r.status}: {(await r.text())[:150]}")
            return await r.json()

    async def _find_command(self, token: str, channel: dict, command_id: str) -> dict:
        guild_id = channel.get("guild_id")
        path = (
            f"/guilds/{guild_id}/application-command-index"
            if guild_id
            else f"/channels/{channel['id']}/application-command-index"
        )
        data = await self._get(token, path)
        cmds = data.get("application_commands", [])
        for cmd in cmds:
            if str(cmd.get("id")) == command_id or cmd.get("name") == command_id.lstrip("/"):
                return cmd
        # ripiego: se l'ID e' quello di Disboard ma non corrisponde, cerca /bump di Disboard per nome
        if command_id == DISBOARD_BUMP_ID:
            for cmd in cmds:
                if str(cmd.get("application_id")) == DISBOARD_APP_ID and cmd.get("name") == "bump":
                    return cmd
        raise BumpError(f"comando {command_id} non trovato in quel server")

    async def bump_channel(self, token: str, channel_id: str, command_id: str):
        channel = await self._get(token, f"/channels/{channel_id}")
        cmd = await self._find_command(token, channel, command_id)
        payload = {
            "type": 2,
            "application_id": str(cmd["application_id"]),
            "guild_id": channel.get("guild_id"),
            "channel_id": channel_id,
            "session_id": "%032x" % random.getrandbits(128),
            "nonce": _nonce(),
            "data": {
                "version": str(cmd["version"]),
                "id": str(cmd["id"]),
                "name": cmd["name"],
                "type": cmd.get("type", 1),
                "options": [],
                "application_command": cmd,
                "attachments": [],
            },
        }
        async with self._session.post(API + "/interactions", headers=self._headers(token), json=payload) as r:
            if r.status not in (200, 204):
                raise BumpError(f"{r.status}: {(await r.text())[:150]}")

    async def bump_all(self) -> str:
        conf = await self.config.all()
        if not conf["token"]:
            return "Nessun token impostato."
        if not conf["channels"]:
            return "Nessun canale impostato."
        lines = []
        for cid in conf["channels"]:
            try:
                await self.bump_channel(conf["token"], cid, conf["command_id"])
                lines.append(f"✅ {cid}")
            except BumpError as e:
                lines.append(f"❌ {cid}: {e}")
            except Exception as e:  # noqa: BLE001
                log.exception("Errore bump %s", cid)
                lines.append(f"❌ {cid}: {type(e).__name__}")
            await asyncio.sleep(random.uniform(2, 5))
        report = "\n".join(lines)
        await self.config.last_run.set(int(time.time()))
        await self.config.last_report.set(report)
        return report

    # ------------------------------------------------------ commands ---

    @commands.group(name="dsbumper", aliases=["bumper"], invoke_without_command=True)
    @commands.is_owner()
    async def dsbumper(self, ctx: commands.Context):
        """Pannello DS Bumper (solo owner)."""
        await ctx.send(embed=await self._status_embed(), view=PanelView(self))

    @dsbumper.command(name="status")
    @commands.is_owner()
    async def ds_status(self, ctx: commands.Context):
        """Mostra la configurazione attuale."""
        await ctx.send(embed=await self._status_embed())

    @dsbumper.command(name="start")
    @commands.is_owner()
    async def ds_start(self, ctx: commands.Context):
        """Avvia il bump automatico."""
        await self.config.enabled.set(True)
        self.restart_loop()
        await ctx.tick()

    @dsbumper.command(name="stop")
    @commands.is_owner()
    async def ds_stop(self, ctx: commands.Context):
        """Ferma il bump automatico."""
        await self.config.enabled.set(False)
        self.stop_loop()
        await ctx.tick()

    @dsbumper.command(name="now")
    @commands.is_owner()
    async def ds_now(self, ctx: commands.Context):
        """Esegue subito un bump su tutti i canali."""
        async with ctx.typing():
            await ctx.send(await self.bump_all())

    @dsbumper.command(name="cleartoken")
    @commands.is_owner()
    async def ds_cleartoken(self, ctx: commands.Context):
        """Cancella il token salvato e ferma il bumper."""
        await self.config.token.clear()
        await self.config.enabled.set(False)
        self.stop_loop()
        await ctx.tick()

    async def _status_embed(self) -> discord.Embed:
        c = await self.config.all()
        running = bool(self._task and not self._task.done())
        e = discord.Embed(title="DS Bumper", color=discord.Color.green() if running else discord.Color.red())
        e.add_field(name="Stato", value="attivo" if running else "fermo")
        e.add_field(name="Token", value=f"`{_mask(c['token'])}`")
        e.add_field(name="Intervallo", value=f"{c['interval']} min (da −{c['before']} a +{c['after']} min)")
        e.add_field(name="Comando", value=f"`{c['command_id']}`")
        if running:
            nxt = int(time.time() + self._seconds_to_next_attempt(c, self._first_pending))
            e.add_field(name="Prossimo tentativo", value=f"<t:{nxt}:t>")
        e.add_field(name="Canali", value=", ".join(f"<#{x}>" for x in c["channels"]) or "nessuno", inline=False)
        if c["last_run"]:
            e.add_field(name="Ultimo bump", value=f"<t:{c['last_run']}:R>\n{c['last_report'] or ''}"[:1024], inline=False)
        return e
