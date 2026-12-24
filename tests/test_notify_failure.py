"""Runs the tool end to end against a local server that plays both the GitHub API and Slack."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from delivery_tools import notify_failure

JOBS_PATH = "/repos/acme/shop/actions/runs/42/attempts/1/jobs"
ANNOTATIONS_PATH = "/repos/acme/shop/check-runs/7/annotations"


@dataclass
class FakeServices:
    url: str = ""
    jobs: list[dict[str, Any]] = field(default_factory=list)
    annotations: list[dict[str, Any]] = field(default_factory=list)
    broken_paths: set[str] = field(default_factory=set)
    authorizations: set[str | None] = field(default_factory=set)
    slack_messages: list[str] = field(default_factory=list)

    def get(self, path: str, page: int) -> Any:
        if path == JOBS_PATH:
            return {"jobs": self.jobs[(page - 1) * 100 : page * 100]}
        if path == ANNOTATIONS_PATH:
            return self.annotations
        return None


@pytest.fixture
def services() -> Iterator[FakeServices]:
    fake = FakeServices()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            fake.authorizations.add(self.headers["Authorization"])
            body = fake.get(url.path, int(parse_qs(url.query).get("page", ["1"])[0]))
            self.reply(500 if url.path in fake.broken_paths else 404 if body is None else 200, body)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path in fake.broken_paths:
                self.reply(500, None)
                return
            fake.slack_messages.append(body["text"])
            self.reply(200, "ok")

        def reply(self, status: int, body: Any) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    yield fake
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture(autouse=True)
def github_environment(services: FakeServices, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"head_commit": {"message": "Add <cart> & checkout\n\nDetails", "url": "https://github.test/commit/abc"}}))
    for name, value in {
        "GITHUB_API_URL": services.url,
        "GITHUB_SERVER_URL": "https://github.test",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_JOB": "check",
        "GITHUB_ACTOR": "octocat",
        "GITHUB_SHA": "0123456789abcdef",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_TOKEN": "test-token",
        "RUNNER_NAME": "runner-1",
        "SLACK_WEBHOOK_URL": f"{services.url}/slack",
        "no_proxy": "127.0.0.1",
    }.items():
        monkeypatch.setenv(name, value)


def a_job(**overrides: Any) -> dict[str, Any]:
    return {
        "id": 7,
        "name": "check (24)",
        "html_url": "https://github.test/job/7",
        "runner_name": "runner-1",
        "status": "in_progress",
        "steps": [
            {"name": "Install", "conclusion": "success"},
            {"name": "Test", "conclusion": "failure"},
            {"name": "Notify", "conclusion": None},
        ],
        **overrides,
    }


def a_failure(message: str, path: str = "", line: int | None = None) -> dict[str, Any]:
    return {"annotation_level": "failure", "message": message, "path": path, "start_line": line}


def sent_message(services: FakeServices) -> str:
    assert notify_failure.main() == 0
    [message] = services.slack_messages
    return message


def test_reports_job_commit_failed_step_and_annotations(services: FakeServices) -> None:
    services.jobs = [a_job()]
    services.annotations = [a_failure("Expected 1\n  to be 2", "src/cart.ts", 12)]

    assert sent_message(services) == (
        ":red_circle: *check (24)* failed for <https://github.test/commit/abc|Add &lt;cart&gt; &amp; checkout> by octocat\n"
        "Failed step: `Test`\n"
        "```src/cart.ts:12: Expected 1 to be 2```\n"
        "<https://github.test/job/7|View job log>"
    )
    assert services.authorizations == {"Bearer test-token"}


def test_lists_all_failed_steps(services: FakeServices) -> None:
    services.jobs = [a_job(steps=[{"name": "Lint", "conclusion": "failure"}, {"name": "Test", "conclusion": "failure"}])]

    assert "Failed steps: `Lint`, `Test`" in sent_message(services)


def test_picks_the_job_in_progress_on_this_runner(services: FakeServices) -> None:
    services.jobs = [
        a_job(name="elsewhere", runner_name="runner-2"),
        a_job(name="earlier on this runner", status="completed"),
        a_job(name="current"),
    ]

    assert "*current* failed" in sent_message(services)


def test_finds_the_job_beyond_the_first_page(services: FakeServices) -> None:
    services.jobs = [a_job(runner_name="runner-2")] * 100 + [a_job(name="current")]

    assert "*current* failed" in sent_message(services)


def test_leaves_out_warnings_and_generic_exit_codes(services: FakeServices) -> None:
    services.jobs = [a_job()]
    services.annotations = [
        {"annotation_level": "warning", "message": "Deprecated"},
        a_failure("Process completed with exit code 1.", ".github", 9),
        a_failure("Type error"),
    ]

    assert "```Type error```" in sent_message(services)


def test_shows_the_generic_exit_code_when_there_is_nothing_else(services: FakeServices) -> None:
    services.jobs = [a_job()]
    services.annotations = [a_failure("Process completed with exit code 1.")]

    assert "```Process completed with exit code 1.```" in sent_message(services)


def test_limits_the_number_of_annotations(services: FakeServices) -> None:
    services.jobs = [a_job()]
    services.annotations = [a_failure(f"error {number}") for number in range(1, 11)]

    message = sent_message(services)

    assert "error 8```" in message
    assert "error 9" not in message
    assert "_…and 2 more_" in message


def test_truncates_long_annotations(services: FakeServices) -> None:
    services.jobs = [a_job()]
    services.annotations = [a_failure("x" * 301)]

    assert f"```{'x' * 299}…```" in sent_message(services)


def test_mentions_the_attempt_on_a_retry(monkeypatch: pytest.MonkeyPatch, services: FakeServices) -> None:
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")

    assert sent_message(services).endswith("View job log> (attempt 2)")


def test_falls_back_to_the_short_sha_without_a_head_commit(monkeypatch: pytest.MonkeyPatch, services: FakeServices, tmp_path: Path) -> None:
    event = tmp_path / "pull_request.json"
    event.write_text("{}")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    services.jobs = [a_job()]

    assert "failed for 0123456 by octocat" in sent_message(services)


@pytest.mark.parametrize("broken", [True, False], ids=["api fails", "job not found"])
def test_still_notifies_when_the_job_cannot_be_looked_up(services: FakeServices, broken: bool) -> None:
    if broken:
        services.broken_paths = {JOBS_PATH}

    message = sent_message(services)

    assert "*check* failed" in message
    assert "<https://github.test/acme/shop/actions/runs/42|View job log>" in message


def test_still_notifies_when_annotations_cannot_be_fetched(services: FakeServices) -> None:
    services.jobs = [a_job()]
    services.broken_paths = {ANNOTATIONS_PATH}

    assert "Failed step: `Test`" in sent_message(services)


def test_only_logs_the_message_without_a_webhook(
    monkeypatch: pytest.MonkeyPatch, services: FakeServices, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    services.jobs = [a_job()]

    assert notify_failure.main() == 0

    output = capsys.readouterr().out
    assert "*check (24)* failed" in output
    assert "::warning::SLACK_WEBHOOK_URL is not set" in output
    assert services.slack_messages == []


def test_does_not_fail_when_slack_is_unavailable(services: FakeServices, capsys: pytest.CaptureFixture[str]) -> None:
    services.jobs = [a_job()]
    services.broken_paths = {"/slack"}

    assert notify_failure.main() == 0

    assert "::warning::Could not send Slack notification" in capsys.readouterr().out
