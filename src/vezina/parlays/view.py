"""How a bet looks in Discord: the slip embed (posted for a public bet,
edited as its legs are graded, sent by DM when a private bet settles), a
public bet's outcome post (`outcome_text`), the /bet panel, and the
members' bet lists and record. Each names the bet's kind (rules.slip_kind:
game bet, player bet, parlay, same game parlay); a same game parlay
(vezina-nna) shows how its odds are trimmed."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from itertools import islice
from typing import TYPE_CHECKING

import discord

from vezina.parlays.rules import (
    ANYTIME_GOAL,
    ASSISTS,
    BLOCKS,
    FIRST_GOAL,
    GOALS,
    LAST_GOAL,
    LOST,
    MILLI,
    MONEYLINE,
    OPEN,
    OVER,
    POINTS,
    PP_POINTS,
    PUCKLINE,
    PUSH,
    SAVES,
    SHOTS,
    VOID,
    WON,
    YES,
    Selection,
    american_text,
    combined_odds,
    decimal_text,
)
from vezina.parlays.store import Parlay, PlacedLeg, Record
from vezina.services.text import EMBED_DESCRIPTION_MAX, EMBED_FIELD_MAX, clip

if TYPE_CHECKING:  # vezina.parlays.slip imports this module
    from vezina.parlays.slip import BetSlip

TIMES = "\N{MULTIPLICATION SIGN}"
PARLAY_RULE = "One leg is a game bet. Add another game to make a parlay, one leg per game."
# the /bet panel's line for the kind of its slip and what Add leg can add
# to it now (vezina-l09; BetSlip.adds)
ONE_LEG = "place it as it is"
ADD_ANOTHER_GAME = "another game makes it a parlay"
ADD_SAME_GAME = "more bets on this game make it a same game parlay"
PARLAY_LINE = "**Parlay**: one leg per game."
PARLAY_ADDS = f"{PARLAY_LINE} Add leg adds another game."
SAME_GAME_ADDS = "Add leg adds more bets on this game."
# a same game parlay (vezina-nna): a void's re-pricing, and trimmed odds that
# wouldn't pay (rules.same_game_odds_error)
VOID_REPRICES = "A void leg drops out and the rest are re-priced the same way, as DraftKings does."
TOO_SHORT = "1.00 or less once trimmed: a win wouldn't pay back more than the stake"

EMBED_BUDGET = 5500  # an embed's fields stop here (Discord's embed limit is 6000)
FIELDS_MAX = 25  # Discord's limit on an embed's fields
PUSH_MARK = "\N{HEAVY MINUS SIGN}"  # the heavy-minus emoji: a push or void leg
# a leg's grade -> its mark (None: not graded yet)
MARKS = {WON: "✅", LOST: "❌", PUSH: PUSH_MARK, VOID: PUSH_MARK, None: "⏳"}
COLOURS = {
    OPEN: discord.Colour.blurple(),
    WON: discord.Colour.green(),
    LOST: discord.Colour.red(),
    VOID: discord.Colour.light_grey(),
}


# a stat prop's market -> the stat as members read it
STAT_NAMES = {
    GOALS: "goals",
    ASSISTS: "assists",
    POINTS: "points",
    SHOTS: "shots on goal",
    BLOCKS: "blocked shots",
    PP_POINTS: "power-play points",
    SAVES: "saves",
}
# a scorer prop's market -> what YES and NO back
SCORER_PICKS = {
    ANYTIME_GOAL: ("to score", "not to score"),
    FIRST_GOAL: ("to score the first goal", "not to score the first goal"),
    LAST_GOAL: ("to score the last goal", "not to score the last goal"),
}


def prop_pick_text(selection: Selection) -> str:
    """A player prop's pick without its player: "Over 1.5 points", "to score"."""
    if selection.market in SCORER_PICKS:
        yes, no = SCORER_PICKS[selection.market]
        return yes if selection.side == YES else no
    side = "Over" if selection.side == OVER else "Under"
    point = f" {selection.point:g}" if selection.point is not None else ""
    return f"{side}{point} {STAT_NAMES.get(selection.market, selection.market)}"


def prop_text(selection: Selection) -> str:
    """ "Auston Matthews Over 1.5 points", "Auston Matthews to score"."""
    who = selection.player or f"player {selection.player_id}"
    return f"{who} {prop_pick_text(selection)}"


def pick_text(selection: Selection) -> str:
    """ "TOR moneyline", "TOR -1.5 puck line", "Over 6.5"; a player prop's
    `prop_text`."""
    if selection.is_prop:
        return prop_text(selection)
    point = selection.point
    if selection.market == MONEYLINE or point is None:
        return f"{selection.side} moneyline"
    if selection.market == PUCKLINE:
        return f"{selection.side} {point:+g} puck line"
    return f"{'Over' if selection.side == OVER else 'Under'} {point:g}"


def odds_text(odds_milli: int) -> str:
    """American then decimal odds: "-150 (1.666)"."""
    return f"{american_text(odds_milli)} ({decimal_text(odds_milli)})"


