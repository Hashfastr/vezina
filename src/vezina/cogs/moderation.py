"""Moderation cog: run detectors on every message and act on the verdicts.

SECURITY: quarantine (mute until a moderator acts), delete, urgent @mention.
HIGH: mute (timeout) the author, delete the offending messages, and post a
report to #mod-reports that @mentions the moderator role. WARN: delete the
message, warn the member (DM, else a short self-deleting note in the channel)
and post a report with no mentions. LOW: post a report with no mentions; the
message stays up and still reaches the link fixer (`CLEAN_MESSAGE`, flagged).
Reports carry persistent buttons (DynamicItem, so they work after a restart)
letting a moderator unmute, keep muted, mute, dismiss or ban (the click is
answered at once, the report updated once the action is done). A timeout,
automatic or a button's, never cuts a longer one short (a quarantine's).
The audit log's reason for an automatic timeout names the detectors only:
their reasons quote the flagged words, which #mod-log would show as is.

Quarantine (SECURITY): attachments are sniffed (first 64 KiB) before the
detectors run; on a verdict the files are downloaded into an encrypted ZIP
(vezina.moderation.evidence) before the messages are deleted, posted after the
report and saved beside the database. Only files up to the ZIP's cap (the
upload limit, at most evidence.ZIP_MAX_BYTES) are downloaded, for at most
fetch.EVIDENCE_SECONDS: a bigger one is listed by name and size, no hash, so
the messages go quickly. The member stays timed out, renewed hourly, until
Unmute or Ban on a report (or a moderator lifting the timeout).

With a `[virustotal] api_key`, links in messages left up (new or edited) are
checked on VirusTotal in the background (vezina.moderation.virustotal), and so
are a new message's risky uploaded files (a web page, SVG, PDF or Office
document: `virustotal.risky_file`, as their links); a link
scoring at least the threshold is `malicious_link`, judged per poster when the
verdict arrives (bots skipped; staff reported only, see below):
  SECURITY (quarantine)  the link clickable (or the file uploaded), posted
                         first, or within LINK_WAVE of the first post (a spam
                         wave of hacked accounts)
  HIGH (delete, report)  the link quoted (in code or defanged: no one can
                         click it, a member warning others), inside another
                         link (a redirect's destination), or reposted later
                         in the burst (likely someone asking "is this a scam?")
A clickable post over LINK_BURST after the burst's first starts a new burst.
A message is judged as it reads when the verdict arrives (an edit event's
message is read again: the bot's cached one, else fetched).
A link that can't be checked now (queue full, the poster over
`member_lookups_per_hour`, quota spent, VirusTotal pausing us, no verdict) is
deferred, kept in the database, and checked later; its message stays up
meanwhile. When a deferred link is flagged, each message that posted it is
fetched again (an archived thread's too): one still there is acted on as
above, one gone gets a LOW report (the link is banned either way). A message
that no longer has the link when the verdict arrives (edited out) counts as
gone. A deleted message the link fixer reposted or replied to isn't gone: its
copies (which carry the link) are acted on as the poster's message; the
fixer's copies of a gone one are deleted. A member over their hourly or daily
VirusTotal requests gets a LOW report (links deferred), once an hour; a
message pushing out the member's oldest deferred checks past
MEMBER_DEFERRED_MAX gets a LOW `link_flood` report each time; one with links
given up for being over MESSAGE_LINKS_MAX in it is removed (WARN `link_flood`,
as `too_many_links`: decoys could choose which links go unchecked). Checks
given up for good (deferred over DEFERRED_MAX_AGE, an uploaded file's signed
link expired) leave their messages up: one #mod-log line per batch jumps to
them; VirusTotal refusing the API key is told in #mod-log once (until it
answers again). Quarantining or banning a member (Ban on a report) drops
their deferred and queued checks, and deletes the messages of theirs those
leave unchecked (likely more variants of the bad link), quietly, with one
#mod-log line naming the links (defanged). Every log line about a
message's links names them (defanged).
A flagged link is banned (vezina.moderation.linkbans, the LinkBans cog), so
its next post, or an edit adding it, is caught at once by `banned_link`
(SECURITY clickable, HIGH quoted or named without its scheme) and never
looked up again. A link a moderator unbanned (`/linkban remove`) is allowed:
never looked up again, and if VirusTotal flags it anyway (a check already
under way) it isn't banned and its posts are only reported (LOW).

Staff (moderators, administrators, the owner) skip every detector and action,
but their links are still checked: against the banned links and for fake
Discord links (vezina.moderation.impersonation) at once, and on VirusTotal
like anyone's. A banned, fake or flagged staff link is never deleted,
muted or quarantined: it only gets a LOW report in #mod-reports (no DM, no
ping). A flagged link is still banned: it is malicious whoever posted it.

What is scanned: a message's text, a forwarded message's (its text, link
buttons and text displays, and the embeds an app wrote: not link previews), a
poll's question and answers; its file names and descriptions (alt text) by
the word lists only (a file name isn't a link). A user-installed app's public
reply (one the server didn't install) is the message of the member whose app
it is (who ran the command, or whose app's message was clicked or answered
with a form): their detectors, actions and reports, its embeds and components
(link buttons, text displays) scanned too; it never reaches the link fixer.
When that member isn't known (or not in the server), the clicker stands in,
reported only (LOW): they didn't write it. Thread titles (a new one judged as
the thread creator's, a renamed one as the renamer's, from the audit log) and
the names members show (a nickname, else the global display name) run the
content detectors, at most HIGH (a name is never a clickable link): WARN or
worse renames the thread back (or to RENAMED_THREAD), resets the nickname or
hides the display name behind the nickname RENAMED_MEMBER, HIGH also mutes,
and each is reported like a message (bots and staff skipped). A rename the
audit log doesn't attribute is renamed back and reported (LOW), no one muted.

Deletions that come with a report are marked quiet (services.quiet_deletes):
#mod-log doesn't repost them, the report covers them without live links.
Deletions without one (a throttled repeat of an incident) still show there.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.bot import bot_of
from vezina.linkfix import store as linkfix_store
from vezina.moderation import quarantine, unmask
from vezina.moderation.actions import (
    QUARANTINE_MINUTES,
    IncidentThrottle,
    MessageIndex,
    Response,
    keeps_longer_timeout,
    plan_response,
)
from vezina.moderation.clickable import clickable_urls
from vezina.moderation.detectors import (
    Detector,
    ExcessCussingDetector,
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    build_detectors,
    evaluate,
    evaluate_edit,
)
from vezina.moderation.evidence import (
    Evidence,
    build_evidence,
    evidence_dir,
    evidence_messages,
    evidence_text,
    save,
    zip_limit,
)
from vezina.moderation.fetch import AttachmentFetcher
from vezina.moderation.filetypes import is_dangerous_name, sniff
from vezina.moderation.impersonation import DiscordLookalikeDetector
from vezina.moderation.linkbans import BannedLinkDetector, LinkBans
from vezina.moderation.notice import FEEDBACK_HINT, WHY, action_notice, warning_notice
from vezina.moderation.reports import (
    STATUS_BY_ACTION,
    WORD_DETECTORS,
    claim,
    create_report,
    handled_embed,
    report_embed,
    set_status,
)
from vezina.moderation.virustotal import (
    DEFERRED_MAX_AGE,
    LINKS_SHOWN,
    MEMBER_DEFERRED_MAX,
    MESSAGE_LINKS_MAX,
    PostedLink,
    Score,
    SpentQuota,
    UncheckedLinks,
    build_link_scanner,
    risky_file,
    shown_links,
    with_nested_urls,
)
from vezina.moderation.wordlists import Wordlists, WordMatcher
from vezina.modlog import record
from vezina.permissions import is_admin, is_server_mod, moderator_roles, outranks
from vezina.services import quiet_deletes
from vezina.services.defang import defang_url
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.text import MESSAGE_MAX, NO_PINGS, REASON_MAX, clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "Moderation"
# Dispatched (on_clean_message) for each member message moderation leaves up:
# the detectors passed it, or it drew only LOW verdicts (a quiet report, nothing
# deleted); the latter with flagged=True. Features that act on messages (the
# link fixer) listen to it, not on_message, so nothing HIGH removes reaches them.
CLEAN_MESSAGE = "clean_message"

# action -> (label, style); custom_id is "mod:<action>:<report_id>:<user_id>".
BUTTONS = {
    "unmute": ("Unmute", discord.ButtonStyle.success),
    "keep": ("Keep muted", discord.ButtonStyle.secondary),
    "mute": ("Mute", discord.ButtonStyle.primary),
    "dismiss": ("Dismiss", discord.ButtonStyle.secondary),
    "ban": ("Ban", discord.ButtonStyle.danger),
}
HIGH_BUTTONS = ("unmute", "keep", "ban")
PING_SPACING = timedelta(seconds=60)
USER_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)
# an app's reply to a slash command or context menu, or a follow-up
APP_REPLY_TYPES = (
    *USER_MESSAGE_TYPES,
    discord.MessageType.chat_input_command,
    discord.MessageType.context_menu_command,
)
SCANNED_MAX = 5000  # remembered message scans (edits of older messages are re-scanned)
LOW_BUTTONS = ("mute", "dismiss", "ban")
CHANNEL_WARNING_SECONDS = 20  # a warning posted in the channel (DMs closed) then goes
MALICIOUS_LINK = "malicious_link"  # detector name of a VirusTotal-flagged link
UNCHECKED_LINKS = "unchecked_links"  # detector name: over the member's VirusTotal budget
LINK_FLOOD = "link_flood"  # detector name: links given up, never checked on VirusTotal
# a flagged link's report on a message gone (or the link edited out): no text
GONE_LINK_MESSAGE = "(message gone, or the link edited out)"
LINK_WAVE = timedelta(minutes=10)  # clickable posts this soon after the first: quarantined
LINK_BURST = timedelta(hours=1)  # a flagged link posted this long after the first: new burst
FIRST_POSTS_MAX = 1000  # remembered bursts of flagged links
NAME_SEVERITY_MAX = Severity.HIGH  # a flagged name mutes at most: names are never clickable
RENAMED_THREAD = "renamed by moderation"  # a flagged thread title with none to go back to
RENAMED_MEMBER = "renamed by moderation"  # nickname hiding a flagged display name
RENAMER_LOOKBACK = timedelta(minutes=1)  # an older thread_update audit entry is another rename
# a report-only app reply's reasons end with this (`judged`)
CLICKED_APP_REPLY = "in a user app's reply to their click or form; whose app it is is unknown"
EVIDENCE_POSTS_MAX = 5  # evidence listing posted as text (the files refused): at most this many
# a flagged name's report when the audit log doesn't say who chose it
UNKNOWN_NAMER = "who chose it is unknown (audit log): its owner stands in, not muted or warned"


def name_notice(server: str, did: list[str], detectors: Iterable[str]) -> str:
    """DM text for a flagged name (thread title, nickname): what Vezina `did`."""
    reasons = list(dict.fromkeys(WHY[d] for d in detectors if d in WHY))
    why = ", ".join(reasons) or "words or links that aren't allowed here"
    return (
        f"**{server}**: Vezina {' and '.join(did)} for {why}. "
        f"A moderator will review it.\n{FEEDBACK_HINT}"
    )


def message_files(message: discord.Message) -> list[Any]:
    """The message's attachments, a forwarded message's (in its snapshots) too."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    return [*message.attachments, *(a for s in snapshots for a in s.attachments)]


