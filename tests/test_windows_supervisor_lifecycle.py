from __future__ import annotations

import base64
import io
import tempfile
import threading
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations.windows_process_supervision import SupervisorJournalRecord, SupervisorRequest
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_capture import RedactedOutputSpool
from core.credentials.redaction import SecretRedactor
from integrations.windows_supervisor_lifecycle import (
    WindowsSupervisorExecutionLifecycle,
    WindowsSupervisorExecutionSpec,
)
from integrations.windows_supervisor_reconciliation import PostgresSupervisorReconciliationStore


TASK = "11111111-1111-4111-8111-111111111111"
ATTEMPT = "22222222-2222-4222-8222-222222222222"
EXECUTION = "a" * 32
CAPABILITY = b"c" * 32


class FakeChild:
    def __init__(self, events):
        self.events = events
        self.stdout = io.BytesIO(b"stdout\n")
        self.stderr = io.BytesIO(b"stderr\n")
        self.resumed = False
        self.closed = False
        self.exit_code = None
        self.package_sid = "S-1-15-2-100-200-300"
        self.job_handle = 999

    @property
    def pid(self):
        return 123

    def resume(self):
        self.events.append("resume")
        self.resumed = True
        self.exit_code = 0

    def poll_exit_code(self):
        return self.exit_code

    def cancel(self):
        self.events.append("cancel")
        self.exit_code = 1
        return 1

    def close(self):
        self.events.append("child-close")
        self.closed = True


class FakeCapabilityStore:
    def __init__(self, events):
        self.events = events

    def store(self, execution_id, capability):
        self.events.append("capability")
        assert execution_id == EXECUTION
        assert capability == CAPABILITY


class FakeManifestStore:
    def __init__(self, events, *, fail=False):
        self.events = events
        self.fail = fail

    def store(self, manifest, *, capability):
        self.events.append("manifest")
        if self.fail:
            raise OSError("manifest persistence failed")


class FakeJournalStore:
    def __init__(self, events):
        self.events = events
        self.records = []

    def append(self, execution_id, *, sequence, state, capability):
        self.events.append("journal-" + state)
        previous_digest = "0" * 64 if not self.records else "b" * 64
        record = SupervisorJournalRecord(
            execution_id=execution_id,
            sequence=sequence,
            previous_sha256=previous_digest,
            state=state,
        )
        self.records.append(record)
        return "journal"

    def discover(self, execution_id, *, capability):
        return tuple(self.records)

    def record_digest(self, execution_id, *, sequence, capability):
        return "d" * 64


class PassThroughRedactor:
    def feed_bytes(self, raw):
        return raw.decode("utf-8")

    def flush(self):
        return ""

    def abort(self):
        pass


class FakePipeService:
    def __init__(self, child, events):
        self.child = child
        self.events = events
        self.ready_event = threading.Event()
        self.ready_event.set()

    def serve(self, handler, *, terminal_acknowledged):
        request = SupervisorRequest(
            request_id=uuid.uuid4().hex,
            execution_id=EXECUTION,
            capability=base64.urlsafe_b64encode(CAPABILITY).rstrip(b"=").decode("ascii"),
            operation="ack_terminal",
        )
        deadline = time.monotonic() + 3
        while not terminal_acknowledged():
            if self.child.poll_exit_code() is not None:
                try:
                    handler(request)
                except Exception:
                    time.sleep(0.01)
            if time.monotonic() >= deadline:
                raise TimeoutError("test pipe did not receive terminal acknowledgement")
            time.sleep(0.005)
        self.events.append("acknowledged")
        return 1


def make_lifecycle(
    tmp_path, *, manifest_fails=False, appcontainer_isolation=False,
    inference_endpoint_id=None, inference_frame_handler_factory=None,
    inference_pipe_api_factory=None, child_factory=None, environment=None,
    child_instance=None, redactor_factory=PassThroughRedactor,
):
    events = []
    child = child_instance or FakeChild(events)
    journal = FakeJournalStore(events)
    reconciliation = object.__new__(PostgresSupervisorReconciliationStore)
    reconciliation.persist_terminal_ack = lambda **kwargs: (
        events.append("postgres-ack") or True
    )
    pipe = FakePipeService(child, events)
    stream = tempfile.TemporaryFile(mode="w+b")
    spec = WindowsSupervisorExecutionSpec(
        command=("fake-harness", "--task"),
        working_directory=tmp_path,
        working_directory_identity=WindowsDirectoryIdentity(volume_serial=1, file_index=2),
        environment=environment or {"PATH": "C:\\Windows"},
        task_id=TASK,
        attempt_id=ATTEMPT,
        harness_id="hermes",
        worker_id="worker-1",
        user_sid="S-1-5-21-100",
    )
    lifecycle = WindowsSupervisorExecutionLifecycle(
        spec=spec,
        execution_id=EXECUTION,
        capability=CAPABILITY,
        capability_store=FakeCapabilityStore(events),
        manifest_store=FakeManifestStore(events, fail=manifest_fails),
        journal_store=journal,
        spool_store=object(),
        reconciliation_store=reconciliation,
        spool_stream_factory=lambda _path: stream,
        manifest_factory=lambda _child, path, _endpoint: SimpleNamespace(
            endpoint_id="pipe-endpoint", output_relative_path=path
        ),
        child_factory=child_factory or (lambda *_args, **_kwargs: child),
        redactor_factory=redactor_factory,
        pipe_service_factory=lambda *_args: pipe,
        appcontainer_isolation=appcontainer_isolation,
        inference_endpoint_id=inference_endpoint_id,
        inference_frame_handler_factory=inference_frame_handler_factory,
        inference_pipe_api_factory=inference_pipe_api_factory,
    )
    return lifecycle, child, events, journal


