"""Onboarding cog: Unverified on join (retried with backoff if it fails), and on
startup, every GATE_SWEEP_MINUTES and by /setup for anyone who never finished
onboarding (joins while the bot was down; members from before the bot are
grandfathered in instead, see grandfather_existing), the #welcome "Get started"
flow, and the self-service /newsfeed role toggle. A member
who finished onboarding and rejoins gets their completion roles back instead (on
join, or on startup for rejoins while offline); a profile purged after the
retention period (see vezina.privacy) means onboarding afresh.

"Get started" asks nothing: it finishes onboarding as an adult of gender
"unspecified" (see vezina.onboarding.flow) and answers in an ephemeral message.
Its button has a stable custom_id and the callback re-reads the profile from
the DB, so it survives restarts. The age and gender questions are gone; their
buttons, still on older ephemeral messages, get a note (RetiredQuestionButton).
The removed gender requests' buttons on old #mod-approvals posts get a note
too (RetiredGenderRequestButton).
The minor role is never named in any message members see, public or ephemeral.
A minor role added by hand is remembered in the profile (store.mark_minor), so
a rejoin restores it; one a moderator takes off is forgotten (store.clear_minor),
also while the bot was offline if the audit log shows it
(minor_roles_taken_offline). Moderators change a member's gender by giving
the gender role by hand: it is stored too (store.set_gender with force, see
hand_given_gender), live or on startup for changes made while the bot was
offline, so restores re-apply it instead of undoing it. Women in Hockey is
given by hand as well; restores never take it off (flow.gender_roles), nor give
it back: exile or a leave loses it.
A team role that grants permissions is never handed out here (see apply_roles).
The other roles members get by themselves are handed out whatever they grant,
but /setup warns about dangerous permissions on them (self_service_roles_step).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.bot import bot_of
from vezina.cogs.roles import grants_permissions
from vezina.cogs.setup import permission_label
from vezina.cutover.role_guard import dangerous_flags
from vezina.db import utcnow
from vezina.exile import store as exile_store
from vezina.modlog import record
from vezina.nhl import teams
from vezina.onboarding import store
from vezina.onboarding.flow import (
    GENDERS,
    Profile,
    RoleChange,
    completion_roles,
    gated_roles,
    gender_role,
    gender_roles,
    is_onboarded,
)
from vezina.onboarding.locks import member_lock
from vezina.permissions import is_server_mod
from vezina.services import render_state
from vezina.services.cooldowns import per_member
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.members import change_roles

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina onboarding"
MESSAGE_KEY = "onboarding:message"
DRAWN_KEY = "onboarding:message_drawn"  # render_state of the #welcome message
GRANDFATHERED_KEY = "onboarding:grandfathered"  # when members from before the bot were let in
WELCOME_REDRAW_AFTER = timedelta(days=7)  # re-edit an unchanged message this often anyway
GENDER_LABELS = {"male": "Male", "female": "Female", "unspecified": "Not specified"}
GENDER_NOTE = "To change your profile gender, ask a moderator."


# --- Discord helpers ---------------------------------------------------------


TEAMS_BY_NAME = {t.name: t for t in teams.TEAMS}


def privileged_team_add(member: discord.Member, role: discord.Role) -> bool:
    """Whether `role` is a team role granting permissions (cogs.roles
    grants_permissions), so it must not be handed to `member`: logged. Checks
    the very role apply_roles would add: role names aren't unique."""
    if role.name not in TEAMS_BY_NAME or not grants_permissions(role):
        return False
    flags = dangerous_flags(role.permissions)
    what = f"dangerous permissions ({', '.join(flags)})" if flags else "permissions"
    log.warning(
        "not giving team role %r to %s: it grants %s; run /setup", role.name, member.id, what
    )
    return True


async def apply_roles(
    member: discord.Member, change: RoleChange, also_remove: Sequence[discord.Role] = ()
) -> bool:
    """Add/remove roles by name, skipping roles the guild lacks and team roles
    that grant permissions (change_roles skips the no-ops); `also_remove` (role
    objects) go in the same request. Returns whether any role changed."""
    by_name = {r.name: r for r in member.guild.roles}
    for name in (*change.add, *change.remove):
        if name not in by_name:
            log.warning("onboarding role %r does not exist; run /setup", name)
    add = [by_name[n] for n in change.add if n in by_name]
    add = [r for r in add if not privileged_team_add(member, r)]
    remove = [by_name[n] for n in change.remove if n in by_name]
    return await change_roles(member, add, [*remove, *also_remove], reason=REASON)


