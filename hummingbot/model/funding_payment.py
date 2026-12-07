#!/usr/bin/env python
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, NamedTuple, Optional, Union

import pandas as pd
from sqlalchemy import BigInteger, Column, Float, Index, Text, func, inspect, select
from sqlalchemy.orm import Session, declarative_base

from . import HummingbotBase

_FileFundingBase = declarative_base()
UNKNOWN_FUNDING_RATE = Decimal("-1")


class _FundingPaymentColumns:
    timestamp = Column(BigInteger, primary_key=True, nullable=False, autoincrement=False)
    config_file_path = Column(Text, nullable=False)
    market = Column(Text, primary_key=True, nullable=False)
    rate = Column(Float, nullable=False)
    symbol = Column(Text, primary_key=True, nullable=False)
    amount = Column(Float, nullable=False)


class ScopedFundingPayment(_FundingPaymentColumns, _FileFundingBase):
    """Account-scoped OKX settlements in file-mode databases."""

    __tablename__ = "scoped_funding_payments"

    account_id = Column(Text, primary_key=True, nullable=False)
    environment = Column(Text, primary_key=True, nullable=False)


class ScopedFundingReceipt(_FileFundingBase):
    __tablename__ = "scoped_funding_receipts"
    __table_args__ = (Index("idx_scoped_funding_receipts_settlement", "account_id", "environment", "market",
                            "symbol", "timestamp"),)

    account_id = Column(Text, primary_key=True)
    environment = Column(Text, primary_key=True)
    market = Column(Text, primary_key=True)
    symbol = Column(Text, primary_key=True)
    bill_id = Column(Text, primary_key=True)
    timestamp = Column(BigInteger, nullable=False)
    amount = Column(Text, nullable=False)


class ScopedFundingBaseline(_FileFundingBase):
    """Oldest boundary for collecting new settlements in a verified file-mode account."""

    __tablename__ = "scoped_funding_baselines"

    account_id = Column(Text, primary_key=True)
    environment = Column(Text, primary_key=True)
    market = Column(Text, primary_key=True)
    symbol = Column(Text, primary_key=True)
    timestamp = Column(BigInteger, nullable=False)


class ScopedFundingPage(_FileFundingBase):
    """Resume a partially read OKX bill sweep by verified account and instrument."""

    __tablename__ = "scoped_funding_pages"

    account_id = Column(Text, primary_key=True)
    environment = Column(Text, primary_key=True)
    market = Column(Text, primary_key=True)
    symbol = Column(Text, primary_key=True)
    after_bill_id = Column(Text, nullable=False)


class FundingRecentProgress(NamedTuple):
    after_bill_id: Optional[str] = None
    head_digest: Optional[str] = None
    completed_ms: Optional[int] = None


class ScopedFundingRecent(_FileFundingBase):
    __tablename__ = "scoped_funding_recent"

    account_id = Column(Text, primary_key=True)
    environment = Column(Text, primary_key=True)
    market = Column(Text, primary_key=True)
    symbol = Column(Text, primary_key=True)
    after_bill_id = Column(Text)
    head_digest = Column(Text)
    completed_ms = Column(BigInteger)

    @property
    def progress(self):
        return FundingRecentProgress(self.after_bill_id, self.head_digest, self.completed_ms)


class ScopedFundingRateCursor(_FileFundingBase):
    __tablename__ = "scoped_funding_rate_cursors"

    account_id = Column(Text, primary_key=True)
    environment = Column(Text, primary_key=True)
    market = Column(Text, primary_key=True)
    symbol = Column(Text, primary_key=True)
    after_timestamp = Column(BigInteger, nullable=False)


class FundingArchiveProgress(NamedTuple):
    covered_before_ms: Optional[int] = None
    end_ms: Optional[int] = None
    after_bill_id: Optional[str] = None
    recheck_after_ms: Optional[int] = None


class ScopedFundingArchive(_FileFundingBase):
    __tablename__ = "scoped_funding_archive"

    account_id = Column(Text, primary_key=True)
    environment = Column(Text, primary_key=True)
    market = Column(Text, primary_key=True)
    symbol = Column(Text, primary_key=True)
    covered_before_ms = Column(BigInteger)
    end_ms = Column(BigInteger)
    after_bill_id = Column(Text)
    recheck_after_ms = Column(BigInteger)

    @property
    def progress(self):
        return FundingArchiveProgress(self.covered_before_ms, self.end_ms, self.after_bill_id, self.recheck_after_ms)


class FileFundingChange(NamedTuple):
    payment: Optional[ScopedFundingPayment]
    added: Dict[str, Decimal]
    total: Decimal


class FileFundingPlan(NamedTuple):
    baseline_to_save: Optional[int]
    baseline_bills: Dict[str, Decimal]
    changes: Dict[int, FileFundingChange]


def file_funding_baseline(session, scope):
    saved = session.get(ScopedFundingBaseline, scope)
    if saved is not None:
        return saved.timestamp, True
    return session.scalar(select(func.min(ScopedFundingPayment.timestamp)).filter_by(**scope)), False


