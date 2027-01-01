import dataclasses
import io
from datetime import UTC, datetime

import pytest
from PIL import Image

from vezina.games import period_card as pc
from vezina.games.events import PeriodEnd, Score
from vezina.games.score_image import DASH
from vezina.nhl.models import GameClock, PlayByPlay
from vezina.nhl.toi import Shift, parse_roster, parse_shifts
from vezina.services.emojis import DEFAULT_LOGO_DIR

NOW = datetime(2026, 11, 22, 1, 30, tzinfo=UTC)  # 8:30 PM Eastern
SECOND = PeriodEnd(0, 2, "REG", Score("EDM", "CAR", 4, 5))
D = f" {DASH} "  # between a unit's names


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


@pytest.fixture
def shifts(nhl_fixture):
    return parse_shifts(nhl_fixture("shiftcharts_final"))


@pytest.fixture
def roster(nhl_fixture):
    return parse_roster(nhl_fixture("boxscore_final"))


def size(png: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(png)) as img:
        return img.size


def intermission(pbp: PlayByPlay, period: int, left: str) -> PlayByPlay:
    clock = GameClock(period, "REG", left, running=False, in_intermission=True)
    return dataclasses.replace(pbp, state="LIVE", clock=clock)


def test_last_name_and_unit_text():
    assert pc.last_name("D. Mercer") == "Mercer"
    assert pc.last_name("J. van Riemsdyk") == "van Riemsdyk"
    assert pc.last_name("Sebastian Aho") == "Sebastian Aho"


def test_card_shows_the_periods_goals_and_the_score_as_it_ended(pbp, shifts, roster):
    card = pc.period_card(pbp, SECOND, NOW, shifts, roster, DEFAULT_LOGO_DIR)
    assert card.title == "End of 2nd"
    assert [g.when for g in card.goals] == [
        "01:12",
        "04:27",
        "09:29",
        "11:51",
        "12:34",
        "16:55",
        "19:34",
    ]  # all in the 2nd: no period before each time
    # the feed is final (4-7); the card keeps the score at the end of the 2nd
    assert (card.score.away.score, card.score.home.score) == (4, 5)


def test_ice_time_per_team_top_3_lines_and_2_pairs(pbp, shifts, roster):
    card = pc.period_card(pbp, SECOND, NOW, shifts, roster)
    assert card.ice is not None
    away, home = card.ice
    assert (away.abbrev, home.abbrev) == ("EDM", "CAR")
    assert away.lines[0] == (D.join(["McDavid", "Draisaitl", "Podkolzin"]), "2:34")
    assert home.pairs == (
        (D.join(["Chatfield", "Slavin"]), "6:30"),
        (D.join(["Miller", "Walker"]), "5:01"),
    )
    for team in card.ice:
        assert (len(team.lines), len(team.pairs)) == (3, 2)


def test_no_ice_time_until_the_shifts_reach_the_periods_end(pbp, shifts, roster):
    early = [s for s in shifts if not (s.period == 2 and s.end > 19 * 60)]
    assert not pc.shifts_complete(early, ("EDM", "CAR"), 2, 1200)
    assert pc.period_card(pbp, SECOND, NOW, early, roster).ice is None
    assert pc.period_card(pbp, SECOND, NOW, None, None).ice is None
    assert pc.period_card(pbp, SECOND, NOW, shifts, {}).ice is None
    one_team = [Shift(1, "EDM", 2, 0, 1200)]
    assert not pc.shifts_complete(one_team, ("EDM", "CAR"), 2, 1200)
    assert pc.shifts_complete([*one_team, Shift(2, "CAR", 2, 600, 1196)], ("EDM", "CAR"), 2, 1200)


def test_period_length_is_read_from_the_period_end(pbp):
    assert pc.period_seconds(pbp, 2) == 1200
    assert pc.period_seconds(pbp, 9) == 1200  # no such period: regulation length


def test_next_start_from_the_intermission_clock(pbp):
    assert pc.next_start(intermission(pbp, 2, "17:30"), 2, NOW) == (
        "3rd period starts around 8:47 PM ET"
    )
    assert pc.next_start(intermission(pbp, 3, "15:00"), 3, NOW) == (
        "Overtime starts around 8:45 PM ET"
    )
    assert pc.next_start(pbp, 2, NOW) == ""  # final: no next period
    assert pc.next_start(intermission(pbp, 1, "10:00"), 2, NOW) == ""  # another period's


def test_render_and_alt_text(pbp, shifts, roster):
    live = intermission(pbp, 2, "17:30")
    card = pc.period_card(live, SECOND, NOW, shifts, roster, DEFAULT_LOGO_DIR)
    width, tall = size(pc.render(card))
    assert width == pc.WIDTH
    _, waiting = size(pc.render(dataclasses.replace(card, ice=None, goals=())))
    assert waiting < tall
    alt = pc.alt_text(card)
    assert alt.startswith("End of 2nd: EDM 4 - 5 CAR; 7 goals in the 2nd")
    assert "3rd period starts" in alt and "time on ice" in alt


def test_same_data_same_card(pbp, shifts, roster):
    one = pc.period_card(pbp, SECOND, NOW, shifts, roster)
    assert one == pc.period_card(pbp, SECOND, NOW, list(shifts), dict(roster))
    assert hash(one) == hash(pc.period_card(pbp, SECOND, NOW, shifts, roster))


def test_render_puts_the_invite_at_the_bottom(pbp, shifts, roster):
    from vezina.games.card import Invite

    card = pc.period_card(pbp, SECOND, NOW, shifts, roster)
    _, plain = size(pc.render(card))
    _, with_invite = size(pc.render(card, Invite("Hockey Freaks", "https://x/1")))
    assert with_invite > plain
