"""Read-only model discovery for supported harness CLIs.

The OMP provider consumes its documented machine-readable model catalog. It
never refreshes the catalog explicitly, invokes command-backed credentials, or
loads ambient extensions. Authentication and live execution remain separate
checks.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections.abc import Mapping
from typing import Any

from integrations.contracts import (
    ExecutionCompatibility,
    HarnessInspection,
    ModelDescriptor,
)
from integrations.credential_runtime import build_subprocess_environment


class OmpModelDiscoveryProvider:
    """Discover chat models exposed by the installed Oh My Pi CLI.

    The omp models --json command is a metadata-only listing operation.
    Ambient extensions are disabled so discovery does not execute arbitrary
    extension code. Provider credentials are not tested and no model request
    is sent.
    """

    harness_id = "omp"

    def __init__(
        self,
        executable: str | None = None,
        *,
        timeout_seconds: float = 15.0,
        max_output_chars: int = 4_000_000,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_output_chars < 1024:
            raise ValueError("max_output_chars must be at least 1024")
        self.executable = executable or shutil.which("omp")
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self._lock = threading.RLock()
        self._last_snapshot: dict[str, ModelDescriptor] = {}

    @staticmethod
    def _positive_integer(value: object) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return None
        return value

    @classmethod
    def _parse_model(cls, row: object) -> ModelDescriptor | None:
        if not isinstance(row, Mapping) or row.get("kind") != "chat":
            return None

        provider = row.get("provider")
        identifier = row.get("id")
        selector = row.get("selector")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (provider, identifier, selector)
        ):
            return None
        if selector != f"{provider}/{identifier}":
            return None

        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            name = identifier

        context_window = cls._positive_integer(row.get("contextWindow"))
        max_output_tokens = cls._positive_integer(row.get("maxTokens"))

        try:
            return ModelDescriptor(
                identifier=selector,
                provider=provider,
                display_name=name,
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                local=None,
            )
        except (TypeError, ValueError):
            return None

    def list_models(self, harness_id: str) -> tuple[ModelDescriptor, ...]:
        if harness_id.casefold() != self.harness_id:
            raise NotImplementedError(
                f"No model catalog provider is configured for {harness_id}"
            )
        if not self.executable:
            raise RuntimeError("Oh My Pi executable was not found")

        command = [
            self.executable,
            "models",
            "--json",
            "--no-extensions",
        ]
        environment, _ = build_subprocess_environment(
            None, harness_id=self.harness_id
        )
        try:
            result = subprocess.run(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="strict",
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
        finally:
            environment.clear()

        if result.returncode != 0:
            raise RuntimeError("Oh My Pi model catalog command failed")
        output = result.stdout or ""
        if len(output) > self.max_output_chars:
            raise ValueError("Oh My Pi model catalog output exceeded its limit")

        try:
            payload: Any = json.loads(output)
        except (json.JSONDecodeError, TypeError):
            raise ValueError("Oh My Pi model catalog returned invalid JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ValueError("Oh My Pi model catalog has an invalid structure")

        models: list[ModelDescriptor] = []
        snapshot: dict[str, ModelDescriptor] = {}
        for row in payload["models"]:
            model = self._parse_model(row)
            if model is None:
                continue
            key = model.identifier.casefold()
            if key in snapshot:
                continue
            snapshot[key] = model
            models.append(model)

        with self._lock:
            self._last_snapshot = snapshot
        return tuple(models)

    def resolve(
        self,
        harness: HarnessInspection,
        model: ModelDescriptor,
    ) -> ExecutionCompatibility:
        harness_id = harness.descriptor.identifier
        compatible = False
        if harness_id.casefold() == self.harness_id:
            with self._lock:
                discovered = self._last_snapshot.get(model.identifier.casefold())
            compatible = (
                discovered is not None
                and discovered.provider.casefold() == model.provider.casefold()
            )

        return ExecutionCompatibility(
            harness_id=harness_id,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=compatible,
            diagnostic=(
                "Model is present in the OMP chat catalog; authentication and "
                "live request acceptance have not been tested."
                if compatible
                else "Model is not present in the latest OMP chat catalog."
            ),
        )
