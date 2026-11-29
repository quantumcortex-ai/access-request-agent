"""Check the agent's image before it's pushed: our layers hold only what they should, and nothing secret.

    docker save agent:check -o image.tar
    python3 src/access_agent/image_check.py --image image.tar --dockerfile Dockerfile --repo . --extract layers/
    gitleaks dir layers/ --redact --exit-code 1

The package is public, so whatever an image holds is published the moment it's pushed. This looks only at the
layers above the base image (the base is pinned by digest and isn't ours), and fails on:

- a file under app/ that isn't a tracked file of the commit under src/, policy/, the three top-level files or the
  gate's task files, or that differs from it; the test set, ever;
- a file anywhere other than app/ and the system directories (usr, etc, var, lib, bin, sbin);
- a file whose name looks like a key or a credential (.env, *.pem, *.key, id_rsa, *.tfstate, .git/, .ssh/, ...),
  apart from the public CA bundles;
- an ENV or label whose name looks like it holds a secret.

It writes every regular file of those layers, plus the ENV, labels and history the Dockerfile adds (which show
values and build arguments), into --extract for gitleaks. gitleaks' default rules skip site-packages, so
third-party code is checked only for where it sits and what it's named. Paths only in the output: a public repo's
logs are public. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

APP = "app/"
APP_TOP = ("pyproject.toml", "README.md", "LICENSE", "tasks/tasks.jsonl", "tasks/dev-probes.jsonl", "tasks/prices.toml")
APP_TREES = ("src/", "policy/")
SYSTEM = ("usr/", "etc/", "var/", "lib/", "lib64/", "bin/", "sbin/")

SECRET_NAME = re.compile(
    r"^\.env(\..+)?$|\.(pem|key|p12|pfx|jks|keystore|tfstate|tfvars)$|\.tfstate\.|^id_(rsa|dsa|ecdsa|ed25519)"
    r"|^\.(netrc|npmrc|pypirc|git-credentials|dockercfg)$|^credentials(\.json)?$",
    re.I,
)
SECRET_DIRS = {".git", ".ssh", ".azure", ".aws", ".docker", ".kube", ".gnupg"}
# Public certificate bundles that the OS and certifi ship.
PUBLIC_CERTS = (
    "etc/ssl/",
    "usr/share/ca-certificates/",
    "usr/lib/ssl/",
    "usr/local/lib/python3.12/site-packages/certifi/cacert.pem",
)
SECRET_SETTING = re.compile(r"secret|token|password|passwd|api_?key|private|credential|connection_?string", re.I)


@dataclass
class Report:
    checked_layers: int = 0
    files: int = 0
    problems: list[str] = field(default_factory=list)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tracked_files(repo: Path) -> dict[str, str]:
    """The commit's files that may go under app/, with their hashes."""
    listed = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "ls-files", "-z", "--", *APP_TOP, *APP_TREES],  # noqa: S607
        capture_output=True,
        check=True,
    ).stdout.split(b"\0")
    return {p.decode(): sha256((repo / p.decode()).read_bytes()) for p in listed if p}


@dataclass
class Base:
    """What the pinned base image brings, so the check looks only at what we add."""

    layers: list[str]
    env: list[str]
    history: int  # how many history entries are the base's


def base_image(dockerfile: Path) -> Base:
    """The base image's layers, ENV and history length, from the Dockerfile's pinned FROM."""
    froms = [line.split()[1] for line in dockerfile.read_text().splitlines() if line.upper().startswith("FROM ")]
    if len(froms) != 1 or "@sha256:" not in froms[0]:
        raise SystemExit("The Dockerfile needs one FROM, pinned by digest.")
    ref = froms[0]

    def docker(*args: str) -> str:
        return subprocess.run(  # noqa: S603
            ["docker", *args],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,  # noqa: S607
        ).stdout

    docker("pull", "-q", ref)
    inspect = json.loads(docker("image", "inspect", ref))[0]
    history = docker("image", "history", "--no-trunc", "-q", ref).split()
    return Base(layers=inspect["RootFS"]["Layers"], env=inspect["Config"].get("Env") or [], history=len(history))


