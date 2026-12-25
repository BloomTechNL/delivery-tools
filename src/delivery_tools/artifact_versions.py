"""Compute a content hash per app, to use as image tag and expected /version.

Usage: python3 -m delivery_tools.artifact_versions

Which files end up in the image of each app is in a JSON config file. Build the apps first.

Environment variables:
  APP_NAMES                   space-separated list of apps, by default all apps in the config file
  ARTIFACT_VERSIONS_CONFIG    path of the config file, by default artifact-versions.json in the working directory
  GITHUB_WORKSPACE            directory that the paths in the config file are relative to, by default the working directory
  GITHUB_OUTPUT               file to write the output `versions` to, a JSON object of versions by app
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_files(root: Path, inputs: list[str]) -> str:
    """Hash the contents and the paths, relative to root, of the given files and of all files in the given directories."""
    files: set[Path] = set()
    for item in inputs:
        path = root / item
        if not path.exists():
            raise ValueError(f"Missing {item}, has the app been built?")
        files.update([path] if path.is_file() else (p for p in path.rglob("*") if p.is_file()))
    by_name = {file.relative_to(root).as_posix(): file for file in files}
    lines = [f"{sha256_file(by_name[name])} {name}\n" for name in sorted(by_name, key=str.encode)]
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def main() -> None:
    config_path = Path(os.environ.get("ARTIFACT_VERSIONS_CONFIG") or "artifact-versions.json")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    available: dict[str, list[str]] = config["apps"]
    common_inputs: list[str] = config.get("common_inputs", [])

    apps = os.environ.get("APP_NAMES", "").split() or list(available)
    unknown = [app for app in apps if app not in available]
    if unknown:
        raise ValueError(f"{config_path.name}: unknown app(s): {', '.join(unknown)} (has: {', '.join(available)})")

    root = Path(os.environ.get("GITHUB_WORKSPACE") or ".")
    versions = {}
    for app in apps:
        versions[app] = hash_files(root, available[app] + common_inputs)
        print(f"{app}: {versions[app]}")

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"versions={json.dumps(versions)}\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(error, file=sys.stderr)
        sys.exit(1)
