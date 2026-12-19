from vezina import names
from vezina.config import Config
from vezina.cutover.plan import Adopt, Chan, Rename, describe, plan
from vezina.layout.spec import build_spec

SPEC = build_spec(Config())


def run(channels, categories=(), mapping=None):
    return plan(channels, categories, SPEC, mapping or {})


def test_fresh_server_leaves_everything_unmapped_in_place():
    chans = [
        Chan(1, "chat", "text", "Text Channels"),
        Chan(2, "general", "text", "Text Channels"),
        Chan(3, "Lounge", "voice", "Voice Channels"),
        Chan(4, "loose", "text", None),
        Chan(5, "rules", "text", None),
    ]
    p = run(chans, ["Text Channels", "Voice Channels"])
    assert p.adopt == ()
    # spec names: renamed out of /setup's way, nothing else touched
    assert p.renamed == (Rename(2, "general", "old-general"), Rename(5, "rules", "old-rules"))
    assert p.left_alone == 3
    assert p.empty_categories == ()  # nothing leaves them


def test_mapped_channel_is_adopted_and_displaces_the_holder():
    chans = [
        Chan(1, "chat", "text", "Old"),
        Chan(2, "general", "text", names.HOCKEY),  # made by an earlier /setup
        Chan(3, "memes", "text", names.HOCKEY),
    ]
    p = run(chans, ["Old", names.HOCKEY], {1: "general"})
    assert p.adopt == (Adopt(1, "chat", "general", parked=False),)
    assert p.renamed == (Rename(2, "general", "old-general"),)
    assert p.left_alone == 1
    assert p.empty_categories == ("Old",)


def test_same_name_mapping_and_parked_channels():
    chans = [
        Chan(1, "general", "text", "Old"),
        Chan(2, "old-rules", "text", names.LEGACY),
        Chan(3, "edm-at-car", "text", names.ARCHIVE),
    ]
    p = run(chans, ["Old", names.LEGACY, names.ARCHIVE], {1: "general", 2: "rules"})
    assert p.adopt == (Adopt(1, "general", "general", False), Adopt(2, "old-rules", "rules", True))
    assert p.renamed == ()
    assert p.empty_categories == ("Old",)  # Legacy and Archive are never deleted


def test_bad_mappings_are_problems_and_not_adopted():
    chans = [Chan(1, "chat", "text", None), Chan(2, "vc", "voice", None)]
    p = run(chans, [], {1: "nope", 2: "general", 9: "food"})
    assert p.adopt == ()
    assert len(p.problems) == 3
    assert any("gone" in x for x in p.problems)
    assert any("voice channel can't become a text" in x for x in p.problems)
    assert p.renamed == () and p.left_alone == 2


def test_category_with_a_failed_or_kept_channel_is_not_empty():
    chans = [Chan(1, "x", "text", names.HOCKEY)]
    assert run(chans, [names.HOCKEY]).empty_categories == ()


def test_describe_is_short():
    chans = [Chan(1, "chat", "text", "Old"), Chan(2, "general", "text", "Old")]
    lines = describe(run(chans, ["Old"], {1: "general"}))
    assert lines[0] == "**Cutover plan**"
    assert "• #chat → #general" in lines
    assert any("#general→#old-general" in line for line in lines)
    assert not any("Delete empty categories" in line for line in lines)  # #old-general stays
    assert not any("Legacy" in line or "Hide" in line for line in lines)
    loose = describe(run([Chan(1, "lounge", "text", None)]))
    assert "Left as they are (yours to manage): 1" in loose
    many = describe(run([Chan(i, "general", "text", None) for i in range(500)]), limit=100)
    assert all(len(line) <= 140 for line in many)
