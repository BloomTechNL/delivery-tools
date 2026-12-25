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

from delivery_tools import notify_pipeline

JOBS_PATH = "/repos/acme/shop/actions/runs/42/attempts/1/jobs"
ANNOTATIONS_PATH = "/repos/acme/shop/check-runs/7/annotations"
PIPELINE_LINK = "<https://github.test/acme/shop/actions/runs/42|View pipeline>"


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
        "GITHUB_WORKFLOW": "CI",
        "GITHUB_JOB": "notify",
        "GITHUB_ACTOR": "octocat",
        "GITHUB_SHA": "0123456789abcdef",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_TOKEN": "test-token",
        "RUNNER_NAME": "runner-1",
        "SLACK_WEBHOOK_URL": f"{services.url}/slack",
        "no_proxy": "127.0.0.1",
    }.items():
        monkeypatch.setenv(name, value)


def a_job(name: str = "check", conclusion: str | None = "success", **overrides: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "name": name,
        "html_url": f"https://github.test/job/{name}",
        "runner_name": "runner-2",
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "steps": [],
        **overrides,
    }


def a_failed_job(**overrides: Any) -> dict[str, Any]:
    steps = [{"name": "Install", "conclusion": "success"}, {"name": "Test", "conclusion": "failure"}]
    return a_job(**{"id": 7, "name": "test", "conclusion": "failure", "steps": steps, **overrides})


def the_notifying_job() -> dict[str, Any]:
    return a_job(name="notify", conclusion=None, runner_name="runner-1")


def a_failure(message: str, path: str = "", line: int | None = None) -> dict[str, Any]:
    return {"annotation_level": "failure", "message": message, "path": path, "start_line": line}


def sent_message(services: FakeServices) -> str:
    assert notify_pipeline.main() == 0
    [message] = services.slack_messages
    return message


def test_summarises_a_passed_pipeline(services: FakeServices) -> None:
    services.jobs = [a_job("lint"), a_job("deploy", "skipped"), the_notifying_job()]

    assert sent_message(services) == (
        ":large_green_circle: *CI* pipeline passed for <https://github.test/commit/abc|Add &lt;cart&gt; &amp; checkout> by octocat\n"
        f"{PIPELINE_LINK}"
    )
    assert services.authorizations == {"Bearer test-token"}


def test_summarises_a_failed_pipeline(services: FakeServices) -> None:
    services.jobs = [a_job("lint"), a_failed_job(), a_job("deploy", "skipped"), the_notifying_job()]
    services.annotations = [a_failure("Expected 1\n  to be 2", "src/cart.ts", 12)]

    assert sent_message(services) == (
        ":red_circle: *CI* pipeline failed for <https://github.test/commit/abc|Add &lt;cart&gt; &amp; checkout> by octocat\n"
        ":x: <https://github.test/job/test|test> failed at `Test`\n"
        "```src/cart.ts:12: Expected 1 to be 2```\n"
        f"{PIPELINE_LINK}"
    )


@pytest.mark.parametrize(
    ("conclusions", "outcome"),
    [
        (["success", "timed_out"], ":red_circle: *CI* pipeline failed"),
        (["cancelled", "failure", None], ":red_circle: *CI* pipeline failed"),
        (["success", "cancelled"], ":no_entry_sign: *CI* pipeline was cancelled"),
        (["success", None], ":hourglass_flowing_sand: *CI* pipeline is still running"),
        (["success", "neutral"], ":large_green_circle: *CI* pipeline passed"),
    ],
)
def test_derives_the_outcome_from_all_jobs(services: FakeServices, conclusions: list[str | None], outcome: str) -> None:
    services.jobs = [a_job(f"job-{number}", conclusion) for number, conclusion in enumerate(conclusions)] + [the_notifying_job()]

    assert sent_message(services).startswith(f"{outcome} for ")


def test_lists_only_failed_jobs(services: FakeServices) -> None:
    conclusions = ["success", "skipped", "cancelled", None, "timed_out"]
    services.jobs = [a_job(f"job-{conclusion}", conclusion) for conclusion in conclusions] + [the_notifying_job()]

    [_, *jobs, _] = sent_message(services).splitlines()

    assert jobs == [":x: <https://github.test/job/job-timed_out|job-timed_out>"]


