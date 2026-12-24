from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest

from tests.fakes import fake_interaction, fake_member, fake_role, invoke, invoke_checked
from vezina.cogs import moderation as mod
from vezina.cogs import wordlist as cog_mod
from vezina.config import Config
from vezina.moderation import wordlists
from vezina.moderation.detectors import MessageInfo, evaluate_edit


def info(text: str) -> MessageInfo:
    t = datetime(2026, 1, 1, tzinfo=UTC)
    return MessageInfo(1, 2, 3, text, (), t, t)


@pytest.fixture
def env(tmp_path):
    for name, text in {
        "severe.txt": "badword\n",
        "report.txt": "",
        "slurs.txt": "slurword\n",
    }.items():
        (tmp_path / name).write_text(text)
    config = Config()
    config = replace(config, moderation=replace(config.moderation, datasets_dir=str(tmp_path)))
    events: list[tuple[str, dict]] = []
    bot: Any = SimpleNamespace(config=config, add_dynamic_items=MagicMock())
    bot.journal = SimpleNamespace(write=lambda kind, **data: events.append((kind, data)))
    moderation = mod.Moderation(bot)
    bot.get_cog = lambda name: moderation if name == mod.COG_NAME else None
    staff = fake_member(11, roles=[fake_role("Moderator", 5)])
    return SimpleNamespace(
        cog=cog_mod.Wordlist(bot), moderation=moderation, dir=tmp_path, events=events, staff=staff
    )


def verdicts(env, text):
    return [v.detector for v in evaluate_edit(env.moderation.detectors, info(text))]


async def run(env, command, *args):
    i = fake_interaction(user=env.staff, guild=MagicMock(), client=env.cog.bot)
    await invoke(command, env.cog, i, *args)
    ((content, kwargs),) = i.sent
    assert kwargs.get("ephemeral") is True
    return content


async def test_add_writes_custom_txt_reloads_and_logs_without_the_word(env):
    assert verdicts(env, "newword") == []
    text = await run(env, env.cog.add, "NewWord")
    assert text.startswith("Added")
    assert (env.dir / "custom.txt").read_text().splitlines()[-1] == "newword"
    assert verdicts(env, "n e w w o r d") == ["pg13_word"]  # reloaded
    ((kind, data),) = env.events
    assert kind == "wordlist" and data["word"] == "newword" and data["action"] == "add"
    assert "newword" not in data["line"].casefold()


async def test_remove_switches_a_shipped_word_off(env):
    assert verdicts(env, "slurword") == ["pg13_word"]
    text = await run(env, env.cog.remove, "slurword")
    assert "slurs.txt" in text
    assert "-slurword" in (env.dir / "custom.txt").read_text().splitlines()
    assert verdicts(env, "slurword") == []
    assert "slurword" not in env.events[-1][1]["line"]


async def test_no_change_no_write_no_log(env):
    text = await run(env, env.cog.add, "b4dword")
    assert "severe.txt" in text and "||badword||" in text
    assert not (env.dir / "custom.txt").exists() and env.events == []
    assert "letters" in await run(env, env.cog.add, "ho")


async def test_check_lists_matches_spoilered(env):
    text = await run(env, env.cog.check, "a slurword here")
    assert text == "slurs.txt: removed + warning (||slurword||)"
    assert await run(env, env.cog.check, "nice goal") == "No list matches."


async def test_members_are_refused(env):
    member = fake_member(12, perms=discord.Permissions.none())
    i = fake_interaction(user=member, guild=MagicMock(), client=env.cog.bot)
    assert not await invoke_checked(env.cog.add, env.cog, i, "newword")
    assert not (env.dir / "custom.txt").exists()


async def test_check_names_a_timed_out_regex_and_adding_it_switches_it_back_on(env, monkeypatch):
    term = r"re:\bzz+\b"
    (env.dir / "custom.txt").write_text(f"{term}\n")
    monkeypatch.setattr(wordlists, "_timed_out", {term})  # ran out of time on 3 messages
    env.moderation.reload_wordlists()
    assert verdicts(env, "zzz") == []
    text = await run(env, env.cog.check, "zzz")
    assert text.splitlines()[0] == "No list matches."
    assert f"custom.txt: ||{term}|| is switched off" in text
    text = await run(env, env.cog.add, term)
    assert text.startswith("Already on the custom list.") and "on again" in text
    assert verdicts(env, "zzz") == ["pg13_word"]  # reloaded with it
    assert env.events[-1][1]["action"] == "add"
    assert await run(env, env.cog.check, "zzz") == f"custom.txt: removed + warning (||{term}||)"


async def test_add_refuses_a_slow_regex_and_a_stored_one_is_dropped(env):
    text = await run(env, env.cog.add, "re:(a|aa)+$")
    assert "too long" in text and not (env.dir / "custom.txt").exists()
    (env.dir / "custom.txt").write_text("re:(a|aa)+$\nnewword\n")  # written by hand
    env.moderation.reload_wordlists()
    assert verdicts(env, "a" * 40 + "!") == []
    assert verdicts(env, "newword") == ["pg13_word"]
