"""/skrum: bump up to five members out of a channel and into #skrum.

For each member, their messages in the current channel from the last
`skrum.logic.WINDOW` are reposted in #skrum through a webhook that uses the
member's display name and avatar (mentions disabled), one at a time and each
confirmed by Discord (wait=True), so they keep their order and the ping lands
after the last one. The members are muted in the source channel first (member
overwrite, as in team mutes) for `minutes`, so nothing they say while the move
runs is left behind, and pinged in #skrum once it is done. Originals are left
in place. A member's link-fixer reposts (webhook messages, see cogs.links)
move as theirs. A message with a link or file moderation is still checking
on VirusTotal stays behind (its copy would be a webhook's, which moderation
never checks, and would outlive the original if it turns out malicious); the
moderator is told how many. Only the newest HISTORY_MAX messages of the
window are read (a busy channel's older ones are left).
Mutes are stored in channel_mutes, lifted by a 1-minute loop,
and re-applied by a /setup step.
Server moderators only; logged to #mod-reports without pings.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.cogs.moderation import COG_NAME as MODERATION_COG
from vezina.linkfix import store as linkfix_store
from vezina.permissions import MODERATOR, is_server_mod, moderator_only
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.replies import reply
from vezina.services.text import NO_PINGS
from vezina.services.webhooks import channel_webhook, forget_channel_webhook, send_webhook
from vezina.skrum import logic, store
from vezina.teammods import store as teammods_store
from vezina.teammods.channels import log_action, overwrite_target
from vezina.teammods.mutes import merge_overwrite, mute_flags, set_member_overwrite, strip_overwrite

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /skrum"
HISTORY_MAX = 500  # messages of the window read, the newest

type Recent = tuple[int, datetime, str, list[str]]  # (author_id, created_at, content, files)


def skrum_channel(guild: Any) -> Any:
    return live_text_channel(guild, names.SKRUM)


async def set_channel_muted(channel: Any, member: Any, muted: bool) -> None:
    """Add (True) or remove (False) the mute denies for `member` in one channel."""
    flags = mute_flags(voice=isinstance(channel, (discord.VoiceChannel, discord.StageChannel)))
    current = channel.overwrites_for(member)
    overwrite = merge_overwrite(current, flags) if muted else strip_overwrite(current, flags)
    await set_member_overwrite(channel, member, overwrite, REASON)


def narrower_than_skrum(guild: Any, source: Any, target: Any, config: Any) -> bool:
    """True if someone who can read #skrum can't read `source`: hidden from
    @everyone (staff, news, women in hockey, archive) or from minors
    (freaky-memes). Reposting it would show it to a wider audience. Team
    channels are exempt: only their team sees them, but nothing in them is
    restricted content."""
    if teammods_store.team_for_channel(source):
        return False
    audiences = [guild.default_role, discord.utils.get(guild.roles, name=config.roles.minor)]
    return any(
        target.permissions_for(role).view_channel and not source.permissions_for(role).view_channel
        for role in audiences
        if role is not None
    )


async def best_effort(send: Awaitable[Any]) -> None:
    """Await a notice; a refusal (Forbidden, HTTP error) is only logged."""
    try:
        await send
    except discord.HTTPException as exc:
        log.warning("skrum notice not sent: %s", exc)


async def skrum_webhook(bot: Any, channel: Any) -> str:
    """The #skrum webhook URL (a new webhook if #skrum was replaced)."""
    return await channel_webhook(bot.db, store.WEBHOOK_KEY, channel, REASON)


async def links_unchecked(bot: Any, message_ids: list[int]) -> set[int]:
    """Those of `message_ids` with a link or file moderation is still checking
    on VirusTotal (`Moderation.links_unchecked`); none without the cog. Looked
    up by name: load_extension re-executes the cog's module, so its class may
    not be the one imported here."""
    unchecked = getattr(bot.get_cog(MODERATION_COG), "links_unchecked", None)
    return set() if unchecked is None else await unchecked(message_ids)


