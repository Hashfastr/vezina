"""Moderation cog beyond plain member messages: user-installed apps' replies
(scanned as their invoker's), forwards' embeds and components, polls, thread
titles and nicknames."""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.components import _component_factory

from tests.cogs.moderation_helpers import clicked, fake_message, fan, metadata
from tests.fakes import fake_member
from vezina.cogs import moderation as mod
from vezina.cogs.moderation import buttons, name_checks
from vezina.moderation import messages
from vezina.moderation.detectors import Severity, Verdict
from vezina.moderation.wordlists import Wordlists

WORDS = Wordlists(
    severe=frozenset({"badword"}),
    report=frozenset({"meh"}),
    phishing_domains=frozenset(),
    nsfw=frozenset({"heck"}),
)


@pytest.fixture
def env(moderation_env):
    moderation_env.cog = mod.Moderation(moderation_env.bot, WORDS)
    moderation_env.author.guild = moderation_env.guild
    moderation_env.author.nick = None
    moderation_env.author.edit = AsyncMock()
    return moderation_env


def app_reply(env, content="", embeds=(), *, guild_installed=False) -> Any:
    """A user-installed app's answer to env.author's slash command."""
    msg = fake_message(fake_member(77, bot=True), env.guild, env.general, content)
    msg.interaction_metadata = metadata(env.author.id, guild_installed=guild_installed)
    msg.type = discord.MessageType.chat_input_command
    msg.embeds = list(embeds)
    return msg


def thread(env, name: str, owner_id: int | None = None) -> Any:
    t = MagicMock(spec=discord.Thread)
    t.id, t.name, t.guild = 555, name, env.guild
    t.owner_id = env.author.id if owner_id is None else owner_id
    t.parent = env.general
    t.mention, t.jump_url = "<#555>", "https://discord.com/channels/1/555"
    t.edit = AsyncMock()
    return t


def audit_log(env, *entries: Any, refused: bool = False) -> None:
    """The guild's audit log: these thread_update entries, newest first
    (`refused`: no View Audit Log)."""

    def audit_logs(*, limit, action):
        assert action is discord.AuditLogAction.thread_update
        if refused:
            raise discord.Forbidden(MagicMock(status=403), "Missing Access")

        async def newest_first():
            for entry in entries:
                yield entry

        return newest_first()

    env.guild.audit_logs = MagicMock(side_effect=audit_logs)


def renamed(user_id: int, name: str, thread_id: int = 555, seconds_ago: float = 2) -> Any:
    """A thread_update audit entry: `user_id` renamed thread `thread_id` to `name`."""
    return SimpleNamespace(
        user_id=user_id,
        target=SimpleNamespace(id=thread_id),
        after=SimpleNamespace(name=name),
        created_at=discord.utils.utcnow() - timedelta(seconds=seconds_ago),
    )


def nick_update(env, before: str | None, after: str | None) -> tuple[Any, Any]:
    """env.author's nickname going from `before` to `after` (their global
    display name, "fan42", shows without one)."""
    old = SimpleNamespace(nick=before, display_name=before or "fan42")
    env.author.nick, env.author.display_name = after, after or "fan42"
    return old, env.author


def report(env) -> Any:
    return env.reports.send.await_args.kwargs


# --- user-installed apps --------------------------------------------------------


async def test_user_app_reply_is_moderated_as_its_invoker(env):
    embed = discord.Embed(title="quote of the day", description="you badword")
    msg = app_reply(env, embeds=[embed])
    await env.cog.on_message(msg)

    env.author.timeout.assert_awaited_once()  # the invoker, not the app
    env.general.get_partial_message.assert_called_once_with(msg.id)
    kwargs = report(env)
    assert f"<@{env.author.id}>" in kwargs["embed"].description
    assert kwargs["view"].children[0].custom_id.endswith(f":{env.author.id}")
    assert msg.author.id == 77  # the message itself is left alone
    env.bot.dispatch.assert_not_called()


async def test_clean_user_app_reply_never_reaches_the_link_fixer(env):
    await env.cog.on_message(app_reply(env, "hello there"))
    env.bot.dispatch.assert_not_called()
    env.reports.send.assert_not_awaited()


