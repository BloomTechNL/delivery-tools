"""Post a Slack message about the failing job this step runs in.

Run as the last step of a job with `if: failure()`. It looks up the current job
through the GitHub API to report which steps failed and the error annotations
(lint, type-check and test errors) they produced.

Environment variables:
  SLACK_WEBHOOK_URL  Slack incoming webhook
  GITHUB_TOKEN       token with actions:read and checks:read
Plus the default GitHub Actions variables (GITHUB_REPOSITORY, GITHUB_RUN_ID, ...).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

MAX_ANNOTATIONS = 8
MAX_ANNOTATION_LENGTH = 300
GENERIC_ANNOTATION = re.compile(r"^Process completed with exit code \d+\.?$")

Json = dict[str, Any]


@dataclass
class Annotation:
    path: str
    line: int | None
    message: str


@dataclass
class FailedJob:
    name: str
    url: str
    failed_steps: list[str] = field(default_factory=list)
    annotations: list[Annotation] = field(default_factory=list)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def github_get(path: str) -> Any:
    request = urllib.request.Request(
        f"{env('GITHUB_API_URL', 'https://api.github.com')}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {env('GITHUB_TOKEN')}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def run_url() -> str:
    return f"{env('GITHUB_SERVER_URL', 'https://github.com')}/{env('GITHUB_REPOSITORY')}/actions/runs/{env('GITHUB_RUN_ID')}"


def list_jobs() -> list[Json]:
    repository, run_id, attempt = env("GITHUB_REPOSITORY"), env("GITHUB_RUN_ID"), env("GITHUB_RUN_ATTEMPT", "1")
    jobs: list[Json] = []
    page = 1
    while True:
        response = github_get(f"/repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}")
        batch = response.get("jobs", [])
        jobs.extend(batch)
        if len(batch) < 100:
            return jobs
        page += 1


def find_current_job(jobs: list[Json], runner_name: str) -> Json | None:
    candidates = [job for job in jobs if job.get("runner_name") == runner_name]
    in_progress = [job for job in candidates if job.get("status") == "in_progress"]
    return next(iter(in_progress or candidates), None)


def failed_step_names(job: Json) -> list[str]:
    return [step["name"] for step in job.get("steps", []) if step.get("conclusion") == "failure"]


def parse_annotations(raw: list[Json]) -> list[Annotation]:
    failures = [
        Annotation(path=item.get("path") or "", line=item.get("start_line"), message=(item.get("message") or "").strip())
        for item in raw
        if item.get("annotation_level") == "failure"
    ]
    specific = [annotation for annotation in failures if not GENERIC_ANNOTATION.match(annotation.message)]
    return specific or failures


def fetch_annotations(job_id: int) -> list[Annotation]:
    raw = github_get(f"/repos/{env('GITHUB_REPOSITORY')}/check-runs/{job_id}/annotations?per_page=100")
    return parse_annotations(raw if isinstance(raw, list) else [])


def describe_job() -> FailedJob:
    fallback = FailedJob(name=env("GITHUB_JOB", "unknown job"), url=run_url())
    try:
        job = find_current_job(list_jobs(), env("RUNNER_NAME"))
    except (urllib.error.URLError, OSError, ValueError) as error:
        print(f"::warning::Could not look up the failing job: {error}")
        return fallback
    if job is None:
        print(f"::warning::No job found for runner {env('RUNNER_NAME')!r}")
        return fallback

    failed = FailedJob(name=job.get("name", fallback.name), url=job.get("html_url", fallback.url), failed_steps=failed_step_names(job))
    try:
        failed.annotations = fetch_annotations(job["id"])
    except (urllib.error.URLError, OSError, ValueError) as error:
        print(f"::warning::Could not fetch annotations: {error}")
    return failed


def head_commit() -> tuple[str, str]:
    try:
        with open(env("GITHUB_EVENT_PATH"), encoding="utf-8") as event_file:
            commit = json.load(event_file).get("head_commit") or {}
    except (OSError, ValueError):
        commit = {}
    subject = (commit.get("message") or "").splitlines()[0:1]
    return (subject[0] if subject else env("GITHUB_SHA")[:7]), commit.get("url") or ""


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def truncate(text: str, length: int) -> str:
    return text if len(text) <= length else text[: length - 1] + "…"


def format_annotation(annotation: Annotation) -> str:
    location = f"{annotation.path}:{annotation.line}" if annotation.path and annotation.line else annotation.path
    message = truncate(" ".join(annotation.message.split()), MAX_ANNOTATION_LENGTH)
    return f"{location}: {message}" if location else message


def build_message(job: FailedJob, commit_subject: str, commit_url: str, actor: str, attempt: str) -> str:
    commit = f"<{commit_url}|{slack_escape(commit_subject)}>" if commit_url else slack_escape(commit_subject)
    lines = [f":red_circle: *{slack_escape(job.name)}* failed for {commit} by {slack_escape(actor)}"]

    if job.failed_steps:
        steps = ", ".join(f"`{slack_escape(step)}`" for step in job.failed_steps)
        lines.append(f"Failed step{'s' if len(job.failed_steps) > 1 else ''}: {steps}")

    if job.annotations:
        shown = job.annotations[:MAX_ANNOTATIONS]
        body = "\n".join(slack_escape(format_annotation(annotation)) for annotation in shown)
        lines.append(f"```{body}```")
        hidden = len(job.annotations) - len(shown)
        if hidden > 0:
            lines.append(f"_…and {hidden} more_")

    retry = f" (attempt {attempt})" if attempt not in ("", "1") else ""
    lines.append(f"<{job.url}|View job log>{retry}")
    return "\n".join(lines)


def post_to_slack(webhook_url: str, text: str) -> None:
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps({"text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20):
        pass


def main() -> int:
    job = describe_job()
    commit_subject, commit_url = head_commit()
    message = build_message(job, commit_subject, commit_url, env("GITHUB_ACTOR"), env("GITHUB_RUN_ATTEMPT", "1"))
    print(message)

    webhook_url = env("SLACK_WEBHOOK_URL")
    if not webhook_url:
        print("::warning::SLACK_WEBHOOK_URL is not set, skipping Slack notification")
        return 0
    try:
        post_to_slack(webhook_url, message)
    except (urllib.error.URLError, OSError) as error:
        print(f"::warning::Could not send Slack notification: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
