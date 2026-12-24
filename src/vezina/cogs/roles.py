"""Team selector reaction roles in #team-select.

Posts/repairs the two conference messages (a /setup step) and turns reactions
on them into team roles. Raw reaction events are used so it works on messages
that are not in the cache. Decisions come from vezina.roles.selector.
A team role that grants any permission (a hand-made role /setup hasn't stripped
yet) is never self-assigned: team roles get access only through overwrites.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from vezina import names
from vezina.cutover.role_guard import dangerous_flags
from vezina.exile import store as exile_store
from vezina.modlog import record
from vezina.nhl.teams import Team
from vezina.onboarding.store import get_profile
from vezina.roles.selector import (
    SelectionChange,
    SelectorMessage,
    get_user_team,
    message_for_team,
    resolve_selection,
    selector_messages,
    selector_refs,
    set_user_team,
)
from vezina.services.emojis import team_emoji, team_from_emoji
from vezina.services.guild import live_text_channel
from vezina.services.refs import format_ref, parse_ref

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina team selector"
EMBED_COLOR = 0x0B1F3A


def guild_emoji(guild: Any, team: Team) -> Any | None:
    return discord.utils.get(guild.emojis, name=team.emoji_name)


def named_team(guild: Any, emoji: Any) -> tuple[Team | None, Any | None]:
    """The team `emoji`'s name says, and that team's own logo emoji in `guild`."""
    team = team_from_emoji(emoji)
    return team, guild_emoji(guild, team) if team is not None else None


def selector_team(guild: Any, emoji: Any) -> Team | None:
    """The team whose logo emoji in `guild` this reaction is. Matched by ID: a
    same-named emoji from another server (Nitro) is not the selector's."""
    team, own = named_team(guild, emoji)
    if own is None or getattr(emoji, "id", None) != own.id:
        return None
    return team


def build_embed(msg: SelectorMessage, guild: Any) -> discord.Embed:
    text = msg.description(lambda t: team_emoji(guild, t.abbrev))
    return discord.Embed(title=msg.title, description=text, colour=EMBED_COLOR)


async def fetch_selector(channel: Any, ref: tuple[int, int] | None) -> Any | None:
    """The stored message if it still exists in `channel`, else None."""
    if ref is None or ref[0] != channel.id:
        return None
    try:
        return await channel.fetch_message(ref[1])
    except discord.NotFound:
        return None


async def add_missing_reactions(message: Any, msg: SelectorMessage, guild: Any) -> None:
    """Add each team's guild emoji as a reaction, matched by ID (see selector_team).
    A same-named reaction of another emoji (a foreign one, or a logo re-uploaded
    since) no longer picks a team, so it is cleared: it would hold one of the
    message's 20 reaction slots for nothing."""
    present = set()
    for reaction in message.reactions:
        _, own = named_team(guild, reaction.emoji)
        if own is not None and getattr(reaction.emoji, "id", None) != own.id:
            await message.clear_reaction(reaction.emoji)
        else:
            present.add(getattr(reaction.emoji, "id", None))
    for team in msg.teams:
        emoji = guild_emoji(guild, team)
        if emoji is not None and emoji.id not in present:
            await message.add_reaction(emoji)


async def ensure_selector_messages(bot: Any, guild: Any) -> str | None:
    """Post the selector messages if missing, refresh their text and reactions."""
    channel = live_text_channel(guild, names.TEAM_SELECT)
    if channel is None:
        return f"Team selector skipped: #{names.TEAM_SELECT} not found"
    posted = 0
    for msg in selector_messages():
        embed = build_embed(msg, guild)
        message = await fetch_selector(channel, parse_ref(await bot.db.kv_get(msg.kv_key)))
        if message is None:
            message = await channel.send(embed=embed)
            await bot.db.kv_set(msg.kv_key, format_ref(channel.id, message.id))
            posted += 1
        elif not message.embeds or message.embeds[0].description != embed.description:
            await message.edit(embed=embed)
        await add_missing_reactions(message, msg, guild)
    return f"Team selector messages posted: {posted}" if posted else None


def grants_permissions(role: Any) -> bool:
    """Whether `role` grants any permission: a team role that does is never
    self-assigned (here or by cogs.onboarding)."""
    return role.permissions.value != 0


def privileged_team_role(guild: Any, team: Team) -> Any | None:
    """`team`'s role (the one apply_roles gives) if it grants any permission, else None."""
    role = discord.utils.get(guild.roles, name=team.name)
    return role if role is not None and grants_permissions(role) else None


async def apply_roles(guild: Any, member: Any, change: SelectionChange) -> None:
    """Swap team roles: take the old one off, then add the new one, each in its
    own (atomic) request. Not filtered by `member.roles`: the member object may
    predate the previous pick's change (a reaction event's snapshot, or a cache
    the gateway hasn't updated yet), and a full role list built from it would
    keep that pick's role or undo another change. The profile, read under the
    member's lock, is the truth; adding a held role or removing one the member
    lacks changes nothing on Discord."""
    if change.remove is not None:
        old = discord.utils.get(guild.roles, name=change.remove.name)
        if old is not None:
            await member.remove_roles(old, reason=REASON)
    if change.add is not None:
        new = discord.utils.get(guild.roles, name=change.add.name)
        if new is None:
            log.warning("team role %r missing; run /setup", change.add.name)
        else:
            await member.add_roles(new, reason=REASON)


