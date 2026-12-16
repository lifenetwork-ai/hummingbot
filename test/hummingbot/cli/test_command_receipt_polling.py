from collections import deque
from subprocess import TimeoutExpired

import pytest

from scripts import test_e2e_offline


class CommandHarness:
    mm_command = test_e2e_offline.Harness.mm_command

    def __init__(self, reads, writes=None):
        self.reads = deque(reads)
        self.writes = deque(writes) if writes is not None else None
        self.posts = []
        self.gets = 0
        self.metrics = {}

    def state(self):
        return dict(control_version=0, mm_session=dict(id='original-session'))

    def admin(self, port, path, data=None, key=None):
        if data is not None:
            self.posts.append((path, data, key))
            result = (202, dict(id='accepted-command')) if self.writes is None else self.writes.popleft()
            if isinstance(result, TimeoutExpired):
                raise result
            return result
        if path == '/status':
            return 200, dict(phase='running', error=None)
        self.gets += 1
        return self.reads.popleft()


def bounded_poll(check, *, timeout, description):
    assert timeout == 60
    for _ in range(3):
        if check():
            return True
    raise AssertionError('original completion deadline exhausted')


def test_receipt_transport_miss_is_polled_without_new_mutation_or_deadline(monkeypatch):
    monkeypatch.setattr(test_e2e_offline, 'poll', bounded_poll)
    harness = CommandHarness([(None, None), (200, dict(status='applying')),
                              (200, dict(status='succeeded'))])
    receipt = harness.mm_command(8080, 'start', market_mode='spot')
    assert receipt['id'] == 'accepted-command' and harness.gets == 3
    assert len(harness.posts) == 2 and harness.posts[0] == harness.posts[1]
    assert harness.metrics['command_receipt_transport_retries'] == 1


def test_receipt_transport_misses_cannot_extend_original_completion_deadline(monkeypatch):
    monkeypatch.setattr(test_e2e_offline, 'poll', bounded_poll)
    harness = CommandHarness([(None, None)] * 3)
    with pytest.raises(AssertionError, match='original completion deadline exhausted'):
        harness.mm_command(8080, 'start', market_mode='spot')
    assert len(harness.posts) == 2 and harness.gets == 3


def test_receipt_definitive_http_failure_is_not_hidden_by_polling(monkeypatch):
    monkeypatch.setattr(test_e2e_offline, 'poll', bounded_poll)
    harness = CommandHarness([(503, dict(error='unavailable'))])
    with pytest.raises(AssertionError, match='receipt unavailable HTTP 503'):
        harness.mm_command(8080, 'start', market_mode='spot')
    assert harness.gets == 1 and len(harness.posts) == 2


@pytest.mark.parametrize('unavailable_at', [0, 1])
@pytest.mark.parametrize('lost', [(None, None), TimeoutExpired('docker exec', 10)])
def test_switch_lost_reply_replays_original_request(monkeypatch, unavailable_at, lost):
    monkeypatch.setattr(test_e2e_offline, 'poll', bounded_poll)
    monkeypatch.setattr(test_e2e_offline.time, 'sleep', lambda _: None)
    writes = [(202, dict(id='switch-receipt'))] * 2
    writes.insert(unavailable_at, lost)
    harness = CommandHarness([(200, dict(status='succeeded'))], writes)

    receipt = harness.mm_command(8080, 'switch', market_mode='spot', profile_id='sideways')

    assert receipt['id'] == 'switch-receipt' and harness.gets == 1
    assert len(harness.posts) == 3 and harness.posts[0] == harness.posts[1] == harness.posts[2]
    path, payload, key = harness.posts[0]
    assert path == '/commands' and key
    assert payload == dict(action='switch', expected_version=0, session_id='original-session',
                           market_mode='spot', profile_id='sideways')
    assert harness.metrics['command_submission_retries'] == 1


def test_transport_loss_and_same_request_share_one_bounded_retry_budget(monkeypatch):
    delays = []
    monkeypatch.setattr(test_e2e_offline.time, 'sleep', delays.append)
    harness = CommandHarness([], [(None, None), (503, dict(retry='same_request')), (None, None)])
    with pytest.raises(AssertionError, match='MM switch.*3 attempts'):
        harness.mm_command(8080, 'switch', market_mode='spot')
    assert delays == [0.1, 0.2] and harness.gets == 0
    assert len(harness.posts) == 3 and harness.posts[0] == harness.posts[1] == harness.posts[2]


@pytest.mark.parametrize('unavailable_at', [0, 1])
def test_stop_post_retries_unknown_outcome_with_original_identity(monkeypatch, unavailable_at):
    monkeypatch.setattr(test_e2e_offline, 'poll', bounded_poll)
    monkeypatch.setattr(test_e2e_offline.time, 'sleep', lambda _: None)
    writes = [(202, dict(id='stop-receipt'))] * 2
    writes.insert(unavailable_at, (503, dict(code='unavailable', retry='same_request', request_id='unknown-stop')))
    harness = CommandHarness([(200, dict(status='succeeded'))], writes=writes)

    receipt = harness.mm_command(8080, 'stop')

    assert receipt['id'] == 'stop-receipt' and harness.gets == 1
    assert len(harness.posts) == 3 and harness.posts[0] == harness.posts[1] == harness.posts[2]
    path, payload, key = harness.posts[0]
    assert path == '/commands' and key
    assert payload == dict(action='stop', expected_version=0, session_id='original-session')
    assert harness.metrics['command_submission_retries'] == 1


def test_stop_post_retries_are_bounded(monkeypatch):
    monkeypatch.setattr(test_e2e_offline.time, 'sleep', lambda _: None)
    unavailable = 503, dict(code='unavailable', retry='same_request', request_id='unknown-stop')
    harness = CommandHarness([], writes=[unavailable] * 3)

    with pytest.raises(AssertionError, match='unknown-stop'):
        harness.mm_command(8080, 'stop')

    assert len(harness.posts) == 3 and harness.posts[0] == harness.posts[1] == harness.posts[2]
    assert harness.gets == 0


@pytest.mark.parametrize('status, retry', [(409, 'refresh_state'), (503, 'wait')])
def test_stop_post_other_failures_remain_immediate(status, retry):
    harness = CommandHarness([], writes=[(status, dict(retry=retry, request_id='rejected-stop'))])

    with pytest.raises(AssertionError, match='rejected-stop'):
        harness.mm_command(8080, 'stop')

    assert len(harness.posts) == 1 and harness.gets == 0


def test_stop_post_requires_the_same_receipt_after_retry(monkeypatch):
    monkeypatch.setattr(test_e2e_offline.time, 'sleep', lambda _: None)
    harness = CommandHarness([], writes=[(202, dict(id='first-receipt')),
                                         (503, dict(retry='same_request')),
                                         (202, dict(id='different-receipt'))])

    with pytest.raises(AssertionError, match='replay returned a different receipt'):
        harness.mm_command(8080, 'stop')

    assert harness.gets == 0
