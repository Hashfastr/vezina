from dataclasses import replace
from datetime import UTC, datetime

import discord

from vezina.parlays.rules import (
    LOST,
    MONEYLINE,
    OPEN,
    OVER,
    PUCKLINE,
    PUSH,
    TOTAL,
    UNDER,
    VOID,
    WON,
    Leg,
    Selection,
)
from vezina.parlays.store import Parlay, PlacedLeg
from vezina.parlays.view import (
    FIELDS_MAX,
    PUSH_MARK,
    add_fields,
    bets_embed,
    leg_line,
    parlay_field,
    pick_text,
    result_text,
    settled_text,
    slip_embed,
)

NOW = datetime(2026, 12, 27, tzinfo=UTC)


def placed(selection: Selection, grade: str | None = None, odds_milli: int = 1666) -> PlacedLeg:
    leg = Leg(1, "BOS", "TOR", NOW, selection, odds_milli, "draftkings", NOW, "nhl", "1")
    return PlacedLeg(7, 1, leg, grade, None, None)


def parlay(status: str = OPEN, payout: int | None = None, *legs: PlacedLeg, reason=None) -> Parlay:
    legs = legs or (placed(Selection(MONEYLINE, "TOR")),)
    return Parlay(7, 42, 10, 1666, 16, status, payout, NOW, None, None, reason, legs)


def test_picks_read_like_a_sportsbook():
    assert pick_text(Selection(MONEYLINE, "TOR")) == "TOR moneyline"
    assert pick_text(Selection(PUCKLINE, "TOR", -1.5)) == "TOR -1.5 puck line"
    assert pick_text(Selection(PUCKLINE, "BOS", 1.5)) == "BOS +1.5 puck line"
    assert pick_text(Selection(TOTAL, OVER, 6.5)) == "Over 6.5"
    assert pick_text(Selection(TOTAL, UNDER, 6.0)) == "Under 6"


def test_each_leg_shows_its_mark():
    pick = Selection(MONEYLINE, "TOR")
    assert leg_line(placed(pick)) == "⏳ BOS @ TOR: **TOR moneyline** -150 (1.666)"
    assert leg_line(placed(pick, WON)).startswith("✅")
    assert leg_line(placed(pick, LOST)).startswith("❌")
    push = f"{PUSH_MARK} BOS @ TOR: **TOR moneyline** -150 (1.666) (push)"
    assert leg_line(placed(pick, PUSH)) == push
    assert leg_line(placed(pick, VOID)).endswith("(void)")


def test_results():
    assert result_text(parlay()) == "Open: pays 16 points if it wins"
    assert result_text(parlay(WON, 16)) == "Won: paid 16 points (+6)"
    assert result_text(parlay(LOST, 0)) == "Lost: 10 points"
    assert result_text(parlay(VOID, 10, reason="bug")) == "Void: 10 points refunded (bug)"
    assert settled_text(parlay(WON, 16)) == "Your single #7 has settled. Won: paid 16 points (+6)."


def test_slip_embed():
    two = parlay(
        WON, 30, placed(Selection(MONEYLINE, "TOR"), WON), placed(Selection(TOTAL, OVER, 6.5), WON)
    )
    embed = slip_embed(two)
    assert embed.title == "2-leg parlay #7"
    assert (embed.description or "").count("✅") == 2
    assert [f.name for f in embed.fields] == ["Bettor", "Stake", "Odds", "Result"]
    assert embed.fields[0].value == "<@42>"


def big_parlay(bet_id: int, status: str = OPEN) -> Parlay:
    """A 10-leg parlay with void and push legs, a big stake and long odds."""
    grades = (VOID, PUSH, WON, VOID, PUSH, WON, VOID, PUSH, WON, None)
    legs = tuple(
        placed(Selection(PUCKLINE, "TOR", -1.5), grade, odds_milli=123_456) for grade in grades
    )
    big = parlay(status, None, *legs)
    return replace(big, id=bet_id, stake=10**12, odds_milli=999_999_999, potential_payout=10**15)


def test_bets_embed_stays_within_discords_embed_limit():
    # a history page: ten 10-leg parlays with void/push legs, a record and a footer
    page = [big_parlay(1000 + n, VOID) for n in range(10)]
    assert sum(len(n) + len(v) for n, v in map(parlay_field, page)) > 6000  # unbounded: too big
    footer = "Page 12 · older: /parlay history page:13"
    embed = bets_embed("Someone's betting history", page, description="R" * 300, footer=footer)
    assert len(embed) <= 6000
    shown = len(embed.fields)
    assert 0 < shown < 10
    assert embed.footer.text == f"{10 - shown} more not shown. {footer}"

    # /parlay open with a large max_open: 40 open 10-leg parlays
    many = [big_parlay(n) for n in range(40)]
    embed = bets_embed("Someone's open bets", many)
    assert len(embed) <= 6000
    assert embed.footer.text == f"{40 - len(embed.fields)} more not shown."


def test_bets_embed_shows_every_bet_that_fits():
    bets = [parlay()] * 3
    embed = bets_embed("Your open bets", bets, footer="Page 1")
    assert len(embed.fields) == 3
    assert embed.footer.text == "Page 1"
    many = [replace(parlay(), id=n) for n in range(30)]
    embed = bets_embed("Your open bets", many)
    assert len(embed.fields) == 25
    assert embed.footer.text == "5 more not shown."


def test_add_fields_stops_at_discords_limits():
    embed = discord.Embed(title="Odds")
    embed.add_field(name="first", value="already there")
    assert add_fields(embed, [("n", "v")] * 30) == FIELDS_MAX - 1  # 25 fields in all
    field = ("n", "v" * 1000)
    assert add_fields(discord.Embed(), [field] * 10) == 5  # EMBED_BUDGET characters
    assert add_fields(discord.Embed(), [field] * 10, reserve=600) == 4  # room kept


def test_prop_picks_name_the_player():
    from vezina.parlays.view import pick_text

    def pick(market, side, point=None):
        return pick_text(Selection(market, side, point, 8479318, "Auston Matthews"))

    assert pick("points", "over", 1.5) == "Auston Matthews Over 1.5 points"
    assert pick("shots", "under", 3.5) == "Auston Matthews Under 3.5 shots on goal"
    assert pick("blocks", "over", 0.5) == "Auston Matthews Over 0.5 blocked shots"
    assert pick("pp_points", "over", 0.5) == "Auston Matthews Over 0.5 power-play points"
    assert pick("saves", "over", 25.0) == "Auston Matthews Over 25 saves"
    assert pick("anytime_goal", "yes") == "Auston Matthews to score"
    assert pick("anytime_goal", "no") == "Auston Matthews not to score"
    assert pick("first_goal", "yes") == "Auston Matthews to score the first goal"
    assert pick("last_goal", "no") == "Auston Matthews not to score the last goal"
    assert pick_text(Selection("goals", "over", 0.5, 8479318)) == "player 8479318 Over 0.5 goals"
