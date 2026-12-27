import hashlib
import os
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

GITHUB = Path(__file__).resolve().parents[1] / ".github"


@pytest.mark.parametrize("case,requests", [
    ("cached", []), ("corrupt-cache", ["direct"]), ("cold", ["direct"]),
    ("403", ["direct", "api"]), ("bad-digest", ["direct", "api"]), ("offline", ["direct", "api"]),
])
def test_miniforge_bootstrap_checks_bytes_before_setup(tmp_path, case, requests):
    action = GITHUB / "actions/install_env_and_hb/action.yml"
    steps = yaml.safe_load(action.read_text())["runs"]["steps"]
    setup, = [step for step in steps if step.get("uses", "").startswith("conda-incubator/setup-miniconda@")]
    assert "miniforge-version" not in setup["with"]
    cache, = [step for step in steps if step.get("id") == "installer-cache"]
    verify, = [step for step in steps if step.get("id") == "installer"]
    assert steps.index(cache) < steps.index(verify) < steps.index(setup)
    assert setup["with"]["installer-url"] == "file://" + cache["with"]["path"]
    installer = Path(cache["with"]["path"].replace("${{ runner.temp }}", str(tmp_path)))
    if case in ("cached", "corrupt-cache"):
        installer.write_bytes(b"verified" if case == "cached" else b"broken")

    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/bash
set -eu
while [[ "$1" != --output ]]; do shift; done
out=$2
case "$*" in
    *https://github.com/conda-forge/miniforge/releases/download/*)
        echo direct >> calls
        [[ "$*" != *"$GH_TOKEN"* ]] || exit 2
        case "$CASE" in 403|bad-digest|offline) exit 22;; esac ;;
    *https://api.github.com/repos/conda-forge/miniforge/releases/assets/*)
        echo api >> calls
        [[ "$*" == *"application/octet-stream"* && "$*" == *"$GH_TOKEN"* ]] || exit 2
        [[ "$CASE" != offline ]] || exit 22 ;;
    *) exit 2 ;;
esac
if [[ "$CASE" == bad-digest ]]; then printf corrupt; else printf verified; fi > "$out"
""")
    curl.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", RUNNER_TEMP=str(tmp_path),
               CASE=case, GH_TOKEN="test-token", MINIFORGE_SHA256=hashlib.sha256(b"verified").hexdigest())
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", verify["run"]], cwd=tmp_path, env=env)
    calls = tmp_path / "calls"
    assert (calls.read_text().splitlines() if calls.exists() else []) == requests
    if case in ("bad-digest", "offline"):
        assert result.returncode != 0
        assert not installer.exists()
    else:
        assert result.returncode == 0
        assert installer.read_bytes() == b"verified"


def test_native_cache_tracks_package_layout_and_rejects_stale_bundle(tmp_path, monkeypatch):
    native = runpy.run_path(str(GITHUB / "actions/compile_hummingbot/cache_extensions.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "same toolchain")
    monkeypatch.setattr("importlib.metadata.distributions", lambda: [])
    package = Path("hummingbot/connector")
    package.mkdir(parents=True)
    marker = package / "__init__.py"
    marker.touch()
    (package / "dummy.pyx").touch()
    paths = native["extension_paths"]()
    paths[0].write_bytes(b"original")
    bundle = tmp_path / "bundle"
    native["write_bundle"](bundle, paths)
    key = native["fingerprint"]()
    marker.write_text("# Python-only change")
    assert native["fingerprint"]() == key
    paths[0].unlink()
    native["restore_bundle"](bundle, paths)
    assert paths[0].read_bytes() == b"original"

    marker.rename(package.parent / marker.name)
    assert native["fingerprint"]() != key
    paths[0].unlink()
    with pytest.raises(ValueError):
        native["restore_bundle"](bundle, paths)
    assert not paths[0].exists()


@pytest.mark.parametrize("damage", [None, "mode", "symlink", "contents", "missing", "startup", "broken-source"])
def test_python_snapshot_only_activates_an_intact_environment(tmp_path, damage):
    action = GITHUB / "actions/install_env_and_hb"
    steps = yaml.safe_load((action / "action.yml").read_text())["runs"]["steps"]
    prefix = tmp_path / "prefix"
    output = tmp_path / "output"
    env = dict(os.environ, RUNNER_TEMP=str(tmp_path), GITHUB_ACTION_PATH=str(action),
               PREFIX=str(prefix), CONDA_PREFIX=str(prefix), GITHUB_OUTPUT=str(output))

    def run(step_id):
        script = next(step["run"] for step in steps if step.get("id") == step_id)
        subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=env, cwd=tmp_path, check=True)

    commands = prefix / "bin"
    commands.mkdir(parents=True)
    for name in ("python3.13", "coverage", "pytest", "pre-commit", "diff-cover"):
        command = commands / name
        command.write_text("#!/bin/sh\nexit 1\n" if damage == "startup" else "#!/bin/sh\nexit 0\n")
        command.chmod(0o755)
    (commands / "python").symlink_to("python3.13")
    if damage == "broken-source":
        # Even a matching digest cannot make a non-executable tool usable.
        (commands / "pytest").chmod(0o644)
    run("snapshot")
    prefix.rename(tmp_path / "source")
    prefix.mkdir()
    (prefix / "empty").touch()
    cached = tmp_path / "hbot-python/env/bin"
    if damage == "mode":
        (cached / "coverage").chmod(0o644)
    elif damage == "symlink":
        (cached / "python").unlink()
        (cached / "python").symlink_to("pytest")
    elif damage == "contents":
        (cached / "pytest").write_bytes(b"bad")
    elif damage == "missing":
        (cached / "diff-cover").unlink()
    run("validate")
    assert ("hit=true" in output.read_text()) == (damage is None)
    assert (prefix / "empty").exists() == (damage is not None)


def test_e2e_shards_download_the_same_run_artifact_across_attempts():
    jobs = yaml.safe_load((GITHUB / "workflows/workflow.yml").read_text())["jobs"]
    build = jobs["cloudrun_image"]["steps"]
    shards = jobs["offline_e2e"]["steps"]
    assert not any(step.get("uses", "").startswith("actions/cache/") and
                   "cloudrun-image" in step["with"]["path"] for step in build + shards)
    upload, = [step["with"] for step in build if step.get("uses", "").startswith("actions/upload-artifact@")]
    download, = [step["with"] for step in shards if step.get("uses", "").startswith("actions/download-artifact@")]
    assert upload["name"] == download["name"] and "run_attempt" not in upload["name"]
    assert upload["path"] == download["path"]
    assert upload["overwrite"] and upload["if-no-files-found"] == "error"
    assert "run-id" not in download


@pytest.mark.parametrize('case', ['502', 'outage', 'wrong-id', 'upgrade'])
def test_e2e_image_bundle_survives_transient_pull_and_verifies_each_shard(tmp_path, case):
    jobs = yaml.safe_load((GITHUB / 'workflows/workflow.yml').read_text())['jobs']
    archive, = [s['run'] for s in jobs['cloudrun_image']['steps'] if 'LAYER_BUILD_OUTCOME' in s.get('env', {})]
    restore, = [s['run'] for s in jobs['offline_e2e']['steps'] if 'CLOUDRUN_PREVIOUS_IMAGE' in s.get('env', {}) and
                'SHARD_INDEX' not in s['env']]
    (tmp_path / '.github').symlink_to(GITHUB, target_is_directory=True)
    docker = tmp_path / 'docker'
    docker.write_text("""#!/bin/bash