async def test_server_installed_app_reply_is_not_moderated(env):
    await env.cog.on_message(app_reply(env, "badword", guild_installed=True))
    env.author.timeout.assert_not_awaited()
    env.reports.send.assert_not_awaited()


async def test_user_app_reply_by_a_departed_invoker_is_skipped(env):
    msg = app_reply(env, "badword")
    msg.interaction_metadata = metadata(999)
    await env.cog.on_message(msg)
    env.reports.send.assert_not_awaited()


async def test_deferred_user_app_reply_filled_by_an_edit_is_caught(env):
    msg = app_reply(env, "")
    await env.cog.on_message(msg)
    msg.content = "badword"
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    env.author.timeout.assert_awaited_once()
    env.general.get_partial_message.assert_called_once_with(msg.id)


def test_app_reply_as_invoker_copies_the_message():
    invoker = fake_member(42)
    guild = MagicMock(get_member=lambda uid: invoker if uid == 42 else None)
    msg = SimpleNamespace(
        id=1, author=fake_member(77, bot=True), guild=guild, interaction_metadata=metadata(42)
    )
    reply = messages.app_reply_as_invoker(msg)  # type: ignore[arg-type]
    assert reply is not None and reply.author is invoker and reply.id == 1
    assert msg.author.id == 77
    msg.interaction_metadata = None
    assert messages.app_reply_as_invoker(msg) is None  # type: ignore[arg-type]


async def test_clicked_app_reply_is_the_app_users(env):
    """A click by another member on env.author's user-installed app's message:
    the app's public reply is env.author's (the authorizing user), not the
    clicker's."""
    clicker = fan(60)
    env.guild.members.append(clicker)
    msg = app_reply(env, "you badword")
    msg.interaction_metadata = clicked(clicker.id, env.author.id)
    msg.type = discord.MessageType.default
    await env.cog.on_message(msg)

    env.author.timeout.assert_awaited_once()
    clicker.timeout.assert_not_awaited()
    assert "<@42>" in report(env)["embed"].description


@pytest.mark.parametrize("app_user_id", [None, 999])  # Discord didn't say / not in the server
async def test_clicked_app_reply_of_an_unknown_app_user_is_only_reported(env, app_user_id):
    """The clicker stands in, but didn't write it: a LOW report, no timeout,
    no quarantine, nothing deleted."""
    clicker = fan(60)
    env.guild.members.append(clicker)
    msg = app_reply(env, "you badword https://x.example/a.zip")  # HIGH and SECURITY
    msg.interaction_metadata = clicked(clicker.id, app_user_id)
    await env.cog.on_message(msg)

    clicker.timeout.assert_not_awaited()
    env.author.timeout.assert_not_awaited()
    env.general.get_partial_message.assert_not_called()
    clicker.send.assert_not_awaited()
    kwargs = report(env)
    assert kwargs["content"] is None and "<@60>" in kwargs["embed"].description
    detected = next(f.value for f in kwargs["embed"].fields if f.name == "Detected")
    assert messages.CLICKED_APP_REPLY in detected


def test_app_user_id_and_report_only_reply():
    modal = discord.InteractionType.modal_submit
    assert messages.app_user_id(metadata(42)) == 42  # a command: its own install
    assert messages.app_user_id(metadata(42, owners={})) == 42  # a command needs no owners entry
    assert messages.app_user_id(clicked(60, 42)) == 42
    assert messages.app_user_id(clicked(60, None)) is None
    assert messages.app_user_id(metadata(60, kind=modal, owners={})) is None
    reply: Any = SimpleNamespace(author=fake_member(60), interaction_metadata=clicked(60, None))
    assert messages.report_only_reply(reply)
    reply.interaction_metadata = clicked(60, 60)  # their own app's message
    assert not messages.report_only_reply(reply)
    reply.interaction_metadata = None  # a member's own message
    assert not messages.report_only_reply(reply)


