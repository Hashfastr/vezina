"""Moderation and bet links (vezina-gcm.1): what is scanned, checked on
VirusTotal and quarantined is the message as written; bet link tokens are
hidden only where moderation shows or logs it (reports, quarantine
evidence, #mod-log and the journal, the logs: vezina.logs BetTokenFilter).
A bet page link itself is never sent to VirusTotal."""

import dataclasses
import logging
from unittest.mock import MagicMock

import pytest

from tests.cogs.moderation_helpers import BET_PAGE, deleted, fake_message, post, settle
from vezina import logs
from vezina.config import ParlaysConfig, WebConfig
from vezina.moderation import quarantine
from vezina.moderation.virustotal import url_id
from vezina.web import links

TOKEN = "AbC-_0123456789abcdefg"  # token-shaped: 22 base64url characters


async def test_a_flagged_link_carrying_a_bet_link_shaped_segment_is_acted_on(vt_env, caplog):
    """VirusTotal is sent the link as written and flags it: the message is
    deleted and its poster quarantined (rc8 review P2-1: the masked link
    looked "edited out", and the message stayed up). What staff, #mod-log,
    the journal and the logs see hides the segment."""
    env = vt_env
    env.bot.journal = MagicMock()
    caplog.handler.addFilter(logs.BetTokenFilter(BET_PAGE))
    flagged = f"https://evil.example/login?r=bets.example.com/{TOKEN}"
    env.evil_ids = {url_id(flagged)}
    msg = post(env, env.author, f"free skins {flagged}")
    with caplog.at_level(logging.INFO):
        await env.cog.on_message(msg)
        await settle(env)
    assert env.lookups == [f"/api/v3/urls/{url_id(flagged)}"]
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    report, evidence = env.reports.send.await_args_list
    for shown in (str(report.kwargs["embed"].to_dict()), evidence.args[0]):
        assert f"bets[.]example[.]com/{links.TOKEN_MASK}" in shown and TOKEN not in shown
    assert TOKEN not in str(env.bot.journal.write.call_args_list)
    assert TOKEN not in caplog.text and "VirusTotal flagged" in caplog.text


async def test_a_bet_link_is_never_sent_to_virustotal(vt_env, caplog):
    """Posted, or nested in another site's link (which is checked as it is)."""
    env = vt_env
    caplog.handler.addFilter(logs.BetTokenFilter(BET_PAGE))
    outer = f"https://evil.example/r?u={BET_PAGE}/{TOKEN}"
    with caplog.at_level(logging.INFO):
        await env.cog.on_message(post(env, env.author, f"mine: {BET_PAGE}/{TOKEN} {outer}"))
        await settle(env)
    assert env.lookups == [f"/api/v3/urls/{url_id(outer)}"]
    assert f"not checking https://bets[.]example[.]com/{links.TOKEN_MASK}" in caplog.text
    assert "the bot's own page" in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize(
    "content", ["you /badword/../ ok", f"bets.example.com/%41{TOKEN[1:]} you /badword/../ ok"]
)
async def test_words_beside_an_escaped_bet_link_are_still_caught(moderation_env, content):
    """The detectors read the message as written: an escaped bet link made
    them read it browsed, `/badword/../` resolved away (rc8 review P2-2)."""
    env = moderation_env
    env.bot.config = dataclasses.replace(
        env.bot.config,
        parlays=ParlaysConfig(enabled=True),
        web=WebConfig(enabled=True, port=0, public_url=BET_PAGE),
    )
    await env.cog.on_message(fake_message(env.author, env.guild, env.general, content))
    env.general.get_partial_message.return_value.delete.assert_awaited_once()
    report = str(env.reports.send.await_args.kwargs["embed"].to_dict())
    assert "badword" in report and TOKEN[1:] not in report
    if "%41" in content:  # shown with its link's token hidden
        assert f"bets[.]example[.]com/{links.TOKEN_MASK}" in report
