from dataclasses import replace
from datetime import UTC, datetime, timedelta

import discord

from vezina.odds.cache import Event, Price, Quote
from vezina.parlays.offers import Offer, offers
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
from vezina.parlays.slip import BetSlip
from vezina.parlays.store import Parlay, PlacedLeg
from vezina.parlays.view import (
    FIELDS_MAX,
    PARLAY_ADDS,
    PARLAY_LINE,
    PARLAY_RULE,
    PUSH_MARK,
    SAME_GAME_ADDS,
    TOO_SHORT,
    add_fields,
    bet_slip_embed,
    bets_embed,
    leg_line,
    one_leg_text,
    outcome_text,
    parlay_field,
    pick_text,
    result_text,
    same_game_rule,
    settled_text,
    slip_embed,
    voided_text,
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
    won = "Your game bet #7 has settled. Won: paid 16 points (+6)."
    assert settled_text(parlay(WON, 16)) == won


def test_outcome_text_of_each_result():
    three = parlay(
        WON,
        640,
        placed(Selection(MONEYLINE, "TOR"), WON),
        placed(Selection(TOTAL, OVER, 6.5), WON),
        placed(Selection(MONEYLINE, "BOS"), WON),
    )
    assert outcome_text(replace(three, stake=100)) == (
        "<@42> won: 3-leg parlay #7 paid 640 points (+540)."
    )
    assert outcome_text(parlay(LOST, 0)) == "<@42> lost: game bet #7 (10 points)."
    refunded = "<@42>'s game bet #7 was refunded (10 points)."
    assert outcome_text(parlay(VOID, 10)) == refunded
    assert outcome_text(parlay(VOID, 10, reason="bug")) == refunded  # the slip shows why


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
    footer = "Page 12 · older: /bet-history page:13"
    embed = bets_embed("Someone's betting history", page, description="R" * 300, footer=footer)
    assert len(embed) <= 6000
    shown = len(embed.fields)
    assert 0 < shown < 10
    assert embed.footer.text == f"{10 - shown} more not shown. {footer}"

    # /bets with a large max_open: 40 open 10-leg parlays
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


def moneylines() -> list[Offer]:
    """BOS @ TOR's TOR and COL @ MIN's COL moneylines, both at 7 PM ET, priced 5 minutes ago."""

    def quote(game_id: int, away: str, home: str, side: str, odds: int) -> Quote:
        event = Event("nhl", str(game_id), away, home, NOW, game_id)
        price = Price(event.event_id, MONEYLINE, side, None, odds, "dk")
        return Quote(event, price, NOW - timedelta(minutes=5))

    return offers([quote(1, "BOS", "TOR", "TOR", 1666), quote(2, "COL", "MIN", "COL", 1800)])


def test_the_bet_slip_panel_lists_its_legs_their_odds_and_once_staked_the_payout():
    closes = NOW + timedelta(minutes=14)
    closing = f"This slip closes <t:{int(closes.timestamp())}:R>."
    empty = bet_slip_embed(BetSlip(10, False, moneylines()), max_payout=0, now=NOW, closes=closes)
    assert (empty.title, empty.description) == ("Your bet slip", f"No legs yet.\n\n{closing}")
    assert empty.fields == [] and empty.footer.text and "parlay" in empty.footer.text
    slip = BetSlip(10, False, moneylines(), legs=moneylines(), notes=["Added: ..."])
    embed = bet_slip_embed(slip, max_payout=0, now=NOW, closes=closes)
    assert embed.title == "Your bet slip: 2-leg parlay"
    assert (embed.description or "").splitlines() == [
        "**Added: ...**",
        "",
        "1. BOS @ TOR · Sat 7:00 PM ET: **TOR moneyline** -150 (1.666)",
        "2. COL @ MIN · Sat 7:00 PM ET: **COL moneyline** -125 (1.80)",
        "",
        PARLAY_LINE,  # no other game left to add
        "",
        closing,
    ]
    assert {f.name: f.value for f in embed.fields} == {"Odds": "+200 (2.998)"}
    assert embed.footer.text == (
        "Odds age: 5 min. Place asks for your stake; a placed bet can't be cancelled."
    )
    slip.stake = 10
    fields = bet_slip_embed(slip, max_payout=0, now=NOW, closes=closes).fields
    assert [(f.name, f.value) for f in fields] == [
        ("Odds", "+200 (2.998)"),
        ("Stake", "10 points"),
        ("Pays if it wins", "29 points"),
    ]


def test_the_bet_slip_panel_says_where_adding_a_leg_stands():
    slip = BetSlip(10, False, moneylines(), legs=moneylines()[:1])
    slip.start_adding()
    slip.choose("2")
    lines = (bet_slip_embed(slip, max_payout=0, now=NOW, closes=NOW).description or "").splitlines()
    arrow = " \N{RIGHTWARDS ARROW} "
    assert lines[1:5] == [
        "",
        "**Game bet**: place it as it is, or Add leg: another game makes it a parlay.",
        "",
        f"**Adding a leg**: Parlay{arrow}COL @ MIN · Sat 7:00 PM ET",
    ]


def test_the_bet_slip_panel_names_the_slips_kind_and_what_add_leg_does():
    """vezina-l09: one leg says what Add leg can make of it; a parlay that it
    adds another game. Only what Add leg can add now: none on a full slip."""

    def lines(slip: BetSlip) -> list[str]:
        embed = bet_slip_embed(slip, max_payout=0, now=NOW, closes=NOW)
        return (embed.description or "").splitlines()

    one = BetSlip(10, True, moneylines(), legs=moneylines()[:1])
    assert (
        "**Game bet**: place it as it is, or Add leg: another game makes it a parlay, "
        "more bets on this game make it a same game parlay."
    ) in lines(one)
    assert one_leg_text("Game bet", other_game=True, same_game=True) in lines(one)
    full = BetSlip(1, True, moneylines(), legs=moneylines()[:1])  # [parlays] max_legs = 1
    assert "**Game bet**: place it as it is." in lines(full)
    last = BetSlip(10, True, moneylines()[:1], legs=moneylines()[:1])  # no other game
    assert (
        "**Game bet**: place it as it is, or Add leg: more bets on this game make it a "
        "same game parlay."
    ) in lines(last)
    two = BetSlip(10, True, moneylines(), legs=moneylines()[:2])
    assert bet_slip_embed(two, max_payout=0, now=NOW, closes=NOW).title == (
        "Your bet slip: 2-leg parlay"
    )
    assert PARLAY_LINE in lines(two) and PARLAY_ADDS not in lines(two)  # no other game
    event = Event("nhl", "3", "NYR", "NJD", NOW, 3)
    third = offers([Quote(event, Price("3", MONEYLINE, "NYR", None, 1900, "dk"), NOW)])
    more = BetSlip(10, True, moneylines() + third, legs=moneylines()[:2])
    assert PARLAY_ADDS in lines(more)
    assert PARLAY_ADDS not in lines(replace(more, max_legs=2))  # full


# ---- same game parlays (vezina-nna) -------------------------------------------

MATTHEWS = Selection("points", OVER, 1.5, 8479318, "Auston Matthews")
TRIM_LINE = (
    "**Same game parlay**: the legs' odds multiplied, 3.415, \N{MULTIPLICATION SIGN} 0.85 for "
    "each leg after the first = 2.903"
)


def same_game_parlay(status: str = OPEN, payout: int | None = None) -> Parlay:
    legs = (placed(Selection(MONEYLINE, "TOR")), placed(MATTHEWS, odds_milli=2050))
    bet = parlay(status, payout, *legs)
    return replace(bet, odds_milli=2903, potential_payout=29, same_game_factor_milli=850)


def same_game_offers(*odds: int) -> list[Offer]:
    """BOS @ TOR's TOR moneyline, then Auston Matthews' points, at `odds` (one each)."""
    tor = moneylines()[0]
    picks = (tor.selection, MATTHEWS)
    return [replace(tor, selection=s, odds_milli=o) for s, o in zip(picks, odds, strict=False)]


def test_a_same_game_parlay_says_so_on_its_slip_in_lists_and_messages():
    embed = slip_embed(same_game_parlay())
    assert embed.title == "Same game parlay #7"
    assert embed.footer.text == (
        "Same game parlay: its legs' odds multiplied, \N{MULTIPLICATION SIGN} 0.85 for each leg "
        "after the first. A void leg drops out and the rest are re-priced the same way, as "
        "DraftKings does."
    )
    assert slip_embed(parlay()).footer.text is None  # one leg per game: nothing to say
    name, _ = parlay_field(same_game_parlay())
    assert name == "Same game parlay #7 · 10 points at +190 (2.903)"
    won = same_game_parlay(WON, 29)
    assert settled_text(won) == "Your same game parlay #7 has settled. Won: paid 29 points (+19)."
    assert voided_text(won, 2, "bug").startswith(
        "A moderator voided leg 2 of your same game parlay #7 (bug)."
    )


def test_an_open_bet_with_a_void_or_push_leg_says_what_its_other_legs_pay():
    """The result line re-prices the legs still in play (store.Parlay.payout_if_won),
    up for a same game parlay losing its trim, down for any bet losing a leg."""
    tor = Selection(MONEYLINE, "TOR")
    sgp = replace(
        parlay(OPEN, None, placed(tor, VOID, 1100), placed(MATTHEWS, None, 5000)),
        stake=100,
        odds_milli=4675,
        potential_payout=467,
        same_game_factor_milli=850,
        max_payout=0,
    )
    assert result_text(sgp) == "Open: pays 500 points if it wins"  # 5.00 alone, no trim
    two = (placed(tor, None), placed(Selection(TOTAL, OVER, 6.5), None, 2000))
    normal = replace(parlay(OPEN, None, *two), odds_milli=3332, potential_payout=33)
    assert result_text(normal) == "Open: pays 33 points if it wins"
    pushed = replace(normal, legs=(two[0], replace(two[1], grade=PUSH)))
    assert result_text(pushed) == "Open: pays 16 points if it wins"  # 1.666 alone


def test_the_bet_slip_panel_shows_a_same_game_parlays_trim():
    def panel(*odds: int, stake: int | None = None) -> discord.Embed:
        legs = same_game_offers(*odds)
        slip = BetSlip(10, True, moneylines(), legs=legs, stake=stake)
        slip.same_game_factor_milli = 850
        return bet_slip_embed(slip, max_payout=0, now=NOW, closes=NOW)

    embed = panel(1666, 2050, stake=100)
    assert embed.title == "Your bet slip: same game parlay"
    lines = (embed.description or "").splitlines()
    assert lines[lines.index(TRIM_LINE) + 1] == SAME_GAME_ADDS
    full = BetSlip(2, True, moneylines(), legs=same_game_offers(1666, 2050))
    full.same_game_factor_milli = 850
    full_lines = bet_slip_embed(full, max_payout=0, now=NOW, closes=NOW).description or ""
    assert TRIM_LINE in full_lines and SAME_GAME_ADDS not in full_lines
    assert {f.name: f.value for f in embed.fields} == {
        "Odds": "+190 (2.903)",
        "Stake": "100 points",
        "Pays if it wins": "290 points",
    }
    single = panel(1666)
    assert single.title == "Your bet slip: game bet"  # one leg alone: no trim
    assert TRIM_LINE not in (single.description or "")
    short = panel(1080, 1080, stake=100)  # 0.991 once trimmed
    assert {f.name: f.value for f in short.fields} == {"Odds": TOO_SHORT}
    empty = BetSlip(10, True, moneylines(), same_game_factor_milli=850)
    footer = bet_slip_embed(empty, max_payout=0, now=NOW, closes=NOW).footer.text
    assert footer == (
        "One leg is a game bet or a player bet. Add another game to make a parlay, one leg per "
        f"game, or more bets on the same game to make a same game parlay. {same_game_rule(850)}"
    )
    without = BetSlip(10, False, moneylines())
    assert bet_slip_embed(without, max_payout=0, now=NOW, closes=NOW).footer.text == PARLAY_RULE
    assert "\N{MULTIPLICATION SIGN} 0.85 for each leg after the first" in (footer or "")
