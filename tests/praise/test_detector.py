"""vezina.praise.detector over the shipped phrase lists (datasets/praise.txt,
insults.txt): thanks and insults aimed at Vezina match; talk about the Vezina
Trophy, thanks or insults aimed at anyone else, and quotes don't."""

import pytest

from vezina.moderation.wordlists import (
    DATA_DIR,
    REGEX_PREFIX,
    load_wordlist,
    normalize,
    regex_problem,
)
from vezina.praise.detector import (
    INSULT,
    INSULTS_FILE,
    PRAISE,
    PRAISE_FILE,
    PraiseDetector,
    bot_names,
)

BOT = 123  # the bot's user id
ROLE = 777  # its role's
OTHER = 456  # a member's


@pytest.fixture(scope="module")
def detector() -> PraiseDetector:
    return PraiseDetector.load(DATA_DIR)


def classify(detector: PraiseDetector, text: str, *names: str, replied: bool = False):
    return detector.classify(text, names, bot_ids={BOT, ROLE}, replied=replied)


PRAISED = [
    # the owner's examples and their common variants, both orders
    "thanks vezina",
    "thank you vezina",
    "thankyou vezina",
    "thanku vezina",
    "Thank you so much Vezina!",
    "vezina thanks",
    "Vezina, thank you!",
    "love you vezina",
    "vezina love you",
    "i love you vezina",
    "good bot vezina",
    "vezina good bot",
    "ty vezina",
    "tysm vezina",
    "thx vezina",
    "thanks a lot vezina",
    "thanks again vezina",
    "thanks vezina again",
    "cheers vezina",
    "merci beaucoup vezina",
    "much appreciated vezina",
    "good job vezina",
    "great job, Vezina",
    "well done vezina",
    "you rock vezina",
    "vezina you're the best",
    "you're the best vezina",
    "ur the best vezina",
    "vezina is the best bot",
    "vezina is great",
    "i love vezina",
    "everyone loves vezina",
    "thanks to vezina we got the score",
    # the phrase first, nothing or a complement after it, the name last
    "thanks for the stats vezina",
    "thank you for the update, Vezina",
    "ty for the lineup vezina lol",
    "love you too vezina",
    "thanks again for the stats, vezina",
    "great job tonight vezina",
    "thanks, Vezina, for the stats",
    # small words around it, and between the name and the phrase
    "lol thanks vezina",
    "thanks vezina lol",
    "ok thank you vezina!!",
    "thanks lol vezina",
    "Vezina lol thanks",
    "Vezina, ok thanks",
    # leetspeak, repeated letters, spacing, case, accents, emoji
    "thaaaanks vezina",
    "thanksss vezinaaa",
    "th4nks v3z1na",
    "t h a n k s vezina",
    "THANKS VEZINA",
    "Vézina thanks",
    "thanks Vezina 🙏",
    "thank you vezina ❤️",
    "thanks vezina!!🙏",
    "thanks <:goal:123456789012345678> vezina",
    # its name as a sentence of its own: the rest is said to it
    "Vezina! Thank you!",
    "hey vezina. thank you",
    "Vezina! Well done!",  # "well" is a small word, and part of the phrase
    # its mention (picked or typed), its role's
    "@vezina thanks",
    f"<@{BOT}> thanks",
    f"thanks <@{BOT}>",
    f"<@!{BOT}> ty",
    f"<@&{ROLE}> thank you",
    f"<@{BOT}>\ngood bot",
    # a message opening with its mention is said to it
    f"<@{BOT}> can you post the lineup? ty",
    f"<@{BOT}> what's the score? thanks!",
]

INSULTED = [
    "fuck you vezina",
    "fuck off vezina",
    "fuck of vezina",  # the owner's spelling
    "fuckoff vezina",
    "f u vezina",
    "fuck yourself vezina",
    "go fuck yourself vezina",
    "god i hate vezina",
    "i hate you vezina",
    "everyone hates vezina",
    "vezina sucks",
    "vezina you suck",
    "you suck vezina",
    "shut up vezina",
    "vezina shut up",
    "Vezina, shut up",
    "Vezina pls shut up",
    "stfu vezina",
    "shut the fuck up vezina",
    "bad bot vezina",
    "vezina bad bot",
    "stupid bot, vezina",
    "fuck vezina",
    "honestly fuck vezina",
    "screw you vezina",
    "vezina is useless",
    "vezina is the worst",
    "you're useless vezina",
    "go away vezina",
    "piss off vezina",
    "fuuuuck you vezina",
    "f u c k off vezina",
    "fk off vezina",
    "ugh fuck off vezina",
    "who asked vezina",
    f"<@{BOT}> fuck off",
    f"fuck off <@{BOT}>",
    "Vezina! Shut up!",
    # an insult beats praise
    "thanks for nothing vezina",
    "thank you for nothing, Vezina",
    "thanks Vezina, for nothing",
    "no thanks to vezina",
    "thanks vezina, fuck you",
    "thanks vezina. fuck off vezina.",
]

