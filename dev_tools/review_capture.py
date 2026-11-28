"""Inspect or reconcile a capture receipt from the owning node's private journal."""

import argparse
import json
from pathlib import Path
import re
import sqlite3

from utils.observation import OBSERVATION_ID
from web.observation_capture import CaptureConflict, CaptureJournal


TOKEN = re.compile(r"[a-f0-9]{32}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path, help="Existing private journal directory")
    parser.add_argument("--node-id", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("pending", help="List locally retained pending captures for this node")
    review = actions.add_parser("review", help="Verify a pending capture's on-disk outcome")
    review.add_argument("token")
    review.add_argument("--close-unverified", metavar="NOTE", help="Record a local review and close an unverifiable request")
    args = parser.parse_args()
    if not OBSERVATION_ID.fullmatch(args.node_id) or (
        args.action == "review" and not TOKEN.fullmatch(args.token)
    ):
        parser.error("Invalid node ID or journal token")
    if not (args.journal / "requests.sqlite").is_file():
        parser.error("The selected directory does not contain a capture journal")
    try:
        journal = CaptureJournal(args.journal)
        result = (
            journal.pending(args.node_id) if args.action == "pending"
            else journal.review_local(args.node_id, args.token, close_note=args.close_unverified)
        )
    except CaptureConflict as error:
        parser.exit(1, f"{error.code} {error}\n")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
