from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from tests.fakes import fake_interaction
from vezina.cogs import fix_roles as cog_mod
from vezina.config import Config
from vezina.roles.selector import get_user_team


class Role:
    def __init__(self, rid, name, color=0, assignable=True, position=1):
        self.id, self.name, self.position = rid, name, position
        self.colour = SimpleNamespace(value=color)
        self._assignable = assignable
        self.delete = AsyncMock()

    def is_default(self):
        return self.name == "@everyone"

    def is_assignable(self):
        return self._assignable

    def __repr__(self):
        return f"@{self.name}"


class Top:
    """A caller's top role: outranks roles below `position`."""

    def __init__(self, position):
        self.position = position

    def __gt__(self, other):
        return self.position > other.position


def moderator(position=10, member_id=5):
    return SimpleNamespace(id=member_id, top_role=Top(position))


def make_guild():
    everyone = Role(0, "@everyone", position=0)
    wpg = Role(100, "Winnipeg Jets", 0x041E42)
    jets = Role(10, "Jets")
    news = Role(20, "Jets News")
    fantasy = Role(30, "fantasy", 0x99AAB5)
    roles = [everyone, wpg, jets, news, fantasy]
    guild = SimpleNamespace(roles=roles, chunked=True, default_role=everyone, owner_id=1000)

    def member(uid, *held):
        m = SimpleNamespace(id=uid, bot=False, roles=[everyone, *held], guild=guild)
        m.add_roles = AsyncMock(side_effect=lambda *rs, **kw: m.roles.extend(rs))
        m.remove_roles = AsyncMock(side_effect=lambda *rs, **kw: [m.roles.remove(r) for r in rs])

        async def edit(roles, reason=None):
            m.roles = [everyone, *roles]

        m.edit = AsyncMock(side_effect=edit)
        return m

    guild.members = [member(1, jets, news), member(2, fantasy)]
    guild.get_member = lambda uid: next((m for m in guild.members if m.id == uid), None)
    guild.get_role = lambda rid: next((r for r in roles if r.id == rid), None)
    guild.fetch_member = AsyncMock(side_effect=guild.get_member)
    return guild, SimpleNamespace(wpg=wpg, jets=jets, news=news, fantasy=fantasy)


async def test_preview_changes_nothing(db):
    guild, r = make_guild()
    bot = SimpleNamespace(config=Config(), db=db)
    interaction = fake_interaction(guild=guild, user=moderator())
    cog = cog_mod.FixRoles(cast(Any, bot))
    await cast(Any, cog.fix_roles.callback)(cog, interaction)
    text = interaction.sent[-1][0]
    assert "@Jets → @Winnipeg Jets" in text and "@Jets News" in text and "confirm:True" in text
    r.jets.delete.assert_not_awaited()
    assert r.jets in guild.members[0].roles


async def test_confirm_moves_members_and_deletes_roles(db):
    guild, r = make_guild()
    bot = SimpleNamespace(config=Config(), db=db, get_cog=lambda name: None)
    cog = cog_mod.FixRoles(cast(Any, bot))
    interaction = fake_interaction(guild=guild, user=moderator())
    await cast(Any, cog.fix_roles.callback)(cog, interaction, confirm=True)
    assert "1 member(s) updated, 2 role(s) deleted" in interaction.sent[-1][0]
    first = guild.members[0]
    assert r.wpg in first.roles and r.jets not in first.roles
    assert await get_user_team(db, 1) == "WPG"
    r.jets.delete.assert_awaited_once()
    r.news.delete.assert_awaited_once()
    r.fantasy.delete.assert_not_awaited()


async def test_roles_at_or_above_the_caller_are_left_alone(db):
    """The bot deletes and moves roles for the moderator: not ones they don't
    outrank themselves (the server owner outranks every role)."""
    guild, r = make_guild()
    r.news.position = 10  # level with the caller's top role
    bot = SimpleNamespace(config=Config(), db=db, get_cog=lambda name: None)
    cog = cog_mod.FixRoles(cast(Any, bot))
    interaction = fake_interaction(guild=guild, user=moderator(10))
    await cast(Any, cog.fix_roles.callback)(cog, interaction, confirm=True)
    assert "1 member(s) updated, 1 role(s) deleted" in interaction.sent[-1][0]
    r.news.delete.assert_not_awaited()
    r.jets.delete.assert_awaited_once()
    interaction = fake_interaction(guild=guild, user=moderator(10, member_id=1000))
    await cast(Any, cog.fix_roles.callback)(cog, interaction, confirm=True)
    r.news.delete.assert_awaited_once()


async def test_configured_moderator_roles_are_never_touched(db):
    """vezina-9nf.70: every moderator role is matched by ID, so a second one
    with a legacy-looking name (only the main one's name is in the layout)
    keeps its members and isn't deleted."""
    from vezina.config import RolesConfig

    guild, r = make_guild()
    config = Config(roles=RolesConfig(moderator_id=99, moderator_ids=(r.jets.id, r.news.id)))
    bot = SimpleNamespace(config=config, db=db, get_cog=lambda name: None)
    cog = cog_mod.FixRoles(cast(Any, bot))
    interaction = fake_interaction(guild=guild, user=moderator())
    await cast(Any, cog.fix_roles.callback)(cog, interaction, confirm=True)
    assert "Nothing to do." in interaction.sent[-1][0]
    r.jets.delete.assert_not_awaited()
    r.news.delete.assert_not_awaited()
    assert r.jets in guild.members[0].roles