async def recent_messages(
    bot: Any, source: Any, since: datetime
) -> tuple[list[Recent], list[Recent]]:
    """(author_id, created_at, content, attachment_urls) for `source`'s newest
    HISTORY_MAX messages since `since`, oldest first: (to move, held back).
    Held back: a link or file still being checked on VirusTotal
    (`links_unchecked`, a repost's by its original). A link-fixer repost (a
    webhook message standing in for the member's deleted original) counts as
    the member's; the fixer's replies are left out (the member's own message,
    kept, moves instead)."""
    # newest first: with `after`, discord.py would read the window's oldest
    # HISTORY_MAX and drop the bumped members' latest lines in a busy channel
    history: list[discord.Message] = [
        m async for m in source.history(limit=HISTORY_MAX, after=since, oldest_first=False)
    ]
    history.reverse()
    hooked = [msg.id for msg in history if msg.webhook_id]
    reposts = await linkfix_store.repost_authors(bot.db, hooked)
    originals = await linkfix_store.repost_originals(bot.db, hooked)
    checked_as = {msg.id: originals.get(msg.id, msg.id) for msg in history}
    unchecked = await links_unchecked(bot, sorted(set(checked_as.values())))
    moved: list[Recent] = []
    held: list[Recent] = []
    for msg in history:
        recent = (
            reposts.get(msg.id, msg.author.id),
            msg.created_at,
            msg.content,
            [a.url for a in msg.attachments],
        )
        (held if checked_as[msg.id] in unchecked else moved).append(recent)
    return moved, held


async def team_mute_covers(bot: Any, channel: Any, user_id: int) -> bool:
    """True if a running team mute also covers `channel` (same overwrite flags:
    lifting the /skrum mute there would lift the team mute too)."""
    team = teammods_store.team_for_channel(channel)
    if team is None:
        return False
    mute = await teammods_store.get_mute(bot.db, team.abbrev, user_id)
    return mute is not None and datetime.fromisoformat(mute.expires_at) > datetime.now(UTC)


async def lift(bot: Any, guild: Any, channel_id: int, user_id: int) -> None:
    """Strip the mute (even if the member left, see overwrite_target), drop the row."""
    channel = guild.get_channel(channel_id)
    target = await overwrite_target(bot, guild, user_id) if channel is not None else None
    if target is not None and not await team_mute_covers(bot, channel, user_id):
        await set_channel_muted(channel, target, muted=False)
    await store.remove_mute(bot.db, channel_id, user_id)


async def restore_mutes_step(bot: Any, guild: Any) -> str | None:
    """/setup step: re-apply active channel mutes a layout sync may have reset."""
    now, restored = datetime.now(UTC), 0
    for channel_id, user_id, at in await store.all_mutes(bot.db):
        channel, member = guild.get_channel(channel_id), guild.get_member(user_id)
        if channel is None or member is None or datetime.fromisoformat(at) <= now:
            continue
        await set_channel_muted(channel, member, muted=True)
        restored += 1
    return f"Skrum mutes restored: {restored}" if restored else None


