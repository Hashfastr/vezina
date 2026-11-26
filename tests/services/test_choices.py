from vezina.services.choices import team_autocomplete


async def test_team_autocomplete():
    choices = await team_autocomplete(None, "leaf")
    assert [(c.name, c.value) for c in choices] == [("TOR · Toronto Maple Leafs", "TOR")]
    assert [c.value for c in await team_autocomplete(None, "nyr")] == ["NYR"]
    assert len(await team_autocomplete(None, "")) == 25
