"""
MiniPTrade 绩效报告生成
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .data_loader import DataLoader


def generate_report(
    daily_values: list[tuple],       # [(date, portfolio_value), ...]
    starting_cash: float,
    trades: list,
    benchmark_code: str = '000300.SS',
    data_loader: DataLoader | None = None,
    trading_days: list[pd.Timestamp] | None = None,
) -> str:
    if not daily_values:
        return "无回测数据"

    dates = [d for d, _ in daily_values]
    values = [v for _, v in daily_values]
    final_value = values[-1]

    # 总收益率
    total_return = (final_value - starting_cash) / starting_cash

    # 年化收益率
    n_days = len(daily_values)
    if n_days > 1:
        annual_return = (1 + total_return) ** (252 / n_days) - 1
    else:
        annual_return = 0.0

    # 最大回撤
    peak = starting_cash
    max_drawdown = 0.0
    for v in values:
        if v > peak:
            peak = v
        dd = (peak - v) / peak
        if dd > max_drawdown:
            max_drawdown = dd

    # 日收益率序列
    daily_returns = []
    for i in range(1, len(values)):
        if values[i - 1] > 0:
            daily_returns.append(values[i] / values[i - 1] - 1)
        else:
            daily_returns.append(0.0)

    # Sharpe ratio (无风险利率取 0)
    if daily_returns and np.std(daily_returns) > 0:
        sharpe = np.mean(daily_returns) / np.std(daily_returns) * np.sqrt(252)
    else:
        sharpe = 0.0

    # 交易统计
    n_trades = len(trades)
    n_buy = sum(1 for t in trades if t.amount > 0)
    n_sell = sum(1 for t in trades if t.amount < 0)
    total_commission = sum(t.commission for t in trades)

    # 胜率
    # 简化: 看每次卖出的盈亏
    sell_trades = [t for t in trades if t.amount < 0]
    if sell_trades:
        wins = sum(1 for t in sell_trades if t.price > 0)
        win_rate = wins / len(sell_trades) * 100
    else:
        win_rate = 0.0

    # 基准收益 (如果有数据)
    bench_return = None
    if data_loader and trading_days:
        bench_start = data_loader.get_price(benchmark_code, trading_days[0])
        bench_end = data_loader.get_price(benchmark_code, trading_days[-1])
        if bench_start > 0 and bench_end > 0:
            bench_return = (bench_end - bench_start) / bench_start

    # 格式化输出
    lines = [
        f"初始资金: {starting_cash:>14,.2f}",
        f"最终净值: {final_value:>14,.2f}",
        f"总收益:   {total_return:>13.2%}",
        f"年化收益: {annual_return:>13.2%}",
        f"最大回撤: {max_drawdown:>13.2%}",
        f"Sharpe:   {sharpe:>13.2f}",
        "",
        f"交易次数: {n_trades} (买{n_buy} / 卖{n_sell})",
        f"总佣金:   {total_commission:>14,.2f}",
        f"胜率:     {win_rate:>13.1f}%",
    ]
    if bench_return is not None:
        lines.append(f"基准收益: {bench_return:>13.2%}")
        excess = total_return - bench_return
        lines.append(f"超额收益: {excess:>13.2%}")

    return "\n".join(lines)


def compute_metrics(
    daily_values: list[tuple],
    starting_cash: float,
    trades: list,
    benchmark_series: list | None = None,
) -> dict:
    """结构化全指标 (对齐 PTrade 回测详情指标区)。

    返回 metrics dict: 策略收益/年化/回撤/胜率/盈亏比/盈亏次数/持仓时长 +
    基准收益/基准年化/Alpha/Beta/Sharpe/Sortino/信息比率/年化超额/日胜率/交易胜率。
    """
    import numpy as _np

    if not daily_values:
        return {}
    dates = [d for d, _ in daily_values]
    values = [float(v) for _, v in daily_values]
    final_value = values[-1]
    n_days = len(values)

    total_return = (final_value - starting_cash) / starting_cash
    annual_return = (1 + total_return) ** (252 / n_days) - 1 if n_days > 1 else 0.0

    # 回撤
    peak = starting_cash
    max_drawdown = 0.0
    for v in values:
        if v > peak:
            peak = v
        dd = (peak - v) / peak
        if dd > max_drawdown:
            max_drawdown = dd

    # 日收益率
    rets = _np.array([values[i] / values[i-1] - 1 for i in range(1, n_days) if values[i-1] > 0] or [0.0])
    # 日盈亏
    day_pnls = [values[0] - starting_cash] + [values[i] - values[i-1] for i in range(1, n_days)]

    sharpe = float(_np.mean(rets) / _np.std(rets) * _np.sqrt(252)) if _np.std(rets) > 0 else 0.0
    # Sortino: 下行波动率
    downside = rets[rets < 0]
    sortino = float(_np.mean(rets) / _np.std(downside) * _np.sqrt(252)) if len(downside) > 1 and _np.std(downside) > 0 else 0.0

    # 日胜率: 对齐原生 PTrade = 超额日胜率 (策略日收益 > 基准日收益 的天数占比)
    # 基准无数据时退化为 日盈亏>0 天数占比
    day_win = float(sum(1 for p in day_pnls if p > 0) / len(day_pnls) * 100) if day_pnls else 0.0
    if benchmark_series and len(benchmark_series) >= 2:
        _bdates = [str(x['date']) for x in benchmark_series]
        _bcloses = [float(x['close']) for x in benchmark_series]
        _bmap = dict(zip(_bdates, _bcloses))
        _prev = _bcloses[0]  # 首元素=回测前一日(基准起算日)
        _excess_win = 0
        _excess_days = 0
        for i, (_d, _v) in enumerate(zip(dates, values)):
            _ds = str(_d)[:10] if not isinstance(_d, str) else _d
            _bc = _bmap.get(_ds)
            if _bc and _prev:
                _bd = _bc / _prev - 1
                _pv = _v - day_pnls[i] if i < len(day_pnls) else _v
                _sd = day_pnls[i] / _pv if _pv > 0 else 0.0
                _excess_days += 1
                if _sd > _bd:
                    _excess_win += 1
                _prev = _bc
        if _excess_days:
            day_win = round(_excess_win / _excess_days * 100, 2)

    # 基准指标
    bench_total = bench_annual = None
    bench_rets = None
    alpha = beta = info_ratio = annual_excess = None
    if benchmark_series:
        bcloses = [float(x['close']) for x in benchmark_series]
        if len(bcloses) > 1 and bcloses[0] > 0:
            bench_total = bcloses[-1] / bcloses[0] - 1
            bench_annual = (1 + bench_total) ** (252 / max(1, len(bcloses) - 1)) - 1
            # 对齐长度 (基准可能比组合少首日)
            m = min(len(rets), len(bcloses) - 1)
            br = _np.array([bcloses[i] / bcloses[i-1] - 1 for i in range(1, len(bcloses))])
            br = br[-m:] if len(br) > m else br
            pr = rets[-m:] if len(rets) > m else rets
            if len(br) > 2 and _np.var(br) > 0:
                cov = _np.cov(pr, br)
                beta = float(cov[0, 1] / cov[1, 1])
                alpha = float(_np.mean(pr) - beta * _np.mean(br)) * 252  # 年化
            bench_var = _np.var(br)
            if bench_var > 0:
                active = pr - br
                info_ratio = float(_np.mean(active) / _np.std(active) * _np.sqrt(252)) if _np.std(active) > 0 else 0.0
            # 几何口径 (对齐原生 PTrade): 超额=(1+策略)/(1+基准)-1, 年化超额=(1+策略年化)/(1+基准年化)-1
            excess_return = (1 + total_return) / (1 + bench_total) - 1
            if annual_return is not None and bench_annual:
                annual_excess = (1 + annual_return) / (1 + bench_annual) - 1

    # 交易统计 (对齐 PTrade: 盈利次数/亏损次数/盈亏比/持仓时长/交易胜率)
    closed = [t for t in trades if getattr(t, 'open_close', '') == '平']
    wins = [t for t in closed if getattr(t, 'pnl', 0) > 0]
    losses = [t for t in closed if getattr(t, 'pnl', 0) <= 0]
    win_rate = len(wins) / len(closed) * 100 if closed else 0.0
    avg_win = sum(t.pnl for t in wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(t.pnl for t in losses) / len(losses)) if losses else 0.0
    pl_ratio = avg_win / avg_loss if avg_loss > 0 else None
    hold_list = [t.hold_days for t in closed if getattr(t, 'hold_days', None) is not None]
    avg_hold = sum(hold_list) / len(hold_list) if hold_list else None

    return {
        'total_return': round(total_return * 100, 2),           # %
        'annual_return': round(annual_return * 100, 2),         # %
        'max_drawdown': round(max_drawdown * 100, 2),           # %
        'sharpe': round(sharpe, 2),
        'sortino': round(sortino, 2),
        'day_win_rate': round(day_win, 2),                      # %
        'final_value': round(final_value, 2),
        'benchmark_return': round(bench_total * 100, 2) if bench_total is not None else None,
        'benchmark_annual': round(bench_annual * 100, 2) if bench_annual is not None else None,
        'alpha': round(alpha, 2) if alpha is not None else None,
        'beta': round(beta, 2) if beta is not None else None,
        'info_ratio': round(info_ratio, 2) if info_ratio is not None else None,
        'annual_excess': round(annual_excess * 100, 2) if annual_excess is not None else None,
        'excess_return': round(excess_return * 100, 2) if excess_return is not None else None,
        'n_trades': len(trades),
        'n_closed': len(closed),
        'win_rate': round(win_rate, 2),                         # 交易胜率 %
        'n_win': len(wins),
        'n_loss': len(losses),
        'pl_ratio': round(pl_ratio, 2) if pl_ratio is not None else None,
        'avg_hold_days': round(avg_hold, 1) if avg_hold is not None else None,
    }
