import dataclasses
import io
from datetime import UTC, datetime

import pytest
from PIL import Image

from vezina.games import score_image
from vezina.games.score_image import GoalRow, ScoreCard, Side, alt_text, score_card
from vezina.nhl.models import GameClock, PlayByPlay
from vezina.services.emojis import DEFAULT_LOGO_DIR


@pytest.fixture
def final(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


def size(png: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(png)) as img:
        assert img.format == "PNG"
        return img.size


def test_card_lists_every_goal_in_the_order_scored(final):
    card = score_card(final, DEFAULT_LOGO_DIR)
    assert card.scoreline == "EDM 4 - 7 CAR"
    assert card.status == "Final" and card.shots
    assert (card.away.name, card.home.name) == ("Edmonton Oilers", "Carolina Hurricanes")
    assert card.away.logo == DEFAULT_LOGO_DIR / "EDM.png"
    assert [g.score for g in card.goals][:3] == ["1 - 0", "2 - 0", "2 - 1"]
    assert card.goals[-1] == GoalRow(
        "3rd 17:57", "CAR", "Alexander Nikishin (2) · PP", "Mark Jankowski, Taylor Hall", "4 - 7"
    )
    unassisted = next(g for g in card.goals if g.assists == "Unassisted")
    assert unassisted.scorer.endswith("· SH")
    assert not card.shootout


def test_card_reads_the_shootout(nhl_fixture):
    card = score_card(PlayByPlay.from_api(nhl_fixture("pbp_shootout")))
    assert card.status == "Final/SO"
    away, home = card.shootout
    assert (away.heading, home.heading) == ("COL · 1/4", "MIN · 0/4")
    assert ("Cale Makar · goal", True) in away.shots
    assert ("Matt Boldy · saved", False) in home.shots


def test_card_before_puck_drop_has_no_discord_markup(final):
    start = datetime(2026, 11, 21, 23, tzinfo=UTC)
    pre = dataclasses.replace(final, state="FUT", plays=(), clock=None, start_utc=start)
    card = score_card(pre)
    assert card.status == "Not started · puck drop Sat Nov 21, 6:00 PM ET"
    assert not card.shots and card.goals == ()
    assert score_card(dataclasses.replace(pre, start_utc=None)).status == "Not started"


def test_card_live_status_and_unknown_team(final):
    clock = GameClock(2, "REG", "12:34", running=True, in_intermission=False)
    live = dataclasses.replace(final, state="LIVE", clock=clock)
    assert score_card(live).status == "2nd · 12:34 remaining"
    odd = dataclasses.replace(final, away=dataclasses.replace(final.away, abbrev="XYZ"))
    side = score_card(odd).away
    assert (side.name, side.color) == ("XYZ", score_image.GRAY)


def test_alt_text_names_the_score_and_status(final):
    card = score_card(final)
    assert alt_text(card) == "EDM 4 - 7 CAR, Final; 11 goals listed"
    empty = dataclasses.replace(card, goals=())
    assert alt_text(empty).endswith("; no goals yet")


def test_render_fits_the_brief_width_and_grows_with_the_goals(final, nhl_fixture):
    card = score_card(final, DEFAULT_LOGO_DIR)
    width, tall = size(score_image.render(card))
    assert width == score_image.WIDTH
    _, short = size(score_image.render(dataclasses.replace(card, goals=card.goals[:2])))
    _, bare = size(score_image.render(dataclasses.replace(card, goals=())))
    assert bare < short < tall  # as tall as its content
    shootout = score_card(PlayByPlay.from_api(nhl_fixture("pbp_shootout")), DEFAULT_LOGO_DIR)
    assert size(score_image.render(shootout))[0] == score_image.WIDTH


def test_render_survives_long_text_missing_logos_and_many_goals():
    long = "Maximilian Wolfgang Schwarzenegger-Featherstonehaugh " * 3
    goal = GoalRow("2OT 19:59", "CBJ", long + "(99) · PP", long + ", " + long, "12 - 11")
    card = ScoreCard(
        away=Side("CBJ", "Columbus Blue Jackets", (0, 38, 84), 12, 99, logo=None),
        home=Side("XYZ", "XYZ", score_image.GRAY, 11, 88, logo=DEFAULT_LOGO_DIR / "nope.png"),
        status="Final/2OT " + "x" * 300,
        shots=True,
        goals=(goal,) * 23,
    )
    width, height = size(score_image.render(card))
    assert width == score_image.WIDTH and height > 23 * 60


def test_same_feed_same_card(final):
    """cogs.live reuses the last image while the card is equal: equal feeds
    must give equal (hashable) cards, a changed one a different one."""
    assert score_card(final) == score_card(final)
    assert hash(score_card(final)) == hash(score_card(final))
    shot = dataclasses.replace(final, home=dataclasses.replace(final.home, sog=37))
    assert score_card(shot) != score_card(final)


def test_header_logos_fill_their_square_and_a_missing_one_shows_the_abbrev(final):
    import io as _io

    from PIL import ImageChops

    card = score_card(final, DEFAULT_LOGO_DIR)
    with Image.open(_io.BytesIO(score_image.render(card))) as img:
        left = img.convert("RGB").crop((0, 0, 300, 260))
    # the Oilers' round logo reaches the full height of its square
    bare = dataclasses.replace(card, away=dataclasses.replace(card.away, logo=None))
    with Image.open(_io.BytesIO(score_image.render(bare))) as img:
        plain = img.convert("RGB").crop((0, 0, 300, 260))
    box = ImageChops.difference(left, plain).getbbox()
    assert box is not None and box[3] - box[1] >= score_image.HEADER_LOGO - 4


def test_render_puts_the_invite_at_the_bottom(final):
    from vezina.games.card import Invite

    card = score_card(final, DEFAULT_LOGO_DIR)
    _, plain = size(score_image.render(card))
    _, with_invite = size(score_image.render(card, Invite("Hockey Freaks", "https://x/1")))
    assert with_invite > plain
