"""Provide command-line entry points for the Zotero Integration Agent."""

import argparse
import logging
from logging.handlers import RotatingFileHandler

from zotero_integration_agent.config import Settings, default_settings
from zotero_integration_agent.processor import (
    initialise,
    requeue_eligible_needs,
    run_forever,
    run_once,
)


def main() -> None:
    """Run requested integration-agent command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("init", "requeue-eligible-needs", "run", "run-once"),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report maintenance changes without updating Zotero",
    )
    arguments = parser.parse_args()
    settings = default_settings()
    if arguments.command == "init":
        print(initialise(settings))
        return
    logger = _logger(settings)
    if arguments.command == "run":
        run_forever(settings, logger)
        return
    if arguments.command == "requeue-eligible-needs":
        print(requeue_eligible_needs(settings, logger, dry_run=arguments.dry_run))
        return
    print(run_once(settings, logger))


def _logger(settings: Settings) -> logging.Logger:
    """Create rotating local application logger.

    :param settings: local integration-agent settings
    :returns: configured logger
    """
    settings.support_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("zotero-integration-agent")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    handler = RotatingFileHandler(settings.log_path, maxBytes=1_000_000, backupCount=5)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


if __name__ == "__main__":
    main()
