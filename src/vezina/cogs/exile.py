"""Exile: members on the list see #exile and nothing else.

An exiled member holds the Exiled role and no other (Discord's managed roles,
e.g. Server Booster, can't be taken). The spec denies Exiled every channel but
#exile (layout.spec `exiled`), and as they hold no role that allows a view,
nothing undoes that deny. Applied on join (before onboarding: cogs.onboarding
skips exiled members), on startup, every ENFORCE_MINUTES and by /setup, so a
rejoin lands in #exile again; a role an exiled member gains (by hand, another
bot, a race) is taken off again at once (on_member_update). Exiling and letting
out run one at a time per user (exile.locks). A managed role's View Channel
allow does beat the deny: such roles are reported (vezina.exile.escapes). So
does the View Channel allow of a member's own overwrite (a per-user channel):
exiling takes it out, on every path above, and #mod-log lists where (it isn't
put back on release). The list outlives a leave (privacy purges never touch
it). Exiled members may only run /feedback; every other interaction of theirs
(commands, buttons, selects, modals) is dropped before any cog sees it
(bot.Vezina.guard_interactions), and role grants elsewhere refuse them too.

The list: `[exile] user_ids` in config.toml (synced on startup and by /setup:
an ID taken out of it is let back in), and /exile add/list for moderators; a
user need not be in the server to be listed. A moderator lets a member out by
taking the Exiled role off them by hand (exiled_role_taken; one listed in
config.toml gets it back), also while the bot was offline if the audit log
shows it (exiled_roles_taken_offline). A member holding Exiled who isn't listed (a restart
cut a release short) is let out on startup and by /setup (release_unlisted). #exile shows
content/exile.md, posted by /setup (cogs.posts).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina.cogs.onboarding import OFFLINE_REMOVALS_SCAN, admit, role_remover
from vezina.cogs.teammods import revoke_exiled
from vezina.exile import store
from vezina.exile.escapes import channel_list, describe, member_escapes, own_allows
from vezina.exile.locks import exile_lock
from vezina.modlog import record
from vezina.onboarding.locks import member_lock
from vezina.permissions import MODERATOR, is_server_mod, moderator_only
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.members import fresh_roles
from vezina.services.text import REASON_MAX, clip, join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina exile"
CONFIG_REASON = "config.toml"  # the stored reason of users listed in [exile] user_ids


def exiled_role(guild: Any, config: Any) -> Any:
    return discord.utils.get(guild.roles, name=config.roles.exiled)


async def exile_roles(bot: Any, member: discord.Member) -> bool:
    """Leave `member` only the Exiled role (plus managed roles). Returns
    whether anything changed; raises HTTPException. Under member_lock, as
    onboarding changes roles: its gate re-checks the list under it."""
    role = exiled_role(member.guild, bot.config)
    if role is None:
        log.warning("role %r missing; run /setup", bot.config.roles.exiled)
        return False
    everyone = member.guild.default_role

    def wanted_of(roles: list[Any]) -> tuple[list[Any], bool]:
        held = [r for r in roles if r != everyone]
        wanted = [*(r for r in held if r.managed and r != role), role]
        return wanted, set(held) != set(wanted)

    async with member_lock(member.id):
        wanted, changed = wanted_of(member.roles)
        if changed:  # the cache may lag: the list sent is built from Discord's
            wanted, changed = wanted_of(await fresh_roles(member))
        if changed:
            await member.edit(roles=wanted, reason=REASON)
    return changed


async def drop_voice(member: discord.Member) -> bool:
    """Disconnect `member` from voice (needs Move Members). Returns False if
    that failed (logged); the role change stands either way."""
    voice = getattr(member, "voice", None)
    if voice is None or voice.channel is None:
        return True
    try:
        await member.move_to(None, reason=REASON)
    except discord.HTTPException:
        log.exception("could not disconnect %s from voice (Move Members?)", member.id)
        return False
    return True


async def clear_own_allows(bot: Any, member: discord.Member) -> list[str]:
    """Take the View Channel allow out of `member`'s own overwrites (#exile
    aside): applied after every role's, it beats the Exiled deny. The rest of
    each overwrite (a mute's denies) stays. Logged to #mod-log, so moderators
    can put them back after a release. Returns the names of the channels
    cleared; a failure is logged, and escapes_note/escapes_report show it."""
    cleared = []
    for channel in own_allows(member, member.guild.channels):
        overwrite = discord.PermissionOverwrite(**dict(channel.overwrites_for(member)))
        overwrite.view_channel = None
        try:
            await channel.set_permissions(
                member, overwrite=None if overwrite.is_empty() else overwrite, reason=REASON
            )
        except discord.HTTPException:
            log.exception("could not clear %s's View Channel allow in %s", member.id, channel)
        else:
            cleared.append(channel.name)
    if cleared:
        record(
            bot,
            "exile_overwrites",
            f"⛓️ Exiled {member.mention}: their own View Channel allow taken out in "
            f"{channel_list(cleared)} (not put back if they're let out)",
            user_id=member.id,
            channels=cleared,
        )
    return cleared


async def exile_member(bot: Any, member: discord.Member) -> bool:
    """revoke_exiled (team moderation), exile_roles, clear_own_allows, then
    drop_voice. Returns whether the roles changed; raises HTTPException only if
    the role change failed."""
    await revoke_exiled(bot, member.guild, member.id)
    changed = await exile_roles(bot, member)
    await clear_own_allows(bot, member)
    await drop_voice(member)
    return changed


async def while_exiled(
    bot: Any, member: discord.Member, strip: Callable[[Any, discord.Member], Awaitable[bool]]
) -> bool | None:
    """`strip(bot, member)` under the user's exile_lock, if they are still listed
    then (a release since the caller looked must not be undone). Returns what
    `strip` returned (whether the roles changed), None if no longer listed;
    raises HTTPException as `strip` does."""
    async with exile_lock(member.id):
        if not await store.is_exiled(bot.db, member.id):
            return None
        return await strip(bot, member)


async def enforce_member(bot: Any, member: discord.Member) -> bool:
    """exile_member while_exiled. Returns whether the roles changed; raises
    HTTPException as exile_member does."""
    return bool(await while_exiled(bot, member, exile_member))


def own_allows_note(member: discord.Member) -> str:
    """'their own overwrite (#a, #b)' if `member`'s own overwrites still allow
    View Channel somewhere (clear_own_allows failed), else ""."""
    left = [c.name for c in own_allows(member, member.guild.channels)]
    return f"their own overwrite ({channel_list(left)})" if left else ""


def escapes_note(member: discord.Member) -> str:
    """A note for the moderators if a managed role `member` keeps, or their own
    overwrite, still shows them channels past the Exiled deny
    (vezina.exile.escapes), else ""."""
    escapes = member_escapes(member, member.guild.channels)
    note = ""
    if escapes:
        note = (
            f" ⚠️ They still see channels through a role the bot can't take off: "
            f"{describe(escapes)}. Remove that role's View Channel allow there, or ban them."
        )
    if own := own_allows_note(member):
        note += (
            f" ⚠️ They still see channels through {own}: "
            "remove its View Channel allow there (the bot couldn't), or ban them."
        )
    return note


async def release(bot: Any, guild: discord.Guild, user_id: int) -> str:
    """Give a member let out of exile their roles back (or onboarding).
    Returns a note for the moderator ("" if fine or not in the server)."""
    member = guild.get_member(user_id)
    if member is None:
        return ""
    role = exiled_role(guild, bot.config)
    exiled = [role] if role is not None else []
    # Exiled goes in the request that gives their roles back (or Unverified)
    if await admit(bot, member, also_remove=exiled):
        return ""
    try:  # at least let them out; /setup (or the gate sweep) catches up on the rest
        if exiled:
            await member.remove_roles(*exiled, reason=REASON)
    except discord.HTTPException as exc:
        return (
            f" Their roles couldn't be changed ({exc.text or exc}): "
            "take the Exiled role off them by hand."
        )
    return " Their roles couldn't be given back yet; /setup retries."


async def sync_config(bot: Any, guild: discord.Guild) -> tuple[int, int]:
    """Make the list match `[exile] user_ids`: listed users are exiled; users
    exiled because config.toml listed them, and no longer listed, are let back
    in. Users exiled with /exile are left alone. Returns (added, released)."""
    wanted = set(bot.config.exile.user_ids)
    added = released = 0
    for user_id in sorted(wanted):
        if not await store.is_exiled(bot.db, user_id):
            await store.add(bot.db, user_id, CONFIG_REASON, None)
            record(bot, "exile", f"⛓️ <@{user_id}> exiled (config.toml)", user_id=user_id)
            added += 1
    for user_id, reason, _ in await store.all_exiled(bot.db):
        if reason == CONFIG_REASON and user_id not in wanted:
            async with exile_lock(user_id):
                await store.remove(bot.db, user_id)
                await release(bot, guild, user_id)
            record(bot, "unexile", f"🔓 <@{user_id}> let out (config.toml)", user_id=user_id)
            released += 1
    return added, released


def holds_exiled(bot: Any, guild: discord.Guild, user_id: int) -> bool:
    member = guild.get_member(user_id)
    role = exiled_role(guild, bot.config)
    return member is not None and role is not None and role in member.roles


async def release_unlisted(bot: Any, guild: discord.Guild) -> int:
    """Let out (release) every member holding Exiled who isn't listed: a restart
    between a release taking them off the list (a hand removal of Exiled, or
    sync_config) and giving their roles back leaves them there. Logged to
    #mod-log. Returns how many were let out."""
    role = exiled_role(guild, bot.config)
    if role is None:
        return 0
    released = 0
    for member in [m for m in guild.members if role in m.roles and not m.bot]:
        async with exile_lock(member.id):
            # re-checked under the lock: they may have left, been let out by
            # a hand removal of Exiled, or been exiled by /exile add meanwhile (which stands)
            if not holds_exiled(bot, guild, member.id) or await store.is_exiled(bot.db, member.id):
                continue
            note = await release(bot, guild, member.id)
        record(
            bot,
            "unexile_repair",
            f"🔓 {member.mention} held the Exiled role but isn't exiled "
            f"(a release cut short by a restart?): let out.{note}",
            user_id=member.id,
        )
        released += 1
    return released


async def enforce(bot: Any, guild: discord.Guild) -> int:
    """Exile every listed member present; returns how many needed a change.
    Putting Exiled back on a member who lacked it is logged to #mod-log: it
    undoes a hand removal of Exiled the bot missed (exiled_roles_taken_offline
    couldn't tell from the audit log)."""
    ids = await store.exiled_ids(bot.db)
    role = exiled_role(guild, bot.config)
    changed = 0
    for user_id in ids:
        member = guild.get_member(user_id)
        if member is None or member.bot:
            continue
        lacked = role is not None and role not in member.roles
        try:  # re-reads the list: a release since `ids` was read stands
            if not await enforce_member(bot, member):
                continue
        except discord.HTTPException:
            log.exception("could not exile %s", user_id)
            continue
        changed += 1
        if lacked:
            record_exiled_put_back(bot, member)
    return changed


def record_exiled_put_back(bot: Any, member: discord.Member) -> None:
    """#mod-log line for enforce putting Exiled back on a listed member."""
    if member.id in bot.config.exile.user_ids:
        hint = " (listed in config.toml `[exile] user_ids`)"
    else:
        hint = (
            ". If a moderator took it off to let them out, take it off again "
            "while the bot is online."
        )
    record(
        bot,
        "exile_reapplied",
        f"⛓️ {member.mention} is exiled but lacked the Exiled role: put it back on{hint}",
        user_id=member.id,
    )


async def exiled_role_removers(
    bot: Any, guild: discord.Guild, role: discord.Role, user_ids: set[int]
) -> dict[int, int]:
    """{member: remover} for those of `user_ids` whose latest change of the
    Exiled role (`role`), among the OFFLINE_REMOVALS_SCAN newest role updates
    in the audit log, is someone other than the bot taking it off. Empty
    without View Audit Log."""
    me = getattr(getattr(bot, "user", None), "id", None)
    latest: dict[int, int | None] = {}  # member -> remover, None: an add or the bot's own
    try:
        async for entry in guild.audit_logs(
            limit=OFFLINE_REMOVALS_SCAN, action=discord.AuditLogAction.member_role_update
        ):
            target = getattr(entry.target, "id", None)
            removed = getattr(entry.before, "roles", None) or ()
            added = getattr(entry.after, "roles", None) or ()
            touched = any(r.id == role.id for r in (*removed, *added))
            if target not in user_ids or target in latest or not touched:
                continue  # newest first: only their latest change of the role counts
            taken = not any(r.id == role.id for r in added)
            latest[target] = entry.user_id if taken and entry.user_id not in (None, me) else None
    except discord.HTTPException:
        log.debug("could not read the audit log for Exiled removals", exc_info=True)
    return {uid: by for uid, by in latest.items() if by is not None}


async def exiled_roles_taken_offline(bot: Any, guild: discord.Guild) -> int:
    """Let out every listed member present whose Exiled role a moderator took
    off while the bot was offline (or a reconnect missed the update), as
    exiled_role_taken does live; enforce would otherwise put it straight
    back. Only on the audit log's word (exiled_role_removers): after a rejoin
    while offline (Discord drops every role, with no entry), without View
    Audit Log, or when the entry is too old to find, they stay exiled (enforce
    logs putting Exiled back). Members listed in config.toml `[exile]
    user_ids` stay exiled. Returns how many were let out."""
    role = exiled_role(guild, bot.config)
    if role is None:
        return 0
    missing = set()
    for user_id in await store.exiled_ids(bot.db):
        member = guild.get_member(user_id)
        if member is None or member.bot or user_id in bot.config.exile.user_ids:
            continue
        if role not in member.roles:
            missing.add(user_id)
    if not missing:
        return 0
    released = 0
    for user_id, by in (await exiled_role_removers(bot, guild, role, missing)).items():
        async with exile_lock(user_id):
            # re-checked under the lock: they may have left, been let out, or
            # got Exiled back (/exile add) meanwhile
            member = guild.get_member(user_id)
            if member is None or holds_exiled(bot, guild, user_id):
                continue
            if not await store.is_exiled(bot.db, user_id):
                continue
            await store.remove(bot.db, user_id)
            note = await release(bot, guild, user_id)
        record_hand_release(bot, member, by, note, " while the bot was offline")
        released += 1
    return released


async def escapes_report(bot: Any, guild: discord.Guild) -> str | None:
    """/setup line: exiled members who still see channels through a managed
    role, or through their own overwrite (clear_own_allows failed)."""
    found = []
    for user_id in sorted(await store.exiled_ids(bot.db)):
        member = guild.get_member(user_id)
        if member is None or member.bot:
            continue
        through = [describe(member_escapes(member, guild.channels)), own_allows_note(member)]
        if any(through):
            found.append(f"<@{user_id}>: {'; '.join(t for t in through if t)}")
    if not found:
        return None
    return (
        "⚠️ Exiled members who still see channels through a role the bot can't take "
        "off or their own overwrite (remove that View Channel allow there, or ban them): "
        + "; ".join(found)
    )


async def enforce_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step (after the onboarding gate, which skips exiled members)."""
    added, released = await sync_config(bot, guild)
    changed = await enforce(bot, guild)
    unlisted = await release_unlisted(bot, guild)
    parts = [f"Members exiled: {changed}"] if changed else []
    if added or released:
        parts.append(f"config.toml: {added} listed, {released} let out")
    if unlisted:
        parts.append(f"let out (held Exiled, not listed): {unlisted}")
    line = "; ".join(parts)
    if escapes := await escapes_report(bot, guild):
        line = f"{line}\n{escapes}" if line else escapes
    return line or None


async def exiled_role_taken(bot: Any, member: discord.Member, role: discord.Role) -> None:
    """A moderator took the Exiled role (`role`) off a listed member by hand:
    let them out as a release does (off the list, roles back, #mod-log),
    unless config.toml `[exile] user_ids` lists them: then Exiled goes back
    on, and #mod-log says to edit the config. The bot never takes Exiled off
    a listed member itself (every release takes them off the list first)."""
    async with exile_lock(member.id):
        # re-checked under the lock: a release meanwhile stands. An exile pass
        # that put Exiled back meanwhile doesn't: release takes it off again.
        if not await store.is_exiled(bot.db, member.id):
            return
        if member.id in bot.config.exile.user_ids:
            try:
                await exile_roles(bot, member)
                put_back = "went back on"
            except discord.HTTPException:
                log.exception("could not put the Exiled role back on %s", member.id)
                put_back = f"couldn't be put back yet (retried every {ENFORCE_MINUTES} minutes)"
            record(
                bot,
                "exile_config_kept",
                f"⛓️ {member.mention} is listed in config.toml `[exile] user_ids`: the Exiled "
                f"role {put_back}. To let them out, take their ID out of `[exile] user_ids` "
                "and restart the bot.",
                user_id=member.id,
            )
            return
        # read before the release: its own removal of Exiled (after an exile
        # pass put it back meanwhile) would be the newest entry
        by = await role_remover(member, role)
        await store.remove(bot.db, member.id)
        note = await release(bot, member.guild, member.id)
    record_hand_release(bot, member, by, note)


def record_hand_release(
    bot: Any, member: discord.Member, by: int | None, note: str, when: str = ""
) -> None:
    """#mod-log line for a member let out by a hand removal of Exiled."""
    who = f"<@{by}>" if by is not None else "A moderator"
    record(
        bot,
        "unexile",
        f"🔓 {who} let {member.mention} `{member}` out of exile "
        f"(took the Exiled role off by hand{when}).{note}",
        user_id=member.id,
        by=by,
    )


ENFORCE_MINUTES = 10  # re-exile members whose roles changed (e.g. a failed join)


class Exile(commands.Cog):
    setup_steps = ((22, enforce_step),)  # run by /setup (cogs.setup)
    group = app_commands.Group(
        name="exile",
        description="Keep members in #exile",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.released_unlisted = False  # release_unlisted ran at startup
        # on_ready's first pass finished: until then enforce_loop's exile pass
        # could put back an Exiled role exiled_roles_taken_offline would let go
        self.started = False

    async def cog_load(self) -> None:
        self.enforce_loop.start()

    async def cog_unload(self) -> None:
        self.enforce_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = main_guild(self.bot)
        try:
            if guild is not None:
                await sync_config(self.bot, guild)
                await exiled_roles_taken_offline(self.bot, guild)  # before enforce undoes them
                await enforce(self.bot, guild)
                # once per process: on_ready also follows reconnects, and an Exiled
                # role a moderator gave by hand shouldn't vanish at a random one
                # (/setup still runs it)
                if not self.released_unlisted:
                    self.released_unlisted = True
                    await release_unlisted(self.bot, guild)
        finally:
            self.started = True

    @tasks.loop(minutes=ENFORCE_MINUTES)
    @survive
    async def enforce_loop(self) -> None:
        guild = main_guild(self.bot)
        if guild is not None and self.started:
            await enforce(self.bot, guild)

    @enforce_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or not await store.is_exiled(self.bot.db, member.id):
            return
        try:
            await enforce_member(self.bot, member)
        except discord.HTTPException:
            log.exception("could not exile %s on join", member.id)
            return
        record(self.bot, "exile_join", f"⛓️ {member.mention} rejoined: exiled", user_id=member.id)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """An exiled member who gains a role (a moderator's hand, another bot, an
        onboarding or team-selector race) loses it again at once: any role that
        allows a view beats the Exiled deny. A managed role, which can't be
        taken, is reported to #mod-log if it shows them channels. The Exiled
        role taken off a listed member is a moderator letting them out
        (exiled_role_taken)."""
        if after.bot:
            return
        exiled = exiled_role(after.guild, self.bot.config)
        if exiled is not None and exiled in before.roles and exiled not in after.roles:
            await exiled_role_taken(self.bot, after, exiled)
            return
        gained = [r for r in after.roles if r not in before.roles and r != exiled]
        if not gained or not await store.is_exiled(self.bot.db, after.id):
            return
        if any(not r.managed for r in gained):
            try:
                changed = await while_exiled(self.bot, after, exile_roles)
            except discord.HTTPException:
                log.exception("could not re-exile %s after a role change", after.id)
                return
            if changed is None:
                return  # let out meanwhile: the release stands
            if changed:
                record(
                    self.bot,
                    "exile_restrip",
                    f"⛓️ {after.mention} got a role while exiled: taken off again",
                    user_id=after.id,
                    roles=[r.name for r in gained if not r.managed],
                )
        managed = [r for r in gained if r.managed]
        if managed and (note := escapes_note(after)):
            record(
                self.bot,
                "exile_escape",
                f"⛓️ Exiled {after.mention} gained @{managed[0].name}.{note}",
                user_id=after.id,
                roles=[r.name for r in managed],
            )

    @group.command(name="add", description="Exile a member (or a user ID) to #exile")
    @app_commands.describe(user="Member, or paste a user ID", reason="Kept for the moderators")
    @moderator_only()
    async def add(
        self, interaction: discord.Interaction, user: discord.User, reason: str = ""
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        member = guild.get_member(user.id)
        if user.bot:
            await interaction.response.send_message("Bots can't be exiled.", ephemeral=True)
            return
        if member is not None and is_server_mod(member, self.bot.config):
            await interaction.response.send_message("Moderators can't be exiled.", ephemeral=True)
            return
        # acknowledge now: revoking team moderation and the role edits can
        # outlast Discord's 3 s deadline
        await interaction.response.defer(ephemeral=True, thinking=True)
        reason = clip(reason.strip(), REASON_MAX)
        note = ""
        async with exile_lock(user.id):  # a concurrent release finishes first
            new = await store.add(self.bot.db, user.id, reason, interaction.user.id)
            await revoke_exiled(self.bot, guild, user.id)  # also for a user not in the server
            if member is not None:
                try:
                    await exile_roles(self.bot, member)
                except discord.HTTPException as exc:
                    note = f" Their roles couldn't be changed ({exc.text or exc}); /setup retries."
                else:
                    if not await drop_voice(member):
                        note = " Couldn't disconnect them from voice: the bot needs Move Members."
                    if cleared := await clear_own_allows(self.bot, member):
                        where = channel_list(cleared)
                        note += f" Took their own View Channel allow out in {where}."
                    note += escapes_note(member)
            else:
                note = " Not in the server: exiled when they join."
        why = f" — {reason}" if reason else ""
        record(
            self.bot,
            "exile",
            f"⛓️ {interaction.user.mention} exiled {user.mention} `{user}`{why}",
            user_id=user.id,
            name=str(user),
            by=interaction.user.id,
            reason=reason,
        )
        head = f"Exiled {user.mention}." if new else f"{user.mention} was already exiled."
        await interaction.followup.send(head + note, ephemeral=True)

    @group.command(name="list", description="Who is exiled")
    @moderator_only()
    async def list_exiled(self, interaction: discord.Interaction) -> None:
        rows = await store.all_exiled(self.bot.db)
        if not rows:
            await interaction.response.send_message("Nobody is exiled.", ephemeral=True)
            return
        lines = [
            f"<@{uid}> · {added[:10]}" + (f" · {clip(reason, 80)}" if reason else "")
            for uid, reason, added in rows
        ]
        await interaction.response.send_message(
            join_lines([f"**Exiled ({len(rows)})**", *lines]), ephemeral=True
        )


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Exile(bot))
