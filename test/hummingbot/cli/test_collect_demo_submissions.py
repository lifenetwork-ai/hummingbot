import json
from io import StringIO
from test.e2e.offline.quote_timing import summarize

import pytest

from deploy.cloudrun.collect_demo_submissions import collect


def page(index, *, more=False, gap=False):
    payload = dict(event='order_submission_stages', process_id=11, at_ns=index, from_sequence=index,
                   to_sequence=index, completed=[dict(operation='order.submit', completion_sequence=index)])
    items = [dict(message='Engine diagnostic ' + json.dumps(payload), revision='rev', owner_uuid='owner', owner_generation=4)] if index else []
    return dict(items=items, next_cursor='a' * 32 + f'-{index}', has_more=more, discontinuity=gap)


def test_collect_from_tail_drains_pages_and_checks_for_missing_spans():
    responses = iter([page(0), page(1, more=True), page(2)])
    cursors = []

    def fetch(cursor):
        cursors.append(cursor)
        return next(responses)

    out = StringIO()
    collect(fetch, out, seconds=0)
    assert cursors == ['tail', page(0)['next_cursor'], page(1)['next_cursor']]
    assert summarize(map(json.loads, out.getvalue().splitlines()))['submission_batches'] == 2


@pytest.mark.parametrize('pages', [[page(0), page(0)], [page(0), page(1, gap=True)],
                                   [page(0), page(1, more=True), page(3)]])
def test_collector_refuses_empty_or_discontinuous_measurements(pages):
    responses = iter(pages)
    with pytest.raises(SystemExit):
        collect(lambda _: next(responses), StringIO(), seconds=0)


@pytest.mark.parametrize('status', [503, 302])
def test_capture_cli_retries_same_cursor_and_never_follows_redirects(tmp_path, monkeypatch, status):
    import sys
    from types import SimpleNamespace

    from deploy.cloudrun import collect_demo_submissions as collector

    target = tmp_path / 'window.jsonl'
    monkeypatch.setenv('ADMIN_ID_TOKEN', 'fixture-credential')
    monkeypatch.setattr(sys, 'argv', ['collect', 'https://demo.invalid', str(target), '--seconds', '1'])
    clock = iter([0, 1, 2])
    monkeypatch.setattr(collector, 'time', SimpleNamespace(sleep=lambda _: None, monotonic=lambda: next(clock)))
    responses = iter([200, status, 200])
    seen = []

    def get(self, url, params, timeout, allow_redirects):
        assert url == 'https://demo.invalid/api/v1/admin/diagnostics/submissions'
        assert allow_redirects is False and timeout > 0
        seen.append(params['cursor'])
        return SimpleNamespace(status_code=next(responses), json=lambda: page(int(len(seen) > 1)))

    monkeypatch.setattr(collector.requests.Session, 'get', get)
    if status == 302:
        with pytest.raises(SystemExit, match='302'):
            collector.main()
        assert len(seen) == 2 and not target.exists()
        assert target.with_suffix('.jsonl.partial').exists()
    else:
        collector.main()
        assert seen == ['tail', page(0)['next_cursor'], page(0)['next_cursor']]
        assert target.stat().st_mode & 0o077 == 0
        assert 'fixture-credential' not in target.read_text()
        assert summarize([json.loads(target.read_text())])['submission_batches'] == 1