def verdict(path: str, tracked: Mapping[str, str], digest: str | None) -> str | None:
    """Why this file shouldn't be in our layers, or None. `digest` is its content hash, None for a link."""
    parts = PurePosixPath(path).parts
    name = parts[-1]
    if any(p in SECRET_DIRS for p in parts[:-1]):
        return "inside a directory that holds credentials"
    if SECRET_NAME.search(name) and not path.startswith(PUBLIC_CERTS):
        return "named like a key or credential"
    if path.startswith(APP):
        rel = path[len(APP) :]
        if rel == "tasks/test.jsonl":
            return "the test set never goes in the image"
        if rel not in tracked:
            return "under app/ but not a tracked file of the commit"
        if digest is not None and digest != tracked[rel]:
            return "differs from the commit's copy"
        return None
    if not path.startswith(SYSTEM):
        return "outside app/ and the system directories"
    return None


def safe_name(name: str) -> str | None:
    """A layer member's path, relative and without '..', or None."""
    path = PurePosixPath(name.removeprefix("./"))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    return str(path)


def ours(config: Mapping, base: Base) -> dict:
    """The ENV entries, labels and history the Dockerfile adds. The base's own (its GPG_KEY, say) aren't ours."""
    inner = config.get("config") or {}
    return {
        "env": [e for e in inner.get("Env") or [] if e not in base.env],
        "labels": inner.get("Labels") or {},
        "history": (config.get("history") or [])[base.history :],
    }


def settings_problems(added: Mapping) -> list[str]:
    problems = []
    for entry in added["env"]:
        key = entry.split("=", 1)[0]
        if SECRET_SETTING.search(key):
            problems.append(f"ENV {key} is named like a secret")
    for key in added["labels"]:
        if SECRET_SETTING.search(key):
            problems.append(f"label {key} is named like a secret")
    return problems


def check(image_tar: Path, base: Base, tracked: Mapping[str, str], extract: Path | None) -> Report:
    report = Report()
    base_ids = set(base.layers)
    with tarfile.open(image_tar) as image:
        manifest = json.load(image.extractfile("manifest.json"))[0]
        config = json.load(image.extractfile(manifest["Config"]))
        added = ours(config, base)
        report.problems += settings_problems(added)
        if extract is not None:
            extract.mkdir(parents=True, exist_ok=True)
            (extract / "image-config.json").write_text(json.dumps(added, indent=1))

        for layer, diff_id in zip(manifest["Layers"], config["rootfs"]["diff_ids"], strict=True):
            if diff_id in base_ids:
                continue
            report.checked_layers += 1
            with tarfile.open(fileobj=image.extractfile(layer), mode="r:*") as members:
                for m in members:
                    if m.isdir() or PurePosixPath(m.name).name.startswith(".wh."):
                        continue  # directories, and whiteouts (files the layer deletes)
                    path = safe_name(m.name)
                    if path is None:
                        report.problems.append(f"{m.name}: unsafe path in a layer")
                        continue
                    report.files += 1
                    data = members.extractfile(m).read() if m.isfile() else None
                    why = verdict(path, tracked, sha256(data) if data is not None else None)
                    if why:
                        report.problems.append(f"{path}: {why}")
                    if extract is not None and data is not None:
                        target = extract / "layers" / path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--image", required=True, type=Path, help="docker save output")
    parser.add_argument("--dockerfile", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path, help="the checkout the image was built from")
    parser.add_argument("--extract", type=Path, help="write the layers' files and the image config here")
    args = parser.parse_args(argv)

    report = check(args.image, base_image(args.dockerfile), tracked_files(args.repo), args.extract)
    print(f"Checked {report.checked_layers} layers above the base, {report.files} files.")
    if report.problems:
        print(f"{len(report.problems)} problem(s); the image is not pushed:", file=sys.stderr)
        for problem in report.problems[:200]:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print("Every file is where it belongs, and none is named like a secret.")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
