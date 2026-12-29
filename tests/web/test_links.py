import hashlib
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest

from vezina.parlays import store as parlays
from vezina.parlays.draft import Draft
from vezina.parlays.rules import MONEYLINE, Leg, Selection, Slip
from vezina.stocks import store as stocks
from vezina.web import links

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
HOURS = 24


async def placed_bet(db, user_id: int = 1) -> int:
    start = NOW + timedelta(hours=2)
    leg = Leg(
        game_id=2026020500,
        away="BOS",
        home="TOR",
        start=start,
        selection=Selection(MONEYLINE, "TOR"),
        odds_milli=2000,
        bookmaker="draftkings",
        priced_at=NOW,
        provider="nhl",
        event_id="1",
    )
    await stocks.account(db, user_id)
    placed = await parlays.place(db, user_id, Slip((leg,), 10), max_open=10, at=NOW)
    return placed.id


async def settle(db, parlay_id: int, at: datetime) -> None:
    await db.execute(
        "UPDATE parlays SET status = 'lost', payout = 0, settled_at = ? WHERE id = ?",
        (at.isoformat(), parlay_id),
    )


async def rows(db) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM bet_links")
    return row["n"] if row else 0


def test_a_token_is_128_random_url_safe_bits():
    tokens = {links.new_token() for _ in range(200)}
    assert len(tokens) == 200
    for token in tokens:
        assert links.TOKEN_SHAPE.fullmatch(token)
        assert len(token) == links.TOKEN_LENGTH == 22  # 16 bytes, base64url, no padding
    assert links.TOKEN_BYTES * 8 >= 128


def test_the_hash_is_the_tokens_sha256_and_logs_show_only_its_start():
    hashed = links.token_hash("abc")
    assert hashed == hashlib.sha256(b"abc").hexdigest() and len(hashed) == 64
    assert links.short(hashed) == hashed[:8]


def test_url_is_the_public_url_and_the_token():
    assert links.url("https://bets.example.com", "tok") == "https://bets.example.com/tok"
    assert links.url("https://example.com/bets", "tok") == "https://example.com/bets/tok"


def test_expiry_of_a_draft_and_of_a_placed_bet():
    end = NOW + timedelta(hours=HOURS)
    assert links.expiry(end, None) == end
    assert links.expiry(None, None) is None  # a placed bet still open: no end
    assert links.expiry(None, NOW) == NOW + timedelta(days=links.PLACED_DAYS)
    assert links.is_live(False, end, None, NOW)
    assert not links.is_live(False, end, None, end)
    assert not links.is_live(True, end, None, NOW)
    assert links.is_live(False, None, None, NOW + timedelta(days=365))
    settled = NOW + timedelta(days=links.PLACED_DAYS)
    assert links.is_live(False, None, NOW, settled - timedelta(seconds=1))
    assert not links.is_live(False, None, NOW, settled)


def test_a_draft_round_trips_through_json():
    draft = Draft(("2026020500:ml:TOR:", "2026020501:ml:COL:"), 25, True)
    assert Draft.from_json(draft.to_json()) == draft
    assert Draft.from_json(Draft().to_json()) == Draft((), None, False)


async def test_create_stores_only_the_hash_and_lookup_finds_it(db, caplog):
    with caplog.at_level(logging.DEBUG, logger="vezina.web.links"):
        token = await links.create(db, 7, NOW, HOURS)
    row = await db.fetchone("SELECT * FROM bet_links")
    assert row is not None
    assert row["token_hash"] == links.token_hash(token) and token not in str(dict(row))
    assert token not in caplog.text and links.short(row["token_hash"]) in caplog.text
    link = await links.lookup(db, token, NOW)
    assert link is not None
    assert (link.user_id, link.draft, link.parlay_id) == (7, None, None)
    assert link.expires_at == NOW + timedelta(hours=HOURS)


