from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.fakes import fake_interaction, fake_member, fake_role, invoke, invoke_checked
from vezina.cogs import linkbans as cog_mod
from vezina.config import Config
from vezina.moderation.linkbans import LinkBans
from vezina.permissions import NOT_MODERATOR


@pytest.fixture
async def env(db):
    events: list[tuple[str, dict]] = []
    bot: Any = SimpleNamespace(config=Config(), db=db)
    bot.journal = SimpleNamespace(write=lambda kind, **data: events.append((kind, data)))
    cog = cog_mod.LinkBansCog(bot)
    bot.get_cog = lambda name: cog if name == cog_mod.COG_NAME else None
    await cog.cog_load()
    staff = fake_member(11, roles=[fake_role("Moderator", 5)])
    return SimpleNamespace(cog=cog, bot=bot, db=db, events=events, staff=staff)


async def run(env, command, *args) -> str:
    i = fake_interaction(user=env.staff, guild=MagicMock(), client=env.bot)
    await invoke(command, env.cog, i, *args)
    ((content, kwargs),) = i.sent
    assert kwargs.get("ephemeral") is True
    return content


async def test_add_bans_the_site_logs_and_is_shared_through_link_bans(env):
    text = await run(env, env.cog.add, "https://evil.com/claim")
    assert text == "Banned `https://evil[.]com/claim` and its whole site."
    bans = cog_mod.link_bans(env.bot)
    assert bans is not None and bans is env.cog.bans
    assert bans.find(["https://x.evil.com/"]) is not None
    ((kind, data),) = env.events
    assert kind == "linkban" and data["action"] == "add" and data["host_wide"] is True
    assert "evil[.]com" in data["line"] and "evil.com" not in data["line"]
    row = await env.db.fetchone("SELECT source, banned_by FROM link_bans")
    assert row is not None and (row["source"], row["banned_by"]) == ("moderator", 11)
    assert "already banned" in await run(env, env.cog.add, "https://evil.com/other")
    assert len(env.events) == 1


async def test_add_on_shared_hosting(env):
    text = await run(env, env.cog.add, "https://bad.github.io/x")
    assert "shared hosting: this link only" in text
    assert "shared hosting" in await run(env, env.cog.add, "github.io")
    assert "isn't a link" in await run(env, env.cog.add, "hello")
    assert len(env.cog.bans.list()) == 1


async def test_add_a_bare_site(env):
    assert "whole site" in await run(env, env.cog.add, "evil[.]com")
    (ban,) = env.cog.bans.list()
    assert ban.url == "https://evil.com/" and ban.host_wide


async def test_list_pages_defanged_links_in_code(env):
    assert await run(env, env.cog.list_bans) == "No banned links."
    for n in range(cog_mod.PAGE_SIZE + 1):
        await env.cog.bans.add(env.db, f"https://bad.github.io/{n}", source="virustotal")
    first = await run(env, env.cog.list_bans)
    assert first.startswith(f"**Banned links ({cog_mod.PAGE_SIZE + 1})** · page 1/2")
    assert "`https://bad[.]github[.]io/" in first and "virustotal" in first
    second = await run(env, env.cog.list_bans, 5)  # past the end: the last page
    assert "page 2/2" in second and second.count("\n") == 1


async def test_remove_unbans_clears_the_scan_and_logs(env):
    await run(env, env.cog.add, "https://evil.com/x")
    await env.db.execute(
        "INSERT INTO link_scans (url, malicious, suspicious, harmless, undetected, checked_at) "
        "VALUES ('https://evil.com/x', 20, 0, 70, 0, '2026-01-01')"
    )
    text = await run(env, env.cog.remove, "https://evil.com/other")
    assert "isn't banned" in text and "`evil[.]com`: remove that instead" in text
    text = await run(env, env.cog.remove, "evil[.]com")
    assert text.startswith("Unbanned 1 link(s) on `evil[.]com`: VirusTotal won't")
    assert env.cog.bans.list() == [] and await env.db.fetchall("SELECT * FROM link_scans") == []
    kind, data = env.events[-1]
    assert kind == "linkban" and data["action"] == "remove" and data["removed"] == 1
    assert "isn't a link" in await run(env, env.cog.remove, "hello")


async def test_load_reads_stored_bans(env):
    await env.cog.bans.add(env.db, "https://evil.com/x", source="virustotal", score="14/94")
    fresh: Any = SimpleNamespace(config=Config(), db=env.db)
    again = cog_mod.LinkBansCog(fresh)
    await again.cog_load()
    assert [b.url for b in again.bans.list()] == ["https://evil.com/x"]
    assert cog_mod.link_bans(fresh) is again.bans


async def test_the_cog_uses_the_bots_loaded_bans(env):
    bans = LinkBans()
    bot: Any = SimpleNamespace(config=Config(), db=env.db, link_bans=bans)
    await env.cog.bans.add(env.db, "https://evil.com/x", source="moderator")
    cog = cog_mod.LinkBansCog(bot)
    await cog.cog_load()  # the bot loaded them (Vezina.setup_hook): not again
    assert cog.bans is bans and bans.list() == []


