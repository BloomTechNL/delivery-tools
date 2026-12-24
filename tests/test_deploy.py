"""Runs the tool against a local server that plays both the deployed apps and the Azure management API, with a fake `az`."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from delivery_tools import deploy

OLD, NEW = "1.0.0", "2.0.0"


@dataclass
class FakeAzure:
    """Versions by (service, slot); a slot without a version is down."""

    url: str = ""
    versions: dict[tuple[str, str], str] = field(default_factory=dict)
    images: dict[tuple[str, str], str] = field(default_factory=dict)
    actions: list[str] = field(default_factory=list)
    swap_status: int = 202
    operation_statuses: list[int] = field(default_factory=lambda: [202, 200])
    failing_az_calls: int = 0

    def az(self, *args: str) -> str:
        if args[0] == "account":
            return "sub-1" if args[1] == "show" else "test-token"
        if self.failing_az_calls > 0:
            self.failing_az_calls -= 1
            raise RuntimeError("az is having a moment")
        options = dict(zip(args, args[1:], strict=False))
        assert options["--resource-group"] == "rg-shop"
        slot = (options["--name"], options.get("--slot", "live"))
        if args[:4] == ("webapp", "config", "container", "set"):
            self.images[slot] = options["--container-image-name"]
        elif args[:2] == ("webapp", "start"):
            self.versions[slot] = self.images[slot].rpartition(":")[2]
            self.actions.append(f"deploy {self.images[slot]} to {'/'.join(slot)}")
        else:
            raise AssertionError(f"unexpected az call: {args}")
        return ""

    def swap(self, service: str) -> None:
        live, shadow = (service, "live"), (service, "shadow")
        self.versions[live], self.versions[shadow] = self.versions[shadow], self.versions[live]
        self.actions.append(f"swap {service}")


class FakeClock:
    """Time only passes by sleeping, so waiting and timeouts are instant."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def azure() -> Iterator[FakeAzure]:
    fake = FakeAzure()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path).path.strip("/").split("/")
            if parts[0] == "operations":
                assert self.headers["Authorization"] == "Bearer test-token"
                status = fake.operation_statuses.pop(0)
                if status == 200:
                    fake.swap(parts[1])
                self.reply(status)
                return
            service, slot, endpoint = parts
            version = fake.versions.get((service, slot))
            self.reply(503 if version is None else 200, f"{version}\n" if endpoint == "version" else "ok")

        def do_POST(self) -> None:
            assert self.headers["Authorization"] == "Bearer test-token"
            assert json.loads(self.rfile.read(int(self.headers["Content-Length"]))) == {"targetSlot": "production"}
            path = urlsplit(self.path).path
            service = path.split("/")[8]
            assert path == (f"/subscriptions/sub-1/resourceGroups/rg-shop/providers/Microsoft.Web/sites/{service}/slots/shadow/slotsswap")
            if fake.swap_status == 200:
                fake.swap(service)
            self.reply(fake.swap_status, location=f"{fake.url}/operations/{service}")

        def reply(self, status: int, body: str = "", location: str | None = None) -> None:
            payload = body.encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            if location:
                self.send_header("Location", location)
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
def environment(azure: FakeAzure, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def app(name: str, shadow: bool = True) -> dict[str, Any]:
        config = {
            "service_name": f"app-{name}",
            "resource_group": "rg-shop",
            "image": f"shop/{name}",
            "live_url": f"{azure.url}/app-{name}/live",
        }
        return {**config, "shadow_url": f"{azure.url}/app-{name}/shadow"} if shadow else config

    config_path = tmp_path / "deploy-config.json"
    config_path.write_text(
        json.dumps(
            {
                "registry": "acme",
                "shadow_slot": "shadow",
                "environments": {"test": {"apps": {"web": app("web"), "api": app("api"), "job": app("job", shadow=False)}}},
            }
        )
    )
    monkeypatch.setattr(deploy, "az", azure.az)
    monkeypatch.setattr(deploy, "time", FakeClock())
    monkeypatch.setattr(deploy, "AZURE_MANAGEMENT_URL", azure.url)
    for name, value in {
        "ENVIRONMENT": "test",
        "APP_NAMES": "web",
        "APP_VERSIONS": NEW,
        "DEPLOY_CONFIG": str(config_path),
        "no_proxy": "127.0.0.1",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Any:
    def run_command(command: str) -> None:
        monkeypatch.setattr("sys.argv", ["deploy", command])
        deploy.main()

    return run_command


def test_deploys_to_the_shadow_slot(azure: FakeAzure, run: Any) -> None:
    azure.versions = {("app-web", "live"): OLD}

    run("deploy-to-shadow")

    assert azure.actions == [f"deploy acme.azurecr.io/shop/web:{NEW} to app-web/shadow"]
    assert azure.versions[("app-web", "live")] == OLD


def test_retries_a_failing_az_command(azure: FakeAzure, run: Any) -> None:
    azure.versions = {("app-web", "live"): OLD}
    azure.failing_az_calls = 2

    run("deploy-to-shadow")

    assert azure.versions[("app-web", "shadow")] == NEW


@pytest.mark.parametrize("command", ["deploy", "deploy-to-shadow"])
def test_skips_an_app_that_is_already_up_to_date(azure: FakeAzure, run: Any, command: str) -> None:
    azure.versions = {("app-web", "live"): NEW}

    run(command)

    assert azure.actions == []


def test_refuses_to_deploy_to_shadow_without_a_shadow_slot(azure: FakeAzure, run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_NAMES", "job")
    azure.versions = {("app-job", "live"): OLD}

    with pytest.raises(ValueError, match="app-job has no shadow slot"):
        run("deploy-to-shadow")


@pytest.mark.parametrize("swap_status", [200, 202], ids=["synchronous", "asynchronous"])
def test_swaps_the_shadow_slot_into_the_live_slot(azure: FakeAzure, run: Any, swap_status: int) -> None:
    azure.versions = {("app-web", "live"): OLD, ("app-web", "shadow"): NEW}
    azure.swap_status = swap_status

    run("deploy")

    assert azure.actions == ["swap app-web"]
    assert azure.versions == {("app-web", "live"): NEW, ("app-web", "shadow"): OLD}


def test_does_not_swap_when_the_shadow_slot_runs_another_version(azure: FakeAzure, run: Any) -> None:
    azure.versions = {("app-web", "live"): OLD, ("app-web", "shadow"): OLD}

    with pytest.raises(AssertionError, match=r"app-web \(shadow\) NOT OK after 300s"):
        run("deploy")

    assert azure.actions == []


def test_deploys_directly_when_the_live_slot_is_down(azure: FakeAzure, run: Any) -> None:
    azure.versions = {("app-web", "shadow"): NEW}

    run("deploy")

    assert azure.actions == [f"deploy acme.azurecr.io/shop/web:{NEW} to app-web/live"]


def test_picks_the_action_and_version_per_app(azure: FakeAzure, run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_NAMES", "web api job")
    monkeypatch.setenv("APP_VERSIONS", "2.0.0 3.0.0 4.0.0")
    azure.versions = {
        ("app-web", "live"): "2.0.0",
        ("app-api", "live"): OLD,
        ("app-api", "shadow"): "3.0.0",
        ("app-job", "live"): OLD,
    }

    run("deploy")

    assert azure.actions == ["deploy acme.azurecr.io/shop/job:4.0.0 to app-job/live", "swap app-api"]


@pytest.mark.parametrize(("swap_status", "operation_statuses"), [(409, []), (202, [202, 500])], ids=["rejected", "fails later"])
def test_fails_when_the_swap_fails(azure: FakeAzure, run: Any, swap_status: int, operation_statuses: list[int]) -> None:
    azure.versions = {("app-web", "live"): OLD, ("app-web", "shadow"): NEW}
    azure.swap_status = swap_status
    azure.operation_statuses = operation_statuses

    with pytest.raises(AssertionError, match="app-web NOT OK after 300s"):
        run("deploy")

    assert azure.versions[("app-web", "live")] == OLD


def test_check_passes_when_the_live_slot_runs_the_expected_version(azure: FakeAzure, run: Any) -> None:
    azure.versions = {("app-web", "live"): NEW}

    run("check")


@pytest.mark.parametrize("live", [{}, {("app-web", "live"): OLD}], ids=["down", "another version"])
def test_check_fails_when_the_live_slot_is_not_ok(azure: FakeAzure, run: Any, live: dict[tuple[str, str], str]) -> None:
    azure.versions = live

    with pytest.raises(AssertionError, match="app-web NOT OK after 300s"):
        run("check")


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("ENVIRONMENT", "prod", r"unknown environment 'prod' \(has: test\)"),
        ("APP_NAMES", "shop", r"unknown app 'shop' in test \(has: web, api, job\)"),
        ("APP_VERSIONS", "1 2", "APP_VERSIONS has 2 entries but APP_NAMES has 1"),
    ],
)
def test_rejects_invalid_input(run: Any, monkeypatch: pytest.MonkeyPatch, name: str, value: str, message: str) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=message):
        run("check")
