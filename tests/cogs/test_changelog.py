from types import SimpleNamespace
from typing import Any

import discord
import pytest

from tests.fakes import fake_interaction, fake_member, fake_role, invoke, invoke_checked
from vezina import changelog
from vezina.cogs import changelog as cog_mod
from vezina.config import Config
from vezina.permissions import NOT_MODERATOR

TEXT = """<!-- baseline: 1.0 -->
## 1.2 (date to be decided)
### New for everyone
- Two
### Announcement
- Short two

## 1.1
- One

## 1.0
The start.
"""


@pytest.fixture
def cog():
    bot: Any = SimpleNamespace(config=Config())
    c = cog_mod.ChangeLog(bot)
    c.changelog = changelog.parse(TEXT)
    return c


def staff_interaction(cog) -> Any:
    staff = fake_member(11, roles=[fake_role("Moderator", 5)])
    return fake_interaction(user=staff, client=cog.bot)


def embeds_sent(interaction) -> list[discord.Embed]:
    out = []
    for _content, kwargs in interaction.sent:
        assert kwargs.get("ephemeral") is True
        out.extend(kwargs["embeds"])
    return out


async def test_shows_every_version_since_the_baseline(cog):
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i)
    embeds = embeds_sent(i)
    assert [e.title for e in embeds] == ["Vezina 1.2 (date to be decided)", "Vezina 1.1"]
    assert embeds[0].description == "**New for everyone**\n- Two"
    assert embeds[1].description == "- One"


async def test_one_version_and_its_announcement(cog):
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i, "1.0")
    assert [e.description for e in embeds_sent(i)] == ["The start."]
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i, None, True)
    (only,) = embeds_sent(i)
    assert only.title == "Vezina 1.2: announcement for members"
    assert only.description == "- Short two"


async def test_notes_instead_of_embeds(cog):
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i, "3.0")
    ((content, kwargs),) = i.sent
    assert content == "No version '3.0' in the change log (versions: 1.2, 1.1, 1.0)."
    assert kwargs == {"ephemeral": True}
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i, "1.1", True)
    assert i.sent == [("No announcement written for that.", {"ephemeral": True})]
    cog.changelog = changelog.parse("<!-- baseline: 1.1 -->\n## 1.1\n- One")
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i)
    assert i.sent == [("No changes since 1.1.", {"ephemeral": True})]


async def test_an_unknown_long_version_is_cut_to_fit_a_reply(cog):
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i, "9" * 6000)
    ((content, _),) = i.sent
    assert len(content) < 200 and content.startswith("No version '999")


async def test_long_notes_are_split_across_messages(cog):
    lines = "\n".join(f"- change {n} " + "x" * 200 for n in range(250))
    cog.changelog = changelog.parse(f"<!-- baseline: 1.0 -->\n## 1.1\n{lines}\n## 1.0\n")
    i = staff_interaction(cog)
    await invoke(cog.change_log, cog, i)
    assert len(i.sent) > 1
    assert i.followup.send.await_count == len(i.sent) - 1
    for _content, kwargs in i.sent:
        assert kwargs["ephemeral"] is True
        assert len(kwargs["embeds"]) <= 10
        assert sum(len(e) for e in kwargs["embeds"]) <= 6000
        assert all(len(e.description or "") <= 4096 for e in kwargs["embeds"])
    text = "\n".join(e.description or "" for e in embeds_sent(i))
    assert text.splitlines() == lines.splitlines()


async def test_members_are_refused(cog):
    i = fake_interaction(user=fake_member(12), client=cog.bot)
    assert not await invoke_checked(cog.change_log, cog, i)
    assert i.sent == [(NOT_MODERATOR, {"ephemeral": True})]


async def test_version_autocomplete(cog):
    choices = await cog.version_autocomplete(None, "date")
    assert [(c.name, c.value) for c in choices] == [("1.2 (date to be decided)", "1.2")]
    everything = await cog.version_autocomplete(None, "")
    assert [c.value for c in everything] == ["1.2", "1.1", "1.0"]


def test_the_shipped_change_log_loads():
    bot: Any = SimpleNamespace(config=Config())
    c = cog_mod.ChangeLog(bot)
    pending = c.pages(None, False)  # since the 1.1 tag: the 1.2 section in progress
    assert isinstance(pending, list) and pending[0].title.startswith("Vezina 1.2")
    pages = c.pages("1.1", False)
    assert isinstance(pages, list) and pages[0].title.startswith("Vezina 1.1")
    announcement = c.pages("1.1", True)
    assert isinstance(announcement, list) and len(announcement) == 1
