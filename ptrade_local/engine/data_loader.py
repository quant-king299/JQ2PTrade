"""
MiniPTrade 数据加载器 — 从 DuckDB 直接加载到内存
"""

from __future__ import annotations

import os
from collections import namedtuple

import duckdb
import numpy as np
import pandas as pd


DataBundle = namedtuple('DataBundle', [
    'trading_days',       # list[pd.Timestamp] 回测区间内的交易日
    'all_stock_codes',    # list[str] 全部股票代码 (.SS/.SZ)
])


class DataLoader:
    def __init__(self, duckdb_path: str = 'D:/StockData/stock_data.ddb'):
        self.duckdb_path = duckdb_path
        self._stock_data: dict[str, pd.DataFrame] = {}   # {code: df(date-indexed)}
        self._trading_days: list[pd.Timestamp] = []
        self._all_codes: list[str] = []
        self._loaded = False
        self._history_start = pd.Timestamp.min
        self._base_adj: dict[str, float] = {}   # {code: 该股回测区间基准因子}

    # ------------------------------------------------------------------
    # 加载
    # ------------------------------------------------------------------
    def load(self, start_date: str | pd.Timestamp,
             end_date: str | pd.Timestamp) -> DataBundle:
        if not os.path.exists(self.duckdb_path):
            raise FileNotFoundError(f"DuckDB 不存在: {self.duckdb_path}")

        start = pd.Timestamp(start_date)
        end = pd.Timestamp(end_date)
        # 向前延伸 400 天，为 get_history(count=120) 提供历史缓冲
        extended_start = start - pd.Timedelta(days=400)

        print(f"从 DuckDB 加载数据 ({extended_start.date()} ~ {end.date()})...")
        con = duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1})
        try:
            sql = f"""
                SELECT d.stock_code, d.symbol_type, d.date, d.open, d.high, d.low, d.close,
                       d.volume, d.amount,
                       a.adj_factor,
                       LAG(d.close) OVER (PARTITION BY d.stock_code ORDER BY d.date) as preclose
                FROM stock_daily d
                LEFT JOIN adj_factor a
                       ON a.ts_code = d.stock_code AND a.trade_date = d.date
                WHERE d.period = '1d' AND d.symbol_type IN ('stock', 'index')
                  AND d.date >= '{extended_start.strftime('%Y-%m-%d')}'
                  AND d.date <= '{end.strftime('%Y-%m-%d')}'
            """
            df = con.execute(sql).fetchdf()
        finally:
            con.close()

        if df.empty:
            raise ValueError("DuckDB 中无日线数据")

        stock_count = (df['symbol_type'] == 'stock').sum()
        index_count = (df['symbol_type'] == 'index').sum()
        print(f"  原始记录: {len(df)} 条 "
              f"(股票记录 {stock_count}, 指数记录 {index_count})")
        print(f"  代码分布: {df['stock_code'].nunique()} 只 "
              f"({df[df['symbol_type']=='stock']['stock_code'].nunique()} 股票 / "
              f"{df[df['symbol_type']=='index']['stock_code'].nunique()} 指数)")

        # ---- 价格口径: 不复权真实价 (对齐原生 PTrade 回测) ----
        # PTrade 回测 K线=不复权价, 除权通过"分红现金入账+成本调减"处理(见 backtester)
        # adj_factor 保留在 df 中, 供主循环检测除权日
        is_stock = df['symbol_type'] == 'stock'
        df['adj_factor'] = df['adj_factor'].fillna(1.0)
        # preclose: 首行用 close 填充 (不复权)
        df['preclose'] = df['preclose'].fillna(df['close'])
        # 涨跌停价（指数不受涨跌停限制，用 ±∞ 表示）
        df['high_limit'] = np.where(is_stock,
                                     (df['preclose'] * 1.1).round(2),
                                     np.inf)
        df['low_limit'] = np.where(is_stock,
                                    (df['preclose'] * 0.9).round(2),
                                    -np.inf)
        # .SH → .SS (PTrade 格式)
        df['stock_code'] = df['stock_code'].str.replace('.SH', '.SS', regex=False)

        # 按 stock_code 预分组，存入 dict
        # 优化: 一次性 set_index(['stock_code','date']) + groupby(level=0) + droplevel，
        # 避免对每个 group 重复 set_index/sort_index/列选择（原方案 5486 次重复操作 → 6s+）
        data_cols = ['symbol_type', 'open', 'high', 'low', 'close', 'volume',
                     'amount', 'preclose', 'high_limit', 'low_limit']
        self._stock_data.clear()
        self._history_start = extended_start
        df_idx = df[['stock_code', 'date'] + data_cols].set_index(['stock_code', 'date']).sort_index()
        self._stock_data = {
            code: sub.droplevel('stock_code')
            for code, sub in df_idx.groupby(level=0)
        }

        self._all_codes = sorted(
            code for code, df in self._stock_data.items()
            if not df.empty and (df.get('symbol_type', 'stock').iloc[0] == 'stock'
                                  if 'symbol_type' in df.columns else True)
        )
        # 指数代码清单（供策略/调试用）
        self._index_codes = sorted(
            code for code, df in self._stock_data.items()
            if not df.empty and 'symbol_type' in df.columns
            and df['symbol_type'].iloc[0] == 'index'
        )

        # 交易日: 从全部数据中取 [start, end] 范围内的去重日期
        all_dates = sorted(df['date'].unique())
        self._calendar = pd.DatetimeIndex(all_dates)
        self._trading_days = [d for d in all_dates if start <= d <= end]

        self._loaded = True
        print(f"  可用股票: {len(self._all_codes)} 只")
        print(f"  回测交易日: {len(self._trading_days)} 天")

        return DataBundle(
            trading_days=self._trading_days,
            all_stock_codes=list(self._all_codes),
        )

    # ------------------------------------------------------------------
    # 查询接口
    # ------------------------------------------------------------------
    def previous_trading_day(self, day):
        offset = self._calendar.searchsorted(day)
        return self._calendar[offset - 1] if offset else None
    def next_trading_day(self, day):
        offset = self._calendar.searchsorted(day)
        if offset < len(self._calendar):
            return self._calendar[offset + 1]
        return None

    def get_trading_dates(self, start=None, end=None):
        """返回交易日列表(pd.Timestamp)。start/end 为 None 时返回全部。"""
        if start is None and end is None:
            return list(self._calendar)
        start = pd.Timestamp(start) if start is not None else self._calendar[0]
        end = pd.Timestamp(end) if end is not None else self._calendar[-1]
        return [d for d in self._calendar if start <= d <= end]

    def get_industry_map(self):
        """返回 {code(.SS): industry}，从 stock_basic 读取。"""
        if not hasattr(self, '_industry_map'):
            with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
                try:
                    rows = con.execute("""
                        SELECT replace(stock_code, '.SH', '.SS') AS code, industry
                        FROM stock_basic
                        WHERE industry IS NOT NULL AND industry != ''
                    """).fetchall()
                except duckdb.CatalogException:
                    rows = []
            self._industry_map = {code: industry for code, industry in rows}
        return self._industry_map

    def get_stock_info(self):
        """返回证券基础信息 {code: {name, list_date, industry}}。"""
        if not hasattr(self, '_stock_info'):
            with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
                try:
                    rows = con.execute("""
                        SELECT replace(stock_code, '.SH', '.SS') AS code,
                               name, list_date, industry
                        FROM stock_basic
                    """).fetchall()
                except duckdb.CatalogException:
                    rows = []
            self._stock_info = {}
            for code, name, list_date, industry in rows:
                self._stock_info[code] = {
                    'name': name,
                    'list_date': str(list_date) if list_date else None,
                    'industry': industry,
                }
        return self._stock_info

    def get_margin_data(self, code, start=None, end=None):
        """返回两融数据 DataFrame（需先下载 margin 表到 DuckDB）。
        代码格式 .SS/.SH/.SZ 自动兼容。"""
        code_db = code.replace('.SS', '.SH')
        cond = "stock_code = ?"
        params = [code_db]
        if start is not None:
            cond += " AND trade_date >= ?"
            params.append(pd.Timestamp(start).date())
        if end is not None:
            cond += " AND trade_date <= ?"
            params.append(pd.Timestamp(end).date())
        try:
            with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
                tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
                if 'margin_daily' in tables:
                    sql = f"SELECT * FROM margin_daily WHERE {cond} ORDER BY trade_date"
                    return con.execute(sql, params).fetchdf()
                if 'iwaos_margin_detail' in tables:
                    sql = f"SELECT trade_date, stock_code, rzye, rqye, rzmre, rzrqye FROM iwaos_margin_detail WHERE {cond} ORDER BY trade_date"
                    return con.execute(sql, params).fetchdf()
        except duckdb.CatalogException:
            pass
        return pd.DataFrame()


    def get_minute_history(self, code, fields, end, start, count, include, frequency):
        minutes = int(frequency[:-1])
        # 兼容多种后缀：策略常用 .SS，数据存 .SH/.SZ。统一转成 .SH/.SZ 查询。
        base = code.replace('.SS', '').replace('.SH', '').replace('.SZ', '')
        sql_code = [base + '.SH', base + '.SZ']
        if code.endswith('.SS'):
            sql_code = [base + '.SH', base + '.SZ']
        end = pd.Timestamp(end)
        with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
            tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
            candidates = [f'stock_{minutes}m', f'stock_{minutes}min']
            if minutes != 1:
                candidates.extend(('stock_1m', 'stock_1min'))
            for table in candidates:
                if table not in tables:
                    continue
                columns = {row[0]: row[1] for row in con.execute(f'DESCRIBE {table}').fetchall()}
                if 'trade_time' in columns:
                    raw_time = 'trade_time'
                    timestamp = ("timezone('Asia/Shanghai', CAST(trade_time AS TIMESTAMPTZ))"
                                 if columns[raw_time] == 'TIMESTAMP WITH TIME ZONE'
                                 else "CAST(trade_time AS TIMESTAMP) + INTERVAL '8 hours'")
                    upper = ((end.tz_localize('Asia/Shanghai').to_pydatetime())
                             if columns[raw_time] == 'TIMESTAMP WITH TIME ZONE'
                             else (end - pd.Timedelta(hours=8)).to_pydatetime())
                elif 'date' in columns and columns['date'] != 'DATE':
                    raw_time = 'date'
                    timestamp = 'CAST(date AS TIMESTAMP)'
                    upper = end.to_pydatetime()
                else:
                    continue
                volume = 'volume' if 'volume' in columns else 'vol'
                aggregate = minutes != 1 and table in ('stock_1m', 'stock_1min')
                if aggregate:
                    # Anchor each session at 09:30 or 13:00 and label bars by completion time.
                    query = f"""
                        WITH bars AS (
                            SELECT {timestamp} AS ts, open, high, low, close,
                                   {volume} AS volume, amount
                            FROM {table} WHERE stock_code IN (?, ?) AND {raw_time} <= ?
                        ), buckets AS (
                            SELECT *, least(
                                time_bucket(INTERVAL '{minutes} minutes', ts,
                                    CASE WHEN CAST(ts AS TIME) < TIME '12:00'
                                         THEN INTERVAL '9 hours 30 minutes' ELSE INTERVAL '13 hours' END)
                                    + INTERVAL '{minutes} minutes',
                                date_trunc('day', ts) +
                                    CASE WHEN CAST(ts AS TIME) < TIME '12:00'
                                         THEN INTERVAL '11 hours 30 minutes' ELSE INTERVAL '15 hours' END
                            ) AS bar_time
                            FROM bars
                            WHERE (CAST(ts AS TIME) >= TIME '09:30' AND CAST(ts AS TIME) < TIME '11:30')
                               OR (CAST(ts AS TIME) >= TIME '13:00' AND CAST(ts AS TIME) < TIME '15:00')
                        )
                        SELECT bar_time, first(open ORDER BY ts) AS open, max(high) AS high,
                               min(low) AS low, last(close ORDER BY ts) AS close,
                               sum(volume) AS volume, sum(amount) AS amount
                        FROM buckets GROUP BY bar_time
                    """
                else:
                    query = f"""
                        SELECT {timestamp} AS bar_time, open, high, low, close,
                               {volume} AS volume, amount
                        FROM {table} WHERE stock_code IN (?, ?) AND {raw_time} <= ?
                    """
                operator = '<=' if include else '<'
                query = f'SELECT * FROM ({query}) WHERE bar_time {operator} ?'
                params = [*sql_code, upper, end.to_pydatetime()]
                if start is not None:
                    query += ' AND bar_time >= ?'
                    params.append(pd.Timestamp(start).to_pydatetime())
                query += ' ORDER BY bar_time DESC'
                if count is not None:
                    query += ' LIMIT ?'
                    params.append(count)
                frame = con.execute(query, params).fetchdf()
                if not frame.empty:
                    return frame.set_index('bar_time').sort_index().reindex(columns=fields)
        return pd.DataFrame(columns=fields, index=pd.DatetimeIndex([], name='bar_time'))

    def minute_bars_for_day(self, day, frequency: str = '5m') -> list:
        """生成某个交易日的分钟 bar 时间序列（09:30-11:30 + 13:00-15:00）。

        与 get_minute_history 的 time_bucket 对齐：从 09:30/13:00 起按 minutes 步进，
        收盘 bar 对齐到 11:30/15:00。返回该日所有 bar 的完成时间戳列表。
        """
        minutes = int(frequency[:-1])
        day = pd.Timestamp(day).normalize()
        bars = []
        # 上午 09:30-11:30
        am_start = day + pd.Timedelta(hours=9, minutes=30)
        am_end = day + pd.Timedelta(hours=11, minutes=30)
        t = am_start
        while t < am_end:
            bars.append(min(t + pd.Timedelta(minutes=minutes), am_end))
            t = t + pd.Timedelta(minutes=minutes)
        # 下午 13:00-15:00
        pm_start = day + pd.Timedelta(hours=13)
        pm_end = day + pd.Timedelta(hours=15)
        t = pm_start
        while t < pm_end:
            bars.append(min(t + pd.Timedelta(minutes=minutes), pm_end))
            t = t + pd.Timedelta(minutes=minutes)
        # 去重并保持顺序
        seen, out = set(), []
        for b in bars:
            if b not in seen:
                seen.add(b)
                out.append(b)
        return out


    def get_st_status(self, codes):
        if not hasattr(self, '_st_codes'):
            with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
                try:
                    columns = {row[0] for row in con.execute('DESCRIBE stock_basic').fetchall()}
                    code_column = 'stock_code' if 'stock_code' in columns else 'ts_code'
                    rows = con.execute(f"""
                        SELECT DISTINCT replace({code_column}, '.SH', '.SS')
                        FROM stock_basic WHERE upper(name) LIKE '%ST%'
                    """).fetchall()
                except duckdb.CatalogException:
                    print("警告: 缺少 stock_basic，ST 状态不可用")
                    rows = []
            self._st_codes = {code for (code,) in rows}
        return {code: code.replace('.SH', '.SS') in self._st_codes for code in codes}

    def get_history_window(self, code, fields, end, start=None, count=None, include=True):
        end = pd.Timestamp(end).normalize()
        code = code.replace('.SH', '.SS')
        frame = self._stock_data.get(code, pd.DataFrame())
        if not frame.empty:
            stop = frame.index.searchsorted(end, side='right' if include else 'left')
            first = 0 if start is None else frame.index.searchsorted(start)
            frame = frame.iloc[first:stop]
        if ((start is not None and start < self._history_start)
                or (count is not None and len(frame) < count and code in self._stock_data)):
            operator = '<=' if include else '<'
            clauses = [f'date {operator} ?', 'date < ?']
            params = [code, end, self._history_start]
            if start is not None:
                clauses.append('date >= ?')
                params.append(start)
            limit = '' if count is None else 'LIMIT ?'
            if count is not None:
                params.append(count - len(frame))
            with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
                older = con.execute(f"""
                    SELECT d.date, d.open, d.high, d.low, d.close, d.volume, d.amount,
                           a.adj_factor
                    FROM stock_daily d
                    LEFT JOIN adj_factor a ON a.ts_code = d.stock_code AND a.trade_date = d.date
                    WHERE replace(d.stock_code, '.SH', '.SS') = ? AND d.period = '1d'
                      AND d.symbol_type IN ('stock', 'index') AND {' AND '.join(clauses)}
                    ORDER BY d.date DESC {limit}
                """, params).fetchdf().set_index('date').sort_index()
            # 补历史数据同样不复权 (对齐 PTrade)
            if 'adj_factor' in older.columns:
                older = older.drop(columns=['adj_factor'])
            frame = pd.concat([older, frame])
        if count is not None:
            frame = frame.tail(count)
        # 优化: 若 fields 都是 frame 已有列, 直接取列(避免 reindex 全量复制)
        missing = [f for f in fields if f not in frame.columns]
        if missing:
            return frame.reindex(columns=fields).copy()
        return frame[fields].copy()

    def get_history_batch(self, codes, fields, end, count=None, include=True):
        """批量获取多只股票的历史窗口(向量化, 避免逐只 reindex/concat 开销)。
        返回带 code 列的 DataFrame, 列=[code, *fields]。"""
        end = pd.Timestamp(end).normalize()
        frames = []
        for code in codes:
            c = code.replace('.SH', '.SS')
            frame = self._stock_data.get(c)
            if frame is None or frame.empty:
                continue
            stop = frame.index.searchsorted(end, side='right' if include else 'left')
            frame = frame.iloc[:stop]
            if count is not None:
                frame = frame.tail(count)
            missing = [f for f in fields if f not in frame.columns]
            if missing:
                frame = frame.reindex(columns=fields)
            else:
                frame = frame[fields]
            if len(frame) == 0:
                continue
            frames.append(frame.assign(code=c))
        if not frames:
            return pd.DataFrame(columns=['code', *fields])
        return pd.concat(frames)

    def get_fundamentals(self, codes, table, fields, as_of):
        sources = {
            'valuation': 'stock_market_cap',
            'income_statement': 'financial_income',
            'balance_statement': 'balancesheet_dev',
            'cashflow_statement': 'financial_cashflow',
        }
        tables = [table] if isinstance(table, str) else list(table)
        requested = [fields] if isinstance(fields, str) else list(fields)
        result = None
        db_codes = [code.replace('.SS', '.SH') for code in codes] + codes
        with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
            for name in tables:
                source = sources[name]
                if name == 'valuation':
                    frame = con.execute(f"""
                        SELECT * FROM {source}
                        WHERE stock_code IN (SELECT unnest(?)) AND CAST(date AS DATE) = ?
                    """, [db_codes, as_of.date()]).fetchdf()
                    frame = frame.rename(columns={'total_mv': 'total_value', 'circ_mv': 'float_value'})
                    # stock_market_cap uses the source daily-basic units (万元).
                    for field in ('total_value', 'float_value'):
                        if field in frame:
                            frame[field] *= 10000
                    # 补充 roe (fina_indicator): 取 as_of 之前最近一期
                    if 'roe' in requested:
                        roe = con.execute(f"""
                            SELECT stock_code, roe FROM fina_indicator
                            WHERE stock_code IN (SELECT unnest(?))
                              AND try_cast(ann_date AS DATE) <= ?
                              AND try_cast(end_date AS DATE) <= ?
                            QUALIFY row_number() OVER (
                                PARTITION BY stock_code ORDER BY try_cast(end_date AS DATE) DESC,
                                try_cast(ann_date AS DATE) DESC
                            ) = 1
                        """, [db_codes, as_of.date(), as_of.date()]).fetchdf()
                        if len(roe):
                            # 注意: valuation frame 的 stock_code 此时仍是 .SH(stock_market_cap 存 .SH),
                            # roe 查询结果也是 .SH, 直接按 stock_code merge 即可匹配。
                            # 不要转成 .SS —— 否则 .SH vs .SS 不匹配导致 roe 全 NaN。
                            frame = frame.merge(roe, on='stock_code', how='left')
                else:
                    frame = con.execute(f"""
                        SELECT * FROM {source}
                        WHERE stock_code IN (SELECT unnest(?))
                          AND try_cast(announce_date AS DATE) <= ?
                          AND try_cast(report_date AS DATE) <= ?
                        QUALIFY row_number() OVER (
                            PARTITION BY stock_code ORDER BY try_cast(report_date AS DATE) DESC,
                            try_cast(announce_date AS DATE) DESC
                        ) = 1
                    """, [db_codes, as_of.date(), as_of.date()]).fetchdf()
                frame['stock_code'] = frame['stock_code'].str.replace('.SH', '.SS', regex=False)
                frame = frame.set_index('stock_code').rename_axis('secu_code')
                selected = [field for field in requested if field in frame]
                if name == 'valuation' and 'total_value' in frame and 'total_value' not in selected:
                    selected.append('total_value')
                if not selected:
                    continue
                frame = frame[selected]
                result = frame if result is None else result.join(
                    frame.drop(columns=result.columns.intersection(frame.columns)), how='outer')
        if result is None:
            return pd.DataFrame()
        unknown = set(requested) - set(result.columns)
        if unknown:
            raise KeyError(f"Unavailable fundamentals fields: {sorted(unknown)}")
        return result

    def get_index_stocks(self, index_code, as_of):
        with duckdb.connect(self.duckdb_path, read_only=True, config={"threads": 1}) as con:
            rows = con.execute("""
                SELECT DISTINCT replace(con_code, '.SH', '.SS') AS code
                FROM index_weight
                WHERE replace(index_code, '.SH', '.SS') = ?
                QUALIFY CAST(trade_date AS DATE) = max(
                    CASE WHEN CAST(trade_date AS DATE) <= ? THEN CAST(trade_date AS DATE) END
                ) OVER ()
                ORDER BY code
            """, [index_code.replace('.SH', '.SS'), as_of.date()]).fetchall()
        return [code for (code,) in rows]

    def get_stock_history(self, code: str, date_range: list[pd.Timestamp],
                          fields: list[str]) -> pd.DataFrame:
        """返回 DataFrame, 日期索引, 含指定列"""
        sdf = self._stock_data.get(code)
        if sdf is None:
            return pd.DataFrame(columns=fields)
        mask = sdf.index.isin(date_range)
        result = sdf.loc[mask, [c for c in fields if c in sdf.columns]].copy()
        return result

    def _resolve_code(self, code: str):
        """把策略代码(.SS/.SH/.SZ)解析为内存 _stock_data 的 key（.SS 或 .SZ）。"""
        code = code.replace('.SH', '.SS')
        if code in self._stock_data:
            return code
        # .SS 可能是 .SZ 股票（内存key保留 .SZ）
        if code.endswith('.SS'):
            alt = code[:-3] + '.SZ'
            if alt in self._stock_data:
                return alt
        return code

    def get_price(self, code: str, dt: pd.Timestamp) -> float:
        sdf = self._stock_data.get(self._resolve_code(code))
        if sdf is None:
            return 0.0
        ts = pd.Timestamp(dt).normalize()
        if ts not in sdf.index:
            return 0.0
        return float(sdf.loc[ts, 'close'])

    def get_bar(self, code: str, dt) -> dict:
        sdf = self._stock_data.get(self._resolve_code(code))
        ts = pd.Timestamp(dt).normalize()
        if sdf is None or ts not in sdf.index:
            return {'close': 0.0, 'high_limit': 999999.0,
                    'low_limit': 0.0, 'volume': 0, 'open': 0.0}
        row = sdf.loc[ts]
        # 跳过非数值字段（如 symbol_type），只返回行情字段
        result = {}
        for col in row.index:
            if col == 'symbol_type':
                continue
            val = row[col]
            try:
                result[col] = int(val) if col == 'volume' else float(val)
            except (TypeError, ValueError):
                result[col] = val
        return result

    @property
    def index_codes(self) -> list[str]:
        return self._index_codes

    @property
    def all_codes(self) -> list[str]:
        return self._all_codes

    @property
    def stock_data(self) -> dict[str, pd.DataFrame]:
        return self._stock_data

    def get_limit_up_map(self, exclude_bj: bool = True) -> dict:
        """懒加载构建全年涨停候选字典 {date(Timestamp): [code, ...]}。

        基于内存已算好的 high_limit（板块精确涨停价）向量化判断 close >= high_limit，
        一次性构建后缓存，策略每天 O(1) 查表，避免逐只 get_history 全市场扫描。
        exclude_bj=True 时排除北交所(92开头)。
        """
        if hasattr(self, '_limit_up_map') and self._limit_up_map_exclude == exclude_bj:
            return self._limit_up_map
        result: dict = {}
        for code, df in self._stock_data.items():
            if exclude_bj and code.startswith('92'):
                continue
            if df is None or df.empty:
                continue
            m = df['close'] >= df['high_limit']
            if m.any():
                for d in df.index[m]:
                    result.setdefault(d, []).append(code)
        self._limit_up_map = result
        self._limit_up_map_exclude = exclude_bj
        return result
