"""Parlay persistence: bets and their legs in the main database, paid from and
into the stocks wallet (stock_accounts.cash).

Every write that moves points runs in one transaction with a conditional
statement, so it happens at most once however many tasks (or restarts) try:
`place` debits only `WHERE cash >= stake`; `settle` and `void` pay only when
their `status = 'open'` update wins. Callers open the member's account first
(vezina.stocks.store.account); the wallet's net worth and floor top-up count
open stakes (`open_stakes`, `open_stakes_by_user`).

Settlement (vezina-dp1.6): `pending_games` (games started with legs still to
grade) -> `pending_legs` of a game -> `grade_leg` each -> `settle` each bet
touched; `ready_to_settle` catches bets left fully graded by a restart. A
same game parlay (vezina-nna) keeps the factor and the max_payout it was
placed with: `settle` re-prices the legs a void leaves with them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from vezina.db import Database, Row, utcnow
from vezina.parlays import rules
from vezina.parlays.rules import LOST, OPEN, PUSH, VOID, WON, Leg, Selection, Slip
from vezina.services.refs import format_ref

HISTORY_PAGE = 10


class BetError(Exception):
    """A bet or void the rules refuse; the message is shown to the member
    (or moderator)."""


@dataclass(frozen=True)
class PlacedLeg:
    parlay_id: int
    leg_no: int  # 1..n
    leg: Leg  # as locked at placement
    grade: str | None  # rules GRADES, None while pending
    graded_at: datetime | None
    void_reason: str | None  # a moderator's


@dataclass(frozen=True)
class Parlay:
    id: int
    user_id: int
    stake: int
    odds_milli: int  # combined at placement (rounded down)
    potential_payout: int
    status: str  # rules STATUSES
    payout: int | None  # None while open
    placed_at: datetime
    settled_at: datetime | None
    message: str | None  # "channel_id:message_id" of a public slip
    void_reason: str | None
    legs: tuple[PlacedLeg, ...]
    # a same game parlay's factor (thousandths) and the [parlays] max_payout (0 =
    # none) at placement; None for every other bet
    same_game_factor_milli: int | None = None
    max_payout: int | None = None

    @property
    def kind(self) -> str:
        return rules.slip_kind(len(self.legs), self.same_game_factor_milli is not None)

    @property
    def payout_cap(self) -> int:
        """The most settling may pay (0 = no cap): a bet's potential payout, which
        a push or void leg only lowers; a same game parlay's max_payout at
        placement, since a void re-prices its other legs (rules.slip_result),
        which may then pay more than all of them did."""
        if self.same_game_factor_milli is None or self.max_payout is None:
            return self.potential_payout
        return self.max_payout

    @property
    def payout_if_won(self) -> int:
        """What the bet pays if its legs still in play win, as settling would:
        the potential payout until a leg pushes or is voided, then the other
        legs re-priced (a same game parlay's trim included) under payout_cap."""
        odds = [p.leg.odds_milli for p in self.legs if p.grade not in (PUSH, VOID)]
        return rules.payout(self.stake, odds, self.payout_cap, self.same_game_factor_milli)


@dataclass(frozen=True)
class Record:
    """A member's settled bets: W-L-P (P: refunded, every leg push/void or
    voided by a moderator), points staked and returned, and the best hit."""

    won: int
    lost: int
    pushed: int
    staked: int
    returned: int
    best: Parlay | None  # the won bet with the largest profit

    @property
    def profit(self) -> int:
        return self.returned - self.staked


def _iso(at: datetime | None) -> str:
    return at.astimezone(UTC).isoformat() if at is not None else utcnow()


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _placed_leg(r: Row) -> PlacedLeg:
    leg = Leg(
        game_id=r["nhl_game_id"],
        away=r["away"],
        home=r["home"],
        start=datetime.fromisoformat(r["start_utc"]),
        selection=Selection(r["market"], r["side"], r["point"], r["player_id"], r["player"] or ""),
        odds_milli=r["odds_milli"],
        bookmaker=r["bookmaker"],
        priced_at=datetime.fromisoformat(r["priced_at"]),
        provider=r["provider"],
        event_id=r["event_id"],
    )
    return PlacedLeg(
        r["parlay_id"], r["leg_no"], leg, r["grade"], _time(r["graded_at"]), r["void_reason"]
    )


async def _parlays(db: Database, where: str, params: Sequence[object]) -> list[Parlay]:
    """Bets matching `where` (a fixed SQL condition on parlays, ordering
    included), with their legs."""
    rows = await db.fetchall(f"SELECT * FROM parlays WHERE {where}", params)
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids))
    legs: dict[int, list[PlacedLeg]] = {}
    for r in await db.fetchall(
        f"SELECT * FROM parlay_legs WHERE parlay_id IN ({marks}) ORDER BY parlay_id, leg_no", ids
    ):
        legs.setdefault(r["parlay_id"], []).append(_placed_leg(r))
    return [
        Parlay(
            id=r["id"],
            user_id=r["user_id"],
            stake=r["stake"],
            odds_milli=r["odds_milli"],
            potential_payout=r["potential_payout"],
            status=r["status"],
            payout=r["payout"],
            placed_at=datetime.fromisoformat(r["placed_at"]),
            settled_at=_time(r["settled_at"]),
            message=r["message"],
            void_reason=r["void_reason"],
            legs=tuple(legs.get(r["id"], ())),
            same_game_factor_milli=r["same_game_factor_milli"],
            max_payout=r["max_payout"],
        )
        for r in rows
    ]


