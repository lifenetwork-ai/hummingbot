"""Restartable GET-only checkpoint proof; every incomplete segment stays fenced."""
import asyncio
import hashlib
import time
from copy import deepcopy

from hummingbot.connector.okx_order_status import fill_timestamp_ms
from hummingbot.core.checkpoint_recovery import checked_trades, checkpoint_history_route, position_scope
from hummingbot.core.recovery import RecoveryBlocked, fingerprint, gather_venue_proof_reads, retryable_venue_read
from hummingbot.core.recovery_venue import VenueProof, active_bindings, venue_id

PAGE_SIZE = 100
PAGE_BUDGET = 100
PROOF_WRITE_PAGES = 4
SEGMENT_SECONDS = 90  # The unchanged 120s job retains a finalization margin.
MAX_PROOF_FILLS = 250000
MAX_PROOF_AGE_MS = 30 * 60 * 1000
EMPTY_DIGEST = hashlib.sha256(b'checkpoint-proof-v1').hexdigest()


def public_progress(progress):
    return dict(verified=False, scope='verified_checkpoint', progress=dict(
        scan=min(progress['scan'] + 1, 2), scans_required=2,
        pages_checked=progress['pages'], fills_checked=progress['count'],
        expected_fills=progress['expected'], complete=False))


def validate_progress(progress, snapshot, *, names=None):
    """Reject corrupted private receipts rather than infer missing evidence."""
    expected = snapshot['checkpoint']['expected_fills']
    names = sorted(names or [r['connector'] for r in snapshot['bindings'] if r['state'] == 'active'])
    if (not isinstance(progress, dict) or progress.get('version') != 1
            or progress.get('fingerprint') != fingerprint(snapshot) or progress.get('expected') != expected
            or any(type(progress.get(k)) is not int for k in ('scan', 'seq', 'count', 'now_ms', 'pages', 'connector_index'))
            or progress['scan'] not in (0, 1, 2) or progress['seq'] < 0
            or not 0 <= progress['count'] <= expected
            or not 0 <= progress['pages'] <= 2 * (MAX_PROOF_FILLS // PAGE_SIZE + len(names))
            or not 0 <= progress['connector_index'] <= len(names) or progress.get('verified') is not False
            or not isinstance(progress.get('heads'), dict) or not set(progress['heads']) <= set(names)
            or not isinstance(progress.get('venue_heads'), dict) or set(progress['venue_heads']) != set(names)):
        raise RecoveryBlocked('recovery_state_changed')
    try:
        if len(progress['digest']) != 64 or len(bytes.fromhex(progress['digest'])) != 32:
            raise ValueError()
        for value in (*progress['heads'].values(), *progress['venue_heads'].values(), progress.get('cursor')):
            if value is not None:
                venue_id({'billId': value}, 'billId')
    except (KeyError, TypeError, ValueError):
        raise RecoveryBlocked('recovery_state_changed')
    if snapshot.get('pending_fill_transfers'):
        from hummingbot.core.recovery_pending_fills import fill_ids

        times = progress.get('pending_fill_times_ms')
        expected_ids = {str(identity) for identity in fill_ids(snapshot)}
        if (not isinstance(times, dict) or not times.keys() <= expected_ids
                or any(type(t) is not int or not 0 < t <= progress['now_ms'] for t in times.values())
                or progress['scan'] and times.keys() != expected_ids):
            raise RecoveryBlocked('recovery_pending_fills_unproven')
    if progress['scan'] >= 1:
        first = progress.get('first')
        if (not isinstance(first, dict) or first.get('count') != expected
                or not isinstance(first.get('heads'), dict) or set(first['heads']) != set(names)
                or not isinstance(first.get('digest'), str) or len(first['digest']) != 64):
            raise RecoveryBlocked('recovery_state_changed')
    clock = int(snapshot['state']['database_now'].timestamp() * 1000)
    if not 0 <= clock - progress['now_ms'] <= MAX_PROOF_AGE_MS:
        raise RecoveryBlocked('recovery_proof_expired')


async def verify_segment(snapshot, readers, lookup, progress, save, *, page_budget=PAGE_BUDGET, write_pages=1):
    """Return complete proof or None; save atomically persists progress + IDs.

    A lost/cancelled worker resumes from the last durable page. Callers must
    bind saved progress to the current owner/control/actor and private receipt.
    """
    if (type(page_budget) is not int or not 1 <= page_budget <= PAGE_BUDGET
            or type(write_pages) is not int or not 1 <= write_pages <= PROOF_WRITE_PAGES):
        raise ValueError('Invalid recovery page budget')
    checkpoint, scope = snapshot['checkpoint'], fingerprint(snapshot)
    clock = int(snapshot['state']['database_now'].timestamp() * 1000)
    expected = checkpoint['expected_fills']
    if type(expected) is not int or not 0 <= expected <= MAX_PROOF_FILLS:
        raise RecoveryBlocked('recovery_scope_limit')
    if progress is not None:
        validate_progress(progress, snapshot)
    end = progress['now_ms'] if progress else clock
    anchor = checkpoint['anchor']
    since = anchor['verified_at_ms']
    if not 0 <= end - since < 89 * 86400000:
        raise RecoveryBlocked('recovery_history_window_exceeded')
    route = checkpoint_history_route(anchor, end)
    # At most MAX_PENDING_FILLS clocks, independent of the history size.
    pending_keys = {('okx', item['exchange_order_id'], fill['trade_id']): str(fill['journal_id'])
                    for item in snapshot.get('pending_fill_transfers', ()) for fill in item['fills']}
    active = active_bindings(snapshot, readers)
    names, positions = sorted(active), position_scope(snapshot)

    venue = VenueProof(readers, active, route=route, since=since, end=end, max_pages=100,
                       anchors=anchor.get('venue_heads'))
    started = time.monotonic()
    await venue.verify_accounts()
    # A completed receipt has no pages left to protect. The final boundary
    # below still reads open orders, exposure and both kinds of fill heads.
    if progress is None or progress['scan'] < 2:
        _, current_heads = await gather_venue_proof_reads(venue.open_orders(), venue.heads())
        if progress is None:
            after = dict(version=1, fingerprint=scope, now_ms=end, scan=0, connector_index=0, cursor=None,
                         digest=EMPTY_DIGEST, heads={}, venue_heads=current_heads, count=0, expected=expected,
                         pages=0, seq=0, verified=False, first=None)
            if pending_keys:
                after['pending_fill_times_ms'] = {}
            await save(None, after, [])
            progress = after
        elif current_heads != progress['venue_heads']:
            raise RecoveryBlocked('recovery_exchange_changed')
    committed, pending = progress, []

    async def flush_progress():
        nonlocal committed
        if progress['pages'] != committed['pages']:
            progress['seq'] = committed['seq'] + 1
            await save(committed, progress, pending)
            committed = progress
            pending.clear()

    budget = 0
    prefetched = None
    try:
        while progress['scan'] < 2:
            # A worker may stop after the final page commits but before the pass
            # transition commits. Resume that boundary before indexing a reader.
            if progress['connector_index'] == len(names):
                await flush_progress()
                if progress['count'] != expected:
                    raise RecoveryBlocked('recovery_fill_coverage_incomplete')
                await venue.verify_boundary(positions, progress['heads'], raw_heads=progress['venue_heads'],
                                            blocker='recovery_open_orders_present')
                summary = dict(digest=progress['digest'], heads=progress['heads'], count=progress['count'])
                if progress['scan'] == 1 and summary != progress['first']:
                    raise RecoveryBlocked('recovery_exchange_changed')
                after = deepcopy(progress)
                after.update(scan=progress['scan'] + 1, connector_index=0, cursor=None, seq=progress['seq'] + 1)
                if progress['scan'] == 0:
                    after.update(first=summary, digest=EMPTY_DIGEST, heads={}, count=0)
                await save(progress, after, [])
                committed = progress = after
                continue
            if budget >= page_budget or time.monotonic() - started >= SEGMENT_SECONDS:
                await flush_progress()
                if await venue.heads() != progress['venue_heads']:
                    raise RecoveryBlocked('recovery_exchange_changed')
                return None
            name = names[progress['connector_index']]
            target = (anchor.get('venue_heads') or {}).get(name)
            params = dict(instType='SPOT' if name == 'okx' else 'SWAP', limit=str(PAGE_SIZE), end=str(end))
            if target is None:
                params['begin'] = str(since)
            if progress['cursor'] is not None:
                params['after'] = progress['cursor']
            try:
                page = await (venue.get(name, route, params) if prefetched is None else prefetched)
            except Exception as error:
                # Only the previous pages passed ledger verification. Persist
                # their cursor under the same fence, then propagate the GET
                # failure so normal backoff and boundary checks still apply.
                if retryable_venue_read(error):
                    await flush_progress()
                raise
            prefetched = None
            if len(page) > PAGE_SIZE:
                raise RecoveryBlocked('recovery_exchange_scope_incomplete')
            after = deepcopy(progress)
            if progress['cursor'] is None:
                in_window = page and (target is not None or int(page[0]['ts']) >= since)
                after['heads'][name] = venue_id(page[0], 'billId') if in_window else None
            selected, found = [], False
            for raw in page:
                bill = venue_id(raw, 'billId')
                if target is not None and bill == target or target is None and int(raw['ts']) < since:
                    found = True
                    break
                if int(raw['ts']) > end:
                    raise RecoveryBlocked('recovery_exchange_changed')
                selected.append(((name, venue_id(raw, 'ordId'), venue_id(raw, 'tradeId')), raw))
            keys = [key for key, _ in selected]
            if len(set(keys)) != len(keys):
                raise RecoveryBlocked('recovery_unrecorded_or_duplicate_venue_fill')
            finished = found or len(page) < PAGE_SIZE
            if finished:
                if target is not None and not found:
                    raise RecoveryBlocked('recovery_exchange_scope_incomplete')
                after['connector_index'] += 1
                after['cursor'] = None
            else:
                after['cursor'] = venue_id(page[-1], 'billId')
                if after['cursor'] == progress['cursor']:
                    raise RecoveryBlocked('recovery_exchange_scope_incomplete')
                # Receive at most one page ahead. The current page still has to
                # verify and commit before we can use the prefetched evidence.
                if budget + 1 < page_budget and time.monotonic() - started < SEGMENT_SECONDS:
                    prefetched = asyncio.create_task(venue.get(name, route, {**params, 'after': after['cursor']}))
            local = await lookup(keys, anchor['journal_watermark']) if keys else []
            entries = []
            for key, bill, encoded in checked_trades(readers[name], name, selected, local):
                after['digest'] = hashlib.sha256(bytes.fromhex(after['digest']) + encoded).hexdigest()
                entries.append((*key, bill))
            if pending_keys and name == 'okx':
                clocks = after['pending_fill_times_ms']
                for key, raw in selected:
                    if (identity := pending_keys.get(key)) is None:
                        continue
                    stamp = fill_timestamp_ms(raw, 'ts')
                    if not 0 < stamp <= end:
                        raise RecoveryBlocked('recovery_exchange_changed')
                    if after['scan'] == 0:
                        clocks[identity] = stamp
                    elif clocks.get(identity) != stamp:
                        raise RecoveryBlocked('recovery_exchange_changed')
            after['count'] += len(entries)
            after['pages'] += 1
            if after['count'] > expected or after['pages'] > 2 * (MAX_PROOF_FILLS // PAGE_SIZE + len(names)):
                raise RecoveryBlocked('recovery_scope_limit')
            pending.extend(entries)
            progress, budget = after, budget + 1
            if progress['pages'] - committed['pages'] == write_pages:
                await flush_progress()
    finally:
        if prefetched is not None:
            prefetched.cancel()
            await asyncio.gather(prefetched, return_exceptions=True)
    if dict(digest=progress['digest'], heads=progress['heads'], count=progress['count']) != progress['first']:
        raise RecoveryBlocked('recovery_exchange_changed')
    await venue.verify_boundary(positions, progress['heads'], raw_heads=progress['venue_heads'],
                                blocker='recovery_open_orders_present')
    return dict(verified=True, segmented=True, proof_digest=progress['digest'],
                scope='verified_checkpoint', fills_checked=expected, orders_checked=0,
                position_legs_checked=len(positions), pending_orders=0, venue_heads=progress['heads'],
                baseline_journal_watermark=anchor['journal_watermark'], venue_history_days=3 if route.endswith('/fills') else 89)
