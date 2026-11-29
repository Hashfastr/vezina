import discord
import pytest

from vezina.games.events import CatchingUp, GameEnd, Goal, PeriodEnd, PowerPlay, Score
from vezina.games.live_render import catch_up_embed, event_embed, period_label
from vezina.nhl.teams import BY_ABBREV

SCORE = Score("EDM", "CAR", 1, 2)


def test_period_label():
    assert [period_label(p, "REG") for p in (1, 2, 3)] == ["1st", "2nd", "3rd"]
    assert period_label(4, "OT") == "OT"
    assert period_label(6, "OT") == "3OT"
    assert period_label(5, "SO") == "SO"


def test_goal_embed():
    goal = Goal(1, "CAR", "Sebastian Aho", 13, ("A", "B"), SCORE, 2, "REG", "19:34", "PP")
    e = event_embed(goal, "https://gif", "<a:siren:9>")
    assert e.title is None  # custom emojis only render in the description
    assert e.description is not None and e.footer.text is not None
    assert e.description.splitlines()[0] == "### <a:siren:9> CAR PP GOAL! <a:siren:9>"
    assert "Sebastian Aho" in e.description
    assert "(13)" in e.description
    assert e.colour == discord.Colour(BY_ABBREV["CAR"].color)
    assert e.image.url == "https://gif"
    assert {f.name: f.value for f in e.fields} == {"Assists": "A, B", "Score": "EDM 1 - 2 CAR"}
    assert "19:34 2nd" in e.footer.text


def test_unassisted_even_goal():
    goal = Goal(1, "EDM", "X", None, (), SCORE, 1, "REG", "01:00", "EV")
    e = event_embed(goal)
    assert e.description is not None
    assert e.description.startswith("### 🚨 EDM GOAL! 🚨\n**X**")
    assert e.fields[0].value == "Unassisted"
    assert e.image.url is None


def test_powerplay_embed():
    pp = PowerPlay(1, "EDM", "CAR", "Hooking", 2, "Andrei Svechnikov", 1, "REG", "06:04")
    e = event_embed(pp, "g")
    assert e.title == "EDM POWER PLAY"
    assert e.description is not None
    assert "Andrei Svechnikov (CAR)" in e.description
    assert "hooking" in e.description
    assert e.colour == discord.Colour(BY_ABBREV["EDM"].color)


def test_period_and_game_end_embeds():
    assert event_embed(PeriodEnd(1, 4, "OT", SCORE)).title == "End of OT"
    tied = event_embed(PeriodEnd(1, 1, "REG", Score("EDM", "CAR", 0, 0)))
    assert tied.colour == discord.Colour.default()
    win = event_embed(GameEnd(1, "CAR", SCORE, "SO"), "g", "<a:siren:9>")
    assert win.title is None
    assert win.description == "### <a:siren:9> CAR WIN! <a:siren:9>\nFinal (SO): EDM 1 - 2 CAR"
    tie = event_embed(GameEnd(1, None, Score("EDM", "CAR", 2, 2), "REG"))
    assert tie.description is not None
    assert tie.title == "Final" and "🏆" not in tie.description


def test_catch_up_embed():
    e = catch_up_embed(CatchingUp(5, SCORE))
    assert e.description is not None
    assert "Skipped 5" in e.description
    assert "EDM 1 - 2 CAR" in e.description


def _status_pbp(nhl_fixture, state, **clock):
    from dataclasses import replace

    from vezina.nhl.models import GameClock, PlayByPlay

    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    base = {
        "period": 2,
        "period_type": "REG",
        "time_remaining": "12:34",
        "running": True,
        "in_intermission": False,
    }
    return replace(pbp, state=state, clock=GameClock(**{**base, **clock}))


@pytest.mark.parametrize(
    ("state", "clock", "expected"),
    [
        ("LIVE", {}, "2nd · 12:34 remaining"),
        ("CRIT", {"running": False}, "2nd · 12:34 remaining (clock stopped)"),
        (
            "LIVE",
            {"in_intermission": True, "time_remaining": "08:10"},
            "2nd intermission · 08:10 left",
        ),
        ("LIVE", {"period": 4, "period_type": "OT"}, "OT · 12:34 remaining"),
        ("LIVE", {"period": 5, "period_type": "SO"}, "Shootout in progress"),
        ("OFF", {"period": 3}, "Final"),
        ("FINAL", {"period": 4, "period_type": "OT"}, "Final/OT"),
    ],
)
def test_status_line(nhl_fixture, state, clock, expected):
    from vezina.games.live_render import status_line

    assert status_line(_status_pbp(nhl_fixture, state, **clock)) == expected


def test_status_line_not_started(nhl_fixture):
    from dataclasses import replace

    from vezina.games.live_render import status_line

    pbp = replace(_status_pbp(nhl_fixture, "FUT"), clock=None)
    assert status_line(pbp).startswith("Not started · puck drop <t:")
    assert status_line(replace(pbp, start_utc=None)) == "Not started · puck drop soon"


def test_status_embed(nhl_fixture):
    from vezina.games.live_render import status_embed

    embed = status_embed(_status_pbp(nhl_fixture, "OFF"))
    assert embed.title == "EDM 4 - 7 CAR"
    assert embed.description == "Final"
    assert embed.fields[0].name == "Shots"
    assert embed.footer.text == "Game 2026020359"


def test_offsetting_embed():
    from vezina.games.live_render import offsetting_embed

    embed = offsetting_embed("pp:2:CAR:10:36")
    assert embed.title == "⚖️ No power play"
    assert embed.description is not None
    assert "CAR" in embed.description and embed.footer.text == "10:36 2nd"


def test_generic_penalty_render():
    from vezina.games.live_render import event_embed

    pp = PowerPlay(1, "NYR", "CAR", "Minor", 2, "William Carrier", 2, "REG", "10:36")
    assert event_embed(pp).description == "William Carrier (CAR): 2 min minor (details to come)"


def test_period_start_embed():
    from vezina.games.events import PeriodStart
    from vezina.games.live_render import event_embed

    embed = event_embed(PeriodStart(1, 2, "REG", SCORE))
    assert embed.title == "🏒 Start of 2nd" and embed.description == str(SCORE)
    assert embed.image.url is None
    assert event_embed(PeriodStart(1, 4, "OT", SCORE)).title == "🏒 Start of OT"
    assert event_embed(PeriodStart(1, 5, "SO", SCORE)).title == "🎯 Shootout!"


def test_shootout_win_shows_each_teams_shooters():
    from vezina.games.events import Attempt

    shots = (
        Attempt("CAR", "Seth Jarvis", "saved"),
        Attempt("EDM", "Connor McDavid", "wide left"),
        Attempt("CAR", "Andrei Svechnikov", "goal"),
        Attempt("EDM", "Leon Draisaitl", "saved"),
    )
    win = event_embed(GameEnd(1, "CAR", SCORE, "SO", shots), None, "<a:siren:9>")
    assert win.description == "### <a:siren:9> CAR WIN! <a:siren:9>\nFinal (SO): EDM 1 - 2 CAR"
    assert [(f.name, f.value) for f in win.fields] == [
        ("EDM shootout · 0/2", "❌ Connor McDavid (wide left)\n❌ Leon Draisaitl (saved)"),
        ("CAR shootout · 1/2", "❌ Seth Jarvis (saved)\n✅ Andrei Svechnikov"),
    ]
    assert event_embed(GameEnd(1, "CAR", SCORE, "OT")).fields == []  # like regulation
