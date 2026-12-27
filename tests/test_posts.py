from vezina.posts import plan_edits, split_document


def test_breaks_and_comments():
    text = "<!-- note\nmore -->\n# One\nhi\n---\n## Two\nthere\n\n---\n"
    assert split_document(text) == ["# One\nhi", "## Two\nthere"]


def test_long_parts_split_at_paragraphs_then_lines():
    para = "\n".join(["line"] * 10)  # 49 chars
    text = "\n\n".join([para] * 3)
    parts = split_document(text, limit=110)
    assert parts == [f"{para}\n\n{para}", para]
    assert all(len(p) <= 110 for p in split_document("x\n" * 200, limit=50))
    assert split_document("y" * 25, limit=10) == ["y" * 10, "y" * 10, "y" * 5]


def test_plan_edits():
    assert plan_edits(0, ["a", "b"]) == (0, 2, 0)
    assert plan_edits(3, ["a", "b"]) == (2, 0, 1)
    assert plan_edits(2, ["a", "b", "c"]) == (2, 1, 0)


def test_shipped_documents_fit():
    from pathlib import Path

    for name in ("announcement", "rules"):
        text = (Path(__file__).parents[1] / "content" / f"{name}.md").read_text()
        parts = split_document(text)
        assert parts and all(len(p) <= 2000 for p in parts)
        assert all("<!--" not in p for p in parts)


def test_announcement_promises_no_onboarding_questions():
    """Onboarding asks nothing since 1.2."""
    from pathlib import Path

    text = (Path(__file__).parents[1] / "content" / "announcement.md").read_text()
    assert "**{#welcome}**: press **Get started** to unlock the server." in text
    assert "question" not in text.lower()


def test_channel_links():
    from vezina.posts import link_channels

    text = link_channels("go to {#team-select} or {#nope}", {"team-select": 5}.get)
    assert text == "go to <#5> or #nope"
