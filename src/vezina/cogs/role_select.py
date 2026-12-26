"""Opt-in reaction roles in #role-select (like #team-select, cogs.roles).

Posts/repairs the one message listing the opt-in roles (a /setup step) and
turns reactions on it into roles: adding a role's emoji gives the role,
removing it takes the role off. Raw reaction events are used so it works on a
message that is not in the cache. The table and text come from
vezina.roles.role_select.

A member who holds a role without its reaction (given before #role-select, or
by a moderator) keeps it. A reaction the bot takes back (refused, or cleared
by /setup) is remembered so its remove event changes no role. A role that
grants any permission is never handed out: its reaction is taken back and
#mod-log warned. Nor is it taken off on a removed reaction. /setup also
removes the table reactions of members who don't hold the role (reset by
exile or /debug wipe-user), so a reaction means the role. Discord errors are
logged, not raised.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from vezina import names
from vezina.cogs.roles import fetch_selector, grants_permissions, onboarded
from vezina.cutover.role_guard import dangerous_flags
from vezina.exile import store as exile_store
from vezina.modlog import record
from vezina.posts import link_channels
from vezina.roles.role_select import (
    KV_KEY,
    TITLE,
    OptInRole,
    description,
    entry_for,
    opt_in_roles,
    reaction_repairs,
)
from vezina.services.guild import live_text_channel, live_text_channels
from vezina.services.locks import KeyedLocks
from vezina.services.pick_limit import PickLimit
from vezina.services.refs import format_ref, parse_ref

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina role select"
EMBED_COLOR = 0x0B1F3A
PICK_LIMIT, PICK_WINDOW = 5, 60.0  # role picks per member per minute (own budget)
TAKEN_BACK_CAP = 1000  # taken-back reactions remembered until their remove event
COG_NAME = "RoleSelect"


def build_embed(entries: tuple[OptInRole, ...], guild: Any) -> discord.Embed:
    channel_ids = {c.name: c.id for c in live_text_channels(guild)}
    text = link_channels(description(entries), channel_ids.get)
    return discord.Embed(title=TITLE, description=text, colour=EMBED_COLOR)


async def ensure_role_select_message(bot: Any, guild: Any) -> str | None:
    """/setup step: post the #role-select message if missing, refresh its
    text, add the table's reactions, clear any others and take back the
    reactions of members without the role."""
    channel = live_text_channel(guild, names.ROLE_SELECT)
    if channel is None:
        return f"Role select skipped: #{names.ROLE_SELECT} not found"
    entries = opt_in_roles(bot.config.roles)
    embed = build_embed(entries, guild)
    message = await fetch_selector(channel, parse_ref(await bot.db.kv_get(KV_KEY)))
    posted = message is None
    if message is None:
        message = await channel.send(embed=embed)
        await bot.db.kv_set(KV_KEY, format_ref(channel.id, message.id))
    elif not message.embeds or (message.embeds[0].title, message.embeds[0].description) != (
        embed.title,
        embed.description,
    ):
        await message.edit(embed=embed)
    missing, stray = reaction_repairs(entries, (r.emoji for r in message.reactions))
    for emoji in stray:  # a clear fires no per-member remove events: no roles change
        await message.clear_reaction(emoji)
    await remove_reactions_without_role(bot, guild, message, entries)
    for emoji in missing:
        await message.add_reaction(emoji)
    return "Role select message posted" if posted else None


async def remove_reactions_without_role(
    bot: Any, guild: Any, message: Any, entries: tuple[OptInRole, ...]
) -> None:
    """Take back each table reaction whose member doesn't hold its role (the
    role was reset by exile or /debug wipe-user, or they left), remembered so
    the remove events change no role. Bots' reactions stay."""
    cog = bot.get_cog(COG_NAME)
    for reaction in message.reactions:
        entry = entry_for(entries, reaction.emoji)
        role = discord.utils.get(guild.roles, name=entry.role) if entry is not None else None
        if role is None:
            continue
        async for user in reaction.users():
            member = guild.get_member(user.id)
            if user.bot or (member is not None and role in member.roles):
                continue
            if isinstance(cog, RoleSelect):
                cog.remember_take_back(user.id, reaction.emoji)
            try:
                await message.remove_reaction(reaction.emoji, user)
            except discord.HTTPException as exc:
                if isinstance(cog, RoleSelect):
                    cog.forget_take_back(user.id, reaction.emoji)
                log.warning("could not remove reaction %s of %s: %s", reaction.emoji, user.id, exc)


