"""The names members choose, checked by the Moderation cog (NameChecks).

Thread titles (a new one judged as the thread creator's, a renamed one as the
renamer's, from the audit log) and the names members show (a nickname, else
the global display name) run the content detectors, at most HIGH (a name is
never a clickable link): WARN or worse renames the thread back (or to
RENAMED_THREAD), resets the nickname or hides the display name behind the
nickname RENAMED_MEMBER, HIGH also mutes, and each is reported like a message
(bots and staff skipped). A rename the audit log doesn't attribute is renamed
back and reported (LOW), no one muted.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import discord
from discord.ext import commands

from vezina.cogs.moderation.base import ModerationBase
from vezina.moderation.detectors import MessageInfo, Severity, Verdict, evaluate_edit, has_link
from vezina.moderation.messages import capped, in_game_channel
from vezina.moderation.notice import FEEDBACK_HINT, WHY
from vezina.permissions import is_server_mod
from vezina.services.guild import main_guild

log = logging.getLogger(__name__)
NAME_SEVERITY_MAX = Severity.HIGH  # a flagged name mutes at most: names are never clickable
RENAMED_THREAD = "renamed by moderation"  # a flagged thread title with none to go back to
RENAMED_MEMBER = "renamed by moderation"  # nickname hiding a flagged display name
RENAMER_LOOKBACK = timedelta(minutes=1)  # an older thread_update audit entry is another rename
# a flagged name's report when the audit log doesn't say who chose it
UNKNOWN_NAMER = "who chose it is unknown (audit log): its owner stands in, not muted or warned"


def name_notice(server: str, did: list[str], detectors: Iterable[str]) -> str:
    """DM text for a flagged name (thread title, nickname): what Vezina `did`."""
    reasons = list(dict.fromkeys(WHY[d] for d in detectors if d in WHY))
    why = ", ".join(reasons) or "words or links that aren't allowed here"
    return (
        f"**{server}**: Vezina {' and '.join(did)} for {why}. "
        f"A moderator will review it.\n{FEEDBACK_HINT}"
    )


class NameChecks(ModerationBase):
    """Checking the names members choose: thread titles, nicknames, display names."""

    def name_verdicts(
        self, user_id: int, text: str, surface_id: int, channel: Any = None
    ) -> list[Verdict]:
        """What the content detectors find in a name user `user_id` chose (a
        thread title, a nickname): no history (a name isn't a message), and at
        most HIGH: a name is never a clickable link, so never a quarantine."""
        info = MessageInfo(
            message_id=surface_id,
            author_id=user_id,
            channel_id=getattr(channel, "id", 0),
            content=text,
            attachment_filenames=(),
            created_at=discord.utils.utcnow(),
            account_created_at=discord.utils.snowflake_time(user_id),  # as User.created_at
            in_game_channel=in_game_channel(channel),
        )
        return capped(evaluate_edit(self.active_detectors(), info), NAME_SEVERITY_MAX)

    def moderated_member(self, member: Any) -> bool:
        """A member whose names are checked: not a bot, not staff."""
        return (
            isinstance(member, discord.Member)
            and not member.bot
            and not is_server_mod(member, self.bot.config)
        )

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        """A new thread's title, judged as its creator's."""
        owner = thread.guild.get_member(thread.owner_id)
        if owner is not None and self.moderated_member(owner):
            await self.check_thread_name(thread, owner, None)

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if before.name != after.name:
            await self.check_thread_rename(after, before.name)

    async def check_thread_rename(self, thread: discord.Thread, previous: str) -> None:
        """A renamed thread's title, judged as the renamer's (`thread_renamer`,
        read only for a title flagged as its owner's or with a link: whether
        a link is flagged depends on whose account it is, `new_account_link`):
        a team mod's rename of a member's thread is theirs, staff's and bots'
        are skipped. When the audit log doesn't say who, the owner (skipped if
        staff, a bot or gone: likely their own rename) stands in but isn't
        punished: the title is taken away (WARN or worse) and reported (LOW),
        no one muted or told."""
        flagged = self.name_verdicts(thread.owner_id, thread.name, thread.id, thread)
        if not flagged and not has_link(thread.name):
            return
        renamer_id = await self.thread_renamer(thread)
        if renamer_id is None:
            owner = thread.guild.get_member(thread.owner_id)
            if owner is not None and self.moderated_member(owner):
                await self.check_thread_name(thread, owner, previous, attributed=False)
            return
        renamer = thread.guild.get_member(renamer_id)
        if renamer is not None and self.moderated_member(renamer):
            await self.check_thread_name(thread, renamer, previous)

    async def thread_renamer(self, thread: discord.Thread) -> int | None:
        """Who gave `thread` its title, from the audit log (the newest rename
        to it within RENAMER_LOOKBACK); None if it can't tell (no View Audit
        Log, or no such entry)."""
        since = discord.utils.utcnow() - RENAMER_LOOKBACK
        try:
            async for entry in thread.guild.audit_logs(
                limit=10, action=discord.AuditLogAction.thread_update
            ):
                if entry.created_at < since:
                    break
                target = getattr(entry.target, "id", None)
                if target == thread.id and getattr(entry.after, "name", None) == thread.name:
                    return entry.user_id
        except discord.HTTPException:
            log.info("could not read the audit log for a thread rename", exc_info=True)
        return None

    async def check_thread_name(
        self,
        thread: discord.Thread,
        member: discord.Member,
        previous: str | None,
        *,
        attributed: bool = True,
    ) -> None:
        """A thread's title (new, or renamed from `previous`), judged as
        `member`'s (who chose it; `attributed` False: only standing in):
        WARN or worse renames it back (or, with no clean title to go back to,
        to RENAMED_THREAD), HIGH also mutes them."""
        verdicts = self.name_verdicts(member.id, thread.name, thread.id, thread)
        if not verdicts:
            return
        if previous and self.name_verdicts(member.id, previous, thread.id, thread):
            previous = None  # never back to a flagged title: the rename would loop

        async def rename() -> str:
            await thread.edit(
                name=previous or RENAMED_THREAD, reason="Vezina auto-moderation: thread title"
            )
            return "Thread renamed back" if previous else f"Thread renamed to {RENAMED_THREAD!r}"

        whose = "your thread" if member.id == thread.owner_id else "the title you gave"
        await self.act_on_name(
            member,
            verdicts,
            surface="thread title",
            text=thread.name,
            jump_url=thread.jump_url,
            where=f"{whose} {thread.mention}",
            remove=rename,
            attributed=attributed,
        )

    @commands.Cog.listener("on_member_update")
    async def check_nickname(self, before: discord.Member, after: discord.Member) -> None:
        """A name shown anew: a new nickname, or the display name back on show
        when the nickname is cleared (`check_display_name`)."""
        if after.display_name != before.display_name:
            await self.check_display_name(after)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        """A new global display name (or username), shown in the server for a
        member without a nickname (`check_display_name`)."""
        if before.display_name == after.display_name:
            return
        guild = main_guild(self.bot)
        member = guild.get_member(after.id) if guild is not None else None
        if member is not None and not member.nick:
            await self.check_display_name(member)

    async def check_display_name(self, member: discord.Member) -> None:
        """`member`'s name as the server shows it: their nickname, else their
        global display name (else username). WARN or worse takes it away (the
        nickname reset; with none, the name hidden behind the nickname
        RENAMED_MEMBER), HIGH also mutes the member."""
        name, nick = member.display_name, member.nick
        if not name or not self.moderated_member(member):
            return
        verdicts = self.name_verdicts(member.id, name, member.id)
        if not verdicts:
            return
        surface = "nickname" if nick else "display name"

        async def take_away() -> str:
            await member.edit(
                nick=None if nick else RENAMED_MEMBER, reason=f"Vezina auto-moderation: {surface}"
            )
            return "Nickname reset" if nick else f"Nickname set to {RENAMED_MEMBER!r}"

        await self.act_on_name(
            member,
            verdicts,
            surface=surface,
            text=name,
            jump_url=f"https://discord.com/users/{member.id}",
            where="your nickname" if nick else "your display name here",
            remove=take_away,
        )

    async def act_on_name(
        self,
        member: discord.Member,
        verdicts: list[Verdict],
        *,
        surface: str,
        text: str,
        jump_url: str,
        where: str,
        remove: Callable[[], Awaitable[str]],
        attributed: bool = True,
    ) -> None:
        """The message policy applied to a name: HIGH mutes, WARN or worse takes
        the name away (`remove`, in place of deleting a message), every verdict
        is reported (throttled like messages), the member told by DM.
        `attributed` False: who chose the name is unknown, `member` only
        stands in: the name is taken away and reported (LOW), no one muted
        or told."""
        removing = any(v.severity >= Severity.WARN for v in verdicts)
        if not attributed:
            verdicts = capped(verdicts, Severity.LOW)
        # no message: the name is changed instead
        response = replace(self.respond(member.id, verdicts), delete_ids=())
        problems: list[str] = []
        if response.should_timeout and not await self.time_out(member, response):
            problems.append("Timeout failed (missing permission?).")
        done = None
        if removing:
            try:
                done = await remove()
            except discord.HTTPException as exc:
                log.warning("could not change the %s of %s: %s", surface, member.id, exc)
                problems.append(f"Could not change the {surface} (missing permission?).")
        actions = ["timeout"] if response.should_timeout else []
        actions += [done.lower()] if done else []
        actions += ["report"] if response.should_report else []
        log.info(
            "%s of member %s flagged (%s) -> %s",
            surface,
            member.id,
            ", ".join(response.detectors),
            ", ".join(actions) or "nothing (repeat)",
        )
        if response.should_report:
            await self.send_report(
                member.guild,
                member,
                verdicts,
                response,
                jump_url=jump_url,
                text=text,
                message_id=None,
                problems=problems,
                title=f"{surface.capitalize()} flagged",
                name_action=done if attributed else f"{done or 'Left as is'}; {UNKNOWN_NAMER}",
            )
        did = []  # told once per incident: a throttled repeat neither warns nor mutes
        if done and (response.warn or response.should_timeout):
            did.append(f"changed {where}")
        if response.should_timeout:
            did.append(f"muted you for {response.timeout_minutes} min")
        if did:
            await self.dm_member(member, name_notice(member.guild.name, did, response.detectors))
