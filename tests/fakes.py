"""Shared duck-typed Discord fakes for the test suite.

Two families, pick by what the code under test needs:

- ``fake_role`` / ``fake_member`` / ``fake_channel`` / ``fake_category`` /
  ``fake_guild``: ``MagicMock(spec=discord.X)`` objects, for code that
  ``isinstance``-checks or reaches for arbitrary discord attributes.
- ``role`` / ``member`` / ``FakeTarget`` / ``FakeChannel``: small plain objects,
  for code that only reads a few attributes and where tests inspect state.

``fake_interaction`` builds an interaction whose response may be answered once
(as on Discord) and whose followups need that answer first.
"""

import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord

LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
EVERYONE = "@everyone"


def not_found(text: str = "gone") -> discord.NotFound:
    return discord.NotFound(MagicMock(status=404), text)


def forbidden(text: str = "Missing Permissions") -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403), text)


def http_error(status: int = 500, text: str = "boom") -> discord.HTTPException:
    return discord.HTTPException(MagicMock(status=status), text)


def frozen_datetime(at: datetime) -> type[datetime]:
    """A datetime class whose now() is `at` (in `tz`, when given): monkeypatched
    over a module's `datetime`, it holds that module's clock."""

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # pyright: ignore[reportIncompatibleMethodOverride]
            return at if tz is None else at.astimezone(tz)

    return FrozenDatetime


# --- Interactions -------------------------------------------------------------


class FakeResponse:
    """``interaction.response``: answered at most once, by a message, an edit,
    a modal or a defer. Each method is an AsyncMock (``await_args`` and
    ``assert_awaited_*`` work) that raises on a second answer. Messages are
    recorded in ``sent`` as ``(content, kwargs)``, shared with the followups.
    ``type`` is what answered it, as discord.py records it (a defer is a slash
    command's); None until then, and for one built ``done``."""

    def __init__(self, sent: list | None = None, *, done: bool = False) -> None:
        self.sent: list = [] if sent is None else sent
        self.done = done
        self.type: discord.InteractionResponseType | None = None
        self.deferred: list[dict[str, Any]] = []
        self.send_message = AsyncMock(side_effect=self._send_message)
        self.edit_message = AsyncMock(side_effect=self._edit_message)
        self.send_modal = AsyncMock(side_effect=self._send_modal)
        self.defer = AsyncMock(side_effect=self._defer)

    def is_done(self) -> bool:
        return self.done

    def reset(self) -> None:
        """Unanswered again, as on a fresh interaction (mocks keep their history)."""
        self.done = False
        self.type = None
        self.deferred.clear()

    def _answer(self, kind: discord.InteractionResponseType) -> None:
        assert not self.done, "interaction answered twice"
        self.done = True
        self.type = kind

    async def _send_message(self, content=None, **kwargs) -> None:
        self._answer(discord.InteractionResponseType.channel_message)
        self.sent.append((content, kwargs))

    async def _edit_message(self, **kwargs) -> None:
        self._answer(discord.InteractionResponseType.message_update)

    async def _send_modal(self, modal) -> None:
        self._answer(discord.InteractionResponseType.modal)

    async def _defer(self, **kwargs) -> None:
        self._answer(discord.InteractionResponseType.deferred_channel_message)
        self.deferred.append(kwargs)


class FakeFollowup:
    """``interaction.followup``: only usable once the response is answered."""

    def __init__(self, response: FakeResponse, sent: list) -> None:
        self._response, self._sent = response, sent
        self.send = AsyncMock(side_effect=self._send)

    async def _send(self, content=None, **kwargs) -> None:
        assert self._response.done, "followup before the response"
        self._sent.append((content, kwargs))


