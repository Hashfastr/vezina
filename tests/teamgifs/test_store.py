from vezina.teamgifs import rules, store

URL = "https://example.com/a.gif"


async def test_create_and_get(db):
    pid = await store.create_proposal(db, "TOR", "goal", URL, 7)
    p = await store.get_proposal(db, pid)
    assert p is not None
    assert (p.team, p.event, p.url, p.proposer_id, p.status) == ("TOR", "goal", URL, 7, "pending")
    assert p.approval_message_id is None
    assert await store.get_proposal(db, 999) is None


async def test_lookup_by_message(db):
    pid = await store.create_proposal(db, "TOR", "goal", URL, 7)
    await store.set_approval_message(db, pid, 555)
    found = await store.proposal_for_message(db, 555)
    assert found is not None and found.id == pid
    assert await store.proposal_for_message(db, 556) is None


async def test_pending_before_filters_team_event_status_and_newer(db):
    a = await store.create_proposal(db, "TOR", "goal", URL, 1)
    b = await store.create_proposal(db, "TOR", "goal", URL, 1)
    await store.create_proposal(db, "TOR", "win", URL, 1)
    await store.create_proposal(db, "EDM", "goal", URL, 1)
    c = await store.create_proposal(db, "TOR", "goal", URL, 1)
    d = await store.create_proposal(db, "TOR", "goal", "", 1, kind=rules.RESET)
    await store.resolve(db, b, rules.DENIED)
    assert [p.id for p in await store.pending_before(db, "TOR", "goal", d + 1)] == [a, c, d]
    assert [p.id for p in await store.pending_before(db, "TOR", "goal", c)] == [a]
    assert await store.pending_before(db, "TOR", "goal", a) == []  # nothing older


async def test_resolve_only_once(db):
    pid = await store.create_proposal(db, "TOR", "goal", URL, 1)
    assert await store.resolve(db, pid, rules.APPROVED) is True
    assert await store.resolve(db, pid, rules.DENIED) is False
    resolved = await store.get_proposal(db, pid)
    assert resolved is not None and resolved.status == rules.APPROVED


async def test_team_gif_upsert_list_delete(db):
    assert await store.set_team_gif(db, "TOR", "goal", URL) is None
    assert await store.set_team_gif(db, "TOR", "goal", "https://example.com/b.gif") == URL
    await store.set_team_gif(db, "TOR", "win", URL)
    await store.set_team_gif(db, "EDM", "goal", URL)
    assert await store.team_gifs(db, "TOR") == {"goal": "https://example.com/b.gif", "win": URL}
    assert await store.delete_team_gif(db, "TOR", "goal") == "https://example.com/b.gif"
    assert await store.delete_team_gif(db, "TOR", "goal") is None
    assert await store.team_gifs(db, "TOR") == {"win": URL}


async def test_replace_team_gif_only_if_unchanged(db):
    await store.set_team_gif(db, "TOR", "goal", URL)
    assert await store.replace_team_gif(db, "TOR", "goal", "https://other", "x.gif") is False
    assert await store.replace_team_gif(db, "TOR", "goal", URL, "x.gif") is True
    assert await store.team_gifs(db, "TOR") == {"goal": "x.gif"}
    assert await store.gif_in_use(db, "x.gif") and not await store.gif_in_use(db, URL)


async def test_pending_ids(db):
    a = await store.create_proposal(db, "TOR", "goal", URL, 1)
    b = await store.create_proposal(db, "TOR", "win", URL, 1)
    await store.resolve(db, a, rules.DENIED)
    assert await store.pending_ids(db) == {b}
