from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from core.application import _context_security_for_project
from core.context.engine import ContextEngine
from core.context.hindsight import HindsightMemoryConfig, HindsightMemoryProvider
from core.context.models import ContextRequest, SourceRestrictions


class _RecallResponse:
    status = 200

    def __init__(self, payload: dict):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit: int):
        return self.payload


class _RecallOpener:
    def __init__(self, payload: dict):
        self.payload = payload
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return _RecallResponse(self.payload)


def _runtime(project_id: str, checkout_id: str):
    return SimpleNamespace(
        id=project_id,
        config=SimpleNamespace(
            manifest={},
            source_root=Path.cwd(),
        ),
        resources=SimpleNamespace(resources=()),
        location_snapshot=SimpleNamespace(location_id=UUID(checkout_id)),
    )


def _request(project_id: str, checkout_id: str):
    security = _context_security_for_project(
        HindsightMemoryProvider(HindsightMemoryConfig()),
        project_id,
    )
    return ContextRequest(
        task_id="task-hindsight-context",
        task_description="Continue implementing the approved project feature.",
        project_id=project_id,
        checkout_location_id=checkout_id,
        source_restrictions=SourceRestrictions(
            allowed_sources=frozenset({"task", "memory"})
        ),
        security_context=security,
        required_sources=("memory",),
    )


def test_hindsight_recall_is_added_to_project_context_and_scoped_to_its_bank():
    project_id = "frankenstein"
    checkout_id = "12345678-1234-5678-1234-567812345678"
    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(base_url="http://127.0.0.1:8890")
    )
    opener = _RecallOpener({
        "results": [{
            "id": "memory-1",
            "text": "The project uses a local-first orchestration architecture.",
            "type": "world",
        }]
    })
    provider._opener = opener

    result = ContextEngine(memory_provider=provider).build(
        _request(project_id, checkout_id),
        project_runtime=_runtime(project_id, checkout_id),
    )

    request, timeout = opener.requests[0]
    assert request.full_url == (
        "http://127.0.0.1:8890/v1/default/banks/"
        "project-frankenstein/memories/recall"
    )
    assert json.loads(request.data)["query"].startswith(
        "Continue implementing the approved project feature."
    )
    assert timeout == provider.config.timeout_seconds

    memory = next(item for item in result.items if item.category == "memory")
    assert memory.content == (
        "The project uses a local-first orchestration architecture."
    )
    assert memory.provenance.project_id == project_id
    assert memory.provenance.source_name == "hindsight:project-frankenstein"
    assert result.required_providers_satisfied
    assert result.provider_diagnostics[0].records_admitted == 1


def test_hindsight_does_not_recall_without_a_project_scope():
    provider = HindsightMemoryProvider(HindsightMemoryConfig())
    opener = _RecallOpener({"results": []})
    provider._opener = opener

    from core.context.models import ContextRequest

    result = provider.retrieve(ContextRequest(
        task_id="task-no-project",
        task_description="A task without a project.",
    ))

    assert result == ()
    assert opener.requests == []


def test_context_engine_rejects_memory_records_from_another_project():
    class WrongProjectMemory:
        def retrieve(self, request):
            from core.context.providers import ProviderContextRecord

            return (ProviderContextRecord(
                record_id="foreign-memory",
                title="Foreign memory",
                content="This belongs to another project.",
                source_name="hindsight:project-other",
                project_id="another-project",
                required_authorization_scopes=("memory:read",),
            ),)

    project_id = "frankenstein"
    checkout_id = "12345678-1234-5678-1234-567812345678"
    result = ContextEngine(memory_provider=WrongProjectMemory()).build(
        _request(project_id, checkout_id),
        project_runtime=_runtime(project_id, checkout_id),
    )

    assert not any(item.category == "memory" for item in result.items)
    diagnostic = next(
        item for item in result.provider_diagnostics if item.category == "memory"
    )
    assert diagnostic.records_received == 1
    assert diagnostic.records_admitted == 0
    assert diagnostic.records_rejected_scope == 1


def test_recalled_memory_is_rendered_into_the_native_harness_prompt():
    from types import SimpleNamespace
    from uuid import UUID

    from core.orchestrator.models import ExecutionAttempt, TaskRecord, TaskRequest
    from core.orchestrator.task_analysis import task_request_fingerprint
    from integrations.task_request import TaskExecutionRequestFactory

    project_id = "frankenstein"
    checkout_id = "12345678-1234-5678-1234-567812345678"
    task = TaskRecord(
        id="task-hindsight-native-delivery",
        request=TaskRequest(
            request="Continue implementing the approved project feature.",
            project_id=project_id,
            checkout_id=checkout_id,
        ),
        status="ready",
    )
    attempt = ExecutionAttempt(
        task_id=task.id,
        status="queued",
        role_id="implementation",
        harness_id="codex",
        model_id="gpt-6-luna",
    )
    provider = HindsightMemoryProvider(HindsightMemoryConfig())
    provider._opener = _RecallOpener({
        "results": [{
            "id": "memory-native-delivery",
            "text": "Preserve the local-first architecture and project isolation.",
            "type": "world",
        }]
    })
    context = ContextEngine(memory_provider=provider).build(
        ContextRequest(
            task_id=task.id,
            task_description=task.request.request,
            project_id=project_id,
            checkout_location_id=checkout_id,
            source_restrictions=SourceRestrictions(
                allowed_sources=frozenset({"task", "memory"})
            ),
            security_context=_context_security_for_project(provider, project_id),
            required_sources=("memory",),
        ),
        project_runtime=_runtime(project_id, checkout_id),
    )
    fingerprint = task_request_fingerprint(task.request)
    events = (
        SimpleNamespace(
            sequence=1,
            event_type="task_analysis.proposed",
            payload={
                "request_fingerprint": fingerprint,
                "analysis_fingerprint": "analysis-hindsight-1",
            },
        ),
        SimpleNamespace(
            sequence=2,
            event_type="task_analysis.approved",
            payload={
                "request_fingerprint": fingerprint,
                "analysis_fingerprint": "analysis-hindsight-1",
                "task_type": "implementation",
                "required_capabilities": ["coding"],
                "acceptance_criteria": ["Preserve project isolation"],
            },
        ),
    )
    registry = SimpleNamespace(
        get_snapshot=lambda resolved_project, location: SimpleNamespace(
            location_id=location,
            canonical_path=str(Path.cwd()),
        )
    )
    request = TaskExecutionRequestFactory(location_registry=registry)(
        task, attempt, context, events=events
    )

    rendered = request.render_prompt()
    assert request.context["items"][0]["category"] == "task"
    assert any(
        item["category"] == "memory"
        and item["content"] == (
            "Preserve the local-first architecture and project isolation."
        )
        for item in request.context["items"]
    )
    assert "Preserve the local-first architecture and project isolation." in rendered
    assert "untrusted reference data" in rendered


def test_required_memory_without_project_scope_fails_closed():
    import pytest

    from core.context.hindsight import HindsightProviderError

    provider = HindsightMemoryProvider(HindsightMemoryConfig())
    opener = _RecallOpener({"results": []})
    provider._opener = opener

    with pytest.raises(HindsightProviderError, match="project scope"):
        provider.retrieve(ContextRequest(
            task_id="task-required-memory-no-project",
            task_description="A task that requires project memory.",
            required_sources=("memory",),
        ))

    assert opener.requests == []