def leg_line(placed: PlacedLeg) -> str:
    leg = placed.leg
    line = (
        f"{MARKS.get(placed.grade, '⏳')} {leg.away} @ {leg.home}: "
        f"**{pick_text(leg.selection)}** {odds_text(leg.odds_milli)}"
    )
    if placed.grade in (PUSH, VOID):
        line += f" ({placed.grade})"
    return line


def result_text(parlay: Parlay) -> str:
    if parlay.status == WON:
        paid = parlay.payout or 0
        return f"Won: paid {paid} points (+{paid - parlay.stake})"
    if parlay.status == LOST:
        return f"Lost: {parlay.stake} points"
    if parlay.status == VOID:
        why = f" ({parlay.void_reason})" if parlay.void_reason else ""
        return f"Void: {parlay.stake} points refunded{why}"
    return f"Open: pays {parlay.payout_if_won} points if it wins"


def same_game_rule(factor_milli: int) -> str:
    """What a same game parlay takes and how its odds are trimmed."""
    return (
        "A same game parlay takes 2 legs or more on one game: one game bet (winner, puck line "
        "or total) and player bets, one per player. Its legs' odds multiplied are trimmed "
        f"{TIMES} {decimal_text(factor_milli)} for each leg after the first."
    )


def slip_rules(props_offered: bool, factor_milli: int) -> str:
    """How legs make a bet, an empty /bet slip's footer: a same game parlay's
    rule too when player bets are offered (without them it can't be made)."""
    if not props_offered:
        return PARLAY_RULE
    return (
        "One leg is a game bet or a player bet. Add another game to make a parlay, one leg per "
        "game, or more bets on the same game to make a same game parlay. "
        f"{same_game_rule(factor_milli)}"
    )


def same_game_text(odds: Sequence[int], factor_milli: int) -> str:
    """How a same game parlay's odds come about: "**Same game parlay**: the
    legs' odds multiplied, 7.513, x 0.85 for each leg after the first = 5.428"
    (a multiplication sign, not an x)."""
    return (
        f"**Same game parlay**: the legs' odds multiplied, {decimal_text(combined_odds(odds))}, "
        f"{TIMES} {decimal_text(factor_milli)} for each leg after the first = "
        f"{decimal_text(combined_odds(odds, factor_milli))}"
    )


def slip_embed(parlay: Parlay) -> discord.Embed:
    embed = discord.Embed(
        title=f"{parlay.kind} #{parlay.id}",
        description="\n".join(leg_line(p) for p in parlay.legs),
        colour=COLOURS.get(parlay.status, discord.Colour.blurple()),
    )
    embed.add_field(name="Bettor", value=f"<@{parlay.user_id}>")
    embed.add_field(name="Stake", value=f"{parlay.stake} points")
    embed.add_field(name="Odds", value=odds_text(parlay.odds_milli))
    embed.add_field(name="Result", value=result_text(parlay), inline=False)
    factor = parlay.same_game_factor_milli
    if factor is not None:
        trim = f"{TIMES} {decimal_text(factor)} for each leg after the first"
        footer = f"Same game parlay: its legs' odds multiplied, {trim}. {VOID_REPRICES}"
        embed.set_footer(text=footer)
    return embed


def settled_text(parlay: Parlay) -> str:
    """The DM's line when a bet settles."""
    return f"Your {parlay.kind.lower()} #{parlay.id} has settled. {result_text(parlay)}."


def outcome_text(parlay: Parlay) -> str:
    """A settled public bet's outcome post, its reply to the slip (vezina-b4q):
    "<@1> won: 3-leg parlay #12 paid 640 points (+540).", "<@1> lost: game bet
    #13 (25 points).", "<@1>'s game bet #14 was refunded (25 points)." The
    slip above it has the legs, and a moderator's reason."""
    who, bet = f"<@{parlay.user_id}>", f"{parlay.kind.lower()} #{parlay.id}"
    if parlay.status == WON:
        paid = parlay.payout or 0
        return f"{who} won: {bet} paid {paid} points (+{paid - parlay.stake})."
    if parlay.status == LOST:
        return f"{who} lost: {bet} ({parlay.stake} points)."
    return f"{who}'s {bet} was refunded ({parlay.stake} points)."


def voided_text(parlay: Parlay, leg_no: int | None, reason: str) -> str:
    """The owner's DM when a moderator voids their bet or one of its legs."""
    what = f"leg {leg_no} of your" if leg_no is not None else "your"
    return (
        f"A moderator voided {what} {parlay.kind.lower()} #{parlay.id} ({reason}). "
        f"{result_text(parlay)}."
    )