def channel_ref(guild: discord.Guild, name: str) -> str:
    channel = live_text_channel(guild, name)
    return channel.mention if channel else f"#{name}"


# --- Screens -----------------------------------------------------------------


def done_text(guild: discord.Guild, profile: Profile, *, just_finished: bool) -> str:
    """Non-sensitive summary: gender and team only, never age."""
    team_select = channel_ref(guild, names.TEAM_SELECT)
    head = (
        "**You're all set!** Welcome aboard."
        if just_finished
        else "You've already completed onboarding."
    )
    gender = GENDER_LABELS.get(profile.gender or "", "not set")
    team = profile.team or f"not picked yet, choose one in {team_select}"
    lines = [head, f"Gender: {gender}", f"Team: {team}", GENDER_NOTE]
    if just_finished:
        lines.insert(1, f"Next, head to {team_select} to pick your team.")
    return "\n".join(lines)


async def current_screen(bot: Any, member: discord.Member) -> str:
    """The member's done screen. Finishes onboarding on the first call (the
    assumed answers, store.assume_defaults, then the completion roles) and
    restores the roles of members who finished before."""
    profile = await store.get_profile(bot.db, member.id)
    just_finished = not is_onboarded(profile)
    if just_finished:
        profile = await store.assume_defaults(bot.db, member.id)
    assert profile is not None
    async with member_lock(member.id):  # the gate must not re-add Unverified meanwhile
        await apply_roles(member, completion_roles(profile, bot.config.roles))
        if just_finished:  # only once the roles are in place: a failure retries
            await store.complete_onboarding(bot.db, member.id)
    return done_text(member.guild, profile, just_finished=just_finished)


def interaction_member(interaction: discord.Interaction) -> discord.Member | None:
    """The clicking member; None outside the guild (the flow is guild-only)."""
    user = interaction.user
    return user if isinstance(user, discord.Member) else None


ROLE_ERROR = (
    "Something went wrong while updating your roles. Please press the button again "
    "in a moment, or ask a moderator if it keeps happening."
)


async def show_screen(interaction: discord.Interaction, bot: Any, member: discord.Member) -> None:
    """Answer the click with the member's current screen, in a new ephemeral
    message. A failed role change is answered with an ephemeral note instead:
    the next "Get started" click resumes where it failed."""
    try:
        content = await current_screen(bot, member)
    except discord.HTTPException:
        log.exception("could not update the onboarding roles of %s", member.id)
        await interaction.response.send_message(ROLE_ERROR, ephemeral=True)
        return
    await interaction.response.send_message(content, ephemeral=True)


async def handle_start(interaction: discord.Interaction) -> None:
    if (member := interaction_member(interaction)) is None:
        return
    await show_screen(interaction, bot_of(interaction), member)


def retired_question_text(guild: discord.Guild | None) -> str:
    welcome = channel_ref(guild, names.WELCOME) if guild is not None else f"#{names.WELCOME}"
    return (
        "Onboarding no longer asks this, so nothing was saved. "
        f"Press **Get started** in {welcome} to finish."
    )


async def handle_retired_question(interaction: discord.Interaction) -> None:
    """A click on an old age or gender button: replace that flow message's
    buttons with a pointer back to "Get started"; nothing is stored."""
    await interaction.response.edit_message(
        content=retired_question_text(interaction.guild), view=None
    )


# --- Persistent views --------------------------------------------------------


class StartView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Get started", style=discord.ButtonStyle.success, custom_id="onboarding:start"
    )
    async def start(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await handle_start(interaction)


class RetiredQuestionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"onboarding:(?P<question>age|gender):(?P<answer>\w+)",
):
    """The buttons of the removed age and gender questions, which older
    ephemeral onboarding messages may still show: answered, never stored."""

    def __init__(self, custom_id: str) -> None:
        super().__init__(discord.ui.Button(label="Retired", custom_id=custom_id))

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> RetiredQuestionButton:
        return cls(match.string)

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_retired_question(interaction)


GENDER_REQUESTS_GONE = "Gender requests are gone: give the gender role by hand."


class RetiredGenderRequestButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gender:(?P<action>approve|deny|overrule):(?P<id>\d+)",
):
    """The Approve/Deny/"Approve anyway" buttons of the removed gender
    requests, which older #mod-approvals posts may still show: the click takes
    the buttons off with a note, nothing else."""

    def __init__(self, custom_id: str) -> None:
        super().__init__(discord.ui.Button(label="Retired", custom_id=custom_id))

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> RetiredGenderRequestButton:
        return cls(match.string)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(content=GENDER_REQUESTS_GONE, view=None)


# --- /setup step: the persistent #welcome message -----------------------------


def welcome_embed(guild: discord.Guild) -> discord.Embed:
    rules = channel_ref(guild, names.RULES)
    return discord.Embed(
        title=f"Welcome to {guild.name}!",
        description=(
            "A community for NHL fans: game-day channels, team hubs, standings, news "
            "and more.\n\n"
            f"Please read {rules} first, then press **Get started** below to unlock "
            "the server. It only takes a moment."
        ),
        colour=discord.Colour.blurple(),
    )


async def onboarding_step(bot: Any, guild: discord.Guild) -> str | None:
    """Post the onboarding message in #welcome, or refresh it if it still exists."""
    channel = live_text_channel(guild, names.WELCOME)
    if channel is None:
        return f"Onboarding skipped: #{names.WELCOME} not found."
    embed, view = welcome_embed(guild), StartView()
    fp = welcome_fingerprint(embed, view)
    now = datetime.now(UTC)
    if stored := await bot.db.kv_get(MESSAGE_KEY):
        try:
            message = await channel.fetch_message(int(stored))
        except discord.NotFound:
            pass
        else:
            if not await render_state.is_current(bot.db, DRAWN_KEY, fp, now, WELCOME_REDRAW_AFTER):
                await message.edit(embed=embed, view=view)
                await render_state.mark_drawn(bot.db, DRAWN_KEY, fp, now)
            return None
    message = await channel.send(embed=embed, view=view)
    await bot.db.kv_set(MESSAGE_KEY, str(message.id))
    await render_state.mark_drawn(bot.db, DRAWN_KEY, fp, now)
    return "Onboarding message posted."


def welcome_fingerprint(embed: discord.Embed, view: discord.ui.View) -> str:
    """What the #welcome message shows: its embed and buttons."""
    buttons = [
        (getattr(i, "custom_id", None), getattr(i, "label", None), str(getattr(i, "style", "")))
        for i in view.children
    ]
    return render_state.fingerprint([embed.to_dict(), buttons])


async def gate_unonboarded(bot: Any, guild: discord.Guild) -> int:
    """Give Unverified to every member who never finished onboarding and lacks it:
    joins while the bot was offline (on_member_join never ran) and members from
    before the bot. Without it they skip onboarding. Team, Women in Hockey and News roles
    they hold are taken away too: each grants view access past Unverified's deny.
    Staff and bots are left alone. Returns how many members were newly gated."""
    unverified = discord.utils.get(guild.roles, name=bot.config.roles.unverified)
    if unverified is None:
        log.warning("role %r missing; run /setup", bot.config.roles.unverified)
        return 0
    onboarded = await store.onboarded_profiles(bot.db)
    exiled = await exile_store.exiled_ids(bot.db)  # cogs.exile keeps them to one role
    forbidden = set(gated_roles(bot.config.roles).remove)
    gated = 0
    for member in guild.members:
        skip = member.id in onboarded or member.id in exiled
        if member.bot or skip or is_server_mod(member, bot.config):
            continue
        newly = unverified not in member.roles
        held = [r for r in member.roles if r.name in forbidden]
        if not newly and not held:
            continue
        async with member_lock(member.id):  # see current_screen
            # re-read: they may have finished onboarding since `onboarded` was
            # read, and gating them now would take the roles they just got; or
            # been exiled (cogs.exile strips roles under this lock too), and
            # Unverified would show them #welcome
            if not await still_ungated(bot, member):
                continue
            try:
                if newly:
                    await store.ensure_profile(bot.db, member.id)
                await change_roles(member, [unverified], held, reason=REASON)
                gated += newly
            except discord.HTTPException:
                log.exception("could not gate %s behind onboarding", member)
    if gated:
        log.info("gated %d member(s) who had not finished onboarding", gated)
    return gated


