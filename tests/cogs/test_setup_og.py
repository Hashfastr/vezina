"""vezina-30e: /setup-og (cogs.setup_og, temporary) gives OG Blackjack to every member."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord

from tests.fakes import (
    fake_guild,
    fake_interaction,
    fake_role,
    forbidden,
    http_error,
    invoke_checked,
    member,
    not_found,
)
from vezina.cogs import setup_og as cog_mod
from vezina.exile import store as exile_store
from vezina.permissions import NOT_ADMIN
from vezina.roles.og_blackjack import OG_BLACKJACK


def og_role(role_id: int = 99, perms: discord.Permissions | None = None) -> MagicMock:
    r = fake_role(OG_BLACKJACK, role_id)
    r.permissions = perms or discord.Permissions.none()
    return r


def admin(uid: int = 1) -> Any:
    return member(uid, guild_permissions=discord.Permissions(administrator=True))


def make(db, guild):
    bot = SimpleNamespace(db=db, journal=MagicMock())
    cog = cog_mod.SetupOg(cast(Any, bot))
    return cog, bot


async def run(cog, guild, user=None):
    inter = fake_interaction(user=user or admin(), guild=guild)
    ran = await invoke_checked(cog_mod.SetupOg.setup_og, cog, inter)
    return ran, inter


async def test_creates_the_role_and_gives_it_to_every_member(db):
    fans = [member(10), member(11, "Toronto Maple Leafs")]
    bot_member = member(12, bot=True)
    guild = fake_guild(members=[*fans, bot_member])
    cog, bot = make(db, guild)
    ran, inter = await run(cog, guild)
    assert ran
    guild.create_role.assert_awaited_once()
    kwargs = guild.create_role.await_args.kwargs
    assert kwargs["name"] == OG_BLACKJACK
    assert kwargs["permissions"] == discord.Permissions.none()
    assert (kwargs["hoist"], kwargs["mentionable"]) == (False, False)
    assert all(any(r.name == OG_BLACKJACK for r in m.roles) for m in fans)
    bot_member.add_roles.assert_not_awaited()
    assert inter.sent[-1][0] == (
        "Created the OG Blackjack role.\nGiven to 2 members; 0 already had it."
    )
    kind = bot.journal.write.call_args.args[0]
    line = bot.journal.write.call_args.kwargs["line"]
    assert kind == "setup_og"
    assert line == "🃏 <@1> ran /setup-og, creating the role: OG Blackjack given to 2 members"


async def test_rerun_skips_holders_and_the_exiled(db):
    og = og_role()
    holder, exiled, fan = member(10, og), member(11), member(12)
    await exile_store.add(db, 11, "", None)
    guild = fake_guild(roles=[og], members=[holder, exiled, fan])
    cog, _ = make(db, guild)
    _, inter = await run(cog, guild)
    guild.create_role.assert_not_awaited()
    holder.add_roles.assert_not_awaited()
    exiled.add_roles.assert_not_awaited()
    fan.add_roles.assert_awaited_once_with(og, reason=cog_mod.REASON)
    assert inter.sent[-1][0] == (
        "Found the OG Blackjack role.\nGiven to 1 members; 1 already had it.\nSkipped 1 exiled."
    )


async def test_members_only_see_a_refusal(db):
    fan = member(10)
    guild = fake_guild(members=[fan])
    cog, _ = make(db, guild)
    mod = member(2, guild_permissions=discord.Permissions(manage_guild=True))
    ran, inter = await run(cog, guild, mod)
    assert not ran
    assert inter.sent == [(NOT_ADMIN, {"ephemeral": True})]
    guild.create_role.assert_not_awaited()


async def test_a_role_granting_permissions_is_never_handed_out(db):
    og = og_role(perms=discord.Permissions(manage_messages=True))
    fan = member(10)
    guild = fake_guild(roles=[og], members=[fan])
    cog, bot = make(db, guild)
    _, inter = await run(cog, guild)
    fan.add_roles.assert_not_awaited()
    assert inter.sent[-1][0].startswith("⚠️ Not run: the OG Blackjack role grants permissions")
    bot.journal.write.assert_not_called()


async def test_failures_are_counted_and_a_refusal_stops_the_run(db):
    og = og_role()
    left, flaky, refused, after = member(10), member(11), member(12), member(13)
    left.add_roles = AsyncMock(side_effect=not_found())
    flaky.add_roles = AsyncMock(side_effect=http_error())
    refused.add_roles = AsyncMock(side_effect=forbidden())
    guild = fake_guild(roles=[og], members=[left, flaky, refused, after])
    cog, bot = make(db, guild)
    _, inter = await run(cog, guild)
    after.add_roles.assert_not_awaited()  # Discord would refuse every other member too
    text = inter.sent[-1][0]
    assert "1 left the server meanwhile." in text
    assert "⚠️ 1 failed (see the bot log): rerun /setup-og." in text
    assert "⚠️ Stopped: Discord refused to give the role" in text
    assert bot.journal.write.call_args.kwargs["line"].endswith("(incomplete)")


async def test_progress_is_shown_on_big_servers(db, monkeypatch):
    monkeypatch.setattr(cog_mod, "PROGRESS_EVERY", 2)
    guild = fake_guild(roles=[og_role()], members=[member(i) for i in range(10, 15)])
    cog, _ = make(db, guild)
    _, inter = await run(cog, guild)
    shown = [c.kwargs["content"] for c in inter.edit_original_response.await_args_list]
    assert shown == ["Giving OG Blackjack: 2/5…", "Giving OG Blackjack: 4/5…"]


async def test_one_run_at_a_time(db):
    guild = fake_guild(members=[member(10)])
    cog, _ = make(db, guild)
    async with cog.lock:
        _, inter = await run(cog, guild)
    assert inter.sent == [(cog_mod.OG_RUNNING, {"ephemeral": True})]
    guild.create_role.assert_not_awaited()


async def test_a_role_deleted_mid_run_stops_it(db):
    """vezina-gcm.5 (V-34): Unknown Role isn't members leaving: stop, don't count them."""
    og = og_role()
    first, second = member(10), member(11)
    unknown_role = {"code": cog_mod.UNKNOWN_ROLE, "message": "Unknown Role"}
    first.add_roles = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), unknown_role))
    guild = fake_guild(roles=[og], members=[first, second])
    cog, _ = make(db, guild)
    _, inter = await run(cog, guild)
    second.add_roles.assert_not_awaited()
    text = inter.sent[-1][0]
    assert "left the server" not in text
    assert "⚠️ Stopped: The OG Blackjack role was deleted meanwhile" in text


async def test_an_unchunked_server_is_chunked_first(db):
    """vezina-gcm.5 (V-34): right after a start the member cache may be partial."""
    late = member(11)
    guild = fake_guild(roles=[og_role()], members=[member(10)])
    guild.chunked = False
    guild.chunk = AsyncMock(side_effect=lambda: guild.members.append(late))
    cog, _ = make(db, guild)
    await run(cog, guild)
    guild.chunk.assert_awaited_once()
    late.add_roles.assert_awaited_once()
