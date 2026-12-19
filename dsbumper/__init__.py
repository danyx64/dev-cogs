from .dsbumper import DSBumper


async def setup(bot):
    await bot.add_cog(DSBumper(bot))
