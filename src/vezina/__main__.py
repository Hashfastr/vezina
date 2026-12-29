"""Entry point: `python -m vezina [config.toml]`."""

from __future__ import annotations

import asyncio
import os
import sys

from vezina import logs
from vezina.bot import Vezina, serve
from vezina.config import load_config


def main() -> None:
    # everything the bot writes (database, modlog.jsonl, evidence ZIPs, team GIFs)
    # holds private data: owner-only, in the container too (systemd: UMask=0077)
    os.umask(0o077)
    config = load_config(sys.argv[1] if len(sys.argv) > 1 else "config.toml")
    logs.configure(config.bot.log_level, config.web.public_url)
    if not config.token:
        sys.exit("DISCORD_TOKEN is not set")
    asyncio.run(serve(Vezina(config), config.token))


if __name__ == "__main__":
    main()