# A hockey server talks about the Vezina Trophy all season.
TROPHY_TALK = [
    "Hellebuyck is winning the Vezina again",
    "Shesterkin won the Vezina in 2022",
    "Hellebuyck's Vezina was well deserved",
    "Hellebuyck\u2019s Vezina was well deserved",  # a phone's apostrophe
    "Price's Vezina season was insane",
    "Vezina voting is a joke this year",
    "the Vezina voters got it wrong",
    "the Vezina race is wide open",
    "VEZINA RACE IS OVER",
    "Vezina winner Connor Hellebuyck",
    "Sorokin is a Vezina finalist",
    "the Vezina finalists are out",
    "he's the Vezina favourite",
    "Vezina favorite right now is Hellebuyck",
    "Vezina-calibre goaltending tonight",
    "that was a Vezina caliber performance",
    "Vezina-worthy season from Sorokin",
    "he deserves the Vezina",
    "Oettinger deserves a Vezina",
    "he got robbed of the Vezina",
    "the Vezina goes to Hellebuyck",
    "Vezina to Hellebuyck, thank you",
    "Vezina Trophy goes to Hellebuyck, thank you very much",
    "thanks to Hellebuyck we might see another Vezina",
    "thank you Vezina voters for nothing",
    "thanks Vezina voters",
    "thank u vezina voters",
    "ty vezina committee",
    "Thanks, Vezina voters",
    "thank you, next Vezina winner",
    "love the Vezina race this year",
    "I love Vezina season",
    "I love the Vezina",
    "we love Vezina finalists",
    "love you Vezina finalist Sorokin",
    "love u vezina winner",
    "I'd love Vezina for Sorokin",
    "i hate the Vezina",
    "I hate Vezina voting",
    "god i hate Vezina voters",
    "i hate the vezina race",
    "fuck the Vezina voters",
    "fuck the vezina",
    "fuck Vezina voting honestly",
    "fuck you, Vezina voters",
    "fuck off, Vezina voters",
    "screw the vezina voters",
    "shut up about the Vezina",
    "stop talking about the Vezina, thanks",
    "god I hate Vezina discourse",
    "I hate Vezina debates",
    "i hate vezina going to Helly every year",
    "fuck Vezina snubs",
    "Love Vezina for Thompson",
    "Vezina sucks as an award",
    "the Vezina sucks this year",
    "the vezina is useless",
    "the vezina is a joke",
    "vezina is a joke of an award",
    "good job Vezina finalists",
    "good job, Vezina-level save",
    "well done Vezina candidate",
    "that save was Vezina level, thank you",
    "Vezina type season, love you Helly",
    "love you Helly, Vezina incoming",
    "thank you Hellebuyck, Vezina bound",
    "thanks Helly, Vezina lock",
    "good job Swayman, Vezina incoming",
    "nice work Igor, Vezina mode",
    "Shesterkin two-time Vezina winner",
    "Hasek won six Vezinas",
    "thanks for the six Vezinas, Dom",
    "two Vezinas and a Hart",
    "the Hart and Vezina are both his",
    "Hart, Vezina, Norris: who wins?",
    "Vezina and Hart double for Price in 2015",
    "Georges Vezina was the first great goalie",
    "thank you Georges Vezina",
    "the trophy is named after Georges Vézina",
    "Vézina trophy talk",
    "Vezina odds have Hellebuyck at -300",
    "Vezina talk is heating up",
    "the Vezina conversation needs to include Swayman",
    "he's in the Vezina conversation, thanks to his .925",
    "Vezina thanks to his defence",
    "a Vezina? thanks to that defence, sure",
    "he won the Vezina thanks to the Jets defense",
    "Vezina buzz for Thompson",
    "Vezina nod for Vasilevskiy",
    "his 3rd Vezina",
    "the 2024 Vezina winner",
    "2x Vezina winner",
    "back to back Vezina",
    "reigning Vezina champ",
    "former Vezina winner Bobrovsky",
    "my Vezina pick is Sorokin",
    "Vezina predictions anyone?",
    "Vezina ceremony is tonight",
    "Vezina committee is a joke",
    "voters, thank you for the Vezina",
    "NHL Awards: Vezina to Hellebuyck, thanks",
    "Vezina goalie for sure",
    "he's a Vezina goaltender",
    "Vezina form lately",
    "Vezina pace this season",
    "Vezina numbers though",
    "Vezina stats this year",
    "Vezina-esque performance",
    "that's a Vezina-like save",
    "my vote for the Vezina is Helly",
    "thanks, but the Vezina goes to Shesterkin",
    "who wins the Vezina? thanks in advance",
    "is Vezina the hardest award to win? thanks",
    "Hart? McDavid. Vezina? Helly. Thanks!",  # a message about awards, an echo question
    "the Vezina, thank god Helly won it",
    # "your", "our", "my": the trophy
    "Thank you Helly, you deserve your Vezina",
    "congrats on your Vezina, thank you for everything",
    # the name in another clause than the phrase: it isn't said to
    "Shut up, Vezina is Helly's",
    "Hellebuyck for Vezina, thank you",
    "Swayman for Vezina, love you Sway",
    "Shesterkin for Vezina, fuck off",
    "Vezina for Helly, thanks!",
    "Helly Vezina, thank you",
    "thanks Helly and Vezina",
    # thanks aimed at someone, the name cheered after it
    "Thank you Helly, Vezina!",
    "Love you Helly, VEZINA!!!",
    "Saros vezina season",
    "v e z i n a voting is rigged",
    "https://www.nhl.com/news/vezina-trophy-finalists-thanks",
]

