"""Database rows for the /debug wipe-user tests (tests/test_privacy.py,
tests/cogs/test_debug.py): a row naming a user in every table it covers."""

from vezina import privacy

NOW = "2026-01-01T00:00:00+00:00"


async def seed_everything(db, uid: int) -> None:
    """A row naming `uid` in every table wipe_user covers (open items too), one
    per user column; `uid` keeps the rows apart (ids, urls, message ids)."""
    post = (
        "INSERT INTO link_check_posts (url, guild_id, channel_id, message_id, author_id, "
        "posted_at) VALUES (?, 1, 1, ?, ?, ?)"
    )
    pending = (
        "INSERT INTO link_checks_pending (url, created_at, next_try_at, charge_member) "
        "VALUES (?, ?, ?, ?)"
    )
    nomination = (
        "INSERT INTO nominations (team, nominee_id, nominator_id, closes_at, status) "
        "VALUES (?, ?, ?, ?, 'open')"
    )
    rows = [
        (
            "INSERT INTO user_profile (user_id, is_minor, gender, onboarded_at) "
            "VALUES (?, 0, 'female', ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO mod_reports (user_id, severity, reason, created_at) "
            "VALUES (?, 'high', 'r', ?)",
            (uid, NOW),
        ),
        ("INSERT INTO stock_accounts (user_id, cash, created_at) VALUES (?, 100, ?)", (uid, NOW)),
        ("INSERT INTO stock_holdings (user_id, team, shares) VALUES (?, 'TOR', 1)", (uid,)),
        (
            "INSERT INTO stock_trades (user_id, team, shares, price, at) "
            "VALUES (?, 'TOR', 1, 10, ?)",
            (uid, NOW),
        ),
        # a placed bet (its id is `uid`: BET_ROWS find it once it's gone) with a
        # leg, its page's link and its outcome post (cascades of 064 and 067,
        # under 068's locks)
        (
            "INSERT INTO parlays (id, user_id, stake, odds_milli, potential_payout, placed_at) "
            "VALUES (?, ?, 10, 2000, 20, ?)",
            (uid, uid, NOW),
        ),
        (
            "INSERT INTO parlay_legs (parlay_id, leg_no, nhl_game_id, away, home, provider, "
            "event_id, market, side, odds_milli, bookmaker, priced_at, start_utc) "
            "VALUES (?, 1, 1, 'TOR', 'MTL', 'p', 'e', 'moneyline', 'TOR', 2000, 'b', ?, ?)",
            (uid, NOW, NOW),
        ),
        ("INSERT INTO parlay_outcome_posts (parlay_id) VALUES (?)", (uid,)),
        (
            "INSERT INTO bet_links (token_hash, user_id, parlay_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (f"placed{uid}", uid, uid, NOW),
        ),
        # a draft's link
        (
            "INSERT INTO bet_links (token_hash, user_id, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (f"hash{uid}", uid, NOW, NOW),
        ),
        (
            "INSERT INTO swear_counts (user_id, term, count, last_at) VALUES (?, 'x', 1, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO swear_messages (message_id, channel_id, user_id, term, count, at) "
            "VALUES (?, 1, ?, 'x', 1, ?)",
            (uid, uid, NOW),
        ),
        (
            "INSERT INTO fixed_links (message_id, original_id, channel_id, author_id, "
            "created_at) VALUES (?, 1, 1, ?, ?)",
            (uid, uid, NOW),
        ),
        ("INSERT INTO board_reactions (message_id, user_id, emoji) VALUES (1, ?, 'x')", (uid,)),
        (
            "INSERT INTO game_updates (game_id, user_id, created_at) VALUES (1, ?, ?)",
            (uid, NOW),
        ),
        # open: purge_departed would wait for these
        (nomination, ("TOR", uid, 1, NOW)),
        (nomination, ("MTL", uid + 1000, uid, NOW)),
        # their vote on someone else's poll (nominee uid + 2000)
        (nomination, ("BOS", uid + 2000, 1, NOW)),
        (
            "INSERT INTO nomination_votes (nomination_id, user_id, approve, voted_at) "
            "VALUES ((SELECT id FROM nominations WHERE nominee_id = ?), ?, 1, ?)",
            (uid + 2000, uid, NOW),
        ),
        (
            "INSERT INTO gif_proposals (team, event, url, proposer_id, status, created_at) "
            "VALUES ('TOR', 'goal', ?, ?, 'pending', ?)",
            (f"u{uid}", uid, NOW),
        ),
        ("INSERT INTO team_mods (team, user_id) VALUES ('TOR', ?)", (uid,)),
        (
            "INSERT INTO team_mutes (team, user_id, expires_at) VALUES ('TOR', ?, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO channel_mutes (channel_id, user_id, expires_at) VALUES (5, ?, ?)",
            (uid, NOW),
        ),
        (
            "INSERT INTO exiled_users (user_id, added_by, added_at) VALUES (?, ?, ?)",
            (uid, uid, NOW),
        ),
        ("INSERT INTO quarantined_members (user_id, since) VALUES (?, ?)", (uid, NOW)),
        # a deferred link check only they posted, and one someone else posted too
        (pending, (f"only{uid}", NOW, NOW, uid)),
        (post, (f"only{uid}", uid, uid, NOW)),
        (pending, (f"shared{uid}", NOW, NOW, uid)),
        (post, (f"shared{uid}", uid, uid, NOW)),
        (post, (f"shared{uid}", uid + 1, 1, NOW)),
        # them as the moderator behind someone else's row
        (
            "INSERT INTO link_bans (url, host, source, banned_by, banned_at) "
            "VALUES (?, 'h', 'moderator', ?, ?)",
            (f"ban{uid}", uid, NOW),
        ),
        (
            "INSERT INTO link_allows (url, host, allowed_by, allowed_at) VALUES (?, 'h', ?, ?)",
            (f"ok{uid}", uid, NOW),
        ),
    ]
    for sql, params in rows:
        await db.execute(sql, params)


# rows of the seeded placed bet that name no user: (table, its bet column)
BET_ROWS = (("parlay_legs", "parlay_id"), ("parlay_outcome_posts", "parlay_id"))


async def rows_naming(db, uid: int) -> dict[str, int]:
    """{table: rows} where a WIPED_ROWS or ATTRIBUTION_COLUMNS column is `uid`,
    or (BET_ROWS) that belong to `uid`'s seeded placed bet."""
    found: dict[str, int] = {}
    for table, column in (*privacy.WIPED_ROWS, *privacy.ATTRIBUTION_COLUMNS, *BET_ROWS):
        count = f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?"  # module constants
        row = await db.fetchone(count, (uid,))
        if row is not None and row["n"]:
            found[table] = found.get(table, 0) + row["n"]
    return found
