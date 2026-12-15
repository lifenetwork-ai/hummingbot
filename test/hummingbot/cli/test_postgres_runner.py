import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import test_postgres as runner


def test_postgres_runner_waits_for_published_loopback_port_before_constructing_dsn(monkeypatch):
    mappings = iter(['', '127.0.0.1:54321\n'])
    calls = []
    monkeypatch.setattr(runner.os, 'environ', {'DATABASE_URL': 'do-not-use', 'K_SERVICE': 'cloud', 'HBOT_OKX_API_KEY': 'dummy'})
    monkeypatch.setattr(runner.subprocess, 'check_output', lambda *args, **kwargs: next(mappings))
    monkeypatch.setattr(runner.time, 'sleep', lambda _: None)

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner.main() == 0
    invocation = next(kwargs for command, kwargs in calls if '-m' in command and 'pytest' in command)
    assert invocation['env'] == {'HBOT_TEST_POSTGRES_URL': invocation['env']['HBOT_TEST_POSTGRES_URL']}
    assert '@127.0.0.1:54321/hbot_test_port' in invocation['env']['HBOT_TEST_POSTGRES_URL']
    assert calls[-1][0][:4] == ['docker', 'rm', '-f', '-v']


def test_postgres_runner_port_startup_timeout_fails_without_running_or_skipping_tests(monkeypatch):
    calls = []
    stamps = iter([0, 31])
    monkeypatch.setattr(runner.subprocess, 'check_output', lambda *args, **kwargs: '')
    monkeypatch.setattr(runner.time, 'monotonic', lambda: next(stamps))
    monkeypatch.setattr(runner.time, 'sleep', lambda _: None)
    monkeypatch.setattr(runner.subprocess, 'run', lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=0))
    assert runner.main() == 1
    assert not any('-m' in command and 'pytest' in command for command in calls)
    assert calls[-1][:4] == ['docker', 'rm', '-f', '-v']


@pytest.mark.parametrize('mapping', ['0.0.0.0:5432', '127.0.0.1:0', '127.0.0.1:invalid', '127.0.0.1:5432\n127.0.0.1:5433'])
def test_postgres_runner_refuses_unexpected_or_non_loopback_mapping(monkeypatch, mapping):
    monkeypatch.setattr(runner.subprocess, 'check_output', lambda *args, **kwargs: mapping)
    with pytest.raises(RuntimeError, match='published loopback port'):
        runner.published_port('disposable-test')


@pytest.mark.parametrize('args,default_scope', [
    (['--postgres-shard', '2/4', '--durations=20'], True),
    (['-k', 'recovery'], True),
    (['--ignore', 'test/integration/postgres/test_service.py'], True),
    (['test/integration/postgres/test_service.py'], False),
    (['-q', './test/integration/postgres/test_service.py::test_something'], False),
])
def test_postgres_runner_does_not_expand_explicit_targets(monkeypatch, args, default_scope):
    calls = []
    monkeypatch.setattr(runner.sys, 'argv', ['scripts/test_postgres.py', *args])
    monkeypatch.setattr(runner, 'published_port', lambda _: '54321')
    monkeypatch.setattr(runner.subprocess, 'run', lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    assert runner.main() == 0
    command = next(cmd for cmd in calls if 'pytest' in cmd)
    targets = (['test/integration/postgres'] if default_scope else []) + args
    assert command[-len(targets):] == targets
    assert command.count('test/integration/postgres') == int(default_scope)


@pytest.mark.parametrize('hang_after_failure', [False, True])
def test_shard_watchdog_names_blocked_test_dumps_stack_and_removes_database(monkeypatch, tmp_path, hang_after_failure):
    # Run real pytest on a tiny suite, without Docker or production credentials.
    suite = tmp_path / 'test/integration/postgres'
    suite.mkdir(parents=True)
    (suite / 'conftest.py').write_text(
        "from test.integration.postgres import shard_watchdog\n"
        "shard_watchdog.WATCHDOG_SECONDS = 0.5\n"
        "def pytest_addoption(parser): parser.addoption('--postgres-shard')\n")
    if hang_after_failure:
        body = ("import pytest\n@pytest.fixture\ndef blocked_cleanup():\n    yield\n    time.sleep(2)\n"
                "def test_stalled_writer(blocked_cleanup): assert False\n")
    else:
        body = "def test_stalled_writer(): time.sleep(2)\n"
    (suite / 'test_stall.py').write_text("import time\n" + body + "def test_must_not_run(): pass\n")
    monkeypatch.setattr(runner.sys, 'argv', ['test_postgres.py', '--postgres-shard', '1/4', '-p', 'pytest_timeout'])
    monkeypatch.setattr(runner, 'published_port', lambda _: '54321')
    run = subprocess.run
    calls = []

    def fake_docker(command, **kwargs):
        calls.append(command)
        if 'pytest' not in command:
            return SimpleNamespace(returncode=0)
        env = dict(kwargs['env'], PYTHONPATH=str(Path(runner.__file__).resolve().parents[1]),
                   PYTEST_ADDOPTS='', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        result = run(command, cwd=tmp_path, timeout=12, capture_output=True, text=True, env=env)
        assert result.returncode != 0
        assert 'test_stall.py::test_stalled_writer' in result.stdout
        assert '::test_must_not_run' not in result.stdout
        assert ('in blocked_cleanup' if hang_after_failure else 'in test_stalled_writer') in result.stderr
        assert 240 < kwargs['timeout'] < 35 * 60
        return result

    monkeypatch.setattr(runner.subprocess, 'run', fake_docker)
    assert runner.main() != 0
    assert calls[-1][:4] == ['docker', 'rm', '-f', '-v']


def test_shard_deadline_fails_and_cleans_up_after_collection_stall(monkeypatch, capsys):
    monkeypatch.setattr(runner.sys, 'argv', ['test_postgres.py', '--postgres-shard=2/4'])
    monkeypatch.setattr(runner, 'published_port', lambda _: '54321')
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if 'pytest' in command:
            raise subprocess.TimeoutExpired(command, kwargs.get('timeout', 0))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner.main() != 0
    assert 'shard 2/4' in capsys.readouterr().err
    assert calls[-1][:4] == ['docker', 'rm', '-f', '-v']