def test_embeds_are_scanned_only_in_app_replies():
    embed = discord.Embed(title="T", description="D", url="https://x.example/a")
    embed.add_field(name="N", value="V").set_footer(text="F").set_author(name="A")
    member_post: Any = SimpleNamespace(content="see", embeds=[embed])
    assert messages.message_text(member_post) == "see"  # a link preview, not theirs
    member_post.interaction_metadata = metadata(42)
    assert messages.message_text(member_post).split("\n") == [
        "see",
        "T",
        "D",
        "https://x.example/a",
        "A",
        "F",
        "N",
        "V",
    ]


def link_button_row(url: str) -> Any:
    return _component_factory(
        {
            "type": 1,
            "id": 1,
            "components": [
                {"type": 2, "id": 2, "style": 5, "label": "Claim", "url": url},
                {"type": 2, "id": 3, "style": 1, "label": "x", "custom_id": "c"},
            ],
        },
        None,  # type: ignore[arg-type]
    )


def v2_container(text: str, url: str) -> Any:
    """Components v2: a container with a text display and a section whose
    accessory is a link button."""
    section = {
        "type": 9,
        "id": 6,
        "components": [{"type": 10, "id": 7, "content": "see"}],
        "accessory": {"type": 2, "id": 8, "style": 5, "label": "go", "url": url},
    }
    container = {
        "type": 17,
        "id": 4,
        "components": [{"type": 10, "id": 5, "content": text}, section],
    }
    return _component_factory(container, None)  # type: ignore[arg-type]


def test_app_reply_components_are_scanned():
    reply: Any = SimpleNamespace(
        content="click below",
        embeds=[],
        components=[link_button_row("https://evil.example/gift")],
    )
    assert messages.message_text(reply) == "click below"  # a member's message has no components
    reply.interaction_metadata = metadata(42)
    assert messages.message_text(reply).split("\n") == ["click below", "https://evil.example/gift"]
    reply.components = [v2_container("free nitro", "https://evil.example/s")]
    assert messages.message_text(reply).split("\n") == [
        "click below",
        "free nitro",
        "see",
        "https://evil.example/s",
    ]


def test_forwarded_embeds_and_components_are_scanned():
    authored = discord.Embed(description="[Claim your Nitro](https://evil.example/gift)")
    preview = discord.Embed.from_dict(
        {"type": "article", "title": "Preview title", "url": "https://news.example/a"}
    )
    snapshot = SimpleNamespace(
        content="",
        attachments=[],
        embeds=[authored, preview],
        components=[link_button_row("https://evil.example/button")],
    )
    forward: Any = SimpleNamespace(content="", embeds=[], message_snapshots=[snapshot])
    # the forwarded app's embed and button, not Discord's preview of a link
    assert messages.message_text(forward).split("\n") == [
        "[Claim your Nitro](https://evil.example/gift)",
        "https://evil.example/button",
    ]


async def test_forwarded_app_embed_runs_the_detectors(env):
    msg = fake_message(env.author, env.guild, env.general, "")
    snapshot = SimpleNamespace(
        content="", attachments=[], embeds=[discord.Embed(title="badword")], components=[]
    )
    msg.message_snapshots = [snapshot]
    await env.cog.on_message(msg)
    env.author.timeout.assert_awaited_once()


# --- polls ------------------------------------------------------------------------


async def test_poll_question_and_answers_are_scanned(env):
    msg = fake_message(env.author, env.guild, env.general, "")
    msg.poll = SimpleNamespace(
        question="best team?",
        answers=[SimpleNamespace(text="leafs"), SimpleNamespace(text="badword")],
    )
    assert messages.to_message_info(msg).content == "best team?\nleafs\nbadword"
    await env.cog.on_message(msg)
    env.author.timeout.assert_awaited_once()
    env.general.get_partial_message.assert_called_once_with(msg.id)


# --- thread titles ---------------------------------------------------------------


