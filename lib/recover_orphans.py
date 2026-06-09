"""Standalone CLI to recover orphan session logs into session_history.db.

Usage:
    python -m lib.recover_orphans [--db path] [--logs path] [--dry-run]

Scans the logs directory for session JSONL files that aren't tracked in the
session history DB, extracts metadata from their contents, and backfills them.
Safe to run multiple times — deduplicates by file path and session_id.
"""

from __future__ import annotations

import argparse
import logging

from lib.config import PROJECT_ROOT, load_config
from lib.session_history import init_session_db, recover_orphan_logs


def main() -> None:
    config = load_config()
    parser = argparse.ArgumentParser(
        description="Recover orphan session logs into session_history.db",
    )
    parser.add_argument(
        "--db",
        default=str(config.memory_path / "session_history.db"),
        help="Path to session_history.db (default: <memory_path>/session_history.db)",
    )
    parser.add_argument(
        "--logs",
        default=str(PROJECT_ROOT / "logs"),
        help="Path to logs directory (default: logs/)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be recovered without writing to the DB",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.dry_run else logging.INFO,
        format="%(message)s",
    )
    logger = logging.getLogger("recover_orphans")

    init_session_db(args.db)
    recovered = recover_orphan_logs(
        args.db, args.logs, logger=logger, dry_run=args.dry_run,
    )
    action = "Would recover" if args.dry_run else "Recovered"
    print(f"\n{action} {recovered} orphan session(s).")


if __name__ == "__main__":
    main()