def fake_interaction(*, done: bool = False, **attrs: Any) -> Any:
    """A duck-typed ``discord.Interaction`` with ``attrs`` (user, guild, client,
    channel, message...). ``sent`` lists every response message and followup."""
    sent: list = []
    response = FakeResponse(sent, done=done)

    async def edit_original_response(**kwargs) -> None:
        assert response.done, "edit_original_response before the response"

    return SimpleNamespace(
        sent=sent,
        response=response,
        followup=FakeFollowup(response, sent),
        edit_original_response=AsyncMock(side_effect=edit_original_response),
        **attrs,
    )


# --- Plain stand-ins -----------------------------------------------------------


@dataclass(unsafe_hash=True)
class FakeRole:
    """Equal (and hashed) by name and id."""

    name: str
    id: int = 0
    members: list = field(default_factory=list, compare=False)

    @property
    def mention(self) -> str:
        return f"<@&{self.id}>"


def role(name: str, role_id: int | None = None) -> FakeRole:
    """A role; its id defaults to a stable hash of its name."""
    return FakeRole(name, zlib.crc32(name.encode()) if role_id is None else role_id)


def member(
    uid: int, *roles: str | FakeRole, bot: bool = False, manage_guild: bool = False, **attrs: Any
) -> Any:
    """A member holding ``roles`` (names or roles); add/remove_roles change them."""
    m = SimpleNamespace(
        id=uid,
        bot=bot,
        roles=[role(r) if isinstance(r, str) else r for r in roles],
        mention=f"<@{uid}>",
        display_name=f"user{uid}",
        display_avatar=SimpleNamespace(url=f"https://avatar/{uid}"),
        guild_permissions=SimpleNamespace(manage_guild=manage_guild),
        created_at=LONG_AGO,
        joined_at=LONG_AGO,
    )
    m.add_roles = AsyncMock(side_effect=lambda *rs, **kw: m.roles.extend(rs))
    m.remove_roles = AsyncMock(side_effect=lambda *rs, **kw: [m.roles.remove(r) for r in rs])
    m.edit = AsyncMock()
    vars(m).update(attrs)
    return m


class FakeTarget:
    """A category or channel storing permission overwrites by target id.
    Plain sends are recorded in ``sent`` as ``(content, allowed_mentions)``."""

    def __init__(self, name: str, channels=(), category=None, cid: int | None = None) -> None:
        self.id = id(self) if cid is None else cid
        self.name = name
        self.mention = f"#{name}"
        self.channels = list(channels)
        self.category = category
        self.overwrites: dict[int, discord.PermissionOverwrite] = {}
        self.sent: list = []
        self.purge = AsyncMock(return_value=[object(), object()])

    def overwrites_for(self, obj) -> discord.PermissionOverwrite:
        return self.overwrites.get(obj.id, discord.PermissionOverwrite())

    async def set_permissions(self, obj, overwrite, reason) -> None:
        if overwrite is None:
            self.overwrites.pop(obj.id, None)
        else:
            self.overwrites[obj.id] = overwrite

    async def send(self, content, allowed_mentions=None) -> None:
        self.sent.append((content, allowed_mentions))


class FakeMessage:
    """A sent message: reactions, edits and the uploaded file are kept."""

    def __init__(self, message_id: int, *, embed=None, view=None, file=None) -> None:
        self.id = message_id
        self.embeds = [embed] if embed else []
        self.view = view
        self.file = file
        self.file_bytes: bytes | None = file.fp.read() if file else None
        self.reactions: list = []
        self.add_reaction = AsyncMock(
            side_effect=lambda e: self.reactions.append(SimpleNamespace(emoji=e))
        )
        self.remove_reaction = AsyncMock()
        self.clear_reaction = AsyncMock()
        self.delete = AsyncMock()
        self.edit = AsyncMock(side_effect=self._edit)

    @property
    def embed(self):
        return self.embeds[0] if self.embeds else None

    async def _edit(self, **kwargs) -> None:
        if "embed" in kwargs:
            self.embeds = [kwargs["embed"]]
        if "view" in kwargs:
            self.view = kwargs["view"]