def test_lifecycle_persists_prerequisites_before_resume_and_waits_for_postgres_ack(tmp_path):
    lifecycle, child, events, journal = make_lifecycle(tmp_path)

    result = lifecycle.run()

    assert result.acknowledged is True
    assert result.exit_code == 0
    assert result.journal_sequence == 3
    assert [record.state for record in journal.records] == ["starting", "running", "terminal"]
    assert events.index("capability") < events.index("resume")
    assert events.index("manifest") < events.index("resume")
    assert events.index("journal-starting") < events.index("resume")
    assert events.index("resume") < events.index("journal-running")
    assert events.index("postgres-ack") < events.index("acknowledged")
    assert child.closed



def test_lifecycle_starts_and_cancels_execution_scoped_broker(tmp_path):
    from integrations.windows_broker_ipc import WindowsBrokerIpcError

    lifecycle, child, _events, _journal = make_lifecycle(tmp_path)
    observed = {}
    lifecycle._appcontainer_isolation = True
    lifecycle._broker_endpoint_id = "d" * 32

    def child_factory(command, *, cwd, environment):
        observed["environment"] = dict(environment)
        return child

    lifecycle._child_factory = child_factory
    class InvocationService:
        def invoke(self, request, *, task_id, attempt_id):
            raise AssertionError("no broker request should be sent in this lifecycle test")

    def make_invocation_service(task_id, attempt_id):
        observed["task_attempt"] = (task_id, attempt_id)
        return InvocationService()

    lifecycle._broker_invocation_service_factory = make_invocation_service

    class BlockingBrokerApi:
        def __init__(self):
            self.cancelled = threading.Event()
            self.closed = []

        def create_server(self, pipe_name, user_sid, package_sid):
            observed["pipe"] = (pipe_name, user_sid, package_sid)
            return 55

        def connect(self, handle):
            self.cancelled.wait(5)
            raise WindowsBrokerIpcError("cancelled")

        def cancel_synchronous_io(self, thread_id):
            self.cancelled.set()

        def close(self, handle):
            self.closed.append(handle)

    api = BlockingBrokerApi()
    lifecycle._broker_pipe_api_factory = lambda: api

    result = lifecycle.run()

    assert result.acknowledged is True
    assert observed["environment"]["FRANKENSTEIN_CREDENTIAL_BROKER_PIPE"] == (
        rf"\\.\pipe\frankenstein-broker-{'d' * 32}"
    )
    assert observed["task_attempt"] == (TASK, ATTEMPT)
    assert observed["pipe"][2] == child.package_sid
    assert api.closed == [55]


def test_terminal_ack_reports_journal_discovery_stage_without_raw_acl_error(tmp_path):
    from integrations.windows_acl import WindowsAclError
    from integrations.windows_supervisor_lifecycle import WindowsSupervisorLifecycleError

    lifecycle, child, _events, journal = make_lifecycle(tmp_path)
    child.exit_code = 0
    journal.discover = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        WindowsAclError("private operating-system detail")
    )
    stream = tempfile.TemporaryFile(mode="w+b")
    capture = RedactedOutputSpool(stream, PassThroughRedactor())
    capture.finish()

    with pytest.raises(WindowsSupervisorLifecycleError) as raised:
        lifecycle._persist_terminal_ack(child, capture)

    assert raised.value.code == "journal_discovery_failed"
    assert "private operating-system detail" not in str(raised.value)
    capture.close()


def test_lifecycle_manifest_failure_never_resumes_suspended_child(tmp_path):
    lifecycle, child, events, journal = make_lifecycle(tmp_path, manifest_fails=True)

    with pytest.raises(OSError, match="manifest persistence failed"):
        lifecycle.run()

    assert child.resumed is False
    assert child.closed
    assert journal.records == []
    assert "resume" not in events



def test_terminal_ack_preserves_journal_enumeration_failure_stage(tmp_path):
    from integrations.windows_process_supervision import SupervisorJournalDiscoveryError
    from integrations.windows_supervisor_lifecycle import WindowsSupervisorLifecycleError

    lifecycle, child, _events, journal = make_lifecycle(tmp_path)
    child.exit_code = 0
    journal.discover = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        SupervisorJournalDiscoveryError("journal_enumeration_failed")
    )
    stream = tempfile.TemporaryFile(mode="w+b")
    capture = RedactedOutputSpool(stream, PassThroughRedactor())
    capture.finish()

    with pytest.raises(WindowsSupervisorLifecycleError) as raised:
        lifecycle._persist_terminal_ack(child, capture)

    assert raised.value.code == "journal_enumeration_failed"
    capture.close()


