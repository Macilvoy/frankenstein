"""Explicit command-line operations for credential policies and audit retention."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from .audit_storage import (
    CredentialAuditStorage,
    CredentialAuditStorageError,
)
from .policy_config import (
    CredentialAuthorizationError,
    load_credential_policies,
)
from .retention import (
    CredentialAuditRetentionError,
    archive_eligible_audit_events,
    load_retention_policy,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frankenstein-credentials",
        description="Validate credential policies and explicitly archive audit events.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    policy = commands.add_parser(
        "validate-policy",
        help="Validate the four-layer credential authorization policy.",
    )
    policy.add_argument("--policy", required=True, type=Path)

    retention = commands.add_parser(
        "validate-retention",
        help="Validate the credential audit retention policy.",
    )
    retention.add_argument("--policy", required=True, type=Path)

    archive = commands.add_parser(
        "archive-audit",
        help="Explicitly archive eligible events from one audit store.",
    )
    archive.add_argument("--policy", required=True, type=Path)
    archive.add_argument("--audit-dir", required=True, type=Path)
    archive.add_argument(
        "--scope",
        required=True,
        choices=("user-global", "project"),
    )
    archive.add_argument("--owner-id")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    if args.command == "validate-policy":
        try:
            load_credential_policies(args.policy)
        except CredentialAuthorizationError as exc:
            print(f"Policy validation failed: {exc}")
            return 1
        print("Credential authorization policy is valid.")
        return 0

    if args.command == "validate-retention":
        try:
            load_retention_policy(args.policy)
        except CredentialAuditRetentionError as exc:
            print(f"Retention policy validation failed: {exc}")
            return 1
        print("Credential audit retention policy is valid.")
        return 0

    if args.command == "archive-audit":
        if args.scope == "project" and not args.owner_id:
            parser.error("--owner-id is required for project scope.")
        if args.scope == "user-global" and args.owner_id is not None:
            parser.error("--owner-id is not permitted for user-global scope.")

        try:
            policy = load_retention_policy(args.policy)
            storage = CredentialAuditStorage(
                args.audit_dir,
                scope=args.scope,
                owner_id=args.owner_id,
            )
            archived = archive_eligible_audit_events(storage, policy)
        except (
            CredentialAuditRetentionError,
            CredentialAuditStorageError,
            OSError,
            ValueError,
        ) as exc:
            print(f"Audit archival failed: {exc}")
            return 1

        print(f"Archived {len(archived)} audit event(s).")
        print("Audit archives are retained indefinitely; deletion is disabled.")
        return 0

    parser.error("Unsupported command.")
    return 2
