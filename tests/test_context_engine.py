from uuid import UUID
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.context import (
    ContextAssemblyError,
    ContextEngine,
    ContextRequest,
    SourceRestrictions,
)
from core.context.models import ContextSecurity
from core.context.providers import ProviderContextRecord


def make_runtime(
    *,
    project_id="project-alpha",
    location_id="12345678-1234-5678-1234-567812345678",
):
    resource = SimpleNamespace(
        manifest={"id": "resource.instructions", "name": "Project instructions"},
        content="Use Python 3.13 and run the test suite.",
        package_path=Path("resources/project/instructions"),
        content_path=Path("resources/project/instructions/content.md"),
        source="project",
    )

    snapshot = (
        SimpleNamespace(location_id=UUID(location_id))
        if location_id is not None
        else None
    )

    return SimpleNamespace(
        id=project_id,
        config=SimpleNamespace(
            source_root=Path.cwd(),
            manifest={
                "id": project_id,
                "name": "Alpha",
                "project_type": "python",
                "description": "Example project",
                "instructions": ["Prefer small, tested changes."],
            }
        ),
        resources=SimpleNamespace(resources=(resource,)),
        location_snapshot=snapshot,
    )


def test_task_context_is_assembled_without_project():
    request = ContextRequest(
        task_id="task-001",
        task_description="Implement a feature",
        acceptance_criteria=("Add tests", "Preserve compatibility"),
    )

    result = ContextEngine().build(request)

    assert result.task_id == "task-001"
    assert result.project_id is None
    assert [item.content for item in result.items] == [
        "Implement a feature",
        "Add tests",
        "Preserve compatibility",
    ]
    assert all(item.provenance.source_category == "task" for item in result.items)


def test_project_context_includes_manifest_instructions_and_resources():
    request = ContextRequest(
        task_id="task-002",
        task_description="Update the project",
        project_id="project-alpha",
        checkout_location_id="12345678-1234-5678-1234-567812345678",
    )

    result = ContextEngine().build(
        request,
        project_runtime=make_runtime(),
    )

    contents = [item.content for item in result.items]

    assert "Alpha" in contents
    assert "Example project" in contents
    assert "Prefer small, tested changes." in contents
    assert "Use Python 3.13 and run the test suite." in contents

    resource_item = next(
        item for item in result.items if item.category == "resource"
    )
    assert resource_item.provenance.resource_id == "resource.instructions"
    assert resource_item.provenance.project_id == "project-alpha"
    assert resource_item.provenance.checkout_location_id == "12345678-1234-5678-1234-567812345678"
    assert resource_item.provenance.content_path.endswith("content.md")


def test_project_source_restriction_excludes_project_and_resources():
    request = ContextRequest(
        task_id="task-003",
        task_description="Do the work",
        project_id="project-alpha",
        source_restrictions=SourceRestrictions(
            allowed_sources=frozenset({"task"})
        ),
    )

    result = ContextEngine().build(
        request,
        project_runtime=make_runtime(location_id=None),
    )

    assert len(result.items) == 1
    assert result.items[0].category == "task"


def test_project_runtime_is_required_for_project_request():
    request = ContextRequest(
        task_id="task-004",
        task_description="Do the work",
        project_id="project-alpha",
    )

    with pytest.raises(ContextAssemblyError, match="runtime was not supplied"):
        ContextEngine().build(request)


def test_project_runtime_must_match_project_id():
    request = ContextRequest(
        task_id="task-005",
        task_description="Do the work",
        project_id="project-alpha",
    )

    with pytest.raises(ContextAssemblyError, match="does not match"):
        ContextEngine().build(
            request,
            project_runtime=make_runtime(project_id="project-beta"),
        )


def test_project_runtime_must_match_pinned_checkout():
    request = ContextRequest(
        task_id="task-006",
        task_description="Do the work",
        project_id="project-alpha",
        checkout_location_id="12345678-1234-5678-1234-567812345678",
    )

    with pytest.raises(ContextAssemblyError, match="pinned checkout"):
        ContextEngine().build(
            request,
            project_runtime=make_runtime(location_id="87654321-4321-8765-4321-876543218765"),
        )


def test_runtime_is_rejected_when_request_has_no_project():
    request = ContextRequest(
        task_id="task-007",
        task_description="Do the work",
    )

    with pytest.raises(ContextAssemblyError, match="without project_id"):
        ContextEngine().build(
            request,
            project_runtime=make_runtime(),
        )



