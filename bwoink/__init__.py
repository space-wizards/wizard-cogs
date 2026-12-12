from .bwoink import Bwoink

__red_end_user_data_statement__ = (
    "This cog stores the Discord IDs of users in open conversations and of the "
    "moderator who opened them, until the conversation is closed. Message contents are "
    "relayed but not stored."
)


async def setup(bot):
    await bot.add_cog(Bwoink(bot))
