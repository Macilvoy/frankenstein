from __future__ import annotations

import argparse
from uuid import uuid4

from core.application import _context_security_for_project, create_application
from core.cli import _default_global_resource_root
from core.context.models import ContextRequest


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only target-machine smoke test for project-scoped Hindsight "
            "memory and OpenWiki knowledge retrieval."
        )
    )
    parser.add_argument("--project", default="frankenstein")
    parser.add_argument(
        "--show-content",
        action="store_true",
        help="Print short local excerpts; omit this when sharing diagnostics.",
    )
    args = parser.parse_args()

    application = create_application(
        auto_activate_integrations=True,
        global_resource_root=_default_global_resource_root(),
    )
    try:
        application._start_context_providers()
        startup_diagnostics = application.diagnostics
        print("Context provider startup:")
        if startup_diagnostics:
            for message in startup_diagnostics:
                print(f"  - {message}")
        else:
            print("  - No provider startup diagnostics.")

        memory_provider = application.context.memory_provider
        request = ContextRequest(
            task_id=f"context-provider-smoke-{uuid4().hex}",
            task_description=(
                "Summarize this project's architecture, important implementation "
                "decisions, and current development constraints. Prefer concrete "
                "facts grounded in project memory and the repository wiki."
            ),
            project_id=args.project,
            requested_paths=(
                "ARCHITECTURE.md",
                "ROADMAP.md",
                "IMPLEMENTATION_PROGRESS.md",
                "core/context/engine.py",
                "core/context/hindsight.py",
                "core/context/openwiki.py",
            ),
            required_sources=("memory", "knowledge"),
            security_context=_context_security_for_project(
                memory_provider,
                args.project,
            ),
            token_budget=8000,
        )
        result = application._build_context_result(request)

        print("\nRetrieval diagnostics:")
        for diagnostic in result.provider_diagnostics:
            print(
                f"  {diagnostic.category}: {diagnostic.status}; "
                f"received={diagnostic.records_received}; "
                f"admitted={diagnostic.records_admitted}; "
                f"scope_rejected={diagnostic.records_rejected_scope}; "
                f"invalid_rejected={diagnostic.records_rejected_invalid}; "
                f"required={diagnostic.required}; "
                f"detail={diagnostic.message}"
            )

        print("\nAdmitted context records:")
        counts = {"memory": 0, "knowledge": 0}
        for item in result.items:
            if item.category not in counts:
                continue
            counts[item.category] += 1
            provenance = item.provenance
            print(
                f"  [{item.category}] {item.title} "
                f"(source={provenance.source_name}, "
                f"record={provenance.external_record_id or 'n/a'}, "
                f"path={provenance.content_path or 'n/a'})"
            )
            if args.show_content:
                preview = " ".join(item.content.split())[:240]
                print(f"    {preview}")

        print(
            f"\nSummary: memory={counts['memory']} record(s), "
            f"knowledge={counts['knowledge']} record(s), "
            f"required_sources_satisfied={result.required_providers_satisfied}"
        )
        if not result.required_providers_satisfied:
            return 2
        if not counts["memory"] or not counts["knowledge"]:
            print(
                "One or both providers are configured but returned no admitted "
                "records. Check that the project Hindsight bank and OpenWiki "
                "repository wiki contain relevant material."
            )
            return 2
        return 0
    finally:
        application.close()


if __name__ == "__main__":
    raise SystemExit(main())
