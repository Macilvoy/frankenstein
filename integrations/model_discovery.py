"""Read-only model discovery providers for supported harness CLIs."""
from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import Any

from integrations.contracts import (
    CapabilityEvidence,
    EvidenceStatus,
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


class CodexModelDiscoveryProvider:
    """Discover the active Codex provider's picker-visible models via app-server.

    Uses only the documented initialize, modelProvider/list and model/list
    metadata RPCs. It does not create a thread, start a turn, or send a prompt.
    The provider and model catalog are read from the same app-server process.
    """

    harness_id = "codex"

    def __init__(
        self,
        executable: str | None = None,
        *,
        timeout_seconds: float = 20.0,
        max_output_chars: int = 4_000_000,
        page_limit: int = 500,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_output_chars < 1024:
            raise ValueError("max_output_chars must be at least 1024")
        if not 1 <= page_limit <= 1000:
            raise ValueError("page_limit must be between 1 and 1000")
        self.executable = executable or shutil.which("codex")
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self.page_limit = page_limit
        self._lock = threading.RLock()
        self._last_snapshot: dict[tuple[str, str], ModelDescriptor] = {}

    @staticmethod
    def _rpc_request(method: str, request_id: int, params: Mapping[str, object]) -> dict:
        return {"method": method, "id": request_id, "params": dict(params)}

    def _read_catalog(self) -> tuple[str, list[object]]:
        if not self.executable:
            raise RuntimeError("Codex executable was not found")

        command = [self.executable, "app-server", "--listen", "stdio://"]
        environment, _ = build_subprocess_environment(
            None, harness_id=self.harness_id
        )
        process = None
        output_chars = 0
        responses: dict[int, Mapping[str, object]] = {}
        messages: queue.Queue[object] = queue.Queue()

        def read_stdout() -> None:
            try:
                assert process is not None and process.stdout is not None
                for line in process.stdout:
                    messages.put(line)
            except BaseException as exc:
                messages.put(exc)
            finally:
                messages.put(None)

        deadline = time.monotonic() + self.timeout_seconds

        def send(message: Mapping[str, object]) -> None:
            assert process is not None and process.stdin is not None
            process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            process.stdin.flush()

        def receive(request_id: int) -> Mapping[str, object]:
            nonlocal output_chars
            message = responses.pop(request_id, None)
            while message is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, self.timeout_seconds)
                try:
                    line = messages.get(timeout=remaining)
                except queue.Empty:
                    raise subprocess.TimeoutExpired(command, self.timeout_seconds) from None
                if line is None:
                    raise ValueError("Codex app-server response is incomplete")
                if isinstance(line, BaseException):
                    raise RuntimeError("Codex app-server output could not be read") from None
                output_chars += len(line)
                if output_chars > self.max_output_chars:
                    raise ValueError("Codex model catalog output exceeded its limit")
                try:
                    candidate = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    raise ValueError("Codex app-server returned invalid JSONL") from None
                if not isinstance(candidate, Mapping):
                    continue
                response_id = candidate.get("id")
                if not isinstance(response_id, int):
                    continue
                if response_id != request_id:
                    responses[response_id] = candidate
                    continue
                message = candidate

            if "error" in message:
                label = {
                    0: "initialize",
                    1: "provider list",
                    2: "model list",
                }[request_id]
                raise ValueError(f"Codex app-server {label} request failed")
            response = message.get("result")
            if not isinstance(response, Mapping):
                raise ValueError("Codex app-server returned an invalid response")
            return response

        try:
            process = subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="strict",
                bufsize=1,
                shell=False,
            )
        finally:
            environment.clear()

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()
        try:
            send(self._rpc_request(
                "initialize",
                0,
                {
                    "clientInfo": {
                        "name": "frankenstein",
                        "title": "Frankenstein",
                        "version": "0.1.0",
                    }
                },
            ))
            receive(0)
            send({"method": "initialized", "params": {}})
            # Fetch the model catalogue first. On some Codex builds, issuing
            # modelProvider/list first can prevent the subsequent model/list
            # request from being serviced on the same stdio connection.
            send(self._rpc_request(
                "model/list",
                2,
                {"limit": self.page_limit, "includeHidden": False},
            ))
            responses[2] = receive(2)
            send(self._rpc_request("modelProvider/list", 1, {}))
            responses[1] = receive(1)
            if process.poll() is not None and process.returncode != 0:
                raise RuntimeError("Codex app-server model discovery failed")
        except (BrokenPipeError, OSError):
            raise RuntimeError("Codex app-server model discovery failed") from None
        finally:
            # app-server is a long-lived service. Receiving both metadata
            # responses completes discovery; waiting for natural process exit
            # would wait for a server that is designed to keep running.
            if process.stdin is not None and not process.stdin.closed:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            # The reader may still hold the TextIOWrapper's internal lock
            # while blocked in iteration. Joining before close avoids a
            # Windows deadlock between TextIOWrapper.close() and read().
            reader.join(timeout=1)
            if process.stdout is not None and not reader.is_alive():
                process.stdout.close()
            # If the reader did not exit within the bound, leave the pipe
            # open rather than blocking cleanup while closing it from another
            # thread. The reader is daemonized and the child has been reaped.

        provider_id = responses[1].get("defaultProviderId")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("Codex app-server did not identify its default model provider")
        model_data = responses[2].get("data")
        if not isinstance(model_data, list):
            raise ValueError("Codex app-server model catalog has an invalid structure")
        if responses[2].get("nextCursor") is not None:
            raise ValueError(
                "Codex model catalog exceeds the configured single-page discovery limit"
            )
        return provider_id, model_data

    def _read_context_windows(self) -> dict[str, int]:
        """Read optional context metadata from Codex's local debug catalog.

        The app-server model/list response does not expose context-window
        metadata. Codex's debug catalog does, but it is diagnostic/unstable
        output, so failure must never make normal model discovery fail.
        """
        if not self.executable:
            return {}
        command = [self.executable, "debug", "models"]
        environment, _ = build_subprocess_environment(
            None, harness_id=self.harness_id
        )
        try:
            try:
                result = subprocess.run(
                    command,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="strict",
                    timeout=min(self.timeout_seconds, 10.0),
                    check=False,
                    shell=False,
                )
            except (OSError, subprocess.SubprocessError, UnicodeError):
                return {}
        finally:
            environment.clear()

        output = result.stdout or ""
        if result.returncode != 0 or len(output) > self.max_output_chars:
            return {}
        try:
            payload = json.loads(output)
        except (json.JSONDecodeError, TypeError):
            return {}
        rows = payload.get("models") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list):
            return {}

        context_windows: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            slug = row.get("slug")
            value = row.get("context_window")
            if (
                isinstance(slug, str)
                and slug.strip()
                and isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            ):
                context_windows[slug.casefold()] = value
        return context_windows

    @staticmethod
    def _parse_model(row: object, provider_id: str) -> ModelDescriptor | None:
        if not isinstance(row, Mapping):
            return None
        identifier = row.get("model")
        if not isinstance(identifier, str) or not identifier.strip():
            return None
        display_name = row.get("displayName")
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = identifier

        modalities = row.get("inputModalities")
        capabilities: list[CapabilityEvidence] = []
        if isinstance(modalities, list):
            for modality in modalities:
                if modality == "text":
                    capabilities.append(CapabilityEvidence(
                        "text-input",
                        EvidenceStatus.VERIFIED,
                        source="codex.app-server.model/list",
                    ))
                elif modality == "image":
                    capabilities.append(CapabilityEvidence(
                        "image-input",
                        EvidenceStatus.VERIFIED,
                        source="codex.app-server.model/list",
                    ))

        try:
            return ModelDescriptor(
                identifier=identifier,
                provider=provider_id,
                display_name=display_name,
                local=None,
                capabilities=tuple(capabilities),
            )
        except (TypeError, ValueError):
            return None

    def list_models(self, harness_id: str) -> tuple[ModelDescriptor, ...]:
        if harness_id.casefold() != self.harness_id:
            raise NotImplementedError(
                f"No model catalog provider is configured for {harness_id}"
            )
        provider_id, rows = self._read_catalog()
        context_windows = self._read_context_windows()
        models: list[ModelDescriptor] = []
        snapshot: dict[tuple[str, str], ModelDescriptor] = {}
        for row in rows:
            model = self._parse_model(row, provider_id)
            if model is None:
                continue
            context_window = context_windows.get(model.identifier.casefold())
            if context_window is not None:
                from dataclasses import replace

                model = replace(model, context_window=context_window)
            key = (provider_id.casefold(), model.identifier.casefold())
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
        key = (model.provider.casefold(), model.identifier.casefold())
        with self._lock:
            discovered = self._last_snapshot.get(key)
        compatible = harness_id.casefold() == self.harness_id and discovered is not None
        return ExecutionCompatibility(
            harness_id=harness_id,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=compatible,
            diagnostic=(
                "Model is present in the active Codex app-server provider catalog; "
                "authentication and live request acceptance have not been tested."
                if compatible
                else "Model is not present in the latest Codex provider catalog."
            ),
        )


