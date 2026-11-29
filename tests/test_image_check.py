"""The image check against small images built in the test: what it lets through and what stops a push."""

import io
import json
import tarfile
from pathlib import Path

from access_agent.image_check import Base, check, sha256, verdict

SERVER = b"print('server')\n"
TRACKED = {"src/access_agent/server.py": sha256(SERVER), "pyproject.toml": sha256(b"[project]\n")}
BASE_LAYER = "sha256:" + "b" * 64


def layer(files: dict[str, bytes | None]) -> bytes:
    """A layer tar. A None value is a symlink."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type, info.linkname = tarfile.SYMTYPE, "target"
                t.addfile(info)
            else:
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
    return out.getvalue()


def image(tmp_path: Path, ours: dict[str, bytes | None], env: list[str] | None = None, history: int = 1) -> Path:
    """docker save's layout: manifest.json, a config, the base's layer and ours."""
    base_files, our_files = layer({"etc/base.pem": b"base"}), layer(ours)
    config = {
        "config": {"Env": ["PATH=/usr/bin", "GPG_KEY=ABCDEF", *(env or [])], "Labels": {}},
        "history": [{"created_by": "base"}] + [{"created_by": "ours"}] * history,
        "rootfs": {"diff_ids": [BASE_LAYER, "sha256:" + sha256(our_files)]},
    }
    path = tmp_path / "image.tar"
    with tarfile.open(path, "w") as t:
        for name, data in {
            "manifest.json": json.dumps([{"Config": "config.json", "Layers": ["base.tar", "ours.tar"]}]).encode(),
            "config.json": json.dumps(config).encode(),
            "base.tar": base_files,
            "ours.tar": our_files,
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return path


BASE = Base(layers=[BASE_LAYER], env=["PATH=/usr/bin", "GPG_KEY=ABCDEF"], history=1)


def test_the_commits_files_and_system_files_pass_and_the_base_is_skipped(tmp_path):
    files = {
        "app/src/access_agent/server.py": SERVER,
        "usr/local/lib/python3.12/site-packages/pkg/__init__.py": b"",
        "usr/local/lib/python3.12/site-packages/certifi/cacert.pem": b"public certs",
        "usr/local/bin/uvicorn": None,
        "etc/passwd": b"agent:x:10001",
        "var/lib/apt/lists/.wh.lock": b"",
    }
    report = check(image(tmp_path, files), BASE, TRACKED, tmp_path / "out")
    assert report.problems == [] and report.checked_layers == 1
    assert report.files == 5  # the whiteout isn't a file; the base's etc/base.pem was never looked at
    assert (tmp_path / "out/layers/app/src/access_agent/server.py").read_bytes() == SERVER
    dumped = json.loads((tmp_path / "out/image-config.json").read_text())
    assert dumped["env"] == [] and dumped["history"] == [{"created_by": "ours"}]  # GPG_KEY is the base's


def test_files_the_commit_doesnt_have_or_has_differently_stop_the_push(tmp_path):
    files = {
        "app/src/access_agent/server.py": SERVER + b"# changed\n",
        "app/src/access_agent/extra.py": b"",
        "app/.env": b"KEY=1",
        "root/notes.txt": b"",
        "opt/tool": b"",
    }
    problems = check(image(tmp_path, files), BASE, TRACKED, None).problems
    assert problems == [
        "app/src/access_agent/server.py: differs from the commit's copy",
        "app/src/access_agent/extra.py: under app/ but not a tracked file of the commit",
        "app/.env: named like a key or credential",
        "root/notes.txt: outside app/ and the system directories",
        "opt/tool: outside app/ and the system directories",
    ]


def test_settings_named_like_secrets_stop_the_push(tmp_path):
    problems = check(image(tmp_path, {}, env=["API_TOKEN=x", "STATE_DIR=/state"]), BASE, TRACKED, None).problems
    assert problems == ["ENV API_TOKEN is named like a secret"]


def test_unsafe_paths_are_refused_and_never_extracted(tmp_path):
    report = check(image(tmp_path, {"../escape": b"x"}), BASE, TRACKED, tmp_path / "out")
    assert report.problems == ["../escape: unsafe path in a layer"]
    assert not (tmp_path / "escape").exists()


def test_what_counts_as_a_credential():
    for path in [
        "usr/share/x/id_rsa",
        "etc/app.key",
        "var/tf/terraform.tfstate",
        "usr/x/.git/config",
        "etc/.ssh/known",
        "var/lib/.azure/msal_token_cache.json",
        "etc/site.pfx",
    ]:
        assert verdict(path, TRACKED, None) is not None, path
    assert verdict("app/tasks/test.jsonl", {"tasks/test.jsonl": "x"}, None) == "the test set never goes in the image"
    for path in [
        "etc/ssl/certs/ca.pem",
        "usr/share/ca-certificates/mozilla/x.crt",
        "usr/lib/python3/keys.py",
        "usr/share/doc/keyring/README",
    ]:
        assert verdict(path, TRACKED, None) is None, path