# Thanks and insults aimed at someone else, the bot only talked about, quotes.
NOT_AIMED = [
    "thanks bob",
    "thank you so much for the tickets!",
    "thanks @everyone for coming",
    f"thanks <@{OTHER}>",
    f"ty <@{OTHER}>",
    f"<@{OTHER}> thanks",
    "thanks Helly",
    "thank you Connor",
    "love you Connor",
    "fuck you Bettman",
    "fuck off Bettman",
    "god i hate the leafs",
    "the leafs suck",
    "shut up bob",
    "good job boys",
    "thanks for nothing bob",
    # a bare phrase alone, in no reply, is aimed at no one in particular
    "good bot",
    "thanks",
    "fuck off",
    "fuck you",
    # the thanks and the name in different sentences, or clauses
    "thanks! vezina is down again",
    "Thanks. Vezina, post the lineup",
    "Thank you! Vezina is broken though",
    f"<@{OTHER}> thanks, vezina is wrong though",
    f"thanks <@{OTHER}>, vezina is wrong though",
    "ty, vezina is down again",
    "fuck you, vezina is right",
    "thanks, vezina crashed again",
    "shut up about vezina, thanks",
    "stop talking about vezina, thanks",
    "thanks, I'll ask Vezina",
    "fuck off, go ask vezina",
    "Thanks Helly, and Vezina too",
    "Fuck, Vezina!",
    # the name as the subject of a verb: talked about
    "ty vezina is down again",
    "thanks vezina posted the wrong score",
    f"<@{BOT}> is down again? thanks",
    f"Thank you! <@{BOT}> is down",
    # an echo question isn't calling it
    "Vezina? Shut up lol",
    "Vezina? Fuck off",
    "Vezina? Who asked",
    "vezina? thanks but no",
    f"<@{BOT}>? thanks",
    # talked about, not to
    "vezina is down",
    "where is vezina",
    "is vezina dead?",
    "vezina posted the score",
    "Vezina's update was late",
    "thanks vezina's dev",
    "shut up about vezina",
    "stop talking to vezina",
    "fuck off, I'm talking to vezina",
    "holy fuck vezina is fast",
    "thank fuck vezina is back",
    "what the fuck vezina",
    "i don't hate vezina",
    "i dont love vezina",
    "I'd love Vezina to post the lineup",
    "thanks for letting me use vezina",
    # quoting someone else, code
    "> thanks vezina\nlol who says that",
    "> fuck you vezina\nrude",
    ">>> thanks vezina\nfuck you vezina",
    "`thanks vezina` should get a heart",
    "```\nthanks vezina\n```",
    'imagine typing "fuck you vezina" to a bot',
    "he said \u201cthanks vezina\u201d lol",
    "https://example.com/thanks-vezina",
    "",
]


@pytest.mark.parametrize("text", PRAISED)
def test_praise_aimed_at_vezina(detector, text):
    assert classify(detector, text) == PRAISE


@pytest.mark.parametrize("text", INSULTED)
def test_insults_aimed_at_vezina_and_an_insult_beats_praise(detector, text):
    assert classify(detector, text) == INSULT


@pytest.mark.parametrize("text", TROPHY_TALK)
def test_vezina_trophy_talk_is_never_aimed_at_the_bot(detector, text):
    assert classify(detector, text) is None