set -eu
case "$1" in
  pull)
    echo "$2" >> pulls
    if [[ "$2" == registry:2 && ( "$CASE" == outage || ! -e retried ) ]]; then
      touch retried
      echo '502 Bad Gateway' >&2
      exit 1
    fi ;;
  image)
    shift 4
    for ref in "$@"; do
      if [[ -f loaded && "$CASE" == wrong-id && "$ref" == registry:2 ]]; then echo wrong; else echo "id-$ref"; fi
    done ;;
  save) shift; printf '%s\\n' "$@" ;;
  load) gzip -dc "$3" > loaded ;;
  *) exit 2 ;;
esac
""")
    # Run the actual bash steps on hosts without GNU timeout, without waiting through retry delays.
    (tmp_path / 'timeout').write_text('#!/bin/bash\nwhile [[ "$1" != docker ]]; do shift; done\nexec "$@"\n')
    (tmp_path / 'sleep').write_text('#!/bin/bash\necho "$1" >> delays\n')
    for command in (docker, tmp_path / 'timeout', tmp_path / 'sleep'):
        command.chmod(0o755)
    previous = 'example.org/previous@sha256:' + 'a' * 64
    env = dict(os.environ, PATH=f'{tmp_path}:{os.environ["PATH"]}', CASE=case, RUNNER_TEMP=str(tmp_path),
               LAYER_BUILD_OUTCOME='success', LAYER_BUILD_METADATA='{}',
               CLOUDRUN_PREVIOUS_IMAGE=previous if case == 'upgrade' else '')

    def run(step):
        return subprocess.run(['bash', '-eo', 'pipefail', '-c', step], cwd=tmp_path, env=env, timeout=10).returncode

    assert run(archive) == (1 if case == 'outage' else 0)
    pulls = (tmp_path / 'pulls').read_text().splitlines()
    assert pulls.count('registry:2') == (3 if case == 'outage' else 2)
    assert pulls.count('postgres:14-alpine') == 1
    assert (tmp_path / 'delays').read_text().splitlines() == (['5', '15'] if case == 'outage' else ['5'])
    if case == 'outage':
        assert not (tmp_path / 'cloudrun-image/image.tar.gz').exists()
        return
    for _ in jobs['offline_e2e']['strategy']['matrix']['shard']:
        assert run(restore) == (1 if case == 'wrong-id' else 0)
        assert (tmp_path / 'loaded').read_text().splitlines() == ['hummingbot-cloudrun:local', 'postgres:14-alpine', 'registry:2']
    assert (tmp_path / 'pulls').read_text().splitlines() == pulls + ([previous] * 3 if case == 'upgrade' else [])
