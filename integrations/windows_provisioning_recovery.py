"""Read-only coordinator for Windows provisioning recovery assessment."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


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

    def __init__(self, transaction_session) -> None:
        if not callable(getattr(transaction_session, "recovery_snapshot", None)):
            raise ValueError("A verified read-only provisioning transaction session is required.")
        self._session = transaction_session

    def assess(self, observed_values: Mapping[str, str]) -> ProvisioningRecoveryReport:
        records, actions = self._session.recovery_snapshot(observed_values)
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
            action = action_by_id.get(resource_id)
            status = (
                "already_restored" if item["restored"]
                else action.action if action is not None
                else "manual_reconciliation_required"
            )
            resources.append(ProvisioningResourceAssessment(
                resource_id=resource_id,
                status=status,
                previous_value=item["previous"],
                desired_value=item["desired"],
                observed_value=observed_values.get(resource_id),
                apply_recorded=item["applied"],
                verification_recorded=item["verified"],
                restoration_recorded=item["restored"],
            ))
        return ProvisioningRecoveryReport(
            transaction_id=self._session.transaction_id,
            transaction_status=transaction_status,
            resources=tuple(resources),
            event_count=len(records),
        )