async def test_lookup_refuses_unknown_malformed_and_expired_tokens(db):
    token = await links.create(db, 7, NOW, HOURS)
    assert await links.lookup(db, links.new_token(), NOW) is None
    assert await links.lookup(db, token + "x", NOW) is None
    assert await links.lookup(db, "../static/style.css", NOW) is None
    assert await links.lookup(db, token, NOW + timedelta(hours=HOURS)) is None
    assert await links.lookup(db, token, NOW + timedelta(hours=HOURS - 1)) is not None


async def test_save_draft_on_a_live_draft_link_only(db):
    token = await links.create(db, 7, NOW, HOURS)
    draft = Draft(("2026020500:ml:TOR:",), 10, False)
    assert await links.save_draft(db, token, draft, links.NEW_VERSION, NOW) == 1
    link = await links.lookup(db, token, NOW)
    assert link is not None and (link.draft, link.version) == (draft, 1)
    expired = await links.save_draft(db, token, draft, 1, NOW + timedelta(hours=HOURS))
    assert expired == links.Conflict(None)
    assert await links.save_draft(db, links.new_token(), draft, 0, NOW) == links.Conflict(None)


async def test_a_new_link_is_at_the_first_version(db):
    token = await links.create(db, 7, NOW, HOURS)
    link = await links.lookup(db, token, NOW)
    assert link is not None and link.version == links.NEW_VERSION == 0


async def test_each_save_adds_a_version_and_a_stale_one_gets_the_draft_back(db):
    token = await links.create(db, 7, NOW, HOURS)
    panel = Draft(("2026020500:ml:TOR:",), None, False)
    page = Draft(("2026020501:ml:COL:",), 25, True)
    assert await links.save_draft(db, token, panel, 0, NOW) == 1
    assert await links.save_draft(db, token, page, 1, NOW) == 2
    stale = await links.save_draft(db, token, Draft(), 1, NOW)  # made on version 1
    assert isinstance(stale, links.Conflict) and stale.link is not None
    assert (stale.link.draft, stale.link.version) == (page, 2)  # nothing overwritten
    assert await links.save_draft(db, token, Draft(), 2, NOW) == 3
    link = await links.lookup(db, token, NOW)
    assert link is not None and (link.draft, link.version) == (Draft(), 3)


async def test_a_placed_link_takes_no_draft(db):
    token = await links.create(db, 1, NOW, HOURS)
    bet = await placed_bet(db)
    assert await links.attach(db, token, 1, bet, NOW, 0)
    refused = await links.save_draft(db, token, Draft(), 0, NOW)
    assert isinstance(refused, links.Conflict) and refused.link is not None
    assert (refused.link.parlay_id, refused.link.version) == (bet, 1)  # attaching is a change


async def test_attach_at_a_version_only_while_the_draft_is_at_it(db):
    token = await links.create(db, 1, NOW, HOURS)
    bet = await placed_bet(db)
    assert await links.save_draft(db, token, Draft(("2026020500:ml:TOR:",), 10), 0, NOW) == 1
    assert not await links.attach(db, token, 1, bet, NOW, 0)  # changed since
    assert await links.attach(db, token, 1, bet, NOW, 1)


async def test_a_claim_places_a_draft_once(db):
    """Two sides placing the same draft version: the claim refuses the second
    inside the transaction storing it (placing.Betting.commit), so it rolls back."""
    token = await links.create(db, 1, NOW, HOURS)
    first, second = await placed_bet(db), await placed_bet(db)
    assert await links.claim(db, token, 1, 0, NOW)(first)
    assert not await links.claim(db, token, 1, 0, NOW)(second)
    assert not await links.claim(db, token, 1, 1, NOW)(second)  # placed: no draft left
    link = await links.lookup(db, token, NOW)
    assert link is not None and link.parlay_id == first