def held_team(member: discord.Member) -> str | None:
    """The abbreviation of the team role `member` holds; of several, the highest
    (member.roles runs from lowest to highest)."""
    by_name = {t.name: t.abbrev for t in teams.TEAMS}
    held = [by_name[r.name] for r in member.roles if r.name in by_name]
    return held[-1] if held else None


async def grandfather_existing(bot: Any, guild: discord.Guild, *, setup: bool) -> int | None:
    """Once, at the first /setup (`setup`): mark every member already in the
    server as onboarded (an adult, gender "unspecified", their team role's team,
    see store.grandfather) instead of sending them through onboarding. Not on
    startup: /setup first creates Unverified and renames the server's own team
    roles (cogs.setup.adopt_team_roles), so their teams are known. Members
    holding Unverified are in the flow already and are left to it. Returns how
    many were let in; 0 once done; None while it can't run yet (before the first
    /setup, no Unverified role, or the member list isn't complete), in which
    case nobody may be gated either: existing members would be."""
    if await bot.db.kv_get(GRANDFATHERED_KEY) is not None:
        return 0
    if not setup:
        return None
    unverified = discord.utils.get(guild.roles, name=bot.config.roles.unverified)
    if unverified is None or not guild.chunked:
        return None
    onboarded = await store.onboarded_profiles(bot.db)
    count = 0
    for member in guild.members:
        if member.bot or member.id in onboarded or unverified in member.roles:
            continue
        await store.grandfather(bot.db, member.id, held_team(member))
        count += 1
    await bot.db.kv_set(GRANDFATHERED_KEY, utcnow())
    log.info("marked %d existing member(s) as onboarded", count)
    return count


async def restore_member(
    bot: Any, member: discord.Member, profile: Profile, also_remove: Sequence[discord.Role] = ()
) -> bool:
    """Re-apply a finished profile's completion roles (minor role, gender, team;
    no Unverified), taking `also_remove` off in the same request. Returns
    whether any role changed; raises HTTPException."""
    return await apply_roles(member, completion_roles(profile, bot.config.roles), also_remove)


async def restore_onboarded(bot: Any, guild: discord.Guild) -> int:
    """Re-apply the completion roles of every member who finished onboarding.
    Catches up on rejoins while the bot was offline: on_member_join never ran, so
    a returning minor would otherwise lack the minor role. A minor role a
    moderator took off meanwhile is forgotten first (minor_roles_taken_offline).
    Skips exiled members and anyone holding Exiled: cogs.exile owns their roles
    (its release_unlisted lets an unlisted holder out at the same time, and a
    restore racing it would put Exiled back). Returns how many members needed
    a change."""
    profiles = await store.onboarded_profiles(bot.db)
    exiled = await exile_store.exiled_ids(bot.db)
    exiled_role = discord.utils.get(guild.roles, name=bot.config.roles.exiled)
    members = [
        m
        for m in guild.members
        if not (m.bot or m.id in exiled or (exiled_role is not None and exiled_role in m.roles))
        and m.id in profiles
    ]
    await minor_roles_taken_offline(bot, guild, members, profiles)
    restored = 0
    for member in members:
        async with member_lock(member.id):  # see current_screen
            # re-read: a gender role given by hand meanwhile (gender_role_given)
            # is stored, and the snapshot's gender would undo it
            profile = await store.get_profile(bot.db, member.id)
            if profile is None or not is_onboarded(profile):
                continue
            try:
                restored += await restore_member(bot, member, profile)
            except discord.HTTPException:
                log.exception("could not restore the onboarding roles of %s", member)
    if restored:
        log.info("restored onboarding roles of %d member(s)", restored)
    return restored


async def remember_minors(bot: Any, guild: discord.Guild) -> int:
    """Record every holder of the minor role as a minor (store.mark_minor):
    catches up on minor roles moderators added while the bot was offline.
    Returns how many profiles changed."""
    role = discord.utils.get(guild.roles, name=bot.config.roles.minor)
    if role is None:
        return 0
    marked = 0
    for member in guild.members:
        if not member.bot and role in member.roles:
            marked += await store.mark_minor(bot.db, member.id)
    return marked


# seconds between retries of a failed Unverified add on join; after the last,
# the periodic gate sweep (GATE_SWEEP_MINUTES) takes over
UNVERIFIED_RETRY_DELAYS = (5.0, 30.0, 120.0)


