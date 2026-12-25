from __future__ import annotations

from http.client import HTTPConnection
import json
import os
from threading import Thread

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright

from core.control.contracts import ControlError, ControlResult
from core.control.http import BearerTokenAuthenticator, ControlHttpServer


TOKEN = "browser-test-token-" + "x" * 32
TASK = {
    "id": "task-1",
    "status": "created",
    "version": 3,
    "attempt_count": 0,
    "created_at": "2026-12-25T10:00:00Z",
    "updated_at": "2026-12-25T10:00:00Z",
    "request": {
        "request": "Review the dashboard workflow",
        "project_id": "project-1",
        "checkout_id": "checkout-1",
        "authorization_requirements": ["project.read"],
    },
}


class BrowserControlApi:
    """Deterministic API fixture; browser still uses the real HTTP server."""

    def __init__(self):
        self.commands = []
        self.failures = set()
        self.browser_errors = []
        self.task = dict(TASK)

    def dispatch(self, command):
        self.commands.append(command)
        name, payload = command.name, command.payload
        if name in self.failures:
            return ControlResult(
                command.command_id, False,
                error=ControlError("source_unavailable", "Fixture source unavailable."),
            )
        data = {}
        if name == "tasks.list":
            data = {"tasks": [self.task]}
        elif name == "tasks.get":
            data = {"task": self.task}
        elif name == "tasks.submit":
            self.task = {
                **TASK,
                "id": "task-created",
                "status": "created",
                "version": 1,
                "request": {
                    "request": payload["request"],
                    "project_id": payload.get("project_id"),
                    "checkout_id": payload.get("checkout_id"),
                },
            }
            data = {"task": self.task}
        elif name == "tasks.prepare":
            self.task = {**self.task, "status": "ready", "version": 4}
            data = {"task": self.task, "prepared": True}
        elif name == "tasks.cancel":
            self.task = {**self.task, "status": "cancelled", "version": 5}
            data = {"task": self.task}
        elif name == "tasks.progress":
            data = {"progress": {"task_id": payload["task_id"], "attempts": [{"id": "attempt-1"}]}}
        elif name == "tasks.events":
            data = {"events": [{
                "sequence": 1,
                "occurred_at": "2026-12-25T10:01:00Z",
                "event_type": "task.created",
                "actor": "browser-test",
                "payload": {"safe": True},
            }]}
        elif name == "tasks.results":
            data = {"results": [{"text": "verified result"}]}
        elif name == "tasks.artifacts.list":
            data = {"artifacts": []}
        elif name == "tasks.approvals.list":
            data = {"approvals": [{
                "id": "task-approval",
                "version": 7,
                "request": {"authorization_requirements": ["project.read"]},
            }]}
        elif name == "tasks.approve" or name == "tasks.reject":
            data = {"task": {"id": payload["task_id"], "status": "approved"}}
        elif name == "projects.list":
            data = {"projects": [{"id": "project-1", "name": "Browser fixture"}]}
        elif name == "projects.get":
            data = {"project": {
                "id": "project-1", "name": "Browser fixture",
                "active_location_id": "checkout-1",
                "description": "<img src=x onerror=alert(1)>",
            }}
        elif name == "operations.list":
            data = {"operations": []}
        elif name == "operations.get":
            data = {"operation": {"operation_id": payload["operation_id"], "state": "queued"}}
        elif name == "operations.events":
            data = {"events": []}
        elif name == "services.list":
            data = {"services": [{"identifier": "postgresql", "state": "ready"}]}
        elif name == "environment.inspect":
            data = {"services": []}
        elif name == "evaluation.experiments.list":
            data = {"experiments": [{
                "experiment_id": "exp-1", "objective": "Improve reliability",
                "baseline_variant": "baseline", "comparison_variants": ["candidate"],
                "created_at": "2026-12-25T10:00:00Z",
            }]}
        elif name == "evaluation.experiments.get":
            data = {
                "experiment": {
                    "experiment_id": payload["experiment_id"],
                    "objective": "Improve reliability",
                    "hypothesis": "Candidate is more reliable",
                    "baseline_variant": "baseline",
                    "comparison_variants": ["candidate"],
                    "metric_names": ["success_rate"],
                },
                "runs": [], "samples": [], "comparisons": [], "uncertainty": [],
                "quality_reviews": [], "decisions": [], "promotions": [],
            }
        elif name == "capabilities.discover":
            data = {"inventory": {"targets": [], "harness_inspections": [], "diagnostics": []}}
        elif name == "workers.status":
            data = {"worker": {"worker_id": payload["worker_id"], "state": "idle"}}
        return ControlResult(command.command_id, True, data=data)