@pytest.mark.parametrize("text", NOT_AIMED)
def test_thanks_aimed_elsewhere_talk_about_the_bot_and_quotes_match_nothing(detector, text):
    assert classify(detector, text) is None


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("thanks", PRAISE),
        ("thank you!", PRAISE),
        ("ty", PRAISE),
        ("TY!!", PRAISE),
        ("good bot", PRAISE),
        ("ok thanks", PRAISE),
        ("thanks man", PRAISE),
        ("lol thanks", PRAISE),
        ("thank you so much!", PRAISE),
        ("thanks 🙏", PRAISE),
        ("love you", PRAISE),
        ("you rock", PRAISE),
        ("thanks! go jets", PRAISE),
        ("what's the score? thanks", PRAISE),
        ("ok, thanks!", PRAISE),
        ("thankyou", PRAISE),
        # a small word that is part of the phrase
        ("well done", PRAISE),
        ("love ya", PRAISE),
        ("thank ya", PRAISE),
        ("appreciate ya", PRAISE),
        ("i hate ya", INSULT),
        ("fuck off", INSULT),
        ("fuck you", INSULT),
        ("just fuck off", INSULT),
        ("bad bot", INSULT),
        ("shut up", INSULT),
        ("stfu", INSULT),
        ("you suck", INSULT),
        ("i hate you", INSULT),
        ("thanks for nothing", INSULT),
        ("fuck of", INSULT),
        ("go fuck yourself", INSULT),
    ],
)
def test_a_bare_phrase_is_enough_in_a_reply_to_the_bot(detector, text, kind):
    assert classify(detector, text, replied=True) == kind
    assert classify(detector, text) is None


@pytest.mark.parametrize(
    "text",
    [
        "thanks bob",
        "thanks, bob",
        f"thanks <@{OTHER}>",
        f"<@{OTHER}> thanks",
        "thanks for the update bob",
        "`thanks`",
        "nice",
        "lol",
        "what a goal",
        "good game",
        "this team sucks",
        "the leafs suck",
        "sucks",
        "fuck this",
        "fuck",
        "i hate this",
        "love this",
        "no",
        "who wins the vezina",
    ],
)
def test_a_reply_to_the_bot_needs_a_whole_bare_phrase(detector, text):
    assert classify(detector, text, replied=True) is None


def test_aliases_and_the_nickname_name_the_bot(detector):
    assert classify(detector, "thanks vez", "vez") == PRAISE
    assert classify(detector, "thanks vez") is None  # not one of its names
    assert classify(detector, "thanks zamboni", "Zamboni") == PRAISE
    assert classify(detector, "thanks the zamboni", "Zamboni") is None  # trophy rules too
    assert classify(detector, "the vez is down", "vez") is None
    # a nickname of several words, with symbols
    assert classify(detector, "fuck off vezina bot", "Vezina Bot") == INSULT
    assert classify(detector, "thanks Vezina (dev)", "🏒 Vezina (dev)") == PRAISE


def test_names_too_short_to_tell_from_words_are_ignored(detector):
    assert classify(detector, "thanks ty", "ty") is None  # "ty" is thanks, not a name
    assert classify(detector, "thanks 🏒", "🏒") is None
    assert bot_names(("ty", "🏒", "V", "vezina")) == bot_names(())


def test_bare_and_named_lines_and_regexes_of_a_list():
    detector = PraiseDetector(praise=["woohoo", "vezina is cool", r"re:\bgg+ vezina\b"])
    # a bare line: next to the name, or a whole sentence in a reply
    assert detector.classify("woohoo vezina") == PRAISE
    assert detector.classify("vezina, woohoo!") == PRAISE
    assert detector.classify("woohoo, everyone, vezina is down") is None
    # leading to the name: nothing or a complement after it, not someone else
    assert detector.classify("woohoo for the stats, vezina") == PRAISE
    assert detector.classify("woohoo bob, vezina") is None
    assert detector.classify("woohoo") is None
    assert detector.classify("woohoo!", replied=True) == PRAISE
    assert detector.classify("woohoo bob", replied=True) is None
    # a line with vezina: anywhere in a sentence
    assert detector.classify("honestly vezina is cool tbh") == PRAISE
    # a regex: as written, over sentences naming the bot
    assert detector.classify("ggg vezina") == PRAISE
    assert detector.classify("gg", replied=True) is None


def test_missing_lists_match_nothing(tmp_path, caplog):
    detector = PraiseDetector.load(tmp_path)
    assert detector.classify("thanks vezina") is None
    assert detector.classify("fuck you vezina") is None
    assert f"{tmp_path / PRAISE_FILE} is missing" in caplog.text
    assert f"{tmp_path / INSULTS_FILE} is missing" in caplog.text


@pytest.mark.parametrize("name", [PRAISE_FILE, INSULTS_FILE])
def test_the_shipped_lists_are_usable(name):
    terms = load_wordlist(DATA_DIR / name)
    assert len(terms) > 20
    for term in terms:
        if term.startswith(REGEX_PREFIX):
            assert "vezina" in term and regex_problem(term[len(REGEX_PREFIX) :]) is None, term
        else:
            assert normalize(term), term
