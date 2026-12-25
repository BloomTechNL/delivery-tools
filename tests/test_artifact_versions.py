from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from delivery_tools import artifact_versions

Run = Callable[..., dict[str, str]]


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    write(root / "dist/web/index.html", "web")
    write(root / "dist/web/assets/app.js", "js")
    write(root / "dist/api/main.js", "api")
    write(root / "Dockerfile", "FROM scratch")
    config = {"common_inputs": ["Dockerfile"], "apps": {"web": ["dist/web"], "api": ["dist/api"]}}
    write(root / "artifact-versions.json", json.dumps(config))
    return root


@pytest.fixture
def run(workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Run:
    def run_tool(app_names: str = "") -> dict[str, str]:
        output = tmp_path / "output"
        output.write_text("")
        monkeypatch.setenv("APP_NAMES", app_names)
        monkeypatch.setenv("ARTIFACT_VERSIONS_CONFIG", str(workspace / "artifact-versions.json"))
        monkeypatch.setenv("GITHUB_WORKSPACE", str(workspace))
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        artifact_versions.main()
        name, _, value = output.read_text().partition("=")
        assert name == "versions"
        versions: dict[str, str] = json.loads(value)
        return versions

    return run_tool


def test_hashes_the_sorted_paths_and_contents(run: Run) -> None:
    def sha256(content: str) -> str:
        return hashlib.sha256(content.encode()).hexdigest()

    expected = f"{sha256('FROM scratch')} Dockerfile\n{sha256('js')} dist/web/assets/app.js\n{sha256('web')} dist/web/index.html\n"

    assert run("web") == {"web": sha256(expected)}


def test_computes_all_apps_by_default(run: Run) -> None:
    assert list(run()) == ["web", "api"]


def test_only_changes_the_app_whose_files_change(run: Run, workspace: Path) -> None:
    before = run()
    write(workspace / "dist/web/index.html", "changed")
    after = run()

    assert after["web"] != before["web"]
    assert after["api"] == before["api"]


def test_changes_when_a_file_is_renamed(run: Run, workspace: Path) -> None:
    before = run("web")
    (workspace / "dist/web/index.html").rename(workspace / "dist/web/home.html")

    assert run("web") != before


def test_changes_every_app_when_a_common_input_changes(run: Run, workspace: Path) -> None:
    before = run()
    write(workspace / "Dockerfile", "FROM node")
    after = run()

    assert after["web"] != before["web"]
    assert after["api"] != before["api"]


def test_ignores_files_that_are_not_an_input(run: Run, workspace: Path) -> None:
    before = run()
    write(workspace / "README.md", "docs")

    assert run() == before


def test_refuses_a_missing_input(run: Run, workspace: Path) -> None:
    (workspace / "Dockerfile").unlink()

    with pytest.raises(ValueError, match="Missing Dockerfile"):
        run()


def test_refuses_an_unknown_app(run: Run) -> None:
    with pytest.raises(ValueError, match=r"unknown app\(s\): nope \(has: web, api\)"):
        run("web nope")
