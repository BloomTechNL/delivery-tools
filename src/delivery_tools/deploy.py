"""Deploy or check Azure App Services.

Usage: python3 -m delivery_tools.deploy {deploy,deploy-to-shadow,check}

Everything environment specific (resource groups, service names, URLs) is in a
JSON config file. Requires a logged-in Azure CLI (`az`), except for `check`.

Environment variables:
  ENVIRONMENT      environment as defined in the config file, e.g. "prod" or "test"
  APP_NAMES        space-separated list of apps
  APP_VERSIONS     space-separated versions, in the same order as APP_NAMES
  DEPLOY_CONFIG    path of the config file, by default deploy-config.json in the working directory
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, TypeVar

AZURE_MANAGEMENT_URL = "https://management.azure.com"
CHECK_TIMEOUT_SECONDS = 300
CHECK_INTERVAL_SECONDS = 5

Json = dict[str, Any]
T = TypeVar("T")


def log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}] {message}", flush=True)


def log_step(message: str) -> None:
    """A prominent log line, to make the major steps stand out between the other logs."""
    banner = "=" * 80
    log(banner)
    log(f"=== {message}")
    log(banner)


def retry(action: Callable[[], T], *, attempts: int = 5, delay: float = 15) -> T:
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except Exception as error:
            if attempt == attempts:
                log(f"The command has failed after {attempts} attempts.")
                raise
            stderr = getattr(error, "stderr", None)
            detail = f": {stderr.strip()}" if stderr else ""
            log(f"Command failed ({error}{detail}). Attempt {attempt + 1}/{attempts}: retrying in {delay} seconds...")
            time.sleep(delay)
    raise AssertionError("unreachable")


def az(*args: str) -> str:
    result = subprocess.run(["az", *args], capture_output=True, text=True)
    if result.returncode != 0:
        log(f"az {' '.join(args[:4])} failed (exit {result.returncode})")
        log(f"stderr: {result.stderr.strip()}")
        log(f"stdout: {result.stdout.strip()}")
        raise subprocess.CalledProcessError(result.returncode, ["az", *args], result.stdout, result.stderr)
    return result.stdout.strip()


def _arm_request(method: str, url: str, body: Json | None = None) -> tuple[int, dict[str, str], str]:
    """Call the Azure Resource Manager API. Unlike `az rest` this exposes the response headers
    (needed for the async operation URL). Returns (status, headers, body); HTTP errors are returned, not raised."""
    token = az("account", "get-access-token", "--resource", "https://management.azure.com", "--query", "accessToken", "-o", "tsv")
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read().decode()


def _http_get(url: str) -> tuple[int | None, str]:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return response.status, response.read().decode().strip()
    except urllib.error.HTTPError as error:
        return error.code, ""
    except Exception:
        return None, ""


class AppServiceSlot:
    """One slot (live or shadow) of an app service. Knows nothing about our naming."""

    def __init__(
        self,
        *,
        service_name: str,
        resource_group: str,
        slot_name: str | None,  # None = the live (non-shadow) slot
        url: str,
        image: str,  # image repository, without tag
        expected_version: str,
        start_timeout_seconds: int,
    ) -> None:
        self._service_name = service_name
        self._resource_group = resource_group
        self._slot_name = slot_name
        self.url = url
        self._image = image
        self.expected_version = expected_version
        self.start_timeout_seconds = start_timeout_seconds

    @property
    def label(self) -> str:
        return f"{self._service_name} (shadow)" if self._slot_name else self._service_name

    @property
    def _slot_args(self) -> list[str]:
        return ["--slot", self._slot_name] if self._slot_name else []

    def deploy(self) -> None:
        image = f"{self._image}:{self.expected_version}"
        log(f"Deploying {image} to {self.label} (resource group {self._resource_group})")
        retry(
            lambda: az(
                "webapp",
                "config",
                "container",
                "set",
                "--resource-group",
                self._resource_group,
                "--name",
                self._service_name,
                *self._slot_args,
                "--container-image-name",
                image,
            )
        )
        log(f"Image configured, starting {self.label}")
        retry(
            lambda: az(
                "webapp",
                "start",
                "--resource-group",
                self._resource_group,
                "--name",
                self._service_name,
                *self._slot_args,
            )
        )
        log(f"Started {self.label}")

    def runs_expected_version(self, *, attempts: int = 5) -> bool:
        """Whether this slot already serves the expected version. Retries while the endpoint does not answer 200."""
        version_url = f"{self.url}/version"

        def fetch() -> tuple[int | None, str]:
            status, deployed = _http_get(version_url)
            if status != 200:
                raise RuntimeError(f"{version_url} returned status {status}")
            return status, deployed

        try:
            status, deployed = retry(fetch, attempts=attempts)
        except RuntimeError:
            status, deployed = None, ""
        matches = status == 200 and deployed == self.expected_version
        log(
            f"{self.label} at {self.url}/version: status {status}, version {deployed or '<none>'}, "
            f"expected {self.expected_version} -> {'up to date' if matches else 'not up to date'}"
        )
        return matches

    def is_up(self, *, attempts: int = 3) -> bool:
        """Whether this slot answers 200 on /health. Retries to ride out a transient blip."""
        health_url = f"{self.url}/health"

        def fetch() -> None:
            status, _ = _http_get(health_url)
            if status != 200:
                raise RuntimeError(f"{health_url} returned status {status}")

        try:
            retry(fetch, attempts=attempts, delay=5)
        except RuntimeError:
            log(f"{self.label} at {health_url} is NOT up")
            return False
        log(f"{self.label} at {health_url} is up")
        return True

    def assert_ok(self, *, timeout_seconds: int = CHECK_TIMEOUT_SECONDS) -> None:
        """Wait until this slot is up and serves the expected version, or fail after timeout_seconds."""
        log(f"Checking {self.label}: expecting 200 on {self.url}/health and version {self.expected_version} on {self.url}/version")
        start = time.monotonic()
        while time.monotonic() - start < timeout_seconds:
            if self.is_up(attempts=1) and self.runs_expected_version(attempts=1):
                log(f"{self.label} is ok (after {int(time.monotonic() - start)}s)")
                return
            log(f"{self.label} not ok yet after {int(time.monotonic() - start)}s; retrying in {CHECK_INTERVAL_SECONDS}s")
            time.sleep(CHECK_INTERVAL_SECONDS)
        raise AssertionError(
            f"{self.label} NOT OK after {timeout_seconds}s\n"
            f"Expected version: {self.expected_version}\n"
            f"See the status/version/health lines above for the last observed state"
        )


class AppService:
    """An Azure App Service with a live slot and, optionally, a shadow slot."""

    def __init__(
        self,
        *,
        service_name: str,
        resource_group: str,
        shadow_slot_name: str,
        live_url: str,
        shadow_url: str | None,
        image: str,
        expected_version: str,
        start_timeout_seconds: int,
    ) -> None:
        self.name = service_name
        self._service_name = service_name
        self._resource_group = resource_group
        self._shadow_slot_name = shadow_slot_name
        self.has_shadow_slot = shadow_url is not None
        self._swap_operation_url: str | None = None
        self._subscription_id: str | None = None
        self.live = AppServiceSlot(
            service_name=service_name,
            resource_group=resource_group,
            slot_name=None,
            url=live_url,
            image=image,
            expected_version=expected_version,
            start_timeout_seconds=start_timeout_seconds,
        )
        self.shadow = AppServiceSlot(
            service_name=service_name,
            resource_group=resource_group,
            slot_name=shadow_slot_name,
            url=shadow_url or live_url,
            image=image,
            expected_version=expected_version,
            start_timeout_seconds=start_timeout_seconds,
        )

    @property
    def _site_uri(self) -> str:
        if self._subscription_id is None:
            self._subscription_id = az("account", "show", "--query", "id", "-o", "tsv")
        subscription_id = self._subscription_id
        return (
            f"{AZURE_MANAGEMENT_URL}/subscriptions/{subscription_id}"
            f"/resourceGroups/{self._resource_group}/providers/Microsoft.Web"
            f"/sites/{self._service_name}"
        )

    def initiate_swap(self) -> Literal["success", "failure"]:
        """Start swapping shadow into the live slot. Call confirm_swap() to wait for Azure to finish.

        The swap POST is executed exactly once and never retried. Any response other than 200/202
        (including 409 Conflict, which only means Azure rejected the request) is a failure.
        Failures are logged, not raised."""
        log(f"Initiating swap of {self._shadow_slot_name} slot into the live slot for {self._service_name}")
        url = f"{self._site_uri}/slots/{self._shadow_slot_name}/slotsswap?api-version=2021-03-01"
        status, headers, body = _arm_request("POST", url, {"targetSlot": "production"})
        if status not in (200, 202):
            log(f"ERROR: Initiating swap of {self._service_name} failed with HTTP {status}: {body.strip()}")
            return "failure"
        self._swap_operation_url = headers.get("location") if status == 202 else None
        log(f"Swap request accepted for {self._service_name}")
        return "success"

    def confirm_swap(self) -> Literal["success", "failure"]:
        """Wait until Azure confirms the swap that initiate_swap() started, by polling its operation URL.

        There is no timeout of our own: Azure ends the swap, with a failure if it goes wrong, and the
        job's timeout-minutes is the backstop. Failures are logged, not raised."""
        log(f"Waiting for Azure to confirm the swap of {self._service_name}")
        if self._swap_operation_url is None:
            log(f"{self._service_name}: swap completed synchronously")
            return "success"
        wait_start = time.monotonic()
        while True:
            status, _, body = _arm_request("GET", self._swap_operation_url)
            elapsed = int(time.monotonic() - wait_start)
            if status == 202:
                log(f"{self._service_name}: swap still in progress ({elapsed}s)")
            elif 200 <= status < 300:
                log(f"Swap of {self._service_name} confirmed by Azure (after {elapsed}s)")
                return "success"
            else:
                log(f"ERROR: Swap of {self._service_name} failed with HTTP {status}: {body.strip()}")
                return "failure"
            time.sleep(5)


