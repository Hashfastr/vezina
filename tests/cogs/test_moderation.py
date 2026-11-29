from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina.cogs import moderation as mod
from vezina.config import Config
from vezina.linkfix import store as linkfix_store
from vezina.moderation.detectors import Severity
from vezina.moderation.reports import create_report
from vezina.moderation.wordlists import Wordlists

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
WORDS = Wordlists(
    severe=frozenset({"badword"}), report=frozenset({"meh"}), phishing_domains=frozenset()
)


def fake_role(name, role_id=500):
    role = MagicMock(spec=discord.Role)
    role.name, role.id, role.mention = name, role_id, f"<@&{role_id}>"
    return role


def fake_member(member_id=42, roles=(), perms=None, top=0):
    member = MagicMock(spec=discord.Member)
    member.id, member.bot, member.mention = member_id, False, f"<@{member_id}>"
    member.roles = list(roles)
    member.top_role = top  # only compared with >
    member.guild_permissions = perms or discord.Permissions.none()
    member.created_at = T0 - timedelta(days=365)
    member.timeout = AsyncMock()
    return member


def fake_text_channel(channel_id, name="general"):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id, channel.name = channel_id, name
    channel.send = AsyncMock()
    partial = MagicMock()
    partial.delete = AsyncMock()
    channel.get_partial_message = MagicMock(return_value=partial)
    return channel


def fake_guild(channels, roles=(), members=()):
    guild = MagicMock(spec=discord.Guild)
    guild.text_channels = list(channels)
    guild.roles = list(roles)
    by_id = {c.id: c for c in channels}
    guild.get_channel_or_thread = MagicMock(side_effect=by_id.get)
    members_by_id = {m.id: m for m in members}
    guild.get_member = MagicMock(side_effect=members_by_id.get)
    guild.ban = AsyncMock()
    return guild


_ids = iter(range(1000, 100_000))
NOTHING: Any = None  # from_custom_id ignores its interaction and item


async def report_field(db, report_id, field):
    report = await db.fetchone("SELECT * FROM mod_reports WHERE id = ?", (report_id,))
    assert report is not None
    return report[field]


def fake_message(author, guild, channel, content="hello", files=()) -> Any:
    return SimpleNamespace(
        id=next(_ids),
        author=author,
        guild=guild,
        channel=channel,
        content=content,
        attachments=[SimpleNamespace(filename=f) for f in files],
        created_at=T0,
        jump_url="https://discord.com/channels/1/2/3",
    )


@pytest.fixture
def env(db):
    moderator_role = fake_role("Moderator")
    reports = fake_text_channel(900, "mod-reports")
    general = fake_text_channel(10)
    author = fake_member()
    guild = fake_guild([reports, general], roles=[moderator_role], members=[author])
    bot: Any = SimpleNamespace(
        config=Config(), db=db, add_dynamic_items=MagicMock(), dispatch=MagicMock()
    )
    cog = mod.Moderation(bot, WORDS)
    bot.get_cog = lambda name: cog if name == mod.COG_NAME else None
    return SimpleNamespace(
        cog=cog,
        bot=bot,
        guild=guild,
        reports=reports,
        general=general,
        author=author,
        role=moderator_role,
    )


def test_to_message_info():
    author = fake_member()
    msg = fake_message(author, None, fake_text_channel(10), "hi", files=["a.png"])
    info = mod.to_message_info(msg)
    assert info.attachment_filenames == ("a.png",)
    assert info.account_created_at == author.created_at
    assert info.channel_id == 10


async def test_high_times_out_deletes_and_pings(env):
    msg = fake_message(env.author, env.guild, env.general, "you badword")
    await env.cog.on_message(msg)

    env.author.timeout.assert_awaited_once()
    assert env.author.timeout.await_args.args[0] == timedelta(minutes=60)
    env.general.get_partial_message.assert_called_once_with(msg.id)
    env.general.get_partial_message.return_value.delete.assert_awaited_once()

    kwargs = env.reports.send.await_args.kwargs
    assert kwargs["content"] == "<@&500>"
    assert kwargs["allowed_mentions"].roles == [env.role]
    assert kwargs["allowed_mentions"].everyone is False
    assert "badword" not in kwargs["embed"].description
    ids = [item.custom_id for item in kwargs["view"].children]
    assert ids[0].startswith("mod:unmute:") and ids[0].endswith(":42")
    assert kwargs["view"].timeout is None
    report_id = int(ids[0].split(":")[2])
    assert await report_field(env.bot.db, report_id, "severity") == "high"


