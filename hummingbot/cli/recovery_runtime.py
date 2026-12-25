"""Stopped-engine recovery coordinator with independent GET-only readers."""
import asyncio
import functools
from concurrent.futures import Future
from contextlib import nullcontext

from aiohttp import ClientError, ClientPayloadError, ClientResponseError
from sqlalchemy.exc import SQLAlchemyError, TimeoutError as PoolTimeout

from hummingbot.cli.admin_database import (
    AdminDatabaseExecutor,
    DatabaseBusy,
    lost_database_reply,
    retryable_database_error,
    transient_database_connect_error,
)
from hummingbot.cli.recovery_owner import RecoveryOwner, RecoveryOwnerTimeout
from hummingbot.connector.credential_adapters import (
    OKX_CREDENTIAL_REJECTION_CODES,
    CredentialAdapterError,
    exchange_dependency_error,
)
from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_PATH
from hummingbot.core import drawdown_rearm
from hummingbot.core.admin_identity import AccessDenied
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.bot_ownership import OwnershipLost
from hummingbot.core.recovery import RECOVERY_TIMEOUT_SECONDS, RecoveryBlocked, recovery_blockers, replay_positions
from hummingbot.core.recovery_exchange import verify_exchange
from hummingbot.core.recovery_pending_fills import fill_ids, pending_fill_bootstrap_status, verify_pending_fills
from hummingbot.core.recovery_terminal import verify_terminal_orders
from hummingbot.core.segmented_recovery import MAX_PROOF_AGE_MS, PROOF_WRITE_PAGES, verify_segment
from hummingbot.core.utils.read_retry import http_status, retry_after, retryable_http_error, transient_read
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.checkpoint_recovery import CHECKPOINT_READ_SECONDS
from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout
from hummingbot.model.recovery_store import RecoveryFinalReadFailed, RecoveryStore

CHECKPOINT_FINALIZATION_SECONDS = CHECKPOINT_READ_SECONDS + 15


def _retryable_recovery_storage_error(error):
    return isinstance(error, RecoveryOwnerTimeout) or retryable_database_error(error)


class RecoveryReader:
    PATHS = frozenset({'/api/v5/account/config', '/api/v5/public/instruments', '/api/v5/trade/order',
                       '/api/v5/trade/orders-history', '/api/v5/trade/orders-history-archive',
                       '/api/v5/trade/orders-pending', '/api/v5/trade/fills',
                       '/api/v5/trade/fills-history', '/api/v5/account/positions', drawdown_rearm.BOOK_PATH})
    # The venue budgets these reads separately, per user ID. Leave spare
    # capacity and share the same counters between Spot and Perpetual.
    FILL_LIMITS = (RateLimit('/api/v5/trade/fills', 40, 2), RateLimit('/api/v5/trade/fills-history', 8, 2))
    FILL_PATHS = frozenset(limit.limit_id for limit in FILL_LIMITS)

    def __init__(self, connector, *, fill_throttle=None):
        self.connector = connector
        self.name = connector.name
        # The transport also acquires its local bucket before sending. Keep the
        # shared cross-connector budget and register both paths on this reader.
        connector.throttler.add_rate_limits(self.FILL_LIMITS)
        self.fill_throttle = fill_throttle if fill_throttle is not None else AsyncThrottler(self.FILL_LIMITS)

    async def _api_get(self, *, path_url, **kwargs):
        if path_url not in self.PATHS:
            raise RecoveryBlocked('recovery_read_scope_invalid')
        authenticated = kwargs.get('is_auth_required', False)
        if authenticated and kwargs.get('return_err'):
            kwargs['return_err'] = self._accept_missing_order if path_url == OKX_ORDER_DETAILS_PATH else False
        throttle = nullcontext()
        if path_url in self.FILL_PATHS:
            kwargs['limit_id'] = path_url
            throttle = self.fill_throttle.execute_task(path_url)
        elif self.name == 'okx' and path_url == '/api/v5/account/positions':
            # Spot has no positions bucket; reuse the existing conservative
            # account-config bucket, as the credential cleanup adapter does.
            kwargs['limit_id'] = '/api/v5/account/config'
        try:
            async with throttle:
                result = await self.connector._api_get(path_url=path_url, **kwargs)
        except (OSError, ClientPayloadError, ClientResponseError) as error:
            if authenticated and http_status(error) in (401, 403):
                raise CredentialAdapterError('exchange_credentials_rejected') from None
            if authenticated and (isinstance(error, ClientPayloadError) or retryable_http_error(error)):
                raise exchange_dependency_error(error) from None
            raise
        if authenticated and isinstance(result, dict) and str(result.get('code')) in OKX_CREDENTIAL_REJECTION_CODES:
            raise CredentialAdapterError('exchange_credentials_rejected')
        return result

    @staticmethod
    async def _accept_missing_order(response):
        if response.status not in (400, 404):
            return False
        try:
            result = await response.json()
        except (ClientError, OSError, ValueError):
            return False
        return isinstance(result, dict) and result.get('code') == '51603' and result.get('data') == []

    async def _request_recovery_order_history(self, order, *, after=None, archive=False):
        from hummingbot.connector.exchange.okx.okx_web_utils import request_recovery_order_history
        if self.name != 'okx':
            raise RecoveryBlocked('recovery_read_scope_invalid')
        return await asyncio.wait_for(request_recovery_order_history(
            self._api_get, order, order.trading_pair, after=after, archive=archive), 10)

    async def _initialize_trading_pair_symbol_map(self):
        # Each recovery job owns a fresh connector. Reuse its initialized
        # contract sizes across proof passes, including the locked final read.
        await self.connector.trading_pair_symbol_map()

    def _format_size_to_amount(self, pair, size):
        return self.connector._format_size_to_amount(pair, size)

    async def close(self):
        await self.connector._web_assistants_factory.close()