async def get(db: Database, parlay_id: int) -> Parlay | None:
    found = await _parlays(db, "id = ?", (parlay_id,))
    return found[0] if found else None


async def _credit(db: Database, user_id: int, points: int) -> None:
    """Add to the member's cash (opening the account if it is gone)."""
    await db.execute(
        "INSERT INTO stock_accounts (user_id, cash, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET cash = cash + excluded.cash",
        (user_id, points, utcnow()),
    )


# ---- placing ----------------------------------------------------------------


async def place(
    db: Database,
    user_id: int,
    slip: Slip,
    *,
    max_open: int,
    max_payout: int = 0,
    at: datetime | None = None,
) -> Parlay:
    """Debit the stake and record the bet and its legs, in one transaction.
    Validate the slip first (rules.slip_error); this re-checks what another
    task could change meanwhile: the cash (UPDATE ... WHERE cash >= stake)
    and the open-bet limit; and the payout ceiling (rules.PAYOUT_CEILING),
    which keeps the integers SQLite-safe. A same game parlay keeps its factor
    and `max_payout`, for settling it. Raises BetError when refused."""
    if not slip.legs:
        raise ValueError("a slip needs at least one leg")
    if (error := rules.payout_error(slip, max_payout)) is not None:
        raise BetError(error)
    odds = [leg.odds_milli for leg in slip.legs]
    factor = slip.same_game_factor_milli
    async with db.transaction():
        row = await db.fetchone(
            "SELECT COUNT(*) AS n FROM parlays WHERE user_id = ? AND status = ?",
            (user_id, OPEN),
        )
        if (error := rules.open_limit_error(row["n"] if row else 0, max_open)) is not None:
            raise BetError(error)
        paid = await db.execute_count(
            "UPDATE stock_accounts SET cash = cash - ? WHERE user_id = ? AND cash >= ?",
            (slip.stake, user_id, slip.stake),
        )
        if not paid:
            row = await db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = ?", (user_id,))
            cash = row["cash"] if row else 0
            raise BetError(
                rules.cash_error(slip.stake, cash) or "Your cash just changed; try again."
            )
        parlay_id = await db.execute(
            "INSERT INTO parlays (user_id, stake, odds_milli, potential_payout, status, "
            "placed_at, same_game_factor_milli, max_payout) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id,
                slip.stake,
                rules.combined_odds(odds, factor),
                rules.payout(slip.stake, odds, max_payout, factor),
                OPEN,
                _iso(at),
                factor,
                None if factor is None else max_payout,
            ),
        )
        await db.executemany(
            "INSERT INTO parlay_legs (parlay_id, leg_no, nhl_game_id, away, home, provider, "
            "event_id, market, side, point, player_id, player, odds_milli, bookmaker, "
            "priced_at, start_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    parlay_id,
                    n,
                    leg.game_id,
                    leg.away,
                    leg.home,
                    leg.provider,
                    leg.event_id,
                    leg.selection.market,
                    leg.selection.side,
                    leg.selection.point,
                    leg.selection.player_id,
                    leg.selection.player if leg.selection.is_prop else None,
                    leg.odds_milli,
                    leg.bookmaker,
                    _iso(leg.priced_at),
                    _iso(leg.start),
                )
                for n, leg in enumerate(slip.legs, 1)
            ],
        )
        placed = await get(db, parlay_id)
    assert placed is not None
    return placed