async def test_high_repeat_deletes_but_does_not_report_again(env):
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    second = fake_message(env.author, env.guild, env.general, "badword again")
    await env.cog.on_message(second)
    assert env.author.timeout.await_count == 1
    assert env.reports.send.await_count == 1
    env.general.get_partial_message.assert_called_with(second.id)


async def test_deletes_across_channels_using_index(env):
    other = fake_text_channel(11)
    env.guild.get_channel_or_thread.side_effect = {10: env.general, 11: other, 900: env.reports}.get
    first = fake_message(env.author, env.guild, other, "check this out")
    await env.cog.on_message(first)
    env.cog.detectors = [  # force a HIGH verdict naming both messages
        SimpleNamespace(
            name="x",
            check=lambda m, h: mod.Verdict(Severity.HIGH, "x", "x", (first.id, m.message_id)),
        )
    ]
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "again"))
    other.get_partial_message.assert_called_once_with(first.id)


async def test_only_passed_messages_reach_clean_message_listeners(env):
    """The link fixer listens to on_clean_message: a flagged message never gets there."""
    clean = fake_message(env.author, env.guild, env.general, "https://x.com/a/status/1")
    await env.cog.on_message(clean)
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, clean)
    env.bot.dispatch.reset_mock()
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "meh"))
    env.bot.dispatch.assert_not_called()
    moderator = fake_member(7, roles=[env.role])  # not scanned, but passed on
    from_mod = fake_message(moderator, env.guild, env.general, "badword")
    await env.cog.on_message(from_mod)
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, from_mod)


async def test_deleting_an_original_deletes_its_fixed_link_post(env):
    other = fake_text_channel(11)
    env.guild.get_channel_or_thread.side_effect = {10: env.general, 11: other, 900: env.reports}.get
    first = fake_message(env.author, env.guild, env.general, "https://x.com/a/status/1")
    await env.cog.on_message(first)
    await linkfix_store.add(env.bot.db, 777, first.id, 11, env.author.id)  # reposted in 11
    env.cog.detectors = [  # a burst: the HIGH verdict names the earlier message too
        SimpleNamespace(
            name="x",
            check=lambda m, h: mod.Verdict(Severity.HIGH, "x", "x", (first.id, m.message_id)),
        )
    ]
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "again"))
    other.get_partial_message.assert_called_once_with(777)
    other.get_partial_message.return_value.delete.assert_awaited_once()


async def test_delete_ignores_not_found(env):
    env.general.get_partial_message.return_value.delete.side_effect = discord.NotFound(
        MagicMock(status=404), "gone"
    )
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    env.reports.send.assert_awaited_once()


async def test_low_reports_without_mentions_or_timeout(env):
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "meh"))
    env.author.timeout.assert_not_awaited()
    env.general.get_partial_message.assert_not_called()
    kwargs = env.reports.send.await_args.kwargs
    assert kwargs["content"] is None
    assert kwargs["allowed_mentions"].roles is False and kwargs["allowed_mentions"].users is False
    ids = [item.custom_id for item in kwargs["view"].children]
    assert [i.split(":")[1] for i in ids] == ["mute", "dismiss", "ban"]


async def test_low_throttled(env):
    for _ in range(2):
        await env.cog.on_message(fake_message(env.author, env.guild, env.general, "meh"))
    assert env.reports.send.await_count == 1


async def test_moderator_and_bot_and_dm_ignored(env):
    moderator = fake_member(7, roles=[env.role])
    await env.cog.on_message(fake_message(moderator, env.guild, env.general, "badword"))
    bot_user = fake_member(8)
    bot_user.bot = True
    await env.cog.on_message(fake_message(bot_user, env.guild, env.general, "badword"))
    await env.cog.on_message(fake_message(env.author, None, env.general, "badword"))
    env.reports.send.assert_not_awaited()
    moderator.timeout.assert_not_awaited()
    env.author.timeout.assert_not_awaited()


