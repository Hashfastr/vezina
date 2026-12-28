"""vezina-30e: /setup-og's pure part (vezina.roles.og_blackjack)."""

from tests.fakes import member, role
from vezina.roles.og_blackjack import OG_BLACKJACK, OgRun, og_log_line, og_summary, og_targets


def test_targets_skip_bots_holders_and_the_exiled():
    og = role(OG_BLACKJACK)
    fan, holder, exiled, bot = member(1, "TOR"), member(2, og), member(3), member(4, bot=True)
    targets = og_targets([fan, holder, exiled, bot], og.id, {3})
    assert targets.give == [fan]
    assert (targets.holding, targets.exiled) == (1, 1)


def test_summary_and_log_line():
    run = OgRun(created=True, given=40, holding=2, exiled=1, left=1)
    assert og_summary(run) == (
        "Created the OG Blackjack role.\n"
        "Given to 40 members; 2 already had it.\n"
        "Skipped 1 exiled.\n"
        "1 left the server meanwhile."
    )
    assert og_log_line(7, run) == (
        "🃏 <@7> ran /setup-og, creating the role: OG Blackjack given to 40 members"
    )


def test_a_rerun_with_nothing_to_do_says_so():
    run = OgRun(created=False, given=0, holding=42, exiled=0)
    assert og_summary(run) == "Found the OG Blackjack role.\nGiven to 0 members; 42 already had it."
    assert og_log_line(7, run).endswith("given to 0 members")


def test_an_incomplete_run_asks_for_a_rerun():
    run = OgRun(created=False, given=3, holding=0, exiled=0, failed=2, stopped="refused.")
    assert "⚠️ 2 failed (see the bot log): rerun /setup-og." in og_summary(run)
    assert og_summary(run).endswith("⚠️ Stopped: refused.")
    assert og_log_line(7, run).endswith("(incomplete)")
