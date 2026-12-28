"""Explicit command-line operations for credential policies and audit retention."""
from __future__ import annotations

import argparse
import os
from getpass import getpass
from pathlib import Path
from typing import Sequence
from uuid import uuid4

from .authorization import CredentialAuthorizationRequest, CredentialAuthorizer
from .leases import CredentialLeaseRegistry
from .lifecycle_manager import CredentialLifecycleManager
from .providers import OSCredentialStoreProvider, CredentialProviderError
from .references import CredentialReference
from .scope import CredentialProviderRegistry
from .state import CredentialIdentity, CredentialLifecycleStorage

from .audit_storage import (
    CredentialAuditStorage,
    CredentialAuditStorageError,
)
from .policy_config import (
    CredentialAuthorizationError,
    load_credential_policies,
)
from integrations.local_model_endpoint import LocalModelDiscoveryError, LocalOpenAIModelDiscovery

from .retention import (
    CredentialAuditRetentionError,
    archive_eligible_audit_events,
    load_retention_policy,
)





def _local_model_lifecycle_components(provider):
    base = Path(
        os.environ.get("LOCALAPPDATA")
        or (Path.home() / ".local" / "share")
    ) / "Frankenstein" / "credentials"
    policy_path = Path(os.environ.get(
        "FRANKENSTEIN_CREDENTIAL_POLICY_PATH",
        Path(__file__).resolve().parents[2] / "config" / "credential-authorization-policy.json",
    ))
    lifecycle_directory = Path(os.environ.get(
        "FRANKENSTEIN_CREDENTIAL_LIFECYCLE_DIR",
        base / "lifecycle",
    ))
    audit_directory = Path(os.environ.get(
        "FRANKENSTEIN_CREDENTIAL_AUDIT_DIR",
        base / "audit",
    ))
    policies = load_credential_policies(policy_path)
    authorizer = CredentialAuthorizer(**policies)
    lifecycle_storage = CredentialLifecycleStorage(
        lifecycle_directory,
        permitted_scope="user-global",
    )
    audit_storage = CredentialAuditStorage(
        audit_directory,
        scope="user-global",
    )
    lease_registry = CredentialLeaseRegistry()
    provider_registry = CredentialProviderRegistry((provider,))
    manager = CredentialLifecycleManager(
        storage=lifecycle_storage,
        authorizer=authorizer,
        provider_registry=provider_registry,
        lease_registry=lease_registry,
        audit_storage=audit_storage,
    )
    return lifecycle_storage, manager, authorizer