async def test_missing_report_channel_and_role_do_not_crash(env, caplog):
    env.guild.text_channels = [env.general]
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    env.author.timeout.assert_awaited_once()
    assert "mod-reports" in caplog.text

    env.guild.text_channels = [env.reports, env.general]
    env.guild.roles = []
    other = fake_member(43)
    await env.cog.on_message(fake_message(other, env.guild, env.general, "badword"))
    kwargs = env.reports.send.await_args.kwargs
    assert kwargs["content"] is None
    assert kwargs["allowed_mentions"].roles is False
    assert "moderator role" in caplog.text


async def test_timeout_forbidden_still_reports(env):
    env.author.timeout.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    embed = env.reports.send.await_args.kwargs["embed"]
    assert any(f.name == "Problems" for f in embed.fields)


async def test_cog_load_registers_dynamic_items(env):
    await env.cog.cog_load()
    env.bot.add_dynamic_items.assert_called_once_with(mod.ReportButton)
    env.cog.prune.cancel()


async def test_prune_loop(env):
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "meh"))
    await env.cog.prune.coro(env.cog)
    assert env.cog.history.recent(42, 10, T0) == []


async def test_button_custom_id_round_trip():
    button = mod.ReportButton("ban", 5, 42)
    assert button.item.custom_id == "mod:ban:5:42"
    match = mod.ReportButton.__discord_ui_compiled_template__.fullmatch("mod:unmute:12:99")
    parsed = await mod.ReportButton.from_custom_id(NOTHING, NOTHING, match)
    assert (parsed.action, parsed.report_id, parsed.user_id) == ("unmute", 12, 99)
    assert mod.ReportButton.__discord_ui_compiled_template__.fullmatch("mod:nuke:1:2") is None


def fake_interaction(env, clicker, embeds=None) -> Any:
    return SimpleNamespace(
        client=env.bot,
        guild=env.guild,
        user=clicker,
        message=SimpleNamespace(embeds=embeds if embeds is not None else [discord.Embed()]),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )


async def test_button_rejects_non_moderator(env):
    rid = await create_report(env.bot.db, 42, Severity.HIGH, "x", 1)
    interaction = fake_interaction(env, fake_member(50))
    await mod.handle_report_action(interaction, "unmute", rid, 42)
    interaction.response.send_message.assert_awaited_once()
    env.author.timeout.assert_not_awaited()
    assert await report_field(env.bot.db, rid, "status") == "open"


async def test_button_unmute_updates_status_and_embed(env):
    rid = await create_report(env.bot.db, 42, Severity.HIGH, "x", 1)
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    clicker = staff(7, env.role, moderate_members=True)
    interaction = fake_interaction(env, clicker)
    await mod.handle_report_action(interaction, "unmute", rid, 42)
    env.author.timeout.assert_awaited_with(None, reason=f"Report handled by {clicker}")
    assert await report_field(env.bot.db, rid, "status") == "unmuted"
    embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert embed.fields[-1].value == "Unmuted by <@7>"
    # Unmuting clears the incident, so a new offence is actioned again.
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    assert env.author.timeout.await_count == 3


async def test_button_keep_muted_extends_the_timeout(env):
    rid = await create_report(env.bot.db, 42, Severity.HIGH, "x", 1)
    interaction = fake_interaction(env, staff(7, env.role, moderate_members=True))
    await mod.handle_report_action(interaction, "keep", rid, 42)
    assert env.author.timeout.await_args.args[0] == timedelta(hours=24)
    assert await report_field(env.bot.db, rid, "status") == "kept_muted"


async def test_button_ban_is_for_administrators_only(env):
    rid = await create_report(env.bot.db, 42, Severity.HIGH, "x", 1)
    for clicker in (fake_member(7, roles=[env.role]), staff(9, env.role, ban_members=True)):
        interaction = fake_interaction(env, clicker)
        await mod.handle_report_action(interaction, "ban", rid, 42)
        env.guild.ban.assert_not_awaited()
        assert "administrators" in interaction.response.send_message.await_args.args[0]

    banner = staff(8, env.role, administrator=True)
    interaction = fake_interaction(env, banner)
    await mod.handle_report_action(interaction, "ban", rid, 42)
    env.guild.ban.assert_awaited_once()
    assert env.guild.ban.await_args.args[0].id == 42
    assert await report_field(env.bot.db, rid, "status") == "banned"


