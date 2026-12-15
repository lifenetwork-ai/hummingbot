import os
import subprocess
import time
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
    monkeypatch.setattr(runner, '_run_pytest', lambda cmd, **kw: run(cmd, **kw).returncode)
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
    monkeypatch.setattr(runner, '_run_pytest', lambda cmd, **kw: calls.append(cmd) or 0)
    assert runner.main() == 0
    command = next(cmd for cmd in calls if 'pytest' in cmd)
    targets = (['test/integration/postgres'] if default_scope else []) + args
    assert command[-len(targets):] == targets
    assert command.count('test/integration/postgres') == int(default_scope)


@pytest.mark.parametrize('pytest_status', [0, 7])
@pytest.mark.parametrize('failure', ['nonzero', 'timeout', 'oserror'])
def test_container_cleanup_failure_is_reported_without_masking_pytest(monkeypatch, capsys, failure, pytest_status):
    monkeypatch.setattr(runner.sys, 'argv', ['test_postgres.py'])
    monkeypatch.setattr(runner, 'published_port', lambda _: '54321')

    def run(command, **kwargs):
        if command[:2] == ['docker', 'rm']:
            if failure == 'timeout':
                raise subprocess.TimeoutExpired(command, 30)
            if failure == 'oserror':
                raise OSError('private detail')
            return SimpleNamespace(returncode=1, stderr=b'private detail')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, 'run', run)
    monkeypatch.setattr(runner, '_run_pytest', lambda *a, **kw: pytest_status)
    assert runner.main() == (pytest_status or 1)
    err = capsys.readouterr().err
    assert 'remove' in err and 'hbot-test-' in err
    assert 'private detail' not in err


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process groups')
@pytest.mark.parametrize('stall', ['test', 'teardown', 'collection'])
def test_shard_deadlines_stop_descendants_and_remove_database(monkeypatch, tmp_path, capfd, stall):
    import fcntl

    # Hold a file lock in a real service child that outlives a hard pytest exit.
    suite = tmp_path / 'test/integration/postgres'
    suite.mkdir(parents=True)
    (suite / 'conftest.py').write_text(
        "import fcntl, subprocess, sys, time\n"
        "from test.integration.postgres import shard_watchdog\n"
        "shard_watchdog.WATCHDOG_SECONDS = 0.5\n"
        "def pytest_addoption(parser): parser.addoption('--postgres-shard')\n"
        "def pytest_sessionstart(session):\n"
        "    with open('held', 'w') as lock:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], pass_fds=(lock.fileno(),))\n")
    if stall == 'teardown':
        body = ("import pytest\n@pytest.fixture\ndef blocked_cleanup():\n    yield\n    time.sleep(2)\n"
                "def test_stalled_writer(blocked_cleanup): assert False\n")
    elif stall == 'test':
        body = "def test_stalled_writer(): time.sleep(2)\n"
    else:
        body = "time.sleep(5)\n"
    (suite / 'test_stall.py').write_text("import time\n" + body + "def test_must_not_run(): pass\n")
    monkeypatch.setattr(runner.sys, 'argv', ['test_postgres.py', '--postgres-shard=2/4', '-p', 'pytest_timeout'])
    monkeypatch.setattr(runner, 'published_port', lambda _: '54321')
    monkeypatch.setenv('PYTHONPATH', str(Path(runner.__file__).resolve().parents[1]))
    monkeypatch.setenv('PYTEST_ADDOPTS', '')
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')
    monkeypatch.setattr(runner, '__file__', str(tmp_path / 'scripts/test_postgres.py'))
    assert 240 < runner.SHARD_TIMEOUT_SECONDS < 35 * 60
    monkeypatch.setattr(runner, 'SHARD_TIMEOUT_SECONDS', 2 if stall == 'collection' else 12)
    calls = []

    def fake_docker(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, 'run', fake_docker)
    assert runner.main() != 0
    assert calls[-1][:4] == ['docker', 'rm', '-f', '-v']
    out, err = capfd.readouterr()
    if stall == 'collection':
        assert 'shard 2/4' in err
    else:
        assert 'test_stall.py::test_stalled_writer' in out
        assert '::test_must_not_run' not in out
        assert ('in blocked_cleanup' if stall == 'teardown' else 'in test_stalled_writer') in err
    with (tmp_path / 'held').open() as lock:
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    pytest.fail('Service child still holds the lock after pytest exited')
                time.sleep(.01)