def test_lifecycle_owns_inference_pipe_and_closes_supervisor_only_handler(tmp_path):
    from integrations.windows_inference_ipc import WindowsInferenceIpcError

    factory_events = []
    observed = {}

    class Handler:
        model = SimpleNamespace(
            identifier="local/model-from-server",
            context_window=32768,
            max_output_tokens=4096,
        )

        def handle_frame(self, frame, send_frame):
            factory_events.append("frame")

        def close(self):
            factory_events.append("handler-close")

    def handler_factory(task_id, attempt_id, harness_id, execution_id):
        factory_events.append("handler-create")
        observed["selectors"] = (task_id, attempt_id, harness_id, execution_id)
        return Handler()

    class BlockingInferenceApi:
        def __init__(self):
            self.cancelled = threading.Event()
            self.closed = []
            self.disconnected = []

        def create_server(self, pipe_name, user_sid, package_sid):
            factory_events.append("inference-pipe-create")
            observed["pipe"] = (pipe_name, user_sid, package_sid)
            return 77

        def connect(self, handle):
            factory_events.append("inference-connect")

        def authenticate_client(self, handle, *, expected_user_sid, expected_package_sid, job_handle):
            factory_events.append("inference-authenticate")
            assert expected_user_sid == "S-1-5-21-100"
            assert expected_package_sid == "S-1-15-2-100-200-300"
            assert job_handle == 999
            return 456

        def read_frame(self, handle):
            factory_events.append("inference-read")
            self.cancelled.wait(5)
            raise WindowsInferenceIpcError("cancelled")

        def cancel_synchronous_io(self, thread_id):
            self.cancelled.set()

        def disconnect(self, handle):
            self.disconnected.append(handle)

        def close(self, handle):
            self.closed.append(handle)

    api = BlockingInferenceApi()
    child = FakeChild(factory_events)

    def child_factory(command, *, cwd, environment):
        factory_events.append("child-create")
        observed["command"] = tuple(command)
        observed["environment"] = dict(environment)
        return child

    lifecycle, child, lifecycle_events, journal = make_lifecycle(
        tmp_path,
        appcontainer_isolation=True,
        inference_endpoint_id="e" * 32,
        inference_frame_handler_factory=handler_factory,
        inference_pipe_api_factory=lambda: api,
        child_factory=child_factory,
        child_instance=child,
        environment={
            "PATH": "C:\\Windows",
            "FRANKENSTEIN_INFERENCE_PIPE": "untrusted-pipe",
            "FRANKENSTEIN_CREDENTIAL_BROKER_PIPE": "untrusted-broker",
        },
        redactor_factory=SecretRedactor,
    )

    result = lifecycle.run()

    assert result.acknowledged is True
    assert observed["selectors"] == (TASK, ATTEMPT, "hermes", EXECUTION)
    assert observed["environment"]["FRANKENSTEIN_LOCAL_MODEL_ID"] == "local/model-from-server"
    assert observed["environment"]["FRANKENSTEIN_LOCAL_MODEL_CONTEXT_WINDOW"] == "32768"
    assert observed["environment"]["FRANKENSTEIN_LOCAL_MODEL_MAX_OUTPUT_TOKENS"] == "4096"
    assert observed["environment"]["FRANKENSTEIN_INFERENCE_PIPE"] == (
        rf"\\.\pipe\frankenstein-inference-{'e' * 32}"
    )
    assert observed["command"][:4] == (
        sys.executable,
        "-m",
        "integrations.windows_inference_harness_wrapper",
        "--",
    )
    assert observed["command"][4:] == ("fake-harness", "--task")
    assert observed["environment"]["FRANKENSTEIN_HARNESS_ID"] == "hermes"
    assert observed["environment"]["FRANKENSTEIN_TASK_ID"] == TASK
    assert len(observed["environment"]["FRANKENSTEIN_INFERENCE_HTTP_TOKEN"]) >= 32
    assert "OPENAI_API_KEY" not in observed["environment"]
    assert "HINDSIGHT_API_LLM_API_KEY" not in observed["environment"]
    assert "FRANKENSTEIN_CREDENTIAL_BROKER_PIPE" not in observed["environment"]
    assert factory_events.index("handler-create") < factory_events.index("child-create")
    assert factory_events.index("inference-pipe-create") < factory_events.index("resume")
    assert factory_events.index("inference-authenticate") < factory_events.index("inference-read")
    assert factory_events.index("handler-close") > factory_events.index("resume")
    assert api.disconnected == [77]
    assert api.closed == [77]
    assert child.closed
    assert lifecycle._inference_thread is not None
    assert not lifecycle._inference_thread.is_alive()


def test_lifecycle_rejects_inference_ipc_without_appcontainer_isolation(tmp_path):
    with pytest.raises(ValueError, match="AppContainer"):
        make_lifecycle(
            tmp_path,
            inference_endpoint_id="e" * 32,
            inference_frame_handler_factory=lambda *_args: object(),
        )
