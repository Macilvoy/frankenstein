from __future__ import annotations
import hashlib, json, shutil, subprocess
from pathlib import Path
from typing import Any
from core.context.providers import ProviderContextRecord

class OpenWikiProviderError(RuntimeError):
    pass

class OpenWikiKnowledgeProvider:
    def __init__(self, *, node_executable=None, package_root=None, timeout_seconds=20.0,
                 max_results=4, max_section_characters=12000):
        self.node_executable = node_executable or shutil.which("node")
        self.timeout_seconds = timeout_seconds
        self.max_results = max_results
        self.max_section_characters = max_section_characters
        self.bridge_path = Path(__file__).with_name("openwiki_bridge.mjs")
        if not self.node_executable:
            raise OpenWikiProviderError("Node.js executable was not found.")
        if not self.bridge_path.is_file():
            raise OpenWikiProviderError("OpenWiki bridge file is missing.")
        if timeout_seconds <= 0 or not 1 <= max_results <= 8 or max_section_characters < 256:
            raise ValueError("Invalid OpenWiki retrieval limits.")
        if package_root:
            self.package_root = Path(package_root).expanduser().resolve()
        else:
            npm = shutil.which("npm")
            if not npm:
                raise OpenWikiProviderError("npm not found; set FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT.")
            result = subprocess.run([npm, "root", "-g"], capture_output=True, text=True,
                                    timeout=min(timeout_seconds, 10), check=True)
            self.package_root = Path(result.stdout.strip()).resolve() / "openwiki"
        module = self.package_root / "dist/integrations/core/retrieval-tools.js"
        if not module.is_file():
            raise OpenWikiProviderError("OpenWiki retrieval module not found.")

    def retrieve(self, request: Any):
        return ()

    def retrieve_for_project(self, request: Any, project_runtime: Any):
        if project_runtime is None or project_runtime.id != request.project_id:
            raise OpenWikiProviderError("A matching verified project runtime is required.")
        root = Path(project_runtime.config.checkout_root).resolve()
        if not root.is_dir():
            raise OpenWikiProviderError("Verified project checkout root is unavailable.")
        snapshot = project_runtime.location_snapshot
        checkout_id = str(snapshot.location_id) if snapshot is not None else None
        if request.checkout_location_id is not None and checkout_id != request.checkout_location_id:
            raise OpenWikiProviderError("OpenWiki checkout does not match the pinned location.")
        parts = [str(getattr(request, "task_description", "") or "")]
        parts.extend(str(x) for x in (getattr(request, "acceptance_criteria", ()) or ()))
        parts.extend(str(x) for x in (getattr(request, "context_requirements", ()) or ()))
        query = "\n".join(x.strip() for x in parts if x.strip())[:1200]
        if not query:
            return ()
        payload = {"root": str(root), "query": query, "limit": self.max_results,
                   "maxSectionCharacters": self.max_section_characters}
        paths = list(getattr(request, "requested_paths", ()) or ())[:8]
        if paths:
            payload["paths"] = paths
        try:
            result = subprocess.run(
                [self.node_executable, str(self.bridge_path), str(self.package_root)],
                input=json.dumps(payload, ensure_ascii=False), capture_output=True,
                text=True, encoding="utf-8", timeout=self.timeout_seconds, check=False)
        except subprocess.TimeoutExpired as exc:
            raise OpenWikiProviderError("OpenWiki retrieval timed out.") from exc
        if result.returncode:
            raise OpenWikiProviderError((result.stderr or "OpenWiki bridge failed")[-600:])
        try:
            response = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise OpenWikiProviderError("OpenWiki bridge returned invalid JSON.") from exc
        if not isinstance(response, dict) or response.get("status") != "ok" or not isinstance(response.get("records"), list):
            raise OpenWikiProviderError("OpenWiki bridge returned an unsupported response.")
        records = []
        data_class = request.security_context.source_data_classes.get("knowledge")
        for entry in response["records"]:
            if not isinstance(entry, dict):
                continue
            page, section, content = (entry.get("page"), entry.get("section"), entry.get("content"))
            if not all(isinstance(x, str) and x.strip() for x in (page, section, content)):
                continue
            content = content[:self.max_section_characters]
            provenance = entry.get("provenance")
            if isinstance(provenance, dict):
                content += "\n\nRecorded OpenWiki provenance (not independently re-verified):\n"
                content += json.dumps(provenance, ensure_ascii=False, sort_keys=True)[:4000]
            path = f"{entry.get('wiki', '')}:{page}#{section}" if entry.get("wiki") else f"{page}#{section}"
            digest = hashlib.sha256(
                f"{request.project_id}\0{checkout_id}\0{path}\0{content}".encode()).hexdigest()[:24]
            records.append(ProviderContextRecord(
                record_id=f"openwiki:{digest}", title=f"Project wiki: {page} — {section}",
                content=content, source_name="openwiki", project_id=request.project_id,
                checkout_location_id=checkout_id, content_path=path, data_class=data_class))
        return tuple(records)
