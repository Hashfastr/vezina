from types import SimpleNamespace

from vezina.moderation.actions import plan_response
from vezina.moderation.detectors import Severity, Verdict
from vezina.moderation.reports import (
    create_report,
    excerpt,
    handled_embed,
    report_embed,
    set_status,
)

MEMBER = SimpleNamespace(mention="<@42>", id=42)
MOD = SimpleNamespace(mention="<@7>")


def field(embed, name) -> str:
    value = next(f.value for f in embed.fields if f.name == name)
    assert value is not None
    return value


def test_excerpt_truncates_and_spoilers():
    out = excerpt("x" * 500)
    assert out.startswith("||") and out.endswith("||")
    assert len(out[2:-2]) == 200
    assert out[-3] == "…"
    assert excerpt("short") == "||short||"
    assert excerpt("   ") == "(no text)"


def test_excerpt_cannot_break_out_of_spoiler():
    out = excerpt("a|| visible ||b")
    assert out == "||a\\|\\| visible \\|\\|b||"


def test_excerpt_cannot_inject_a_masked_link():
    out = excerpt("[Click to appeal](https://evil.example/appeal)")
    assert out == "||Click to appeal (`https://evil[.]example/appeal`)||"
    assert "](" not in out


def test_excerpt_code_span_cannot_close_the_spoiler():
    out = excerpt("https://evil.com/||x||")
    assert out == "||`https://evil[.]com/%7C%7Cx`\\|\\|||"


def test_report_embed_high():
    verdicts = [
        Verdict(Severity.HIGH, "severe slur: 'badword'", "severe_word", (1, 2)),
        Verdict(Severity.HIGH, "phishing domain: evil.gg", "phishing_domain", (2,)),
    ]
    response = plan_response(verdicts, timeout_minutes=60)
    embed = report_embed(MEMBER, verdicts, response, "https://jump", "y" * 300, report_id=9)
    assert embed.description is not None
    assert "<@42>" in embed.description and "https://jump" in embed.description
    detected = field(embed, "Detected")
    assert "||severe slur: 'badword'||" in detected  # word reasons spoilered
    assert "phishing domain: evil.gg" in detected
    assert "Timed out for 60 min" in field(embed, "Action")
    assert "Deleted 2 message(s)" in field(embed, "Action")
    assert len(field(embed, "Message")) == 204
    assert embed.footer.text == "Report #9"


def test_report_embed_low():
    verdicts = [Verdict(Severity.LOW, "link from new account", "new_account_link", (1,))]
    embed = report_embed(MEMBER, verdicts, plan_response(verdicts), "u", "hi")
    assert "no timeout" in field(embed, "Action")
    assert embed.footer.text is None


def test_handled_embed_adds_then_replaces_field():
    verdicts = [Verdict(Severity.LOW, "r", "spam_rate", (1,))]
    embed = report_embed(MEMBER, verdicts, plan_response(verdicts), "u", "hi")
    once = handled_embed(embed, "kept_muted", MOD)
    assert field(once, "Handled") == "Kept muted by <@7>"
    twice = handled_embed(once, "banned", MOD)
    assert [f.name for f in twice.fields].count("Handled") == 1
    assert field(twice, "Handled") == "Banned by <@7>"
    assert "Handled" not in [f.name for f in embed.fields]  # original untouched


async def report_row(db, rid):
    return await db.fetchone("SELECT * FROM mod_reports WHERE id = ?", (rid,))


async def test_report_rows(db):
    rid = await create_report(db, 42, Severity.HIGH, "slur", 1000)
    row = await report_row(db, rid)
    assert row is not None
    assert row["severity"] == "high" and row["status"] == "open" and row["message_id"] == 1000
    assert await set_status(db, rid, "banned")
    row = await report_row(db, rid)
    assert row is not None and row["status"] == "banned"
    assert not await set_status(db, 999, "banned")


def test_excerpt_trailing_backslash_cannot_break_out_of_spoiler():
    assert excerpt("slur\\") == "||slur\\\\||"  # escaped backslash, then a real closing ||
    out = excerpt("a\\|| visible ||b")
    assert out == "||a\\\\\\|\\| visible \\|\\|b||"
    # once escapes are consumed, the only unescaped || are the outer pair
    body = out[2:-2]
    i, unescaped = 0, []
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        unescaped.append(body[i])
        i += 1
    assert "|" not in unescaped