async def test_attach_turns_the_draft_link_into_the_bets(db):
    token = await links.create(db, 1, NOW, HOURS)
    assert await links.save_draft(db, token, Draft(("2026020500:ml:TOR:",), 10), 0, NOW) == 1
    bet = await placed_bet(db)
    assert not await links.attach(db, token, 2, bet, NOW, 1)  # someone else's link
    assert await links.attach(db, token, 1, bet, NOW, 1)
    link = await links.lookup(db, token, NOW)
    assert link is not None and (link.parlay_id, link.draft, link.expires_at) == (bet, None, None)
    assert not await links.attach(db, token, 1, bet, NOW, 2)  # once
    # open: well past the draft's hours; settled: PLACED_DAYS more
    later = NOW + timedelta(days=100)
    assert await links.lookup(db, token, later) is not None
    await settle(db, bet, later)
    assert await links.lookup(db, token, later + timedelta(days=links.PLACED_DAYS - 1))
    assert await links.lookup(db, token, later + timedelta(days=links.PLACED_DAYS)) is None


async def test_an_expired_draft_link_cannot_take_a_bet(db):
    token = await links.create(db, 1, NOW, HOURS)
    bet = await placed_bet(db)
    assert not await links.attach(db, token, 1, bet, NOW + timedelta(hours=HOURS), 0)


async def test_link_placed_makes_a_link_showing_the_bet(db):
    first, second = await placed_bet(db), await placed_bet(db)
    token = await links.link_placed(db, 1, first, NOW)
    link = await links.lookup(db, token, NOW)
    assert link is not None and (link.user_id, link.parlay_id, link.draft) == (1, first, None)
    assert await links.link_placed(db, 1, second, NOW) != token
    assert await rows(db) == 2


async def test_revoke_kills_a_link_at_once(db):
    token = await links.create(db, 7, NOW, HOURS)
    assert await links.revoke(db, token)
    assert await links.lookup(db, token, NOW) is None
    assert not await links.revoke(db, token)
    assert not await links.revoke(db, links.new_token())


async def test_revoke_drafts_leaves_the_member_no_draft_link(db):
    older, old = await links.create(db, 1, NOW, HOURS), await links.create(db, 1, NOW, HOURS)
    placed = await links.link_placed(db, 1, await placed_bet(db), NOW)
    someone = await links.create(db, 2, NOW, HOURS)
    assert await links.revoke_drafts(db, 1) == 2
    assert await links.lookup(db, older, NOW) is None and await links.lookup(db, old, NOW) is None
    assert await links.lookup(db, placed, NOW) is not None  # a placed bet's link stays
    assert await links.lookup(db, someone, NOW) is not None
    assert await links.revoke_drafts(db, 1) == 0


TOKEN = "AbC-_0123456789abcdefg"  # token-shaped: 22 base64url characters


def test_posted_tokens_finds_bet_links_however_they_are_written():
    url = "https://bets.example.com"
    text = (
        f"help? {url}/{TOKEN} also <http://BETS.example.com/{TOKEN}/api/state> "
        f"bets.example.com/{'x' * 22}, ||https://bets.example.com/{'y' * 22}||"
    )
    assert links.posted_tokens(text, url) == [TOKEN, "x" * 22, "y" * 22]


def test_posted_tokens_takes_a_public_url_path_or_the_host_alone():
    url = "https://example.com/bets"
    text = f"example.com/bets/{TOKEN} and http://example.com/{'z' * 22}"
    assert links.posted_tokens(text, url) == [TOKEN, "z" * 22]


def test_posted_tokens_ignores_what_is_no_bet_link():
    url = "https://bets.example.com"
    assert links.posted_tokens(f"{url}/{TOKEN}x", url) == []  # longer than a token
    assert links.posted_tokens(f"{url}/short", url) == []
    assert links.posted_tokens(f"https://other.example.com/{TOKEN}", url) == []
    assert links.posted_tokens(f"https://open.spotify.com/track/{TOKEN}", url) == []
    assert links.posted_tokens(f"{url}/static/style.css", url) == []
    assert links.posted_tokens(f"https://{TOKEN}", "") == []  # no [web] public_url


