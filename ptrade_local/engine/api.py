"""
MiniPTrade PTrade API 兼容层 — 注入策略命名空间
"""
from __future__ import annotations

import types
from datetime import time as clock_time

import pandas as pd

from .context import Context, Portfolio
from .data_loader import DataLoader


class _Logger:
    def info(self, msg):
        print(f"[INFO] {msg}")

    def warning(self, msg):
        print(f"[WARN] {msg}")

    def error(self, msg):
        print(f"[ERROR] {msg}")


class _StockData:
    def __init__(self, code: str, data_loader: DataLoader, dt: pd.Timestamp):
        self._code = code
        self._dl = data_loader
        self._dt = dt

    @property
    def last(self) -> float:
        return self._dl.get_price(self._code, self._dt)


    def __getattr__(self, name):
        bar = self._dl.get_bar(self._code, self._dt)
        if name == 'last_price':
            return bar['close']
        if name == 'paused':
            return bar['volume'] == 0
        if name == 'name':
            info = self._dl.get_stock_info()
            return (info.get(self._code) or {}).get('name', '')
        if name == 'is_st':
            return self._dl.get_st_status([self._code]).get(self._code, False)
        if name == 'high_limit':
            return bar.get('high_limit', 999999.0)
        if name == 'low_limit':
            return bar.get('low_limit', 0.0)
        if name in bar:
            return bar[name]
        raise AttributeError(name)


class _DataProxy:
    """data[security] 返回 _StockData 对象, 支持 .last 获取当前价"""
    def __init__(self, data_loader: DataLoader, get_dt):
        self._dl = data_loader
        self._get_dt = get_dt

    def __getitem__(self, key: str) -> _StockData:
        return _StockData(key, self._dl, self._get_dt())


class _TradeRecord:
    __slots__ = ('id', 'stock', 'amount', 'price', 'commission', 'dt',
                 'fee_total', 'open_close', 'pnl', 'hold_days')

    def __init__(self, tid, stock, amount, price, commission, dt,
                 fee_total=0.0, open_close='', pnl=0.0, hold_days=None):
        self.id = tid
        self.stock = stock
        self.amount = amount
        self.price = price
        self.commission = commission
        self.dt = dt
        self.fee_total = fee_total        # 该笔总费用(佣金+印花税+过户费)
        self.open_close = open_close      # '开'(建仓后首次买) / '平'(清仓卖出) / ''(加仓/减仓)
        self.pnl = pnl                    # 卖出时相对 FIFO 成本的盈亏(含费用)
        self.hold_days = hold_days        # 卖出时 FIFO 对应买入持有天数