async def test_button_mute_missing_member(env):
    rid = await create_report(env.bot.db, 99, Severity.LOW, "x", 1)
    interaction = fake_interaction(env, staff(7, env.role, moderate_members=True))
    await mod.handle_report_action(interaction, "mute", rid, 99)
    assert "no longer" in interaction.response.send_message.await_args.args[0]
    assert await report_field(env.bot.db, rid, "status") == "open"


async def test_button_discord_error_reported(env):
    rid = await create_report(env.bot.db, 42, Severity.LOW, "x", 1)
    env.author.timeout.side_effect = discord.Forbidden(MagicMock(status=403), "nope")
    interaction = fake_interaction(env, staff(7, env.role, moderate_members=True))
    await mod.handle_report_action(interaction, "mute", rid, 42)
    assert "refused" in interaction.response.send_message.await_args.args[0]
    assert await report_field(env.bot.db, rid, "status") == "open"


def staff(uid, role, top=10, **perms):
    return fake_member(uid, roles=[role], perms=discord.Permissions(**perms), top=top)


async def test_button_checks_timeout_permission_and_role_order(env):
    rid = await create_report(env.bot.db, 42, Severity.LOW, "x", 1)
    no_perm = fake_interaction(env, staff(7, env.role))
    await mod.handle_report_action(no_perm, "mute", rid, 42)
    assert "Timeout Members" in no_perm.response.send_message.await_args.args[0]

    env.author.top_role = 10  # reported member ranks as high as the clicker
    equal = fake_interaction(env, staff(7, env.role, top=10, moderate_members=True))
    await mod.handle_report_action(equal, "mute", rid, 42)
    assert "at or above" in equal.response.send_message.await_args.args[0]
    env.author.timeout.assert_not_awaited()

    env.author.top_role = 0
    env.author.roles = [env.role]  # since promoted to moderator
    late = fake_interaction(env, staff(7, env.role, top=10, administrator=True))
    await mod.handle_report_action(late, "ban", rid, 42)
    env.guild.ban.assert_not_awaited()


async def test_edited_in_slur_is_caught_once(env):
    msg = fake_message(env.author, env.guild, env.general, "nice goal")
    await env.cog.on_message(msg)
    env.author.timeout.assert_not_awaited()

    msg.content = "nice goal you badword"
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    env.author.timeout.assert_awaited_once()

    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))  # link-preview edit
    env.author.timeout.assert_awaited_once()


async def test_forwarded_message_content_is_scanned(env):
    msg = fake_message(env.author, env.guild, env.general, "")
    msg.message_snapshots = [SimpleNamespace(content="badword", attachments=[])]
    await env.cog.on_message(msg)
    env.author.timeout.assert_awaited_once()


async def test_report_handled_once_even_with_two_clicks(env):
    rid = await create_report(env.bot.db, 42, Severity.HIGH, "x", 1)
    first = fake_interaction(env, staff(7, env.role, moderate_members=True))
    second = fake_interaction(env, staff(8, env.role, administrator=True))
    await mod.handle_report_action(first, "unmute", rid, 42)
    await mod.handle_report_action(second, "ban", rid, 42)
    assert "already handled" in second.response.send_message.await_args.args[0]
    env.guild.ban.assert_not_awaited()
    assert await report_field(env.bot.db, rid, "status") == "unmuted"
    assert first.response.edit_message.await_args.kwargs["view"] is None  # buttons gone


async def test_moderators_pinged_once_per_minute_across_users(env):
    other = fake_member(43)
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, "badword"))
    await env.cog.on_message(fake_message(other, env.guild, env.general, "badword"))
    contents = [c.kwargs["content"] for c in env.reports.send.await_args_list]
    assert contents == ["<@&500>", None]  # second report arrives, without a ping


async def test_system_messages_are_not_moderated(env):
    pin = fake_message(env.author, env.guild, env.general, "badword")
    pin.type = discord.MessageType.pins_add
    await env.cog.on_message(pin)
    env.author.timeout.assert_not_awaited()