def test_lists_all_failed_steps(services: FakeServices) -> None:
    services.jobs = [a_failed_job(steps=[{"name": "Lint", "conclusion": "failure"}, {"name": "Test", "conclusion": "failure"}])]

    assert "failed at `Lint`, `Test`" in sent_message(services)


def test_does_not_mistake_a_finished_job_on_the_same_runner_for_itself(services: FakeServices) -> None:
    services.jobs = [a_failed_job(runner_name="runner-1")]

    assert "|test> failed at `Test`" in sent_message(services)


def test_includes_jobs_beyond_the_first_page(services: FakeServices) -> None:
    services.jobs = [a_failed_job()] * 100 + [a_failed_job(name="last"), the_notifying_job()]

    message = sent_message(services)

    assert "*CI* pipeline failed" in message
    assert "|last> failed at `Test`" in message


def test_leaves_out_warnings_and_generic_exit_codes(services: FakeServices) -> None:
    services.jobs = [a_failed_job()]
    services.annotations = [
        {"annotation_level": "warning", "message": "Deprecated"},
        a_failure("Process completed with exit code 1.", ".github", 9),
        a_failure("Type error"),
    ]

    assert "```Type error```" in sent_message(services)


def test_shows_the_generic_exit_code_when_there_is_nothing_else(services: FakeServices) -> None:
    services.jobs = [a_failed_job()]
    services.annotations = [a_failure("Process completed with exit code 1.")]

    assert "```Process completed with exit code 1.```" in sent_message(services)


def test_limits_the_number_of_annotations_per_job(services: FakeServices) -> None:
    services.jobs = [a_failed_job()]
    services.annotations = [a_failure(f"error {number}") for number in range(1, 11)]

    message = sent_message(services)

    assert "error 3```" in message
    assert "error 4" not in message
    assert "_…and 7 more_" in message


def test_truncates_long_annotations(services: FakeServices) -> None:
    services.jobs = [a_failed_job()]
    services.annotations = [a_failure("x" * 301)]

    assert f"```{'x' * 299}…```" in sent_message(services)


def test_mentions_the_attempt_on_a_retry(monkeypatch: pytest.MonkeyPatch, services: FakeServices) -> None:
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")

    assert sent_message(services).endswith("View pipeline> (attempt 2)")


def test_falls_back_to_the_short_sha_without_a_head_commit(monkeypatch: pytest.MonkeyPatch, services: FakeServices, tmp_path: Path) -> None:
    event = tmp_path / "pull_request.json"
    event.write_text("{}")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    services.jobs = [a_failed_job()]

    assert "*CI* pipeline failed for 0123456 by octocat" in sent_message(services)


def test_still_notifies_when_the_jobs_cannot_be_looked_up(services: FakeServices) -> None:
    services.broken_paths = {JOBS_PATH}

    message = sent_message(services)

    assert "*CI* pipeline has an unknown result" in message
    assert PIPELINE_LINK in message


def test_still_notifies_when_annotations_cannot_be_fetched(services: FakeServices) -> None:
    services.jobs = [a_failed_job()]
    services.broken_paths = {ANNOTATIONS_PATH}

    assert "|test> failed at `Test`" in sent_message(services)


def test_only_logs_the_message_without_a_webhook(
    monkeypatch: pytest.MonkeyPatch, services: FakeServices, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    services.jobs = [a_failed_job()]

    assert notify_pipeline.main() == 0

    output = capsys.readouterr().out
    assert "*CI* pipeline failed" in output
    assert "::warning::SLACK_WEBHOOK_URL is not set" in output
    assert services.slack_messages == []


def test_does_not_fail_when_slack_is_unavailable(services: FakeServices, capsys: pytest.CaptureFixture[str]) -> None:
    services.jobs = [a_failed_job()]
    services.broken_paths = {"/slack"}

    assert notify_pipeline.main() == 0

    assert "::warning::Could not send Slack notification" in capsys.readouterr().out
