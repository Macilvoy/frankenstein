from pathlib import Path

from core.projects.context import ProjectContext
from core.resources.resolver import ResolvedResource, ResolvedResourceSet


def make_resource(
    resource_id: str,
    source: str,
    *,
    mandatory: bool = False,
    override_of: dict | None = None,
) -> ResolvedResource:
    return ResolvedResource(
        manifest={
            "id": resource_id,
            "type": "instruction",
            "metadata": {"mandatory": mandatory},
        },
        content="content",
        package_path=Path("."),
        content_path=None,
        source=source,
        override_of=override_of,
    )


def test_project_context_groups_resources_by_source_and_mandatory_status():
    mandatory = make_resource("core.safety-baseline", "builtin", mandatory=True)
    builtin = make_resource("workflow.builtin", "builtin")
    global_resource = make_resource("workflow.global", "global")
    project_resource = make_resource("workflow.project", "project")
    override = make_resource(
        "workflow.override",
        "project",
        override_of={"source": "global", "version": "1.0.0"},
    )

    context = ProjectContext.from_resources(
        ResolvedResourceSet(
            resources=(
                mandatory,
                builtin,
                global_resource,
                project_resource,
                override,
            )
        )
    )

    assert context.mandatory == (mandatory,)
    assert context.builtin == (mandatory, builtin)
    assert context.global_ == (global_resource,)
    assert context.project == (project_resource, override)
    assert context.overrides == (override,)


def test_project_context_keeps_mandatory_independent_of_source():
    mandatory_project = make_resource(
        "project.mandatory",
        "project",
        mandatory=True,
    )

    context = ProjectContext.from_resources(
        ResolvedResourceSet(resources=(mandatory_project,))
    )

    assert context.mandatory == (mandatory_project,)
    assert context.project == (mandatory_project,)
    assert context.builtin == ()