def _local_model_lifecycle_request(operation: str) -> CredentialAuthorizationRequest:
    return CredentialAuthorizationRequest(
        credential_id="local-model-api-key",
        execution_id=uuid4().hex,
        role="operator",
        harness="frankenstein",
        operation=operation,
        requester_id="frankenstein-local",
        requester_kind="human",
        project_id="frankenstein-system",
        task_id="database-bootstrap",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frankenstein-credentials",
        description="Validate credential policies and explicitly archive audit events.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    local_model = commands.add_parser(
        "local-model", help="Manage the shared local-model API credential in the native OS store."
    )
    local_model_actions = local_model.add_subparsers(dest="local_model_action", required=True)
    local_model_actions.add_parser("set", help="Securely prompt for and store or replace the local-model API key.")
    local_model_actions.add_parser("status", help="Check whether the local-model API key is configured.")
    local_model_actions.add_parser("revoke", help="Delete the local-model API key from the native OS store.")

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

    if args.command == "local-model":
        reference = CredentialReference(
            id="local-model-api-key", scope="user-global",
            provider="os_credential_store", key="local-model-api-key",
            type="api_key", metadata={"description": "Shared local model endpoint API key"},
        )
        identity = CredentialIdentity("user-global", "local-model-api-key")
        try:
            provider = OSCredentialStoreProvider()
            if args.local_model_action == "status":
                base = Path(
                    os.environ.get("LOCALAPPDATA")
                    or (Path.home() / ".local" / "share")
                ) / "Frankenstein" / "credentials"
                lifecycle_directory = Path(os.environ.get(
                    "FRANKENSTEIN_CREDENTIAL_LIFECYCLE_DIR",
                    base / "lifecycle",
                ))
                lifecycle_storage = CredentialLifecycleStorage(
                    lifecycle_directory,
                    permitted_scope="user-global",
                )
                record = lifecycle_storage.get(identity)
                credential_value = None
                try:
                    credential_value = provider.resolve(reference)
                    provider_present = True
                except CredentialProviderError:
                    provider_present = False
                if record is not None and record.status == "revoked":
                    print("Local-model API key: revoked (not available to inference)")
                elif not provider_present:
                    print("Local-model API key: not configured")
                    return 1
                elif record is None:
                    print("Local-model API key: configured (value hidden; lifecycle registration pending)")
                else:
                    print("Local-model API key: configured (value hidden; lifecycle active)")
                if provider_present and record is not None and record.status == "active":
                    try:
                        selected = LocalOpenAIModelDiscovery(
                            host=os.environ.get("FRANKENSTEIN_LOCAL_MODEL_HOST", "127.0.0.1"),
                            port=int(os.environ.get("FRANKENSTEIN_LOCAL_MODEL_PORT", "49994")),
                        ).discover(
                            credential_value.reveal(),
                            preferred_model_id=os.environ.get("FRANKENSTEIN_LOCAL_MODEL_ID"),
                        )
                        print(f"Active local model: {selected.descriptor.identifier}")
                    except (LocalModelDiscoveryError, ValueError):
                        print("Active local model: unavailable or ambiguous (check the local endpoint)")
                    finally:
                        credential_value = None
                elif provider_present:
                    print("Active local model: not checked (credential lifecycle is not active)")
                return 0

            lifecycle_storage, manager, authorizer = _local_model_lifecycle_components(provider)
            record = lifecycle_storage.get(identity)

            if args.local_model_action == "set":
                first = getpass("Local-model API key: ")
                second = getpass("Confirm API key: ")
                if not first or first != second:
                    print("Credential was not changed: values were empty or did not match.")
                    return 1
                if record is None:
                    request = _local_model_lifecycle_request("initialize")
                    if not authorizer.authorize(request).authorized:
                        raise CredentialAuthorizationError("Local-model credential initialization was denied.")
                    provider.set(reference, first)
                    try:
                        manager.initialize(
                            reference,
                            request,
                        )
                    except Exception:
                        try:
                            provider.delete(reference)
                        except Exception:
                            pass
                        raise
                elif record.status == "active":
                    manager.rotate(
                        reference,
                        first,
                        _local_model_lifecycle_request("rotate"),
                    )
                else:
                    request = _local_model_lifecycle_request("restore")
                    if not authorizer.authorize(request).authorized:
                        raise CredentialAuthorizationError("Local-model credential restoration was denied.")
                    provider.set(reference, first)
                    try:
                        manager.restore(
                            reference,
                            request,
                        )
                    except Exception:
                        try:
                            provider.delete(reference)
                        except Exception:
                            pass
                        raise
                print("Local-model API key stored in the native OS credential store and lifecycle-managed.")
                return 0

            if args.local_model_action == "revoke":
                try:
                    provider.resolve(reference)
                    provider_present = True
                except CredentialProviderError:
                    provider_present = False
                if record is None and not provider_present:
                    print("Local-model API key: not configured")
                    return 0
                if record is None:
                    request = _local_model_lifecycle_request("initialize")
                    delete_request = _local_model_lifecycle_request("delete_provider_entry")
                    if (
                        not authorizer.authorize(request).authorized
                        or not authorizer.authorize(delete_request).authorized
                    ):
                        raise CredentialAuthorizationError("Local-model credential revocation was denied.")
                    manager.initialize(reference, request)
                if provider_present:
                    manager.delete_provider_entry(
                        reference,
                        _local_model_lifecycle_request("delete_provider_entry"),
                    )
                elif record is not None and record.status == "active":
                    manager.revoke(
                        reference,
                        _local_model_lifecycle_request("revoke"),
                    )
                print("Local-model API key revoked; active credential leases are invalidated.")
                return 0
        except Exception:
            print("Local-model credential operation failed; no credential value was displayed.")
            return 1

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