class Skrum(commands.Cog):
    setup_steps = ((55, restore_mutes_step),)

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.expire_mutes.start()

    async def cog_unload(self) -> None:
        self.expire_mutes.cancel()

    @app_commands.command(name="skrum", description="Move members' last 5 minutes to #skrum")
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
    @app_commands.describe(
        member1="Member to bump",
        member2="Another member",
        member3="Another member",
        member4="Another member",
        member5="Another member",
        minutes=f"How long they stay muted here (default {logic.DEFAULT_MUTE_MINUTES})",
    )
    @moderator_only()
    async def skrum(
        self,
        interaction: discord.Interaction,
        member1: discord.Member,
        member2: discord.Member | None = None,
        member3: discord.Member | None = None,
        member4: discord.Member | None = None,
        member5: discord.Member | None = None,
        minutes: app_commands.Range[int, 1, logic.MAX_MUTE_MINUTES] = logic.DEFAULT_MUTE_MINUTES,
    ) -> None:
        user, config = interaction.user, self.bot.config
        # duck-typed below: any guild channel with member overwrites (text, voice, stage)
        source: Any = interaction.channel
        target = skrum_channel(interaction.guild)
        if target is None:
            return await reply(interaction, "#skrum doesn't exist; run /setup.")
        if isinstance(source, discord.Thread) or not hasattr(source, "set_permissions"):
            return await reply(interaction, "Use /skrum in a channel, not a thread.")
        if source.id == target.id:
            return await reply(interaction, "They're already in #skrum.")
        if narrower_than_skrum(interaction.guild, source, target, config):
            return await reply(
                interaction, "This channel is more restricted than #skrum; its messages can't move."
            )
        members = list(
            {m.id: m for m in (member1, member2, member3, member4, member5) if m}.values()
        )
        for m in members:
            problem = logic.target_problem(
                is_self=m.id == user.id, is_bot=m.bot, is_moderator=is_server_mod(m, config)
            )
            if problem:
                return await reply(interaction, f"{m.mention}: {problem}")

        await interaction.response.defer(ephemeral=True, thinking=True)
        since = discord.utils.utcnow() - logic.WINDOW
        # mute first: what they say while the move runs is not left behind
        now = datetime.now(UTC)
        expires = now + timedelta(minutes=minutes)
        applied: list[discord.Member] = []  # muted by this run, not already muted here
        for m in members:
            already = source.id in await store.active_channels(self.bot.db, m.id, now)
            # the row first, so the expiry loop lifts whatever was applied
            await store.set_mute(self.bot.db, source.id, m.id, expires)
            if not already:
                applied.append(m)
            try:
                await set_channel_muted(source, m, muted=True)
            except discord.HTTPException as exc:
                log.warning("skrum mute of %s in %s failed: %s", m.id, source.id, exc)
                # nothing moves, so nobody stays muted for it (an earlier mute stands)
                for done in applied:
                    try:
                        if not await team_mute_covers(self.bot, source, done.id):
                            await set_channel_muted(source, done, muted=False)
                    except discord.HTTPException:
                        log.warning("undoing skrum mute of %s failed; expiry lifts it", done.id)
                    else:
                        await store.remove_mute(self.bot.db, source.id, done.id)
                return await interaction.followup.send(
                    f"Couldn't mute {m.mention} here ({exc.text or exc}); nothing was moved.",
                    ephemeral=True,
                )
        raw, unchecked = await recent_messages(self.bot, source, since)
        moved = logic.pick_messages(raw, (m.id for m in members), since)
        held = len(logic.pick_messages(unchecked, (m.id for m in members), since))
        by_id = {m.id: m for m in members}
        failed = await self.repost(target, moved, by_id)

        mentions = [m.mention for m in members]
        # the move and mutes are done: a refused notice doesn't stop the others
        await best_effort(
            target.send(
                logic.skrum_notice(mentions, source.mention, len(moved)),
                allowed_mentions=discord.AllowedMentions(
                    users=members, everyone=False, roles=False
                ),
            )
        )
        await best_effort(
            source.send(
                logic.source_notice(mentions, target.mention, minutes), allowed_mentions=NO_PINGS
            )
        )
        await best_effort(
            log_action(
                interaction.guild,
                f"{user.mention} bumped {' '.join(mentions)} from {source.mention} to "
                f"{target.mention} ({len(moved)} messages, muted {minutes} min).",
                self.bot,
            )
        )
        await interaction.followup.send(
            logic.move_summary(len(moved), failed, held, len(members), minutes), ephemeral=True
        )

    async def repost(self, target: Any, moved: list[logic.Moved], members: dict[int, Any]) -> int:
        """Repost in order through the #skrum webhook; returns how many posts failed.
        One rejected post (rate limit, odd content) doesn't stop the rest or the
        mutes. If the webhook was deleted (NotFound), a new one is made once and
        the repost resumes at the message that failed, so nothing already posted
        is sent twice; a second NotFound propagates."""
        url = await skrum_webhook(self.bot, target)
        failed, renewed, i = 0, False, 0
        while i < len(moved):
            item = moved[i]
            member = members[item.author_id]
            try:
                await send_webhook(
                    self.bot,
                    url,
                    content=item.content,
                    username=logic.webhook_name(member.display_name),
                    avatar_url=member.display_avatar.url,
                    allowed_mentions=NO_PINGS,
                    wait=True,  # Discord confirms each post before the next, keeping order
                )
            except discord.NotFound:
                if renewed:
                    raise
                renewed = True
                await forget_channel_webhook(self.bot.db, store.WEBHOOK_KEY)
                url = await skrum_webhook(self.bot, target)
                continue  # resend this message only
            except discord.HTTPException:
                log.exception("skrum repost failed")
                failed += 1
            i += 1
        return failed

    @tasks.loop(minutes=1)
    @survive
    async def expire_mutes(self) -> None:
        guild = main_guild(self.bot)
        if guild is None:
            return
        for channel_id, user_id in logic.due(await store.all_mutes(self.bot.db), datetime.now(UTC)):
            try:
                await lift(self.bot, guild, channel_id, user_id)
            except Exception:
                log.exception("lifting skrum mute %s/%s failed; will retry", channel_id, user_id)

    @expire_mutes.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Skrum(bot))
