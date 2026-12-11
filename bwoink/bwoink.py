import asyncio
import re
from collections import OrderedDict
from datetime import timedelta
from typing import Dict, List, Literal, NamedTuple, Optional, Tuple

import discord
from red_commons.logging import getLogger
from redbot.core import Config, commands
from redbot.core.bot import Red

log = getLogger("red.wizard-cogs.bwoink")

DM_FILESIZE_LIMIT = 10 * 1024 * 1024
# How many relayed messages are remembered for edit/delete syncing
RELAY_MEMORY = 5000
# Discord doesn't allow more
THREAD_ARCHIVE_MINUTES = 10080
INACTIVITY_MARGIN = timedelta(minutes=5)
INFLIGHT_TIMEOUT = 60

RELAYABLE_TYPES = (discord.MessageType.default, discord.MessageType.reply)
NO_MENTIONS = discord.AllowedMentions.none()

PING_RE = re.compile(r"<@([!&]?)(\d+)>")
ANY_PING_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")

COLOUR_USER = discord.Colour.blurple()
COLOUR_STAFF = discord.Colour.orange()
COLOUR_INFO = discord.Colour.dark_grey()

STAFF_CLOSED = "The staff team closed this conversation."


class RelayedCopy(NamedTuple):
    channel_id: int
    message_id: int
    embed: discord.Embed
    footer: str
    link_id: int