async def set_message(db: Database, parlay_id: int, channel_id: int, message_id: int) -> None:
    """Remember a public slip's message (edited when the bet settles)."""
    ref = format_ref(channel_id, message_id)
    await db.execute("UPDATE parlays SET message = ? WHERE id = ?", (ref, parlay_id))


# ---- grading and settling ---------------------------------------------------


async def pending_games(db: Database, started_before: datetime) -> list[int]:
    """NHL game ids with legs still to grade whose start is before `started_before`."""
    rows = await db.fetchall(
        "SELECT DISTINCT nhl_game_id FROM parlay_legs WHERE grade IS NULL AND start_utc < ? "
        "ORDER BY nhl_game_id",
        (_iso(started_before),),
    )
    return [r["nhl_game_id"] for r in rows]


async def pending_legs(db: Database, game_id: int) -> list[PlacedLeg]:
    """The game's legs still to grade (of every bet, settled ones too: a bet
    lost early still shows how its other legs went)."""
    rows = await db.fetchall(
        "SELECT * FROM parlay_legs WHERE nhl_game_id = ? AND grade IS NULL "
        "ORDER BY parlay_id, leg_no",
        (game_id,),
    )
    return [_placed_leg(r) for r in rows]


async def grade_leg(
    db: Database, parlay_id: int, leg_no: int, grade: str, *, at: datetime | None = None
) -> bool:
    """Grade a pending leg; False if it was already graded (nothing changed)."""
    if grade not in rules.GRADES:
        raise ValueError(f"unknown grade {grade!r}")
    return bool(
        await db.execute_count(
            "UPDATE parlay_legs SET grade = ?, graded_at = ? "
            "WHERE parlay_id = ? AND leg_no = ? AND grade IS NULL",
            (grade, _iso(at), parlay_id, leg_no),
        )
    )


async def ready_to_settle(db: Database) -> list[int]:
    """Open bets whose legs decide them: one lost, or none pending."""
    rows = await db.fetchall(
        "SELECT id FROM parlays p WHERE status = ? AND ("
        "EXISTS (SELECT 1 FROM parlay_legs l WHERE l.parlay_id = p.id AND l.grade = ?) OR "
        "NOT EXISTS (SELECT 1 FROM parlay_legs l WHERE l.parlay_id = p.id AND l.grade IS NULL)"
        ") ORDER BY id",
        (OPEN, LOST),
    )
    return [r["id"] for r in rows]


async def settle(db: Database, parlay_id: int, *, at: datetime | None = None) -> Parlay | None:
    """Work out an open bet from its legs' grades (rules.slip_result) and pay
    it, in one transaction. Returns the settled bet, or None when it is still
    open or was already settled: calling it again never pays twice. The payout
    never exceeds what placement locked (`Parlay.payout_cap`); a same game
    parlay is re-priced with its own factor."""
    async with db.transaction():
        parlay = await get(db, parlay_id)
        if parlay is None or parlay.status != OPEN:
            return None
        status, paid = rules.slip_result(
            parlay.stake,
            [(placed.leg.odds_milli, placed.grade) for placed in parlay.legs],
            max_payout=parlay.payout_cap,
            same_game_factor_milli=parlay.same_game_factor_milli,
        )
        if status == OPEN:
            return None
        won = await db.execute_count(
            "UPDATE parlays SET status = ?, payout = ?, settled_at = ? WHERE id = ? AND status = ?",
            (status, paid, _iso(at), parlay_id, OPEN),
        )
        if not won:
            return None
        if paid:
            await _credit(db, parlay.user_id, paid)
        return await get(db, parlay_id)


async def void(
    db: Database,
    parlay_id: int,
    reason: str,
    *,
    leg_no: int | None = None,
    at: datetime | None = None,
) -> Parlay:
    """A moderator's void: the whole bet (stake refunded) or one leg not yet
    graded (it drops out at 1.00; the bet settles if that decides it). Only
    while the bet is open: one its graded legs already decide (a lost leg
    whose settling a restart interrupted) is settled first, then refused.
    Returns the bet as it now stands; raises BetError when refused."""
    after: Parlay | None = None
    async with db.transaction():
        decided = await settle(db, parlay_id, at=at)
        if decided is None:
            after = await _void_open(db, parlay_id, reason, leg_no=leg_no, at=at)
    if after is None:  # settled above, committed: the void comes too late
        status = decided.status if decided else "settled"
        raise BetError(f"Bet #{parlay_id} is already settled ({status}).")
    return after


