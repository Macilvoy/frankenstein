
from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass, field
from typing import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
)

from core.context.models import ContextRequest
from core.context.providers import ProviderContextRecord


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

    def __init__(self, config: HindsightMemoryConfig) -> None:
        self.config = config
        self._opener = build_opener(_RejectRedirects())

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
