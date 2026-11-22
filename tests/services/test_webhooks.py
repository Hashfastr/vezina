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