@pytest.mark.parametrize(
    "written",
    [
        f"https://bets.example.com:443/{TOKEN}",  # the default port
        f"https://bets.example.com:/{TOKEN}",
        f"https://bets.example.com./{TOKEN}",  # a trailing dot on the host
        f"https://bets.example.com/%41{TOKEN[1:]}",  # an escaped token character
        f"https://bets.example.com/%2e/{TOKEN}",
        f"https://bets.example.com/./{TOKEN}",  # dot segments
        f"https://bets.example.com/x/../{TOKEN}",
        f"https://bets.example.com/../{TOKEN}",
        f"https://bets.example.com/a/b/./../../{TOKEN}",  # nested
        f"https://bets.example.com/a/../../b/../{TOKEN}",
        f"bets.example.com\\{TOKEN}",  # a backslash
        f"https://bets.exam\u00adple.com/{TOKEN}",  # a soft hyphen in the host
        f"https://bets\u3002example\u3002com/{TOKEN}",  # ideographic full stops
        f"https://\uff42\uff45\uff54\uff53.example.com/{TOKEN}",  # full-width letters
    ],
)
def test_posted_tokens_finds_a_link_spelled_as_a_browser_still_opens_it(written):
    assert links.posted_tokens(f"look {written} now", "https://bets.example.com") == [TOKEN]


def test_posted_tokens_reads_a_public_url_with_its_port_like_the_address_bar():
    url = "https://bets.example.com:443"
    assert links.posted_tokens(f"https://bets.example.com/{TOKEN}", url) == [TOKEN]


@pytest.mark.parametrize(
    "host", ["notbets.example.com", "my-bets.example.com", "a.bets.example.com"]
)
def test_posted_tokens_ignores_another_host_ending_in_the_pages(host):
    assert links.posted_tokens(f"https://{host}/{TOKEN}", "https://bets.example.com") == []


def test_mask_tokens_hides_each_token_and_keeps_the_rest():
    url = "https://bets.example.com"
    text = f"badword see {url}/{TOKEN} and bets.example.com/{'x' * 22}?a=1"
    assert links.mask_tokens(text, url) == (
        f"badword see {url}/{links.TOKEN_MASK} and bets.example.com/{links.TOKEN_MASK}?a=1"
    )
    assert links.mask_tokens("no link here", url) == "no link here"
    assert links.mask_tokens(f"{url}/{TOKEN}", "") == f"{url}/{TOKEN}"  # no page


def test_mask_tokens_hides_a_token_spelled_otherwise_too():
    url = "https://bets.example.com"
    escaped = f"{url}/%41{TOKEN[1:]}"
    masked = links.mask_tokens(f"{url}/{TOKEN} again {escaped}", url)
    assert masked == f"{url}/{links.TOKEN_MASK} again bets.example.com/{links.TOKEN_MASK}"


def test_mask_tokens_replaces_only_the_word_holding_an_escaped_token():
    """Nothing else of the text is read as browsed: `/badword/../` stays
    (rc8 review P2-2: the whole message came back with its dot segments
    resolved)."""
    url = "https://bets.example.com"
    text = f"bets.example.com/%41{'A' * 21} you /badword/../ ok\n%41 caf\u00e9"
    assert links.mask_tokens(text, url) == (
        f"bets.example.com/{links.TOKEN_MASK} you /badword/../ ok\n%41 caf\u00e9"
    )


def test_mask_tokens_hides_a_defanged_link_too():
    """The logs and #mod-log show links defanged (services.defang)."""
    url = "https://bets.example.com"
    text = f"not checking https://bets[.]example[.]com/{TOKEN}, evil[.]example/x"
    assert links.mask_tokens(text, url) == (
        f"not checking https://bets[.]example[.]com/{links.TOKEN_MASK}, evil[.]example/x"
    )


