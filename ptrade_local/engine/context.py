"""
MiniPTrade 核心对象: Position, Portfolio, Blotter, Context
"""
from __future__ import annotations

import pandas as pd


class Position:
    __slots__ = ('stock', 'amount', 'cost_basis', 'enable_amount', '_portfolio')

    def __init__(self, stock: str = '', amount: int = 0,
                 cost_basis: float = 0.0, enable_amount: int = 0):
        self.stock = stock
        self.amount = amount
        self.cost_basis = cost_basis
        self.enable_amount = enable_amount
        self._portfolio = None

    @property
    def cost_amount(self):
        return self.cost_basis

    @property
    def total_amount(self):
        return self.amount

    @property
    def price(self):
        if self._portfolio and self._portfolio._data_loader and self._portfolio._current_dt is not None:
            return self._portfolio._data_loader.get_price(self.stock, self._portfolio._current_dt)
        return 0.0

    def __repr__(self):
        return (f"Position({self.stock}, amount={self.amount}, "
                f"cost={self.cost_basis:.2f})")


class Portfolio:
    def __init__(self, starting_cash: float, data_loader=None):
        self.starting_cash = starting_cash
        self.cash = starting_cash
        self._positions: dict[str, Position] = {}
        self._data_loader = data_loader
        self._current_dt: pd.Timestamp | None = None

    def set_current_dt(self, dt: pd.Timestamp):
        self._current_dt = dt

    @property
    def portfolio_value(self) -> float:
        total = self.cash
        for code, pos in self._positions.items():
            if pos.amount > 0 and self._data_loader and self._current_dt:
                price = self._data_loader.get_price(code, self._current_dt)
                total += pos.amount * price
        return total

    def get_position(self, security: str) -> Position:
        if security not in self._positions:
            self._positions[security] = Position(
                stock=security, amount=0, cost_basis=0.0, enable_amount=0
            )
            self._positions[security]._portfolio = self
        return self._positions[security]

    @property
    def positions(self):
        return self.get_positions()

    @property
    def available_cash(self):
        return self.cash

    @property
    def total_value(self):
        return self.portfolio_value

    def get_positions(self) -> dict[str, Position]:
        return {k: v for k, v in self._positions.items() if v.amount > 0}

    def set_position(self, code: str, amount: int, cost_basis: float = 0.0):
        pos = self.get_position(code)
        pos.amount = amount
        pos.cost_basis = cost_basis
        pos.enable_amount = amount


class Blotter:
    def __init__(self):
        self.current_dt: pd.Timestamp = pd.Timestamp.now()

    def set_dt(self, dt: pd.Timestamp):
        self.current_dt = dt


class Context:
    def __init__(self, portfolio: Portfolio, blotter: Blotter):
        self.portfolio = portfolio
        self.blotter = blotter
        self.previous_date = None

    @property
    def current_dt(self) -> pd.Timestamp:
        return self.blotter.current_dt

    @current_dt.setter
    def current_dt(self, value: pd.Timestamp):
        value = pd.Timestamp(value)
        self.blotter.current_dt = value
        self.portfolio.set_current_dt(value)
