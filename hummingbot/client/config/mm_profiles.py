"""Validated MM catalogue; execution remains in the existing V2 controllers."""
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from controllers.market_making.life_mm import LifeMMConfig, ReferencePair
from hummingbot.client.config.config_helpers import load_yml_into_dict
from hummingbot.core.control_errors import RequestError
from hummingbot.core.listing_bootstrap import BootstrapMarketPolicy, canonical_policy
from hummingbot.core.mm_drawdown import MMDrawdownMarket, drawdown_policy
from hummingbot.core.spot_outflow import SpotOutflowConfig, SpotOutflowPolicy
from hummingbot.strategy_v2.utils.quote_guard import SidewaysRange

Scenario = Literal["follow_market", "sideways", "follow_token"]
Market = Literal["spot", "perpetual"]
MarketMode = Literal["spot", "perpetual", "both"]
DurationMode = Literal['timed', 'until_stopped']
MAX_MM_QUOTE_LEVELS_PER_SIDE = 10


async def load_deployed_mm_profiles():
    from hummingbot.client.settings import CONF_DIR_PATH

    path = CONF_DIR_PATH / 'life_mm_profiles.yaml'
    if not path.is_file():
        path = Path(__file__).resolve().parents[3] / 'deploy/cloudrun/conf/life_mm_profiles.yaml'
    return await MMProfilesConfig.load(path)


class MMQuoteLevel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spread_pct: Decimal = Field(gt=0, lt=100, allow_inf_nan=False,
                                description="Distance from the target price in percent. Use 0.5 for 0.5%.")
    weight: Decimal = Field(default=Decimal(1), gt=0, allow_inf_nan=False,
                            description="Relative share of the market quote budget across both sides.")


class MMQuoteLevels(BaseModel):
    model_config = ConfigDict(extra="forbid")
    buy: List[MMQuoteLevel] = Field(min_length=1, max_length=MAX_MM_QUOTE_LEVELS_PER_SIDE)
    sell: List[MMQuoteLevel] = Field(min_length=1, max_length=MAX_MM_QUOTE_LEVELS_PER_SIDE)

    @model_validator(mode="after")
    def ordered(self):
        for side in (self.buy, self.sell):
            if any(inner.spread_pct >= outer.spread_pct for inner, outer in zip(side, side[1:])):
                raise ValueError("Quote spreads must strictly increase on each side")
        return self


class MMProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Scenario
    references: List[ReferencePair] = Field(default_factory=list)
    anchor: Literal["session_start_mid"] = "session_start_mid"
    sideways_range: Optional[SidewaysRange] = None
    quote_levels: Dict[Market, MMQuoteLevels] = Field(default_factory=dict,
                                                      description="Optional profile quote levels for each market.")

    @model_serializer(mode='wrap')
    def serialize_quote_levels(self, handler):
        values = handler(self)
        if not self.quote_levels:
            values.pop('quote_levels', None)  # Preserve existing saved catalogues and hashes.
        return values

    @model_validator(mode="after")
    def range_scenario(self):
        if self.sideways_range is not None and self.scenario != "sideways":
            raise ValueError("Manual range only applies to a sideways profile")
        return self


class RandomSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_ids: List[str] = Field(min_length=1, description="Profiles available for random selection; each has equal selection probability.")
    step_duration_seconds: int = Field(default=600, gt=0, strict=True)

    @model_validator(mode="after")
    def unique_profiles(self):
        if len(set(self.profile_ids)) != len(self.profile_ids):
            raise ValueError("Random profile IDs must be unique")
        return self


class MMProfilesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference_connector: Literal["okx"] = "okx"
    profiles: Dict[str, MMProfile]
    markets: Dict[Market, LifeMMConfig]
    random: RandomSelection
    min_duration_seconds: int = Field(default=60, gt=0, strict=True)
    default_duration_mode: DurationMode = Field(default='timed', description='Default for new Start/Switch commands omitting both duration mode and seconds. Until stopped also requires allow_until_stopped.')
    default_duration_seconds: int = Field(default=3600, gt=0, strict=True)
    max_duration_seconds: int = Field(default=86400, gt=0, strict=True)
    allow_until_stopped: bool = Field(default=False, strict=True, description='Allow explicitly requested sessions with no overall expiry; risk policies and random-step deadlines remain active.')
    max_total_amount_quote: Decimal = Field(gt=0, allow_inf_nan=False)
    max_global_drawdown_quote: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    max_controller_drawdown_quote: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    spot_outflow: Optional[SpotOutflowConfig] = None

    @model_serializer(mode='wrap')
    def serialize_defaults(self, handler):
        values = handler(self)
        # Preserve archived timed catalogues and their existing hashes.
        if self.default_duration_mode == 'timed':
            values.pop('default_duration_mode', None)
        # Existing catalogues with a spending policy enforced it implicitly.
        if self.spot_outflow is not None and self.spot_outflow.buy_limit_enabled:
            values.get('spot_outflow', {}).pop('buy_limit_enabled', None)
        return values

    def catalogue_hash(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"), sort_keys=True,
                                         separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    def bootstrap_policies(self):
        values = {}
        for template in self.markets.values():
            if template.quote_guards.mode == "bootstrap_then_market":
                fields = {name: getattr(template, name) for name in BootstrapMarketPolicy.model_fields}
                values[template.id] = canonical_policy(BootstrapMarketPolicy(**fields).model_dump())
        return values or None

    def outflow_policy(self):
        if self.spot_outflow is None:
            return None
        if "spot" not in self.markets:
            raise ValueError("Spot outflow requires a stable spot market template")
        terms = self.spot_outflow.model_dump(exclude={"buy_limit_enabled"})
        policy = SpotOutflowPolicy(**terms, trading_pair=self.markets["spot"].trading_pair).model_dump(mode="json")
        for field in ("max_net_outflow_quote", "fee_allowance_rate"):
            policy[field] = format(Decimal(policy[field]).normalize(), "f")
        return policy

    def drawdown_policy(self):
        if self.max_global_drawdown_quote is None and self.max_controller_drawdown_quote is None:
            return None
        scope = {config.id: MMDrawdownMarket(connector_name=config.connector_name, trading_pair=config.trading_pair)
                 for config in self.markets.values()}
        return drawdown_policy(scope, self.max_global_drawdown_quote, self.max_controller_drawdown_quote)

    @classmethod
    async def load(cls, path):
        return cls.model_validate(await load_yml_into_dict(str(path)))

    @model_validator(mode="after")
    def validate_catalogue(self):
        if self.default_duration_mode == 'until_stopped' and not self.allow_until_stopped:
            raise ValueError('Until-stopped default requires explicit YAML permission')
        self.outflow_policy()
        bootstrap = self.bootstrap_policies()
        if bootstrap is not None:
            if self.max_global_drawdown_quote is None or self.spot_outflow is None or not self.spot_outflow.buy_limit_enabled:
                raise ValueError("Bootstrap requires existing global drawdown and spot outflow protection")
            spot = self.markets.get("spot")
            if (spot is not None and spot.quote_guards.mode == "bootstrap_then_market"
                    and spot.quote_guards.bootstrap.duration_seconds > self.spot_outflow.window_seconds):
                raise ValueError("Spot bootstrap duration cannot exceed its outflow window")
        if not self.profiles or not self.markets:
            raise ValueError("Profiles and market templates cannot be empty")
        if not self.min_duration_seconds <= self.default_duration_seconds <= self.max_duration_seconds:
            raise ValueError("Default duration must be within configured bounds")
        if self.random.step_duration_seconds > self.max_duration_seconds:
            raise ValueError("Random step exceeds maximum session duration")
        if not set(self.random.profile_ids) <= set(self.profiles):
            raise ValueError("Each random profile ID must exist in profiles")
        if len({template.id for template in self.markets.values()}) != len(self.markets):
            raise ValueError("Market controller IDs must be unique")
        if len({template.trading_pair for template in self.markets.values()}) != 1:
            raise ValueError("Both markets must use the same LIFE trading pair")
        for profile in self.profiles.values():
            if not profile.quote_levels.keys() <= self.markets.keys():
                raise ValueError("Profile quote levels require a configured market template")
        for market, template in self.markets.items():
            if self.drawdown_policy() is not None and template.initial_positions:
                raise ValueError("Managed drawdown restores recorded exposure; initial position overrides are unsupported")
            if template.sideways_range is not None:
                raise ValueError("Put manual sideways_range in its profile, not in the shared market template")
            if template.connector_name != {"spot": "okx", "perpetual": "okx_perpetual"}[market]:
                raise ValueError("Market template has the wrong connector")
            if template.total_amount_quote > self.max_total_amount_quote:
                raise ValueError("Market budget exceeds total budget")
            for profile in self.profiles.values():
                self._controller_config(profile, market, template, profile.references)
        return self

    def _controller_config(self, profile, market, template, references):
        config = template.model_dump()
        levels = profile.quote_levels.get(market)
        if levels is not None:
            volatility = config['spread_policy']['volatility']
            for side, entries in (("buy", levels.buy), ("sell", levels.sell)):
                spreads = [level.spread_pct / 100 for level in entries]
                config[f'{side}_spreads'] = spreads
                config[f'{side}_amounts_pct'] = [level.weight for level in entries]
                if volatility['enabled'] and volatility['on_unavailable'] == 'static':
                    volatility[f'fallback_{side}_spreads'] = spreads
        config.update(scenario=profile.scenario, reference_connector=self.reference_connector,
                      references=references, sideways_range=profile.sideways_range, runtime_config_managed=True)
        return LifeMMConfig.model_validate(config)

    def validate_duration(self, duration_seconds, *, duration_mode='timed'):
        if duration_mode == 'until_stopped':
            if not self.allow_until_stopped:
                raise RequestError('Until-stopped sessions are disabled in YAML', code='duration_mode_not_allowed', field='duration_mode')
            if duration_seconds is not None:
                raise RequestError('Until stopped cannot include duration_seconds', code='duration_mode_conflict', field='duration_seconds')
            return None
        if duration_mode != 'timed':
            raise RequestError('Unknown duration mode', code='duration_mode_not_allowed', field='duration_mode')
        if (type(duration_seconds) is not int
                or not self.min_duration_seconds <= duration_seconds <= self.max_duration_seconds):
            raise RequestError("Duration is outside the configured integer-second bounds", code="duration_out_of_range", field="duration_seconds")
        return duration_seconds

    def _market_selection(self, profile_id: str, market_mode: MarketMode):
        if market_mode not in ("spot", "perpetual", "both"):
            raise ValueError("Unsupported market mode")
        if profile_id not in self.profiles:
            raise RequestError("Unknown profile", code="profile_unavailable", field="profile_id")
        selected = ("spot", "perpetual") if market_mode == "both" else (market_mode,)
        for market in selected:
            if market not in self.markets:
                raise ValueError(f"Market is not configured: {market}")
        return self.profiles[profile_id], {market: self.markets[market] for market in selected}

    def controller_ids(self, profile_id: str, market_mode: MarketMode):
        """IDs from an admitted catalogue, whose template/profile combinations were validated.

        This is an identity projection, not runtime admission or a config factory.
        Selection and combined budgets remain fresh; nothing is cached.
        """
        _, markets = self._market_selection(profile_id, market_mode)
        templates = markets.values()
        if sum(template.total_amount_quote for template in templates) > self.max_total_amount_quote:
            raise ValueError("Combined market budgets exceed the configured total")
        return tuple(template.id for template in templates)

    def controller_configs(self, profile_id: str, market_mode: MarketMode,
                           supported_pairs: Optional[Dict[str, Set[str]]],
                           references: Optional[List[ReferencePair]] = None,
                           available_quote: Optional[Decimal] = None):
        """Select defaults or API references against full, tradable instrument metadata."""
        profile, markets = self._market_selection(profile_id, market_mode)
        configs = []
        for market, template in markets.items():
            config = self._controller_config(profile, market, template, profile.references if references is None else references)
            if supported_pairs is not None and config.trading_pair not in supported_pairs.get(config.connector_name, set()):
                raise ValueError(f"Trading pair unavailable on {config.connector_name}")
            if supported_pairs is not None and any(
                    ref.pair not in supported_pairs.get(self.reference_connector, set()) for ref in config.references):
                raise ValueError("reference_pair_unavailable")
            configs.append(config)
        declared = sum(config.total_amount_quote for config in configs)
        if declared > self.max_total_amount_quote:
            raise ValueError("Combined market budgets exceed the configured total")
        if available_quote is not None:
            if not available_quote.is_finite() or available_quote < declared:
                raise ValueError("Combined market budgets exceed available shared collateral")
        return configs
