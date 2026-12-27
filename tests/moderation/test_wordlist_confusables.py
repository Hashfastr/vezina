import pytest

from tests.data import shipped_wordlists
from vezina.moderation.wordlists import WordMatcher, normalize


@pytest.fixture(scope="module")
def lists():
    return shipped_wordlists()


@pytest.mark.parametrize(
    "text",
    [
        "n\u0131gger",  # Turkish dotless i
        "\u0274\u026a\u0262\u0262\u1d07\u0280",  # small capitals ɴɪɢɢᴇʀ
        "🇳🇮🇬🇬🇪🇷",  # regional indicators
        "🇳 🇮 🇬 🇬 🇪 🇷",
        "n\u0456gg\u0435r",  # Cyrillic i, e
        "n\u0456gger",  # Cyrillic i only
        "n \u0456 g g \u0435 r",  # spaced, Cyrillic lone letters
        "\u0442\u043e\u0442 f\u0430g",  # Cyrillic a
        "\u039d\u0399GGER",  # Greek capital N, I
        "🅵🅰🅶",  # negative squared letters
        "ⓕⓐⓖ",  # circled letters
        "n\u00adig\u200bger",  # soft hyphen, zero-width space inside the word
    ],
)
def test_severe_list_catches_confusables(lists, text):
    assert WordMatcher(lists.severe).find(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "N\u0131ger and Nigeria",  # still the country
        "Fagerh\u00f6lm sc\u00f6red",
        "na\u00efve caf\u00e9 \u00f1",
        "\u041f\u0440\u0438\u0432\u0435\u0442, \u043a\u0430\u043a \u0434\u0435\u043b\u0430?",
        "\u039a\u03b1\u03bb\u03b7\u03bc\u03ad\u03c1\u03b1",
        "go habs go 🇨🇦🇺🇸",
        "\u0440\u0430\u043a\u0443",  # Russian "раку" is not "paky"
        "\u043d\u0435 \u0431\u043e\u0439\u0441\u044f \u0440\u0430\u043a\u0443, ok",
    ],
)
def test_confusable_folding_adds_no_false_positives(lists, text):
    for terms in (lists.severe, lists.pg13, lists.report):
        assert WordMatcher(terms).find(text) is None, text


def test_normalize_folds_lookalikes():
    assert normalize("\u0262\u1d0f\u1d00\u029f") == "goal"
    assert normalize("H\u00c9LLO") == "hello"
