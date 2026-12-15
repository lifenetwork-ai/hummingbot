"""Run PostgreSQL tests against a disposable, loopback-only Docker PostgreSQL 14.

Never reads local .env or a production DSN. No compose dependency or persistent volume.
"""
import argparse
import os
import secrets
import signal
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

SHARD_TIMEOUT_SECONDS = 30 * 60


def published_port(name):
    deadline = time.monotonic() + 30
    while True:
        mapping = subprocess.check_output(['docker', 'port', name, '5432/tcp'], text=True, timeout=5).strip()
        if mapping:
            host, _, port = mapping.rpartition(':')
            if host != '127.0.0.1' or not port.isdecimal() or not 1 <= int(port) <= 65535:
                raise RuntimeError('Disposable PostgreSQL requires one published loopback port')
            return port
        if time.monotonic() >= deadline:
            raise RuntimeError('Disposable PostgreSQL port publication failed')
        time.sleep(.1)


def _run_pytest(command, *, cwd, env, timeout):
    if os.name != 'posix':
        return subprocess.run(command, cwd=cwd, env=env, timeout=timeout).returncode

    # The watchdog can exit pytest without running any fixture teardown.
    # Keep services spawned by this run in a group separate from the caller.
    with subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True) as process:
        try:
            return process.wait(timeout=timeout)
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)


def main() -> int:
    result = 1
    name = "hbot-test-" + uuid.uuid4().hex[:12]
    password = secrets.token_hex(16)
    database = "hbot_test_port"
    root = Path(__file__).resolve().parents[1]
    try:
        subprocess.run(["docker", "run", "-d", "--name", name, "-e", f"POSTGRES_PASSWORD={password}",
                        "-e", f"POSTGRES_DB={database}", "-p", "127.0.0.1::5432", "postgres:14-alpine"],
                       check=True, capture_output=True, text=True, timeout=60)
        port = published_port(name)
        deadline = time.monotonic() + 30
        while True:
            ready = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-d", database],
                                   capture_output=True, timeout=5)
            if ready.returncode == 0:
                break
            if time.monotonic() > deadline:
                raise RuntimeError("Disposable PostgreSQL failed readiness.")
            time.sleep(0.1)
        env = {**os.environ, "HBOT_TEST_POSTGRES_URL": f"postgresql+psycopg2://postgres:{password}@127.0.0.1:{port}/{database}"}
        # Production/connector secrets have no role in this isolated job.
        for key in list(env):
            if key in ("DATABASE_URL", "K_SERVICE", "ENV_FILE", "HBOT_ENV_FILE", "STORAGE_BACKEND") or key.startswith("HBOT_OKX"):
                env.pop(key)
        # An explicit path loads the suite conftest before pytest parses --postgres-shard.
        # Adding the whole suite alongside a selected file would collect both.
        suite = Path("test/integration/postgres")
        args = sys.argv[1:]
        selected = any(
            not arg.startswith("-") and (not i or args[i - 1] not in ("--ignore", "--ignore-glob", "--deselect", "-k"))
            and (root / arg.split("::", 1)[0]).is_relative_to(root / suite)
            for i, arg in enumerate(args)
        )
        if not selected:
            args = [str(suite), *args]
        parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        parser.add_argument('--postgres-shard')
        shard = parser.parse_known_args(args)[0].postgres_shard
        options = ['-q']
        if shard:
            # pytest's fault handler cancels the process-wide timer on a
            # failed assertion, even when teardown has not started yet.
            options = ['-v', '-p', 'no:faulthandler', '-p', 'test.integration.postgres.shard_watchdog']
            env['PYTHONFAULTHANDLER'] = '1'
            env['PYTHONUNBUFFERED'] = '1'
        try:
            # Also bound collection, reporting and interpreter shutdown, where
            # pytest's per-test timers aren't armed. Keep Docker cleanup outside.
            result = _run_pytest([sys.executable, '-m', 'pytest', *options, *args], cwd=root, env=env,
                                 timeout=SHARD_TIMEOUT_SECONDS if shard else None)
        except subprocess.TimeoutExpired as error:
            print(f'PostgreSQL shard {shard} exceeded {error.timeout}s. Check the last pytest node ID.', file=sys.stderr)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        print("PostgreSQL test infrastructure failed; tests were not skipped.", file=sys.stderr)
    finally:
        try:
            removed = subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            removed = False
        if not removed:
            print(f"Failed to remove disposable PostgreSQL container {name}.", file=sys.stderr)
            result = result or 1
    return result


def _terminate(signum, frame):
    # Unwind both the pytest process group and Docker on CI cancellation.
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _terminate)
    sys.exit(main())