async def still_ungated(bot: Any, member: discord.Member) -> bool:
    """Whether an Unverified add (a retry, or the gate sweep's) still applies:
    the member is still here, not exiled (cogs.exile owns their roles) and
    hasn't finished onboarding. Called under member_lock before adding it."""
    if member.guild.get_member(member.id) is None:
        return False
    if await exile_store.is_exiled(bot.db, member.id):
        return False
    return not is_onboarded(await store.get_profile(bot.db, member.id))


async def send_to_onboarding(
    bot: Any,
    member: discord.Member,
    retry_delays: Sequence[float] = (),
    also_remove: Sequence[discord.Role] = (),
) -> bool:
    """Give `member` Unverified (and take `also_remove` off in the same
    request); on failure wait each of `retry_delays` in turn and try again
    while still_ungated. Returns whether it was applied."""
    unverified = RoleChange(add=(bot.config.roles.unverified,))
    for attempt, delay in enumerate((0.0, *retry_delays)):
        if attempt:
            if not await still_ungated(bot, member):
                return False
            await asyncio.sleep(delay)
        async with member_lock(member.id):  # see current_screen
            if attempt and not await still_ungated(bot, member):
                return False
            try:
                await apply_roles(member, unverified, also_remove)
                return True
            except discord.HTTPException:
                log.exception(
                    "could not send %s to onboarding (attempt %d)", member.id, attempt + 1
                )
    return False  # the gate sweep retries


async def admit(
    bot: Any,
    member: discord.Member,
    retry_delays: Sequence[float] = (),
    also_remove: Sequence[discord.Role] = (),
) -> bool:
    """A member joined while the bot is online. One who finished onboarding before
    (a rejoin within the retention period) gets their completion roles back, as
    restore_onboarded does for rejoins while offline; anyone else, or a rejoiner
    whose roles can't be restored, gets Unverified (see send_to_onboarding) and
    the "Get started" flow, which restores a finished profile's roles on its
    first click. The privacy cog's on_member_join clears the profile's left_at
    marker. Exiled members are left to cogs.exile: any role here would show
    them channels. `also_remove` (role objects) are taken off in the same
    request (cogs.exile.release: Exiled). Returns False if their roles
    couldn't be changed (logged)."""
    if await exile_store.is_exiled(bot.db, member.id):
        return True
    profile = await store.get_profile(bot.db, member.id)
    if is_onboarded(profile):
        assert profile is not None
        try:
            await restore_member(bot, member, profile, also_remove)
            return True
        except discord.HTTPException:  # roles left unnamed: the minor role is private
            log.exception("could not restore the onboarding roles of %s on rejoin", member.id)
    await store.ensure_profile(bot.db, member.id)
    return await send_to_onboarding(bot, member, retry_delays, also_remove)


def hand_given_gender(roles: Any, held: Iterable[str], stored: str | None) -> str | None:
    """The gender whose role a member holds (`held`: role names) besides their
    stored one's: a moderator gave it by hand, as the bot only gives the
    stored gender's role. None if there is none, or several (no telling which
    is meant)."""
    by_role = {gender_role(g, roles): g for g in GENDERS}
    given = {by_role[name] for name in held if name in by_role} - {stored}
    return given.pop() if len(given) == 1 else None


async def remember_genders(bot: Any, guild: discord.Guild) -> int:
    """Store the gender of every member holding a gender role a moderator gave
    by hand while the bot was offline (hand_given_gender): restore_onboarded
    would otherwise put the stored one back. Exiled members are left to
    cogs.exile. Returns how many profiles changed."""
    roles = bot.config.roles
    genders = {gender_role(g, roles) for g in GENDERS}
    profiles = await store.onboarded_profiles(bot.db)
    exiled = await exile_store.exiled_ids(bot.db)
    changed = 0
    for member in guild.members:
        held = [r.name for r in member.roles if r.name in genders]
        if member.bot or not held or member.id in exiled:
            continue
        profile = profiles.get(member.id) or await store.get_profile(bot.db, member.id)
        gender = hand_given_gender(roles, held, profile.gender if profile else None)
        if gender is not None:
            changed += await store.set_gender(bot.db, member.id, gender, force=True)
    if changed:
        log.info("stored %d gender role(s) given by hand while offline", changed)
    return changed