# ---------------------------------------------------------------------------
# Configuration: everything specific to the calling project lives in its config file.
# ---------------------------------------------------------------------------


def _config(environment: str) -> list[AppService]:
    config_path = Path(os.environ.get("DEPLOY_CONFIG") or "deploy-config.json")
    config: Json = json.loads(config_path.read_text(encoding="utf-8"))
    if environment not in config["environments"]:
        raise ValueError(f"{config_path.name}: unknown environment '{environment}' (has: {', '.join(config['environments'])})")
    available = config["environments"][environment]["apps"]

    apps = os.environ["APP_NAMES"].split()
    versions = os.environ["APP_VERSIONS"].split()
    if len(versions) != len(apps):
        raise ValueError(f"APP_VERSIONS has {len(versions)} entries but APP_NAMES has {len(apps)}")

    log(f"Environment: {environment}; config: {config_path}")
    for app, version in zip(apps, versions, strict=True):
        log(f"  {app}: version {version}")

    services = []
    for app, version in zip(apps, versions, strict=True):
        if app not in available:
            raise ValueError(f"{config_path.name}: unknown app '{app}' in {environment} (has: {', '.join(available)})")
        app_config = available[app]
        services.append(
            AppService(
                service_name=app_config["service_name"],
                resource_group=app_config["resource_group"],
                shadow_slot_name=config["shadow_slot"],
                live_url=app_config["live_url"],
                shadow_url=app_config.get("shadow_url"),
                image=f"{config['registry']}.azurecr.io/{app_config['image']}",
                expected_version=version,
                start_timeout_seconds=app_config.get("start_timeout_seconds", CHECK_TIMEOUT_SECONDS),
            )
        )
    return services


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def deploy_to_shadow(environment: str) -> None:
    """Deploy each app to its shadow slot unless the live slot already runs the expected version.
    Then asserts the expected version is up."""
    log_step("determining which apps to deploy to the shadow slot")
    slots = []
    for service in _config(environment):
        if service.live.runs_expected_version():
            log(f"Skipping {service.name}: the live slot already runs {service.live.expected_version}")
            continue
        if not service.has_shadow_slot:
            raise ValueError(f"{service.name} has no shadow slot (no shadow_url in the config file)")
        slots.append(service.shadow)

    if not slots:
        log("Nothing to deploy.")
        return
    log(f"Deploying {len(slots)} app(s) to the shadow slot: {', '.join(slot.label for slot in slots)}")
    log_step("deploying the new version")
    for slot in slots:
        slot.deploy()
    log_step("checking that the deployed apps are up")
    for slot in slots:
        slot.assert_ok(timeout_seconds=slot.start_timeout_seconds)
    log(f"Deploy to shadow done: {len(slots)} app(s) up")