async def test_flagged_new_thread_is_renamed_and_its_creator_muted(env):
    t = thread(env, "badword fans")
    await env.cog.on_thread_create(t)

    t.edit.assert_awaited_once()
    assert t.edit.await_args.kwargs["name"] == name_checks.RENAMED_THREAD
    env.author.timeout.assert_awaited_once()
    assert env.author.timeout.await_args.args[0] == timedelta(minutes=60)
    kwargs = report(env)
    assert kwargs["embed"].title == "Thread title flagged"
    assert kwargs["content"] == "<@&500>"  # HIGH pings
    fields = {f.name: f.value for f in kwargs["embed"].fields}
    assert fields["Name"].startswith("Thread renamed to")
    assert "Deleted" not in fields["Action"]
    assert (
        "changed your thread <#555> and muted you for 60 min"
        in (env.author.send.await_args.args[0])
    )


async def test_flagged_rename_goes_back_to_the_clean_title(env):
    audit_log(env, renamed(env.author.id, "heck yes"))
    await env.cog.on_thread_update(thread(env, "game thread"), t := thread(env, "heck yes"))
    assert t.edit.await_args.kwargs["name"] == "game thread"
    env.author.timeout.assert_not_awaited()  # WARN: renamed and warned, no mute
    assert "changed your thread" in env.author.send.await_args.args[0]


async def test_rename_never_goes_back_to_a_flagged_title(env):
    audit_log(env, renamed(env.author.id, "heck yes"))
    await env.cog.on_thread_update(thread(env, "heck"), t := thread(env, "heck yes"))
    assert t.edit.await_args.kwargs["name"] == name_checks.RENAMED_THREAD


async def test_thread_renamed_by_a_non_owner_is_the_renamers(env):
    """A team mod (manage_threads, not staff) renaming a member's thread to a
    slur: the renamer is muted and reported, never the thread's owner."""
    team_mod = fan(60, guild=env.guild)
    env.guild.members.append(team_mod)
    audit_log(
        env,
        renamed(env.author.id, "badword", thread_id=556),  # another thread
        renamed(team_mod.id, "badword fans"),
        renamed(env.author.id, "badword fans", seconds_ago=600),  # an older rename
    )
    await env.cog.on_thread_update(thread(env, "game thread"), t := thread(env, "badword fans"))

    assert t.edit.await_args.kwargs["name"] == "game thread"
    team_mod.timeout.assert_awaited_once()
    env.author.timeout.assert_not_awaited()
    env.author.send.assert_not_awaited()
    kwargs = report(env)
    assert "<@60>" in kwargs["embed"].description
    assert kwargs["view"].children[0].custom_id.endswith(":60")
    assert "changed the title you gave <#555>" in team_mod.send.await_args.args[0]


async def test_a_new_account_s_link_in_another_s_thread_title_is_reported(env):
    """A title with a link is judged as the renamer's even when it is clean as
    its owner's: `new_account_link` depends on whose account it is."""
    newcomer_id = discord.utils.time_snowflake(discord.utils.utcnow() - timedelta(days=1))
    newcomer = fan(newcomer_id, guild=env.guild)
    env.guild.members.append(newcomer)
    title = "join us https://x.example/invite"
    audit_log(env, renamed(newcomer_id, title))
    await env.cog.on_thread_update(thread(env, "game thread"), t := thread(env, title))

    t.edit.assert_not_awaited()  # LOW: reported only
    kwargs = report(env)
    assert f"<@{newcomer_id}>" in kwargs["embed"].description
    assert "new_account_link" in kwargs["embed"].fields[0].value
    newcomer.timeout.assert_not_awaited()


async def test_thread_renamed_by_staff_or_a_bot_is_left_alone(env):
    staff = fan(43, perms=discord.Permissions(manage_guild=True))
    env.guild.members.append(staff)
    for renamer in (43, 44):  # staff, and a bot not in the cache
        audit_log(env, renamed(renamer, "heck yes"))
        await env.cog.on_thread_update(thread(env, "game"), t := thread(env, "heck yes"))
        t.edit.assert_not_awaited()
    env.reports.send.assert_not_awaited()
    env.author.send.assert_not_awaited()


