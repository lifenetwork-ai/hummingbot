"""Prepare public feeds before cutover and executor history after the final archive."""
import asyncio
import logging

from controllers.market_making.life_mm import LifeMMConfig, LifeMMController
from hummingbot.core.mm_session import PROFILE_SWITCH_PREPARE_SECONDS as PREPARE_SECONDS
from hummingbot.core.startup_history import StartupHistoryRead
from hummingbot.core.utils.read_retry import retry_delay, transient_read
from hummingbot.strategy_v2.utils.mm_spread import prepare_natr


class ProfileSwitchPreparation:
    def __init__(self, session, provider, configs, *, automatic=False, history_scope=(), wake_observer=None):
        self.session = session
        self.identity = session.id, session.generation
        self.automatic = automatic
        self.provider = provider
        self.history_scope = tuple(history_scope)
        self.history = None
        self.controllers = [LifeMMController(LifeMMConfig.model_validate(config), provider, asyncio.Queue())
                            for config in configs]
        self.strict_guards = [controller for controller in self.controllers if controller.config.quote_guards.enabled
                              and controller.config.quote_guards.mode == 'strict']
        self.references = {}
        for controller in self.controllers:
            config = controller.config
            if config.references:
                self.references.setdefault(config.reference_connector, set()).update(ref.pair for ref in config.references)
        self.candles = []
        self.required_candles = []
        self.candles_activated = False
        self.guard_samples = {}
        self.wake_observer = wake_observer
        self._preparation_reported = False
        self.guard_task = asyncio.create_task(self.sample_guards()) if self.strict_guards else None
        self.task = asyncio.create_task(self.prepare())
        if wake_observer is not None:
            self.task.add_done_callback(self._preparation_finished)
        self.promoted = False

    def _preparation_finished(self, task):
        if not task.cancelled():
            self._preparation_reported = True
            self.wake_observer()

    def start_history(self, recorder):
        if self.history_scope and self.history is None and recorder is not None:
            self.history = StartupHistoryRead(recorder, self.history_scope)

    def claim_history(self, session, provider):
        # Only the first startup of the promoted target can use this checkpoint.
        scope, self.history_scope = self.history_scope, ()
        if scope and self._matches_startup(session, provider):
            return self.history
        return None

    def activate_candles(self, session, provider):
        if self._matches_startup(session, provider):
            self.provider.activate_prepared_candles(self)
            self.candles_activated = True

    def _matches_startup(self, session, provider):
        return self.promoted and self.identity == (session.id, session.generation) and self.provider is provider

    @property
    def ready(self):
        return self.task.done() and not self.task.cancelled() and self.task.exception() is None

    @property
    def guards_ready(self):
        # The profile switch transaction can inspect this snapshot on the DB worker.
        samples = self.guard_samples
        for controller in self.strict_guards:
            config = controller.config
            sample = samples.get(config.id)
            if sample is None or not sample.ready or not sample.is_fresh(config.max_data_age_seconds):
                return False
        return True

    def candles_ready(self, *, refresh=True):
        if self.required_candles:
            now = self.provider.time()
            for policy, feed in self.required_candles:
                if not feed.ready:
                    return False
                if refresh:
                    policy.refresh(feed, now)
                if policy.multiplier(now) is None:
                    return False
        return True

    @property
    def candle_deadline(self):
        """Earliest expiry of the samples approved by the observer."""
        return min((policy.valid_until for policy, _ in self.required_candles), default=None)

    async def prepare(self):
        async with asyncio.timeout(PREPARE_SECONDS):
            async with asyncio.TaskGroup() as tasks:
                for name, pairs in self.references.items():
                    tasks.create_task(self._prepare_reference_books(name, pairs))
                tasks.create_task(self._prepare_candles())
            while True:
                try:
                    for controller in self.controllers:
                        config = controller.config
                        controller._fresh_price(config.connector_name, config.trading_pair, config.initial_anchor)
                        for reference in config.references:
                            controller._fresh_price(config.reference_connector, reference.pair)
                    if self.candles_ready():
                        # A slow reference snapshot may have missed the last
                        # guard poll. Start qualification on the first usable
                        # book, keeping existing samples and recovery timers.
                        if self.strict_guards:
                            self._sample_guards(missing_only=True)
                        return
                except (ValueError, EnvironmentError):
                    pass
                await asyncio.sleep(.1)

    async def _prepare_reference_books(self, name, pairs):
        connector = self.provider.get_connector_with_fallback(name)
        refresh_rules = not connector.is_trading_required and not pairs.issubset(connector.trading_rules)
        trading_pairs = sorted(pairs)
        attempt = 0
        while True:
            try:
                if refresh_rules:
                    await connector._update_trading_rules()
                    refresh_rules = False
                results = await self.provider.acquire_order_books(name, trading_pairs, self)
            except Exception as error:
                if not transient_read(error):
                    raise
                attempt += 1
                await asyncio.sleep(retry_delay(attempt, error))
            else:
                if all(results.get(pair) for pair in trading_pairs):
                    return
                await asyncio.sleep(.2)

    async def _prepare_candles(self):
        configs, required = {}, {}
        for controller in self.controllers:
            volatility = controller.config.spread_policy.volatility
            if not volatility.enabled:
                continue
            config = controller._spread_candle_config()
            key = self.provider._generate_candle_feed_key(config)
            if key not in configs or config.max_records > configs[key].max_records:
                configs[key] = config
            if volatility.on_unavailable == 'wait':
                required.setdefault(key, []).append(controller._spread_policy)
        for key, config in configs.items():
            self.candles.append(config)
            feed = self.provider.acquire_candle_feed(config, self, prepare=not self.candles_activated)
            self.required_candles.extend((policy, feed) for policy in required.get(key, ()))
        if self.candles and not await prepare_natr() and self.required_candles:
            raise OSError('Profile volatility indicator unavailable')
        while not self.candles_ready():
            await asyncio.sleep(.1)

    def _sample_guards(self, *, missing_only=False):
        samples = {}
        for controller in self.strict_guards:
            identity = controller.config.id
            previous = self.guard_samples.get(identity)
            samples[identity] = (previous if missing_only and previous is not None
                                 else controller.sample_profile_guard())
        self.guard_samples = samples

    async def sample_guards(self):
        while True:
            was_ready = self.guards_ready
            self._sample_guards()
            # The preparation completion callback already reports the latest
            # samples. Only subsequent recoveries need another observer turn.
            if self._preparation_reported and not was_ready and self.guards_ready:
                self.wake_observer()
            await asyncio.sleep(.25)

    def apply_guards(self, controllers):
        previews = {controller.config.id: controller for controller in self.strict_guards}
        for controller in controllers:
            identity = controller.config.id
            preview = previews.get(identity)
            if preview is not None:
                reason = controller.use_profile_guard(preview, self.guard_samples.get(identity))
                logging.getLogger(__name__).info(
                    "Quote guard handoff for %s: %s", identity, reason,
                    extra={"event": "mm_profile_guard_handoff", "scope": identity, "reason_code": reason})
        if self.guard_task is not None:
            self.guard_task.cancel()

    def retain_valuation_books(self, strategy):
        for name, pair in self.provider.retain_reference_books_for(strategy, self):
            self.references.setdefault(name, set()).add(pair)

    def cancel_preparation(self):
        self.history_scope = ()
        tasks = [self.task]
        if self.guard_task is not None:
            tasks.append(self.guard_task)
        if self.history is not None:
            tasks.append(self.history.task)
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        return tasks

    async def close(self):
        tasks = self.cancel_preparation()
        history = getattr(self, 'history', None)
        try:
            # A database read never acquires or releases a public feed.
            await asyncio.gather(*(task for task in tasks if history is None or task is not history.task),
                                 return_exceptions=True)
            await self._release_market_data()
        finally:
            if history is not None:
                await asyncio.gather(history.task, return_exceptions=True)

    async def _release_market_data(self):
        log = logging.getLogger(__name__)
        stopping_candles = []
        for config in self.candles:
            try:
                task = self.provider.release_candle_feed(config, self)
                if isinstance(task, asyncio.Task):
                    stopping_candles.append(task)
            except Exception as error:
                log.warning("Could not release a profile candle feed (%s).", type(error).__name__,
                            extra={'event': 'mm_profile_feed_release_failed', 'feed_kind': 'candles'})

        async def release_books(name, pairs):
            try:
                await self.provider.release_order_books(name, sorted(pairs), self)
            except Exception as error:
                log.warning("Could not release profile order books for %s (%s).", name, type(error).__name__,
                            extra={'event': 'mm_profile_feed_release_failed', 'feed_kind': 'order_books', 'connector': name})

        # Connectors own independent subscriptions and reference locks.
        async with asyncio.TaskGroup() as cleanup:
            for name, pairs in self.references.items():
                cleanup.create_task(release_books(name, pairs))
        if stopping_candles:
            await asyncio.wait(stopping_candles)
