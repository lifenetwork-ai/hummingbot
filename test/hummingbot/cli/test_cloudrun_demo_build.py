import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from string import Template

import pytest
import yaml

from deploy.cloudrun.build_demo import RUNTIME_KEY, input_key, matching_runtime
from deploy.cloudrun.preview_legacy_images import candidates


@pytest.mark.parametrize("deploy_exit", [0, 23])
def test_cloud_build_passes_bake_digest_to_slim_deployer(tmp_path, deploy_exit):
    config = Path(__file__).resolve().parents[3] / "deploy/cloudrun/cloudbuild.yaml"
    steps = {step["id"]: step for step in yaml.safe_load(config.read_text())["steps"]}
    digest = "sha256:" + "a" * 64
    metadata = {"containerimage.digest": digest, "containerimage.config.digest": "sha256:" + "b" * 64}
    # Stand in for a completed Bake without starting a real build or deployment.
    (tmp_path / "demo-build.json").write_text(json.dumps({"demo": metadata}))
    build_script = tmp_path / "deploy/cloudrun/build_demo.py"
    build_script.parent.mkdir(parents=True)
    build_script.write_text(
        "from unittest.mock import Mock\n"
        "import subprocess\n"
        "from deploy.cloudrun import build_demo\n"
        "build_demo.publish = Mock()\n"
        "storage = Mock()\n"
        "storage.read.return_value = ('0', {})\n"
        "storage.replace.side_effect = ['1', '2']\n"
        "build_demo.PromotionState = Mock(return_value=storage)\n"
        "try:\n    build_demo.main()\n"
        "except subprocess.CalledProcessError as error:\n    raise SystemExit(error.returncode)\n")
    (tmp_path / "docker").symlink_to(shutil.which("true"))
    gcloud = tmp_path / "gcloud"
    gcloud.write_text('#!/bin/sh\nif [ "$1" = info ]; then echo "$SDK_PYTHON"; exit 0; fi\n'
                      'printf "%s\\n" "$*" >> calls\n'
                      'if [ "$2" = services ]; then exit "$UPDATE_EXIT"; fi\n')
    gcloud.chmod(0o755)
    env = dict(os.environ, COMMIT_SHA="e" * 40, BRANCH_NAME="dev", BUILD_ID="job", LOCATION="global", HBOT_IMAGE="registry/demo",
               PROJECT_ID="test", _REGION="test", UPDATE_EXIT=str(deploy_exit), SDK_PYTHON=sys.executable,
               PYTHONPATH=str(config.parents[2]))
    bash = shutil.which("bash")

    def run_step(name, path):
        args = [arg.replace("$$", "$") for arg in steps[name]["args"]]
        step_env = dict(Template(item).substitute(env).split("=", 1) for item in steps[name]["env"])
        return subprocess.run([bash, *args], cwd=tmp_path, env={**env, **step_env, "PATH": path}, capture_output=True, text=True)

    run_step("build", str(tmp_path) + os.pathsep + env["PATH"]).check_returncode()
    result = run_step("deploy", str(tmp_path))
    assert result.returncode == deploy_exit, result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert f"--image=registry/demo@{digest}" in calls[0].split()
    assert len(calls) == 2
    if deploy_exit:
        assert f"--filter=spec.containers.image=registry/demo@{digest}" in calls[1].split()
    else:
        assert calls[1].split()[:6] == ["artifacts", "docker", "tags", "add", f"registry/demo@{digest}", "registry/demo:latest"]


def test_runtime_key_survives_checkout_timestamps_and_detects_changed_native_inputs(tmp_path):
    source = tmp_path / "book.pyx"
    source.write_bytes(b"v1")
    original = input_key(tmp_path)
    os.utime(source, (100, 100))
    assert input_key(tmp_path) == original
    source.write_bytes(b"v2")
    assert input_key(tmp_path) != original
    source.write_bytes(b"v1")
    source.rename(tmp_path / "other.pyx")
    assert input_key(tmp_path) != original


def test_native_cache_uses_package_marker_paths_and_native_source_contents(tmp_path):
    package = tmp_path / "hummingbot" / "client"
    package.mkdir(parents=True)
    marker = package / "__init__.py"
    without_marker = input_key(tmp_path)
    marker.write_text("from .command import Command\n")
    original = input_key(tmp_path)
    marker.write_text("# Only the Python application imports this module.\n")
    assert input_key(tmp_path) == original != without_marker
    header = package / "extension.pxd"
    header.touch()
    with_header = input_key(tmp_path)
    header.write_text("cdef int quantity\n")
    assert input_key(tmp_path) != with_header


def test_matching_runtime_pins_the_manifest_that_carried_the_key(monkeypatch):
    raw = json.dumps({"annotations": {RUNTIME_KEY: "matching"}}).encode()
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, raw, b""))
    assert matching_runtime("registry/demo", "matching") == f"sha256:{hashlib.sha256(raw).hexdigest()}"
    assert matching_runtime("registry/demo", "changed") is None


@pytest.mark.parametrize("missing", [True, False])
def test_registry_failure_only_rebuilds_for_an_absent_runtime(monkeypatch, missing):
    error = b"ERROR: registry/demo:runtime: not found" if missing else b"ERROR: 403 Forbidden"
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, b"", error))
    if missing:
        assert matching_runtime("registry/demo", "key") is None
    else:
        with pytest.raises(RuntimeError, match="403"):
            matching_runtime("registry/demo", "key")


def test_storage_preview_protects_revisions_tags_recent_versions_and_other_packages():
    def version(day, digest, tags, package="registry/demo"):
        return {"package": package, "version": digest, "tags": tags, "createTime": f"2026-11-{day:02d}T00:00:00Z",
                "metadata": {"imageSizeBytes": "123"}}

    images = [version(25, str(i), []) for i in range(20)]
    images += [version(24, "within-age-window", []), version(2, "rollback", []), version(2, "manual", ["keep"]),
               version(2, "runtime", ["runtime"]), version(2, "truncated", ["a" * 40] * 100),
               version(2, "unused", ["a" * 40]), version(2, "cache", []),
               version(1, "sibling", [], "registry/demo-other")]
    result = candidates(images, "registry/demo", {"registry/demo@rollback"}, datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert {r["image"] for r in result} == {"registry/demo@unused", "registry/demo@cache"}
