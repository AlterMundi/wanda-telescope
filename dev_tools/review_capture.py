"""Inspect, reconcile or select a capture from the owning node's private journal."""

import argparse
import json
from pathlib import Path
import sqlite3

from PIL import Image

from utils.observation import OBSERVATION_ID, SHA256_HEX
from web.observation_capture import CaptureConflict, CaptureJournal, WORKSPACE_TOKEN


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path, help="Existing private journal directory")
    parser.add_argument("--node-id", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("pending", help="List locally retained pending captures for this node")
    review = actions.add_parser("review", help="Verify a pending capture's on-disk outcome")
    review.add_argument("token")
    review.add_argument("--close-unverified", metavar="NOTE", help="Record a local review and close an unverifiable request")
    actions.add_parser("selected", help="Show the node's current journal selection")
    select = actions.add_parser("select", help="Select a completed observation by revision")
    select.add_argument("revision", help="Completed observation SHA-256, or 'startup' to restore the startup archive")
    select.add_argument("--expected", required=True, help="Current selection SHA-256, or 'startup'")
    select.add_argument("--provenance", choices=("physical", "simulated"))
    args = parser.parse_args()
    if not OBSERVATION_ID.fullmatch(args.node_id) or (
        args.action == "review" and not WORKSPACE_TOKEN.fullmatch(args.token)
    ):
        parser.error("Invalid node ID or journal token")
    if args.action == "select" and any(
        value != "startup" and not SHA256_HEX.fullmatch(value) for value in (args.revision, args.expected)
    ):
        parser.error("Expected exact revisions or 'startup'")
    if not (args.journal / "requests.sqlite").is_file():
        parser.error("The selected directory does not contain a capture journal")
    try:
        journal = CaptureJournal(args.journal)
        if args.action == "pending":
            result = journal.pending(args.node_id)
        elif args.action == "review":
            result = journal.review_local(args.node_id, args.token, close_note=args.close_unverified)
        elif args.action == "selected":
            picked = journal.selected_archive(args.node_id)
            result = {"node_id": args.node_id, "state": "startup_archive"}
            if picked is not None:
                result.update(state="selected", observation_revision=picked[1])
        else:
            result = journal.select_archive(
                args.node_id, None if args.revision == "startup" else args.revision,
                expected=None if args.expected == "startup" else args.expected, provenance=args.provenance,
            )
    except CaptureConflict as error:
        parser.exit(1, f"{error.code} {error}\n")
    except (OSError, ValueError, sqlite3.Error, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