class FakeChannel:
    """A text channel keeping the messages it sent (``messages`` by id, ``sent``
    their contents, ``replies`` each send's (reference, mention_author)).
    Message ids count up from ``first_id``; with ``no_pings`` every send must
    pass ``AllowedMentions.none()``."""

    def __init__(
        self,
        name: str = "general",
        cid: int = 0,
        category=None,
        *,
        messages: Iterable[FakeMessage] = (),
        first_id: int = 5000,
        no_pings: bool = False,
    ) -> None:
        self.id, self.name, self.category = cid, name, category
        self.mention = f"#{name}"
        self.messages = {m.id: m for m in messages}
        self.sent: list = []
        self.replies: list = []
        self.guild: Any = None
        self.next_id = first_id
        self.no_pings = no_pings

    async def send(
        self,
        content=None,
        *,
        embed=None,
        view=None,
        file=None,
        allowed_mentions=None,
        reference=None,
        mention_author=None,
    ) -> FakeMessage:
        if self.no_pings:
            assert allowed_mentions is not None
            assert allowed_mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        msg = FakeMessage(self.next_id, embed=embed, view=view, file=file)
        self.next_id += 1
        self.messages[msg.id] = msg
        self.sent.append(content)
        self.replies.append((reference, mention_author))
        return msg

    async def fetch_message(self, message_id: int) -> FakeMessage:
        if message_id not in self.messages:
            raise not_found()
        return self.messages[message_id]

    def get_partial_message(self, message_id: int) -> FakeMessage:
        return self.messages.get(message_id) or FakeMessage(message_id)


# --- spec'd MagicMocks ---------------------------------------------------------


def fake_role(name: str, role_id: int = 0) -> MagicMock:
    r = MagicMock(spec=discord.Role)
    r.name, r.id, r.mention = name, role_id, f"<@&{role_id}>"
    r.managed = False
    return r


def fake_member(
    member_id: int = 42,
    *,
    guild=None,
    roles=(),
    bot: bool = False,
    perms: discord.Permissions | None = None,
    top: Any = 0,
    created_at: datetime = LONG_AGO,
) -> MagicMock:
    """A member whose add_roles / remove_roles / edit(roles=) change ``roles``.
    ``top`` stands in for ``top_role`` (only compared with ``>``)."""
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.mention = member_id, bot, f"<@{member_id}>"
    if guild is not None:
        m.guild = guild
        if isinstance(getattr(guild, "fetchable", None), dict):
            guild.fetchable[member_id] = m
    m.roles = list(roles)
    m.top_role = top
    m.guild_permissions = perms or discord.Permissions.none()
    m.created_at = created_at
    m.pending = False  # past the server's rules screening (a MagicMock would be truthy)
    m.timeout = AsyncMock()
    m.send = AsyncMock()
    m.add_roles = AsyncMock(side_effect=lambda *rs, **kw: m.roles.extend(rs))
    m.remove_roles = AsyncMock(side_effect=lambda *rs, **kw: [m.roles.remove(r) for r in rs])
    m.edit = AsyncMock(side_effect=lambda roles, **kw: m.roles.__setitem__(slice(None), roles))
    return m


def stale_cache(m: Any) -> Any:
    """`m` (a ``member`` or ``fake_member``) with discord.py's cache semantics:
    add_roles, remove_roles and edit(roles=) only send requests, changing what
    Discord holds (``m.discord_roles``), while the cached ``m.roles`` stays as
    it was until the gateway's member update (``m.member_update()``). The other
    fakes change ``roles`` at once, which hides races on a stale cache."""
    m.discord_roles = list(m.roles)

    def add(*roles: Any, **_kw: Any) -> None:
        m.discord_roles.extend(r for r in roles if r not in m.discord_roles)

    def remove(*roles: Any, **_kw: Any) -> None:
        m.discord_roles[:] = [r for r in m.discord_roles if r not in roles]

    def edit(**kw: Any) -> None:
        if "roles" in kw:
            m.discord_roles[:] = list(kw["roles"])

    def member_update() -> None:
        m.roles = list(m.discord_roles)

    m.add_roles = AsyncMock(side_effect=add)
    m.remove_roles = AsyncMock(side_effect=remove)
    m.edit = AsyncMock(side_effect=edit)
    m.member_update = member_update
    return m