@pytest.fixture
def browser_dashboard():
    api = BrowserControlApi()
    server = ControlHttpServer(
        api, BearerTokenAuthenticator(TOKEN, actor="browser-operator"),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.address
    try:
        with sync_playwright() as runtime:
            executable_path = os.environ.get("FRANKENSTEIN_PLAYWRIGHT_EXECUTABLE_PATH")
            launch_options = {"executable_path": executable_path} if executable_path else {}
            browser = runtime.chromium.launch(**launch_options)
            page = browser.new_page()
            page.on("pageerror", lambda error: api.browser_errors.append(str(error)))
            page.goto(f"http://{host}:{port}/")
            yield page, api
            if api.browser_errors:
                pytest.fail("Dashboard JavaScript errors: " + " | ".join(api.browser_errors))
            browser.close()
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=3)


def connect(page):
    page.locator("#token").fill(TOKEN)
    page.locator("#connect").click()
    page.get_by_text("Connected", exact=True).wait_for()
    page.locator("#task-list").get_by_role("button", name="Inspect").wait_for()
    page.locator("#projects-list").get_by_role("button", name="Inspect").wait_for()
    page.locator("#evaluation-list").get_by_role("button", name="Inspect").wait_for()
    page.locator("#approvals-output").get_by_role("button", name="Approve").wait_for()


def accept_dialogs(page):
    page.on("dialog", lambda dialog: dialog.accept("browser acceptance reason"))


def test_chromium_connects_and_loads_all_dashboard_workspaces(browser_dashboard):
    page, api = browser_dashboard
    connect(page)

    expect(page.locator("#metric-services")).to_have_text("1")
    assert page.locator("#task-list").get_by_text("task-1").count() >= 1
    assert page.locator("#projects-list").get_by_text("Browser fixture").count() == 1
    assert page.locator("#evaluation-list").get_by_text("exp-1").count() == 1

    page.locator('nav [data-target="evaluation"]').click()
    assert page.locator('nav [data-target="evaluation"]').get_attribute("aria-current") == "page"
    page.locator("#evaluation-list").get_by_role("button", name="Inspect").click()
    page.locator("#evaluation-detail").get_by_text("Experiment exp-1").wait_for()
    assert "Improve reliability" in page.locator("#evaluation-detail").inner_text()

    names = {item.name for item in api.commands}
    assert {
        "tasks.list", "operations.list", "tasks.approvals.list", "projects.list",
        "evaluation.experiments.list", "services.list",
    } <= names


def test_chromium_task_submission_requires_confirmation_and_sends_explicit_payload(browser_dashboard):
    page, api = browser_dashboard
    connect(page)
    accept_dialogs(page)

    page.locator("#task-request").fill("Create a browser-tested task")
    page.locator("#task-outcome").fill("A persisted task")
    page.locator("#task-project").fill("project-1")
    page.locator("#task-checkout").fill("checkout-1")
    page.locator("#task-requirements").fill("project.read\ncode.modify")
    page.locator("#task-criteria").fill("Tests pass")
    assert page.locator("#task-submit-form").evaluate("(form) => form.checkValidity()")
    with page.expect_response(lambda response: response.url.endswith("/v1/commands") and response.request.method == "POST"):
        page.locator("#task-submit-form button[type=submit]").click()
    submitted = next(item for item in api.commands if item.name == "tasks.submit")
    assert submitted.confirmed is True
    assert submitted.actor == "browser-operator"
    assert submitted.payload["request"] == "Create a browser-tested task"
    assert submitted.payload["project_id"] == "project-1"
    assert submitted.payload["checkout_id"] == "checkout-1"
    assert tuple(submitted.payload["explicit_requirements"]) == ("project.read", "code.modify")
    expect(page.locator("#task-id")).to_have_value("task-created")
    assert page.locator("#task-id").input_value() == "task-created"


def test_chromium_task_inspection_progress_events_and_results(browser_dashboard):
    page, api = browser_dashboard
    connect(page)
    accept_dialogs(page)

    page.locator("#task-list").get_by_role("button", name="Inspect").click()
    page.locator("#task-output").get_by_text("Task task-1").wait_for()
    assert "Review the dashboard workflow" in page.locator("#task-output").inner_text()
    assert page.locator("#task-prepare").is_enabled()
    page.locator("#task-progress").click()
    page.locator("#task-output").get_by_text("Full progress snapshot").wait_for()
    page.locator("#task-events").click()
    page.locator("#task-output").get_by_text("task.created").wait_for()
    page.locator("#task-results").click()
    page.locator("#task-output").get_by_text("verified result").wait_for()
    assert any(item.name == "tasks.artifacts.list" for item in api.commands)