def plan_file_funding_payments(session, scope, settlements, observed_timestamp, *, live):
    baseline, saved = file_funding_baseline(session, scope)
    if baseline is None:
        baseline = observed_timestamp
    fresh = baseline is None
    if fresh:
        baseline = max(settlements, default=0)
    to_save = baseline if not saved else None

    if fresh and not live:
        # Remember the bills at the first observation without importing prior account history.
        return FileFundingPlan(to_save, settlements.get(baseline, {}), {})
    if not settlements:
        return FileFundingPlan(to_save, {}, {})

    timestamps = tuple(settlements)
    payments = {row.timestamp: row for row in session.scalars(
        select(ScopedFundingPayment).filter_by(**scope).where(ScopedFundingPayment.timestamp.in_(timestamps))
    )}
    receipts = {}
    for row in session.scalars(
        select(ScopedFundingReceipt).filter_by(**scope).where(ScopedFundingReceipt.timestamp.in_(timestamps))
    ):
        receipts.setdefault(row.timestamp, {})[row.bill_id] = Decimal(row.amount)

    changes = {}
    for timestamp, bills in settlements.items():
        payment = payments.get(timestamp)
        previous = receipts.get(timestamp, {})
        # Old aggregate-only rows have no evidence of which bills they include.
        if (payment is None and timestamp < baseline) or (payment is not None and not previous):
            continue
        if any(previous.get(identity, amount) != amount for identity, amount in bills.items()):
            raise ValueError("Conflicting amounts for one OKX funding bill")
        added = {identity: amount for identity, amount in bills.items() if identity not in previous}
        if not added:
            continue
        total = sum(previous.values(), Decimal(0)) + sum(added.values(), Decimal(0))
        changes[timestamp] = FileFundingChange(payment, added, total)
    return FileFundingPlan(to_save, {}, changes)


def apply_file_funding_plan(session, scope, config_file_path, plan):
    if plan.baseline_to_save is not None:
        session.add(ScopedFundingBaseline(**scope, timestamp=plan.baseline_to_save))
        session.add_all(ScopedFundingReceipt(**scope, timestamp=plan.baseline_to_save, bill_id=identity, amount=str(amount))
                        for identity, amount in plan.baseline_bills.items())

    changes = {}
    for timestamp, (payment, added, total) in plan.changes.items():
        session.add_all(ScopedFundingReceipt(**scope, timestamp=timestamp, bill_id=identity, amount=str(amount))
                        for identity, amount in added.items())
        if payment is None:
            rate = UNKNOWN_FUNDING_RATE
            session.add(ScopedFundingPayment(
                **scope, timestamp=timestamp, config_file_path=config_file_path, rate=float(rate), amount=float(total),
            ))
        else:
            rate = Decimal(str(payment.rate))
            payment.amount = float(total)
        changes[timestamp] = (added, total, rate)
    return changes


class FundingPayment(_FundingPaymentColumns, HummingbotBase):
    __tablename__ = "funding_payments"
    __table_args__ = (Index("idx_funding_payments_config_file_path_timestamp",
                            "config_file_path", "timestamp"),
                      Index("idx_funding_payments_market_symbol_timestamp",
                            "market", "symbol", "timestamp")
                      )

    def __repr__(self) -> str:
        return f"FundingPayment(timestamp={self.timestamp}, config_file_path='{self.config_file_path}', " \
               f"market='{self.market}', rate='{self.rate}' symbol='{self.symbol}', amount={self.amount}"

    @staticmethod
    def get_funding_payments(sql_session: Session,
                             timestamp: str = None,
                             market: str = None,
                             trading_pair: str = None,
                             *,
                             account_id: Optional[str] = None,
                             environment: Optional[str] = None,
                             ) -> List[Union["FundingPayment", ScopedFundingPayment]]:
        criteria = {"timestamp": timestamp, "market": market, "symbol": trading_pair}
        filters = {name: value for name, value in criteria.items() if value is not None}
        scoped_only = account_id is not None or environment is not None
        if scoped_only and (account_id is None or environment is None):
            raise ValueError("Funding account and environment must be supplied together.")
        payments = [] if scoped_only else sql_session.query(FundingPayment).filter_by(**filters).all()
        connection = sql_session.connection()
        if connection.dialect.name == "sqlite" and inspect(connection).has_table(ScopedFundingPayment.__tablename__):
            scoped = sql_session.query(ScopedFundingPayment).filter_by(**filters)
            if scoped_only:
                scoped = scoped.filter_by(account_id=account_id, environment=environment)
            payments.extend(scoped.all())
        return sorted(payments, key=lambda payment: payment.timestamp)

    @classmethod
    def to_pandas(cls, payments: List):
        columns: List[str] = ["Index",
                              "Timestamp",
                              "Exchange",
                              "Market",
                              "Rate",
                              "Amount"]
        data = []
        index = 0
        for payment in payments:
            index += 1
            data.append([
                index,
                datetime.fromtimestamp(int(payment.timestamp / 1e3)).strftime("%Y-%m-%d %H:%M:%S"),
                payment.market,
                payment.rate,
                payment.symbol,
                payment.amount
            ])
        df = pd.DataFrame(data=data, columns=columns)
        df.set_index('Index', inplace=True)

        return df