def fake_channel(
    name: str = "general",
    category=None,
    cls: type[discord.abc.GuildChannel] = discord.TextChannel,
    *,
    channel_id: int = 0,
) -> MagicMock:
    ch = MagicMock(spec=cls)
    ch.id, ch.name, ch.category = channel_id, name, category
    ch.mention = f"<#{channel_id or name}>"
    ch.overwrites = {}
    ch.edit = AsyncMock()
    ch.send = AsyncMock()
    partial = MagicMock()
    partial.delete = AsyncMock()
    ch.get_partial_message = MagicMock(return_value=partial)
    return ch


def fake_category(name: str) -> MagicMock:
    cat = MagicMock(spec=discord.CategoryChannel)
    cat.name = name
    cat.overwrites = {}
    cat.edit = AsyncMock()
    cat.delete = AsyncMock()
    return cat


def fake_guild(
    *, name: str = "Hockey Hub", roles=(), categories=(), channels=(), members=()
) -> MagicMock:
    """A guild over the given objects; lookups read its lists, so appending to
    ``guild.members`` or ``guild.channels`` later is seen. Creating a role,
    category or channel returns a new fake (not added to the lists)."""
    guild = MagicMock(spec=discord.Guild)
    guild.name = name
    guild.default_role = fake_role(EVERYONE)
    guild.self_role = None
    guild.roles = [guild.default_role, *roles]
    guild.get_role = {r.id: r for r in roles if r.id}.get
    guild.categories = list(categories)
    guild.channels = [*categories, *channels]
    guild.text_channels = [c for c in channels if isinstance(c, discord.TextChannel)]
    guild.members = list(members)

    def channel_by_id(cid):
        return next((c for c in guild.channels if c.id == cid), None)

    guild.get_channel = MagicMock(side_effect=channel_by_id)
    guild.get_channel_or_thread = MagicMock(side_effect=channel_by_id)
    guild.get_member = MagicMock(
        side_effect=lambda uid: next((m for m in guild.members if m.id == uid), None)
    )
    guild.fetchable = {}  # fake_member(guild=guild) adds itself, in guild.members or not

    def fetch_member(uid):
        """What Discord holds: a stale_cache member's ``discord_roles``."""
        m = guild.get_member(uid) or guild.fetchable.get(uid)
        if m is None:
            raise discord.NotFound(MagicMock(status=404), "Unknown Member")
        return SimpleNamespace(id=uid, roles=list(getattr(m, "discord_roles", m.roles)))

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    guild.ban = AsyncMock()
    guild.create_role = AsyncMock(side_effect=lambda name, **kw: fake_role(name))
    guild.create_category = AsyncMock(side_effect=lambda name, **kw: fake_category(name))
    guild.create_text_channel = AsyncMock(
        side_effect=lambda name, category, **kw: fake_channel(name, category)
    )
    guild.create_voice_channel = AsyncMock(
        side_effect=lambda name, category, **kw: fake_channel(name, category, discord.VoiceChannel)
    )
    return guild


# --- Helpers -------------------------------------------------------------------


async def invoke(command: Any, cog, *args, **kwargs) -> None:
    """Run an app command's callback (the stubs bind Group subcommands without `self`)."""
    await command.callback(cog, *args, **kwargs)


async def invoke_checked(command: Any, cog, inter, *args, **kwargs) -> bool:
    """Run a command as Discord would: its checks first. True if the callback ran."""
    for check in command.checks:
        if not await check(inter):
            return False
    await command.callback(cog, inter, *args, **kwargs)
    return True


def role_names(m) -> set[str]:
    return {r.name for r in m.roles}
