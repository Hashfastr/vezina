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