async def test_members_are_refused(env):
    i = fake_interaction(user=fake_member(12), guild=MagicMock(), client=env.bot)
    assert not await invoke_checked(env.cog.add, env.cog, i, "https://evil.com/x")
    assert i.sent == [(NOT_MODERATOR, {"ephemeral": True})]
    assert env.cog.bans.list() == []


async def test_load_bans_the_links_virustotal_flagged_before(env):
    for url, malicious in (("https://evil.com/x", 14), ("https://ok.com/", 0)):
        await env.db.execute(
            "INSERT INTO link_scans (url, malicious, suspicious, harmless, undetected, "
            "checked_at) VALUES (?, ?, 0, 80, 0, '2026-01-01T00:00:00+00:00')",
            (url, malicious),
        )
    again = cog_mod.LinkBansCog(env.bot)
    await again.cog_load()
    (ban,) = again.bans.list()
    assert (ban.url, ban.origin, ban.host_wide) == ("https://evil.com/x", "virustotal 14/94", False)


async def test_add_the_link_only(env):
    text = await run(env, env.cog.add, "https://evil.com/claim", False)
    assert text == "Banned `https://evil[.]com/claim` (this link only)."
    assert env.cog.bans.find(["https://evil.com/claim"]) is not None
    assert env.cog.bans.find(["https://evil.com/other"]) is None
    assert env.events[-1][1]["host_wide"] is False
    text = await run(env, env.cog.add, "https://evil.com/claim")  # whole_site: widened
    assert text == "Banned `https://evil[.]com/claim` and its whole site."
    assert env.cog.bans.find(["https://evil.com/other"]) is not None


async def test_remove_sticks_and_add_undoes_it(env):
    await env.cog.bans.add(env.db, "https://evil.com/x", source="virustotal", score="14/94")
    await run(env, env.cog.remove, "https://evil.com/x")
    assert env.cog.bans.allowed("https://evil.com/x")
    # VirusTotal flagging it again (or its old result at startup) doesn't re-ban it
    assert await env.cog.bans.add(env.db, "https://evil.com/x", source="virustotal") is None
    text = await run(env, env.cog.list_bans, 1, True)
    assert text.startswith("**Unbanned links (1)** · page 1/1")
    assert "`https://evil[.]com/x` · unbanned by <@11> · " in text
    assert "Banned `https://evil[.]com/x`" in await run(env, env.cog.add, "https://evil.com/x")
    assert not env.cog.bans.allowed("https://evil.com/x")
    assert await run(env, env.cog.list_bans, 1, True) == "No unbanned links."


async def test_add_an_ipv6_site(env):
    text = await run(env, env.cog.add, "https://[2001:db8::1]")
    assert text == "Banned `https://[2001:db8::1]/` and its whole site."
    assert env.cog.bans.find(["https://[2001:db8::1]/x"]) is not None


async def test_removing_a_shared_host_says_only_its_banned_links_are_allowed(env):
    await run(env, env.cog.add, "https://bit.ly/abc")
    text = await run(env, env.cog.remove, "bit.ly")
    assert text.startswith("Unbanned 1 link(s) on `bit[.]ly`: VirusTotal won't ban those links")
    assert "other links on this shared hosting are still checked" in text
    assert [a.target for a in env.cog.bans.list_allowed()] == ["https://bit.ly/abc"]


async def test_a_long_link_is_cut_to_fit_the_reply(env):
    url = "https://evil.com/" + "a" * 5000
    text = await run(env, env.cog.add, url, False)
    assert len(text) < 400 and text.startswith("Banned `https://evil[.]com/aaa")
    assert env.cog.bans.list()[0].url == url


async def test_list_shows_every_ban_on_some_page_however_long_the_links(env):
    urls = [f"https://evil{n}.com/" + "a" * 280 for n in range(cog_mod.PAGE_SIZE + 3)]
    for url in urls:
        await env.cog.bans.add(env.db, url, source="moderator", host_wide=False)
    first = await run(env, env.cog.list_bans)
    total = int(first.split("page 1/")[1].split("\n")[0])
    assert total > 2  # by size: fewer than PAGE_SIZE of these fit a reply
    shown = [await run(env, env.cog.list_bans, page) for page in range(1, total + 1)]
    assert all(len(text) <= 2000 and "more" not in text for text in shown)
    for n in range(len(urls)):
        assert sum(f"evil{n}[.]com/" in text for text in shown) == 1, n


def test_pages_fit_every_line():
    lines = ["x" * 1000, "y" * 1000, "z", *("w" * 10 for _ in range(cog_mod.PAGE_SIZE))]
    paged = cog_mod.pages(lines, 1500)
    assert [line for page in paged for line in page] == lines
    assert all(len("\n".join(page)) <= 1500 and len(page) <= cog_mod.PAGE_SIZE for page in paged)
    assert cog_mod.pages(["x" * 3000], 1500) == [["x" * 1499 + "…"]]


def test_command_is_links_with_list_add_remove():
    group = cog_mod.LinkBansCog.group
    assert group.name == "links"
    assert [c.name for c in group.commands] == ["list", "add", "remove"]