def test_chromium_preparation_and_cancellation_are_confirmed_and_versioned(browser_dashboard):
    page, api = browser_dashboard
    connect(page)
    accept_dialogs(page)

    page.locator("#task-list").get_by_role("button", name="Inspect").click()
    page.locator("#task-output").get_by_text("Task task-1").wait_for()
    expect(page.locator("#task-prepare")).to_be_enabled()
    with page.expect_response(lambda response: response.url.endswith("/v1/commands") and response.request.method == "POST" and response.request.post_data_json.get("name") == "tasks.prepare"):
        page.locator("#task-prepare").click()
    prepared = next(item for item in api.commands if item.name == "tasks.prepare")
    assert prepared.confirmed is True
    assert prepared.payload["expected_version"] == 3

    expect(page.locator("#task-cancel")).to_be_enabled()
    with page.expect_response(lambda response: response.url.endswith("/v1/commands") and response.request.method == "POST" and response.request.post_data_json.get("name") == "tasks.cancel"):
        page.locator("#task-cancel").click()
    cancelled = next(item for item in api.commands if item.name == "tasks.cancel")
    assert cancelled.confirmed is True
    assert cancelled.payload["expected_version"] == 4
    assert cancelled.payload["reason"] == "browser acceptance reason"


def test_chromium_renders_untrusted_project_data_as_text(browser_dashboard):
    page, _ = browser_dashboard
    connect(page)
    page.locator("#projects-list").get_by_role("button", name="Inspect").click()

    output = page.locator("#projects-output")
    output.get_by_role("button", name="Use project and active checkout for new task").wait_for()
    assert "<img src=x onerror=alert(1)>" in output.inner_text()
    assert output.locator("img").count() == 0
    assert page.locator("img").count() == 0

    page.locator("#projects-output").get_by_role(
        "button", name="Use project and active checkout for new task",
    ).click()
    assert page.locator("#task-project").input_value() == "project-1"
    assert page.locator("#task-checkout").input_value() == "checkout-1"


def test_chromium_approval_flow_uses_policy_fingerprint_and_confirmation(browser_dashboard):
    page, api = browser_dashboard
    connect(page)
    prompts = iter([
        "policy-v1",
        "a" * 64,
        "project.read",
        "approved for this task",
    ])
    page.on("dialog", lambda dialog: dialog.accept(next(prompts, "accepted")))

    with page.expect_response(lambda response: response.url.endswith("/v1/commands") and response.request.method == "POST"):
        page.locator("#approvals-output").get_by_role("button", name="Approve").click()
    approval = next(item for item in api.commands if item.name == "tasks.approve")
    assert approval.confirmed is True
    assert approval.actor == "browser-operator"
    assert approval.payload["expected_version"] == 7
    assert approval.payload["policy_context_fingerprint"] == "a" * 64
    assert approval.payload["expected_policy_context_fingerprint"] == "a" * 64
    assert tuple(approval.payload["requirements_covered"]) == ("project.read",)


def test_chromium_token_rotation_replaces_in_memory_token(browser_dashboard):
    page, _ = browser_dashboard
    connect(page)
    new_token = "rotated-browser-token-" + "z" * 32
    page.locator("#new-token").fill(new_token)
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#rotate-token").click()
    page.get_by_text("Connected — token rotated in memory", exact=True).wait_for()
    assert page.locator("#token").input_value() == new_token
    assert page.locator("#new-token").input_value() == ""
    assert "localStorage" not in page.content()
    assert "sessionStorage" not in page.content()



def test_chromium_rejects_missing_credentials_without_dispatch(browser_dashboard):
    page, api = browser_dashboard
    page.locator("#tasks-refresh").click()
    assert "Connect with a bearer token first" in page.locator("#detail").inner_text()
    assert api.commands == []


def test_chromium_partial_source_failure_is_visible_without_hiding_other_data(browser_dashboard):
    page, api = browser_dashboard
    connect(page)
    api.failures.add("services.list")
    page.locator("#overview-refresh").click()
    page.locator("#overview-alerts").get_by_text(
        "services.list is unavailable.", exact=True,
    ).wait_for()
    assert page.locator("#metric-tasks").inner_text() == "1"


def test_chromium_declining_task_submission_does_not_mutate_state(browser_dashboard):
    page, api = browser_dashboard
    connect(page)
    page.locator("#task-request").fill("Do not submit this task")
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.locator("#task-submit-form button[type=submit]").click()
    assert not any(item.name == "tasks.submit" for item in api.commands)


def test_chromium_navigation_is_keyboard_operable_and_mobile_layout_stays_in_viewport(browser_dashboard):
    page, _ = browser_dashboard
    page.set_viewport_size({"width": 390, "height": 844})
    target = page.locator('nav [data-target="projects"]')
    target.focus()
    page.keyboard.press("Enter")
    assert target.get_attribute("aria-current") == "page"
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