async def gender_role_given(bot: Any, before: discord.Member, after: discord.Member) -> bool:
    """A moderator gave `after` a gender role by hand: store that gender (so
    rejoins and restores keep it) and take the other gender roles off, as a
    restore would. The bot's own adds are the stored gender's, so they change
    nothing. Exiled members are left to cogs.exile. Not in #mod-log: gender
    roles stay out of it (vezina.privacy.private_roles). Returns whether the
    stored gender changed."""
    roles = bot.config.roles
    genders = {gender_role(g, roles) for g in GENDERS}
    added = [r.name for r in after.roles if r not in before.roles and r.name in genders]
    if not added:  # every member update lands here: no DB read for the rest
        return False
    async with member_lock(after.id):  # see current_screen; read under it, see restore_onboarded
        profile = await store.get_profile(bot.db, after.id)
        gender = hand_given_gender(roles, added, profile.gender if profile else None)
        if gender is None or await exile_store.is_exiled(bot.db, after.id):
            return False
        await store.set_gender(bot.db, after.id, gender, force=True)
        try:
            await apply_roles(after, gender_roles(gender, roles))
        except discord.HTTPException:  # role left unnamed: gender roles are private
            log.exception("could not take the other gender roles off %s", after.id)
    return True


async def catch_up(bot: Any, guild: discord.Guild, *, setup: bool) -> tuple[int, int, int]:
    """Members from before the bot (`setup`: run by /setup), then joins and
    rejoins missed while offline: (grandfathered, restored, gated)."""
    await remember_minors(bot, guild)  # before restoring: a minor's role comes back
    await remember_genders(bot, guild)  # before restoring: a hand-given gender stays
    grandfathered = await grandfather_existing(bot, guild, setup=setup)
    if grandfathered is None:
        return 0, 0, 0
    return grandfathered, await restore_onboarded(bot, guild), await gate_unonboarded(bot, guild)


GATE_SWEEP_MINUTES = 10
REMOVER_LOOKBACK = timedelta(minutes=2)  # audit entries older than this are another removal


async def role_remover(member: discord.Member, role: discord.Role) -> int | None:
    """Who just took `role` off `member`, from the audit log; None if it can't
    tell (no View Audit Log, or no recent entry)."""
    since = datetime.now(UTC) - REMOVER_LOOKBACK
    try:
        async for entry in member.guild.audit_logs(
            limit=10, action=discord.AuditLogAction.member_role_update
        ):
            if entry.created_at < since:
                break
            removed = getattr(entry.before, "roles", None) or ()
            target = getattr(entry.target, "id", None)
            if target == member.id and any(r.id == role.id for r in removed):
                return entry.user_id
    except discord.HTTPException:
        log.debug("could not read the audit log for a role removal", exc_info=True)
    return None


def record_minor_cleared(bot: Any, user_id: int, by: int | None, when: str = "") -> None:
    """#mod-log line for a minor role a moderator took off (store.clear_minor)."""
    who = f" by <@{by}>" if by is not None else ""
    line = f"🔞 <@{user_id}>: minor role removed{who}{when}; no longer treated as a minor"
    record(bot, "minor_cleared", line, user_id=user_id, by=by)


OFFLINE_REMOVALS_SCAN = 200  # newest role-update audit entries read by minor_role_removers


async def minor_role_removers(
    bot: Any, guild: discord.Guild, minor_ids: set[int], user_ids: set[int]
) -> dict[int, int]:
    """{member: moderator} for those of `user_ids` whose latest change of a
    minor role (`minor_ids`), among the OFFLINE_REMOVALS_SCAN newest role
    updates in the audit log, is a moderator taking it off: not an add, not
    the bot's own removal, not a wholesale strip that took a gender role too
    (the rules of minor_role_taken). Empty without View Audit Log."""
    me = getattr(getattr(bot, "user", None), "id", None)
    roles = bot.config.roles
    genders = {roles.male, roles.female, roles.unspecified}
    latest: dict[int, int | None] = {}  # member -> moderator, None: not a moderator's removal
    try:
        async for entry in guild.audit_logs(
            limit=OFFLINE_REMOVALS_SCAN, action=discord.AuditLogAction.member_role_update
        ):
            target = getattr(entry.target, "id", None)
            removed = getattr(entry.before, "roles", None) or ()
            added = getattr(entry.after, "roles", None) or ()
            touched = any(r.id in minor_ids for r in (*removed, *added))
            if target not in user_ids or target in latest or not touched:
                continue  # newest first: only their latest change of the role counts
            taken = not any(r.id in minor_ids for r in added)
            wholesale = any(getattr(r, "name", None) in genders for r in removed)
            by_moderator = entry.user_id not in (None, me)
            latest[target] = entry.user_id if taken and by_moderator and not wholesale else None
    except discord.HTTPException:
        log.debug("could not read the audit log for minor role removals", exc_info=True)
    return {uid: by for uid, by in latest.items() if by is not None}