# ======================================================================
# 工厂函数
# ======================================================================
def create_api_namespace(
    context: Context,
    portfolio: Portfolio,
    data_loader: DataLoader,
    trading_days: list[pd.Timestamp],
    all_stock_codes: list[str],
    strict_mode: bool = False,
) -> tuple[dict, list[_TradeRecord]]:
    """strict_mode=True 时按原生 PTrade 行为严格校验:
    - 代码后缀必须 .SS/.SZ (.SH 报错, 与原生一致)
    - run_daily/weekly/monthly 首参必须 context 且 day/weekday 必传
    - set_benchmark 拒绝 .SH
    """
    """
    返回 (api_dict, trades_list)
    api_dict: {name: callable} 注入到策略命名空间
    trades_list: 可变列表，记录所有成交
    """
    _STRICT = [bool(strict_mode)]   # 可变闭包开关

    def _strict_check_code(security: str, api_name: str):
        """严格模式: 代码后缀必须 .SS/.SZ (原生 PTrade 不识别 .SH)"""
        if not _STRICT[0]:
            return
        if not isinstance(security, str) or not security.endswith(('.SS', '.SZ')):
            raise ValueError(
                f"[严格模式/原生对齐] {api_name}({security!r}): "
                f"原生 PTrade 不识别该代码后缀, 沪市须 .SS 深市须 .SZ")

    def _strict_check_benchmark(code: str):
        if not _STRICT[0]:
            return
        if not isinstance(code, str) or code.endswith('.SH'):
            raise ValueError(
                f"[严格模式/原生对齐] set_benchmark({code!r}): "
                f"原生 PTrade 无法获取 .SH 数据, 设置基准失败; 请用 .SS (如 000300.SS)")

    trades: list[_TradeRecord] = []
    _fifo_lots: dict[str, list] = {}   # {code: [[dt, shares, cost_per_share], ...]} FIFO 持仓批次
    _daily_mode = [False]              # 日线回测模式: 成交撮合时间戳统一归到当日 15:00 (对齐原生 PTrade)
    _trade_id_counter = [0]
    _benchmark_code = ['000300.SS']
    _slippage = [0.0]
    _fixed_slippage = [0.0]      # 固定滑点(元)
    _limit_mode = ['UNLIMITED']  # 涨跌停模式: UNLIMITED/LIMIT
    # 佣金组件（与 PTrade set_commission 关键字参数对齐）
    _commission_rate = [0.00034875]   # 佣金费率(实测原生PTrade 138笔反推: 万3.4875, 规费含内)
    _min_commission = [5.0]           # 最低佣金（元）
    _stamp_duty_rate = [0.001]        # 印花税（仅卖出，千1）
    _transfer_fee_rate = [0.0]        # 过户费(实测原生PTrade未单独收取)

    def _current_dt() -> pd.Timestamp:
        return context.current_dt

    def _trade_dt() -> pd.Timestamp:
        """成交撮合时间戳: 日线回测下对齐原生 PTrade, 统一归到当日 15:00 (收盘 bar)"""
        dt = context.current_dt
        if _daily_mode[0]:
            return dt.normalize() + pd.Timedelta(hours=15)
        return dt

    # ------------------------------------------------------------------
    # 内部: 计算手续费（佣金+印花税+过户费），与 PTrade 规则一致
    # ------------------------------------------------------------------
    def _calc_fees(turnover: float, direction: str) -> tuple[float, float, float, float]:
        """
        返回 (total_fee, commission, stamp_duty, transfer_fee)
        - turnover: 成交金额
        - direction: 'BUY' / 'SELL'
        - 佣金: max(min_commission, turnover * commission_rate)
        - 印花税: 卖出千1，买入0
        - 过户费: 双向万0.1
        """
        turnover = max(0.0, float(turnover))
        commission = max(_min_commission[0], turnover * _commission_rate[0])
        stamp_duty = turnover * _stamp_duty_rate[0] if direction == 'SELL' else 0.0
        transfer_fee = turnover * _transfer_fee_rate[0]
        return commission + stamp_duty + transfer_fee, commission, stamp_duty, transfer_fee

    # ------------------------------------------------------------------
    # 内部: 执行一笔交易（按 PTrade 费用规则计费）
    # ------------------------------------------------------------------
    def _execute_trade(security: str, amount: int) -> int | None:
        if amount == 0:
            return None

        dt = _trade_dt()
        bar = data_loader.get_bar(security, dt)
        close_price = bar.get('close', 0.0)
        if close_price <= 0:
            return None

        if amount > 0:
            # 买入
            if _fixed_slippage[0] > 0:
                exec_price = close_price + _fixed_slippage[0]
            else:
                exec_price = close_price * (1 + _slippage[0] / 2)   # 原生语义: 滑点为总价差, 买卖各偏移一半
            if _limit_mode[0] != 'UNLIMITED' and exec_price > bar.get('high_limit', 999999):
                return None
            shares = amount
            # 科创板(688): 最低申报200股
            if shares < 200 and security.split('.')[0].startswith('688'):
                print(f"[WARNING] [{dt}] {security} 科创板单笔申报数量应不小于200股, 委托取消")
                return None
            cost = exec_price * shares
            total_fee, commission, _, transfer_fee = _calc_fees(cost, 'BUY')
            total_cost = cost + total_fee
            if total_cost > portfolio.cash:
                print(f"[WARNING] [{dt}] {security} 现金不足 (需 {{:,.2f}}, 可用 {{:,.2f}}), 委托取消".format(total_cost, portfolio.cash))
                return None
            portfolio.cash -= total_cost
            pos = portfolio.get_position(security)
            was_empty = pos.amount <= 0
            old_total = pos.amount * pos.cost_basis
            pos.amount += shares
            # 成本价 = (旧成本 + 买入成交额) / 总股数（不含费用，与 PTrade 一致）
            pos.cost_basis = (old_total + cost) / pos.amount if pos.amount > 0 else 0.0
            pos.enable_amount = pos.amount
            # FIFO 持仓队列: 记录 (日期, 股数, 含费成本)
            fifo = _fifo_lots.setdefault(security, [])
            fifo.append([dt, shares, exec_price + (total_fee / shares if shares else 0)])
            _trade_id_counter[0] += 1
            tid = _trade_id_counter[0]
            trades.append(_TradeRecord(
                tid, security, amount, exec_price, commission, dt,
                fee_total=total_fee,
                open_close='开' if was_empty else '',
            ))
            return tid
        else:
            # 卖出
            sell_shares = -amount
            pos = portfolio.get_position(security)
            if pos.amount < sell_shares:
                print(f"[WARNING] [{dt}] {security} 持仓不足 (需卖{sell_shares}, 持有{pos.amount}), 委托取消")
                return None
            if _fixed_slippage[0] > 0:
                exec_price = close_price - _fixed_slippage[0]
            else:
                exec_price = close_price * (1 - _slippage[0] / 2)   # 原生语义: 滑点为总价差, 买卖各偏移一半
            if _limit_mode[0] != 'UNLIMITED' and exec_price < bar.get('low_limit', 0):
                return None
            revenue = exec_price * sell_shares
            total_fee, commission, stamp_duty, transfer_fee = _calc_fees(revenue, 'SELL')
            portfolio.cash += revenue - total_fee
            pos.amount -= sell_shares
            pos.enable_amount = pos.amount
            if pos.amount == 0:
                pos.cost_basis = 0.0
            # FIFO 撮合: 计算平仓盈亏与持有天数
            fifo = _fifo_lots.setdefault(security, [])
            remaining = sell_shares
            cost_sum = 0.0
            first_buy_dt = None
            while remaining > 0 and fifo:
                lot = fifo[0]
                take = min(remaining, lot[1])
                buy_cost_per = lot[2]
                cost_sum += take * buy_cost_per
                if first_buy_dt is None:
                    first_buy_dt = lot[0]
                lot[1] -= take
                remaining -= take
                if lot[1] <= 0:
                    fifo.pop(0)
            pnl = (revenue - total_fee) - cost_sum
            hold_days = None
            if first_buy_dt is not None:
                hold_days = max(0, (dt - first_buy_dt).days)
            cleared = pos.amount == 0
            _trade_id_counter[0] += 1
            tid = _trade_id_counter[0]
            trades.append(_TradeRecord(
                tid, security, amount, exec_price, commission, dt,
                fee_total=total_fee,
                open_close='平' if cleared else '',
                pnl=pnl,
                hold_days=hold_days,
            ))
            return tid

    # ------------------------------------------------------------------
    # 数据 API
    # ------------------------------------------------------------------
    def get_history(count, frequency='1d', field=None, security_list=None,
                    fq=None, include=False, fill='nan', is_dict=False):
        if _STRICT[0]:
            secs = security_list if isinstance(security_list, (list, tuple)) else [security_list]
            for _s in secs:
                if isinstance(_s, str):
                    _strict_check_code(_s, 'get_history')
        return _history(security_list, frequency, field, _current_dt(),
                        count=count, include=include, is_dict=is_dict)

    def _history(securities, frequency, fields, end, *, start=None, count=None,
                 include=True, is_dict=False):
        if frequency not in ('1d', '1m', '5m', '15m', '30m', '60m'):
            raise NotImplementedError(f"Unsupported history frequency: {frequency}")
        if count is not None and count <= 0:
            raise ValueError("count must be positive")
        if fields is None:
            fields = ['open', 'high', 'low', 'close', 'volume', 'amount']
        fields = [fields] if isinstance(fields, str) else list(fields)
        codes = ([securities] if isinstance(securities, str)
                 else list(all_stock_codes if securities is None else securities))
        if frequency == '1d':
            # 批量(>1只, 多字段)且无需 start 回补时, 用向量化批量方法(大幅提速)
            if len(codes) > 1 and start is None and len(fields) > 1:
                return data_loader.get_history_batch(codes, fields, end, count, include)
            frames = {
                code: data_loader.get_history_window(code, fields, end, start, count, include)
                for code in codes
            }
        else:
            frames = {
                code: data_loader.get_minute_history(code, fields, end, start, count, include, frequency)
                for code in codes
            }
        if is_dict:
            return frames
        if len(codes) == 1:
            return frames[codes[0]]
        if not frames:
            if len(fields) == 1:
                return pd.DataFrame(columns=codes)
            return pd.DataFrame(columns=['code', *fields])
        if len(fields) == 1:
            # 宽表：单字段多股票 → 列=股票代码，行=日期（对齐 PTrade/SimTradeDesk 标准）
            return pd.concat({code: frame[fields[0]] for code, frame in frames.items()}, axis=1)
        return pd.concat([frame.assign(code=code) for code, frame in frames.items()])

    def get_fundamentals(security_list, table, fields, date=None,
                         start_year=None, end_year=None,
                         report_types=None, date_type=None,
                         merge_type=None, is_dataframe=None):
        if any(value is not None for value in
               (start_year, end_year, report_types, date_type, merge_type)):
            raise NotImplementedError("Historical financial report options are unsupported")
        codes = [security_list] if isinstance(security_list, str) else list(security_list)
        as_of = context.previous_date if date is None else pd.Timestamp(str(date))
        if as_of is None:
            raise ValueError("No previous trading date is available")
        if as_of > _current_dt().normalize():
            raise ValueError("Fundamentals date is after the simulation date")
        return data_loader.get_fundamentals(codes, table, fields, as_of)

    def get_index_stocks(index_code, date=None):
        as_of = _current_dt().normalize() if date is None else pd.Timestamp(str(date))
        if as_of > _current_dt().normalize():
            raise ValueError("Index membership date is after the simulation date")
        return data_loader.get_index_stocks(index_code, as_of)

    def get_Ashares(date=None):
        return list(all_stock_codes)
    def get_limit_up_stocks(date=None):
        """返回指定日期收盘涨停的股票列表(基于 high_limit 精确判断, 排除北交所)。

        用一次性构建的涨停字典 O(1) 查表, 替代逐只 get_history 全市场扫描, 大幅提速。
        date 缺省用当前回测日。
        """
        as_of = _current_dt().normalize() if date is None else pd.Timestamp(str(date)).normalize()
        lut = data_loader.get_limit_up_map(exclude_bj=True)
        return list(lut.get(as_of, []))


    def get_stock_status(security_list, status_type='ST'):
        codes = [security_list] if isinstance(security_list, str) else list(security_list)
        if status_type.upper() == 'ST':
            return data_loader.get_st_status(codes)
        return {code: False for code in codes}

    def get_industry_for_stocks(stock_list, date=None):
        """返回 {code: industry}。从 stock_basic 行业字段读取。"""
        codes = [stock_list] if isinstance(stock_list, str) else list(stock_list)
        industry_map = data_loader.get_industry_map()
        result = {}
        for code in codes:
            # 归一化: .SH -> .SS (miniptrade 内部统一用 .SS)
            norm = code.replace('.SH', '.SS')
            result[code] = industry_map.get(norm, '')
        return result

    def get_instruments(security_list=None):
        """返回证券基础信息。security_list 为 None 时返回全部。
        单只返回 dict，列表返回 {code: info}。"""
        info = data_loader.get_stock_info()
        if security_list is None:
            return info
        if isinstance(security_list, str):
            return info.get(security_list, {})
        return {code: info.get(code, {}) for code in security_list}

    def get_previous_trading_date(date=None):
        """返回指定日期的前一交易日。date 为 None 时用当前模拟日期。"""
        day = _current_dt().normalize() if date is None else pd.Timestamp(str(date))
        return data_loader.previous_trading_day(day)

    def get_next_trading_date(date=None):
        """返回指定日期的下一交易日。"""
        day = _current_dt().normalize() if date is None else pd.Timestamp(str(date))
        return data_loader.next_trading_day(day)

    def get_trading_dates(start_date=None, end_date=None):
        """返回交易日列表。"""
        return data_loader.get_trading_dates(start_date, end_date)

    def get_trade_days(start_date=None, end_date=None):
        """原生 PTrade: 返回交易日列表(别名 get_trading_dates)。"""
        return data_loader.get_trading_dates(start_date, end_date)

    def get_all_trades_days(start_date=None, end_date=None):
        """原生 PTrade: 返回全部交易日列表(含未来, 回测内用当前区间)。"""
        start = _current_dt().normalize() if start_date is None else pd.Timestamp(str(start_date))
        end = _current_dt().normalize() if end_date is None else pd.Timestamp(str(end_date))
        return data_loader.get_trading_dates(start, end)

    def get_trading_day(date=None):
        """原生 PTrade: 返回指定日期所在交易日(无则返回最近一个)。"""
        day = _current_dt().normalize() if date is None else pd.Timestamp(str(date))
        return data_loader.previous_trading_day(day) if day not in data_loader.get_trading_dates(None, None) else day

    def get_trading_day_by_date(date):
        """原生 PTrade: 返回指定日期对应的交易日(无则 None)。"""
        day = pd.Timestamp(str(date)).normalize()
        tds = data_loader.get_trading_dates(None, None)
        return day if day in tds else None

    def get_frequency():
        """原生 PTrade: 返回当前回测频率。本地引擎按日线回测, 返回 '1d'。"""
        return getattr(_current_dt, '_freq', '1d')

    def get_industry_stocks(industry, date=None):
        """原生 PTrade: 返回某行业成分股列表。industry: 行业名或代码。"""
        imap = data_loader.get_industry_map()
        return [c for c, ind in imap.items() if ind == industry]

    def get_ipo_stocks(date=None):
        """原生 PTrade: 返回上市时间小于60个自然日的股票(次新股)。"""
        info = data_loader.get_stock_info()
        day = _current_dt().normalize() if date is None else pd.Timestamp(str(date))
        out = []
        for code, d in info.items():
            ld = d.get('list_date')
            if ld and isinstance(ld, str):
                try:
                    if (day - pd.Timestamp(ld).normalize()).days <= 60:
                        out.append(code)
                except Exception:
                    pass
        return out

    def filter_stock_by_status(stock_list, status_list, date=None):
        """原生 PTrade: 按状态过滤股票。status: 'ST' 或 ['ST','暂停'] 等。"""
        codes = [stock_list] if isinstance(stock_list, str) else list(stock_list)
        if not status_list:
            return codes
        st = data_loader.get_st_status(codes)
        status_list = [status_list] if isinstance(status_list, str) else status_list
        if any(s and 'ST' in str(s).upper() for s in status_list):
            return [c for c in codes if not st.get(c, False)]
        return codes

    def get_current_kline_count(security, frequency='1d'):
        """原生 PTrade: 返回当前K线数量(近似)。"""
        return len(data_loader.get_history_window(security, ['close'], _current_dt(), count=2000))

    def order_market(security, amount):
        """原生 PTrade: 市价单(本地按现价成交)。amount 股数。"""
        _strict_check_code(security, 'order_market')
        return _execute_trade(security, int(amount))


    def get_mtss_data(security, start_date=None, end_date=None):
        """返回两融数据。security 单只。
        end_date 默认取当前模拟日期(防止未来数据泄露)。"""
        end = _current_dt().normalize() if end_date is None else pd.Timestamp(str(end_date))
        if end > _current_dt().normalize():
            end = _current_dt().normalize()
        return data_loader.get_margin_data(security, start_date, end)

    def get_lb_rb_data(security, start_date=None, end_date=None):
        """返回龙虎榜数据。
        注意:当前数据源(玉湖)无龙虎榜表,返回空 DataFrame。
        如需龙虎榜数据,需接入 akshare/东财等外部源。
        """
        import pandas as _pd
        return _pd.DataFrame()

    def get_price(security, start_date=None, end_date=None, frequency='1d',
                  fields=None, skip_paused=True, fq='pre', count=None, is_dict=False):
        dt = _current_dt() if frequency != '1d' else _current_dt().normalize()
        if start_date is not None and count is not None:
            raise ValueError("start_date and count are mutually exclusive")
        if frequency != '1d' or any(value is not None for value in (start_date, end_date, count)) or is_dict:
            end = dt if end_date is None else min(pd.Timestamp(str(end_date)), dt)
            start = pd.Timestamp(str(start_date)) if start_date is not None else None
            return _history(security, frequency, fields, end,
                            start=start, count=count, is_dict=is_dict)
        bar = data_loader.get_bar(security, dt)
        if not fields:
            return bar.get('close', 0.0)
        if isinstance(fields, str):
            return bar.get(fields, 0.0)
        return {f: bar.get(f, 0.0) for f in fields}

    # ------------------------------------------------------------------
    # 交易 API
    # ------------------------------------------------------------------
    def get_current_data(code=None, fields=None):
        if code is None:
            # 原生 PTrade 语义: 无参返回全市场 {code: snapshot} 快照 dict
            return {c: data_proxy[c] for c in all_stock_codes}
        snapshot = data_proxy[code]
        if fields is None:
            return snapshot
        if isinstance(fields, str):
            return getattr(snapshot, fields)
        return {field: getattr(snapshot, field) for field in fields}

    def order(security, amount):
        _strict_check_code(security, 'order')
        return _execute_trade(security, int(amount))

    def order_target(security, amount):
        _strict_check_code(security, 'order_target')
        pos = portfolio.get_position(security)
        delta = int(amount) - pos.amount
        if delta != 0:
            return _execute_trade(security, delta)
        return None

    def order_value(security, value):
        if value == 0:
            return None
        _strict_check_code(security, 'order_value')
        dt = _trade_dt()
        close = data_loader.get_price(security, dt)
        if close <= 0:
            print(f"[WARNING] [{dt}] {security} 无行情数据, 委托取消")
            return None
        if value > 0:
            exec_price = close + _fixed_slippage[0] if _fixed_slippage[0] > 0 else close * (1 + _slippage[0] / 2)
            shares = int(value / exec_price / 100) * 100
            # 科创板(688): 最低申报200股
            if shares > 0 and shares < 200 and security.split('.')[0].startswith('688'):
                print(f"[WARNING] [{dt}] {security} 科创板单笔申报数量应不小于200股, 委托取消")
                return None
            if shares <= 0:
                print(f"[WARNING] [{dt}] 资金 {{:,.0f}} 不足以买入一手 {{}} (股价 {{:.2f}}), 委托数量为0, 委托取消".format(value, security, close))
                return None
            return _execute_trade(security, shares)
        else:
            exec_price = close - _fixed_slippage[0] if _fixed_slippage[0] > 0 else close * (1 - _slippage[0])
            shares = int(abs(value) / exec_price / 100) * 100
            if shares <= 0:
                return None
            pos = portfolio.get_position(security)
            shares = min(shares, pos.amount)
            if shares <= 0:
                return None
            return _execute_trade(security, -shares)

    def order_target_value(security, value):
        dt = _current_dt()
        close = data_loader.get_price(security, dt)
        if close <= 0:
            return None
        pos = portfolio.get_position(security)
        current_value = pos.amount * close
        delta_value = value - current_value
        if abs(delta_value) < close * 100:
            return None
        if delta_value > 0:
            return order_value(security, delta_value)
        else:
            return order_value(security, delta_value)

    def order_shares(security, shares):
        """按股数下单。shares>0 买入，<0 卖出。"""
        return _execute_trade(security, int(shares))

    def order_lots(security, lots):
        """按手数下单（1 手 = 100 股）。lots>0 买入，<0 卖出。"""
        return _execute_trade(security, int(lots) * 100)


    def set_yesterday_position(pos_list):
        for pos_dict in pos_list:
            code = pos_dict.get('sid', pos_dict.get('code', ''))
            amount = int(pos_dict.get('amount', 0))
            cost = float(pos_dict.get('cost_basis', 0))
            enable = int(pos_dict.get('enable_amount', amount))
            pos = portfolio.get_position(code)
            pos.amount = amount
            pos.cost_basis = cost
            pos.enable_amount = enable

    def get_yesterday_position():
        """返回昨日持仓（回测中即当前持仓）。"""
        return portfolio.get_positions()


    def cancel_order(order_id):
        pass

    def get_open_orders():
        return []

    def get_order(order_id):
        """原生 PTrade: 返回单个委托。"""
        for t in trades:
            if t.id == order_id:
                return t
        return None

    def get_orders():
        return {t.id: t for t in trades}

    def get_trades():
        return {t.id: t for t in trades}

    # ------------------------------------------------------------------
    # 配置 API
    # ------------------------------------------------------------------
    def set_benchmark(code):
        _strict_check_benchmark(code)
        _benchmark_code[0] = code

    def set_universe(securities):
        pass

    def set_slippage(slippage=None, value=None):
        """设置滑点(比例)。支持 set_slippage(slippage=0.0) 关键字参数。"""
        if slippage is not None:
            _slippage[0] = float(slippage)
        elif value is not None:
            _slippage[0] = float(value)

    def set_fixed_slippage(fixedslippage=0.0):
        """设置固定滑点(元/股)。set_fixed_slippage(fixedslippage=0.0)"""
        _fixed_slippage[0] = float(fixedslippage)

    def set_limit_mode(mode='UNLIMITED'):
        """设置涨跌停模式。mode: 'UNLIMITED'(默认,不限制) / 'LIMIT'(限制涨跌停) / 'NOOPEN'(不开板)"""
        _limit_mode[0] = str(mode).upper()

    def set_commission(commission_ratio=None, min_commission=None,
                       stamp_duty_ratio=None, transfer_fee_ratio=None,
                       value=None):
        """与 PTrade set_commission 完全对齐（关键字参数）

        PTrade 签名: set_commission(commission_ratio, min_commission,
                                    stamp_duty_ratio, transfer_fee_ratio)
        旧版 MiniPTrade 兼容: set_commission(value) - 单值当作 commission_ratio

        任一参数传 None 表示保持原值不变。
        """
        # 兼容旧式 set_commission(0.0003) 调用
        if value is not None and commission_ratio is None:
            commission_ratio = value
        if commission_ratio is not None:
            _commission_rate[0] = float(commission_ratio)
        if min_commission is not None:
            _min_commission[0] = float(min_commission)
        if stamp_duty_ratio is not None:
            _stamp_duty_rate[0] = float(stamp_duty_ratio)
        if transfer_fee_ratio is not None:
            _transfer_fee_rate[0] = float(transfer_fee_ratio)

    def set_stamp_duty(value):
        """单独设置印花税（PTrade 部分版本支持）"""
        _stamp_duty_rate[0] = float(value)

    def set_transfer_fee(value):
        """单独设置过户费"""
        _transfer_fee_rate[0] = float(value)

    def set_option(key, value):
        pass

    def set_price_limit(enabled=True):
        pass

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def record(**kwargs):
        pass

    def plot(**kwargs):
        pass

    daily_tasks = []
    _scheduled_tasks = []   # (period, trigger, time, func)  period: 'daily'/'weekly'/'monthly'/'interval'

    def _parse_time(time):
        if time == 'every_bar':
            return clock_time(15, 0)
        if not isinstance(time, str) or len(time) != 5 or time[2] != ':':
            raise ValueError("scheduled time expects an HH:MM time")
        return clock_time.fromisoformat(time)

    def _normalize_sched_args(args, names, api_name=''):
        """兼容两种调用形式 (对齐原生 PTrade):
        原生: run_monthly(context, func, day, time=) — 第一参数是 context
        简写: run_monthly(func, day, time=)          — 无 context
        识别规则: 第一参数不可调用 → 视为 context, 顺移一位。
        严格模式: 首参必须是 context 且必填参数(day/weekday)不能缺(与原生报错一致)。
        """
        has_ctx = args and not callable(args[0])
        if _STRICT[0]:
            if not has_ctx:
                raise TypeError(
                    f"[严格模式/原生对齐] {api_name}() missing required positional argument: 'context' "
                    f"(原生 PTrade 签名为 {api_name}(context, func, {'day' if 'day' in names else 'weekday' if 'weekday' in names else ''}..., time=...))")
            args = args[1:]
        elif has_ctx:
            args = args[1:]
        return args

    def run_daily(*args, **kwargs):
        a = _normalize_sched_args(args, ('func', 'time'), 'run_daily')
        func = kwargs.get('func', a[0] if len(a) > 0 else None)
        time = kwargs.get('time', a[1] if len(a) > 1 else '09:30')
        if not callable(func):
            raise TypeError("run_daily expects a callable")
        _scheduled_tasks.append(('daily', None, _parse_time(time), func))

    def run_weekly(*args, **kwargs):
        a = _normalize_sched_args(args, ('func', 'weekday', 'time'), 'run_weekly')
        if _STRICT[0] and kwargs.get('weekday') is None and (not a or len(a) < 2):
            raise TypeError("[严格模式/原生对齐] run_weekly() missing required positional argument: 'weekday'")
        func = kwargs.get('func', a[0] if a else None)
        weekday = kwargs.get('weekday', a[1] if len(a) > 1 else None)
        time = kwargs.get('time', a[2] if len(a) > 2 else '09:30')
        if not callable(func):
            raise TypeError("run_weekly expects a callable")
        if weekday is not None:
            _wd = int(weekday)
            if not (-5 <= _wd <= -1 or 1 <= _wd <= 5):
                raise ValueError("run_weekly weekday must be in [-5,-1)∪(0,5] (原生PTrade: 1=周一..5=周五), 0 非法")
        _scheduled_tasks.append(('weekly', weekday, _parse_time(time), func))

    def run_monthly(*args, **kwargs):
        """每月调度 (兼容原生 context 首参): day: 1-31；None 表示每月首个交易日。"""
        a = _normalize_sched_args(args, ('func', 'day', 'time'), 'run_monthly')
        if _STRICT[0] and kwargs.get('day', kwargs.get('monthday')) is None and (not a or len(a) < 2):
            raise TypeError("[严格模式/原生对齐] run_monthly() missing required positional argument: 'day'")
        func = kwargs.get('func', a[0] if a else None)
        day = kwargs.get('day', kwargs.get('monthday', a[1] if len(a) > 1 else None))
        time = kwargs.get('time', a[2] if len(a) > 2 else '09:30')
        if not callable(func):
            raise TypeError("run_monthly expects a callable")
        if day is not None and not (1 <= int(day) <= 31):
            raise ValueError("run_monthly day must be 1-31 or None")
        _scheduled_tasks.append(('monthly', day, _parse_time(time), func))

    def run_interval(func, interval, time='09:30'):
        """定时间隔调度（按交易日计数）。interval: 正整数（交易日间隔）。"""
        if not callable(func):
            raise TypeError("run_interval expects a callable")
        if not (isinstance(interval, int) and interval > 0):
            raise ValueError("run_interval interval must be a positive integer")
        _scheduled_tasks.append(('interval', interval, _parse_time(time), func))

    def _set_daily_mode(v: bool):
        _daily_mode[0] = bool(v)

    # Data proxy
    data_proxy = _DataProxy(data_loader, _current_dt)

    # 组装命名空间
    ns = {
        # 数据
        'get_history': get_history,
        'get_fundamentals': get_fundamentals,
        'get_index_stocks': get_index_stocks,
        'get_Ashares': get_Ashares,
        'get_limit_up_stocks': get_limit_up_stocks,
        'get_stock_status': get_stock_status,
        'get_industry_for_stocks': get_industry_for_stocks,
        'get_instruments': get_instruments,
        'get_previous_trading_date': get_previous_trading_date,
        'get_next_trading_date': get_next_trading_date,
        'get_trading_dates': get_trading_dates,
        'get_trade_days': get_trade_days,
        'get_all_trades_days': get_all_trades_days,
        'get_trading_day': get_trading_day,
        'get_trading_day_by_date': get_trading_day_by_date,
        'get_frequency': get_frequency,
        'get_current_kline_count': get_current_kline_count,
        'get_industry_stocks': get_industry_stocks,
        'get_ipo_stocks': get_ipo_stocks,
        'filter_stock_by_status': filter_stock_by_status,
        'get_mtss_data': get_mtss_data,
        'get_lb_rb_data': get_lb_rb_data,
        'get_price': get_price,
        'get_current_data': get_current_data,
        # 交易
        'order': order,
        'order_market': order_market,
        'order_target': order_target,
        'order_value': order_value,
        'order_target_value': order_target_value,
        'order_shares': order_shares,
        'order_lots': order_lots,
        'set_yesterday_position': set_yesterday_position,
        'get_yesterday_position': get_yesterday_position,
        'cancel_order': cancel_order,
        'get_open_orders': get_open_orders,
        'get_orders': get_orders,
        'get_order': get_order,
        'get_trades': get_trades,
        # 持仓
        'get_position': portfolio.get_position,
        'get_positions': portfolio.get_positions,
        'get_all_positions': portfolio.get_positions,
        # 配置
        'run_daily': run_daily,
        'run_weekly': run_weekly,
        'run_monthly': run_monthly,
        'run_interval': run_interval,
        '_daily_tasks': daily_tasks,
            '_set_daily_mode': _set_daily_mode,
        '_scheduled_tasks': _scheduled_tasks,
        'set_benchmark': set_benchmark,
        'set_universe': set_universe,
        'set_slippage': set_slippage,
        'set_fixed_slippage': set_fixed_slippage,
        'set_limit_mode': set_limit_mode,
        'set_commission': set_commission,
        'set_stamp_duty': set_stamp_duty,
        'set_transfer_fee': set_transfer_fee,
        'set_option': set_option,
        'set_price_limit': set_price_limit,
        # 工具
        'log': _Logger(),
        'record': record,
        'plot': plot,
        # data proxy
        '_data_proxy': data_proxy,
    }

    return ns, trades
