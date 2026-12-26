"""Swear jar test data: counts recorded as new messages, like live counting."""

import itertools
from collections.abc import Mapping
from datetime import UTC, datetime

from vezina.db import Database
from vezina.swearjar import store
from vezina.swearjar.rules import MessageSwears

AT = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
_message_ids = itertools.count(1_000_000)


async def seed(db: Database, user_id: int, counts: Mapping[str, int], at: datetime = AT) -> int:
    """Count a new message of `user_id`'s; returns their new total."""
    message = MessageSwears(next(_message_ids), 8, user_id, at, counts)
    return (await store.count_message(db, message))[1]
