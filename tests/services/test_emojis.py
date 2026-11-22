from dataclasses import dataclass, field
from pathlib import Path

import pytest

from vezina.nhl.teams import TEAMS, team
from vezina.services import emojis
from vezina.services.emojis import (
    EmojiSlotsError,
    ensure_team_emojis,
    missing_emojis,
    team_emoji,
    team_from_emoji,
)

LOGO_DIR = Path(__file__).resolve().parents[2] / "data" / "logos"


@dataclass
class FakeEmoji:
    name: str | None
    id: int = 1
    animated: bool = False

    def __str__(self) -> str:
        return f"<:{self.name}:{self.id}>"


@dataclass
class FakeGuild:
    emojis: list[FakeEmoji] = field(default_factory=list)
    emoji_limit: int = 50
    created: list[str] = field(default_factory=list)

    async def create_custom_emoji(self, *, name: str, image: bytes, reason: str | None = None):
        assert image.startswith(b"\x89PNG")
        self.created.append(name)
        emoji = FakeEmoji(name, id=len(self.emojis) + 100)
        self.emojis.append(emoji)
        return emoji


def test_missing_emojis():
    tor, bos = team("TOR"), team("BOS")
    assert missing_emojis({"nhl_tor", "other"}, [tor, bos]) == [bos]
    assert len(missing_emojis(set())) == 32


async def test_ensure_uploads_only_missing():
    guild = FakeGuild(emojis=[FakeEmoji("nhl_tor"), FakeEmoji("nhl_bos")])
    assert await ensure_team_emojis(guild, LOGO_DIR) == 30
    assert "nhl_tor" not in guild.created and "nhl_edm" in guild.created
    assert await ensure_team_emojis(guild, LOGO_DIR) == 0


async def test_ensure_slot_guard():
    # 50 slots, 20 static used + animated ones that don't count -> 30 free, 32 needed
    used = [FakeEmoji(f"x{i}") for i in range(20)] + [FakeEmoji("anim", animated=True)]
    guild = FakeGuild(emojis=used)
    with pytest.raises(EmojiSlotsError, match="need 32"):
        await ensure_team_emojis(guild, LOGO_DIR)
    assert guild.created == []


def test_team_emoji_found_and_fallback():
    guild = FakeGuild(emojis=[FakeEmoji("nhl_tor", id=123)])
    assert team_emoji(guild, "tor") == "<:nhl_tor:123>"
    assert team_emoji(guild.emojis, "TOR") == "<:nhl_tor:123>"
    assert team_emoji(guild, "BOS") == "BOS"
    assert team_emoji([], "XYZ") == "XYZ"


def test_team_from_emoji():
    assert team_from_emoji(FakeEmoji("nhl_tor")) == team("TOR")
    assert team_from_emoji("nhl_vgk") == team("VGK")
    assert team_from_emoji(FakeEmoji("nhl_xyz")) is None
    assert team_from_emoji(FakeEmoji("tor")) is None
    assert team_from_emoji("🏒") is None
    assert team_from_emoji(FakeEmoji(None)) is None


@pytest.mark.parametrize("t", TEAMS, ids=lambda t: t.abbrev)
def test_logo_png_exists_and_fits(t):
    path = LOGO_DIR / f"{t.abbrev}.png"
    data = path.read_bytes()
    assert data.startswith(b"\x89PNG")
    assert len(data) < 256 * 1024


def test_siren_lookup_and_fallback():
    from types import SimpleNamespace

    class E:
        name, animated = "siren", True

        def __str__(self):
            return "<a:siren:9>"

    assert emojis.siren(SimpleNamespace(emojis=[E()])) == "<a:siren:9>"
    assert emojis.siren(SimpleNamespace(emojis=[])) == "🚨"
    assert emojis.siren(None) == "🚨"


async def test_ensure_siren_skips_existing_and_full():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    anim = SimpleNamespace(name="x", animated=True)
    full = SimpleNamespace(emojis=[anim] * 50, emoji_limit=50, create_custom_emoji=AsyncMock())
    assert await emojis.ensure_siren(full) is False
    have = SimpleNamespace(
        emojis=[SimpleNamespace(name="siren", animated=True)],
        emoji_limit=50,
        create_custom_emoji=AsyncMock(),
    )
    assert await emojis.ensure_siren(have) is False
    have.create_custom_emoji.assert_not_awaited()