async def minor_roles_taken_offline(
    bot: Any, guild: discord.Guild, members: Sequence[discord.Member], profiles: dict[int, Profile]
) -> list[int]:
    """Forget (store.clear_minor) the minor of `members` whose minor role a
    moderator took off while the bot was offline, as minor_role_taken does
    live; restore_onboarded would otherwise add it straight back. Only on the
    audit log's word (minor_role_removers): after a rejoin while offline
    (Discord drops every role, with no entry), without View Audit Log, or when
    the entry is too old to find, the role is restored. Returns the user ids
    forgotten."""
    minor = bot.config.roles.minor
    minor_ids = {r.id for r in guild.roles if r.name == minor}
    missing = {
        m.id
        for m in members
        if profiles[m.id].is_minor and not any(r.name == minor for r in m.roles)
    }
    if not minor_ids or not missing:
        return []
    forgotten = []
    for user_id, by in (await minor_role_removers(bot, guild, minor_ids, missing)).items():
        if await store.clear_minor(bot.db, user_id):
            record_minor_cleared(bot, user_id, by, " while the bot was offline")
            forgotten.append(user_id)
    return forgotten


async def minor_role_taken(bot: Any, before: discord.Member, after: discord.Member) -> bool:
    """The minor role was taken off a member still in the server (Discord drops
    roles on leave without a member update, so a rejoin keeps it). If a
    moderator did it, the member is stored as an adult (store.clear_minor):
    rejoins and restores no longer add it back. Not for the bot's own edits:
    exile strips every role (the member is exiled), as would any wholesale
    strip (a gender role went too), and the audit log shows the bot's own.
    Returns whether the profile changed."""
    roles = bot.config.roles
    minor = next((r for r in before.roles if r.name == roles.minor), None)
    if minor is None:
        return False
    genders = {roles.male, roles.female, roles.unspecified}
    lost = {r.name for r in before.roles} - {r.name for r in after.roles}
    if lost & genders or await exile_store.is_exiled(bot.db, after.id):
        return False
    by = await role_remover(after, minor)
    me = getattr(getattr(bot, "user", None), "id", None)
    if by is not None and by == me:
        return False
    if not await store.clear_minor(bot.db, after.id):
        return False
    record_minor_cleared(bot, after.id, by)
    return True


async def gate_sweep(bot: Any, guild: discord.Guild) -> int:
    """The periodic part of catch_up: gate_unonboarded, once members from before
    the bot are known (see grandfather_existing). Catches joins the gateway
    never delivered and Unverified adds that kept failing. Returns how many
    members were newly gated."""
    if await grandfather_existing(bot, guild, setup=False) is None:
        return 0
    return await gate_unonboarded(bot, guild)


async def gate_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: see grandfather_existing, restore_onboarded and gate_unonboarded."""
    grandfathered, restored, gated = await catch_up(bot, guild, setup=True)
    lines = (
        [f"Existing members let in without onboarding: {grandfathered}"] if grandfathered else []
    )
    if gated:
        lines.append(f"Members sent to onboarding: {gated}")
    if restored:
        lines.append(f"Onboarding roles restored: {restored}")
    return "\n".join(lines) or None


async def self_service_roles_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: warn about each role ordinary members get (onboarding's
    Unverified, minor and gender roles; Women in Hockey, given by hand;
    /newsfeed, #role-select) that grants a dangerous permission
    (cutover.role_guard.DANGEROUS_PERMS): every member who gets the role gets
    that too. Only reported, nothing changed or refused:
    hand-made roles from before the bot may still hold Discord's old defaults
    (Mention @everyone), and holding the roles back would break onboarding.
    Team roles and #role-select's roles are refused instead (cogs.roles,
    cogs.role_select)."""
    r = bot.config.roles
    self_service = {r.unverified, r.minor, r.male, r.female, r.unspecified}
    self_service |= {r.women_in_hockey, r.news, r.swear_jar}
    lines = []
    for role in guild.roles:
        if role.name in self_service and (flags := dangerous_flags(role.permissions)):
            granted = ", ".join(permission_label(f) for f in flags)
            them = "it" if len(flags) == 1 else "them"
            lines.append(
                f"⚠️ @{role.name} grants {granted}: ordinary members get it; "
                f"remove {them} (Server Settings → Roles)"
            )
    return "\n".join(lines) or None