class HermesModelDiscoveryProvider:
    """Discover the active Hermes model from its read-only config command.

    Hermes currently exposes the active model/provider through
    `hermes config get model --json`. This is configuration discovery, not a
    provider-wide catalog. The command may include an API key; only the model
    and provider fields are retained, and diagnostics never include output.
    """

    harness_id = "hermes"

    def __init__(
        self,
        executable: str | None = None,
        *,
        timeout_seconds: float = 10.0,
        max_output_chars: int = 256_000,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_output_chars < 1024:
            raise ValueError("max_output_chars must be at least 1024")
        self.executable = executable or shutil.which("hermes")
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self._lock = threading.RLock()
        self._last_snapshot: dict[tuple[str, str], ModelDescriptor] = {}

    @staticmethod
    def _parse_active_model(payload: object) -> ModelDescriptor:
        if not isinstance(payload, Mapping):
            raise ValueError("Hermes model configuration has an invalid structure")
        identifier = payload.get("default")
        provider = payload.get("provider")
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("Hermes model configuration has no active model")
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("Hermes model configuration has no active provider")
        try:
            return ModelDescriptor(
                identifier=identifier,
                provider=provider,
                display_name=identifier,
                local=None,
            )
        except (TypeError, ValueError):
            raise ValueError("Hermes model configuration has invalid model identity") from None

    def list_models(self, harness_id: str) -> tuple[ModelDescriptor, ...]:
        if harness_id.casefold() != self.harness_id:
            raise NotImplementedError(
                f"No model catalog provider is configured for {harness_id}"
            )
        if not self.executable:
            raise RuntimeError("Hermes executable was not found")

        command = [self.executable, "config", "get", "model", "--json"]
        environment, _ = build_subprocess_environment(
            None, harness_id=self.harness_id
        )
        try:
            result = subprocess.run(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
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
            raise RuntimeError("Hermes active model configuration command failed")
        output = result.stdout or ""
        if len(output) > self.max_output_chars:
            raise ValueError("Hermes model configuration output exceeded its limit")
        try:
            payload: Any = json.loads(output)
        except (json.JSONDecodeError, TypeError):
            raise ValueError("Hermes model configuration returned invalid JSON") from None

        model = self._parse_active_model(payload)
        key = (model.provider.casefold(), model.identifier.casefold())
        with self._lock:
            self._last_snapshot = {key: model}
        return (model,)

    def resolve(
        self,
        harness: HarnessInspection,
        model: ModelDescriptor,
    ) -> ExecutionCompatibility:
        harness_id = harness.descriptor.identifier
        key = (model.provider.casefold(), model.identifier.casefold())
        with self._lock:
            discovered = self._last_snapshot.get(key)
        compatible = (
            harness_id.casefold() == self.harness_id and discovered is not None
        )
        return ExecutionCompatibility(
            harness_id=harness_id,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=compatible,
            diagnostic=(
                "Model matches the active Hermes configuration; this is not a "
                "provider-wide catalog, and authentication/live request acceptance "
                "have not been tested."
                if compatible
                else "Model does not match the latest active Hermes model configuration."
            ),
        )


class CompositeModelDiscoveryProvider:
    """Dispatch model catalog and compatibility requests to harness providers."""

    def __init__(self, providers: tuple[object, ...]) -> None:
        mapping: dict[str, object] = {}
        for provider in providers:
            harness_id = getattr(provider, "harness_id", None)
            if not isinstance(harness_id, str) or not harness_id.strip():
                raise ValueError("Every model discovery provider needs a harness_id")
            key = harness_id.casefold()
            if key in mapping:
                raise ValueError(f"Duplicate model discovery provider for {harness_id}")
            mapping[key] = provider
        self._providers = mapping

    def _provider(self, harness_id: str):
        provider = self._providers.get(harness_id.casefold())
        if provider is None:
            raise NotImplementedError(
                f"No model catalog provider is configured for {harness_id}"
            )
        return provider

    def list_models(self, harness_id: str) -> tuple[ModelDescriptor, ...]:
        return tuple(self._provider(harness_id).list_models(harness_id))

    def resolve(
        self,
        harness: HarnessInspection,
        model: ModelDescriptor,
    ) -> ExecutionCompatibility:
        return self._provider(harness.descriptor.identifier).resolve(harness, model)
