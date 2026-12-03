import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event, Lock
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from deploy.cloudrun import build_demo


class MemoryPromotionState:
    def __init__(self):
        self.lock = Lock()
        self.generation = 0
        self.data = {}

    def read(self):
        with self.lock:
            return str(self.generation), self.data.copy()

    def replace(self, generation, commit, owner):
        with self.lock:
            if generation != str(self.generation):
                return None
            self.generation += 1
            self.data = dict(commit=commit, owner=owner)
            return str(self.generation)


def test_promotion_object_reads_and_writes_the_same_generation(monkeypatch):
    storage = MemoryPromotionState()
    object_name = "hummingbot-demo/region/promotion.json"

    def request(req, timeout):
        assert req.get_header("Authorization") == "Bearer test-token"
        assert timeout > 0
        url = urlsplit(req.full_url)
        params = parse_qs(url.query)
        generation, current = storage.read()
        if req.get_method() == "GET":
            assert unquote(url.path) == "/storage/v1/b/project_cloudbuild/o/" + object_name
            assert params == {"alt": ["media"]}
            if not current:
                raise HTTPError(req.full_url, 404, "Not found", {}, None)
            response = BytesIO(json.dumps(current).encode())
            response.headers = {"x-goog-generation": generation}
            return response
        assert url.path == "/upload/storage/v1/b/project_cloudbuild/o"
        assert params["name"] == [object_name] and params["uploadType"] == ["media"]
        assert req.get_header("Content-type") == "application/json"
        changed = storage.replace(params["ifGenerationMatch"][0], **json.loads(req.data))
        if changed is None:
            raise HTTPError(req.full_url, 412, "Precondition failed", {}, None)
        return BytesIO(json.dumps({"generation": changed}).encode())

    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "test-token\n")
    monkeypatch.setattr(build_demo, "urlopen", request)
    state = build_demo.PromotionState("project", "region")
    assert state.read() == ("0", {})
    assert state.replace("0", "sha", "global/build") == "1"
    assert state.replace("0", "stale", None) is None
    generation, value = state.read()
    assert (generation, value) == ("1", {"commit": "sha", "owner": "global/build"})
    assert state.replace(generation, "sha", None) == "2"
    assert state.read() == ("2", {"commit": "sha", "owner": None})


def test_storage_permission_errors_abort_promotion(monkeypatch):
    def forbidden(req, timeout):
        raise HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "test-token")
    monkeypatch.setattr(build_demo, "urlopen", forbidden)
    state = build_demo.PromotionState("project", "region")
    with pytest.raises(HTTPError, match="403"):
        state.read()
    with pytest.raises(HTTPError, match="403"):
        state.replace("0", "sha", "global/build")


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    commits = []
    for message in ("older", "newer"):
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
                        "commit", "-qm", message, "--allow-empty"], check=True)
        commits.append(subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip())
    return commits


def promote(state, commit):
    build_demo.promote(state, project="project", region="region", build_location="global", build_id=commit[:12],
                       commit=commit, image="registry/demo", digest="sha256:" + commit[:32] * 2,
                       runtime_digest="sha256:" + commit[-32:] * 2)


def test_older_build_finishing_last_cannot_deploy_or_retag(history, monkeypatch):
    state = MemoryPromotionState()
    promoted = []
    monkeypatch.setattr(build_demo, "deploy_and_tag", lambda project, region, image, digest, runtime_digest:
                        promoted.append((digest, runtime_digest)))
    older, newer = history
    promote(state, newer)
    promote(state, older)
    assert promoted == [("sha256:" + newer[:32] * 2, "sha256:" + newer[-32:] * 2)]
    assert state.data == dict(commit=newer, owner=None)


def test_newer_build_waits_through_both_deploy_and_tag(history, monkeypatch):
    state = MemoryPromotionState()
    deploying, waiting, finish_older = Event(), Event(), Event()
    older, newer = history
    actions = []

    def activate(project, region, image, digest, runtime_digest):
        actions.append(("deploy", digest))
        if digest.endswith(older[:32]):
            deploying.set()
            assert finish_older.wait(5)
        actions.extend([("runtime", runtime_digest), ("latest", digest)])

    def build_finished(project, location, build):
        assert build == older[:12]
        waiting.set()
        return False

    monkeypatch.setattr(build_demo, "deploy_and_tag", activate)
    monkeypatch.setattr(build_demo, "build_finished", build_finished)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(promote, state, older)
        assert deploying.wait(5)
        second = workers.submit(promote, state, newer)
        try:
            assert waiting.wait(5)
            assert len(actions) == 1
        finally:
            finish_older.set()
        first.result(timeout=5)
        second.result(timeout=10)
    assert actions == [(action, "sha256:" + checksum * 2) for commit in history
                       for action, checksum in (("deploy", commit[:32]), ("runtime", commit[-32:]), ("latest", commit[:32]))]


def test_failed_or_interrupted_promotion_can_be_retried(history, monkeypatch):
    older, newer = history
    state = MemoryPromotionState()
    state.replace("0", older, "global/terminated-build")
    monkeypatch.setattr(build_demo, "build_finished", lambda project, location, build: build == "terminated-build")

    def failed_deploy(*args):
        raise RuntimeError("revision failed")

    monkeypatch.setattr(build_demo, "deploy_and_tag", failed_deploy)
    with pytest.raises(RuntimeError, match="revision failed"):
        promote(state, newer)
    assert state.data == dict(commit=newer, owner=None)
    promote(state, older)
    retried = []
    monkeypatch.setattr(build_demo, "deploy_and_tag", lambda *args: retried.append(args[-2:]))
    promote(state, newer)
    assert retried == [("sha256:" + newer[:32] * 2, "sha256:" + newer[-32:] * 2)]


def test_losing_the_conditional_claim_rechecks_the_new_winner(history, monkeypatch):
    older, newer = history
    state = MemoryPromotionState()
    replace = state.replace

    def lose_claim(generation, commit, owner):
        assert replace(generation, newer, None)
        return replace(generation, commit, owner)

    monkeypatch.setattr(state, "replace", lose_claim)
    monkeypatch.setattr(build_demo, "deploy_and_tag", lambda *args: pytest.fail("Superseded release"))
    promote(state, older)
    assert state.data["commit"] == newer


def test_late_shallow_checkout_recognizes_a_newer_selected_commit(history, tmp_path, monkeypatch):
    older, newer = history
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "--depth=1", tmp_path.as_uri(), str(checkout)], check=True)
    monkeypatch.chdir(checkout)
    subprocess.run(["git", "fetch", "-q", "--depth=1", "origin", older], check=True)
    subprocess.run(["git", "checkout", "-q", "FETCH_HEAD"], check=True)
    assert not build_demo.follows(newer, older)