def test_posted_tokens_resolves_dot_segments_in_linear_time():
    """Resolving every nesting level once per pass was quadratic: a 10k
    character message took 0.2 s, several times per message (rc8 review P4-1)."""
    url = "https://bets.example.com"
    n = 20_000  # 100k characters, more than any Discord message
    text = f"bets.example.com{'/a' * n}{'/..' * n}/{TOKEN}"
    started = time.perf_counter()
    assert links.posted_tokens(text, url) == [TOKEN]
    assert links.mask_tokens(text, url).endswith(f"/{links.TOKEN_MASK}")
    assert links.posted_tokens("/a" * n + "/.." * n, url) == []  # no host: not resolved
    assert time.perf_counter() - started < 1


def test_mask_path_tokens_hides_a_request_lines_token():
    """aiohttp.server logs a malformed request's line: a path, no host."""
    line = f"b'GET /{TOKEN} x/api/state HTTP/1.1' /static/style.css"
    assert links.mask_path_tokens(line) == (
        f"b'GET /{links.TOKEN_MASK} x/api/state HTTP/1.1' /static/style.css"
    )
    escaped = f"GET /%41{TOKEN[1:]}/api/state HTTP/1.1"
    assert links.mask_path_tokens(escaped) == f"GET /{links.TOKEN_MASK} HTTP/1.1"
    assert links.mask_path_tokens(f"/{TOKEN}x and {TOKEN}") == f"/{TOKEN}x and {TOKEN}"


def test_page_hosts_is_the_public_urls_host():
    assert links.page_hosts("https://Bets.Example.com.:8443") == ("bets.example.com",)
    assert links.page_hosts("") == ()


async def test_revoke_posted_ends_a_link_and_names_its_owner(db, caplog):
    token = await links.create(db, 7, NOW, HOURS)
    with caplog.at_level(logging.DEBUG, logger="vezina.web.links"):
        assert await links.revoke_posted(db, token) == links.RevokedLink(7, None)
    assert await links.lookup(db, token, NOW) is None
    assert token not in caplog.text
    # dead already: still its owner
    assert await links.revoke_posted(db, token) == links.RevokedLink(7, None)
    assert await links.revoke_posted(db, links.new_token()) is None


async def test_revoke_posted_names_the_bet_placed_from_the_link(db):
    bet = await placed_bet(db)
    token = await links.link_placed(db, 1, bet, NOW)
    assert await links.revoke_posted(db, token) == links.RevokedLink(1, bet)


async def test_revoke_all_turns_off_every_live_link(db):
    draft = await links.create(db, 1, NOW, HOURS)
    placed = await links.link_placed(db, 2, await placed_bet(db), NOW)
    assert await links.revoke_all(db) == 2
    assert await links.lookup(db, draft, NOW) is None
    assert await links.lookup(db, placed, NOW) is None
    assert await links.revoke_all(db) == 0


async def test_delete_dead_keeps_only_live_links(db):
    live_draft = await links.create(db, 1, NOW, HOURS)
    await links.create(db, 1, NOW - timedelta(hours=HOURS), HOURS)  # expired now
    revoked = await links.create(db, 1, NOW, HOURS)
    await links.revoke(db, revoked)
    open_bet, recent, old = await placed_bet(db), await placed_bet(db), await placed_bet(db)
    open_link = await links.link_placed(db, 1, open_bet, NOW)
    recent_link = await links.link_placed(db, 1, recent, NOW)
    await links.link_placed(db, 1, old, NOW)
    await settle(db, recent, NOW - timedelta(days=links.PLACED_DAYS - 1))
    await settle(db, old, NOW - timedelta(days=links.PLACED_DAYS))
    assert await links.delete_dead(db, NOW) == 3
    kept = {r["token_hash"] for r in await db.fetchall("SELECT token_hash FROM bet_links")}
    assert kept == {links.token_hash(t) for t in (live_draft, open_link, recent_link)}
    assert await links.delete_dead(db, NOW) == 0


async def test_a_deleted_bet_takes_its_link_with_it(db):
    bet = await placed_bet(db)
    await links.link_placed(db, 1, bet, NOW)
    await db.execute("DELETE FROM parlays WHERE id = ?", (bet,))
    assert await rows(db) == 0