class RoleSelect(commands.Cog):
    setup_steps = ((11, ensure_role_select_message),)  # run by /setup, see cogs.setup

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        # one reaction at a time per member (a member's lock lives only while
        # a reaction of theirs is being handled)
        self.locks = KeyedLocks[int]()
        self.picks = PickLimit(PICK_LIMIT, PICK_WINDOW)
        # (user_id, emoji) of reactions the bot removed, oldest first: their
        # remove event changes no role (an insertion-ordered set, capped)
        self.taken_back: dict[tuple[int, str], None] = {}

    def remember_take_back(self, user_id: int, emoji: object) -> None:
        """Note that the bot is removing this reaction."""
        key = (user_id, str(emoji))
        self.taken_back.pop(key, None)
        self.taken_back[key] = None
        while len(self.taken_back) > TAKEN_BACK_CAP:
            del self.taken_back[next(iter(self.taken_back))]

    def forget_take_back(self, user_id: int, emoji: object) -> bool:
        """Drop the note for this reaction; whether there was one."""
        key = (user_id, str(emoji))
        if key not in self.taken_back:
            return False
        del self.taken_back[key]
        return True

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self.handle_reaction(payload, added=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self.handle_reaction(payload, added=False)

    async def handle_reaction(self, payload: Any, added: bool) -> None:
        async with self.locks(payload.user_id):
            await self._handle_reaction(payload, added)

    async def _handle_reaction(self, payload: Any, added: bool) -> None:
        if payload.guild_id is None:
            return
        ref = parse_ref(await self.bot.db.kv_get(KV_KEY))
        guild = self.bot.get_guild(payload.guild_id)
        if ref is None or ref[1] != payload.message_id or guild is None:
            return
        # an add means any earlier take-back of this reaction is done (its
        # remove event may have been missed); a remove may be the take-back's
        if self.forget_take_back(payload.user_id, payload.emoji) and not added:
            return
        member = payload.member or guild.get_member(payload.user_id)
        if member is None or member.bot:
            return
        entry = entry_for(opt_in_roles(self.bot.config.roles), payload.emoji)
        role = discord.utils.get(guild.roles, name=entry.role) if entry is not None else None
        if not added:
            if role is not None and not grants_permissions(role):
                await self.change_role(member, role, added=False)
            return
        if entry is None:  # not a table emoji
            await self.take_back(guild, payload, member)
            return
        if role is None:
            log.warning("opt-in role %r missing; run /setup", entry.role)
            await self.take_back(guild, payload, member)
            return
        if not await onboarded(self.bot.db, member.id) or await exile_store.is_exiled(
            self.bot.db, member.id
        ):
            # an opt-in role grants view access past Unverified's deny (and the
            # Exiled role's): none before onboarding is finished, none in exile
            await self.take_back(guild, payload, member)
            return
        if self.picks.too_fast(member.id):
            await self.take_back(guild, payload, member)
            return
        if grants_permissions(role):  # self-assigning it would hand them to any member
            await self.take_back(guild, payload, member)
            self.refuse_privileged(member, role)
            return
        await self.change_role(member, role, added=True)

    async def change_role(self, member: Any, role: Any, added: bool) -> None:
        """Add or remove `role`, one atomic request (not a full role list from a
        possibly stale member object); adding a held role or removing one the
        member lacks changes nothing on Discord."""
        try:
            if added:
                await member.add_roles(role, reason=REASON)
            else:
                await member.remove_roles(role, reason=REASON)
        except discord.HTTPException as exc:
            what = "give" if added else "take off"
            log.warning("could not %s opt-in role %r for %s: %s", what, role.name, member.id, exc)

    def refuse_privileged(self, member: Any, role: Any) -> None:
        """Warn (log and #mod-log) that `role` was not given to `member`."""
        flags = dangerous_flags(role.permissions)
        what = f"dangerous permissions ({', '.join(flags)})" if flags else "permissions"
        log.warning("not giving opt-in role %r to %s: it grants %s", role.name, member.id, what)
        record(
            self.bot,
            "opt_in_role_refused",
            f"⚠️ {member.mention} picked {role.name} in #{names.ROLE_SELECT}, but the role "
            f"grants {what}; not given. Remove them (Server Settings → Roles).",
            user_id=member.id,
            role_id=role.id,
            flags=flags,
        )

    async def take_back(self, guild: Any, payload: Any, member: Any) -> None:
        """Remove the member's reaction (logged if it fails), remembered so its
        remove event changes no role."""
        channel = guild.get_channel(payload.channel_id)
        if channel is None:
            return
        self.remember_take_back(member.id, payload.emoji)
        try:
            await channel.get_partial_message(payload.message_id).remove_reaction(
                payload.emoji, member
            )
        except discord.HTTPException as exc:
            self.forget_take_back(member.id, payload.emoji)
            log.warning("could not remove reaction %s: %s", payload.emoji, exc)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(RoleSelect(bot))