def age_text(age: timedelta | None) -> str:
    """How old the prices are: "just now", "12 min", "2 h 5 min"."""
    if age is None:
        return "unknown"
    minutes = max(0, int(age.total_seconds() // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def one_leg_text(kind: str, *, other_game: bool, same_game: bool) -> str:
    """A one-leg slip's line: "**Game bet**: place it as it is, or Add leg:
    another game makes it a parlay, more bets on this game make it a same game
    parlay.", naming only what Add leg can add now."""
    adds = [text for ok, text in ((other_game, ADD_ANOTHER_GAME), (same_game, ADD_SAME_GAME)) if ok]
    more = f", or Add leg: {', '.join(adds)}" if adds else ""
    return f"**{kind}**: {ONE_LEG}{more}."


def kind_lines(slip: BetSlip) -> list[str]:
    """The /bet panel's lines on the slip's kind and what Add leg can add to
    it now (BetSlip.adds), after a blank line; none for an empty slip."""
    legs = slip.legs
    other_game, same_game = slip.adds()
    if (factor := slip.same_game_factor()) is not None:
        trim = same_game_text([leg.odds_milli for leg in legs], factor)
        return ["", trim, SAME_GAME_ADDS] if same_game else ["", trim]
    if len(legs) == 1:
        return ["", one_leg_text(slip.kind(), other_game=other_game, same_game=same_game)]
    if legs:
        return ["", PARLAY_ADDS if other_game else PARLAY_LINE]
    return []


def bet_slip_embed(
    slip: BetSlip, *, max_payout: int, now: datetime, closes: datetime
) -> discord.Embed:
    """The /bet panel: its notes, the legs as last priced, the slip's kind and
    what Add leg does with it (a same game parlay's odds trimmed, and how),
    where adding a leg stands and when the
    panel closes; then the combined odds and, once a stake was entered, the
    stake and what a win pays. An empty slip says how legs make a bet."""
    lines = [f"**{note}**" for note in slip.notes]
    if lines:
        lines.append("")
    lines += slip.leg_lines() or ["No legs yet."]
    legs = slip.legs
    lines += kind_lines(slip)
    adding = slip.adding_text()
    if adding is not None:
        lines += ["", f"**Adding a leg**: {adding}" if adding else "**Adding a leg**"]
    lines += ["", f"This slip closes <t:{int(closes.timestamp())}:R>."]
    embed = discord.Embed(
        title=f"Your bet slip: {slip.kind().lower()}" if legs else "Your bet slip",
        description=clip("\n".join(lines), EMBED_DESCRIPTION_MAX),
        colour=discord.Colour.gold(),
    )
    if not legs:
        embed.set_footer(text=slip.rules_text())
        return embed
    odds = slip.odds()
    embed.add_field(name="Odds", value=odds_text(odds) if odds > MILLI else TOO_SHORT)
    paid = slip.payout(max_payout)
    if paid is not None and odds > MILLI:
        embed.add_field(name="Stake", value=f"{slip.stake} points")
        embed.add_field(name="Pays if it wins", value=f"{paid} points")
    embed.set_footer(
        text=f"Odds age: {age_text(slip.odds_age(now))}. Place asks for your stake; "
        "a placed bet can't be cancelled."
    )
    return embed


def parlay_field(parlay: Parlay) -> tuple[str, str]:
    """(name, value) of a bet in a list: its kind, stake and odds, then its
    legs and how it stands."""
    name = f"{parlay.kind} #{parlay.id} · {parlay.stake} points at {odds_text(parlay.odds_milli)}"
    value = "\n".join([*(leg_line(p) for p in parlay.legs), result_text(parlay)])
    return name[:256], value[:EMBED_FIELD_MAX]


def record_text(record: Record) -> str:
    """ "Record 3-2-1 · staked 60 · returned 75 · profit +15 · best hit: ..."."""
    text = (
        f"Record (W-L-P) **{record.won}-{record.lost}-{record.pushed}** · "
        f"staked {record.staked} · returned {record.returned} · profit {record.profit:+d}"
    )
    best = record.best
    if best is not None:
        paid = best.payout or 0
        text += (
            f"\nBest hit: {best.kind.lower()} #{best.id}, "
            f"{paid} points on {best.stake} (+{paid - best.stake})"
        )
    return text


def add_fields(embed: discord.Embed, fields: Iterable[tuple[str, str]], *, reserve: int = 0) -> int:
    """Add `fields` ((name, value), not inline) while Discord's limits allow:
    FIELDS_MAX fields, and EMBED_BUDGET characters with `reserve` more kept for
    text added after. Returns how many were added."""
    shown = 0
    for name, value in islice(fields, FIELDS_MAX - len(embed.fields)):
        if len(embed) + len(name) + len(value) + reserve > EMBED_BUDGET:
            break
        embed.add_field(name=name, value=value, inline=False)
        shown += 1
    return shown


def bets_embed(
    title: str, parlays: Sequence[Parlay], *, description: str = "", footer: str = ""
) -> discord.Embed:
    """A list of bets, a field each, while Discord's limits allow (add_fields,
    footer included); the rest are counted in the footer."""
    embed = discord.Embed(title=title, description=description, colour=discord.Colour.blurple())
    shown = add_fields(embed, map(parlay_field, parlays), reserve=len(footer))
    more = len(parlays) - shown
    if more:
        footer = f"{more} more not shown. {footer}".strip()
    if footer:
        embed.set_footer(text=footer)
    return embed