def check(environment: str) -> None:
    """Assert each app runs the expected version and is healthy in its live slot."""
    slots = [service.live for service in _config(environment)]
    for slot in slots:
        slot.assert_ok()
    log(f"Check done: {len(slots)} app(s) up")


def deploy(environment: str) -> None:
    """Check the shadow slots, swap them into the live slot, then check the live slot.

    Apps that already run the expected version in the live slot are skipped. Apps without a shadow
    slot, or whose live slot is down, are not swapped but deployed straight to the live slot."""
    log_step("determining action by app")
    to_swap = []
    direct = []
    actions: list[tuple[str, str]] = []
    for service in _config(environment):
        if service.live.runs_expected_version():
            actions.append((service.name, "skip"))
        elif not service.has_shadow_slot:
            direct.append(service)
            actions.append((service.name, "deploy directly"))
        elif not service.live.is_up():
            direct.append(service)
            actions.append((service.name, "deploy directly"))
        else:
            log(f"{service.name}: the live slot is up, checking that the shadow slot runs the expected version")
            service.shadow.assert_ok()
            to_swap.append(service)
            actions.append((service.name, "swap"))

    log_step("summary: action by app")
    for name, action in actions:
        log(f"  {name}: {action}")

    if not to_swap and not direct:
        log("Nothing to deploy.")
        return

    if direct:
        log_step("deploying directly")
        for service in direct:
            service.live.deploy()
        log_step("checking that the live slot runs the expected version")
        for service in direct:
            service.live.assert_ok(timeout_seconds=service.live.start_timeout_seconds)

    if to_swap:
        failed: list[str] = []

        log_step("initiating all swaps")
        initiated = []
        for service in to_swap:
            if service.initiate_swap() == "success":
                initiated.append(service)
            else:
                failed.append(service.name)

        log_step("confirming all swaps")
        for service in initiated:
            if service.confirm_swap() == "failure":
                failed.append(service.name)

        log_step("checking that the live slot runs the expected version")
        for service in to_swap:
            service.live.assert_ok()

        if failed:
            raise RuntimeError(f"Swap failed for {len(failed)} app(s): {', '.join(failed)}")

    log(f"Deploy done: {len(direct + to_swap)} app(s) up")


COMMANDS = {
    "deploy": deploy,
    "deploy-to-shadow": deploy_to_shadow,
    "check": check,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=COMMANDS)
    args = parser.parse_args()
    environment = os.environ["ENVIRONMENT"]
    log(f"Running '{args.command}' for environment '{environment}'")
    started = time.monotonic()
    COMMANDS[args.command](environment)
    log(f"Finished '{args.command}' in {int(time.monotonic() - started)}s")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(error, file=sys.stderr)
        sys.exit(1)
