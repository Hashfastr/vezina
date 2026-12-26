from types import SimpleNamespace

import discord

from vezina.config import RolesConfig
from vezina.roles.role_select import (
    INTRO,
    MAX_REACTIONS,
    OptInRole,
    description,
    entry_for,
    opt_in_roles,
    reaction_repairs,
)

ROLES = RolesConfig()
ENTRIES = opt_in_roles(ROLES)
SWEAR = ENTRIES[0]


def test_the_swear_jar_is_picked_with_face_with_symbols_over_mouth():
    assert (
        OptInRole("🤬", ROLES.swear_jar, "see {#swear-jar}, the live feed of who swore"),
    ) == ENTRIES


def test_the_table_fits_one_message():
    assert len(ENTRIES) <= MAX_REACTIONS
    assert len({e.emoji for e in ENTRIES}) == len(ENTRIES)
    assert len({e.role for e in ENTRIES}) == len(ENTRIES)


def test_the_table_follows_the_configured_role_name():
    (entry,) = opt_in_roles(RolesConfig(swear_jar="Potty Mouths"))
    assert entry.role == "Potty Mouths"


def test_description_lists_each_role_after_the_intro():
    two = (*ENTRIES, OptInRole("🎮", "Gamers", "game night pings"))
    assert description(two) == (
        f"{INTRO}\n\n"
        "🤬 **Swear Jar**: see {#swear-jar}, the live feed of who swore\n"
        "🎮 **Gamers**: game night pings"
    )


def test_entry_for_compares_unicode_emoji_by_string():
    assert entry_for(ENTRIES, "🤬") == SWEAR
    assert entry_for(ENTRIES, discord.PartialEmoji(name="🤬")) == SWEAR
    assert entry_for(ENTRIES, "😀") is None


def test_a_custom_emoji_named_like_a_table_emoji_is_not_one():
    assert entry_for(ENTRIES, discord.PartialEmoji(name="🤬", id=123)) is None


def test_reaction_repairs_add_missing_and_clear_others():
    custom = discord.PartialEmoji(name="nhl_tor", id=5)
    assert reaction_repairs(ENTRIES, []) == (["🤬"], [])
    assert reaction_repairs(ENTRIES, ["🤬"]) == ([], [])
    assert reaction_repairs(ENTRIES, ["🏒", "🤬", custom]) == ([], ["🏒", custom])
    # a generator is read once
    reactions = [SimpleNamespace(emoji="🏒")]
    assert reaction_repairs(iter(ENTRIES), (r.emoji for r in reactions)) == (["🤬"], ["🏒"])
