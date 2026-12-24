"""/teammod: fans vote in moderators for their team's category.

A nomination posts a poll with Approve/Reject buttons in the team's general
channel; votes are stored in the database (nomination_votes), not as reactions,
because team moderators hold manage_messages in their category and could
remove reactions. A deleted poll is reposted. A 5-minute loop closes due polls,
counting only established voters (onboarded, account and membership age, see
voting.vote_counts) who held the team role before the poll opened (not bots,
not the nominee). Polls close at midnight (teammods.poll_timezone) ending the
day after they open. Passing grants manage_messages/manage_threads overwrites
on the team category and its channels (plus view_channel for a cross-team
moderator, see set_mod_overwrites), and the cosmetic Team Moderator role
(roles.team_moderator, no permissions). Server moderators can veto, appoint
(no vote), remove, list.
An elected moderator, or one appointed for the team whose role they hold, is
fan-bound: revoked when they drop the team role. Server moderators may also
appoint a member for a team whose role they don't hold (team roles are one per
member): such a cross-team moderator keeps the team through team-role changes,
so one member can moderate several teams. Every team moderator who leaves the
server is revoked; one who is exiled is revoked of every team for good
(revoke_exiled, called by cogs.exile and /setup), and no grant path makes an
exiled member a moderator. Unless teammods.minors_can_moderate, a minor can't
be nominated, elected (re-checked when the poll closes) or appointed, and a
team moderator found out to be one (the minor role added later) loses every
team: on that role change, on startup and by /setup (revoke_minor_mods).
Decisions live in vezina.teammods.voting; persistence in vezina.teammods.store.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.bot import bot_of
from vezina.exile import store as exile_store
from vezina.exile.locks import exile_lock
from vezina.nhl.teams import BY_ABBREV, TEAMS, Team, find_team
from vezina.permissions import MODERATOR, moderator_only
from vezina.roles.selector import get_user_team
from vezina.services.choices import team_autocomplete
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.replies import reply
from vezina.services.text import join_lines
from vezina.teammods import store
from vezina.teammods.channels import holds_team, team_channels
from vezina.teammods.mutes import set_member_overwrite
from vezina.teammods.voting import (
    NO,
    YES,
    Standing,
    failure_reason,
    nomination_error,
    nominee_error,
    poll_closes_at,
    standing_error,
    tally,
    vote_counts,
)

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina team moderator"
MOD_PERMS = ("manage_messages", "manage_threads")


async def member_team(db: Any, member: Any) -> Team | None:
    """The member's team: their stored pick if they hold its role, else any team role held."""
    stored = BY_ABBREV.get(await get_user_team(db, member.id) or "")
    if stored is not None and holds_team(member, stored):
        return stored
    return next((t for t in TEAMS if holds_team(member, t)), None)


def poll_embed(team: Team, nom: store.Nomination):
    closes = int(datetime.fromisoformat(nom.closes_at).timestamp())
    text = (
        f"<@{nom.nominator_id}> nominated <@{nom.nominee_id}> as a {team.name} moderator.\n"
        f"{team.name} fans: press {YES} Approve or {NO} Reject (you can change your vote).\n"
        f"Poll closes <t:{closes}:f> (<t:{closes}:R>)."
    )
    embed = discord.Embed(title="Team moderator nomination", description=text, colour=team.color)
    return embed.set_footer(text=f"Nomination #{nom.id}")


class VoteButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"teammod:vote:(?P<choice>yes|no):(?P<id>\d+)",
):
    """Persistent Approve/Reject button; the custom_id carries the nomination id."""

    def __init__(self, approve: bool, nomination_id: int) -> None:
        choice = "yes" if approve else "no"
        super().__init__(
            discord.ui.Button(
                label="Approve" if approve else "Reject",
                emoji=YES if approve else NO,
                style=discord.ButtonStyle.success if approve else discord.ButtonStyle.danger,
                custom_id=f"teammod:vote:{choice}:{nomination_id}",
            )
        )
        self.approve, self.nomination_id = approve, nomination_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> VoteButton:
        return cls(match["choice"] == "yes", int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_vote(bot_of(interaction), interaction, self.nomination_id, self.approve)


def vote_view(nomination_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(VoteButton(True, nomination_id))
    view.add_item(VoteButton(False, nomination_id))
    return view


async def vote_error(bot: Any, voter: Any, team: Team, nom: store.Nomination) -> str | None:
    """Why `voter`'s vote wouldn't count, or None. Re-checked when the poll closes."""
    if getattr(voter, "bot", False):
        return "Bots can't vote."
    if voter.id == nom.nominee_id:
        return "You can't vote on your own nomination."
    if not holds_team(voter, team):
        return f"Only {team.name} fans can vote."
    s = await standing_of(bot.db, voter)
    if error := standing_error(s, bot.config.teammods, "You"):
        return error
    opened = datetime.fromisoformat(nom.created_at) if nom.created_at else None
    if not vote_counts(s, team.abbrev, bot.config.teammods, opened):
        return f"Only fans who picked the {team.name} before the poll opened can vote."
    return None


async def handle_vote(
    bot: Any, interaction: discord.Interaction, nomination_id: int, approve: bool
) -> None:
    nom = await store.get_nomination(bot.db, nomination_id)
    if nom is None or nom.status != store.OPEN:
        return await reply(interaction, "This poll is closed.")
    team = BY_ABBREV[nom.team]
    if error := await vote_error(bot, interaction.user, team, nom):
        return await reply(interaction, error)
    if not await store.cast_vote(bot.db, nom.id, interaction.user.id, approve):
        return await reply(interaction, "This poll is closed.")
    choice = f"{YES} approve" if approve else f"{NO} reject"
    await reply(interaction, f"Vote recorded: {choice}. You can change it until the poll closes.")


async def repost_poll(bot: Any, nom: store.Nomination) -> None:
    """Post a deleted poll again (votes live in the database, so none are lost)."""
    channel: Any = bot.get_channel(nom.channel_id) if nom.channel_id else None
    if channel is None:
        return
    log.warning("poll of nomination #%d was deleted; reposting", nom.id)
    message = await channel.send(
        f"The poll for nomination #{nom.id} was deleted; votes are kept. Vote here:",
        embed=poll_embed(BY_ABBREV[nom.team], nom),
        view=vote_view(nom.id),
    )
    await store.set_poll_message(bot.db, nom.id, channel.id, message.id)


def mod_overwrite(
    current: discord.PermissionOverwrite, grant: bool, fan_bound: bool = True
) -> discord.PermissionOverwrite:
    """A copy of `current` with the team-mod flags granted (True) or cleared (None).
    A cross-team grant (not `fan_bound`) also allows view_channel: the team
    category shows only to the team role (layout.spec), which they don't hold.
    Only view: posting comes from @everyone, so the read-only feed stays
    read-only. Every other case clears a view_channel allow (a deny is kept): a
    member allow beats the Exiled role's deny."""
    overwrite = discord.PermissionOverwrite.from_pair(*current.pair())
    overwrite.update(**dict.fromkeys(MOD_PERMS, True if grant else None))
    if grant and not fan_bound:
        overwrite.view_channel = True
    elif overwrite.view_channel:
        overwrite.view_channel = None
    return overwrite


async def set_mod_overwrites(
    guild: Any, team: Team, member: Any, grant: bool, fan_bound: bool = True
) -> None:
    """Grant or clear (see mod_overwrite) the team-mod flags for `member` across
    the category; channels already set that way are skipped."""
    for target in team_channels(guild, team):
        overwrite = mod_overwrite(target.overwrites_for(member), grant, fan_bound)
        await set_member_overwrite(
            target, member, None if overwrite.is_empty() else overwrite, REASON
        )


def team_mod_role(guild: Any, config: Any) -> Any:
    """The cosmetic Team Moderator role (created by /setup), or None."""
    return discord.utils.get(getattr(guild, "roles", []), name=config.roles.team_moderator)


async def sync_team_mod_role(db: Any, guild: Any, member: Any, config: Any) -> None:
    """Give `member` the Team Moderator role while they moderate any team and take it
    away once they moderate none. A no-op for a User who left the server."""
    role = team_mod_role(guild, config)
    if role is None or not hasattr(member, "add_roles") or guild.get_member(member.id) is None:
        return
    wanted = await store.is_any_team_mod(db, member.id)
    held = any(r.id == role.id for r in member.roles)
    try:
        if wanted and not held:
            await member.add_roles(role, reason=REASON)
        elif held and not wanted:
            await member.remove_roles(role, reason=REASON)
    except discord.HTTPException:
        log.exception("updating the Team Moderator role of %s failed", member.id)


async def grant_team_mod(
    bot: Any, guild: Any, member: Any, team: Team, fan_bound: bool = True
) -> bool:
    """Make `member` `team`'s moderator: the row (see store.TeamMod.fan_bound),
    category overwrites and role. False (nothing granted) for an exiled member: a
    member overwrite beats the Exiled role's deny. Under exile_lock, so an /exile
    landing meanwhile runs its revoke_exiled after this grant, not before."""
    async with exile_lock(member.id):
        if await exile_store.is_exiled(bot.db, member.id):
            log.warning("not making %s a %s moderator: exiled", member.id, team.abbrev)
            return False
        await store.add_team_mod(bot.db, member.id, team.abbrev, fan_bound)
        await sync_team_mod_role(bot.db, guild, member, bot.config)
        await set_mod_overwrites(guild, team, member, grant=True, fan_bound=fan_bound)
    return True


async def revoke_team_mod(bot: Any, guild: Any, user: Any, team: Team) -> bool:
    """Drop `user` as `team`'s moderator, clear their category overwrites and (if
    they moderate no other team) the Team Moderator role. `user` may be a Member
    or (for someone who left) a User. False if not a mod."""
    if not await store.remove_team_mod(bot.db, user.id, team.abbrev):
        return False
    await sync_team_mod_role(bot.db, guild, user, bot.config)
    try:
        await set_mod_overwrites(guild, team, user, grant=False)
    except discord.HTTPException:
        log.exception("clearing team-mod overwrites of %s for %s failed", user.id, team.abbrev)
    return True


async def clear_departed_overwrites(guild: Any, team: Team, user_id: int) -> None:
    """set_mod_overwrites(grant=False) by user ID, for someone who may not be in
    the server: set_permissions needs a Member/User, so each channel holding
    team-mod flags (or a view_channel allow) for them has its overwrites
    rewritten with the user addressed as a discord.Object."""
    gone = discord.Object(user_id, type=discord.User)
    for target in team_channels(guild, team):
        current = target.overwrites_for(gone)
        overwrite = mod_overwrite(current, grant=False)
        if overwrite == current:
            continue
        overwrites = {k: v for k, v in target.overwrites.items() if k.id != user_id}
        if not overwrite.is_empty():
            overwrites[gone] = overwrite
        await target.edit(overwrites=overwrites, reason=REASON)


async def revoke_departed_mods(bot: Any, guild: Any) -> int:
    """Revoke team mods who left the server while the bot was offline
    (on_member_remove never ran); otherwise a rejoin plus the team role would make
    them a mod again without an election. Skipped until the member list is
    complete, or mods who are present would be revoked."""
    if not getattr(guild, "chunked", False):
        return 0
    revoked = 0
    for mod in await store.all_team_mods(bot.db):
        if guild.get_member(mod.user_id) is not None:
            continue
        if not await store.remove_team_mod(bot.db, mod.user_id, mod.team):
            continue
        revoked += 1
        log.info("revoked %s as %s moderator: left the server", mod.user_id, mod.team)
        try:
            await clear_departed_overwrites(guild, BY_ABBREV[mod.team], mod.user_id)
        except discord.HTTPException:
            log.exception("clearing team-mod overwrites of %s for %s failed", mod.user_id, mod.team)
    return revoked


async def revoke_exiled(bot: Any, guild: Any, user_id: int) -> int:
    """Exile is absolute: drop `user_id` as moderator of every team, take the
    Team Moderator role, and clear the team-mod flags and view allow of their
    member overwrites in every team category, also where no row is left (an earlier clear failed):
    a member overwrite beats the Exiled role's deny. Returns how many teams they
    moderated."""
    revoked = 0
    for mod in await store.all_team_mods(bot.db):
        if mod.user_id == user_id and await store.remove_team_mod(bot.db, user_id, mod.team):
            revoked += 1
            log.info("revoked %s as %s moderator: exiled", user_id, mod.team)
    member = guild.get_member(user_id)
    if member is not None:
        await sync_team_mod_role(bot.db, guild, member, bot.config)
    for team in TEAMS:
        try:
            if member is not None:
                await set_mod_overwrites(guild, team, member, grant=False)
            else:
                await clear_departed_overwrites(guild, team, user_id)
        except discord.HTTPException:
            log.exception(
                "clearing team-mod overwrites of exiled %s for %s failed", user_id, team.abbrev
            )
    return revoked


async def is_minor(bot: Any, member: Any) -> bool:
    """Whether `member` holds the minor role or their profile says they're a
    minor (also a role a moderator added by hand: cogs.onboarding.mark_minor)."""
    if any(r.name == bot.config.roles.minor for r in member.roles):
        return True
    row = (await store.election_profiles(bot.db, [member.id])).get(member.id)
    return row is not None and bool(row["is_minor"])


async def revoke_minor_mods(bot: Any, guild: Any) -> int:
    """Unless minors may moderate (teammods.minors_can_moderate), revoke every
    team moderator in the server who is a minor (is_minor): one found out after
    their election or appointment, also while the bot was offline. Returns how
    many teams were revoked."""
    if bot.config.teammods.minors_can_moderate:
        return 0
    revoked = 0
    for mod in await store.all_team_mods(bot.db):
        member = guild.get_member(mod.user_id)
        if member is None or not await is_minor(bot, member):
            continue
        if await revoke_team_mod(bot, guild, member, BY_ABBREV[mod.team]):
            revoked += 1
            # never names the minor role, not even in the log
            log.info("revoked %s as %s moderator: no longer eligible", mod.user_id, mod.team)
    return revoked


async def restore_team_mod(bot: Any, guild: Any, member: Any, team: Team, fan_bound: bool) -> bool:
    """Re-apply a kept row's overwrites and role, under exile_lock: False (nothing
    applied) for a member exiled since /setup read the exile list."""
    async with exile_lock(member.id):
        if await exile_store.is_exiled(bot.db, member.id):
            return False
        await set_mod_overwrites(guild, team, member, grant=True, fan_bound=fan_bound)
        await sync_team_mod_role(bot.db, guild, member, bot.config)
    return True


async def restore_overwrites_step(bot: Any, guild: Any) -> str | None:
    """/setup step: revoke exiled mods (and strip their leftover overwrites);
    re-apply team-mod overwrites for cross-team mods and fan-bound mods who still
    hold the team role; revoke fan-bound mods who switched teams, mods who left
    while the bot wasn't watching and minors (revoke_minor_mods)."""
    exiled_ids = await exile_store.exiled_ids(bot.db)
    exiled = 0
    for user_id in sorted(exiled_ids):
        exiled += await revoke_exiled(bot, guild, user_id)
    departed = await revoke_departed_mods(bot, guild)
    ineligible = await revoke_minor_mods(bot, guild)
    restored = revoked = 0
    for mod in await store.all_team_mods(bot.db):
        member, team = guild.get_member(mod.user_id), BY_ABBREV[mod.team]
        if member is None or mod.user_id in exiled_ids:
            continue  # member list incomplete (see revoke_departed_mods), or exiled
        if not mod.fan_bound or holds_team(member, team):
            restored += await restore_team_mod(bot, guild, member, team, mod.fan_bound)
        elif await revoke_team_mod(bot, guild, member, team):
            revoked += 1
    role = team_mod_role(guild, bot.config)
    for holder in list(getattr(role, "members", ())):  # holders who moderate no team
        await sync_team_mod_role(bot.db, guild, holder, bot.config)
    lines = [f"Team moderator permissions restored: {restored}"] if restored else []
    if revoked:
        lines.append(f"Team moderators revoked (left their team): {revoked}")
    if departed:
        lines.append(f"Team moderators revoked (left the server): {departed}")
    if ineligible:
        lines.append(f"Team moderators revoked (no longer eligible): {ineligible}")
    if exiled:
        lines.append(f"Team moderators revoked (exiled): {exiled}")
    return "\n".join(lines) or None


def _days(since: Any, now: datetime) -> float:
    return (now - since).total_seconds() / 86400 if since is not None else 0.0


def standing(member: Any, row: Any, now: datetime) -> Standing:
    """A member's election standing from their Discord account and profile row."""
    since = row["team_since"] if row is not None else None
    return Standing(
        onboarded=row is not None and row["onboarded_at"] is not None,
        is_minor=bool(row["is_minor"]) if row is not None else False,
        account_days=_days(member.created_at, now),
        member_days=_days(getattr(member, "joined_at", None), now),
        team=row["team"] if row is not None else None,
        team_since=datetime.fromisoformat(since) if since else None,
    )


async def standing_of(db: Any, member: Any) -> Standing:
    rows = await store.election_profiles(db, [member.id])
    return standing(member, rows.get(member.id), datetime.now(UTC))


async def reaction_voters(message: Any, emoji: str) -> set[int]:
    """Legacy polls (opened before button votes): IDs of users who reacted `emoji`."""
    reaction = next((r for r in message.reactions if str(r.emoji) == emoji), None)
    if reaction is None:
        return set()
    return {user.id async for user in reaction.users()}


async def eligible_voters(
    bot: Any, voter_ids: set[int], guild: Any, team: Team, nom: store.Nomination
) -> set[int]:
    """The voters who are still members, hold the team role, and pass vote_counts."""
    members = []
    for user_id in sorted(voter_ids):
        member = guild.get_member(user_id)
        if member is None or member.bot or member.id == nom.nominee_id:
            continue
        if holds_team(member, team):
            members.append(member)
    rows = await store.election_profiles(bot.db, [m.id for m in members])
    now = datetime.now(UTC)
    opened = datetime.fromisoformat(nom.created_at) if nom.created_at else None
    cfg = bot.config.teammods
    return {
        m.id
        for m in members
        if vote_counts(standing(m, rows.get(m.id), now), team.abbrev, cfg, opened)
    }


async def _current_status(bot: Any, nom: store.Nomination) -> str:
    current = await store.get_nomination(bot.db, nom.id)
    return current.status if current else nom.status


async def drop_buttons(bot: Any, nom: store.Nomination, message: Any = None) -> None:
    """Remove the vote buttons from a closed button poll (best effort)."""
    if not nom.vote_buttons:
        return
    try:
        if message is None:
            channel: Any = bot.get_channel(nom.channel_id) if nom.channel_id else None
            if channel is None or nom.message_id is None:
                return
            message = await channel.fetch_message(nom.message_id)
        await message.edit(view=None)
    except discord.HTTPException:
        log.info("could not remove the buttons of nomination #%d's poll", nom.id)


async def close_nomination(bot: Any, nom: store.Nomination) -> str:
    """Count a due poll, apply the result, announce it; returns the new status.
    The status is claimed (open -> result) before anything is granted, so a veto
    that lands while the votes are being counted wins and nothing is applied."""
    team = BY_ABBREV[nom.team]
    channel = bot.get_channel(nom.channel_id) if nom.channel_id else None
    if channel is None:
        if not await store.set_status(bot.db, nom.id, "failed"):
            return await _current_status(bot, nom)
        return "failed"
    try:
        message = await channel.fetch_message(nom.message_id)
    except discord.NotFound:
        message = None
    if nom.vote_buttons:
        yes_ids, no_ids = await store.votes(bot.db, nom.id)
    elif message is not None:
        yes_ids, no_ids = await reaction_voters(message, YES), await reaction_voters(message, NO)
    else:  # a legacy reaction poll whose message is gone: its votes went with it
        if not await store.set_status(bot.db, nom.id, "failed"):
            return await _current_status(bot, nom)
        await channel.send(f"Nomination #{nom.id} failed: the poll message was deleted.")
        return "failed"
    guild = channel.guild
    yes = await eligible_voters(bot, yes_ids, guild, team, nom)
    no = await eligible_voters(bot, no_ids, guild, team, nom)
    min_turnout = bot.config.teammods.min_turnout
    outcome = tally(yes, no, min_turnout)
    nominee = guild.get_member(nom.nominee_id)
    # an exiled nominee, or one no longer eligible (e.g. a minor role added during
    # the poll), fails like one who left the team: neither reason is announced
    nominee_ok = (
        nominee is not None
        and holds_team(nominee, team)
        and not await exile_store.is_exiled(bot.db, nominee.id)
        and nominee_error(await standing_of(bot.db, nominee), bot.config.teammods) is None
    )
    passed = outcome.passed and nominee_ok
    status = "passed" if passed else "failed"
    if not await store.set_status(bot.db, nom.id, status):  # vetoed meanwhile
        return await _current_status(bot, nom)
    await store.clear_votes(bot.db, nom.id)
    if message is not None:
        await drop_buttons(bot, nom, message)
    note = ""
    if passed and nominee is not None:
        try:
            if not await grant_team_mod(bot, guild, nominee, team):
                # exiled since nominee_ok was checked: fails like above, unannounced
                await store.set_status(bot.db, nom.id, "failed", current="passed")
                passed, status, nominee_ok = False, "failed", False
        except discord.HTTPException:  # the status is claimed: still announce the result
            log.exception("granting team-mod overwrites of %s for %s failed", nominee.id, nom.team)
            # posted in the team channel: fans can't fix it, server mods rerun /setup
            note = (
                " Their moderator permissions couldn't be set yet; "
                "a server moderator will finish it."
            )
    if passed:
        verdict = f"<@{nom.nominee_id}> is now a {team.name} moderator!{note}"
    else:
        cast = len(set(yes_ids) | set(no_ids))
        verdict = "Not elected: " + failure_reason(outcome, min_turnout, cast, nominee_ok)
    await channel.send(
        f"Nomination #{nom.id} {status} ({YES} {outcome.yes} / {NO} {outcome.no}). {verdict}"
    )
    return status


def appoint_error(member: Any, team: Team | None, s: Standing, config: Any) -> str | None:
    """Why a server moderator can't appoint `member` for `team`. The election's
    account/membership-age guards are skipped (they are anti-alt guards for votes).
    A team whose role `member` doesn't hold is allowed: a cross-team appointment."""
    if getattr(member, "bot", False):
        return "Bots can't be team moderators."
    if team is None:
        return f"{member} has no team role; pick the team."
    if not s.onboarded:
        # a cross-team grant's member view allow would beat the Unverified role's deny
        return f"{member} must finish onboarding first."
    if s.is_minor and not config.teammods.minors_can_moderate:
        return "They can't be a team moderator."  # never names the minor role
    return None


class TeamMods(commands.Cog):
    setup_steps = ((40, restore_overwrites_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="teammod",
        description="Manage team moderators (server moderators)",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(VoteButton)
        self.close_polls.start()

    async def cog_unload(self) -> None:
        self.close_polls.cancel()
        self.bot.remove_dynamic_items(VoteButton)

    @app_commands.command(name="nominate", description="Nominate a fellow fan as team moderator")
    @app_commands.guild_only()
    @app_commands.describe(member="The fan to nominate")
    async def nominate(self, interaction: discord.Interaction, member: discord.Member) -> None:
        db = self.bot.db
        team = await member_team(db, interaction.user)
        error = nomination_error(
            team,
            nominator_id=interaction.user.id,
            nominee_id=member.id,
            nominee_is_bot=member.bot,
            nominee_on_team=team is not None and holds_team(member, team),
            nominee_is_mod=team is not None and await store.is_team_mod(db, member.id, team.abbrev),
            nominee_has_open=await store.has_open_nomination(db, member.id),
        )
        cfg = self.bot.config.teammods
        if not error:
            error = standing_error(await standing_of(db, interaction.user), cfg, "You")
        if not error:
            error = nominee_error(await standing_of(db, member), cfg)
        if not error and await exile_store.is_exiled(db, member.id):
            error = "They can't be a team moderator."  # never names the exile
        if not error and await store.open_nominations_by(db, interaction.user.id) >= (
            cfg.max_open_per_nominator
        ):
            error = "Your earlier nomination is still open; wait for it to close."
        # nomination_error refuses a missing team; /nominate is guild-only
        if error or team is None or interaction.guild is None:
            return await reply(interaction, error or "Use this in the server.")
        channel_name = names.team_channel(team, "general")
        channel = live_text_channel(interaction.guild, channel_name)
        if channel is None:
            return await reply(interaction, f"#{channel_name} not found; ask a moderator.")
        closes = poll_closes_at(datetime.now(UTC), cfg.poll_timezone)
        try:
            nom_id = await store.create_nomination(
                db, team.abbrev, member.id, interaction.user.id, closes
            )
        except sqlite3.IntegrityError:  # a concurrent nomination of the same member won
            return await reply(interaction, "They already have an open nomination.")
        nom = await store.get_nomination(db, nom_id)
        assert nom is not None  # just created
        try:
            message = await channel.send(embed=poll_embed(team, nom), view=vote_view(nom_id))
        except discord.HTTPException:
            # no poll to vote in: don't leave the nominee (and the nominator's slot)
            # blocked by an open nomination until it fails at the close
            log.exception("posting the poll of nomination #%d failed", nom_id)
            await store.set_status(db, nom_id, "failed")
            return await reply(interaction, f"Couldn't post the poll in {channel.mention}.")
        await store.set_poll_message(db, nom_id, channel.id, message.id)
        await reply(interaction, f"Nomination #{nom_id} posted in {channel.mention}.")

    @group.command(name="veto", description="Veto an open nomination (server moderators)")
    @app_commands.describe(nomination_id="Number shown in the poll footer")
    @moderator_only()
    async def veto(self, interaction: discord.Interaction, nomination_id: int) -> None:
        nom = await store.get_nomination(self.bot.db, nomination_id)
        if nom is None or not await store.set_status(self.bot.db, nom.id, "vetoed"):
            return await reply(interaction, f"No open nomination #{nomination_id}.")
        # dropping the buttons and the notice can outlast the 3 s deadline
        await interaction.response.defer(ephemeral=True)
        await store.clear_votes(self.bot.db, nom.id)
        await drop_buttons(self.bot, nom)
        # the team text channel the poll was posted in
        channel: Any = self.bot.get_channel(nom.channel_id) if nom.channel_id else None
        if channel is not None:
            await channel.send(f"Nomination #{nom.id} was vetoed by the server moderators.")
        await reply(interaction, f"Nomination #{nom.id} vetoed.")

    @group.command(
        name="appoint", description="Make a fan a team moderator without a vote (server moderators)"
    )
    @app_commands.describe(
        member="The fan to appoint",
        team="Default: their team role. Another team: kept when they change team role",
    )
    @app_commands.autocomplete(team=team_autocomplete)
    @moderator_only()
    async def appoint(
        self, interaction: discord.Interaction, member: discord.Member, team: str | None = None
    ) -> None:
        db, guild = self.bot.db, interaction.guild
        picked = find_team(team) if team else await member_team(db, member)
        if team and picked is None:
            return await reply(interaction, f"Unknown team {team!r}.")
        if error := appoint_error(member, picked, await standing_of(db, member), self.bot.config):
            return await reply(interaction, error)
        if await exile_store.is_exiled(db, member.id):
            return await reply(interaction, f"{member} is exiled; exiled members can't moderate.")
        assert picked is not None  # appoint_error refuses a missing team
        if await store.is_team_mod(db, member.id, picked.abbrev):
            return await reply(interaction, f"{member} is already a {picked.name} moderator.")
        # cross-team: a team whose role they don't hold, kept through team-role changes
        fan_bound = holds_team(member, picked)
        # the role, overwrites and announcement below can outlast the 3 s deadline
        await interaction.response.defer(ephemeral=True)
        note = "" if fan_bound else " Cross-team: kept when they change team role."
        try:
            if not await grant_team_mod(self.bot, guild, member, picked, fan_bound):
                # exiled since the check above
                return await reply(
                    interaction, f"{member} is exiled; exiled members can't moderate."
                )
        except discord.HTTPException:
            log.exception(
                "granting team-mod overwrites of %s for %s failed", member.id, picked.abbrev
            )
            note += " Setting their channel permissions failed; run /setup to retry."
        nom = await store.open_nomination_of(db, member.id)
        closed = (
            nom is not None
            and nom.team == picked.abbrev
            and await store.set_status(db, nom.id, "appointed")
        )
        if nom is not None and closed:
            await store.clear_votes(db, nom.id)
            await drop_buttons(self.bot, nom)
        general = live_text_channel(guild, names.team_channel(picked, "general")) if guild else None
        if general is not None:
            await general.send(
                f"{member.mention} was appointed a {picked.name} moderator by the server "
                "moderators." + (f" Nomination #{nom.id} is closed." if nom and closed else "")
            )
        await reply(interaction, f"Appointed {member} as a {picked.name} moderator.{note}")

    @group.command(name="remove", description="Remove a team moderator (server moderators)")
    @app_commands.describe(member="The team moderator", team="Their team")
    @app_commands.autocomplete(team=team_autocomplete)
    @moderator_only()
    async def remove(
        self, interaction: discord.Interaction, member: discord.User, team: str
    ) -> None:
        # discord.User (not Member) so a mod who left the server can still be removed
        picked = find_team(team)
        if picked is None:
            return await reply(interaction, f"Unknown team {team!r}.")
        await interaction.response.defer(ephemeral=True)  # role and overwrite edits follow
        if not await revoke_team_mod(self.bot, interaction.guild, member, picked):
            return await reply(interaction, f"{member} is not a {picked.name} moderator.")
        await reply(interaction, f"Removed {member} as a {picked.name} moderator.")

    async def _poll_deleted(self, message_ids: Any) -> None:
        for message_id in message_ids:
            nom = await store.open_nomination_for_message(self.bot.db, message_id)
            if nom is not None and nom.vote_buttons:
                try:
                    await repost_poll(self.bot, nom)
                except discord.HTTPException:
                    log.exception("reposting the poll of nomination #%d failed", nom.id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """A team moderator (manage_messages) deleting a poll can't end the vote."""
        await self._poll_deleted([payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self._poll_deleted(payload.message_ids)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """A fan-bound team moderator who drops the team role (switches teams) stops
        being one; cross-team moderators keep their teams. One who gets the minor
        role loses every team unless minors may moderate (revoke_minor_mods)."""
        if {r.id for r in before.roles} == {r.id for r in after.roles}:
            return
        mods = [m for m in await store.all_team_mods(self.bot.db) if m.user_id == after.id]
        if not mods:
            return
        if not self.bot.config.teammods.minors_can_moderate and await is_minor(self.bot, after):
            for mod in mods:
                await revoke_team_mod(self.bot, after.guild, after, BY_ABBREV[mod.team])
            # never names the minor role, not even in the log
            log.info("revoked %s as moderator of every team: no longer eligible", after.id)
            return
        for mod in mods:
            team = BY_ABBREV[mod.team]
            if mod.fan_bound and not holds_team(after, team):
                await revoke_team_mod(self.bot, after.guild, after, team)
                log.info(
                    "revoked %s as %s moderator: no longer holds the team role", after, mod.team
                )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Catch up on team mods who left, or became known minors, while offline
        (also runs on reconnects)."""
        guild = main_guild(self.bot)
        if guild is not None:
            await revoke_departed_mods(self.bot, guild)
            await revoke_minor_mods(self.bot, guild)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """A team moderator who leaves the server loses the role and its overwrites."""
        for mod in await store.all_team_mods(self.bot.db):
            if mod.user_id == member.id:
                await revoke_team_mod(self.bot, member.guild, member, BY_ABBREV[mod.team])
                log.info("revoked %s as %s moderator: left the server", member, mod.team)

    @group.command(name="list", description="List team moderators (server moderators)")
    @app_commands.describe(team="Only this team")
    @app_commands.autocomplete(team=team_autocomplete)
    @moderator_only()
    async def list_mods(self, interaction: discord.Interaction, team: str | None = None) -> None:
        picked = find_team(team)
        if team and picked is None:
            return await reply(interaction, f"Unknown team {team!r}.")
        lines = [
            f"{BY_ABBREV[mod.team].name}: <@{mod.user_id}>"
            + ("" if mod.fan_bound else " (cross-team)")
            for mod in await store.all_team_mods(self.bot.db)
            if picked is None or mod.team == picked.abbrev
        ]
        await reply(interaction, join_lines(lines) or "No team moderators.")

    @tasks.loop(minutes=5)
    @survive
    async def close_polls(self) -> None:
        for nom in await store.due_nominations(self.bot.db):
            try:
                await close_nomination(self.bot, nom)
            except Exception:
                log.exception("closing nomination #%d failed; will retry", nom.id)

    @close_polls.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(TeamMods(bot))