@pytest.mark.parametrize(
    "log",
    [
        {},  # no entry
        {"entries": [renamed(42, "badword", seconds_ago=600)]},  # too old to be this rename
        {"entries": [renamed(42, "other title")]},  # a rename to another title
        {"refused": True},  # no View Audit Log
    ],
)
async def test_thread_rename_by_someone_unknown_mutes_no_one(env, log):
    """When the audit log doesn't say who renamed it, the title still goes
    and is reported (LOW, no ping), but the owner isn't muted or warned."""
    audit_log(env, *log.get("entries", ()), refused=log.get("refused", False))
    await env.cog.on_thread_update(thread(env, "game thread"), t := thread(env, "badword"))

    assert t.edit.await_args.kwargs["name"] == "game thread"
    env.author.timeout.assert_not_awaited()
    env.author.send.assert_not_awaited()
    kwargs = report(env)
    assert kwargs["content"] is None  # LOW: no ping
    assert [b.custom_id.split(":")[1] for b in kwargs["view"].children] == list(buttons.LOW_BUTTONS)
    fields = {f.name: f.value for f in kwargs["embed"].fields}
    assert fields["Name"] == f"Thread renamed back; {name_checks.UNKNOWN_NAMER}"
    assert fields["Action"] == "Reported only (no timeout)."


async def test_thread_rename_by_someone_unknown_of_a_staff_thread_is_skipped(env):
    staff = fan(43, perms=discord.Permissions(manage_guild=True))
    env.guild.members.append(staff)
    audit_log(env)
    await env.cog.on_thread_update(thread(env, "game", 43), t := thread(env, "badword", 43))
    t.edit.assert_not_awaited()
    env.reports.send.assert_not_awaited()


async def test_a_clean_rename_never_reads_the_audit_log(env):
    audit_log(env)
    await env.cog.on_thread_update(thread(env, "badword"), t := thread(env, "game thread"))
    env.guild.audit_logs.assert_not_called()  # e.g. Vezina's own rename back
    t.edit.assert_not_awaited()


async def test_thread_titles_of_staff_bots_and_unknown_owners_are_skipped(env):
    staff = fake_member(43, perms=discord.Permissions(manage_guild=True))
    bot = fake_member(44, bot=True)
    env.guild.members += [staff, bot]
    for owner_id in (43, 44, 999):
        t = thread(env, "badword", owner_id)
        await env.cog.on_thread_create(t)
        t.edit.assert_not_awaited()
    env.reports.send.assert_not_awaited()


async def test_thread_update_without_a_new_title_is_ignored(env):
    t = thread(env, "badword")
    await env.cog.on_thread_update(thread(env, "badword"), t)
    t.edit.assert_not_awaited()


async def test_low_thread_title_is_only_reported(env):
    t = thread(env, "meh")
    await env.cog.on_thread_create(t)
    t.edit.assert_not_awaited()
    env.author.send.assert_not_awaited()
    assert report(env)["content"] is None


async def test_thread_rename_refused_is_reported_as_a_problem(env):
    t = thread(env, "heck")
    t.edit.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    await env.cog.on_thread_create(t)
    fields = {f.name: f.value for f in report(env)["embed"].fields}
    assert "Could not change the thread title" in fields["Problems"]
    env.author.send.assert_not_awaited()


# --- nicknames ---------------------------------------------------------------------


async def test_flagged_nickname_is_reset_and_member_warned(env):
    await env.cog.check_nickname(*nick_update(env, None, "heck yeah"))
    env.author.edit.assert_awaited_once()
    assert env.author.edit.await_args.kwargs["nick"] is None
    env.author.timeout.assert_not_awaited()
    assert report(env)["embed"].title == "Nickname flagged"
    assert "changed your nickname" in env.author.send.await_args.args[0]


async def test_severe_nickname_also_mutes(env):
    await env.cog.check_nickname(*nick_update(env, "bob", "badword"))
    env.author.timeout.assert_awaited_once()
    env.author.edit.assert_awaited_once()


async def test_repeat_nickname_is_reset_without_a_second_report(env):
    await env.cog.check_nickname(*nick_update(env, None, "heck"))
    await env.cog.check_nickname(*nick_update(env, None, "heck heck"))
    assert env.author.edit.await_count == 2
    assert env.reports.send.await_count == 1
    assert env.author.send.await_count == 1


