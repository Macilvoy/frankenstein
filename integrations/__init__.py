"""External harness and model integration contracts."""

from .contracts import (
    AvailabilityStatus,
    CapabilityEvidence,
    EvidenceStatus,
    ExecutionCompatibility,
    ExecutionRecoveryCapability,
    HarnessAdapter,
    HarnessAdapterError,
    HarnessDescriptor,
    HarnessExecution,
    HarnessExecutionError,
    HarnessExecutionRequest,
    HarnessExecutionResult,
    HarnessInspection,
    HarnessUnavailableError,
    ModelDescriptor,
)
from .registry import (
    DEFAULT_HARNESS_REGISTRY,
    HarnessRegistry,
    HarnessSpec,
    build_default_harness_registry,
)

__all__ = [
    "AvailabilityStatus",
    "CapabilityEvidence",
    "DEFAULT_HARNESS_REGISTRY",
    "EvidenceStatus",
    "ExecutionCompatibility",
    "ExecutionRecoveryCapability",
    "HarnessAdapter",
    "HarnessAdapterError",
    "HarnessDescriptor",
    "HarnessExecution",
    "HarnessExecutionError",
    "HarnessExecutionRequest",
    "HarnessExecutionResult",
    "HarnessInspection",
    "HarnessRegistry",
    "HarnessSpec",
    "HarnessUnavailableError",
    "ModelDescriptor",
    "HermesAdapter",
    "OmpAdapter",
    "WorkerService",
    "WorkerServiceError",
    "build_default_harness_registry",
]

from .discovery import (
    DiscoveryResult,
    DiscoverySpec,
    HarnessDiscovery,
    default_discovery_specs,
)

from .execution import (
    HarnessExecutionCoordinator,
    HarnessExecutionCoordinatorError,
)

from .worker import (
    HarnessWorker,
    HarnessWorkerError,
    HarnessWorkerSession,
)

from .hermes import HermesAdapter
from .omp import OmpAdapter

from .worker_service import WorkerService, WorkerServiceError