async def _void_open(
    db: Database, parlay_id: int, reason: str, *, leg_no: int | None, at: datetime | None
) -> Parlay:
    """`void` of a bet its legs don't decide yet (inside its transaction)."""
    parlay = await get(db, parlay_id)
    if parlay is None:
        raise BetError(f"There is no bet #{parlay_id}.")
    if parlay.status != OPEN:
        raise BetError(f"Bet #{parlay_id} is already settled ({parlay.status}).")
    if leg_no is None:
        await db.execute(
            "UPDATE parlays SET status = ?, payout = stake, settled_at = ?, void_reason = ? "
            "WHERE id = ? AND status = ?",
            (VOID, _iso(at), reason, parlay_id, OPEN),
        )
        await _credit(db, parlay.user_id, parlay.stake)
    else:
        leg = next((p for p in parlay.legs if p.leg_no == leg_no), None)
        if leg is None:
            raise BetError(f"Bet #{parlay_id} has no leg {leg_no}.")
        if leg.grade is not None:
            raise BetError(f"Leg {leg_no} of bet #{parlay_id} is already graded ({leg.grade}).")
        await db.execute(
            "UPDATE parlay_legs SET grade = ?, graded_at = ?, void_reason = ? "
            "WHERE parlay_id = ? AND leg_no = ? AND grade IS NULL",
            (VOID, _iso(at), reason, parlay_id, leg_no),
        )
        await settle(db, parlay_id, at=at)
    after = await get(db, parlay_id)
    assert after is not None
    return after


# ---- members ----------------------------------------------------------------


async def open_for(db: Database, user_id: int) -> list[Parlay]:
    """The member's open bets, oldest first."""
    return await _parlays(db, "user_id = ? AND status = ? ORDER BY id", (user_id, OPEN))


async def history(db: Database, user_id: int, page: int = 0) -> list[Parlay]:
    """The member's settled bets, newest first, HISTORY_PAGE per page (0 first)."""
    return await _parlays(
        db,
        "user_id = ? AND status != ? ORDER BY settled_at DESC, id DESC LIMIT ? OFFSET ?",
        (user_id, OPEN, HISTORY_PAGE, max(page, 0) * HISTORY_PAGE),
    )


async def stats(db: Database, user_id: int) -> Record:
    row = await db.fetchone(
        "SELECT COALESCE(SUM(status = ?), 0) AS won, COALESCE(SUM(status = ?), 0) AS lost, "
        "COALESCE(SUM(status = ?), 0) AS pushed, COALESCE(SUM(stake), 0) AS staked, "
        "COALESCE(SUM(payout), 0) AS returned FROM parlays WHERE user_id = ? AND status != ?",
        (WON, LOST, VOID, user_id, OPEN),
    )
    assert row is not None  # an aggregate always returns a row
    best = await _parlays(
        db,
        "user_id = ? AND status = ? ORDER BY payout - stake DESC, settled_at LIMIT 1",
        (user_id, WON),
    )
    return Record(
        won=row["won"],
        lost=row["lost"],
        pushed=row["pushed"],
        staked=row["staked"],
        returned=row["returned"],
        best=best[0] if best else None,
    )


async def leaderboard(db: Database, limit: int = 10) -> list[tuple[int, int]]:
    """[(user_id, profit from settled bets)] best first, members who left the
    server (user_profile.left_at set) left out."""
    rows = await db.fetchall(
        "SELECT user_id, SUM(payout - stake) AS profit FROM parlays WHERE status != ? "
        "AND user_id NOT IN (SELECT user_id FROM user_profile WHERE left_at IS NOT NULL) "
        "GROUP BY user_id ORDER BY profit DESC, user_id LIMIT ?",
        (OPEN, limit),
    )
    return [(r["user_id"], r["profit"]) for r in rows]


async def open_stakes(db: Database, user_id: int) -> int:
    """Points the member has staked on bets still open."""
    row = await db.fetchone(
        "SELECT COALESCE(SUM(stake), 0) AS staked FROM parlays WHERE user_id = ? AND status = ?",
        (user_id, OPEN),
    )
    return row["staked"] if row else 0


async def open_stakes_by_user(db: Database) -> dict[int, int]:
    """{user_id: points staked on open bets}, members with none left out."""
    rows = await db.fetchall(
        "SELECT user_id, SUM(stake) AS staked FROM parlays WHERE status = ? GROUP BY user_id",
        (OPEN,),
    )
    return {r["user_id"]: r["staked"] for r in rows}