# --- Cog ---------------------------------------------------------------------


NOT_ONBOARDED = "Please finish onboarding in #welcome first."


async def toggle_role(
    interaction: discord.Interaction, role_name: str, join: bool
) -> discord.Role | None:
    """Add or remove a self-service role; replies and returns None if it is missing
    or (joining) the member hasn't finished onboarding: a role that grants view
    access would otherwise override Unverified's deny and skip onboarding."""
    db = bot_of(interaction).db
    if join and not is_onboarded(await store.get_profile(db, interaction.user.id)):
        await interaction.response.send_message(NOT_ONBOARDED, ephemeral=True)
        return None
    if (member := interaction_member(interaction)) is None:  # guild-only commands
        return None
    role = discord.utils.get(member.guild.roles, name=role_name)
    if role is None:
        await interaction.response.send_message(
            "That role isn't set up yet. Please ask a moderator.", ephemeral=True
        )
        return None
    change = RoleChange(add=(role_name,)) if join else RoleChange(remove=(role_name,))
    try:
        await apply_roles(member, change)
    except discord.HTTPException:
        log.exception("could not change a self-service role of %s", member.id)
        await interaction.response.send_message(
            "Your roles couldn't be changed right now. Please try again later.", ephemeral=True
        )
        return None
    return role


class Onboarding(commands.Cog):
    # run by /setup, see cogs.setup.collect_steps
    setup_steps = ((20, onboarding_step), (21, gate_step), (25, self_service_roles_step))
    newsfeed = app_commands.Group(
        name="newsfeed", description="Join or leave the news feed", guild_only=True
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.catching_up = asyncio.Lock()  # on_ready and the sweep: one pass at a time

    async def cog_load(self) -> None:
        self.bot.add_view(StartView())
        self.bot.add_dynamic_items(RetiredQuestionButton, RetiredGenderRequestButton)
        self.sweep.start()

    async def cog_unload(self) -> None:
        self.sweep.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Catch up on joins and rejoins missed while offline (on_ready also
        follows reconnects)."""
        guild = main_guild(self.bot)
        if guild is not None:
            async with self.catching_up:
                await catch_up(self.bot, guild, setup=False)

    @tasks.loop(minutes=GATE_SWEEP_MINUTES)
    @survive
    async def sweep(self) -> None:
        guild = main_guild(self.bot)
        if guild is not None:
            async with self.catching_up:
                await gate_sweep(self.bot, guild)

    @sweep.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if not member.bot:
            await admit(self.bot, member, UNVERIFIED_RETRY_DELAYS)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """A minor role added (by a moderator, usually) is remembered: Discord
        drops roles on leave, and a rejoin restores them from the profile. One
        a moderator takes off is forgotten (see minor_role_taken). So is a
        gender role a moderator gives (gender_role_given)."""
        if after.bot:
            return
        await gender_role_given(self.bot, before, after)
        minor = self.bot.config.roles.minor
        had = any(r.name == minor for r in before.roles)
        has = any(r.name == minor for r in after.roles)
        if has and not had:
            # completion_roles adds a stored minor's role: only a hand-added one is new here
            if await store.mark_minor(self.bot.db, after.id):
                record(
                    self.bot,
                    "minor_marked",
                    f"🔞 <@{after.id}>: minor role added by hand; kept across rejoins",
                    user_id=after.id,
                )
        elif had and not has:
            await minor_role_taken(self.bot, before, after)

    @newsfeed.command(name="join", description="Get access to the news feed")
    @per_member()
    async def news_join(self, interaction: discord.Interaction) -> None:
        if await toggle_role(interaction, self.bot.config.roles.news, True):
            await interaction.response.send_message("You joined the news feed.", ephemeral=True)

    @newsfeed.command(name="leave", description="Hide the news feed")
    @per_member()
    async def news_leave(self, interaction: discord.Interaction) -> None:
        if await toggle_role(interaction, self.bot.config.roles.news, False):
            await interaction.response.send_message("You left the news feed.", ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Onboarding(bot))
