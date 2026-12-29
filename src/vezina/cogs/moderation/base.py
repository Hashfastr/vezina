"""What the parts of the Moderation cog share: its name, the event it
dispatches, and the state and methods each part reaches on the others."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    import discord

    from vezina.bot import Vezina
    from vezina.moderation.actions import IncidentThrottle, MessageIndex, Response
    from vezina.moderation.detectors import Detector, MessageInfo, UserHistory, Verdict
    from vezina.moderation.fetch import AttachmentFetcher
    from vezina.moderation.linkbans import LinkBans
    from vezina.moderation.virustotal import LinkScanner, PostedLink

COG_NAME = "Moderation"
# Dispatched (on_clean_message) for each member message moderation leaves up:
# the detectors passed it, or it drew only LOW verdicts (a quiet report, nothing
# deleted); the latter with flagged=True. Features that act on messages (the
# link fixer) listen to it, not on_message, so nothing HIGH removes reaches them.
CLEAN_MESSAGE = "clean_message"


class ModerationBase:
    """The Moderation cog's state, set up by `Moderation.__init__`, for its parts
    (LinkChecks, Quarantines, NameChecks); for the type checker only, the
    methods one part calls on another (defined by Moderation or another part:
    real stubs here would sit in the method resolution order for nothing)."""

    bot: Vezina
    detectors: list[Detector]
    history: UserHistory
    throttle: IncidentThrottle
    index: MessageIndex
    fetcher: AttachmentFetcher
    link_scanner: LinkScanner[discord.Message] | None  # None: no VirusTotal API key
    first_posts: dict[str, datetime]  # flagged url -> the first clickable post of its burst

    if TYPE_CHECKING:

        def link_bans(self) -> LinkBans | None: ...

        def active_detectors(self) -> list[Detector]: ...

        def hide_tokens(self, text: str) -> str: ...

        def log_unchecked(
            self,
            message: discord.Message,
            info: MessageInfo | None,
            reason: str,
            level: int = ...,
        ) -> None: ...

        def plan(self, verdicts: Sequence[Verdict]) -> Response: ...

        def respond(self, user_id: int, verdicts: Sequence[Verdict]) -> Response: ...

        async def apply(
            self, message: discord.Message, verdicts: list[Verdict], response: Response
        ) -> None: ...

        async def time_out(self, member: discord.Member, response: Response) -> bool: ...

        async def post_report(
            self,
            message: discord.Message,
            verdicts: list[Verdict],
            response: Response,
            problems: list[str],
        ) -> int | None: ...

        async def send_report(
            self,
            guild: discord.Guild,
            author: Any,
            verdicts: list[Verdict],
            response: Response,
            *,
            jump_url: str,
            text: str,
            message_id: int | None,
            problems: list[str],
            title: str | None = None,
            name_action: str | None = None,
        ) -> int | None: ...

        async def dm_member(self, member: discord.User | discord.Member, text: str) -> None: ...

        async def delete_one(self, channel: Any, message_id: int, *, quiet: bool) -> bool: ...

        async def drop_link_checks(self, user_id: int) -> dict[str, list[PostedLink]]: ...

        async def delete_unchecked_posts(
            self,
            user_id: int,
            dropped: dict[str, list[PostedLink]],
            *,
            deleted: tuple[int, ...] = (),
        ) -> None: ...

        async def check_display_name(self, member: discord.Member) -> None: ...