async def test_unchanged_cleared_or_staff_nicknames_are_skipped(env):
    await env.cog.check_nickname(*nick_update(env, "badword", "badword"))
    await env.cog.check_nickname(*nick_update(env, "badword", None))
    env.author.guild_permissions = discord.Permissions(manage_guild=True)
    await env.cog.check_nickname(*nick_update(env, None, "badword"))
    env.author.edit.assert_not_awaited()
    env.reports.send.assert_not_awaited()


async def test_cleared_nickname_showing_a_flagged_display_name_hides_it(env):
    env.author.global_name = "badword"
    old, after = nick_update(env, "bob", None)
    after.display_name = "badword"  # no nickname: the global display name shows
    await env.cog.check_nickname(old, after)
    env.author.edit.assert_awaited_once()
    assert env.author.edit.await_args.kwargs["nick"] == name_checks.RENAMED_MEMBER
    env.author.timeout.assert_awaited_once()  # severe: HIGH
    assert report(env)["embed"].title == "Display name flagged"
    assert "changed your display name here" in env.author.send.await_args.args[0]


async def test_new_global_display_name_is_checked(env):
    env.bot.guilds = [env.guild]
    env.author.display_name = "heck yeah"
    before, after = SimpleNamespace(display_name="fan42"), SimpleNamespace(id=42)
    after.display_name = "heck yeah"
    await env.cog.on_user_update(before, after)
    assert env.author.edit.await_args.kwargs["nick"] == name_checks.RENAMED_MEMBER
    env.author.timeout.assert_not_awaited()  # WARN: hidden and warned
    assert "changed your display name here" in env.author.send.await_args.args[0]

    env.author.edit.reset_mock()
    env.author.nick = env.author.display_name = "bob"  # a nickname hides it: not shown
    await env.cog.on_user_update(before, after)
    env.author.edit.assert_not_awaited()


async def test_newcomer_with_a_flagged_display_name(env):
    env.author.display_name = "heck"
    await env.cog.on_member_join(env.author)
    assert env.author.edit.await_args.kwargs["nick"] == name_checks.RENAMED_MEMBER
    env.author.display_name = "fan42"
    env.author.edit.reset_mock()
    await env.cog.on_member_join(env.author)
    env.author.edit.assert_not_awaited()


# --- file names ----------------------------------------------------------------------


async def test_file_names_and_alt_text_run_the_word_lists(env):
    msg = fake_message(env.author, env.guild, env.general, "look")
    msg.attachments = [SimpleNamespace(filename="badword.png", description=None)]
    await env.cog.on_message(msg)
    env.author.timeout.assert_awaited_once()
    env.general.get_partial_message.assert_called_once_with(msg.id)
    detected = next(f.value for f in report(env)["embed"].fields if f.name == "Detected")
    assert "file name or description" in detected

    alt = fake_message(env.author, env.guild, env.general, "look")
    alt.attachments = [SimpleNamespace(filename="cat.png", description="heck")]
    assert [v.detector for v in env.cog.file_name_verdicts(alt, messages.to_message_info(alt))] == [
        "pg13_word"
    ]


async def test_file_names_are_not_read_as_links(env):
    """Only the word lists read file names: "discord-gift.png" isn't a link."""
    msg = fake_message(env.author, env.guild, env.general, "look")
    msg.attachments = [SimpleNamespace(filename="discord-gift.png", description=None)]
    assert env.cog.file_name_verdicts(msg, messages.to_message_info(msg)) == []


async def test_name_verdicts_never_quarantine(env):
    class Loud:
        name = "dangerous_link"

        def check(self, msg, history):
            return Verdict(Severity.SECURITY, "x", self.name, (msg.message_id,))

    env.cog.detectors = [Loud()]
    verdicts = env.cog.name_verdicts(env.author.id, "anything", 1)
    assert [v.severity for v in verdicts] == [Severity.HIGH]


def test_name_notice():
    text = name_checks.name_notice("Hub", ["changed your nickname"], ["severe_word", "pg13_word"])
    assert text.startswith("**Hub**: Vezina changed your nickname for a word that isn't allowed")
    assert "/feedback" in text
    assert "words or links that aren't allowed here" in name_checks.name_notice("Hub", ["x"], [])