class RecoveryCoordinator:
    def __init__(self, host):
        self.host = host
        self.store = RecoveryStore(host.store)
        self.work = AdminDatabaseExecutor()
        self.readers = {}
        self.fill_throttle = AsyncThrottler(RecoveryReader.FILL_LIMITS)
        self.checkpoint_resume = None
        self.pending_failure = None
        self.pending_deferral = None
        self.active_row = None
        self.segmented = False
        self.finalizing = False
        self.stage = 'claim'

    async def call(self, function, *args, **kwargs):
        return await self.work.submit(functools.partial(function, *args, **kwargs), heavy=True)

    async def finish(self, function, *args, cancel_read=None, **kwargs):
        owner = RecoveryOwner(self.host.owner)
        future = self.work.submit(functools.partial(function, owner, *args, **kwargs), heavy=True)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            from hummingbot.connector.markets_recorder import MarketsRecorder

            owner.cancel()
            if cancel_read is not None:
                cancel_read()
            try:
                await MarketsRecorder._drain_order_job(future)
            except BaseException:
                pass
            raise

    async def run(self, operation_id):
        if self.pending_failure is not None:
            pending_id, code = self.pending_failure
            if operation_id == pending_id:
                await self._record_failure(operation_id, code)
                return
            self.pending_failure = None  # The observer supplied a different durable operation.
        pending, self.pending_deferral = self.pending_deferral, None
        if pending is not None and pending[0]['id'] == operation_id:
            self.stage = 'defer_proof'
            await self._defer_retry(*pending, readback=True)
            return
        self.active_row, self.segmented, self.finalizing = None, False, False
        self.stage = 'claim'
        try:
            async with asyncio.timeout(RECOVERY_TIMEOUT_SECONDS) as deadline:
                await self._run(operation_id, deadline)
        except asyncio.CancelledError:
            raise
        except OwnershipLost:
            raise
        except Exception as error:
            final_read_failed = isinstance(error, RecoveryFinalReadFailed)
            if final_read_failed:
                error = error.__cause__
            retry_storage = _retryable_recovery_storage_error(error)
            if self.stage == 'claim' and retry_storage:
                self._wait_for_storage(operation_id, 'claim')
                return
            code = (error.code if isinstance(error, (RecoveryBlocked, ControlConflict, AccessDenied)) else
                    'recovery_timeout' if isinstance(error, asyncio.TimeoutError) else 'recovery_check_unavailable')
            if isinstance(error, CredentialAdapterError) and self.stage != 'credentials':
                if error.code == 'exchange_credentials_rejected':
                    code = 'recovery_credentials_unavailable'
                elif error.status == 503:
                    code = 'recovery_exchange_unavailable'
            await self.host.owner._read_owner_async(identity_only=True)
            retry_snapshot = retry_storage and self.stage in ('snapshot', 'confirm_snapshot')
            retry_check = retry_storage and self.stage == 'finish_check'
            check_reply_lost = retry_check and not final_read_failed and lost_database_reply(error)
            retry_credentials = False
            if self.stage == 'credentials':
                from hummingbot.cli.credential_runtime import retryable_credential_load
                from hummingbot.cli.funding_observer import FundingDrainTimeout
                retry_credentials = isinstance(error, FundingDrainTimeout) or retryable_credential_load(error)
            # The final owner's check runs before COMMIT. Its timeout either
            # prevented the transaction from opening or rolled back its writes.
            owner_check_rolled_back = self.finalizing and isinstance(error, RecoveryOwnerTimeout)
            retry_proof = ((final_read_failed or owner_check_rolled_back
                            or (not self.finalizing and (self.segmented or self.stage == 'exchange_proof')))
                           and (retry_storage or transient_read(error) or code == 'recovery_exchange_unavailable'))
            if self.active_row is not None and (retry_credentials or retry_snapshot or retry_check or retry_proof):
                stage = ('waiting_for_credentials' if retry_credentials else 'waiting_for_storage' if retry_storage
                         else 'waiting_for_exchange')
                await self._defer_retry(self.active_row, code, stage, retry_after(error), readback=check_reply_lost)
                return
            await self._block_recovery(operation_id, code, error)
        finally:
            readers, self.readers = self.readers, {}
            await asyncio.gather(*(reader.close() for reader in readers.values()), return_exceptions=True)

    def _wait_for_storage(self, operation_id, stage):
        self.host.log.info('Recovery waiting for PostgreSQL at stage=%s', stage,
                           extra={'event': 'recovery_storage_wait', 'operation_id': operation_id, 'recovery_stage': stage})

    async def _defer_retry(self, row, code, stage, minimum_delay, *, readback):
        operation_id = row['id']
        try:
            if readback:
                current = await self.call(self.store.get, operation_id)
                if current is None or current['status'] != 'applying':
                    self.checkpoint_resume = None
                    return
                # The claim clears the waiting stage. If it has returned, the
                # retry schedule already committed before its reply was lost.
                if (current.get('result') or {}).get('stage') == stage:
                    return
            schedule = {'minimum_delay': minimum_delay} if minimum_delay > 0 else {}
            await self.finish(self.store.defer_proof, row, code, stage=stage, **schedule)
        except (AccessDenied, ControlConflict) as error:
            # Authority may change while exchange verification is in flight.
            self.stage = 'defer_proof'
            await self._block_recovery(operation_id, error.code, error)
        except (SQLAlchemyError, DatabaseBusy, RecoveryOwnerTimeout) as error:
            if not _retryable_recovery_storage_error(error):
                raise
            self.pending_deferral = row, code, stage, minimum_delay
            self._wait_for_storage(operation_id, 'defer_proof')
        else:
            if stage == 'waiting_for_storage':
                self._wait_for_storage(operation_id, self.stage)

    async def _block_recovery(self, operation_id, code, error):
        self.checkpoint_resume = None
        if await self._record_failure(operation_id, code):
            return
        sqlstate = getattr(getattr(error, 'orig', None), 'pgcode', None) if isinstance(error, SQLAlchemyError) else None
        self.host.log.warning('Recovery operation blocked code=%s stage=%s type=%s sqlstate=%s',
                              code, self.stage, type(error).__name__, sqlstate,
                              extra={'event': 'recovery_blocked', 'operation_id': operation_id, 'reason_code': code,
                                     'recovery_stage': self.stage, 'error_type': type(error).__name__, 'sqlstate': sqlstate})

    async def _record_failure(self, operation_id, code):
        # The next observer tick may retry publishing the failure. It must
        # never repeat a financial reset with an uncertain commit outcome.
        try:
            completed = await self.finish(self.store.fail, operation_id, code)
        except (SQLAlchemyError, DatabaseBusy, RecoveryOwnerTimeout) as error:
            if not _retryable_recovery_storage_error(error):
                raise
            self.pending_failure = operation_id, code
            self._wait_for_storage(operation_id, 'record_failure')
        else:
            self.pending_failure = None
            if completed and completed['status'] == 'succeeded':
                result = completed['result']
                if result['stage'] in ('recovered', 'rearmed'):
                    self._settle_reset(result['verification'])
                return True
        return False

    async def _read_recovery_stage(self, operation_id, deadline, read_limit, function, *args):
        try:
            return await self.call(function, *args)
        except (SQLAlchemyError, DatabaseBusy) as error:
            if not retryable_database_error(error):
                raise
            await self.host.owner._read_owner_async(identity_only=True)
            # All retryable reads share one bounded extension, including a
            # statement timeout late in a multi-fetch snapshot.
            deadline.reschedule(min(read_limit, asyncio.get_running_loop().time() + RECOVERY_TIMEOUT_SECONDS))
            if lost_database_reply(error):
                reason_code = 'postgres_io_timeout' if isinstance(error.orig, DatabaseIOTimeout) else 'postgres_connection_lost'
            elif transient_database_connect_error(error):
                reason_code = 'postgres_connect_unavailable'
            elif isinstance(error, PoolTimeout):
                reason_code = 'postgres_pool_timeout'
            elif isinstance(error, DatabaseBusy):
                reason_code = 'postgres_worker_busy'
            elif getattr(error.orig, 'pgcode', None) == '57014':
                reason_code = 'statement_timeout'
            else:
                reason_code = 'lock_timeout' if getattr(error.orig, 'pgcode', None) == '55P03' else 'postgres_transaction_retry'
            self.host.log.warning('Transient PostgreSQL read failure during recovery at stage=%s; retrying once', self.stage,
                                  extra={'event': 'recovery_snapshot_retry', 'operation_id': operation_id,
                                         'recovery_stage': self.stage, 'reason_code': reason_code})
        return await self.call(function, *args)

    async def _read_snapshot_with_retry(self, row, deadline):
        read_limit = deadline.when() + RECOVERY_TIMEOUT_SECONDS
        snapshot = await self._read_recovery_stage(row['id'], deadline, read_limit, self.store.operation_snapshot, row['payload'])
        if row['action'] in ('recovery_reset', drawdown_rearm.REARM):
            self.stage = 'confirm_snapshot'
            await self._read_recovery_stage(row['id'], deadline, read_limit, self.store.validate_reset_snapshot, row, snapshot)
        return snapshot

    async def _run(self, operation_id, deadline):
        host, owner = self.host, self.host.owner
        row = await self.finish(self.store.claim)
        if row is None:
            return
        self.active_row = row
        if expected_catalogue := row['payload'].get('expected_catalogue_hash'):
            from hummingbot.client.config.mm_profiles import load_deployed_mm_profiles

            try:
                deployed = await load_deployed_mm_profiles()
            except (OSError, ValueError):
                raise RecoveryBlocked('catalogue_changed') from None
            if (deployed.catalogue_hash() != expected_catalogue
                    or deployed.drawdown_policy() != row['payload'].get('deployed_drawdown_policy')):
                raise RecoveryBlocked('catalogue_changed')
        core = host.hb.trading_core
        from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
        automatic = owner.automatic_recovery
        if (host.running or host.start_task is not None or core.strategy is not None
                or core._is_running or core.connector_manager.connectors or owner.submission_tasks or owner.transport_tasks
                or owner.terminal_tasks
                or isinstance(automatic, AutomaticOrderRecovery) and automatic.task is not None and not automatic.task.done()):
            raise RecoveryBlocked('recovery_stop_incomplete')
        owner.allow_new_orders = False
        self.stage = 'snapshot'
        cached = self.checkpoint_resume
        progress = ((row.get('result') or {}).get('_private') or {}).get('proof')
        self.segmented = progress is not None
        if cached is not None and cached[0] == row['id'] and progress:
            # Each persisted segment still checks the current control fence.
            # Finalization rereads the full ledger under financial table locks.
            snapshot = {**cached[1], 'state': {**cached[1]['state'], 'database_now': row['updated_at']}}
        else:
            self.checkpoint_resume = None
            prepared = await self.call(self.store.prepare_ledger)
            if prepared is None:
                # A committed group resumes on the next observer tick. Use
                # the claim's database clock to bound repeated invalidations.
                if (row['updated_at'] - row['created_at']).total_seconds() * 1000 >= MAX_PROOF_AGE_MS:
                    raise RecoveryBlocked('recovery_check_unavailable')
                return
            if not prepared:
                await self._defer_retry(row, 'recovery_check_unavailable', 'waiting_for_storage', 0, readback=False)
                return
            deadline.reschedule(asyncio.get_running_loop().time() + RECOVERY_TIMEOUT_SECONDS)
            snapshot = await self._read_snapshot_with_retry(row, deadline)
        single = snapshot.get('uncertain_order')
        uncertain = snapshot.get('uncertain_orders') or ([single] if single else [])
        risk_rearm = row['action'] in drawdown_rearm.ACTIONS
        blockers = (drawdown_rearm.blockers(snapshot['state']) if risk_rearm
                    else recovery_blockers(snapshot['state'], uncertain_ids=tuple(order['id'] for order in uncertain)))
        if blockers:
            if row['action'] == 'recovery_check':
                self.stage = 'finish_check'
                await self.finish(self.store.finish_check, row, snapshot, [], dict(verified=False), blockers=blockers)
                return
            raise RecoveryBlocked(blockers[0])
        if snapshot.get('pending_intents') or any(order['creation_pending'] for order in snapshot['orders']):
            # An ambiguous send is the primary blocker. Do not bury it behind
            # position replay, KMS setup or a not-found GET, and never turn
            # negative order lookup into proof of no exchange effects.
            raise RecoveryBlocked('recovery_pending_intents')
        checkpoint = snapshot.get('mode') == 'verified_checkpoint'
        plan = snapshot.get('pending_fill_plan', []) if checkpoint else await self.call(replay_positions, snapshot)
        if host.managed_credentials is None:
            raise RecoveryBlocked('recovery_credentials_unavailable')
        self.stage = 'credentials'
        await host.funding.credentials_changed()
        await host.managed_credentials.reload()
        from hummingbot.connector.credential_adapters import read_only_connector
        for name, config in host.managed_credentials.configs.items():
            if name not in ('okx', 'okx_perpetual'):
                raise RecoveryBlocked('unsupported_connector')
            self.readers[name] = RecoveryReader(read_only_connector(name, config), fill_throttle=self.fill_throttle)
        self.stage = 'exchange_proof'
        if checkpoint:
            # The 90s exchange segment needs its own 120s window after SQL.
            # The persisted proof age still bounds the entire operation.
            deadline.reschedule(asyncio.get_running_loop().time() + RECOVERY_TIMEOUT_SECONDS)
            self.segmented = True
            self.checkpoint_resume = row['id'], snapshot
            pending = fill_ids(snapshot)

            async def lookup(keys, watermark):
                return await self.call(self.store.checkpoint_fill_rows, keys, watermark, pending_ids=pending)

            async def save(before, after, entries):
                nonlocal progress
                await self.finish(self.store.save_proof_progress, row, snapshot, before, after, entries)
                progress = after
            proof = await verify_segment(snapshot, self.readers, lookup, progress, save, write_pages=PROOF_WRITE_PAGES)
            if proof is None:
                return  # Same durable operation resumes on the next observer tick.
            account_proof = dict(proof)
            if snapshot.get('terminal_orders') or uncertain or pending:
                if uncertain:
                    from hummingbot.core.recovery_uncertain import verify_uncertain_orders
                    changes = await verify_uncertain_orders(uncertain, self.readers)
                else:
                    changes = await verify_terminal_orders(snapshot, self.readers, account_proof=proof)
                proved_fills = await verify_pending_fills(snapshot, self.readers)
                # Metadata reads are another exchange-observation window. The
                # completed durable scans stay fixed; recheck account heads,
                # open orders and exposure after those reads before finalizing.
                completed = await self.call(self.store.get, row['id'])
                progress = completed['result']['_private']['proof']
                proof = await verify_segment(snapshot, self.readers, lookup, progress, save, write_pages=PROOF_WRITE_PAGES)
                if proof is None:
                    raise RecoveryBlocked('recovery_check_unavailable')
                if uncertain:
                    if single:
                        proof['uncertain_order_change'] = changes[0]
                    else:
                        proof['uncertain_order_changes'] = changes
                    proof['orders_checked'] = len(changes)
                else:
                    proof['terminal_order_changes'], proof['orders_checked'] = changes, len(changes)
                if proved_fills:
                    proof['pending_fill_ids'] = proved_fills
                    proof['pending_fill_orders'] = [
                        {key: item[key] for key in ('id', 'exchange_order_id', 'pair', 'fills')}
                        for item in snapshot['pending_fill_transfers']
                    ]
                    proof['orders_checked'] += len(snapshot['pending_fill_transfers'])
                    if uncertain:
                        proof['pending_fill_application'] = 'startup'
        else:
            proof = await verify_exchange(snapshot, plan, self.readers)
        await owner._read_owner_async(identity_only=True)
        if checkpoint:
            # Finalization independently scans the ledger under SHARE locks.
            # Reserve its bounded I/O window after the segmented exchange reads.
            deadline.reschedule(max(deadline.when(), asyncio.get_running_loop().time() + CHECKPOINT_FINALIZATION_SECONDS))
        if risk_rearm:
            completed = await self.call(self.store.get, row['id'])
            progress = completed['result']['_private']['proof']
        self.finalizing = True  # Finalization may retry only when COMMIT could not have happened.
        if checkpoint:
            async def final_read():
                # Only the completed cursor may be used here. The recovery
                # worker holds the financial locks and cannot run a page job.
                if not progress or progress.get('scan') != 2:
                    raise RecoveryBlocked('recovery_check_unavailable')
                result = await verify_segment(snapshot, self.readers, None, progress, None)
                if result != account_proof:
                    raise RecoveryBlocked('recovery_exchange_changed')
                if risk_rearm:
                    return await self._drawdown_marks(snapshot)

        if risk_rearm:
            self.stage = 'finish_check' if row['action'] == drawdown_rearm.CHECK else 'finish_drawdown_rearm'
            safe = await self._finish_with_read(final_read, self.store.finish_drawdown, row, snapshot, proof)
            self.checkpoint_resume = None
            if not safe or row['action'] == drawdown_rearm.CHECK:
                return
        elif row['action'] == 'recovery_check':
            self.stage = 'finish_check'
            if checkpoint:
                await self._finish_with_read(final_read, self.store.finish_check, row, snapshot, plan, proof, blockers=[])
            else:
                await self.finish(self.store.finish_check, row, snapshot, plan, proof, blockers=[])
            self.checkpoint_resume = None
            return
        else:
            self.stage = 'finish_reset'
            if checkpoint:
                await self._finish_with_read(final_read, self.store.finish_reset, row, snapshot, plan, proof)
            else:
                await self.finish(self.store.finish_reset, row, snapshot, plan, proof)
        self._settle_reset(proof)

    async def _finish_with_read(self, read, function, *args, **kwargs):
        """Run the final GETs on the owner loop after the worker validates the ledger."""
        loop = asyncio.get_running_loop()
        requested = asyncio.Event()
        result = Future()

        async def fresh_read():
            await requested.wait()
            async with asyncio.timeout(drawdown_rearm.FINAL_MARKS_TIMEOUT_SECONDS):
                return await read()

        def deliver(task):
            if task.cancelled():
                result.cancel()
            elif (error := task.exception()) is not None:
                result.set_exception(error)
            else:
                result.set_result(task.result())

        task = asyncio.create_task(fresh_read())
        task.add_done_callback(deliver)

        def read_in_worker():
            loop.call_soon_threadsafe(requested.set)
            try:
                return result.result(timeout=drawdown_rearm.FINAL_MARKS_WORKER_TIMEOUT_SECONDS)
            except OwnershipLost:
                raise
            except Exception as error:
                raise RecoveryFinalReadFailed() from error

        try:
            return await self.finish(function, *args, read_in_worker, cancel_read=task.cancel, **kwargs)
        finally:
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _settle_reset(self, verification):
        from hummingbot.core.automatic_recovery import AutomaticOrderRecovery

        # The reviewed transaction committed while all old work was drained.
        # Its in-memory resume scope must not survive into a new Start.
        self.checkpoint_resume = None
        host, owner = self.host, self.host.owner
        owner.automatic_recovery = AutomaticOrderRecovery(owner)
        if verification.get('pending_fill_application') == 'startup':
            owner.automatic_recovery.status.update(pending_fill_bootstrap_status())
        host.error = None
        host.halt_requested = False
        host.applied_version = None

    async def _drawdown_marks(self, snapshot):
        async def read(identity, connector, pair):
            reader = self.readers.get(connector)
            if reader is None:
                raise RecoveryBlocked('recovery_credentials_unavailable')
            symbol = pair + '-SWAP' if connector == 'okx_perpetual' else pair
            limit = ('GET-' if connector == 'okx_perpetual' else '') + drawdown_rearm.BOOK_PATH
            response = await reader._api_get(path_url=drawdown_rearm.BOOK_PATH, params={'instId': symbol, 'sz': '1'},
                                             is_auth_required=False, limit_id=limit)
            return identity, drawdown_rearm.book_mark(response)

        tasks = [asyncio.create_task(read(identity, *market))
                 for identity, market in drawdown_rearm.markets_for_marks(snapshot).items()]
        try:
            return dict(await asyncio.gather(*tasks))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        await self.work.close()