async def onboarded(db: Any, user_id: int) -> bool:
    profile = await get_profile(db, user_id)
    return profile is not None and profile.onboarded_at is not None


PICK_LIMIT, PICK_WINDOW = 5, 60.0  # team picks per member per minute


class Roles(commands.Cog):
    setup_steps = ((10, ensure_selector_messages),)  # run by /setup, see cogs.setup.collect_steps

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        # one reaction at a time per member: two quick picks both read "no team"
        # before either wrote, and the member kept two team roles
        # (entries live only while a reaction is being handled, see handle_reaction)
        self.locks: dict[int, asyncio.Lock] = {}
        self.lock_users: dict[int, int] = {}  # member -> handlers holding/awaiting the lock
        self.picks: dict[int, list[float]] = {}  # member -> recent team picks (monotonic)
        self.picks_swept = 0.0  # when stale `picks` entries were last dropped

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self.handle_reaction(payload, added=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self.handle_reaction(payload, added=False)

    async def handle_reaction(self, payload: Any, added: bool) -> None:
        uid = payload.user_id
        lock = self.locks.setdefault(uid, asyncio.Lock())
        self.lock_users[uid] = self.lock_users.get(uid, 0) + 1
        try:
            async with lock:
                await self._handle_reaction(payload, added)
        finally:
            # drop the lock once nobody holds or awaits it, so one entry per
            # member who ever reacted anywhere doesn't pile up
            self.lock_users[uid] -= 1
            if not self.lock_users[uid]:
                del self.lock_users[uid], self.locks[uid]

    async def _handle_reaction(self, payload: Any, added: bool) -> None:
        if payload.guild_id is None:
            return
        msg = (await selector_refs(self.bot.db)).get(payload.message_id)
        guild = self.bot.get_guild(payload.guild_id)
        if msg is None or guild is None:
            return
        member = payload.member or guild.get_member(payload.user_id)
        if member is None or member.bot:
            return
        team = selector_team(guild, payload.emoji)
        if team is None or team not in msg.teams:
            if added:
                await self.remove_reaction(
                    guild, payload.channel_id, payload.message_id, payload.emoji, member
                )
            return
        if added and (
            not await onboarded(self.bot.db, member.id)
            or await exile_store.is_exiled(self.bot.db, member.id)
        ):
            # a team role grants view access past Unverified's deny (and the
            # Exiled role's): no team before the age question is answered, and
            # none for an exiled member
            await self.remove_reaction(
                guild, payload.channel_id, payload.message_id, payload.emoji, member
            )
            return
        if added and self.too_fast(member.id):
            # toggling teams in a loop costs role edits and audit-log entries for
            # the whole bot; ignore the pick and take the reaction back
            await self.remove_reaction(
                guild, payload.channel_id, payload.message_id, payload.emoji, member
            )
            return
        if added and (privileged := privileged_team_role(guild, team)) is not None:
            # self-assigning it would hand its permissions to any member
            await self.remove_reaction(
                guild, payload.channel_id, payload.message_id, payload.emoji, member
            )
            self.refuse_privileged(member, privileged)
            return
        current = await get_user_team(self.bot.db, member.id)
        change = resolve_selection(current, team, added)
        await apply_roles(guild, member, change)
        if change.team != current:
            await set_user_team(self.bot.db, member.id, change.team)
        if added and change.remove is not None:
            await self.remove_old_reaction(guild, change.remove, member)

    def refuse_privileged(self, member: Any, role: Any) -> None:
        """Warn (log and #mod-log) that `role` was not given to `member`."""
        flags = dangerous_flags(role.permissions)
        what = f"dangerous permissions ({', '.join(flags)})" if flags else "permissions"
        log.warning("not giving team role %r to %s: it grants %s", role.name, member.id, what)
        record(
            self.bot,
            "team_role_refused",
            f"⚠️ {member.mention} picked {role.name}, but its role grants {what}; "
            "not given. Run /setup to strip team role permissions.",
            user_id=member.id,
            role_id=role.id,
            flags=flags,
        )

    def too_fast(self, user_id: int) -> bool:
        """True once a member made PICK_LIMIT team picks within PICK_WINDOW seconds."""
        now = time.monotonic()
        if now - self.picks_swept >= PICK_WINDOW:  # forget members with no recent pick
            self.picks = {u: ts for u, ts in self.picks.items() if now - ts[-1] < PICK_WINDOW}
            self.picks_swept = now
        recent = [t for t in self.picks.get(user_id, []) if now - t < PICK_WINDOW]
        if len(recent) >= PICK_LIMIT:
            self.picks[user_id] = recent
            return True
        self.picks[user_id] = [*recent, now]
        return False

    async def remove_old_reaction(self, guild: Any, old: Team, member: Any) -> None:
        """Drop the member's reaction for their previous team (on either message)."""
        ref = parse_ref(await self.bot.db.kv_get(message_for_team(old).kv_key))
        emoji = guild_emoji(guild, old)
        if ref is not None and emoji is not None:
            await self.remove_reaction(guild, ref[0], ref[1], emoji, member)

    async def remove_reaction(
        self, guild: Any, channel_id: int, message_id: int, emoji: Any, member: Any
    ) -> None:
        channel = guild.get_channel(channel_id)
        if channel is None:
            return
        try:
            await channel.get_partial_message(message_id).remove_reaction(emoji, member)
        except discord.HTTPException as exc:
            log.warning("could not remove reaction %s: %s", emoji, exc)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Roles(bot))
