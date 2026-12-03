import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone

import pytest

from deploy.cloudrun.build_demo import RUNTIME_KEY, input_key, matching_runtime
from deploy.cloudrun.preview_legacy_images import candidates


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
