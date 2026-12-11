"""
MiniPTrade 回测引擎 — 主事件循环
"""
from __future__ import annotations

import os
import sys
import types
import traceback
from pathlib import Path
from datetime import datetime, timedelta

import duckdb
import numpy as np
import pandas as pd

from .data_loader import DataLoader
from .context import Portfolio, Blotter, Context
from .api import create_api_namespace
from .report import generate_report, compute_metrics


class BacktestEngine:
    def __init__(
        self,
        duckdb_path: str = 'D:/StockData/stock_data.ddb',
        start_date: str = '2024-01-01',
        end_date: str = '2024-12-31',
        initial_capital: float = 100000,
        frequency: str = '1d',
        benchmark: str = '000300.SS',
        strict_mode: bool = False,
    ):
        # 严格模式: 按原生 PTrade 行为报错(.SH不识别/调度缺day抛错/委托0股WARNING)
        self.strict_mode = strict_mode
        self.last_error: str | None = None   # 最近一次失败原因(供 server 返回前端)
        self.duckdb_path = duckdb_path
        self.start_date = pd.Timestamp(start_date)
        self.end_date = pd.Timestamp(end_date)
        self.initial_capital = initial_capital
        self.frequency = frequency
        self.benchmark = benchmark
        # 结构化回测结果（供后端/客户端消费），run() 后填充
        self.last_result = None

    def run(self, strategy_path: str) -> str | None:
        strategy_path = os.path.abspath(strategy_path)
        if not os.path.exists(strategy_path):
            print(f"错误: 策略文件不存在: {strategy_path}")
            return None

        strategy_name = Path(strategy_path).stem

        # 1. 加载数据
        data_loader = DataLoader(self.duckdb_path)
        data_bundle = data_loader.load(self.start_date, self.end_date)
        trading_days = data_bundle.trading_days
        all_codes = data_bundle.all_stock_codes

        if not trading_days:
            self.last_error = "无交易日数据 (请检查回测区间/本地数据库)"
            print("错误:", self.last_error)
            return None

        # 2. 创建 context
        portfolio = Portfolio(self.initial_capital, data_loader)
        blotter = Blotter()
        context = Context(portfolio, blotter)

        # 3. 创建 API 命名空间
        api_ns, trades = create_api_namespace(
            context, portfolio, data_loader, trading_days, all_codes,
            strict_mode=self.strict_mode,
        )
        is_minute_init = self.frequency != '1d'
        if '_set_daily_mode' in api_ns:
            api_ns['_set_daily_mode'](not is_minute_init)   # 日线模式: 撮合时间戳归 15:00

        # 4. 读取并执行策略
        strategy_code = Path(strategy_path).read_text(encoding='utf-8')

        # 全局对象 g
        g = types.SimpleNamespace()

        # 构建策略执行命名空间
        ns = {
            '__builtins__': __builtins__,
            '__name__': '__main__',
            '__file__': strategy_path,
            'g': g,
            'pd': pd,
            'np': np,
            'os': os,
            'sys': sys,
            'datetime': datetime,
            'timedelta': timedelta,
            'traceback': traceback,
            'types': types,
        }
        # 注入 API 函数
        for k, v in api_ns.items():
            if not k.startswith('_'):
                ns[k] = v

        # 编译并执行策略（定义函数）
        try:
            compiled = compile(strategy_code, strategy_path, 'exec')
            exec(compiled, ns)
        except Exception as e:
            self.last_error = f"策略加载失败: {type(e).__name__}: {e}"
            print(self.last_error)
            traceback.print_exc()
            return None

        init_fn = ns.get('initialize')
        bts_fn = ns.get('before_trading_start')
        hd_fn = ns.get('handle_data')
        ate_fn = ns.get('after_trading_end')
        data_proxy = api_ns['_data_proxy']

        # 5. 执行 initialize
        print(f"\n策略: {strategy_name}")
        print(f"回测区间: {self.start_date.date()} ~ {self.end_date.date()}")
        print(f"初始资金: {self.initial_capital:,.0f}")
        print("-" * 50)

        context.current_dt = trading_days[0]
        context.previous_date = data_loader.previous_trading_day(trading_days[0])
        try:
            if init_fn:
                init_fn(context)
        except Exception as e:
            self.last_error = f"initialize 失败: {type(e).__name__}: {e}"
            print(self.last_error)
            traceback.print_exc()
            return None

        # ---- 除权事件表 (对齐 PTrade: 分红入账+成本调减+送转股) ----
        dividend_events: dict[str, dict] = {}   # {YYYY-MM-DD: {code: (cash_div, stk_div)}}
        try:
            con = duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1})
            try:
                _div_sql = f"""
                    SELECT ts_code, ex_date, cash_div, stk_div
                    FROM dividend_data
                    WHERE div_proc = '实施'
                      AND ex_date >= '{self.start_date.date()}'
                      AND ex_date <= '{self.end_date.date()}'
                """
                _ddf = con.execute(_div_sql).fetchdf()
            finally:
                con.close()
            # ts_code(.SZ/.SH) 转内存代码口径(.SZ/.SS)
            for _, _r in _ddf.iterrows():
                _code = str(_r['ts_code']).replace('.SH', '.SS')
                _d = pd.Timestamp(_r['ex_date']).strftime('%Y-%m-%d')
                dividend_events.setdefault(_d, {})[_code] = (
                    float(_r['cash_div'] or 0.0), float(_r['stk_div'] or 0.0))
        except Exception as _e:
            print(f"[警告] 除权事件表加载失败: {_e}")
            dividend_events = {}

        # 基准每日收盘序列 (复权口径与个股一致)
        benchmark_series = []
        try:
            _bdf = data_loader._stock_data.get(self.benchmark.replace('.SH', '.SS'))
            if _bdf is not None and not _bdf.empty:
                # 对齐原生 PTrade: 基准收益从【回测开始前一交易日收盘】起算
                _pre = data_loader.previous_trading_day(self.start_date)
                if _pre is not None and (_bdf.index == _pre).any():
                    benchmark_series.append({'date': str(_pre.date()),
                                             'close': round(float(_bdf.loc[_pre, 'close']), 4)})
                for _d, _r in _bdf.iterrows():
                    if self.start_date <= _d <= self.end_date:
                        benchmark_series.append({'date': str(_d.date()), 'close': round(float(_r['close']), 4)})
        except Exception:
            benchmark_series = []

        # 6. 主循环
        daily_values = []   # (date, portfolio_value)
        daily_details = []  # 每日快照: date/value/cash/mv/day_pnl/buy_amt/sell_amt/holdings
        total_days = len(trading_days)

        # 调度回调智能传参: 原生 PTrade 调度回调只传 (context), 策略可能定义 (context) 或 (context, data)
        import inspect as _inspect
        def _call_sched(fn, ctx, proxy):
            try:
                sig = _inspect.signature(fn)
                n_params = len([pa for pa in sig.parameters.values()
                                if pa.default is _inspect.Parameter.empty and pa.kind in
                                (_inspect.Parameter.POSITIONAL_ONLY, _inspect.Parameter.POSITIONAL_OR_KEYWORD)])
                has_var = any(pa.kind in (_inspect.Parameter.VAR_POSITIONAL,) for pa in sig.parameters.values())
            except (TypeError, ValueError):
                n_params, has_var = 2, False
            if has_var or n_params >= 2:
                return fn(ctx, proxy)
            return fn(ctx)

        is_minute = self.frequency != '1d'
        for i, day in enumerate(trading_days):
            context.current_dt = day
            context.previous_date = data_loader.previous_trading_day(day)

            try:
                if bts_fn:
                    bts_fn(context, data_proxy)
            except Exception as e:
                print(f"[{day.date()}] before_trading_start 异常: {e}")

            # ---- 除权日处理 (对齐 PTrade: 现金分红税后入账 + 成本调减 + 送转股) ----
            _ex_divs = dividend_events.get(str(day.date()))
            if _ex_divs:
                for _code, _pos in list(portfolio._positions.items()):
                    if _pos.amount <= 0:
                        continue
                    _ev = _ex_divs.get(_code)
                    if not _ev:
                        continue
                    _cash_div, _stk_div = _ev
                    # 现金分红: 税后20%入账, 成本调减
                    if _cash_div > 0:
                        _after_tax = _cash_div * 0.8
                        portfolio.cash += _pos.amount * _after_tax
                        _pos.cost_basis = max(0.0, _pos.cost_basis - _cash_div * 0.8)
                    # 送转股: 股数增加(每10送stk_div股 → stk_div/10 比率), 成本摊薄
                    if _stk_div > 0:
                        _ratio = _stk_div / 10.0
                        _new_amount = int(_pos.amount * (1 + _ratio))
                        _old_amount = _pos.amount
                        _pos.amount = _new_amount
                        _pos.enable_amount = _new_amount
                        if _new_amount > 0:
                            _pos.cost_basis = _pos.cost_basis * _old_amount / _new_amount

            # 收集当天应触发的任务 (含 daily/weekly/monthly/interval 调度)
            tasks = []
            # 判断当天是否为周期首交易日
            is_week_first = (i == 0 or trading_days[i-1].isocalendar()[1] != day.isocalendar()[1])
            is_month_first = (i == 0 or trading_days[i-1].month != day.month)
            weekday = day.weekday()
            day_of_month = day.day

            for period, trigger, when, fn in api_ns.get('_scheduled_tasks', []):
                should_run = False
                if period == 'daily':
                    should_run = True
                elif period == 'weekly':
                    if trigger is None:
                        should_run = is_week_first
                    else:
                        should_run = ((weekday + 1) == int(trigger))   # 原生语义: 1=周一...5=周五
                elif period == 'monthly':
                    if trigger is None:
                        should_run = is_month_first
                    else:
                        should_run = (day_of_month == int(trigger))
                elif period == 'interval':
                    if trigger is None:
                        should_run = True
                    else:
                        should_run = (i % int(trigger) == 0)
                if should_run:
                    tasks.append((when.hour * 60 + when.minute, fn, period))

            if is_minute:
                # 分钟模式：按分钟 bar 推进 handle_data
                minute_bars = data_loader.minute_bars_for_day(day, self.frequency)
                # 调度任务在当天触发
                for minute, callback, event in sorted(tasks, key=lambda task: task[0]):
                    context.current_dt = day.replace(hour=minute // 60, minute=minute % 60)
                    try:
                        _call_sched(callback, context, data_proxy)
                    except Exception as e:
                        print(f"[{context.current_dt}] {event} 异常: {e}\n" + "".join(traceback.format_exception(type(e), e, e.__traceback__)))
                # 遍历分钟 bar 调 handle_data
                if hd_fn:
                    for bar_ts in minute_bars:
                        context.current_dt = bar_ts
                        try:
                            hd_fn(context, data_proxy)
                        except Exception as e:
                            print(f"[{context.current_dt}] handle_data 异常: {e}\n" + "".join(traceback.format_exception(type(e), e, e.__traceback__)))
                context.current_dt = day.replace(hour=15)
            else:
                if hd_fn:
                    tasks.append((15 * 60, hd_fn, 'handle_data'))
                for minute, callback, event in sorted(tasks, key=lambda task: task[0]):
                    context.current_dt = day.replace(hour=minute // 60, minute=minute % 60)
                    try:
                        _call_sched(callback, context, data_proxy)
                    except Exception as e:
                        print(f"[{context.current_dt}] {event} 异常: {e}\n" + "".join(traceback.format_exception(type(e), e, e.__traceback__)))
                context.current_dt = max(context.current_dt, day.replace(hour=15))

            try:
                if ate_fn:
                    ate_fn(context, data_proxy)
            except Exception as e:
                print(f"[{day.date()}] after_trading_end 异常: {e}")

            # ---- 每日快照 (对齐 PTrade 回测详情) ----
            pv = portfolio.portfolio_value
            daily_values.append((day, pv))
            # 持仓市值 + 当日买卖额
            mv = 0.0
            for _c, _p in portfolio._positions.items():
                if _p.amount > 0:
                    mv += _p.amount * data_loader.get_price(_c, day)
            day_buys = sum(t.price * t.amount for t in trades
                           if t.amount > 0 and t.dt.date() == day.date())
            day_sells = sum(-t.price * t.amount for t in trades
                            if t.amount < 0 and t.dt.date() == day.date())
            # 当日盈亏 = 今日净值 - 昨日净值
            day_pnl = pv - daily_values[-2][1] if len(daily_values) > 1 else pv - self.initial_capital
            # 持仓明细 (每日记录, 供前端"每日持仓"展示)
            holdings = []
            for _c, _p in portfolio._positions.items():
                if _p.amount > 0:
                    _px = data_loader.get_price(_c, day)
                    holdings.append({
                        'code': _c, 'amount': _p.amount, 'price': round(float(_px), 4),
                        'cost': round(float(_p.cost_basis), 4),
                        'mv': round(_p.amount * _px, 2),
                        'pnl': round(_p.amount * (_px - _p.cost_basis), 2),
                    })
            daily_details.append({
                'date': str(day.date()), 'value': round(float(pv), 2),
                'cash': round(float(portfolio.cash), 2), 'mv': round(float(mv), 2),
                'day_pnl': round(float(day_pnl), 2),
                'buy_amt': round(float(day_buys), 2), 'sell_amt': round(float(day_sells), 2),
                'holdings': holdings,
            })


            # 进度
            if (i + 1) % 50 == 0 or (i + 1) == total_days:
                pct = (i + 1) / total_days * 100
                print(f"  进度: {i+1}/{total_days} ({pct:.0f}%) "
                      f"净值: {portfolio.portfolio_value:,.0f}")

        # 7. 生成报告
        report = generate_report(
            daily_values=daily_values,
            starting_cash=self.initial_capital,
            trades=trades,
            benchmark_code=self.benchmark,
            data_loader=data_loader,
            trading_days=trading_days,
        )

        print("\n" + "=" * 50)
        print("回测完成!")
        print(report)

        # 结构化结果（供后端/客户端消费）
        try:
            self.last_result = {
                'strategy': strategy_name,
                'start_date': str(self.start_date.date()),
                'end_date': str(self.end_date.date()),
                'initial_capital': self.initial_capital,
                'final_value': daily_values[-1][1] if daily_values else self.initial_capital,
                'daily_values': [
                    {'date': str(d.date()), 'value': round(float(v), 4)}
                    for d, v in daily_values
                ],
                'trades': [
                    {
                        'id': t.id, 'stock': t.stock, 'amount': t.amount,
                        'price': round(float(t.price), 4),
                        'commission': round(float(t.commission), 4),
                        'fee_total': round(float(getattr(t, 'fee_total', 0) or 0), 4),
                        'open_close': getattr(t, 'open_close', '') or '',
                        'pnl': round(float(getattr(t, 'pnl', 0) or 0), 2),
                        'hold_days': getattr(t, 'hold_days', None),
                        'dt': str(t.dt),
                    }
                    for t in trades
                ],
                'daily_details': daily_details,
                'benchmark_series': benchmark_series,
                'report_text': report,
            }
            # 从报告文本解析关键指标（保持 generate_report 单一事实来源）
            # 全指标 (对齐 PTrade), 并合并旧字段名保持前端兼容
            _m = compute_metrics(daily_values, self.initial_capital, trades, benchmark_series)
            _legacy = _parse_report_metrics(report, self.initial_capital)
            _m.update({
                'total_return_pct': _m.get('total_return'),
                'annual_return_pct': _m.get('annual_return'),
                'max_drawdown_pct': _m.get('max_drawdown'),
                'win_rate_pct': _m.get('win_rate'),
                'n_trades': _legacy.get('n_trades', _m.get('n_trades')),
                'sharpe': _m.get('sharpe'),
            })
            self.last_result['metrics'] = _m
        except Exception as e:
            print(f"[警告] 结构化结果组装失败: {e}")
        return report


def _parse_report_metrics(report: str, initial_capital: float) -> dict:
    """从 generate_report 的人类可读文本解析关键绩效指标。"""
    import re
    m = {}
    def grab(pattern, key, cast=float):
        mm = re.search(pattern, report)
        if mm:
            try:
                m[key] = cast(mm.group(1).replace('%', '').replace(',', ''))
            except Exception:
                pass
    grab(r'(?:总收益|总收益率)\s*[:：]?\s*([-+\d.]+%)', 'total_return_pct')
    grab(r'(?:年化收益|年化收益率)\s*[:：]?\s*([-+\d.]+%)', 'annual_return_pct')
    grab(r'(?:最大回撤)\s*[:：]?\s*([-+\d.]+%)', 'max_drawdown_pct')
    grab(r'Sharpe\s*[:：]?\s*([-+\d.]+)', 'sharpe')
    grab(r'(?:交易次数|总交易次数)\s*[:：]?\s*(\d+)', 'n_trades', int)
    grab(r'胜率\s*[:：]?\s*([-+\d.]+%)', 'win_rate_pct')
    return m
