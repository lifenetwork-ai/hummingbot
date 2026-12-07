#!/usr/bin/env python
from datetime import datetime
from typing import List, Optional, Union

import pandas as pd
from sqlalchemy import BigInteger, Column, Float, Index, Text, inspect
from sqlalchemy.orm import Session, declarative_base

from . import HummingbotBase

_FileFundingBase = declarative_base()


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
