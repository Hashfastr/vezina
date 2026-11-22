"""Entry point: `python -m vezina [config.toml]`."""

from __future__ import annotations

import logging
import sys

from vezina.bot import Vezina
from vezina.config import load_config


def main() -> None:
    config = load_config(sys.argv[1] if len(sys.argv) > 1 else "config.toml")
    logging.basicConfig(
        level=config.bot.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not config.token:
        sys.exit("DISCORD_TOKEN is not set")
    Vezina(config).run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
