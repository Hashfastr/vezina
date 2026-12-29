"""Betting helpers the test modules share (a test module never imports another)."""

from vezina.db import Database
from vezina.onboarding import store as profiles


async def cash(db: Database, user_id: int = 1) -> int:
    """The member's wallet (stock_accounts.cash)."""
    row = await db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = ?", (user_id,))
    assert row is not None
    return row["cash"]


async def onboard(db: Database, user_id: int = 1) -> None:
    """The member done with onboarding (betting needs it)."""
    await profiles.assume_defaults(db, user_id)
    await profiles.complete_onboarding(db, user_id)
