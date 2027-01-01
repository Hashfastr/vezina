import pytest

from vezina.macros.table import (
    BY_WORD,
    CANT_RETRACT,
    DEPRECATED,
    MACROS,
    USE_NEXTGAME,
    USE_REPORT,
    Action,
    find_macro,
)

COMMANDS = {
    "!period": Action.PERIOD,
    "!score": Action.SCORE,
    "!scoreupdates": Action.UPDATES,
    "!updates": Action.UPDATES,
    "!update": Action.UPDATES,
    "!tv": Action.TV,
    "!leaderboard": Action.LEADERBOARD,
}
BETTING = {
    "!bet": Action.BET,
    "!bal": Action.BALANCE,
    "!balance": Action.BALANCE,
    "!bets": Action.OPEN_BETS,
    "!placedbets": Action.OPEN_BETS,
    "!bethistory": Action.BET_HISTORY,
}
REPLIES = {"!report": USE_REPORT, "!nextgame": USE_NEXTGAME}
BETTING_REPLIES = {
    "!allin": DEPRECATED,
    "!doubledown": DEPRECATED,
    "!rbet": DEPRECATED,
    "!retractbet": CANT_RETRACT,
}


def test_every_macro_word_is_listed_once_lowercase_with_its_bang():
    words = [w for m in MACROS for w in m.words]
    assert len(words) == len(set(words)) == len(BY_WORD)
    assert all(w.startswith("!") and w == w.lower() and " " not in w for w in words)
    assert set(words) == {*COMMANDS, *BETTING, *REPLIES, *BETTING_REPLIES}


@pytest.mark.parametrize("word", [*COMMANDS, *BETTING])
def test_command_macros_run_their_action(word):
    macro = find_macro(word, betting=True)
    assert macro is not None
    assert macro.action == {**COMMANDS, **BETTING}[word]


@pytest.mark.parametrize("word", [*REPLIES, *BETTING_REPLIES])
def test_reply_macros_answer_their_text(word):
    macro = find_macro(word, betting=True)
    assert macro is not None and macro.action == Action.REPLY
    assert macro.reply == {**REPLIES, **BETTING_REPLIES}[word]


def test_the_deprecated_reply_is_the_owners_text():
    assert DEPRECATED == "Deprecated command, please use /bet"


@pytest.mark.parametrize("word", [*BETTING, *BETTING_REPLIES])
def test_betting_macros_need_betting_on(word):
    assert find_macro(word, betting=False) is None


@pytest.mark.parametrize("word", [*COMMANDS, *REPLIES])
def test_other_macros_work_with_betting_off(word):
    assert find_macro(word, betting=False) is not None


def test_any_case_and_the_rest_of_the_message_ignored():
    assert find_macro("!BaL", betting=True) == BY_WORD["!bal"]
    assert find_macro("  !bet 50 on CHI", betting=True) == BY_WORD["!bet"]
    assert find_macro("!nextgame CHI\nplease", betting=False) == BY_WORD["!nextgame"]


@pytest.mark.parametrize(
    "content",
    ["", "   ", "period", "! period", "!periods", "!bet, please", "hey !bet", "!unknown"],
)
def test_only_a_first_word_that_is_a_macro_counts(content):
    assert find_macro(content, betting=True) is None


def test_report_reply_also_says_to_delete_the_message():
    """!report @user leaves the member's public message (and its ping) up."""
    assert "/report @user [message]" in USE_REPORT
    assert "Delete your message here" in USE_REPORT
