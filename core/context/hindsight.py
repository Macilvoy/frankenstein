
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
    urlopen,
)

from core.context.models import ContextRequest
from core.credentials.providers import CredentialProvider, CredentialProviderError
from core.credentials.references import CredentialReference
from core.context.providers import ProviderContextRecord
from integrations.local_model_endpoint import LocalModelDiscoveryError, LocalOpenAIModelDiscovery


_MAX_RESPONSE_BYTES = 1024 * 1024


class HindsightProviderError(RuntimeError):
    """Raised when Hindsight cannot safely complete a memory retrieval."""


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class HindsightMemoryConfig:
    base_url: str = "http://127.0.0.1:8890"
    project_bank_ids: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 5.0
    max_results: int = 8
    max_tokens: int = 1200
    authorization_scope: str = "memory:read"
    data_class: str | None = None

    def __post_init__(self) -> None:
        self._validate_base_url()

        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        if not 1 <= self.max_results <= 50:
            raise ValueError("max_results must be between 1 and 50.")
        if not 1 <= self.max_tokens <= 8192:
            raise ValueError("max_tokens must be between 1 and 8192.")
        if not self.authorization_scope.strip():
            raise ValueError("authorization_scope must not be empty.")
        if self.data_class is not None and (
            not isinstance(self.data_class, str) or not self.data_class.strip()
        ):
            raise ValueError("data_class must be None or a non-empty string.")

        for project_id, bank_id in self.project_bank_ids.items():
            if (
                not isinstance(project_id, str)
                or not project_id.strip()
                or not isinstance(bank_id, str)
                or not bank_id.strip()
                or "/" in bank_id
                or "\\" in bank_id
                or any(ord(character) < 32 or ord(character) == 127 for character in bank_id)
            ):
                raise ValueError(
                    "Project and bank mappings must use non-empty bank IDs "
                    "without path separators or control characters."
                )

    def bank_id_for_project(self, project_id: str | None) -> str | None:
        """Resolve an explicit override or the stable project-bank convention.

        The default bank namespace is project-<stable-project-id>. This is a
        deterministic mapping, not bank discovery: it cannot select another
        project's bank or fall back to a shared/user bank.
        """
        if not isinstance(project_id, str) or not project_id.strip():
            return None
        explicit = self.project_bank_ids.get(project_id)
        if explicit is not None:
            return explicit
        if (
            "/" in project_id
            or "\\" in project_id
            or any(ord(character) < 32 or ord(character) == 127 for character in project_id)
         ):
            return None
        return f"project-{project_id}"

    def _validate_base_url(self) -> None:
        try:
            parsed = urlsplit(self.base_url)
            hostname = parsed.hostname
            port = parsed.port
        except (AttributeError, ValueError) as exc:
            raise ValueError("Invalid Hindsight base URL.") from exc

        if (
            parsed.scheme not in {"http", "https"}
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("Invalid Hindsight base URL.")

        if parsed.scheme == "http":
            is_loopback = hostname.lower() == "localhost"

            try:
                is_loopback = is_loopback or ipaddress.ip_address(
                    hostname
                ).is_loopback
            except ValueError:
                pass

            if not is_loopback:
                raise ValueError(
                    "Unencrypted Hindsight HTTP must use a loopback address."
                )


class HindsightMemoryProvider:
    """Read-only Hindsight recall with deterministic project-bank isolation."""

    def __init__(
        self,
        config: HindsightMemoryConfig,
        *,
        executable: str | None = None,
        discover_executable_from_path: bool = False,
        reuse_existing_endpoint: bool = False,
        startup_timeout_seconds: float = 90.0,
        credential_provider: CredentialProvider | None = None,
        credential_reference: CredentialReference | None = None,
        local_model_base_url: str = "http://127.0.0.1:8888/v1",
        local_model_name: str | None = None,
        local_model_discovery: LocalOpenAIModelDiscovery | None = None,
    ) -> None:
        if startup_timeout_seconds <= 0:
            raise ValueError("startup_timeout_seconds must be positive.")
        self.config = config
        self.executable = (
            executable
            or os.environ.get("FRANKENSTEIN_HINDSIGHT_EXECUTABLE")
            or (
                shutil.which("hindsight-api")
                if discover_executable_from_path
                else None
            )
        )
        self.reuse_existing_endpoint = reuse_existing_endpoint
        self.startup_timeout_seconds = startup_timeout_seconds
        if (credential_provider is None) != (credential_reference is None):
            raise ValueError("Credential provider and reference must be configured together.")
        if credential_provider is not None and credential_reference.provider != "os_credential_store":
            raise ValueError("Managed Hindsight credentials must use the native OS credential store.")
        if not isinstance(local_model_base_url, str):
            raise ValueError("Local model base URL must be a loopback OpenAI-compatible /v1 endpoint.")
        try:
            parsed_model_url = urlsplit(local_model_base_url)
            model_host = parsed_model_url.hostname
            model_port = parsed_model_url.port
            model_host_is_loopback = (
                model_host is not None
                and (
                    model_host.casefold() == "localhost"
                    or ipaddress.ip_address(model_host).is_loopback
                )
            )
        except (AttributeError, ValueError):
            model_host_is_loopback = False
            model_host = None
            model_port = None
            parsed_model_url = None
        if (
            parsed_model_url is None
            or parsed_model_url.scheme != "http"
            or not model_host_is_loopback
            or parsed_model_url.username is not None
            or parsed_model_url.password is not None
            or parsed_model_url.query
            or parsed_model_url.fragment
            or parsed_model_url.path != "/v1"
            or (model_port is not None and not 1 <= model_port <= 65535)
        ):
            raise ValueError("Local model base URL must be a loopback OpenAI-compatible /v1 endpoint.")
        if local_model_name is not None and (
            not isinstance(local_model_name, str) or not local_model_name.strip()
        ):
            raise ValueError("Local model name must be None or a non-empty string.")
        self.credential_provider = credential_provider
        self.credential_reference = credential_reference
        self.local_model_base_url = local_model_base_url
        self.local_model_name = local_model_name
        discovery_host = model_host or "127.0.0.1"
        if discovery_host.casefold() == "localhost":
            discovery_host = "127.0.0.1"
        self.local_model_discovery = local_model_discovery or LocalOpenAIModelDiscovery(
            host=discovery_host,
            port=model_port or 80,
        )
        self._active_local_model_name: str | None = None
        self._opener = build_opener(_RejectRedirects())
        self._process: subprocess.Popen | None = None
        self._log_handle = None
        self._log_path: Path | None = None
        self._lifecycle_lock = threading.RLock()

    def _ready(self, timeout_seconds: float = 2.0) -> bool:
        url = f"{self.config.base_url.rstrip('/')}/health/ready"
        try:
            with urlopen(url, timeout=timeout_seconds) as response:
                return response.status == 200
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            return False

    def start(self) -> str:
        """Start Hindsight using the model currently served by the local endpoint.

        A managed Hindsight process is restarted when endpoint discovery
        observes a different model. Explicit local_model_name remains an
        operator pin; None means detect the active model from /v1/models.
        """
        with self._lifecycle_lock:
            if self.reuse_existing_endpoint and self._ready():
                return "Explicitly configured Hindsight endpoint is healthy; existing service reused."

            parsed = urlsplit(self.config.base_url)
            hostname = parsed.hostname or ""
            try:
                loopback = hostname.casefold() == "localhost" or ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback = False
            if parsed.scheme != "http" or not loopback:
                return "Hindsight endpoint is not a local HTTP service; automatic startup skipped."
            if not self.executable:
                return (
                    "Hindsight is not running and hindsight-api was not found. "
                    "Install it in a Frankenstein-owned environment or set "
                    "FRANKENSTEIN_HINDSIGHT_EXECUTABLE."
                )

            environment = os.environ.copy()
            credential_value = None
            selected_model_name = self.local_model_name
            if self.credential_provider is not None:
                environment.pop("HINDSIGHT_API_LLM_API_KEY", None)
                try:
                    credential_value = self.credential_provider.resolve(self.credential_reference)
                except CredentialProviderError as exc:
                    raise HindsightProviderError(
                        "The shared local-model credential is unavailable; Hindsight was not started."
                    ) from exc
                if selected_model_name is None:
                    try:
                        selection = self.local_model_discovery.discover(
                            credential_value.reveal(),
                            preferred_model_id=os.environ.get("FRANKENSTEIN_LOCAL_MODEL_ID"),
                        )
                    except LocalModelDiscoveryError as exc:
                        credential_value = None
                        raise HindsightProviderError(
                            "The active local model could not be detected "
                            f"({exc}); Hindsight was not started."
                        ) from None
                    selected_model_name = selection.descriptor.identifier

            if self._process is not None and self._process.poll() is None:
                if self._active_local_model_name == selected_model_name and self._ready():
                    credential_value = None
                    return "Frankenstein-managed Hindsight API is already healthy."
                self._stop_owned_process()

            port = parsed.port or 80
            if self.credential_provider is not None:
                environment["HINDSIGHT_API_LLM_PROVIDER"] = "openai"
                environment["HINDSIGHT_API_LLM_API_KEY"] = credential_value.reveal()
                environment["HINDSIGHT_API_LLM_BASE_URL"] = self.local_model_base_url
                environment["HINDSIGHT_API_LLM_MODEL"] = selected_model_name
            environment["HINDSIGHT_API_HOST"] = hostname
            environment["HINDSIGHT_API_PORT"] = str(port)
            local_app_data = environment.get("LOCALAPPDATA")
            working_directory = None
            if os.name == "nt" and local_app_data:
                hindsight_data_root = Path(local_app_data) / "Frankenstein" / "data" / "hindsight"
                isolated_home = hindsight_data_root / "profile"
                pg0_home = hindsight_data_root / "pg0"
                working_directory = hindsight_data_root / "work"
                isolated_home.mkdir(parents=True, exist_ok=True)
                pg0_home.mkdir(parents=True, exist_ok=True)
                working_directory.mkdir(parents=True, exist_ok=True)
                environment["USERPROFILE"] = str(isolated_home)
                environment["HOME"] = str(isolated_home)
                environment["PG0_HOME"] = str(pg0_home)
                environment["PYTHON_DOTENV_DISABLED"] = "true"
                environment["HINDSIGHT_API_DATABASE_BACKEND"] = "postgresql"
                environment["HINDSIGHT_API_DATABASE_URL"] = "pg0"
                for name in (
                    "HINDSIGHT_API_READ_DATABASE_URL",
                    "HINDSIGHT_API_MIGRATION_DATABASE_URL",
                    "HINDSIGHT_API_DATABASE_CONNECT_HOOK",
                ):
                    environment.pop(name, None)
            log_path = None
            log_handle = None
            if local_app_data:
                log_directory = Path(local_app_data) / "Frankenstein" / "logs"
                log_directory.mkdir(parents=True, exist_ok=True)
                log_path = log_directory / "hindsight-api.log"
                log_handle = log_path.open("wb")
            self._log_path = log_path
            self._log_handle = log_handle
            try:
                self._process = subprocess.Popen(
                    [self.executable, "--host", hostname, "--port", str(port)],
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle if log_handle is not None else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if log_handle is not None else subprocess.DEVNULL,
                    env=environment,
                    cwd=working_directory,
                    shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as exc:
                environment.pop("HINDSIGHT_API_LLM_API_KEY", None)
                self._close_log_handle()
                detail = f" Startup output path: {log_path}." if log_path else ""
                raise HindsightProviderError(
                    f"Unable to launch the managed Hindsight API: {type(exc).__name__}.{detail}"
                ) from exc
            finally:
                environment.pop("HINDSIGHT_API_LLM_API_KEY", None)
                credential_value = None

            deadline = time.monotonic() + self.startup_timeout_seconds
            while time.monotonic() < deadline:
                process = self._process
                if process.poll() is not None:
                    code = process.returncode
                    self._process = None
                    self._active_local_model_name = None
                    self._close_log_handle()
                    detail = f" Startup output: {self._log_path}." if self._log_path else ""
                    raise HindsightProviderError(
                        f"Hindsight exited during startup (exit code {code}).{detail}"
                    )
                if self._ready(timeout_seconds=1.0):
                    time.sleep(0.5)
                    if process.poll() is not None:
                        code = process.returncode
                        self._process = None
                        self._active_local_model_name = None
                        self._close_log_handle()
                        detail = f" Startup output: {self._log_path}." if self._log_path else ""
                        raise HindsightProviderError(
                            f"Hindsight exited during startup (exit code {code}).{detail}"
                        )
                    if self._ready(timeout_seconds=1.0):
                        self._active_local_model_name = selected_model_name
                        return "Frankenstein-managed Hindsight API is healthy."
                time.sleep(0.25)
            self._stop_owned_process()
            detail = f" Startup output: {self._log_path}." if self._log_path else ""
            raise HindsightProviderError(
                f"Hindsight did not become ready before the startup timeout.{detail}"
            )

    def close(self) -> None:
        """Stop only the Hindsight process created by this provider."""
        with self._lifecycle_lock:
            self._stop_owned_process()

    def _close_log_handle(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is not None:
            handle.close()

    def _stop_owned_process(self) -> None:
        process = self._process
        self._process = None
        self._active_local_model_name = None
        if process is None or process.poll() is not None:
            self._close_log_handle()
            return
        try:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        finally:
            self._close_log_handle()

    def retrieve(
        self, request: ContextRequest
    ) -> tuple[ProviderContextRecord, ...]:
        required = "memory" in request.required_sources
        project_id = request.project_id
        if project_id is None:
            if required:
                raise HindsightProviderError(
                    "Required memory retrieval needs a project scope."
                )
            return ()

        if self.config.authorization_scope not in (
            request.security_context.authorization_scopes
        ):
            if required:
                raise HindsightProviderError(
                    "Required memory retrieval is not authorized."
                )
            return ()

        # Resolve only the explicit override or deterministic
        # project-<stable-project-id> bank. Never discover banks or use a
        # shared/user/other-project bank as a fallback.
        bank_id = self.config.bank_id_for_project(project_id)
        if bank_id is None:
            if required:
                raise HindsightProviderError(
                    "No Hindsight bank is mapped to this project."
                )
            return ()

        query = self._build_query(request)
        if not query:
            return ()
        if (
            self.credential_provider is not None
            and self.executable
            and self._process is not None
        ):
            # Re-check the endpoint's active model before each recall only when
            # this provider owns the Hindsight child. Never adopt or restart an
            # unrelated listener as a side effect of retrieval.
            self.start()

        url = (
            f"{self.config.base_url.rstrip('/')}/v1/default/banks/"
            f"{quote(bank_id, safe='')}/memories/recall"
        )
        body = {
            "query": query,
            "budget": "low",
            "max_tokens": self.config.max_tokens,
            "trace": False,
        }
        payload = json.dumps(body).encode("utf-8")
        http_request = Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            with self._opener.open(
                http_request, timeout=self.config.timeout_seconds
            ) as response:
                if response.status != 200:
                    raise HindsightProviderError(
                        f"Hindsight returned HTTP {response.status}."
                    )

                raw_data = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw_data) > _MAX_RESPONSE_BYTES:
                    raise HindsightProviderError(
                        "Hindsight response exceeded the 1 MiB limit."
                    )

                data = json.loads(raw_data.decode("utf-8"))

        except HTTPError as exc:
            detail = ''
            try:
                raw_detail = exc.read(2048)
                detail = raw_detail.decode('utf-8', errors='replace')
                detail = ' '.join(detail.split())[:512]
            except (OSError, ValueError):
                pass
            message = f'Hindsight recall failed with HTTP {exc.code}.'
            if detail:
                message += f' API detail: {detail}'
            raise HindsightProviderError(message) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise HindsightProviderError(
                "Hindsight is unavailable or the recall request timed out."
            ) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HindsightProviderError(
                "Hindsight returned an invalid JSON response."
            ) from exc

        results = data.get("results", []) if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise HindsightProviderError(
                "Hindsight returned an invalid results field."
            )

        records: list[ProviderContextRecord] = []

        for result in results[: self.config.max_results]:
            if not isinstance(result, dict):
                continue

            record_id = result.get("id")
            content = result.get("text")
            record_type = result.get("type", "memory")

            if not isinstance(record_id, str) or not record_id.strip():
                continue
            if not isinstance(content, str) or not content.strip():
                continue
            if not isinstance(record_type, str):
                record_type = "memory"

            records.append(
                ProviderContextRecord(
                    record_id=record_id,
                    title=f"Hindsight memory ({record_type[:64]})",
                    content=content,
                    source_name=f"hindsight:{bank_id}",
                    project_id=project_id,
                    data_class=self.config.data_class,
                    required_authorization_scopes=(
                        self.config.authorization_scope,
                    ),
                )
            )

        return tuple(records)

    @staticmethod
    def _build_query(request: ContextRequest) -> str:
        parts = [request.task_description]
        parts.extend(request.acceptance_criteria)
        parts.extend(request.context_requirements)
        return "\n".join(
            part.strip()
            for part in parts
            if isinstance(part, str) and part.strip()
        )
