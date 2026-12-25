"""Post a Slack message that summarises the pipeline (workflow run) this runs in.

Run in a job of its own that needs all other jobs. It looks up the jobs of the run
through the GitHub API to report the outcome, and for failed jobs which steps failed
and the error annotations (lint, type-check and test errors) they produced.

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

MAX_ANNOTATIONS_PER_JOB = 3
MAX_ANNOTATION_LENGTH = 300
GENERIC_ANNOTATION = re.compile(r"^Process completed with exit code \d+\.?$")

FAILED = {"failure", "timed_out", "startup_failure"}

Json = dict[str, Any]


@dataclass
class Annotation:
    path: str
    line: int | None
    message: str


@dataclass
class Job:
    name: str
    url: str
    conclusion: str  # empty while the job has not finished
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
    return next((job for job in jobs if job.get("runner_name") == runner_name and job.get("status") == "in_progress"), None)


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


def describe_job(raw: Json) -> Job:
    job = Job(name=raw["name"], url=raw.get("html_url") or run_url(), conclusion=raw.get("conclusion") or "")
    if job.conclusion in FAILED:
        job.failed_steps = failed_step_names(raw)
        try:
            job.annotations = fetch_annotations(raw["id"])
        except (urllib.error.URLError, OSError, ValueError) as error:
            print(f"::warning::Could not fetch annotations of {job.name}: {error}")
    return job


def describe_pipeline() -> list[Job] | None:
    """All jobs of this run except the one that notifies, or None when they cannot be looked up."""
    try:
        jobs = list_jobs()
    except (urllib.error.URLError, OSError, ValueError) as error:
        print(f"::warning::Could not look up the jobs of this pipeline: {error}")
        return None
    current = find_current_job(jobs, env("RUNNER_NAME"))
    return [describe_job(job) for job in jobs if job is not current]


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


def pipeline_outcome(jobs: list[Job] | None) -> tuple[str, str]:
    if jobs is None:
        return ":grey_question:", "has an unknown result"
    conclusions = {job.conclusion for job in jobs}
    if conclusions & FAILED:
        return ":red_circle:", "failed"
    if "cancelled" in conclusions:
        return ":no_entry_sign:", "was cancelled"
    if "" in conclusions:
        return ":hourglass_flowing_sand:", "is still running"
    return ":large_green_circle:", "passed"


def format_failed_job(job: Job) -> str:
    line = f":x: <{job.url}|{slack_escape(job.name)}>"
    if job.failed_steps:
        line += " failed at " + ", ".join(f"`{slack_escape(step)}`" for step in job.failed_steps)
    lines = [line]
    if job.annotations:
        shown = job.annotations[:MAX_ANNOTATIONS_PER_JOB]
        body = "\n".join(slack_escape(format_annotation(annotation)) for annotation in shown)
        lines.append(f"```{body}```")
        hidden = len(job.annotations) - len(shown)
        if hidden > 0:
            lines.append(f"_…and {hidden} more_")
    return "\n".join(lines)


def build_message(workflow: str, jobs: list[Job] | None, commit_subject: str, commit_url: str, actor: str, attempt: str) -> str:
    commit = f"<{commit_url}|{slack_escape(commit_subject)}>" if commit_url else slack_escape(commit_subject)
    emoji, outcome = pipeline_outcome(jobs)
    retry = f" (attempt {attempt})" if attempt not in ("", "1") else ""
    return "\n".join(
        [
            f"{emoji} *{slack_escape(workflow)}* pipeline {outcome} for {commit} by {slack_escape(actor)}",
            *(format_failed_job(job) for job in jobs or [] if job.conclusion in FAILED),
            f"<{run_url()}|View pipeline>{retry}",
        ]
    )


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
    jobs = describe_pipeline()
    commit_subject, commit_url = head_commit()
    message = build_message(env("GITHUB_WORKFLOW"), jobs, commit_subject, commit_url, env("GITHUB_ACTOR"), env("GITHUB_RUN_ATTEMPT", "1"))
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
