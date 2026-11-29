from unittest.mock import AsyncMock, MagicMock, patch

import discord

from vezina.services import webhooks

URL = "https://discord.com/api/webhooks/1/token"


async def test_send_webhook_uses_session():
    hook = MagicMock(send=AsyncMock())
    session = object()
    embed = discord.Embed(title="t")
    with patch.object(discord.Webhook, "from_url", return_value=hook) as from_url:
        await webhooks.send_webhook(session, URL, embed=embed)
    from_url.assert_called_once_with(URL, session=session)
    hook.send.assert_awaited_once_with(username="Vezina", embed=embed)


async def test_send_webhook_uses_client():
    hook = MagicMock(send=AsyncMock())
    client = MagicMock(spec=discord.Client)
    with patch.object(discord.Webhook, "from_url", return_value=hook) as from_url:
        await webhooks.send_webhook(client, URL, content="hi", username="X", avatar_url="a")
    from_url.assert_called_once_with(URL, client=client)
    hook.send.assert_awaited_once_with(username="X", content="hi", avatar_url="a")


async def test_delete_webhook_ignores_not_found():
    gone = discord.NotFound(MagicMock(status=404), "gone")
    hook = MagicMock(delete=AsyncMock(side_effect=gone))
    with patch.object(discord.Webhook, "from_url", return_value=hook):
        await webhooks.delete_webhook(object(), URL, reason="r")
    hook.delete.assert_awaited_once_with(reason="r")


async def test_send_webhook_wait_returns_message():
    msg = MagicMock(id=7)
    hook = MagicMock(send=AsyncMock(return_value=msg))
    with patch.object(discord.Webhook, "from_url", return_value=hook):
        assert await webhooks.send_webhook(object(), URL, content="x", wait=True) is msg
    hook.send.assert_awaited_once_with(username="Vezina", content="x", wait=True)


async def test_edit_webhook_message():
    hook = MagicMock(edit_message=AsyncMock())
    embed = discord.Embed(title="t")
    with patch.object(discord.Webhook, "from_url", return_value=hook):
        await webhooks.edit_webhook_message(object(), URL, 7, embed=embed)
    hook.edit_message.assert_awaited_once_with(7, embed=embed)


async def test_send_and_edit_with_file():
    hook = MagicMock(send=AsyncMock(), edit_message=AsyncMock())
    embed, file = discord.Embed(title="t"), MagicMock(spec=discord.File)
    with patch.object(discord.Webhook, "from_url", return_value=hook):
        await webhooks.send_webhook(object(), URL, embed=embed, file=file)
        await webhooks.edit_webhook_message(object(), URL, 7, embed=embed, file=file)
    hook.send.assert_awaited_once_with(username="Vezina", embed=embed, file=file)
    hook.edit_message.assert_awaited_once_with(7, embed=embed, attachments=[file])


async def test_edit_can_drop_files():
    hook = MagicMock(edit_message=AsyncMock())
    embed = discord.Embed(title="t")
    with patch.object(discord.Webhook, "from_url", return_value=hook):
        await webhooks.edit_webhook_message(object(), URL, 7, embed=embed, drop_files=True)
    hook.edit_message.assert_awaited_once_with(7, embed=embed, attachments=[])


async def test_channel_webhook_reused_for_its_channel_only(db):
    from types import SimpleNamespace

    made = iter(["https://discord.com/api/webhooks/1/a", "https://discord.com/api/webhooks/2/b"])

    def channel(cid):
        create = AsyncMock(side_effect=lambda **kw: SimpleNamespace(url=next(made)))
        return SimpleNamespace(id=cid, create_webhook=create)

    first = channel(10)
    url = await webhooks.channel_webhook(db, "hook", first, "r")
    assert await webhooks.channel_webhook(db, "hook", first, "r") == url
    first.create_webhook.assert_awaited_once_with(name="Vezina", reason="r")
    # a new channel under the same name (the old one archived): a fresh webhook
    second = channel(11)
    assert await webhooks.channel_webhook(db, "hook", second, "r") != url
    second.create_webhook.assert_awaited_once()


async def test_channel_webhook_replaces_a_legacy_plain_url(db):
    from types import SimpleNamespace

    await db.kv_set("hook", "https://discord.com/api/webhooks/9/old")
    new = SimpleNamespace(url="https://discord.com/api/webhooks/1/new")
    ch = SimpleNamespace(id=10, create_webhook=AsyncMock(return_value=new))
    assert await webhooks.channel_webhook(db, "hook", ch, "r") == new.url


async def test_forget_channel_webhook_makes_a_new_one_next_time(db):
    from types import SimpleNamespace

    made = iter(["https://discord.com/api/webhooks/1/a", "https://discord.com/api/webhooks/2/b"])
    ch = SimpleNamespace(
        id=10, create_webhook=AsyncMock(side_effect=lambda **kw: SimpleNamespace(url=next(made)))
    )
    first = await webhooks.channel_webhook(db, "hook", ch, "r")
    await webhooks.forget_channel_webhook(db, "hook")
    assert await db.kv_get("hook") is None
    assert await webhooks.channel_webhook(db, "hook", ch, "r") != first
    await webhooks.forget_channel_webhook(db, "missing")  # nothing stored: fine


def test_member_webhook_name():
    assert webhooks.member_webhook_name("  Kuz  ", " (moved)") == "Kuz (moved)"
    assert webhooks.member_webhook_name("", " (moved)") == "member (moved)"
    name = webhooks.member_webhook_name("Discord Clyde fan", " (moved)")
    assert "discord" not in name.lower() and "clyde" not in name.lower()
    assert name.replace("​", "") == "Discord Clyde fan (moved)"
    assert webhooks.member_webhook_name("x" * 100, " (moved)").endswith(" (moved)")
    assert len(webhooks.member_webhook_name("x" * 100, " (moved)")) == 80
