"""Trusted local-model inference gateway over supervisor-owned inference IPC.

The handler accepts only a small OpenAI-compatible route allowlist and always
connects to a fixed loopback origin. The upstream API key is resolved into an
execution-bound credential lease and is never copied into the harness process.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import UUID, uuid4

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.authorization import (
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from core.credentials.leases import (
    CredentialLease,
    CredentialLeaseError,
    CredentialLeaseRegistry,
)
from core.credentials.lifecycle_manager import CredentialLifecycleManager
from core.credentials.providers import OSCredentialStoreProvider
from core.credentials.references import (
    CredentialReference,
    CredentialReferenceRegistry,
)
from core.credentials.resolver import CredentialResolver
from core.credentials.scope import CredentialProviderRegistry, CredentialScopeResolver
from core.credentials.state import CredentialIdentity, CredentialLifecycleStorage
from core.credentials.policy_config import load_credential_policies
from integrations.local_model_endpoint import (
    LocalModelDiscoveryError,
    LocalOpenAIModelDiscovery,
)
from integrations.contracts import ModelDescriptor
from core.inference_ipc_protocol import (
    FrameKind,
    InferenceFrame,
    decode_control,
)

LOCAL_MODEL_CREDENTIAL_ID = "local-model-api-key"
LOCAL_MODEL_SYSTEM_PROJECT = "frankenstein-system"
LOCAL_MODEL_SYSTEM_TASK = "database-bootstrap"
LOCAL_MODEL_REQUESTER = "frankenstein-local"
LOCAL_MODEL_INTERNAL_HARNESS = "frankenstein"
LOCAL_MODEL_ALLOWED_HARNESSES = frozenset({"hermes", "omp"})
DEFAULT_UPSTREAM_HOST = "127.0.0.1"
DEFAULT_UPSTREAM_PORT = 49994
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 600.0
MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 64 * 1024
MAX_GATEWAY_STREAMS = 8


class LocalModelInferenceGatewayError(RuntimeError):
    """Safe failure from trusted local-model gateway setup or operation."""


def local_model_credential_reference() -> CredentialReference:
    return CredentialReference(
        id=LOCAL_MODEL_CREDENTIAL_ID,
        scope="user-global",
        provider="os_credential_store",
        key=LOCAL_MODEL_CREDENTIAL_ID,
        type="api_key",
        metadata={"description": "Shared local model endpoint API key"},
    )


def default_local_model_credential_directories(
    environ: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    values = os.environ if environ is None else environ
    local_app_data = values.get("LOCALAPPDATA")
    if isinstance(local_app_data, str) and local_app_data.strip():
        root = Path(local_app_data)
    else:
        root = Path.home() / ".local" / "share"
    base = root / "Frankenstein" / "credentials"
    lifecycle_directory = Path(values.get(
        "FRANKENSTEIN_CREDENTIAL_LIFECYCLE_DIR",
        base / "lifecycle",
    ))
    audit_directory = Path(values.get(
        "FRANKENSTEIN_CREDENTIAL_AUDIT_DIR",
        base / "audit",
    ))
    return lifecycle_directory, audit_directory


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_field")
        result[key] = value
    return result


def _strict_json_object(raw: bytes) -> dict[str, object]:
    value = json.loads(
        raw.decode("utf-8", errors="strict"),
        object_pairs_hook=_reject_duplicate_json_keys,
        parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
    )
    if not isinstance(value, dict):
        raise ValueError("json_object_required")
    return value


def _request_context(
    *,
    execution_id: str,
    operation: str,
    requester_kind: str = "system",
) -> CredentialAuthorizationRequest:
    return CredentialAuthorizationRequest(
        credential_id=LOCAL_MODEL_CREDENTIAL_ID,
        execution_id=execution_id,
        role="system" if requester_kind == "system" else "operator",
        harness=LOCAL_MODEL_INTERNAL_HARNESS,
        operation=operation,
        requester_id=LOCAL_MODEL_REQUESTER,
        requester_kind=requester_kind,
        project_id=LOCAL_MODEL_SYSTEM_PROJECT,
        task_id=LOCAL_MODEL_SYSTEM_TASK,
    )


@dataclass(slots=True)
class _GatewayStream:
    stream_id: UUID
    method: str
    path: str
    accept: str
    error_code: str | None = None
    body: bytearray = field(default_factory=bytearray)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    connection: http.client.HTTPConnection | None = None
    thread: threading.Thread | None = None


class LocalModelInferenceGatewayHandler:
    """Supervisor-only frame handler; one credential lease per execution."""

    def __init__(
        self,
        *,
        lease: CredentialLease,
        audit_storage: CredentialAuditStorage,
        execution_id: str,
        lease_registry: CredentialLeaseRegistry | None = None,
        target_harness: str,
        task_id: str,
        attempt_id: str,
        upstream_host: str = DEFAULT_UPSTREAM_HOST,
        upstream_port: int = DEFAULT_UPSTREAM_PORT,
        timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
        max_request_body_bytes: int = MAX_REQUEST_BODY_BYTES,
        model: ModelDescriptor | None = None,
        model_discovery: LocalOpenAIModelDiscovery | None = None,
        preferred_model_id: str | None = None,
    ) -> None:
        if not isinstance(lease, CredentialLease):
            raise LocalModelInferenceGatewayError("Inference credential lease is invalid.")
        if not isinstance(audit_storage, CredentialAuditStorage):
            raise LocalModelInferenceGatewayError("Inference audit storage is invalid.")
        if lease_registry is not None and not isinstance(lease_registry, CredentialLeaseRegistry):
            raise LocalModelInferenceGatewayError("Inference lease registry is invalid.")
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise LocalModelInferenceGatewayError("Inference execution identity is invalid.")
        if target_harness not in LOCAL_MODEL_ALLOWED_HARNESSES:
            raise LocalModelInferenceGatewayError("Inference harness is not permitted.")
        if not isinstance(task_id, str) or not task_id.strip():
            raise LocalModelInferenceGatewayError("Inference task identity is invalid.")
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise LocalModelInferenceGatewayError("Inference attempt identity is invalid.")
        try:
            is_loopback = ipaddress.ip_address(upstream_host).is_loopback
        except (TypeError, ValueError):
            is_loopback = False
        if not is_loopback:
            raise LocalModelInferenceGatewayError("Inference upstream host is not permitted.")
        if type(upstream_port) is not int or not 1 <= upstream_port <= 65535:
            raise LocalModelInferenceGatewayError("Inference upstream port is invalid.")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 1 <= timeout_seconds <= 600
        ):
            raise LocalModelInferenceGatewayError("Inference upstream timeout is invalid.")
        if (
            type(max_request_body_bytes) is not int
            or not 1 <= max_request_body_bytes <= MAX_REQUEST_BODY_BYTES
        ):
            raise LocalModelInferenceGatewayError("Inference request budget is invalid.")

        self._lease = lease
        self._lease_registry = lease_registry or CredentialLeaseRegistry()
        self._audit_storage = audit_storage
        self._execution_id = execution_id
        self._target_harness = target_harness
        self._task_id = task_id
        self._attempt_id = attempt_id
        self._upstream_host = upstream_host
        self._upstream_port = upstream_port
        self._timeout_seconds = float(timeout_seconds)
        if model is not None and not isinstance(model, ModelDescriptor):
            raise LocalModelInferenceGatewayError("Detected local model descriptor is invalid.")
        self._model = model
        self._model_discovery = model_discovery or LocalOpenAIModelDiscovery(
            host=upstream_host, port=upstream_port, timeout_seconds=min(float(timeout_seconds), 10.0),
        )
        self._preferred_model_id = preferred_model_id
        self._max_request_body_bytes = max_request_body_bytes
        self._lock = threading.RLock()
        self._streams: dict[UUID, _GatewayStream] = {}
        self._closed = False

    @property
    def model(self) -> ModelDescriptor | None:
        """Model detected from the endpoint catalog for this execution."""
        return self._model

    @property
    def model_id(self) -> str | None:
        return self._model.identifier if self._model is not None else None

    def handle_frame(
        self,
        frame: InferenceFrame,
        send_frame: Callable[[InferenceFrame], None],
    ) -> None:
        """Consume one already-sequenced request frame without blocking on HTTP."""
        if not isinstance(frame, InferenceFrame) or not callable(send_frame):
            raise LocalModelInferenceGatewayError("Inference frame dispatch is invalid.")
        with self._lock:
            if self._closed:
                raise LocalModelInferenceGatewayError("Inference gateway is closed.")

            if frame.kind is FrameKind.REQUEST_START:
                if frame.stream_id in self._streams:
                    raise LocalModelInferenceGatewayError("Inference stream is already active.")
                if len(self._streams) >= MAX_GATEWAY_STREAMS:
                    raise LocalModelInferenceGatewayError("Inference gateway stream limit was reached.")
                self._streams[frame.stream_id] = self._new_stream(frame)
                return

            stream = self._streams.get(frame.stream_id)
            if stream is None:
                if frame.kind is FrameKind.CANCEL:
                    return
                raise LocalModelInferenceGatewayError("Inference stream is unavailable.")

            if frame.kind is FrameKind.REQUEST_DATA:
                if stream.error_code is None:
                    if len(stream.body) + len(frame.payload) > self._max_request_body_bytes:
                        stream.error_code = "request_too_large"
                    else:
                        stream.body.extend(frame.payload)
                return

            if frame.kind is FrameKind.CANCEL:
                stream.cancel_event.set()
                connection = stream.connection
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass
                if stream.thread is None:
                    self._streams.pop(frame.stream_id, None)
                return

            if frame.kind is not FrameKind.REQUEST_END:
                raise LocalModelInferenceGatewayError("Inference request frame direction is invalid.")

            if stream.error_code is not None:
                self._streams.pop(frame.stream_id, None)
                self._send_error(send_frame, frame.stream_id, stream.error_code)
                return

            if stream.method == "GET" and stream.body:
                self._streams.pop(frame.stream_id, None)
                self._send_error(send_frame, frame.stream_id, "invalid_request")
                return

            if stream.method == "POST":
                try:
                    _strict_json_object(bytes(stream.body))
                except (UnicodeError, ValueError, TypeError, RecursionError):
                    self._streams.pop(frame.stream_id, None)
                    self._send_error(send_frame, frame.stream_id, "invalid_request")
                    return

            worker = threading.Thread(
                target=self._perform_request,
                args=(stream, send_frame),
                name=f"frankenstein-inference-http-{str(frame.stream_id)[:8]}",
                daemon=True,
            )
            stream.thread = worker
            worker.start()

    @staticmethod
    def _new_stream(frame: InferenceFrame) -> _GatewayStream:
        try:
            metadata = decode_control(frame)
        except Exception:
            return _GatewayStream(
                stream_id=frame.stream_id,
                method="",
                path="",
                accept="application/json",
                error_code="invalid_request",
            )

        method = metadata.get("method")
        path = metadata.get("path")
        headers = metadata.get("headers", {})
        if (
            set(metadata) - {"method", "path", "headers"}
            or not isinstance(method, str)
            or len(method) > 16
            or not isinstance(path, str)
            or len(path) > 128
            or not isinstance(headers, dict)
            or not all(
                isinstance(key, str) and isinstance(value, str)
                and len(key) <= 64 and len(value) <= 1024
                for key, value in headers.items()
            )
        ):
            return _GatewayStream(
                stream_id=frame.stream_id,
                method="",
                path="",
                accept="application/json",
                error_code="invalid_request",
            )

        normalized_headers = {key.casefold(): value for key, value in headers.items()}
        if len(normalized_headers) != len(headers):
            error_code = "invalid_request"
        elif set(normalized_headers) - {"content-type", "accept"}:
            error_code = "invalid_request"
        else:
            error_code = None

        method = method.upper()
        if path == "/v1/chat/completions":
            if method != "POST":
                error_code = "route_not_allowed"
            content_type = normalized_headers.get("content-type", "application/json").strip()
            normalized_content_type = content_type.casefold()
            if (
                normalized_content_type != "application/json"
                and not normalized_content_type.startswith("application/json;")
            ):
                error_code = "invalid_request"
        elif path == "/v1/models":
            if method != "GET":
                error_code = "route_not_allowed"
        else:
            error_code = "route_not_allowed"

        accept = normalized_headers.get("accept", "application/json").strip()
        accepted_values = {part.strip().casefold() for part in accept.split(",")}
        if not accepted_values.issubset({"application/json", "text/event-stream", "*/*"}):
            error_code = "invalid_request"

        if any("\r" in value or "\n" in value for value in normalized_headers.values()):
            error_code = "invalid_request"

        return _GatewayStream(
            stream_id=frame.stream_id,
            method=method,
            path=path,
            accept=accept,
            error_code=error_code,
        )

    @staticmethod
    def _send_error(
        send_frame: Callable[[InferenceFrame], None],
        stream_id: UUID,
        code: str,
    ) -> None:
        payload = json.dumps({"code": code}, separators=(",", ":")).encode("utf-8")
        send_frame(InferenceFrame(FrameKind.ERROR, stream_id, payload))

    def _perform_request(
        self,
        stream: _GatewayStream,
        send_frame: Callable[[InferenceFrame], None],
    ) -> None:
        connection = None
        response_started = False
        try:
            if stream.cancel_event.is_set():
                return

            credential = self._lease.get(
                LOCAL_MODEL_CREDENTIAL_ID,
                execution_id=self._execution_id,
                harness_id=LOCAL_MODEL_INTERNAL_HARNESS,
            )
            api_key = credential.reveal()
            connection = http.client.HTTPConnection(
                self._upstream_host,
                self._upstream_port,
                timeout=self._timeout_seconds,
            )
            with self._lock:
                if stream.cancel_event.is_set() or self._closed:
                    connection.close()
                    return
                stream.connection = connection

            headers = {
                "Authorization": f"Bearer {api_key}",
                "Accept": stream.accept,
            }
            body = bytes(stream.body)
            if stream.method == "POST":
                headers["Content-Type"] = "application/json"
                # Re-resolve for every completion, not just task launch. If the
                # operator swaps the model while a harness is running, the next
                # request follows the newly served model automatically.
                selection = self._model_discovery.discover(
                    api_key,
                    preferred_model_id=self._preferred_model_id,
                )
                request_payload = _strict_json_object(body)
                request_payload["model"] = selection.descriptor.identifier
                body = json.dumps(request_payload, separators=(",", ":")).encode("utf-8")
                with self._lock:
                    self._model = selection.descriptor
            connection.request(stream.method, stream.path, body=body, headers=headers)
            response = connection.getresponse()
            if stream.cancel_event.is_set():
                return

            content_type = response.getheader("Content-Type") or "application/octet-stream"
            start_payload = json.dumps(
                {
                    "status": response.status,
                    "headers": {"content-type": content_type},
                },
                separators=(",", ":"),
            ).encode("utf-8")
            send_frame(InferenceFrame(FrameKind.RESPONSE_START, stream.stream_id, start_payload))
            response_started = True

            read_chunk = getattr(response, "read1", response.read)
            while not stream.cancel_event.is_set():
                chunk = read_chunk(RESPONSE_CHUNK_BYTES)
                if not chunk:
                    break
                send_frame(InferenceFrame(FrameKind.RESPONSE_DATA, stream.stream_id, chunk))

            if not stream.cancel_event.is_set():
                send_frame(InferenceFrame(FrameKind.RESPONSE_END, stream.stream_id))
        except CredentialLeaseError:
            if not stream.cancel_event.is_set():
                self._try_send_error(send_frame, stream.stream_id, "credential_unavailable")
        except LocalModelDiscoveryError:
            if not stream.cancel_event.is_set():
                self._try_send_error(send_frame, stream.stream_id, "model_unavailable")
        except socket.timeout:
            if not stream.cancel_event.is_set():
                self._try_send_error(send_frame, stream.stream_id, "upstream_timeout")
        except (OSError, http.client.HTTPException):
            if not stream.cancel_event.is_set():
                self._try_send_error(send_frame, stream.stream_id, "upstream_unavailable")
        except Exception:
            if not stream.cancel_event.is_set():
                self._try_send_error(
                    send_frame,
                    stream.stream_id,
                    "upstream_response_failed" if response_started else "upstream_unavailable",
                )
        finally:
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
            with self._lock:
                self._streams.pop(stream.stream_id, None)

    @staticmethod
    def _try_send_error(
        send_frame: Callable[[InferenceFrame], None],
        stream_id: UUID,
        code: str,
    ) -> None:
        try:
            LocalModelInferenceGatewayHandler._send_error(send_frame, stream_id, code)
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            streams = tuple(self._streams.values())
            self._streams.clear()
            for stream in streams:
                stream.cancel_event.set()
                if stream.connection is not None:
                    try:
                        stream.connection.close()
                    except OSError:
                        pass

        workers_still_active = False
        for stream in streams:
            if stream.thread is not None and stream.thread is not threading.current_thread():
                stream.thread.join(timeout=5.0)
                workers_still_active = workers_still_active or stream.thread.is_alive()

        self._lease.close()
        try:
            self._audit_storage.append(
                event_type="credential.lease_closed",
                credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                actor_type="system",
                actor_id=LOCAL_MODEL_REQUESTER,
                execution_id=self._execution_id,
                harness_id=self._target_harness,
                outcome="success",
                reason_code="inference_gateway_closed",
            )
        except Exception:
            raise LocalModelInferenceGatewayError(
                "Inference credential lease closure could not be audited."
            ) from None
        if workers_still_active:
            raise LocalModelInferenceGatewayError(
                "Inference gateway workers did not stop during teardown."
            )

    def __repr__(self) -> str:
        return (
            "LocalModelInferenceGatewayHandler("
            f"execution_id={self._execution_id!r}, "
            f"harness={self._target_harness!r}, "
            f"closed={self._closed}, credential=[REDACTED])"
        )


class LocalModelInferenceHandlerFactory:
    """Trusted composition that resolves the local-model key into one lease."""

    def __init__(
        self,
        *,
        policy_path: str | Path,
        lifecycle_directory: str | Path,
        audit_directory: str | Path,
        provider_factory: Callable[[], Any] | None = None,
        upstream_host: str = DEFAULT_UPSTREAM_HOST,
        upstream_port: int = DEFAULT_UPSTREAM_PORT,
        timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
        model_discovery: LocalOpenAIModelDiscovery | None = None,
        preferred_model_id: str | None = None,
    ) -> None:
        self.policy_path = Path(policy_path)
        self.lifecycle_directory = Path(lifecycle_directory)
        self.audit_directory = Path(audit_directory)
        self.provider_factory = provider_factory or OSCredentialStoreProvider
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.timeout_seconds = timeout_seconds
        self.model_discovery = model_discovery or LocalOpenAIModelDiscovery(
            host=upstream_host, port=upstream_port, timeout_seconds=min(timeout_seconds, 10.0),
        )
        self.preferred_model_id = preferred_model_id

    def __call__(
        self,
        task_id: str,
        attempt_id: str,
        harness_id: str,
        execution_id: str,
    ) -> LocalModelInferenceGatewayHandler:
        if harness_id not in LOCAL_MODEL_ALLOWED_HARNESSES:
            raise LocalModelInferenceGatewayError("Inference harness is not permitted.")
        if not all(isinstance(value, str) and value.strip() for value in (
            task_id, attempt_id, execution_id,
        )):
            raise LocalModelInferenceGatewayError("Inference execution selectors are invalid.")

        lease: CredentialLease | None = None
        lease_audited = False
        try:
            reference = local_model_credential_reference()
            provider = self.provider_factory()
            provider_registry = CredentialProviderRegistry((provider,))
            policies = load_credential_policies(self.policy_path)
            authorizer = CredentialAuthorizer(**policies)
            lifecycle_storage = CredentialLifecycleStorage(
                self.lifecycle_directory,
                permitted_scope="user-global",
            )
            audit_storage = CredentialAuditStorage(
                self.audit_directory,
                scope="user-global",
            )
            lease_registry = CredentialLeaseRegistry()
            lifecycle_manager = CredentialLifecycleManager(
                storage=lifecycle_storage,
                authorizer=authorizer,
                provider_registry=provider_registry,
                lease_registry=lease_registry,
                audit_storage=audit_storage,
            )
            identity = CredentialIdentity(
                scope="user-global",
                credential_id=LOCAL_MODEL_CREDENTIAL_ID,
            )
            record = lifecycle_storage.get(identity)
            if record is None:
                lifecycle_manager.initialize(
                    reference,
                    _request_context(
                        execution_id=execution_id,
                        operation="initialize",
                    ),
                )
            elif record.status != "active":
                raise LocalModelInferenceGatewayError(
                    "Local-model credential is revoked."
                )

            lease = CredentialLease(
                execution_id=execution_id,
                harness_id=LOCAL_MODEL_INTERNAL_HARNESS,
                credentials={},
                allowed_credential_ids=frozenset({LOCAL_MODEL_CREDENTIAL_ID}),
            )
            resolver = CredentialResolver(
                scope_resolver=CredentialScopeResolver(
                    user_registry=CredentialReferenceRegistry((reference,)),
                ),
                authorizer=authorizer,
                provider_registry=provider_registry,
                lifecycle_storages={"user-global": lifecycle_storage},
                lease_registry=lease_registry,
            )
            request = _request_context(
                execution_id=execution_id,
                operation="inference.gateway",
            )
            decision = authorizer.authorize(request)
            if decision.authorized is not True:
                audit_storage.append(
                    event_type="credential.authorization",
                    credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                    actor_type="system",
                    actor_id=LOCAL_MODEL_REQUESTER,
                    execution_id=execution_id,
                    harness_id=harness_id,
                    outcome="denied",
                    reason_code="inference.gateway",
                )
                raise LocalModelInferenceGatewayError(
                    "Local-model inference credential access was denied."
                )
            audit_storage.append(
                event_type="credential.authorization",
                credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                actor_type="system",
                actor_id=LOCAL_MODEL_REQUESTER,
                execution_id=execution_id,
                harness_id=harness_id,
                outcome="success",
                reason_code="inference.gateway",
            )
            resolver.resolve(
                request,
                allowed_scopes=("user-global",),
                lease=lease,
            )
            audit_storage.append(
                event_type="credential.lease_created",
                credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                actor_type="system",
                actor_id=LOCAL_MODEL_REQUESTER,
                execution_id=execution_id,
                harness_id=harness_id,
                outcome="success",
                reason_code="inference_gateway",
            )
            audit_storage.append(
                event_type="credential.resolved",
                credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                actor_type="system",
                actor_id=LOCAL_MODEL_REQUESTER,
                execution_id=execution_id,
                harness_id=harness_id,
                outcome="success",
                reason_code="inference_gateway",
            )
            lease_audited = True
            api_key = lease.get(
                LOCAL_MODEL_CREDENTIAL_ID,
                execution_id=execution_id,
                harness_id=LOCAL_MODEL_INTERNAL_HARNESS,
            ).reveal()
            try:
                selection = self.model_discovery.discover(
                    api_key,
                    preferred_model_id=self.preferred_model_id,
                )
            except LocalModelDiscoveryError:
                raise LocalModelInferenceGatewayError(
                    "The active local model could not be detected from the endpoint."
                ) from None
            finally:
                api_key = None
            return LocalModelInferenceGatewayHandler(
                lease=lease,
                audit_storage=audit_storage,
                execution_id=execution_id,
                lease_registry=lease_registry,
                target_harness=harness_id,
                task_id=task_id,
                attempt_id=attempt_id,
                upstream_host=self.upstream_host,
                upstream_port=self.upstream_port,
                timeout_seconds=self.timeout_seconds,
                model=selection.descriptor,
                model_discovery=self.model_discovery,
                preferred_model_id=self.preferred_model_id,
            )
        except LocalModelInferenceGatewayError:
            if lease is not None:
                lease.close()
                if lease_audited:
                                    audit_storage.append(
                                        event_type="credential.lease_closed",
                                        credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                                        actor_type="system",
                                        actor_id=LOCAL_MODEL_REQUESTER,
                                        execution_id=execution_id,
                                        harness_id=harness_id,
                                        outcome="success",
                                        reason_code="inference_gateway",
                                    )
            raise
        except Exception:
            if lease is not None:
                lease.close()
                if lease_audited:
                                    audit_storage.append(
                                        event_type="credential.lease_closed",
                                        credential_id=LOCAL_MODEL_CREDENTIAL_ID,
                                        actor_type="system",
                                        actor_id=LOCAL_MODEL_REQUESTER,
                                        execution_id=execution_id,
                                        harness_id=harness_id,
                                        outcome="success",
                                        reason_code="inference_gateway",
                                    )
            raise LocalModelInferenceGatewayError(
                "Local-model inference gateway could not be initialized."
            ) from None


def create_local_model_inference_handler_factory(
    *,
    policy_path: str | Path | None = None,
    lifecycle_directory: str | Path | None = None,
    audit_directory: str | Path | None = None,
    provider_factory: Callable[[], Any] | None = None,
    upstream_host: str = DEFAULT_UPSTREAM_HOST,
    upstream_port: int = DEFAULT_UPSTREAM_PORT,
    timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
    model_discovery: LocalOpenAIModelDiscovery | None = None,
    preferred_model_id: str | None = None,
) -> LocalModelInferenceHandlerFactory:
    """Build the installed trusted handler factory from deployment-owned paths."""
    default_lifecycle, default_audit = default_local_model_credential_directories()
    selected_policy = (
        Path(policy_path)
        if policy_path is not None
        else Path(os.environ.get(
            "FRANKENSTEIN_CREDENTIAL_POLICY_PATH",
            Path(__file__).resolve().parents[1] / "config" / "credential-authorization-policy.json",
        ))
    )
    return LocalModelInferenceHandlerFactory(
        policy_path=selected_policy,
        lifecycle_directory=lifecycle_directory or default_lifecycle,
        audit_directory=audit_directory or default_audit,
        provider_factory=provider_factory,
        upstream_host=upstream_host,
        upstream_port=upstream_port,
        timeout_seconds=timeout_seconds,
        model_discovery=model_discovery,
        preferred_model_id=(
            preferred_model_id
            if preferred_model_id is not None
            else os.environ.get("FRANKENSTEIN_LOCAL_MODEL_ID")
        ),
    )
