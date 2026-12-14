from utils.ssl_setup import configure_ssl

configure_ssl()

import sys

from dependency_check import dependency_message
from dependency_check import missing_dependencies
from logging_config import setup_logging


def main() -> None:
    """Command-line entry point."""
    missing = missing_dependencies()

    if missing:
        sys.stderr.write(dependency_message(missing) + "\n")
        return

    from services.weekly_report import generate_weekly

    setup_logging()
    generate_weekly()


if __name__ == "__main__":
    main()
