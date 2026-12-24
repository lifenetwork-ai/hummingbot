"""Capture new Demo submission timings as private JSONL for the offline timing reader."""
import argparse
import json
import os
import time
from pathlib import Path
from test.e2e.offline.quote_timing import valid_submission_batch
from urllib.parse import urlsplit

import requests


def collect(fetch, output, seconds):
    # Start at the current high-water mark. Do not count earlier ring contents.
    cursor = fetch('tail')['next_cursor']
    deadline = time.monotonic() + seconds
    expected = scope = None
    count = 0
    while True:
        time.sleep(max(0, min(5, deadline - time.monotonic())))
        for _ in range(32):
            page = fetch(cursor)
            if page['discontinuity']:
                raise SystemExit('Incomplete capture. Engine changed, a batch was lost or the reader fell behind.')
            for record in page['items']:
                batch = json.loads(record['message'].removeprefix('Engine diagnostic '))
                current = (record['revision'], record['owner_uuid'], record['owner_generation'], batch['process_id'])
                if (batch['event'] != 'order_submission_stages' or batch.get('dropped_since_previous')
                        or not valid_submission_batch(batch)
                        or (scope is not None and (scope != current or batch['from_sequence'] != expected))):
                    raise SystemExit('Incomplete capture. Owner changed or completion sequence is invalid.')
                scope, expected = current, batch['to_sequence'] + 1
                output.write(json.dumps(record, separators=(',', ':')) + '\n')
                count += 1
            output.flush()
            cursor = page['next_cursor']
            if not page['has_more']:
                break
        else:
            raise SystemExit('Incomplete capture. Could not drain the buffer.')
        if time.monotonic() >= deadline:
            break
    if not count:
        raise SystemExit('No new batches. Check Demo diagnostics and order activity.')
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin', help='HTTPS origin of the trusted Demo service')
    parser.add_argument('output', type=Path)
    parser.add_argument('--seconds', type=int, default=1800)
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.query or url.fragment
            or url.path not in ('', '/') or not 1 <= args.seconds <= 3600):
        parser.error('Supply an HTTPS origin and a duration of 1 to 3600 seconds.')
    endpoint = args.origin.rstrip('/') + '/api/v1/admin/diagnostics/submissions'
    with requests.Session() as client:
        client.trust_env = False
        if token := os.environ.get('ADMIN_ID_TOKEN'):
            client.headers['Authorization'] = f'Bearer {token}'
        elif os.environ.get('ADMIN_API_USERNAME') and os.environ.get('ADMIN_API_PASSWORD'):
            client.auth = (os.environ['ADMIN_API_USERNAME'], os.environ['ADMIN_API_PASSWORD'])
        else:
            parser.error('Provide ADMIN_ID_TOKEN or ADMIN_API_USERNAME and ADMIN_API_PASSWORD.')

        def fetch(cursor):
            for attempt in range(3):
                try:
                    response = client.get(endpoint, params={'cursor': cursor}, timeout=5, allow_redirects=False)
                    if response.status_code == 200:
                        return response.json()
                    if response.status_code not in (502, 503, 504):
                        raise SystemExit(f'Demo diagnostics HTTP {response.status_code}.')
                except (requests.Timeout, requests.ConnectionError):
                    pass
                time.sleep(attempt + 1)
            raise SystemExit('Demo diagnostics unavailable. Capture incomplete.')

        # Never overwrite a previous window or publish a partial capture as complete.
        partial = args.output.with_suffix(args.output.suffix + '.partial')
        if args.output.exists():
            parser.error('Output already exists.')
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
            count = collect(fetch, output, args.seconds)
        partial.rename(args.output)
        print(f'Captured {count} batches. Check window boundaries and match order and fill history before comparing.')


if __name__ == '__main__':
    main()