@dataclass(frozen=True)
class PostAuthor:
    """A reported poster no longer in the server: their id and mention."""

    id: int

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"


def describe_message(message: discord.Message) -> str:
    """A message in the log: its id, channel and author (ids only)."""
    return f"message {message.id} in channel {message.channel.id} by {message.author.id}"


def post_jump_url(post: PostedLink) -> str:
    """Where `post`'s message is (or was)."""
    return f"https://discord.com/channels/{post.guild_id}/{post.channel_id}/{post.message_id}"


def response_action(response: Response) -> str:
    """What `apply` does for `response`, in a word or two for the log."""
    if response.quarantine:
        return "quarantine"
    if response.delete_ids and response.should_report:
        return "delete+report"
    if response.delete_ids:
        return "delete (repeat: no report)"
    if response.should_report:
        return "report"
    return "nothing (repeat)"


def detected_reason(message: discord.Message, response: Response) -> str:
    """Why a message the detectors acted on has its links left unchecked."""
    deleted = "deleted" if message.id in response.delete_ids else "left up"
    return f"detectors acted on it ({', '.join(response.detectors)}; {deleted})"


def in_game_channel(channel: Any) -> bool:
    """Whether `channel` (or a thread's parent) is in the Games category. A
    thread whose parent isn't cached isn't (Thread.category would raise)."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    category = getattr(channel, "category", None)
    return getattr(category, "name", None) == names.GAMES


def is_app_reply(message: discord.Message) -> bool:
    """Whether `message` answers an interaction (an app's reply): a member's own
    message never carries interaction metadata."""
    return getattr(message, "interaction_metadata", None) is not None


def app_user_id(metadata: Any) -> int | None:
    """The user whose user-installed app wrote a reply: the one who authorized
    it (Discord's authorizing_integration_owners, discord.py's
    `_integration_owners`), else, for a command, the one who ran it (only
    one's own install runs one). None when unknown: a click on (or a form
    sent from) an app's message triggers it, so `metadata.user` is the
    clicker, not necessarily the app's user."""
    owner = metadata._integration_owners.get(1)  # 1: installed to a user
    if owner is not None:
        return owner
    if metadata.type is discord.InteractionType.application_command:
        return metadata.user.id
    return None


def app_reply_as_invoker(message: discord.Message) -> discord.Message | None:
    """A user-installed app's reply in the server as a member's own message: a
    copy whose author is the member whose app wrote it (`app_user_id`: who ran
    the command, or whose app's message was clicked), so the detectors and
    actions treat it as theirs. When that member isn't known or not in the
    server, the clicker who made the app answer stands in, for a report only
    (`report_only_reply`). None for any other message, an app the server
    installed (vetted by its admins) or no cached member to stand for it."""
    metadata = getattr(message, "interaction_metadata", None)
    if metadata is None or message.guild is None or metadata.is_guild_integration():
        return None
    owner_id = app_user_id(metadata)
    poster = message.guild.get_member(owner_id) if owner_id is not None else None
    poster = poster or message.guild.get_member(metadata.user.id)
    if poster is None:
        return None
    reply = copy.copy(message)  # the cached message keeps the app as its author
    reply.author = poster
    return reply


def report_only_reply(message: discord.Message) -> bool:
    """Whether `message` is an app's reply standing as its clicker's
    (`app_reply_as_invoker`) only because the app's user is unknown: the
    clicker didn't write it, so it is reported, never acted on."""
    metadata = getattr(message, "interaction_metadata", None)
    return metadata is not None and message.author.id != app_user_id(metadata)


def capped(verdicts: Iterable[Verdict], severity: Severity, note: str = "") -> list[Verdict]:
    """`verdicts` at most `severity`, `note` after each reason."""
    return [
        replace(v, severity=min(v.severity, severity), reason=v.reason + note) for v in verdicts
    ]


def judged(message: discord.Message, verdicts: list[Verdict]) -> list[Verdict]:
    """`verdicts` as `message`'s author answers for them: an app's reply only
    blamed on its clicker (`report_only_reply`) is reported (LOW), never
    acted on (no timeout, quarantine or deletion)."""
    if not report_only_reply(message):
        return verdicts
    return capped(verdicts, Severity.LOW, f" ({CLICKED_APP_REPLY})")


def embed_text(embed: discord.Embed) -> list[str]:
    """The text and links an embed shows."""
    parts = [
        embed.title,
        embed.description,
        embed.url,
        embed.author.name,
        embed.author.url,
        embed.footer.text,
        *(text for field in embed.fields for text in (field.name, field.value)),
    ]
    return [p for p in parts if isinstance(p, str) and p]


def poll_text(message: discord.Message) -> list[str]:
    """A poll's question and answers (empty without a poll)."""
    poll = getattr(message, "poll", None)
    if poll is None:
        return []
    parts = [poll.question, *(answer.text for answer in poll.answers)]
    return [p for p in parts if isinstance(p, str) and p]


def components_text(components: Iterable[Any]) -> list[str]:
    """The links and text message components show: a link button's URL and a
    text display's content (components v2), in action rows, sections (their
    accessory too) and containers."""
    parts: list[str] = []
    for component in components:
        if isinstance(component, discord.Button) and component.url:
            parts.append(component.url)
        elif isinstance(component, discord.TextDisplay):
            parts.append(component.content)
        elif isinstance(component, discord.SectionComponent):
            parts += components_text([*component.children, component.accessory])
        elif isinstance(component, discord.ActionRow | discord.Container):
            parts += components_text(component.children)
    return [p for p in parts if isinstance(p, str) and p]


def authored_embeds(embeds: Iterable[discord.Embed]) -> list[str]:
    """The text of the embeds an app or webhook wrote (type "rich"), not link
    previews ("link", "article", "video", ...: Discord's, of the posted links)."""
    return [t for e in embeds if e.type == "rich" for t in embed_text(e)]


def message_text(message: discord.Message) -> str:
    """Everything the poster wrote: the content, a forwarded message's (in its
    snapshots: its text, its components and the embeds its app wrote), a poll's
    question and answers, and an app reply's embeds and components (an app
    writes them; a member's embeds are only previews of their links)."""
    snapshots = getattr(message, "message_snapshots", None) or ()
    parts = [message.content]
    for snapshot in snapshots:
        parts += [snapshot.content, *authored_embeds(getattr(snapshot, "embeds", None) or ())]
        parts += components_text(getattr(snapshot, "components", None) or ())
    parts += poll_text(message)
    if is_app_reply(message):
        parts += [t for e in message.embeds for t in embed_text(e)]
        parts += components_text(getattr(message, "components", None) or ())
    return "\n".join(p for p in parts if p).strip("\n")


def to_message_info(message: discord.Message) -> MessageInfo:
    """The scanned view of a message: its text (`message_text`) and files, a
    forwarded message's too."""
    files = message_files(message)
    return MessageInfo(
        message_id=message.id,
        author_id=message.author.id,
        channel_id=message.channel.id,
        content=message_text(message),
        attachment_filenames=tuple(a.filename for a in files),
        created_at=message.created_at,
        account_created_at=message.author.created_at,
        in_game_channel=in_game_channel(message.channel),
    )


def risky_files_text(message: discord.Message) -> str:
    """The links of the message's uploaded files VirusTotal checks (a risky
    name: `virustotal.risky_file`, e.g. a web page, PDF or Office document),
    signed as Discord serves them, one per line; images and videos left out."""
    links = [getattr(a, "url", None) for a in message_files(message)]
    return "\n".join(link for link in links if link and risky_file(link))


def clickable_links(message: discord.Message) -> list[str]:
    """The links a member can open in `message`: the clickable ones in its
    text and its risky uploaded files (`risky_files_text`, unsigned)."""
    content = to_message_info(message).content
    return [*clickable_urls(content), *unmask.extract_urls(risky_files_text(message))]


def why_high(url: str, messages: list[discord.Message]) -> str:
    """Why posting flagged `url` in `messages` is HIGH, not SECURITY: a late
    repost, a redirect's destination, or quoted."""
    if any(url in clickable_links(m) for m in messages):
        return f"reposted over {LINK_WAVE.seconds // 60} min after the first"
    if any(url in with_nested_urls(clickable_links(m)) for m in messages):
        return "inside another link"
    return "quoted: in code or defanged"


def carries_link(message: discord.Message, url: str) -> bool:
    """Whether `message`'s text (now: an edit may have taken it out) still
    has `url`, itself or nested in one of its links, or as one of its risky
    files, as `scan_links` sent it."""
    content = to_message_info(message).content
    links = [*unmask.extract_urls(content), *unmask.extract_urls(risky_files_text(message))]
    return url in with_nested_urls(links)


class ReportButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"mod:(?P<action>unmute|keep|mute|dismiss|ban):(?P<report_id>\d+):(?P<user_id>\d+)",
):
    def __init__(self, action: str, report_id: int, user_id: int) -> None:
        label, style = BUTTONS[action]
        super().__init__(
            discord.ui.Button(
                label=label, style=style, custom_id=f"mod:{action}:{report_id}:{user_id}"
            )
        )
        self.action, self.report_id, self.user_id = action, report_id, user_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: Any
    ) -> ReportButton:
        return cls(match["action"], int(match["report_id"]), int(match["user_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_report_action(interaction, self.action, self.report_id, self.user_id)


def report_view(severity: Severity, report_id: int, user_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in HIGH_BUTTONS if severity >= Severity.HIGH else LOW_BUTTONS:
        view.add_item(ReportButton(action, report_id, user_id))
    return view


TIMED_ACTIONS = ("unmute", "mute", "keep")  # actions that set or clear a timeout


async def _apply_action(
    action: str,
    guild: discord.Guild,
    user_id: int,
    clicker: Any,
    config: Any,
    quarantined: bool = False,
) -> str | None:
    """Do what the button says. Returns an error message for the clicker, or None.
    Keep muted on a quarantined member keeps the quarantine's long timeout;
    Mute or Keep muted never cuts a longer timeout short (a quarantine's)."""
    reason = f"Report handled by {clicker}"
    if action == "ban":
        await guild.ban(discord.Object(id=user_id), reason=reason)
        return None
    if action in TIMED_ACTIONS:
        member = guild.get_member(user_id)
        if member is None:
            return "That user is no longer in the server."
        until = {
            "unmute": None,
            "mute": timedelta(minutes=config.moderation.timeout_minutes),
            # the automatic timeout is short; keeping them muted means longer
            "keep": timedelta(minutes=QUARANTINE_MINUTES)
            if quarantined
            else timedelta(hours=config.moderation.keep_muted_hours),
        }[action]
        now = discord.utils.utcnow()
        if until is not None and keeps_longer_timeout(member.timed_out_until, until, now):
            return None  # already muted for longer: kept
        await member.timeout(until, reason=reason)
    return None


def action_refusal(action: str, clicker: Any, target: Any, config: Any) -> str | None:
    """Why `clicker` may not take `action` on the reported member, or None. The bot
    acts with its own permissions, so the clicker's are checked here: the Discord
    permission for the action, and the role order (no acting on equals, superiors
    or other moderators, as Discord itself would refuse)."""
    perms = clicker.guild_permissions
    if action == "ban" and not is_admin(clicker):  # permanent: administrators only
        return "Only administrators can ban."
    if action in TIMED_ACTIONS and not perms.moderate_members:
        return "You need the Timeout Members permission."
    acts = action in (*TIMED_ACTIONS, "ban")
    if (
        acts
        and target is not None
        and (is_server_mod(target, config) or not outranks(clicker, target))
    ):
        return "You can't act on a member at or above your top role."
    return None


async def handle_report_action(
    interaction: discord.Interaction, action: str, report_id: int, user_id: int
) -> None:
    bot, guild, clicker = bot_of(interaction), interaction.guild, interaction.user
    config = bot.config
    if guild is None or not is_server_mod(clicker, config):
        await interaction.response.send_message("Only moderators can do that.", ephemeral=True)
        return
    if error := action_refusal(action, clicker, guild.get_member(user_id), config):
        await interaction.response.send_message(error, ephemeral=True)
        return
    status = STATUS_BY_ACTION[action]
    # Claim the report before acting: of two moderators clicking at once (say
    # Unmute and Ban), only one acts. A failed action releases it again.
    if not await claim(bot.db, report_id, status):
        await interaction.response.send_message("This report was already handled.", ephemeral=True)
        return
    # Acting can outlast Discord's 3 s to answer a click (Ban deletes a link
    # flooder's unchecked posts): answered now, the outcome told afterwards
    try:
        await interaction.response.defer()
    except discord.HTTPException as exc:
        log.warning("report #%s: could not answer the click: %s", report_id, exc)
        await set_status(bot.db, report_id, "open")  # the click expired: not acted on
        return
    quarantined = await quarantine.is_quarantined(bot.db, user_id)
    # Unmute/Ban end a quarantine; lifted before acting, so the timeout removal
    # isn't taken for a moderator's by-hand one (on_member_update)
    lifted = await quarantine.lift(bot.db, user_id) if action in ("unmute", "ban") else None
    try:
        error = await _apply_action(action, guild, user_id, clicker, config, quarantined)
    except discord.HTTPException as exc:
        error = f"Discord refused: {exc.text or exc}"
    if error:
        await set_status(bot.db, report_id, "open")
        if lifted:
            await quarantine.restore(bot.db, lifted)
        await interaction.followup.send(error, ephemeral=True)
        return
    if lifted:
        line = f"🔓 Quarantine of <@{user_id}> ended ({status}) by {clicker.mention}"
        record(bot, "quarantine", line, action="end", user_id=user_id, by=clicker.id)
    embeds = interaction.message.embeds if interaction.message else []
    try:
        if embeds:
            await interaction.edit_original_response(
                embed=handled_embed(embeds[0], status, clicker), view=None
            )
        else:
            await interaction.followup.send(f"Report {status}.", ephemeral=True)
    except discord.HTTPException as exc:
        log.warning("report #%s %s, but its message wasn't updated: %s", report_id, status, exc)
    if isinstance(cog := bot.get_cog(COG_NAME), Moderation):
        await cog.handled(action, user_id)  # after the answer: Ban's clean-up is slow


class Moderation(commands.Cog, name=COG_NAME):
    def __init__(self, bot: Vezina, wordlists: Wordlists | None = None) -> None:
        self.bot = bot
        self.detectors = build_detectors(
            bot.config.moderation, wordlists or Wordlists.load(bot.config.moderation.datasets_dir)
        )
        self.history = UserHistory()
        self.throttle = IncidentThrottle()
        self.index = MessageIndex()
        self.scanned: dict[int, int] = {}  # message id -> hash of the content last scanned
        self.last_ping: datetime | None = None
        self.fetcher = AttachmentFetcher()
        # None: no VirusTotal API key, links aren't looked up
        virustotal = bot.config.virustotal
        self.link_scanner = (
            build_link_scanner(
                virustotal,
                bot.db,
                self.on_flagged_link,
                post_of=self.posted_link,
                on_over_budget=self.on_unchecked_links,
                on_given_up=self.on_virustotal_given_up,
                on_quota_spent=self.on_virustotal_quota_spent,
                on_key_refused=self.on_virustotal_key_refused,
                describe=describe_message,
                link_bans=self.link_bans,
            )
            if virustotal.api_key
            else None
        )
        if self.link_scanner is None:
            log.info("VirusTotal link checks off: no api key")
        else:
            log.info(
                "VirusTotal link checks on (threshold %d engines, min malicious %d, "
                "%d requests a minute / %d a day / %d a month, %d requests per member "
                "an hour / %d a day, clean results kept %d day(s))",
                virustotal.threshold,
                virustotal.min_malicious,
                virustotal.requests_per_minute,
                virustotal.requests_per_day,
                virustotal.requests_per_month,
                virustotal.member_lookups_per_hour,
                virustotal.member_requests_per_day,
                virustotal.clean_cache_days,
            )
        # flagged url -> the first clickable post of its latest burst
        self.first_posts: dict[str, datetime] = {}
        self.banned_link_detector: BannedLinkDetector | None = None
        self.resume_links: asyncio.Task[None] | None = None  # deferred checks, once ready

    def link_bans(self) -> LinkBans | None:
        """The banned links (`Vezina.link_bans`, loaded before the cogs); None
        on a bot without them."""
        return getattr(self.bot, "link_bans", None)

    def active_detectors(self) -> list[Detector]:
        """`detectors` and, with the LinkBans cog loaded, `banned_link` on its
        bans (looked up per message: the cogs load in any order)."""
        bans = self.link_bans()
        if bans is None:
            return self.detectors
        if self.banned_link_detector is None or self.banned_link_detector.bans is not bans:
            self.banned_link_detector = BannedLinkDetector(bans)
        return [*self.detectors, self.banned_link_detector]

    def reload_wordlists(self, wordlists: Wordlists | None = None) -> None:
        """Rebuild the detectors from the data files (after /wordlist add/remove)."""
        config = self.bot.config.moderation
        self.detectors = build_detectors(config, wordlists or Wordlists.load(config.datasets_dir))

    def profanity_matcher(self) -> WordMatcher | None:
        """The excess-cussing detector's matcher (profanity.txt less /wordlist
        removals, rebuilt by `reload_wordlists`): the swear jar counts with it,
        so the two never disagree."""
        found = (d.matcher for d in self.detectors if isinstance(d, ExcessCussingDetector))
        return next(found, None)

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(ReportButton)
        self.prune.start()
        self.renew_quarantines.start()
        if self.link_scanner is not None:
            self.resume_links = asyncio.create_task(self.resume_link_checks())

    async def resume_link_checks(self) -> None:
        """Retry deferred VirusTotal checks (a restart's too) once connected: a
        flagged one fetches its messages."""
        await self.bot.wait_until_ready()
        if self.link_scanner is not None:
            self.link_scanner.resume()

    async def cog_unload(self) -> None:
        self.prune.cancel()
        self.renew_quarantines.cancel()
        if self.resume_links is not None:
            self.resume_links.cancel()
        self.bot.remove_dynamic_items(ReportButton)
        await self.fetcher.close()
        if self.link_scanner is not None:
            await self.link_scanner.close()

    def first_scan(self, info: MessageInfo) -> bool:
        """Remember what was scanned per message; False if this exact content was
        already checked (Discord sends edits for link previews too)."""
        key = hash((info.content, info.attachment_filenames))
        if self.scanned.get(info.message_id) == key:
            return False
        self.scanned[info.message_id] = key
        while len(self.scanned) > SCANNED_MAX:
            self.scanned.pop(next(iter(self.scanned)))
        return True

    def log_unchecked(
        self,
        message: discord.Message,
        info: MessageInfo | None,
        reason: str,
        level: int = logging.INFO,
    ) -> None:
        """Log why the message's links aren't checked on VirusTotal (when it has any)."""
        if not log.isEnabledFor(level):
            return
        content = (info or to_message_info(message)).content
        if urls := unmask.extract_urls(content):
            log.log(
                level,
                "VirusTotal: not checking %s (%s): %s",
                shown_links(urls),
                describe_message(message),
                reason,
            )

    def dispatch_clean(self, message: discord.Message, *, flagged: bool = False) -> None:
        """Hand a message left up to CLEAN_MESSAGE listeners (the link fixer);
        an app's reply isn't the member's to repost."""
        if is_app_reply(message):
            return
        if flagged:
            self.bot.dispatch(CLEAN_MESSAGE, message, flagged=True)
        else:
            self.bot.dispatch(CLEAN_MESSAGE, message)

    def member_message(self, message: discord.Message) -> discord.Message | None:
        """`message` as a server member's to moderate: theirs, or a user-installed
        app's reply to them (`app_reply_as_invoker`); None for a DM, a bot's or
        a server-installed app's message."""
        if message.guild is None:
            return None
        if message.author.bot:
            reply = app_reply_as_invoker(message)
            if reply is None:
                self.log_unchecked(message, None, "author is a bot", logging.DEBUG)
            return reply
        return message if isinstance(message.author, discord.Member) else None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        found = self.member_message(message)
        if found is None:
            return
        message = found
        author = message.author
        kinds = APP_REPLY_TYPES if is_app_reply(message) else USER_MESSAGE_TYPES
        if getattr(message, "type", discord.MessageType.default) not in kinds:
            return  # pins, thread notices, boosts: not something the member wrote
        if is_server_mod(author, self.bot.config):
            info = to_message_info(message)
            self.first_scan(info)  # its link-preview edit isn't checked again
            # flagged: stays up, but its report must keep pointing at it
            self.dispatch_clean(message, flagged=await self.check_staff_links(message, info))
            return
        self.index.add(message.id, message.channel.id)
        info = to_message_info(message)
        self.first_scan(info)
        if kinds := await self.sniff_kinds(message_files(message)):
            info = replace(info, attachment_kinds=kinds)
        verdicts = evaluate(self.active_detectors(), info, self.history)
        verdicts = judged(message, [*verdicts, *self.file_name_verdicts(message, info)])
        if not verdicts:
            self.dispatch_clean(message)
            self.scan_links(message, info)
            return
        planned = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        response = self.throttle.admit(author.id, planned, discord.utils.utcnow())
        await self.apply(message, verdicts, response)
        if response.severity is Severity.LOW and not response.delete_ids:
            # stays up, so still fixed; flagged: its report must keep pointing at it
            self.dispatch_clean(message, flagged=True)
            self.scan_links(message, info)
        else:
            self.log_unchecked(message, info, detected_reason(message, response))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Re-check edited content: posting clean text and editing in a slur or a
        phishing link must not slip past the content detectors."""
        message = self.member_message(payload.message)
        if message is None:
            return
        author = message.author
        info = to_message_info(message)
        if not self.first_scan(info):
            return
        # an edit can't add a file: the message's were checked when it was posted
        if is_server_mod(author, self.bot.config):
            await self.check_staff_links(message, info, files=False)
            return
        verdicts = judged(message, evaluate_edit(self.active_detectors(), info))
        if not verdicts:
            self.scan_links(message, info, files=False)
            return
        planned = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        response = self.throttle.admit(author.id, planned, discord.utils.utcnow())
        await self.apply(message, verdicts, response)
        if not response.delete_ids:
            self.scan_links(message, info, files=False)
        else:
            self.log_unchecked(message, info, detected_reason(message, response))

    def file_name_verdicts(self, message: discord.Message, info: MessageInfo) -> list[Verdict]:
        """The word detectors' verdicts (WORD_DETECTORS) on the message's file
        names and descriptions (alt text). Only those: read as text, a file
        name like "discord-gift.png" would pass for a link."""
        files = message_files(message)
        names = [t for f in files for t in (f.filename, getattr(f, "description", None)) if t]
        if not names:
            return []
        words = [d for d in self.active_detectors() if d.name in WORD_DETECTORS]
        verdicts = evaluate_edit(words, replace(info, content="\n".join(names)))
        return [replace(v, reason=f"file name or description: {v.reason}") for v in verdicts]

    def scan_links(
        self, message: discord.Message, info: MessageInfo, *, files: bool = True
    ) -> None:
        """Queue the links of a message left up for VirusTotal (never waits),
        with `files` its risky uploaded files too (`risky_files_text`: a web
        page, PDF or document uploaded is checked like its link pasted)."""
        if self.link_scanner is None:
            self.log_unchecked(message, info, "VirusTotal off (no api key)")
            return
        uploaded = risky_files_text(message) if files else ""
        urls = list(
            dict.fromkeys([*unmask.extract_urls(info.content), *unmask.extract_urls(uploaded)])
        )
        bans = self.link_bans() if urls else None
        if bans is not None and (allowed := [u for u in urls if bans.allowed(u)]):
            log.info(
                "VirusTotal: not checking %s (%s): unbanned by a moderator",
                shown_links(allowed),
                describe_message(message),
            )
            urls = [u for u in urls if u not in allowed]
        if urls:
            # Discord serves files only to their signed links
            signed = {**unmask.signed_cdn_urls(info.content), **unmask.signed_cdn_urls(uploaded)}
            self.link_scanner.submit(message, urls, member=message.author.id, signed=signed)

    async def check_staff_links(
        self, message: discord.Message, info: MessageInfo, *, files: bool = True
    ) -> bool:
        """A staff member's message: no detectors, no actions, but a banned link
        or a fake Discord link in it is reported at once (report only) and its
        links (and, with `files`, risky files) are queued for VirusTotal
        (`on_malicious_link` reports a flagged one). Returns whether a report
        was filed."""
        urls = unmask.extract_urls(info.content)
        if urls:
            log.info(
                "VirusTotal: checking %s (%s): staff: report only",
                shown_links(urls),
                describe_message(message),
            )
        bans = self.link_bans()
        ban = None
        verdicts: list[Verdict] = []
        if bans is not None:
            ban = bans.find_in_text(info.content)
        if ban is not None:
            shown = defang_url(ban.target).replace("`", "")[:200]  # in code: never a live link
            whole = " (whole site)" if ban.host_wide else ""
            reason = f"staff posted a banned link: `{shown}`{whole} ({ban.origin})"
            log.info(
                "banned link %s (%s) in %s -> reported only (staff)",
                ban.label,
                ban.origin,
                describe_message(message),
            )
            verdicts.append(Verdict(Severity.LOW, reason, BannedLinkDetector.name, (message.id,)))
        lookalike = next(
            (d for d in self.detectors if d.name == DiscordLookalikeDetector.name), None
        )
        if lookalike is not None and (found := lookalike.check(info, UserHistory())) is not None:
            log.info("fake Discord link in %s -> reported only (staff)", describe_message(message))
            reason = f"staff link {found.reason}"
            verdicts.append(Verdict(Severity.LOW, reason, found.detector, (message.id,)))
        if verdicts:
            await self.report_staff_link(message, *verdicts)
        if urls or (files and risky_files_text(message)):
            self.scan_links(message, info, files=files)
        return bool(verdicts)

    async def report_staff_link(self, message: discord.Message, *verdicts: Verdict) -> None:
        """A LOW report on a staff member's link (or an unbanned one): never a
        delete, timeout, quarantine, DM or ping. Not throttled: each one is
        worth a look."""
        response = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        await self.post_report(message, list(verdicts), response, [])

    def posted_link(self, message: discord.Message) -> PostedLink:
        """What a deferred VirusTotal check keeps of `message` to find it again."""
        return PostedLink(
            guild_id=message.guild.id if message.guild else 0,
            channel_id=message.channel.id,
            message_id=message.id,
            author_id=message.author.id,
            posted_at=getattr(message, "edited_at", None) or message.created_at,
            staff=is_server_mod(message.author, self.bot.config),
        )

    def staff_now(self, message: discord.Message) -> bool:
        """The author is (by their roles now) a moderator, administrator or owner."""
        author = message.author
        member = message.guild.get_member(author.id) if message.guild else None
        return is_server_mod(member or author, self.bot.config)

    def link_severities(self, url: str, messages: list[discord.Message]) -> dict[int, Severity]:
        """Message id -> what posting flagged `url` in it calls for: SECURITY when
        clickable (or an uploaded file) within LINK_WAVE of its burst's first
        post, else HIGH."""
        posted = {m.id: getattr(m, "edited_at", None) or m.created_at for m in messages}
        clickable = sorted(
            (m for m in messages if url in clickable_links(m)), key=lambda m: posted[m.id]
        )
        first = self.first_posts.get(url)
        severities = dict.fromkeys(posted, Severity.HIGH)
        for message in clickable:
            when = posted[message.id]
            if first is None or when - first > LINK_BURST:
                first = when
            if when - first <= LINK_WAVE:
                severities[message.id] = Severity.SECURITY
        if first is not None:
            self.first_posts.pop(url, None)
            self.first_posts[url] = first
            while len(self.first_posts) > FIRST_POSTS_MAX:
                self.first_posts.pop(next(iter(self.first_posts)))
        return severities

    async def on_flagged_link(
        self,
        url: str,
        score: Score,
        messages: list[discord.Message],
        posts: list[PostedLink],
    ) -> None:
        """VirusTotal flags `url`, posted in `messages` and in the deferred
        `posts`: those still there (and still carrying it, as they read now)
        are fetched and acted on with the messages, the gone ones reported."""
        known = {m.id for m in messages}
        deferred = [p for p in posts if p.message_id not in known]
        found, gone = await self.fetch_posts(url, deferred)
        current = []
        for posted in messages:
            message = await self.current_message(posted)
            if carries_link(message, url):
                current.append(message)
            else:
                log.info(
                    "VirusTotal flagged %s: %s: link edited out",
                    defang_url(url),
                    describe_message(message),
                )
                gone.append(self.posted_link(message))
        await self.on_malicious_link(url, score, [*current, *found], gone)

    async def current_message(self, message: discord.Message) -> discord.Message:
        """`message` as it reads now: an edit event's message never changes,
        so the bot's cached one (discord.py edits it in place), else fetched;
        `message` itself when it can't be read (deleted: as it was posted).
        Its author stays `message`'s (an app reply's invoker)."""
        now = discord.utils.get(getattr(self.bot, "cached_messages", ()), id=message.id)
        if now is None:
            try:
                now = await message.channel.fetch_message(message.id)
            except discord.HTTPException:
                return message
        if now is message:
            return message
        current = copy.copy(now)
        current.author = message.author
        return current

    async def post_channel(self, post: PostedLink) -> Any:
        """The channel (or thread) `post` is in: the cached one, else fetched
        (an archived thread isn't cached); None when gone or unreadable."""
        guild = self.bot.get_guild(post.guild_id)
        if guild is None:
            return None
        channel = guild.get_channel_or_thread(post.channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(post.channel_id)
        except (discord.HTTPException, discord.InvalidData) as exc:
            log.info("channel %s of %s not fetched: %s", post.channel_id, post, exc)
            return None

    async def fetch_posts(
        self, url: str, posts: list[PostedLink]
    ) -> tuple[list[discord.Message], list[PostedLink]]:
        """The messages of `posts` (of flagged `url`) still there and still
        carrying it, and the posts that are gone (or can't be read, or had the
        link edited out). A deleted message the link fixer reposted (or
        replied to) isn't gone: its copies stand in for it (`fixer_copies`)."""
        found: list[discord.Message] = []
        gone: list[PostedLink] = []
        shown = defang_url(url)
        for post in posts:
            channel = await self.post_channel(post)
            if not isinstance(channel, discord.abc.Messageable):
                log.info("VirusTotal flagged %s: %s: channel gone", shown, post)
                gone.append(post)
                continue
            try:
                fetched = await channel.fetch_message(post.message_id)
            except discord.NotFound:
                if copies := await self.fixer_copies(post):
                    log.info(
                        "VirusTotal flagged %s: %s: message gone, the link fixer's copy of it "
                        "still up (%s)",
                        shown,
                        post,
                        ", ".join(f"message {m.id}" for m in copies),
                    )
                    found += copies
                else:
                    log.info("VirusTotal flagged %s: %s: message gone", shown, post)
                    gone.append(post)
                continue
            except discord.HTTPException as exc:
                log.warning("VirusTotal flagged %s: %s: could not fetch it: %s", shown, post, exc)
                gone.append(post)
                continue
            # a user-installed app's reply is its invoker's, as when it was posted
            message = app_reply_as_invoker(fetched) or fetched
            if not carries_link(message, url):
                log.info("VirusTotal flagged %s: %s: link edited out", shown, post)
                gone.append(post)
                continue
            found.append(message)
        return found, gone

    async def fixer_copies(self, post: PostedLink) -> list[discord.Message]:
        """The link fixer's copies (its repost or reply, `linkfix.store`) of
        `post`'s deleted message still up, each as its poster's own message:
        the flagged link lives on in them (a repost replaces the message).
        None when the poster left the server: `on_malicious_link` deletes them
        with the gone post."""
        guild = self.bot.get_guild(post.guild_id)
        poster = guild.get_member(post.author_id) if guild is not None else None
        if poster is None:
            return []
        copies = []
        for message_id, channel_id in await linkfix_store.posts_for(self.bot.db, [post.message_id]):
            channel = await self.post_channel(replace(post, channel_id=channel_id))
            if not isinstance(channel, discord.abc.Messageable):
                continue
            try:
                fetched = await channel.fetch_message(message_id)
            except discord.HTTPException:
                continue
            stand_in = copy.copy(fetched)  # the fixer's (a webhook's or the bot's)
            stand_in.author = poster
            copies.append(stand_in)
        return copies

    async def on_malicious_link(
        self,
        url: str,
        score: Score,
        messages: list[discord.Message],
        gone: list[PostedLink] | None = None,
    ) -> None:
        """VirusTotal flags `url`: ban it, then act on each member who posted it
        (SECURITY or HIGH, see the module docstring), every message of theirs
        with it deleted; staff who posted it are only reported, bots skipped.
        `gone`: posts of it already deleted (or edited), reported only; the
        link fixer's copies of them (which may still show it) are deleted."""
        shown = defang_url(url).replace("`", "")[:200]  # in code: never a live link
        bans = self.link_bans()
        if bans is not None and bans.allowed(url):
            await self.report_allowed_link(shown, score, messages, gone or [])
            return
        await self.ban_flagged_link(url, score)
        for post in gone or []:
            if not post.staff:
                await self.delete_fixer_copies(post)
        await self.report_gone_link_posts(shown, score, gone or [])
        members, staff = [], []
        for message in messages:
            if message.author.bot:
                log.info("VirusTotal flagged %s: %s skipped: bot", shown, describe_message(message))
            elif self.staff_now(message):
                staff.append(message)
            else:
                members.append(message)
        await self.report_flagged_staff_links(shown, score, staff)
        messages = members
        severities = self.link_severities(url, messages)
        by_author: dict[int, list[discord.Message]] = {}
        for message in messages:
            by_author.setdefault(message.author.id, []).append(message)
        flagged = f"VirusTotal: {score} engines flag `{shown}`"
        for author_id, posted in by_author.items():
            for message in posted:
                self.index.add(message.id, message.channel.id)
            ids = tuple(sorted({m.id for m in posted}))
            severity = max(severities[m.id] for m in posted)
            reason = flagged
            if severity is not Severity.SECURITY:
                reason += f" ({why_high(url, posted)})"
            verdict = Verdict(severity, reason, MALICIOUS_LINK, ids)
            # an app's reply only blamed on its clicker is reported, unless they posted it too
            if all(report_only_reply(m) for m in posted):
                [verdict] = judged(posted[-1], [verdict])
            planned = plan_response([verdict], self.bot.config.moderation.timeout_minutes)
            response = self.throttle.admit(author_id, planned, discord.utils.utcnow())
            log.info(
                "VirusTotal flagged %s: member %s (%s) -> %s",
                shown,
                author_id,
                ", ".join(f"message {i}" for i in ids),
                response_action(response),
            )
            await self.apply(posted[-1], [verdict], response)

    async def report_allowed_link(
        self,
        shown: str,
        score: Score,
        messages: list[discord.Message],
        gone: list[PostedLink],
    ) -> None:
        """VirusTotal flags a link (`shown`, defanged) a moderator unbanned: not
        banned again, and each poster only gets a LOW report (bots skipped)."""
        log.info("VirusTotal flagged %s: unbanned by a moderator: reported only", shown)
        await self.report_gone_link_posts(shown, score, gone)
        reason = (
            f"link flagged by VirusTotal {score}, but unbanned by a moderator "
            f"(/linkban remove): `{shown}`; left up"
        )
        posted = [m for m in messages if not m.author.bot]
        await self.report_link_per_author(shown, posted, reason, "unbanned link")

    async def report_flagged_staff_links(
        self, shown: str, score: Score, messages: list[discord.Message]
    ) -> None:
        """One report-only entry per staff member who posted the flagged link
        (`shown`, defanged)."""
        reason = f"staff link flagged by VirusTotal {score}: `{shown}`"
        await self.report_link_per_author(shown, messages, reason, "staff")

    async def report_link_per_author(
        self, shown: str, messages: list[discord.Message], reason: str, why: str
    ) -> None:
        """A LOW report (`reason`, report only) per author of `messages` that
        posted the flagged link (`shown`, defanged), on their latest message;
        `why` is logged."""
        by_author: dict[int, list[discord.Message]] = {}
        for message in messages:
            by_author.setdefault(message.author.id, []).append(message)
        for author_id, posted in by_author.items():
            ids = tuple(sorted({m.id for m in posted}))
            log.info(
                "VirusTotal flagged %s: member %s (%s) -> reported only (%s)",
                shown,
                author_id,
                ", ".join(f"message {i}" for i in ids),
                why,
            )
            await self.report_staff_link(
                posted[-1], Verdict(Severity.LOW, reason, MALICIOUS_LINK, ids)
            )

    async def report_gone_link_posts(
        self, shown: str, score: Score, posts: list[PostedLink]
    ) -> None:
        """A LOW report per poster of the flagged link (`shown`, defanged) whose
        messages are gone or had it edited out: nothing left to delete, no one
        muted."""
        by_author: dict[int, list[PostedLink]] = {}
        for post in posts:
            by_author.setdefault(post.author_id, []).append(post)
        for author_id, posted in by_author.items():
            ids = tuple(sorted({p.message_id for p in posted}))
            staff = "staff " if any(p.staff for p in posted) else ""
            reason = (
                f"{staff}link flagged by VirusTotal {score}: `{shown}`; "
                "message(s) already gone or the link edited out"
            )
            log.info(
                "VirusTotal flagged %s: member %s (%s, gone) -> reported only",
                shown,
                author_id,
                ", ".join(f"message {i}" for i in ids),
            )
            await self.report_gone_post(
                posted[-1], Verdict(Severity.LOW, reason, MALICIOUS_LINK, ids)
            )

    async def report_gone_post(self, post: PostedLink, verdict: Verdict) -> None:
        """A LOW report on a deleted message (`post`): its poster, a jump link
        to where it was, no text."""
        guild = self.bot.get_guild(post.guild_id)
        channel = guild and live_text_channel(guild, names.MOD_REPORTS)
        if guild is None or not channel:
            log.warning("no #%s channel; report on %s dropped", names.MOD_REPORTS, post)
            return
        response = plan_response([verdict], self.bot.config.moderation.timeout_minutes)
        if response.severity is None:
            return
        poster = guild.get_member(post.author_id) or PostAuthor(post.author_id)
        report_id = await create_report(
            self.bot.db, post.author_id, response.severity, verdict.reason, post.message_id
        )
        embed = report_embed(
            poster,
            [verdict],
            response,
            post_jump_url(post),
            GONE_LINK_MESSAGE,
            report_id=report_id,
        )
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=NO_PINGS,
                view=report_view(response.severity, report_id, post.author_id),
            )
        except discord.HTTPException as exc:
            log.warning("could not post report #%s: %s", report_id, exc)

    async def ban_flagged_link(self, url: str, score: Score) -> None:
        """Ban `url` VirusTotal flagged: the link only, its whole site when it is
        the site's root (not on shared hosting)."""
        bans = self.link_bans()
        if bans is None:
            log.info("VirusTotal flagged %s: not banned: no LinkBans cog", defang_url(url))
            return
        try:
            ban = await bans.add(self.bot.db, url, source="virustotal", score=str(score))
        except Exception:
            log.exception("banning the flagged link %s failed", defang_url(url))
            return
        if ban is None:
            log.info("VirusTotal flagged %s: already banned", defang_url(url))
        else:
            log.info(
                "VirusTotal flagged %s: banned %s (%s)", defang_url(url), ban.label, ban.origin
            )

    async def on_unchecked_links(self, message: discord.Message, unchecked: UncheckedLinks) -> None:
        """Some of the member's new links aren't checked on VirusTotal now: a
        quiet report. Deferred ones (over the member's requests) are checked
        later, the message left up; given-up ones never are (`link_flood`).
        Links given up for being over MESSAGE_LINKS_MAX in the message remove
        it (WARN, as `too_many_links`): which ones are checked is in the
        poster's hands (decoys), so a link left unchecked must not stay up.
        Staff only get the report."""
        verdicts = []
        if unchecked.given_up:
            reason = (
                f"{len(unchecked.given_up)} link(s) never checked on VirusTotal: over "
                f"{MESSAGE_LINKS_MAX} new links in one message (too many to check)"
            )
            severity = Severity.LOW if self.staff_now(message) else Severity.WARN
            verdicts.append(Verdict(severity, reason, LINK_FLOOD, (message.id,)))
        if unchecked.evicted:
            reason = (
                f"{MEMBER_DEFERRED_MAX} of the member's links already wait for VirusTotal: "
                f"their {len(unchecked.evicted)} oldest given up, never checked (a flood of links?)"
            )
            verdicts.append(Verdict(Severity.LOW, reason, LINK_FLOOD, (message.id,)))
        if unchecked.deferred:
            vt = self.bot.config.virustotal
            days = DEFERRED_MAX_AGE.days
            reason = (
                f"{len(unchecked.deferred)} link(s) over the member's VirusTotal requests "
                f"({vt.member_lookups_per_hour} an hour, {vt.member_requests_per_day} a day): "
                f"the rest deferred, checked on VirusTotal later (given up after {days} days)"
            )
            verdicts.append(Verdict(Severity.LOW, reason, UNCHECKED_LINKS, (message.id,)))
        if not verdicts:
            return
        verdicts = judged(message, verdicts)
        planned = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        response = self.throttle.admit(message.author.id, planned, discord.utils.utcnow())
        await self.apply(message, verdicts, response)

    async def handled(self, action: str, user_id: int) -> None:
        """A moderator's report button acted on `user_id`: Unmute forgets their
        incidents, Ban drops their deferred link checks (and deletes the
        messages those leave unchecked)."""
        if action == "unmute":
            self.throttle.clear(user_id)
        elif action == "ban":
            await self.delete_unchecked_posts(user_id, await self.drop_link_checks(user_id))

    async def links_unchecked(self, message_ids: Iterable[int]) -> set[int]:
        """Those of `message_ids` with a link (or file) still waiting for its
        VirusTotal verdict (`LinkScanner.unchecked`); none with VirusTotal off."""
        if self.link_scanner is None:
            return set()
        return await self.link_scanner.unchecked(message_ids)

    async def drop_link_checks(self, user_id: int) -> dict[str, list[PostedLink]]:
        """A quarantined or banned member's deferred VirusTotal checks stop
        spending the quota (`LinkScanner.drop_member`): their posts no check
        covers any more, by link."""
        if self.link_scanner is None:
            return {}
        return await self.link_scanner.drop_member(user_id)

    async def delete_unchecked_posts(
        self,
        user_id: int,
        dropped: dict[str, list[PostedLink]],
        *,
        deleted: tuple[int, ...] = (),
    ) -> None:
        """Delete quarantined or banned `user_id`'s messages whose links
        `drop_link_checks` left unchecked (more variants of a bad link,
        likely), staff's kept and `deleted` (already deleted) skipped: quietly,
        one #mod-log line naming the links (defanged) instead."""
        unchecked: dict[int, tuple[PostedLink, list[str]]] = {}
        for url, posts in dropped.items():
            for post in posts:
                if not post.staff and post.message_id not in deleted:
                    unchecked.setdefault(post.message_id, (post, []))[1].append(url)
        gone: dict[int, list[str]] = {}
        for message_id, (post, urls) in sorted(unchecked.items()):
            if await self.delete_post(post):
                gone[message_id] = urls
        if not gone:
            return
        links = list(dict.fromkeys(u for urls in gone.values() for u in urls))
        shown = shown_links(links).replace("`", "")
        log.info(
            "deleted %d message(s) of member %s with links no longer checked: %s (%s)",
            len(gone),
            user_id,
            shown,
            ", ".join(f"message {i}" for i in gone),
        )
        line = (
            f"🧹 {len(gone)} message(s) of <@{user_id}> deleted: links VirusTotal "
            f"won't check now they're out: `{shown}`"
        )
        record(
            self.bot,
            "unchecked_links_deleted",
            line,
            user_id=user_id,
            message_ids=sorted(gone),
            links=[defang_url(u) for u in links],
        )

    async def delete_post(self, post: PostedLink) -> bool:
        """Delete the message of `post` (and the link fixer's reposts of it),
        quietly; whether it was there to delete."""
        targets = [(post.message_id, post.channel_id)]
        targets += await linkfix_store.posts_for(self.bot.db, [post.message_id])
        return post.message_id in await self.delete_targets(post, targets)

    async def delete_fixer_copies(self, post: PostedLink) -> None:
        """Delete the link fixer's copies (repost, reply) of `post`, quietly."""
        await self.delete_targets(
            post, await linkfix_store.posts_for(self.bot.db, [post.message_id])
        )

    async def delete_targets(self, post: PostedLink, targets: list[tuple[int, int]]) -> set[int]:
        """Delete `targets` (message id, channel id) of `post`'s guild,
        quietly; the ids deleted (not already gone)."""
        deleted: set[int] = set()
        for message_id, channel_id in targets:
            channel = await self.post_channel(replace(post, channel_id=channel_id))
            partial_message = getattr(channel, "get_partial_message", None)
            if partial_message is None:
                continue
            quiet_deletes.mark(self.bot, message_id)
            try:
                await partial_message(message_id).delete()
            except discord.NotFound:
                log.info("message %s already gone, not deleted", message_id)
                continue
            except discord.HTTPException as exc:
                log.warning("could not delete message %s: %s", message_id, exc)
                continue
            deleted.add(message_id)
        return deleted

    def on_virustotal_quota_spent(self, spent: SpentQuota) -> None:
        resets = spent.resets.isoformat()
        line = (
            f"⚠️ VirusTotal {spent.period} quota ({spent.limit} requests) spent: "
            f"link checks deferred until {resets} 00:00 UTC"
        )
        record(
            self.bot,
            "virustotal_quota",
            line,
            period=spent.period,
            limit=spent.limit,
            resets=resets,
        )

    def on_virustotal_given_up(self, given_up: dict[str, list[PostedLink]], why: str) -> None:
        """VirusTotal checks given up for good (`why`): their messages stay up,
        never checked, so one #mod-log line per batch names the links
        (defanged) and jumps to the messages for a moderator to look at."""
        posts = list({p.message_id: p for ps in given_up.values() for p in ps}.values())
        shown = shown_links(given_up).replace("`", "")
        jumps = [post_jump_url(p) for p in posts[:LINKS_SHOWN]]
        if len(posts) > LINKS_SHOWN:
            jumps.append(f"+{len(posts) - LINKS_SHOWN} more")
        line = (
            f"⚠️ VirusTotal gave up on {len(given_up)} link(s), never checked ({why}): "
            f"`{shown}`; {len(posts)} message(s) left up: {', '.join(jumps)}"
        )
        record(
            self.bot,
            "virustotal_given_up",
            line,
            reason=why,
            links=[defang_url(u) for u in given_up],
            message_ids=[p.message_id for p in posts],
            user_ids=sorted({p.author_id for p in posts}),
        )

    def on_virustotal_key_refused(self, status: int) -> None:
        """VirusTotal refuses the API key: no link gets a verdict until it is
        fixed (each check retried, then given up), so #mod-log hears it once."""
        line = (
            f"⚠️ VirusTotal refused the API key (HTTP {status}): links aren't checked "
            "until `[virustotal] api_key` is fixed"
        )
        record(self.bot, "virustotal_key", line, status=status)

    async def sniff_kinds(self, files: list[Any]) -> tuple[str, ...]:
        """What each attachment really is (filetypes.sniff of its first bytes),
        "" when unknown; () when nothing was fetched. Files whose name already
        says program/archive aren't fetched: their name is enough."""
        urls = [None if is_dangerous_name(a.filename) else getattr(a, "url", None) for a in files]
        if not any(urls):
            return ()

        async def kind(url: str | None) -> str:
            head = await self.fetcher.head(url) if url else None
            return sniff(head) if head else ""

        results = await asyncio.gather(*map(kind, urls), return_exceptions=True)
        return tuple(r if isinstance(r, str) else "" for r in results)

    async def apply(
        self, message: discord.Message, verdicts: list[Verdict], response: Response
    ) -> None:
        """Timeout first (stops the spree), then keep evidence (quarantine), then
        delete, then report."""
        problems = []
        if (
            response.should_timeout
            and isinstance(message.author, discord.Member)
            and not await self.time_out(message.author, response)
        ):
            problems.append("Timeout failed (missing permission?).")
        gathered = None
        if response.quarantine:  # download first: CDN links die with the messages
            gathered = await self.gather_evidence(message, response.delete_ids)
        # with a report, #mod-log needn't repost them; without one, it must
        await self.delete_messages(message, response.delete_ids, quiet=response.should_report)
        evidence = None
        if response.quarantine:  # encrypting is slow: only once the files are gone
            evidence = await self.pack_evidence(message, gathered)
            if evidence is None:
                problems.append("Could not keep the evidence (see the logs).")
        report_id = None
        if response.should_report:
            report_id = await self.post_report(message, verdicts, response, problems)
        if response.quarantine:
            await self.quarantine(message, response, report_id, evidence)
        if response.should_timeout:  # once per incident, not per message of a burst
            await self.notify(message, response)
        elif response.warn:
            await self.warn(message, response)

    async def time_out(self, member: discord.Member, response: Response) -> bool:
        """Time `member` out for `response`, unless a longer timeout (a
        quarantine's, a moderator's) already runs: never cut short. The audit
        log's reason names the detectors, not their reasons: those quote the
        flagged words, and #mod-log shows it unspoilered. False if refused."""
        duration = timedelta(minutes=response.timeout_minutes)
        if keeps_longer_timeout(member.timed_out_until, duration, discord.utils.utcnow()):
            log.info("member %s already timed out for longer: kept", member.id)
            return True
        reason = clip("Vezina auto-moderation: " + ", ".join(response.detectors), REASON_MAX)
        try:
            await member.timeout(duration, reason=reason)
        except discord.HTTPException as exc:
            log.warning("could not time out %s: %s", member.id, exc)
            return False
        return True

    async def warn(self, message: discord.Message, response: Response) -> None:
        """Tell the member why their message was removed, and about /feedback: by
        DM, else (DMs closed) a note in the channel that deletes itself."""
        if message.guild is None:
            return
        channel_name = getattr(message.channel, "mention", "a channel")
        text = warning_notice(message.guild.name, channel_name, response.detectors)
        try:
            await message.author.send(text)
            return
        except discord.HTTPException:
            pass
        try:
            await message.channel.send(
                f"{message.author.mention} {text}",
                delete_after=CHANNEL_WARNING_SECONDS,
                allowed_mentions=discord.AllowedMentions(users=[message.author]),
            )
        except discord.HTTPException:
            log.info("could not warn %s about a removed message", message.author.id)

    async def notify(self, message: discord.Message, response: Response) -> None:
        """Tell the member privately (DM) what Vezina did and about /feedback.
        Closed DMs are fine: the report still reaches the moderators."""
        if message.guild is None:
            return
        text = action_notice(
            message.guild.name,
            getattr(message.channel, "mention", "a channel"),
            response.detectors,
            response.timeout_minutes,
            len(response.delete_ids),
        )
        if text is None:
            return
        try:
            await message.author.send(text)
        except discord.HTTPException:
            log.info("could not DM %s about an auto-moderation action", message.author.id)

    async def delete_messages(
        self, message: discord.Message, ids: tuple[int, ...], *, quiet: bool
    ) -> None:
        """Delete these messages and the link fixer's reposts/replies of them (an
        earlier message of a burst may already have been reposted). `quiet`: a
        report covers them, so #mod-log leaves them out."""
        if message.guild is None:
            return
        targets = [(i, self.index.channel_of(i) or message.channel.id) for i in ids]
        targets += await linkfix_store.posts_for(self.bot.db, ids)
        for message_id, channel_id in targets:
            channel = message.guild.get_channel_or_thread(channel_id)
            if (
                channel is None
                and channel_id == message.channel.id
                and isinstance(message.channel, discord.Thread)
            ):
                channel = message.channel  # fetched: an archived thread isn't cached
            if not isinstance(channel, discord.abc.Messageable):
                continue
            if quiet:
                quiet_deletes.mark(self.bot, message_id)
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.NotFound:
                log.info("message %s already gone, not deleted", message_id)
            except discord.Forbidden:
                log.info("no permission to delete message %s", message_id)
            except discord.HTTPException as exc:
                log.warning("could not delete message %s: %s", message_id, exc)

    async def post_report(
        self,
        message: discord.Message,
        verdicts: list[Verdict],
        response: Response,
        problems: list[str],
    ) -> int | None:
        """Post the report to #mod-reports; returns its id (None: no channel)."""
        if message.guild is None:
            return None  # only guild messages are moderated
        # what was scanned: a forwarded message's text is in its snapshots, not content
        return await self.send_report(
            message.guild,
            message.author,
            verdicts,
            response,
            jump_url=message.jump_url,
            text=to_message_info(message).content,
            message_id=message.id,
            problems=problems,
        )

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
    ) -> int | None:
        """Post a report on `author` (what they wrote: `text`, at `jump_url`) to
        #mod-reports; returns its id (None: no channel). `title`: the report's
        own, when not about a message; `name_action`: what was done to a
        flagged name."""
        if response.severity is None:
            return None  # a report always has a severity
        channel = live_text_channel(guild, names.MOD_REPORTS)
        if channel is None:
            log.warning(
                "no #%s channel in %s; report for %s dropped", names.MOD_REPORTS, guild, author
            )
            return None
        content, mentions = None, NO_PINGS
        now = discord.utils.utcnow()
        # one moderator ping (every moderator role) per PING_SPACING across all
        # reports: N alt accounts posting at once mustn't mean N pings (later
        # reports still arrive). A security alert always pings.
        recent_ping = self.last_ping is not None and now - self.last_ping < PING_SPACING
        if response.quarantine:
            content = f"🚨 **Security alert**: {author.mention} quarantined"
        if response.ping_moderators and (response.quarantine or not recent_ping):
            self.last_ping = now
            roles = moderator_roles(guild, self.bot.config)
            if not roles:
                log.warning(
                    "no moderator role found (%r, IDs %s); report sent without ping",
                    self.bot.config.roles.moderator,
                    list(self.bot.config.roles.moderator_role_ids),
                )
            else:
                ping = " ".join(role.mention for role in roles)
                content = f"{ping} {content}" if content else ping
                mentions = discord.AllowedMentions(everyone=False, users=False, roles=roles)
        report_id = await create_report(
            self.bot.db, author.id, response.severity, "; ".join(response.reasons), message_id
        )
        embed = report_embed(author, verdicts, response, jump_url, text, report_id=report_id)
        if title is not None:
            embed.title = title
        if name_action:
            embed.add_field(name="Name", value=name_action, inline=False)
        if problems:
            embed.add_field(name="Problems", value="\n".join(problems), inline=False)
        try:
            await channel.send(
                content=content,
                embed=embed,
                allowed_mentions=mentions,
                view=report_view(response.severity, report_id, author.id),
            )
        except discord.HTTPException as exc:
            log.warning("could not post report #%s: %s", report_id, exc)
        return report_id

    async def _messages(self, message: discord.Message, ids: tuple[int, ...]) -> list[Any]:
        """`message` and the other messages named by `ids` that can still be
        read (the bot's message cache, else fetched), for evidence."""
        wanted = set(ids) - {message.id}
        found = {m.id: m for m in getattr(self.bot, "cached_messages", ()) if m.id in wanted}
        for message_id in sorted(wanted - found.keys()):
            channel_id = self.index.channel_of(message_id)
            if channel_id is None or message.guild is None:
                continue
            channel = message.guild.get_channel_or_thread(channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                continue
            with contextlib.suppress(discord.HTTPException):
                found[message_id] = await channel.fetch_message(message_id)
        return [message, *(found[i] for i in sorted(found))]

    async def gather_evidence(
        self, message: discord.Message, ids: tuple[int, ...]
    ) -> tuple[Any, int, list[str]] | None:
        """Download the files and gather the links of the messages about to be
        deleted (their CDN links die with them): (downloads, size limit, links).
        None if that failed."""
        if message.guild is None:
            return None
        try:
            messages = await self._messages(message, ids)
            files = [(a.filename, a.url, a.size) for m in messages for a in message_files(m)]
            links = [u for m in messages for u in unmask.extract_urls(to_message_info(m).content)]
            limit = zip_limit(message.guild.filesize_limit)  # nothing bigger is downloaded
            return await self.fetcher.download_all(files, keep=limit), limit, links
        except Exception:
            log.exception("could not collect quarantine evidence for %s", message.author.id)
            return None

    async def pack_evidence(
        self, message: discord.Message, gathered: tuple[Any, int, list[str]] | None
    ) -> Evidence | None:
        """The encrypted ZIP and listing (in a thread: ZipCrypto is pure Python)."""
        if gathered is None:
            return None
        try:
            return await asyncio.to_thread(build_evidence, *gathered)
        except Exception:
            log.exception("could not pack quarantine evidence for %s", message.author.id)
            return None

    async def quarantine(
        self,
        message: discord.Message,
        response: Response,
        report_id: int | None,
        evidence: Evidence | None,
    ) -> None:
        """Record the quarantine (renewed until a moderator ends it), post and
        save the evidence, log it; then delete the member's messages whose
        links are no longer checked (`delete_unchecked_posts`)."""
        author = message.author
        await quarantine.add(self.bot.db, author.id, report_id)
        dropped = await self.drop_link_checks(author.id)
        path = None
        if evidence is not None and evidence.zip_bytes is not None:
            path = await self.save_evidence(author.id, report_id, evidence.zip_bytes)
        if evidence is not None:
            await self.post_evidence(message, report_id, evidence)
        line = f"🚨 {author.mention} quarantined: {', '.join(response.detectors)}"
        files = [*(evidence.stored if evidence else ()), *(evidence.left_out if evidence else ())]
        record(
            self.bot,
            "quarantine",
            line,
            action="start",
            user_id=author.id,
            report_id=report_id,
            detectors=response.detectors,
            reasons=response.reasons,
            message_ids=response.delete_ids,
            files=[{"name": f.name, "size": f.size, "sha256": f.sha256} for f in files],
            links=list(evidence.links) if evidence else [],
            evidence_path=str(path) if path else None,
        )
        await self.delete_unchecked_posts(author.id, dropped, deleted=response.delete_ids)

    async def save_evidence(
        self, user_id: int, report_id: int | None, zip_bytes: bytes
    ) -> str | None:
        directory = evidence_dir(self.bot.config)
        if directory is None:
            return None
        stamp = discord.utils.utcnow().strftime("%Y%m%dT%H%M%S")
        name = f"{stamp}-report{report_id or 0}-{user_id}.zip"
        try:
            return str(await asyncio.to_thread(save, directory, name, zip_bytes))
        except OSError as exc:
            log.warning("could not save quarantine evidence %s: %s", name, exc)
            return None

    async def post_evidence(
        self, message: discord.Message, report_id: int | None, evidence: Evidence
    ) -> None:
        """The ZIP, file hashes and defanged links, in #mod-reports after the report."""
        guild = message.guild
        channel = guild and live_text_channel(guild, names.MOD_REPORTS)
        empty = evidence.zip_bytes is None and not evidence.left_out and not evidence.links
        if not channel or empty:
            return
        text = evidence_text(report_id, evidence)
        files = []
        if len(text) > MESSAGE_MAX:  # many links: the list goes in a text file
            files.append(discord.File(io.BytesIO(text.encode()), filename="evidence.txt"))
            text = text.split("\n", 1)[0] + " (list attached)"
        if evidence.zip_bytes is not None:
            name = f"evidence-{report_id or 0}.zip"
            files.append(discord.File(io.BytesIO(evidence.zip_bytes), filename=name))
        try:
            await channel.send(text, files=files, allowed_mentions=NO_PINGS)
            return
        except discord.HTTPException as exc:
            log.warning("could not post quarantine evidence: %s", exc)
        # e.g. the ZIP refused as too big: the hashes and links still go, as text
        posts = evidence_messages(report_id, evidence, MESSAGE_MAX, " (files not attached)")
        if len(posts) > EVIDENCE_POSTS_MAX:
            more = len(posts) - EVIDENCE_POSTS_MAX + 1
            posts = posts[: EVIDENCE_POSTS_MAX - 1]
            posts.append(f"(+{more} more message(s) of evidence: in the bot's journal)")
        for post in posts:
            try:
                await channel.send(post, allowed_mentions=NO_PINGS)
            except discord.HTTPException as exc:
                log.warning("could not post quarantine evidence text: %s", exc)
                return

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """A quarantined member who left and came back is muted again; a
        newcomer's display name is checked (`check_display_name`)."""
        if member.bot:
            return
        if await quarantine.is_quarantined(self.bot.db, member.id):
            await self.renew(member)
            line = f"🚨 {member.mention} rejoined: still quarantined"
            record(self.bot, "quarantine", line, action="rejoin", user_id=member.id)
        await self.check_display_name(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """A moderator lifting a quarantined member's timeout by hand ends the
        quarantine (otherwise the renewal would mute them again)."""
        if not before.is_timed_out() or after.is_timed_out():
            return
        if await quarantine.remove(self.bot.db, after.id):
            line = f"🔓 Quarantine of {after.mention} ended: timeout removed by hand"
            record(self.bot, "quarantine", line, action="end", user_id=after.id)

    def name_verdicts(
        self, user_id: int, text: str, surface_id: int, channel: Any = None
    ) -> list[Verdict]:
        """What the content detectors find in a name user `user_id` chose (a
        thread title, a nickname): no history (a name isn't a message), and at
        most HIGH: a name is never a clickable link, so never a quarantine."""
        info = MessageInfo(
            message_id=surface_id,
            author_id=user_id,
            channel_id=getattr(channel, "id", 0),
            content=text,
            attachment_filenames=(),
            created_at=discord.utils.utcnow(),
            account_created_at=discord.utils.snowflake_time(user_id),  # as User.created_at
            in_game_channel=in_game_channel(channel),
        )
        return capped(evaluate_edit(self.active_detectors(), info), NAME_SEVERITY_MAX)

    def moderated_member(self, member: Any) -> bool:
        """A member whose names are checked: not a bot, not staff."""
        return (
            isinstance(member, discord.Member)
            and not member.bot
            and not is_server_mod(member, self.bot.config)
        )

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        """A new thread's title, judged as its creator's."""
        owner = thread.guild.get_member(thread.owner_id)
        if owner is not None and self.moderated_member(owner):
            await self.check_thread_name(thread, owner, None)

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if before.name != after.name:
            await self.check_thread_rename(after, before.name)

    async def check_thread_rename(self, thread: discord.Thread, previous: str) -> None:
        """A renamed thread's title, judged as the renamer's (`thread_renamer`,
        read only for a title flagged as its owner's): a team mod's rename of
        a member's thread is theirs, staff's and bots' are skipped. When the
        audit log doesn't say who, the owner (skipped if staff, a bot or gone:
        likely their own rename) stands in but isn't punished: the title is
        taken away (WARN or worse) and reported (LOW), no one muted or told."""
        if not self.name_verdicts(thread.owner_id, thread.name, thread.id, thread):
            return
        renamer_id = await self.thread_renamer(thread)
        if renamer_id is None:
            owner = thread.guild.get_member(thread.owner_id)
            if owner is not None and self.moderated_member(owner):
                await self.check_thread_name(thread, owner, previous, attributed=False)
            return
        renamer = thread.guild.get_member(renamer_id)
        if renamer is not None and self.moderated_member(renamer):
            await self.check_thread_name(thread, renamer, previous)

    async def thread_renamer(self, thread: discord.Thread) -> int | None:
        """Who gave `thread` its title, from the audit log (the newest rename
        to it within RENAMER_LOOKBACK); None if it can't tell (no View Audit
        Log, or no such entry)."""
        since = discord.utils.utcnow() - RENAMER_LOOKBACK
        try:
            async for entry in thread.guild.audit_logs(
                limit=10, action=discord.AuditLogAction.thread_update
            ):
                if entry.created_at < since:
                    break
                target = getattr(entry.target, "id", None)
                if target == thread.id and getattr(entry.after, "name", None) == thread.name:
                    return entry.user_id
        except discord.HTTPException:
            log.info("could not read the audit log for a thread rename", exc_info=True)
        return None

    async def check_thread_name(
        self,
        thread: discord.Thread,
        member: discord.Member,
        previous: str | None,
        *,
        attributed: bool = True,
    ) -> None:
        """A thread's title (new, or renamed from `previous`), judged as
        `member`'s (who chose it; `attributed` False: only standing in):
        WARN or worse renames it back (or, with no clean title to go back to,
        to RENAMED_THREAD), HIGH also mutes them."""
        verdicts = self.name_verdicts(member.id, thread.name, thread.id, thread)
        if not verdicts:
            return
        if previous and self.name_verdicts(member.id, previous, thread.id, thread):
            previous = None  # never back to a flagged title: the rename would loop

        async def rename() -> str:
            await thread.edit(
                name=previous or RENAMED_THREAD, reason="Vezina auto-moderation: thread title"
            )
            return "Thread renamed back" if previous else f"Thread renamed to {RENAMED_THREAD!r}"

        whose = "your thread" if member.id == thread.owner_id else "the title you gave"
        await self.act_on_name(
            member,
            verdicts,
            surface="thread title",
            text=thread.name,
            jump_url=thread.jump_url,
            where=f"{whose} {thread.mention}",
            remove=rename,
            attributed=attributed,
        )

    @commands.Cog.listener("on_member_update")
    async def check_nickname(self, before: discord.Member, after: discord.Member) -> None:
        """A name shown anew: a new nickname, or the display name back on show
        when the nickname is cleared (`check_display_name`)."""
        if after.display_name != before.display_name:
            await self.check_display_name(after)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        """A new global display name (or username), shown in the server for a
        member without a nickname (`check_display_name`)."""
        if before.display_name == after.display_name:
            return
        guild = main_guild(self.bot)
        member = guild.get_member(after.id) if guild is not None else None
        if member is not None and not member.nick:
            await self.check_display_name(member)

    async def check_display_name(self, member: discord.Member) -> None:
        """`member`'s name as the server shows it: their nickname, else their
        global display name (else username). WARN or worse takes it away (the
        nickname reset; with none, the name hidden behind the nickname
        RENAMED_MEMBER), HIGH also mutes the member."""
        name, nick = member.display_name, member.nick
        if not name or not self.moderated_member(member):
            return
        verdicts = self.name_verdicts(member.id, name, member.id)
        if not verdicts:
            return
        surface = "nickname" if nick else "display name"

        async def take_away() -> str:
            await member.edit(
                nick=None if nick else RENAMED_MEMBER, reason=f"Vezina auto-moderation: {surface}"
            )
            return "Nickname reset" if nick else f"Nickname set to {RENAMED_MEMBER!r}"

        await self.act_on_name(
            member,
            verdicts,
            surface=surface,
            text=name,
            jump_url=f"https://discord.com/users/{member.id}",
            where="your nickname" if nick else "your display name here",
            remove=take_away,
        )

    async def act_on_name(
        self,
        member: discord.Member,
        verdicts: list[Verdict],
        *,
        surface: str,
        text: str,
        jump_url: str,
        where: str,
        remove: Callable[[], Awaitable[str]],
        attributed: bool = True,
    ) -> None:
        """The message policy applied to a name: HIGH mutes, WARN or worse takes
        the name away (`remove`, in place of deleting a message), every verdict
        is reported (throttled like messages), the member told by DM.
        `attributed` False: who chose the name is unknown, `member` only
        stands in: the name is taken away and reported (LOW), no one muted
        or told."""
        removing = any(v.severity >= Severity.WARN for v in verdicts)
        if not attributed:
            verdicts = capped(verdicts, Severity.LOW)
        planned = plan_response(verdicts, self.bot.config.moderation.timeout_minutes)
        response = self.throttle.admit(member.id, planned, discord.utils.utcnow())
        response = replace(response, delete_ids=())  # no message: the name is changed instead
        problems: list[str] = []
        if response.should_timeout and not await self.time_out(member, response):
            problems.append("Timeout failed (missing permission?).")
        done = None
        if removing:
            try:
                done = await remove()
            except discord.HTTPException as exc:
                log.warning("could not change the %s of %s: %s", surface, member.id, exc)
                problems.append(f"Could not change the {surface} (missing permission?).")
        actions = ["timeout"] if response.should_timeout else []
        actions += [done.lower()] if done else []
        actions += ["report"] if response.should_report else []
        log.info(
            "%s of member %s flagged (%s) -> %s",
            surface,
            member.id,
            ", ".join(response.detectors),
            ", ".join(actions) or "nothing (repeat)",
        )
        if response.should_report:
            await self.send_report(
                member.guild,
                member,
                verdicts,
                response,
                jump_url=jump_url,
                text=text,
                message_id=None,
                problems=problems,
                title=f"{surface.capitalize()} flagged",
                name_action=done if attributed else f"{done or 'Left as is'}; {UNKNOWN_NAMER}",
            )
        did = []  # told once per incident: a throttled repeat neither warns nor mutes
        if done and (response.warn or response.should_timeout):
            did.append(f"changed {where}")
        if response.should_timeout:
            did.append(f"muted you for {response.timeout_minutes} min")
        if did:
            await self.dm_member(member, name_notice(member.guild.name, did, response.detectors))

    async def dm_member(self, member: discord.Member, text: str) -> None:
        try:
            await member.send(text)
        except discord.HTTPException:
            log.info("could not DM %s about an auto-moderation action", member.id)

    async def renew(self, member: discord.Member) -> None:
        try:
            await member.timeout(
                timedelta(minutes=QUARANTINE_MINUTES),
                reason="Vezina quarantine: muted until a moderator acts on the report",
            )
        except discord.HTTPException as exc:
            log.warning("could not renew the quarantine of %s: %s", member.id, exc)

    @tasks.loop(hours=1)
    @survive
    async def renew_quarantines(self) -> None:
        """Keep quarantined members' timeouts from running out (28 days at most)."""
        guild = main_guild(self.bot)
        if guild is None:
            return
        now = discord.utils.utcnow()
        for user_id in sorted(await quarantine.quarantined_ids(self.bot.db)):
            member = guild.get_member(user_id)
            if member is None or not quarantine.needs_renewal(member.timed_out_until, now):
                continue
            # read again: an Unmute since the list was read would be undone
            if await quarantine.is_quarantined(self.bot.db, user_id):
                await self.renew(member)

    @renew_quarantines.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    @survive
    async def prune(self) -> None:
        now = discord.utils.utcnow()
        self.history.prune(now)
        self.throttle.prune(now)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Moderation(bot))
