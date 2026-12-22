"""Read-only coordinator for Windows provisioning recovery assessment."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True, slots=True)
class ProvisioningResourceObservation:
    """Caller-supplied value tied to a stable identity and evidence source."""

    resource_id: str
    resource_identity: str
    value: str
    evidence_source: str


class WindowsDirectoryAclObservationSource:
    """Collect a directory identity and DACL from one read-only native handle.

    The returned identity is derived from the open handle's volume serial and
    file index. No path-based metadata or security query is performed.
    """

    EVIDENCE_SOURCE = "windows_directory_handle:dacl"

    def __init__(self, adapter) -> None:
        required = (
            "handle_identity",
            "handle_is_directory",
            "handle_is_reparse_point",
            "read_handle_dacl_sddl",
            "open_directory_root",
            "open_directory_child",
            "open_directory_child_readonly",
        )
        if any(not callable(getattr(adapter, name, None)) for name in required):
            raise ValueError("A Windows handle ACL adapter is required.")
        self._adapter = adapter

    def observe(self, resource_id: str, path: Path) -> ProvisioningResourceObservation:
        from integrations.windows_acl import WindowsAclError
        from integrations.windows_acl_handles import open_directory_anchored

        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ValueError("A non-empty resource ID is required.")
        handle = open_directory_anchored(path, self._adapter, read_only=True)
        try:
            if not self._adapter.handle_is_directory(handle):
                raise WindowsAclError("Observed resource handle is not a directory.")
            if self._adapter.handle_is_reparse_point(handle):
                raise WindowsAclError("Observed resource handle is a reparse point.")
            before = self._adapter.handle_identity(handle)
            value = self._adapter.read_handle_dacl_sddl(handle)
            after = self._adapter.handle_identity(handle)
            if before != after:
                raise WindowsAclError("Resource identity changed during DACL observation.")
            identity = f"windows:{before.volume_serial:08x}:{before.file_index:016x}"
            return ProvisioningResourceObservation(
                resource_id=resource_id,
                resource_identity=identity,
                value=value,
                evidence_source=self.EVIDENCE_SOURCE,
            )
        finally:
            handle.close()


@dataclass(frozen=True, slots=True)
class ProvisioningResourceAssessment:
    resource_id: str
    status: str
    previous_value: str
    desired_value: str
    observed_value: str | None
    apply_recorded: bool
    verification_recorded: bool
    restoration_recorded: bool
    expected_identity: str | None
    observed_identity: str | None
    evidence_source: str | None
    identity_matched: bool


@dataclass(frozen=True, slots=True)
class ProvisioningRecoveryReport:
    transaction_id: str
    transaction_status: str
    resources: tuple[ProvisioningResourceAssessment, ...]
    event_count: int
    automatic_recovery_performed: bool = False
    mutation_authorized: bool = False


class WindowsProvisioningRecoveryCoordinator:
    """Build an operator report; it has no resource mutation capabilities."""

    def __init__(
        self,
        transaction_session,
        *,
        expected_identities: Mapping[str, str],
        directory_observation_source: WindowsDirectoryAclObservationSource | None = None,
    ) -> None:
        if not callable(getattr(transaction_session, "recovery_snapshot", None)):
            raise ValueError("A verified read-only provisioning transaction session is required.")
        if not isinstance(expected_identities, Mapping) or not expected_identities:
            raise ValueError("Reviewed expected resource identities are required.")
        if any(
            not isinstance(key, str) or not key.strip()
            or not isinstance(value, str) or not value.strip()
            for key, value in expected_identities.items()
        ):
            raise ValueError("Expected resource identities must be non-empty strings.")
        if (
            directory_observation_source is not None
            and type(directory_observation_source) is not WindowsDirectoryAclObservationSource
        ):
            raise ValueError("A native Windows directory ACL observation source is required.")
        self._session = transaction_session
        self._expected_identities = dict(expected_identities)
        self._directory_observation_source = directory_observation_source

    def assess_directories(self) -> ProvisioningRecoveryReport:
        """Observe only absolute directory paths recorded in journal intents.

        Resource IDs and paths are recovered from the validated hash-chained
        transaction. Callers cannot substitute a path mapping at assessment time.
        """
        if self._directory_observation_source is None:
            raise ValueError("A native Windows directory observation source is required.")
        definitions_reader = getattr(self._session, "resource_definitions", None)
        events_reader = getattr(self._session, "read_events", None)
        if not callable(definitions_reader) or not callable(events_reader):
            raise ValueError("A transaction session exposing validated resource definitions is required.")
        definitions = definitions_reader()
        if not isinstance(definitions, Mapping) or not definitions:
            raise ValueError("Journal contains no recorded directory resource definitions.")
        observations = {}
        for resource_id, raw_path in definitions.items():
            if not isinstance(resource_id, str) or not resource_id.strip() or not isinstance(raw_path, str):
                raise ValueError("Journal resource definitions are malformed.")
            path = Path(raw_path)
            if not path.is_absolute():
                raise ValueError("Journal resource definitions must be absolute paths.")
            observations[resource_id] = self._directory_observation_source.observe(resource_id, path)
        report = self.assess(observations)
        if tuple(events_reader()) != tuple(self._last_assessed_records):
            raise ValueError("Provisioning journal changed during native resource observation.")
        return report

    def assess(
        self, observations: Mapping[str, ProvisioningResourceObservation]
    ) -> ProvisioningRecoveryReport:
        if not isinstance(observations, Mapping):
            raise ValueError("Resource observations must be supplied as a mapping.")
        for key, observation in observations.items():
            if (
                not isinstance(key, str)
                or not isinstance(observation, ProvisioningResourceObservation)
                or observation.resource_id != key
                or not isinstance(observation.resource_identity, str)
                or not observation.resource_identity.strip()
                or not isinstance(observation.value, str)
                or not isinstance(observation.evidence_source, str)
                or not observation.evidence_source.strip()
            ):
                raise ValueError("Each observation requires matching resource ID, identity, value, and evidence source.")

        # Only identity-matched observations may influence a restore assessment.
        trusted_values = {
            key: observation.value
            for key, observation in observations.items()
            if self._expected_identities.get(key) == observation.resource_identity
        }
        records, actions = self._session.recovery_snapshot(trusted_values)
        self._last_assessed_records = records
        if not records:
            transaction_status = "empty"
        elif records[-1]["event"] == "committed":
            transaction_status = "committed"
        elif records[-1]["event"] == "rolled_back":
            transaction_status = "rolled_back"
        else:
            transaction_status = "recovery_required"

        action_by_id = {action.resource_id: action for action in actions}
        state: dict[str, dict] = {}
        for event in records[1:]:
            resource_id = event["resource_id"]
            if event["event"] == "resource_intent":
                state[resource_id] = {
                    "previous": event["previous_value"],
                    "desired": event["desired_value"],
                    "applied": False,
                    "verified": False,
                    "restored": False,
                }
            elif event["event"] in {"resource_applied", "resource_verified", "resource_restored"}:
                current = state[resource_id]
                if event["event"] == "resource_applied":
                    current["applied"] = True
                elif event["event"] == "resource_verified":
                    current["verified"] = True
                else:
                    current["restored"] = True

        resources = []
        for resource_id, item in state.items():
            observation = observations.get(resource_id)
            expected_identity = self._expected_identities.get(resource_id)
            observed_identity = observation.resource_identity if observation else None
            identity_matched = (
                observation is not None
                and expected_identity is not None
                and observed_identity == expected_identity
            )
            action = action_by_id.get(resource_id)
            status = (
                "already_restored" if item["restored"]
                else "identity_mismatch_manual_reconciliation" if observation is not None and not identity_matched
                else "missing_identity_binding_manual_reconciliation" if expected_identity is None
                else action.action if action is not None
                else "manual_reconciliation_required"
            )
            resources.append(ProvisioningResourceAssessment(
                resource_id=resource_id,
                status=status,
                previous_value=item["previous"],
                desired_value=item["desired"],
                observed_value=observation.value if identity_matched else None,
                apply_recorded=item["applied"],
                verification_recorded=item["verified"],
                restoration_recorded=item["restored"],
                expected_identity=expected_identity,
                observed_identity=observed_identity,
                evidence_source=observation.evidence_source if observation else None,
                identity_matched=identity_matched,
            ))
        return ProvisioningRecoveryReport(
            transaction_id=self._session.transaction_id,
            transaction_status=transaction_status,
            resources=tuple(resources),
            event_count=len(records),
        )
