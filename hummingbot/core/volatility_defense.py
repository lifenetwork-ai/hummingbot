"""Small owner-fenced pause checkpoints on the existing recovery JSON."""
import asyncio
from typing import Dict, Literal
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hummingbot.connector.okx_account_observations import account_identity
from hummingbot.core.control_errors import ControlConflict
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicyConfig
from hummingbot.strategy_v2.utils.quote_guard import QuoteGuardConfig


class VolatilityMarketPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    connector_name: Literal['okx', 'okx_perpetual']
    trading_pair: str = Field(pattern=r'^[A-Z0-9][A-Z0-9._]*-USDT$')
    spread_policy: SpreadPolicyConfig
    quote_guards: QuoteGuardConfig

    @model_validator(mode='after')
    def enabled(self):
        if self.spread_policy.volatility.defense is None or not self.quote_guards.enabled:
            raise ValueError('Checkpoint requires enabled volatility defense and quote guards')
        return self

    @property
    def key(self):
        return self.connector_name + '|' + self.trading_pair


class VolatilityPause(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    policy: VolatilityMarketPolicy
    paused_at: float = Field(ge=0, allow_inf_nan=False)


class AccountBinding(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    account_id: str = Field(min_length=1, max_length=120)
    environment: Literal['live', 'demo']


class VolatilityCheckpoint(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    schema_version: Literal[1] = 1
    binding: AccountBinding
    pauses: Dict[str, VolatilityPause] = Field(max_length=2)

    @model_validator(mode='after')
    def keys(self):
        if any(key != value.policy.key for key, value in self.pauses.items()):
            raise ValueError('Invalid volatility checkpoint market identity')
        return self

    def compatible_profiles(self, catalogue, market_mode, candidates):
        """Match the effective fallback spreads and guards bound at the breach."""
        for pause in self.pauses.values():
            market = 'spot' if pause.policy.connector_name == 'okx' else 'perpetual'
            selected = market_mode in (market, 'both')
            # An excluded market must still have a recoverable profile in the catalogue.
            profiles = candidates if selected else catalogue.profiles
            matching = [profile for profile in profiles if market in catalogue.markets and
                        market_policy(catalogue.controller_configs(profile, market, None)[0]) == pause.policy]
            if not matching:
                raise ControlConflict('A volatility pause is active. Restore its YAML policy and wait for fresh-data recovery.',
                                      code='volatility_pause_policy_bound')
            if selected:
                candidates = matching
        return candidates


def market_policy(config):
    if config.spread_policy.volatility.defense is None:
        return None
    return VolatilityMarketPolicy(connector_name=config.connector_name, trading_pair=config.trading_pair,
                                  spread_policy=config.spread_policy, quote_guards=config.quote_guards)


class VolatilityCheckpoints:
    def __init__(self, owner, controllers):
        self.owner, self.controllers = owner, WeakValueDictionary(controllers)
        self.binding = None
        self.attached = False
        self._pending_pauses = {}

    def ready(self):
        if self.attached:
            try:
                return account_identity(self.owner.connectors) == self.binding
            except ValueError:
                pass
        return False

    async def attach(self, row=None):
        try:
            binding = account_identity(self.owner.connectors)
        except ValueError as error:
            if str(error) == 'identity_unavailable':
                return False
            await self.owner._require_recovery_async('volatility_binding_mismatch', retry=False)
            raise SubmissionBlocked('Volatility account binding mismatch') from error
        if self.attached:
            if binding != self.binding:
                await self.owner._require_recovery_async('volatility_binding_mismatch', retry=False)
                raise SubmissionBlocked('Volatility account binding mismatch')
            return True
        if row is None:
            row = await self.owner._read_owner_async()
        # Identity can disappear or change while the physical read is pending.
        if self.ready():
            return True
        try:
            if account_identity(self.owner.connectors) != binding:
                raise ValueError('binding_mismatch')
            raw = (row['recovery_state'] or {}).get('volatility_defense')
            frame = VolatilityCheckpoint.model_validate(raw) if raw is not None else None
            if frame is not None and frame.binding.model_dump() != binding:
                raise ValueError('binding_mismatch')
            for controller in self.controllers.values():
                key = controller.config.connector_name + '|' + controller.config.trading_pair
                pause = frame.pauses.get(key) if frame else None
                policy = market_policy(controller.config)
                if pause is not None and pause.policy != policy:
                    raise ValueError('policy_mismatch')
                if policy is not None:
                    controller.bind_volatility_defense(paused=pause is not None,
                                                       checkpoint=lambda paused, policy=policy: self.checkpoint(policy, paused))
        except (ValueError, TypeError) as error:
            if str(error) == 'identity_unavailable':
                return False
            await self.owner._require_recovery_async('volatility_checkpoint_invalid', retry=False)
            raise SubmissionBlocked('Volatility checkpoint requires operator review') from error
        self.binding, self.attached = binding, True
        return True

    @staticmethod
    def _update_checkpoint(state, now, binding, changes):
        raw = state.get('volatility_defense')
        frame = VolatilityCheckpoint.model_validate(raw) if raw is not None else VolatilityCheckpoint(binding=binding, pauses={})
        if frame.binding.model_dump() != binding:
            raise SubmissionBlocked('Volatility checkpoint authority changed')
        pauses = dict(frame.pauses)
        for policy, paused in changes:
            previous = pauses.get(policy.key)
            if previous is not None and previous.policy != policy:
                raise SubmissionBlocked('Volatility pause policy changed')
            if paused:
                pauses[policy.key] = previous or VolatilityPause(policy=policy, paused_at=float(now))
            else:
                pauses.pop(policy.key, None)
        state['volatility_defense'] = VolatilityCheckpoint(binding=binding, pauses=pauses).model_dump(mode='json')

    def pending_pauses(self):
        return tuple(self._pending_pauses.values())

    def persist_pending_pauses(self, state, now, pending):
        if pending:
            self._update_checkpoint(state, now, self.binding, ((policy, True) for policy in pending))

    def pauses_committed(self, pending):
        for policy in pending:
            if self._pending_pauses.get(policy.key) == policy:
                self._pending_pauses.pop(policy.key)

    async def flush_pending_pauses(self):
        pending = self.pending_pauses()
        if not pending:
            return

        def save(connection, row, state):
            self.persist_pending_pauses(state, row['database_now'], pending)
            return True, True

        # A controller can finish its own checkpoint while this worker waits.
        # Do not replay an acknowledged pause over a subsequent recovery.
        saved, cancelled = await self.owner._drain_recovery_write(
            save, nowait=True, commit_if=lambda: self.pending_pauses() == pending)
        if saved:
            self.pauses_committed(pending)
        if cancelled is not None:
            raise cancelled

    async def checkpoint(self, policy, paused):
        if not self.attached:
            raise SubmissionBlocked('Volatility account binding is unavailable')
        if paused:
            # The breach belongs to the account verified at attach. Its UID may
            # disappear during the incident. Persist the restriction for that
            # account before acknowledging it, including during normal operation.
            self._pending_pauses[policy.key] = policy
            self.owner.schedule_shutdown_risk()
        version, binding = self.owner.version, self.binding

        def verified_account():
            if account_identity(self.owner.connectors) != binding:
                raise SubmissionBlocked('Volatility account binding changed')
            return True

        def change(connection, row, state):
            if not paused and (row['control_version'] != version or state.get('halt')):
                return False, False
            self._update_checkpoint(state, row['database_now'], binding, ((policy, paused),))
            return True, True
        if paused:
            from hummingbot.connector.markets_recorder import MarketsRecorder

            job = asyncio.create_task(self.owner._retry_recovery_write(change))
            saved, cancelled = await MarketsRecorder._drain_order_job(job)
            if saved is None:
                raise SubmissionBlocked('Volatility pause could not acquire storage before its deadline.')
            self.pauses_committed((policy,))
            if cancelled is not None:
                raise cancelled
            return saved
        # A clear can wait for a connection, the row lock or the UPDATE itself.
        verified_account()
        return bool(await self.owner._retry_recovery_write(change, commit_if=verified_account))
