"""Controllo permessi dei comandi amministrativi (copia identica in ogni cog: Red li installa separatamente)."""
from redbot.core import commands


async def is_admin_or_owner(bot, user) -> bool:
    """Vero per l'owner del bot (OWNER / --owner / --co-owner) e per chi ha Amministratore nel server."""
    if await bot.is_owner(user):
        return True
    permissions = getattr(user, "guild_permissions", None)
    return permissions is not None and permissions.administrator


def admin_only():
    """A differenza di admin_or_permissions, ignora ruoli admin/mod di Red e regole del cog Permissions."""

    async def predicate(ctx):
        return await is_admin_or_owner(ctx.bot, ctx.author)

    return commands.check(predicate)