def test_project_task_automatically_retrieves_named_path_and_activates_symbol_index(tmp_path):
    source = tmp_path / "src" / "engine.py"
    source.parent.mkdir()
    source.write_text(
        "class ContextEngine:\n"
        "    def build_context(self):\n"
        "        return 'ready'\n",
        encoding="utf-8",
    )
    runtime = make_runtime()
    runtime.config.source_root = tmp_path

    request = ContextRequest(
        task_id="task-auto-code-context",
        task_description="Update `ContextEngine` in `src/engine.py`.",
        project_id="project-alpha",
        checkout_location_id="12345678-1234-5678-1234-567812345678",
    )
    engine = ContextEngine()

    result = engine.build(request, project_runtime=runtime)

    assert any(
        item.category == "repository"
        and item.provenance.content_path == "src/engine.py"
        for item in result.items
    )
    assert result.retrieval_metrics.requested_path_count == 1
    assert result.retrieval_metrics.requested_paths_found == 1
    assert result.retrieval_metrics.requested_paths_retrieved == 1
    assert tmp_path.resolve() in engine._code_intelligence


def test_context_priorities_normalize_role_ids():
    from core.context.models import ContextItem, ContextProvenance
    from core.context.optimization import optimize_context

    def item(category, title):
        return ContextItem(
            id=title,
            category=category,
            title=title,
            content="x" * 30,
            provenance=ContextProvenance(
                source_category=category,
                source_name="test",
            ),
        )

    result = optimize_context(
        (item("project", "project"), item("repository", "repository")),
        token_budget=15,
        execution_role="role.implementer",
    )

    assert [entry.category for entry in result.items] == ["repository"]


def test_local_context_provider_outage_is_non_fatal():
    class UnavailableProvider:
        def retrieve(self, request):
            raise ConnectionError("local service is stopped")

    engine = ContextEngine(
        memory_provider=UnavailableProvider(),
        knowledge_provider=UnavailableProvider(),
    )
    result = engine.build(ContextRequest(
        task_id="task-provider-outage",
        task_description="Continue the task even if local context services are down",
    ))

    assert any(item.category == "task" for item in result.items)
    assert [item.status for item in result.provider_diagnostics] == [
        "unavailable",
        "unavailable",
    ]
    assert all("ConnectionError" in item.message for item in result.provider_diagnostics)
    assert all("local service is stopped" in item.message for item in result.provider_diagnostics)
    assert result.required_providers_satisfied


def test_provider_failure_diagnostics_redact_common_credentials():
    class UnavailableProvider:
        def retrieve(self, request):
            raise RuntimeError("request failed: api_key=secret-value")

    result = ContextEngine(memory_provider=UnavailableProvider()).build(
        ContextRequest(
            task_id="task-provider-redaction",
            task_description="Check safe diagnostics",
        )
    )

    message = result.provider_diagnostics[0].message
    assert "RuntimeError" in message
    assert "api_key=[redacted]" in message
    assert "secret-value" not in message



def test_memory_and_openwiki_records_are_retrieved_and_admitted_into_project_context():
    project_id = "project-alpha"
    checkout_id = "12345678-1234-5678-1234-567812345678"

    class MemoryProvider:
        def retrieve(self, request):
            assert request.project_id == project_id
            return (
                ProviderContextRecord(
                    record_id="hindsight-record-1",
                    title="Remembered architecture decision",
                    content="The project uses a local-first Context Engine.",
                    source_name="hindsight:project-project-alpha",
                    project_id=project_id,
                    required_authorization_scopes=("memory:read",),
                ),
            )

    class OpenWikiProvider:
        def retrieve(self, request):
            raise AssertionError("Project OpenWiki retrieval must use the verified runtime.")

        def retrieve_for_project(self, request, project_runtime):
            assert project_runtime.id == project_id
            return (
                ProviderContextRecord(
                    record_id="openwiki-record-1",
                    title="Project wiki: Context Engine — Provider retrieval",
                    content="OpenWiki searches the verified checkout's repository wiki.",
                    source_name="openwiki",
                    project_id=project_id,
                    checkout_location_id=str(project_runtime.location_snapshot.location_id),
                    content_path="openwiki/context-engine.md#provider-retrieval",
                ),
            )

    request = ContextRequest(
        task_id="task-live-provider-admission",
        task_description="Explain the project's context-provider architecture.",
        project_id=project_id,
        checkout_location_id=checkout_id,
        security_context=ContextSecurity(
            authorization_scopes=("memory:read",),
        ),
        required_sources=("memory", "knowledge"),
    )
    engine = ContextEngine(
        memory_provider=MemoryProvider(),
        knowledge_provider=OpenWikiProvider(),
    )

    result = engine.build(request, project_runtime=make_runtime())

    memory_item = next(item for item in result.items if item.category == "memory")
    knowledge_item = next(item for item in result.items if item.category == "knowledge")
    assert memory_item.content == "The project uses a local-first Context Engine."
    assert memory_item.provenance.external_record_id == "hindsight-record-1"
    assert knowledge_item.content == "OpenWiki searches the verified checkout's repository wiki."
    assert knowledge_item.provenance.external_record_id == "openwiki-record-1"
    assert knowledge_item.provenance.checkout_location_id == checkout_id
    assert {item.category: item.status for item in result.provider_diagnostics} == {
        "memory": "available",
        "knowledge": "available",
    }
    assert result.required_providers_satisfied