class Bwoink(commands.Cog):
    """Talk to users in their DMs from a private staff thread."""

    def __init__(self, bot: Red):
        super().__init__()
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x62776F696E6B, force_registration=True)
        self.config.register_global(links={})
        self.config.register_guild(thread_channel=None)

        self._links: Dict[int, dict] = {}
        self._by_user: Dict[int, int] = {}
        self._relayed: "OrderedDict[int, RelayedCopy]" = OrderedDict()
        self._lock = asyncio.Lock()
        self._relay_locks: Dict[int, asyncio.Lock] = {}
        self._inflight: Dict[int, asyncio.Event] = {}
        self._reconcile_task: Optional[asyncio.Task] = None


    async def cog_load(self) -> None:
        for key, link in (await self.config.links()).items():
            self._links[int(key)] = link
            self._by_user[link["user_id"]] = int(key)
        self._reconcile_task = asyncio.create_task(self._reconcile())

    async def cog_unload(self) -> None:
        if self._reconcile_task:
            self._reconcile_task.cancel()

    async def _reconcile(self) -> None:
        await self.bot.wait_until_red_ready()
        for channel_id in list(self._links):
            link = self._links.get(channel_id)
            if link is None:
                continue
            try:
                await self._check_thread(link)
            except Exception:
                log.exception("Failed to check bwoink link %s", channel_id)

    async def _check_thread(self, link: dict) -> bool:
        channel_id = link["channel_id"]
        guild = self.bot.get_guild(link["guild_id"])
        if guild is None:
            await self._sever(channel_id, reason="The conversation was closed.", post=False)
            return False
        thread = guild.get_channel_or_thread(channel_id)
        if thread is None:
            try:
                thread = await self.bot.fetch_channel(channel_id)
            except discord.NotFound:
                await self._sever(channel_id, reason=STAFF_CLOSED, post=False)
                return False
            except discord.HTTPException:
                # Missing access or a transient failure, keep the link for now.
                return True
        if isinstance(thread, discord.Thread) and (thread.archived or thread.locked):
            await self._on_thread_closed(
                channel_id,
                locked=thread.locked,
                inactive=self._archived_for_inactivity(
                    thread.archive_timestamp,
                    thread.auto_archive_duration,
                    thread.last_message_id or thread.id,
                ),
            )
            return False
        return True

    async def red_delete_data_for_user(
        self,
        *,
        requester: Literal["discord_deleted_user", "owner", "user", "user_strict"],
        user_id: int,
    ) -> None:
        for channel_id, link in list(self._links.items()):
            if link["user_id"] == user_id:
                await self._sever(channel_id, reason="The conversation was closed.", notify_user=False)
            elif link["opener_id"] == user_id:
                await self._update_link(channel_id, opener_id=0)


    async def _sever(
        self,
        channel_id: int,
        *,
        reason: str,
        thread_note: Optional[str] = None,
        post: bool = True,
        notify_user: bool = True,
    ) -> Optional[dict]:
        """Remove a link. Optionally post in and lock its thread, and tell the user."""
        async with self._lock:
            link = self._links.pop(channel_id, None)
            if link is None:
                return None
            if self._by_user.get(link["user_id"]) == channel_id:
                del self._by_user[link["user_id"]]
            await self.config.links.clear_raw(str(channel_id))

        self._relay_locks.pop(channel_id, None)
        for key in [k for k, v in self._relayed.items() if v.link_id == channel_id]:
            del self._relayed[key]

        if notify_user:
            user = await self._get_user(link["user_id"])
            if user is not None:
                guild = self.bot.get_guild(link["guild_id"])
                embed = discord.Embed(
                    title="Conversation closed",
                    description=reason,
                    colour=COLOUR_INFO,
                )
                if guild:
                    embed.set_footer(text=guild.name)
                try:
                    await user.send(embed=embed)
                except discord.HTTPException:
                    pass

        if post:
            await self._post_and_lock(channel_id, thread_note or reason)
        return link

    async def _post_and_lock(self, channel_id: int, note: str) -> None:
        """Post a closing note in a thread, then archive and lock it."""
        thread = self.bot.get_channel(channel_id)
        if thread is None:
            # Archived threads aren't cached.
            try:
                thread = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return
        if not isinstance(thread, discord.Thread):
            return
        if thread.archived:
            try:
                await thread.edit(archived=False)
            except discord.HTTPException:
                return
        try:
            await thread.send(
                embed=discord.Embed(
                    title="Conversation closed",
                    description=f"{note}\nMessages here are no longer relayed.",
                    colour=COLOUR_INFO,
                )
            )
        except discord.HTTPException:
            pass
        await thread.edit(archived=True, locked=True)

    async def _on_thread_closed(self, channel_id: int, *, locked: bool, inactive: bool) -> None:
        if locked:
            # Staff locked it themselves, leave the thread as they left it.
            await self._sever(channel_id, reason=STAFF_CLOSED, post=False)
        elif inactive:
            await self._sever(
                channel_id,
                reason="This conversation was closed due to inactivity.",
                thread_note="Closed due to inactivity in the thread.",
            )
        else:
            await self._sever(channel_id, reason=STAFF_CLOSED)

    @staticmethod
    def _archived_for_inactivity(archived_at, duration: Optional[int], last_activity_id: int) -> bool:
        """Whether a thread's archive time matches Discord's inactivity auto-archive."""
        if archived_at is None or not duration:
            return False
        last_activity = discord.utils.snowflake_time(int(last_activity_id))
        return archived_at - last_activity >= timedelta(minutes=duration) - INACTIVITY_MARGIN

    async def _get_user(self, user_id: int) -> Optional[discord.User]:
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except discord.HTTPException:
                return None
        return user

    @staticmethod
    def _channel_problem(channel: discord.abc.GuildChannel, member: Optional[discord.Member] = None) -> Optional[str]:
        """Why bwoink threads can't be created in this channel, or None if they can."""
        if not isinstance(channel, discord.TextChannel) or channel.is_news():
            return f"{channel.mention} isn't a regular text channel."
        guild = channel.guild
        if channel.permissions_for(guild.default_role).view_channel:
            return f"{channel.mention} is too public. Use a staff-only channel."
        if member is not None and channel.permissions_for(member).view_channel:
            return f"`{member}` can see {channel.mention}."
        perms = channel.permissions_for(guild.me)
        missing = [
            name
            for name, has in (
                ("View Channel", perms.view_channel),
                ("Create Private Threads", perms.create_private_threads),
                ("Send Messages in Threads", perms.send_messages_in_threads),
                ("Manage Threads", perms.manage_threads),
                ("Embed Links", perms.embed_links),
            )
            if not has
        ]
        if missing:
            return f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}."
        return None


    @commands.group(invoke_without_command=True)
    @commands.guild_only()
    @commands.mod_or_permissions(manage_messages=True)
    async def bwoink(self, ctx: commands.Context, user: discord.User):
        """Open a private conversation with a user.

        A private thread is created (in the configured bwoink channel, or else the
        current channel) and linked to the user's DMs. Everything said in the thread
        is relayed to the user, and their DM replies are relayed back.
        The channel must be staff-only. Close it with `[p]bwoink close`, or by
        closing the thread.
        """
        if user.bot:
            return await ctx.send("You can't bwoink a bot.")
        if user.id == ctx.author.id:
            return await ctx.send("You can't bwoink yourself.")

        guild: discord.Guild = ctx.guild
        configured = await self.config.guild(guild).thread_channel()
        if configured is not None:
            target = guild.get_channel(configured)
            if target is None:
                return await ctx.send(
                    "The configured bwoink channel no longer exists. "
                    f"Change it with `{ctx.clean_prefix}bwoink set channel`."
                )
        else:
            target = ctx.channel
            if isinstance(target, discord.Thread):
                target = target.parent
        if target is None:
            return await ctx.send("I can't open a conversation from here.")

        problem = self._channel_problem(target, guild.get_member(user.id))
        if problem:
            return await ctx.send(problem, allowed_mentions=NO_MENTIONS)

        async with self._lock:
            existing = self._by_user.get(user.id)
            if existing is not None:
                return await ctx.send(
                    f"{user} already has an open conversation in <#{existing}>.",
                    allowed_mentions=NO_MENTIONS,
                )
            try:
                thread = await target.create_thread(
                    name=f"bwoink-{user.name}"[:100],
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=THREAD_ARCHIVE_MINUTES,
                    reason=f"bwoink with {user} ({user.id}) opened by {ctx.author} ({ctx.author.id})",
                )
            except discord.HTTPException as e:
                log.debug("Could not create a private thread in %s", target.id, exc_info=True)
                return await ctx.send(f"I couldn't create a thread in {target.mention}: {e.text or e}")
            link = {
                "guild_id": guild.id,
                "channel_id": thread.id,
                "parent_id": target.id,
                "user_id": user.id,
                "opener_id": ctx.author.id,
                "anonymous": True,
                "info_message_id": None,
            }
            self._links[thread.id] = link
            self._by_user[user.id] = thread.id
            await self.config.links.set_raw(str(thread.id), value=link)

        try:
            await thread.add_user(ctx.author)
        except discord.HTTPException:
            pass

        try:
            info_message = await thread.send(
                embed=self._info_embed(link, ctx.clean_prefix), allowed_mentions=NO_MENTIONS
            )
        except discord.HTTPException:
            pass
        else:
            await self._update_link(thread.id, info_message_id=info_message.id)
            try:
                await info_message.pin()
            except discord.HTTPException:
                pass

        notice = discord.Embed(
            title=f"{guild.name} staff have opened a conversation with you",
            description=(
                "Messages you send here will be relayed to the staff team "
                "until the conversation is closed."
            ),
            colour=COLOUR_STAFF,
        )
        if guild.icon:
            notice.set_thumbnail(url=guild.icon.url)
        try:
            await user.send(embed=notice)
        except discord.HTTPException:
            await self._sever(
                thread.id,
                reason="I couldn't DM the user. They may have DMs closed or have blocked me.",
                notify_user=False,
            )
            return await ctx.send(
                f"I couldn't DM {user}. They may have DMs closed or have blocked me.",
                allowed_mentions=NO_MENTIONS,
            )

        await ctx.send(f"Opened a conversation with {user} in {thread.mention}.", allowed_mentions=NO_MENTIONS)

    @staticmethod
    def _info_embed(link: dict, prefix: str) -> discord.Embed:
        info = discord.Embed(title="bwoink", colour=COLOUR_INFO)
        info.add_field(name="User", value=f"<@{link['user_id']}> ({link['user_id']})")
        info.add_field(name="Opened by", value=f"<@{link['opener_id']}>" if link["opener_id"] else "Unknown")
        if link.get("anonymous", True):
            anonymous = f"On: the user sees replies as coming from staff. Show names with `{prefix}bwoink anonymous off`."
        else:
            anonymous = f"Off: the user sees who wrote each reply. Hide names with `{prefix}bwoink anonymous on`."
        info.add_field(name="Anonymous", value=anonymous, inline=False)
        info.set_footer(
            text="Every message in this thread is relayed to the user"
            f"Close with {prefix}bwoink close or by closing the thread."
        )
        return info

    async def _update_link(self, channel_id: int, **changes) -> Optional[dict]:
        async with self._lock:
            link = self._links.get(channel_id)
            if link is None:
                return None
            link.update(changes)
            await self.config.links.set_raw(str(channel_id), value=link)
            return link

    @bwoink.command(name="anonymous")
    async def bwoink_anonymous(self, ctx: commands.Context, enabled: bool):
        """Hide (on) or show (off) staff names in this conversation.

        Run this inside the conversation's thread. Anonymous mode is on by default:
        the user sees replies as coming from the server's staff team. When off, the
        user sees the name of whoever wrote each message.
        """
        link = await self._update_link(ctx.channel.id, anonymous=enabled)
        if link is None:
            return await ctx.send("This isn't a bwoink conversation.")
        if link["info_message_id"]:
            try:
                await ctx.channel.get_partial_message(link["info_message_id"]).edit(
                    embed=self._info_embed(link, ctx.clean_prefix)
                )
            except discord.HTTPException:
                pass
        await ctx.send(f"Anonymous mode {'on' if enabled else 'off'}.")

    @bwoink.command(name="close")
    async def bwoink_close(self, ctx: commands.Context, *, reason: Optional[str] = None):
        """Close the conversation linked to this thread.

        The reason, if given, is shown to the user.
        """
        if ctx.channel.id not in self._links:
            return await ctx.send("This isn't a bwoink conversation.")
        text = STAFF_CLOSED
        if reason:
            text += f"\nReason: {reason}"
        await self._sever(ctx.channel.id, reason=text)

    @bwoink.group(name="set", invoke_without_command=True)
    @commands.admin_or_permissions(manage_guild=True)
    async def bwoink_set(self, ctx: commands.Context):
        """Configure bwoink for this server."""
        settings = await self.config.guild(ctx.guild).all()
        channel = settings["thread_channel"]
        await ctx.send(
            f"Thread channel: {f'<#{channel}>' if channel else 'the channel the command is used in'}\n"
            f"See `{ctx.clean_prefix}help bwoink set` to change this."
        )

    @bwoink_set.command(name="channel")
    async def bwoink_set_channel(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        """Set the staff-only channel new bwoink threads are created in.

        Leave empty to create threads in whichever channel the command is used in.
        """
        if channel is None:
            await self.config.guild(ctx.guild).thread_channel.clear()
            return await ctx.send("Threads will be created in the channel the command is used in.")
        problem = self._channel_problem(channel)
        if problem:
            return await ctx.send(problem)
        await self.config.guild(ctx.guild).thread_channel.set(channel.id)
        await ctx.send(f"Threads will be created in {channel.mention}.")


    async def _is_command(self, message: discord.Message) -> bool:
        ctx = await self.bot.get_context(message)
        return ctx.valid

    async def _wait_inflight(self, message_id: int) -> None:
        event = self._inflight.get(message_id)
        if event is not None:
            try:
                await asyncio.wait_for(event.wait(), INFLIGHT_TIMEOUT)
            except asyncio.TimeoutError:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.webhook_id is not None:
            return
        if message.type not in RELAYABLE_TYPES:
            return
        if not (message.content or message.attachments or message.stickers):
            return

        if message.guild is None:
            channel_id = self._by_user.get(message.author.id)
            if channel_id is None:
                return
        else:
            channel_id = message.channel.id
        link = self._links.get(channel_id)
        if link is None:
            return
        
        event = asyncio.Event()
        self._inflight[message.id] = event
        try:
            async with self._relay_locks.setdefault(channel_id, asyncio.Lock()):
                if channel_id not in self._links:
                    return  # Closed while waiting.
                if await self._is_command(message):
                    return
                if message.guild is None:
                    await self._relay_to_staff(message, link)
                else:
                    if await self.bot.cog_disabled_in_guild(self, message.guild):
                        return
                    await self._relay_to_user(message, link)
        finally:
            event.set()
            self._inflight.pop(message.id, None)

    @staticmethod
    def _redact(content: str, user_id: int) -> str:
        def replace(match):
            if match.group(1) != "&" and int(match.group(2)) == user_id:
                return match.group(0)
            return "@[redacted]"

        return PING_RE.sub(replace, content)

    @staticmethod
    def _only_pings(content: str) -> bool:
        return bool(content.strip()) and not ANY_PING_RE.sub("", content).strip()

    async def _relay_to_user(self, message: discord.Message, link: dict) -> None:
        if self._only_pings(message.content) and not (message.attachments or message.stickers):
            return  # Likely just adding staff to the thread.
        user = await self._get_user(link["user_id"])
        if user is None:
            return await self._report_failure(message, "I couldn't find the user.")
        guild: discord.Guild = message.guild
        if link.get("anonymous", True):
            name = f"{guild.name} Staff"
            icon = guild.icon.url if guild.icon else None
        else:
            name = message.author.display_name
            icon = message.author.display_avatar.url
        footer = guild.name
        content = self._redact(message.content, link["user_id"])
        files, leftover = await self._collect_files(message, DM_FILESIZE_LIMIT)
        embed = self._make_embed(message, content, name, icon, COLOUR_STAFF, footer, leftover)
        try:
            sent = await user.send(embed=embed, files=files, allowed_mentions=NO_MENTIONS)
        except discord.Forbidden:
            await self._report_failure(
                message, "I couldn't DM the user. They may have DMs closed or have blocked me."
            )
        except discord.HTTPException as e:
            await self._report_failure(message, f"I couldn't relay this message: {e.text or e}")
        else:
            self._remember(message.id, sent, embed, footer, link["channel_id"])

    async def _relay_to_staff(self, message: discord.Message, link: dict) -> None:
        guild = self.bot.get_guild(link["guild_id"])
        if guild is not None and await self.bot.cog_disabled_in_guild(self, guild):
            return await self._report_failure(
                message, "The staff team can't receive messages right now, try again later."
            )
        channel = self.bot.get_channel(link["channel_id"])
        if channel is None or (isinstance(channel, discord.Thread) and (channel.archived or channel.locked)):
            if not await self._check_thread(link):
                return
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(link["channel_id"])
                except discord.HTTPException:
                    return await self._report_failure(message, "I couldn't deliver this message, try again later.")

        author = message.author
        footer = f"User ID: {author.id}"
        files, leftover = await self._collect_files(message, channel.guild.filesize_limit)
        name = author.name if author.display_name == author.name else f"{author.display_name} ({author.name})"
        embed = self._make_embed(message, message.content, name, author.display_avatar.url, COLOUR_USER, footer, leftover)
        try:
            sent = await channel.send(embed=embed, files=files, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            log.debug("Failed to relay DM to %s", channel.id, exc_info=True)
            await self._report_failure(message, "I couldn't deliver this message, try again later.")
        else:
            self._remember(message.id, sent, embed, footer, link["channel_id"])

    @staticmethod
    def _make_embed(
        message: discord.Message,
        content: str,
        name: str,
        icon: Optional[str],
        colour: discord.Colour,
        footer: str,
        leftover: List[discord.Attachment],
    ) -> discord.Embed:
        embed = discord.Embed(
            description=content or None,
            colour=colour,
            timestamp=message.created_at,
        )
        embed.set_author(name=name[:256], icon_url=icon)
        if leftover:
            links = "\n".join(f"[{a.filename}]({a.url})" for a in leftover)
            embed.add_field(name="Attachments", value=links[:1024], inline=False)
        if message.stickers:
            embed.add_field(
                name="Stickers", value=", ".join(s.name for s in message.stickers)[:1024], inline=False
            )
        embed.set_footer(text=footer)
        return embed

    @staticmethod
    async def _collect_files(
        message: discord.Message, limit: int
    ) -> Tuple[List[discord.File], List[discord.Attachment]]:
        """Re-upload attachments that fit in the destination's limit and return the rest as links."""
        files: List[discord.File] = []
        leftover: List[discord.Attachment] = []
        total = 0
        for attachment in message.attachments:
            if total + attachment.size > limit:
                leftover.append(attachment)
                continue
            try:
                files.append(await attachment.to_file(spoiler=attachment.is_spoiler()))
            except discord.HTTPException:
                leftover.append(attachment)
            else:
                total += attachment.size
        return files, leftover

    @staticmethod
    async def _report_failure(message: discord.Message, text: str) -> None:
        try:
            await message.add_reaction("\N{CROSS MARK}")
        except discord.HTTPException:
            pass
        await message.reply(text, mention_author=False, allowed_mentions=NO_MENTIONS)

    def _remember(
        self, source_id: int, sent: discord.Message, embed: discord.Embed, footer: str, link_id: int
    ) -> None:
        self._relayed[source_id] = RelayedCopy(sent.channel.id, sent.id, embed, footer, link_id)
        while len(self._relayed) > RELAY_MEMORY:
            self._relayed.popitem(last=False)


    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        await self._wait_inflight(payload.message_id)
        copy = self._relayed.get(payload.message_id)
        if copy is None:
            return
        content = payload.data.get("content")
        if content is None:
            return
        if payload.guild_id is not None:
            link = self._links.get(copy.link_id)
            content = self._redact(content, link["user_id"] if link else 0)
        if content == (copy.embed.description or ""):
            return
        embed = copy.embed.copy()
        embed.description = content or None
        embed.set_footer(text=f"{copy.footer} • edited")
        await self.bot.get_partial_messageable(copy.channel_id).get_partial_message(
            copy.message_id
        ).edit(embed=embed)
        if payload.message_id in self._relayed:
            self._relayed[payload.message_id] = copy._replace(embed=embed)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        await self._handle_delete(payload.message_id, from_dm=payload.guild_id is None)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        for message_id in payload.message_ids:
            try:
                await self._handle_delete(message_id, from_dm=False)
            except discord.HTTPException:
                pass

    async def _handle_delete(self, message_id: int, *, from_dm: bool) -> None:
        await self._wait_inflight(message_id)
        copy = self._relayed.pop(message_id, None)
        if copy is None:
            return
        partial = self.bot.get_partial_messageable(copy.channel_id).get_partial_message(copy.message_id)
        if from_dm:
            # Keep the user's message in the staff thread for the record, but mark it.
            embed = copy.embed.copy()
            embed.set_footer(text=f"{copy.footer} • deleted by user")
            await partial.edit(embed=embed)
        else:
            # Staff deleted a message: take it back from the user's DMs too.
            await partial.delete()


    @commands.Cog.listener()
    async def on_raw_thread_update(self, payload: discord.RawThreadUpdateEvent):
        if payload.thread_id not in self._links:
            return
        meta = payload.data.get("thread_metadata") or {}
        if not (meta.get("archived") or meta.get("locked")):
            return
        inactive = self._archived_for_inactivity(
            discord.utils.parse_time(meta.get("archive_timestamp")),
            meta.get("auto_archive_duration"),
            payload.data.get("last_message_id") or payload.thread_id,
        )
        await self._on_thread_closed(payload.thread_id, locked=bool(meta.get("locked")), inactive=inactive)

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent):
        if payload.thread_id in self._links:
            await self._sever(payload.thread_id, reason=STAFF_CLOSED, post=False)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        for channel_id, link in list(self._links.items()):
            if channel_id == channel.id or link["parent_id"] == channel.id:
                await self._sever(channel_id, reason=STAFF_CLOSED, post=False)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        for channel_id, link in list(self._links.items()):
            if link["guild_id"] == guild.id:
                await self._sever(channel_id, reason="The conversation was closed.", post=False)
