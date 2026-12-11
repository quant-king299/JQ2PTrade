# -*- coding: utf-8 -*-
"""MiniQMT / EasyXT 策略转大QMT内置策略转换器。

转换目标不是机械替换 API 名称，而是把独立进程模型迁移到大QMT的
``init(ContextInfo)`` / ``handlebar(ContextInfo)`` 事件模型。生成代码内置一层
兼容适配器，使常见 EasyXT、xtdata 和 XtQuantTrader 调用继续保持原返回形状。
"""

import ast
import re
import textwrap
from typing import Dict, List, Optional, Tuple


class EasyXTToDaQmtConverter:
    """将函数式 MiniQMT / EasyXT 策略转换为大QMT内置Python代码。"""

    VERSION = "1.1.0"

    def __init__(self, account_id: str = "请填写资金账号", verbose: bool = True):
        self.account_id = account_id
        self.verbose = verbose
        self.report = {}

    def convert(self, source: str, output_file: Optional[str] = None) -> str:
        source = self._normalize_source(source)
        analysis = self._analyze(source)
        body = self._remove_external_imports(source)
        body = self._remove_main_guard(body)
        body = self._rewrite_constructors(body)
        body = self._rewrite_clock(body)
        body = self._rename_native_events(body, analysis)
        body = self._remove_path_bootstrap(body)

        warnings = list(analysis["warnings"])
        warnings.append('委托兼容返回值不代表成交或柜台订单号；依赖异步回报的策略需单独迁移。')
        warnings.append('行情订阅按handlebar适配，不等价于逐笔回调；日内信号、时区及外部数据时间需人工审计。')
        if analysis["class_strategies"] and not analysis["has_native_handlebar"]:
            warnings.append(
                "检测到类式策略；将注入大QMT API和账户，并由handlebar调度策略方法。"
            )
        if (not analysis["has_native_handlebar"] and not analysis["runtime_callback"]
                and not analysis["class_strategies"]):
            warnings.append(
                "未识别到可自动调度的顶层策略函数；生成的 handlebar 只负责行情订阅回调。"
            )

        result = self._header(analysis, warnings)
        result += _RUNTIME_TEMPLATE.replace("__ACCOUNT_ID__", repr(self.account_id))
        result += "\n\n# ==================== 原策略主体（已清理） ====================\n"
        result += body.rstrip() + "\n"
        result += self._entrypoints(analysis)

        # 转换器本身必须保证输出至少语法有效。
        compile(result, "<easyxt_to_daqmt>", "exec")
        self.report = {
            "converter_version": self.VERSION,
            "source_kind": analysis["source_kind"],
            "native_events": analysis["native_events"],
            "runtime_callback": analysis["runtime_callback"],
            "init_callback": analysis["init_callback"],
            "removed_imports": analysis["external_imports"],
            "warnings": warnings,
            "supported": [
                "EasyXT行情/板块/交易日/财务数据",
                "EasyXT账户/持仓/委托/成交查询及买卖；撤单需人工迁移",
                "xtdata历史行情/事件式订阅适配/板块/交易日/财务数据",
                "XtQuantTrader下单与查询",
                "订阅回调转handlebar事件",
            ],
        }
        if output_file:
            # The generated header declares GBK because QMT loads strategy
            # files using that encoding.  The file bytes must match it.
            payload = result.encode('gbk', errors='strict')
            with open(output_file, "wb") as file_obj:
                file_obj.write(payload)
        if self.verbose:
            self._print_report()
        return result

    def get_conversion_report(self) -> Dict:
        return dict(self.report)

    def _normalize_source(self, source: str) -> str:
        source = source.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        return source.expandtabs(4)

    def _analyze(self, source: str) -> Dict:
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            raise ValueError("源策略语法错误，无法转换：%s" % exc)

        functions = {}
        classes = []
        runnable_classes = []
        imports = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if isinstance(node, ast.AsyncFunctionDef):
                    raise ValueError('异步函数需先迁移为同步大QMT事件函数：%s' % node.name)
                functions[node.name] = [arg.arg for arg in node.args.args]
            elif isinstance(node, ast.ClassDef):
                base_names = [self._node_name(base) for base in node.bases]
                method_names = {
                    item.name for item in node.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
                if any(name.endswith("BaseStrategy") for name in base_names):
                    classes.append(node.name)
                elif node.name.endswith("Strategy") and "run" in method_names:
                    classes.append(node.name)
                    runnable_classes.append(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                module = ""
                if isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                else:
                    module = ",".join(alias.name for alias in node.names)
                if "easy_xt" in module.lower() or "xtquant" in module.lower():
                    imports.append(module)

        lower = source.lower()
        uses_easyxt = "easy_xt" in lower or "easyxt(" in lower or "get_api(" in lower
        uses_xtquant = "xtquant" in lower or "xtdata." in lower or "xtquanttrader" in lower
        kind = "hybrid" if uses_easyxt and uses_xtquant else (
            "easyxt" if uses_easyxt else "miniqmt" if uses_xtquant else "python")

        runtime_callback = self._pick_callback(functions, [
            "on_bar", "on_data", "handle_data", "run_strategy", "execute_strategy",
            "strategy", "check_signal", "trade", "rebalance",
        ])
        if runtime_callback is None:
            for function_name, params in functions.items():
                if function_name != "main" and (
                    function_name.endswith("_strategy") or function_name.startswith("run_")
                ):
                    runtime_callback = (function_name, params)
                    break
        init_callback = self._pick_callback(functions, [
            "initialize", "setup", "init_strategy", "prepare", "before_start",
        ])
        warnings = []
        if re.search(r"\bwhile\s+(True|1)\s*:", source):
            warnings.append("检测到永久循环；main入口会移除，循环体不会自动迁移。")
        if re.search(r"\b(threading|multiprocessing|asyncio)\b", source):
            warnings.append("检测到线程/进程/异步逻辑；大QMT事件线程中需人工核对。")
        if re.search(r"\b(download_history_data|download_financial_data)\s*\(", source):
            warnings.append("数据下载调用在内置策略中被兼容为空操作，请先在QMT数据管理下载数据。")

        native = [name for name in ("init", "handlebar") if name in functions]
        return {
            "source_kind": kind,
            "functions": functions,
            "external_imports": imports,
            "class_strategies": classes,
            "runnable_class_strategies": runnable_classes,
            "has_native_init": "init" in functions,
            "has_native_handlebar": "handlebar" in functions,
            "native_events": native,
            "runtime_callback": runtime_callback,
            "init_callback": init_callback,
            "warnings": warnings,
        }

    @staticmethod
    def _node_name(node) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return EasyXTToDaQmtConverter._node_name(node.value) + "." + node.attr
        return ""

    @staticmethod
    def _pick_callback(functions: Dict[str, List[str]], names: List[str]) -> Optional[Tuple[str, List[str]]]:
        for name in names:
            if name in functions:
                return name, functions[name]
        return None

    def _remove_external_imports(self, source: str) -> str:
        # Replace imports as AST nodes: preserve aliases, mixed imports,
        # multiline imports and nonempty nested blocks.
        modules = {'easy_xt': 'easy_xt', 'xtquant.xtdata': 'xtdata',
                   'xtquant.xtconstant': 'xtconstant', 'xtquant.xttype': 'xt_type'}
        names = {'EasyXT': 'EasyXT', 'get_api': 'get_api', 'xtdata': 'xtdata',
                 'xtconstant': 'xtconstant', 'XtQuantTrader': 'XtQuantTrader',
                 'StockAccount': 'StockAccount', 'BaseStrategy': 'BaseStrategy'}
        lines = source.splitlines(True)
        edits = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            replacements = []
            changed = False
            for alias in node.names:
                module = node.module if isinstance(node, ast.ImportFrom) else alias.name
                external = module == 'easy_xt' or module.startswith('easy_xt.') or module == 'xtquant' or module.startswith('xtquant.')
                if not external:
                    statement = ast.ImportFrom(module=node.module, names=[alias], level=node.level) if isinstance(node, ast.ImportFrom) else ast.Import(names=[alias])
                    replacements.append(ast.unparse(statement))
                    continue
                changed = True
                if isinstance(node, ast.Import) and alias.name.startswith('xtquant.') and not alias.asname:
                    raise ValueError('限定模块导入请指定别名，例如 import xtquant.xtdata as xtdata')
                target = names.get(alias.name) if isinstance(node, ast.ImportFrom) else modules.get(alias.name)
                if target is None:
                    raise ValueError('暂不支持导入 %s / %s；请先迁移该依赖' % (module, alias.name))
                bound = alias.asname or alias.name.split('.')[0]
                if bound != target:
                    replacements.append('%s = %s' % (bound, target))
            if changed:
                # Whole-line rewriting is unsafe for semicolon statements.
                segment = ast.get_source_segment(source, node) or ''
                if ';' in lines[node.lineno - 1]:
                    raise ValueError('外部导入请独占一行：%s' % segment)
                indent = ' ' * node.col_offset
                text = '\n'.join(indent + item for item in (replacements or ['pass'])) + '\n'
                edits.append((node.lineno - 1, node.end_lineno, text))
        for start, end, text in sorted(edits, reverse=True):
            lines[start:end] = [text]
        source = ''.join(lines)
        patterns = [
            r"^[ \t]*import[ \t]+easy_xt(?:\.[\w.]+)?(?:[ \t]+as[ \t]+\w+)?[ \t]*\n",
            r"^[ \t]*from[ \t]+easy_xt(?:\.[\w.]+)?[ \t]+import[ \t]+.*\n",
            r"^[ \t]*import[ \t]+xtquant(?:\.[\w.]+)?(?:[ \t]+as[ \t]+\w+)?[ \t]*\n",
            r"^[ \t]*from[ \t]+xtquant(?:\.[\w.]+)?[ \t]+import[ \t]+.*\n",
            r"^[ \t]*from[ \t]+strategies\.base\.strategy_template[ \t]+import[ \t]+BaseStrategy[ \t]*\n",
            r"^[ \t]*from[ \t]+\.data_utils[ \t]+import[ \t]+(?:round_price|get_safe_sell_volume)(?:[ \t]*,[ \t]*(?:round_price|get_safe_sell_volume))*[ \t]*\n",
        ]
        for pattern in patterns:
            source = re.sub(pattern, "", source, flags=re.MULTILINE)
        # from xtquant import xtdata, xtconstant 可能和其他名称混用；上面整行移除后由兼容层补齐。
        return source

    def _remove_main_guard(self, source: str) -> str:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return source
        ranges = []
        for node in tree.body:
            if isinstance(node, ast.If) and self._is_main_guard(node.test):
                ranges.append((node.lineno, getattr(node, "end_lineno", node.lineno)))
        if not ranges:
            return source
        lines = source.splitlines(True)
        for start, end in reversed(ranges):
            lines[start - 1:end] = ["# [转换器] 已移除独立进程 main 入口，大QMT由init/handlebar驱动\n"]
        return "".join(lines)

    @staticmethod
    def _is_main_guard(test) -> bool:
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            return False
        values = [test.left] + list(test.comparators)
        has_name = any(isinstance(value, ast.Name) and value.id == "__name__" for value in values)
        has_main = any(isinstance(value, ast.Constant) and value.value == "__main__" for value in values)
        return has_name and has_main

    def _rewrite_constructors(self, source: str) -> str:
        return self._rewrite_call_targets(source, {
            'easy_xt.get_api': 'get_api', 'EasyXT': '_EasyXTCompat',
            'easy_xt.EasyXT': '_EasyXTCompat', 'XtQuantTrader': '_XtTraderCompat',
            'StockAccount': '_StockAccountCompat',
        })

    @staticmethod
    def _rewrite_call_targets(source: str, targets: Dict[str, str], empty_only=False) -> str:
        # AST positions count UTF-8 bytes.  Patch only function expressions,
        # preserving source formatting, comments, and string literals.
        lines = source.splitlines(True)
        changes = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call):
                if empty_only and (node.args or node.keywords):
                    continue
                replacement = targets.get(EasyXTToDaQmtConverter._node_name(node.func))
                if replacement and node.func.lineno == node.func.end_lineno:
                    changes.append((node.func.lineno - 1, node.func.col_offset,
                                    node.func.end_col_offset, replacement))
        for line, start, end, replacement in sorted(changes, reverse=True):
            raw = lines[line].encode('utf-8')
            lines[line] = (raw[:start] + replacement.encode('utf-8') + raw[end:]).decode('utf-8')
        return ''.join(lines)

    @staticmethod
    def _rewrite_clock(source: str) -> str:
        # 回测时必须使用ContextInfo所在K线时间；实盘会自动回退系统时间。
        targets = {
            'datetime.now': '_easyxt_now', 'datetime.today': '_easyxt_now',
            'datetime.datetime.now': '_easyxt_now', 'datetime.datetime.today': '_easyxt_now',
        }
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == 'datetime':
                        name = alias.asname or 'datetime'
                        for method in ('now', 'today'):
                            targets[name + '.datetime.' + method] = '_easyxt_now'
            elif isinstance(node, ast.ImportFrom) and node.module == 'datetime':
                for alias in node.names:
                    if alias.name == 'datetime':
                        name = alias.asname or 'datetime'
                        for method in ('now', 'today'):
                            targets[name + '.' + method] = '_easyxt_now'
        return EasyXTToDaQmtConverter._rewrite_call_targets(source, targets, empty_only=True)

    @staticmethod
    def _rename_native_events(source: str, analysis: Dict) -> str:
        if analysis["has_native_init"]:
            source = re.sub(r"^(def\s+)init(\s*\()", r"\1_easyxt_source_init\2", source,
                            count=1, flags=re.MULTILINE)
        if analysis["has_native_handlebar"]:
            source = re.sub(r"^(def\s+)handlebar(\s*\()", r"\1_easyxt_source_handlebar\2", source,
                            count=1, flags=re.MULTILINE)
        return source

    @staticmethod
    def _remove_path_bootstrap(source: str) -> str:
        """移除独立脚本的sys.path引导，并避免留下空if语句。"""
        try:
            tree = ast.parse(source)
        except SyntaxError:
            tree = None
        if tree is not None:
            lines = source.splitlines(True)
            ranges = []
            for node in ast.walk(tree):
                if isinstance(node, ast.If):
                    segment = ast.get_source_segment(source, node) or ""
                    if "sys.path" in segment and node.col_offset == 0:
                        ranges.append((node.lineno, getattr(node, "end_lineno", node.lineno)))
            for start, end in sorted(ranges, reverse=True):
                lines[start - 1:end] = ["# [转换器] 已移除本地sys.path引导\n"]
            source = "".join(lines)
        source = re.sub(
            r"^([ \t]*)sys\.path\.(?:insert|append)\([^\n]*\)\s*$",
            r"\1pass  # [转换器] 已移除本地sys.path引导",
            source, flags=re.MULTILINE)
        return source

    def _header(self, analysis: Dict, warnings: List[str]) -> str:
        warning_lines = "\n".join("# - " + item for item in warnings) or "# - 无"
        return textwrap.dedent("""\
            #encoding:gbk
            # MiniQMT / EasyXT -> 大QMT 内置Python 自动转换结果
            # 转换器版本: {version}
            # 源类型: {kind}
            #
            # 自动转换警告:
            {warnings}
            #
            # 使用前请填写 ACCOUNT_ID，并在QMT界面下载所需历史/财务数据。
            """).format(version=self.VERSION, kind=analysis["source_kind"], warnings=warning_lines)

    def _entrypoints(self, analysis: Dict) -> str:
        init_call = ""
        if analysis["has_native_init"]:
            params = analysis["functions"].get("init", [])
            init_call = self._callback_call("_easyxt_source_init", params, init_mode=True)
        elif analysis["init_callback"]:
            init_call = self._callback_call(
                analysis["init_callback"][0], analysis["init_callback"][1], init_mode=True)
        elif analysis["class_strategies"]:
            class_name = analysis["class_strategies"][0]
            run_style = class_name in analysis.get("runnable_class_strategies", [])
            init_call = "_easyxt_init_class_strategy(%s, %s)" % (class_name, run_style)

        bar_call = ""
        if analysis["has_native_handlebar"]:
            params = analysis["functions"].get("handlebar", [])
            bar_call = self._callback_call("_easyxt_source_handlebar", params, init_mode=False)
        elif analysis["runtime_callback"]:
            bar_call = self._callback_call(
                analysis["runtime_callback"][0], analysis["runtime_callback"][1], init_mode=False)
        elif analysis["class_strategies"]:
            bar_call = "_easyxt_run_class_strategy()"

        init_block = ("\n    " + init_call) if init_call else ""
        bar_block = ("\n    " + bar_call) if bar_call else ""
        return textwrap.dedent("""\

            # ==================== 大QMT标准事件入口 ====================
            def init(ContextInfo):
                _easyxt_bind(ContextInfo)
                ContextInfo.set_account(ACCOUNT_ID)
                print('[转换策略] 初始化完成，数据/交易接口已绑定大QMT'){init_block}

            def handlebar(ContextInfo):
                global _EASYXT_HANDLEBAR_SEEN
                _easyxt_bind(ContextInfo)
                if not getattr(ContextInfo, 'do_back_test', False) and not ContextInfo.is_last_bar():
                    return
                _EASYXT_STATS['bars'] += 1
                if not _EASYXT_HANDLEBAR_SEEN:
                    _EASYXT_HANDLEBAR_SEEN = True
                    print('[转换策略] handlebar已触发，开始执行策略调度')
                _easyxt_dispatch_subscriptions(){bar_block}
                _easyxt_report_backtest_finish(ContextInfo)

            def stop(ContextInfo):
                # 大QMT 在策略自然结束或手动停止前调用；作为回测结束日志的兜底。
                if getattr(ContextInfo, 'do_back_test', False) and not _EASYXT_BACKTEST_FINISHED:
                    print('[转换策略] 回测策略停止，未捕获最后交易日回调')
                    _easyxt_report_backtest_finish(ContextInfo, force=True)
            """).format(init_block=init_block, bar_block=bar_block)

    @staticmethod
    def _callback_call(name: str, params: List[str], init_mode: bool) -> str:
        if not params:
            return "%s()" % name
        if len(params) > 1:
            raise ValueError('回调 %s 有多个参数，无法自动推断绑定；请封装为单参数或无参数函数' % name)
        first = params[0].lower()
        if first in ("context", "contextinfo", "ctx", "c"):
            arg = "ContextInfo"
        elif first in ("api", "easyxt", "client"):
            arg = "api"
        elif first in ("data", "datas", "bar", "quote", "quotes", "tick", "ticks"):
            arg = "{}" if init_mode else "_easyxt_snapshot()"
        else:
            arg = "ContextInfo" if init_mode else "_easyxt_snapshot()"
        return "%s(%s)" % (name, arg)

    def _print_report(self):
        print("MiniQMT/EasyXT -> 大QMT 转换完成")
        print("源类型: %s" % self.report.get("source_kind"))
        for warning in self.report.get("warnings", []):
            print("[警告] %s" % warning)


_RUNTIME_TEMPLATE = r'''

# ==================== 大QMT兼容运行层 ====================
import datetime as _easyxt_datetime
import logging as _easyxt_logging
import traceback as _easyxt_traceback
import pandas as pd

_easyxt_logging.basicConfig(level=_easyxt_logging.INFO)

ACCOUNT_ID = __ACCOUNT_ID__
ACCOUNT_TYPE = 'STOCK'
STRATEGY_NAME = 'EasyXT转大QMT策略'
_EASYXT_CONTEXT = None
_EASYXT_SUBSCRIPTIONS = []
_EASYXT_ORDER_SEQUENCE = 0
_EASYXT_STRATEGY_INSTANCE = None
_EASYXT_CLASS_RUN_STYLE = False
_EASYXT_LAST_CLASS_RUN_DATE = None
_EASYXT_HANDLEBAR_SEEN = False
_EASYXT_BACKTEST_FINISHED = False
_EASYXT_STATS = {'bars': 0, 'buy_orders': 0, 'sell_orders': 0}


class _CompatRecord(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


class _StockAccountCompat(object):
    def __init__(self, account_id, account_type='STOCK'):
        self.account_id = str(account_id)
        self.account_type = account_type


class _Constants(object):
    STOCK_BUY = 23
    STOCK_SELL = 24
    FIX_PRICE = 11
    LATEST_PRICE = 5
    MARKET_LATEST_PRICE = 5
    MARKET_PEER_PRICE_FIRST = 14
    MARKET_SH_CONVERT_5_CANCEL = 42
    MARKET_SZ_CONVERT_5_CANCEL = 43


xtconstant = _Constants()
xt_const = xtconstant


def _easyxt_bind(ContextInfo):
    global _EASYXT_CONTEXT
    _EASYXT_CONTEXT = ContextInfo


def _easyxt_now():
    if _EASYXT_CONTEXT is not None:
        try:
            tag = _EASYXT_CONTEXT.get_bar_timetag(_EASYXT_CONTEXT.barpos)
            text = timetag_to_datetime(tag, '%Y%m%d%H%M%S')
            return _easyxt_datetime.datetime.strptime(str(text), '%Y%m%d%H%M%S')
        except Exception:
            try:
                tag = _EASYXT_CONTEXT.get_bar_timetag(_EASYXT_CONTEXT.barpos)
                text = timetag_to_datetime(tag, '%Y%m%d')
                return _easyxt_datetime.datetime.strptime(str(text), '%Y%m%d')
            except Exception:
                if getattr(_EASYXT_CONTEXT, 'do_back_test', False):
                    raise RuntimeError('无法解析回测K线时间，停止执行以避免使用系统时间')
    return _easyxt_datetime.datetime.now()


def _easyxt_date(value):
    if value in (None, ''):
        return ''
    if hasattr(value, 'strftime'):
        return value.strftime('%Y%m%d%H%M%S')
    return str(value).replace('-', '').replace(':', '').replace(' ', '')


def _easyxt_codes(codes):
    if isinstance(codes, str):
        return [item.strip() for item in codes.split(',') if item.strip()]
    return list(codes or [])


def _easyxt_adjust(value):
    return {'前复权': 'front', '后复权': 'back', '不复权': 'none'}.get(value, value or 'front')


def _easyxt_context_required():
    if _EASYXT_CONTEXT is None:
        raise RuntimeError('大QMT ContextInfo 尚未绑定；请从init/handlebar事件中调用策略')
    return _EASYXT_CONTEXT


def _easyxt_market_data(codes, fields=None, period='1d', start='', end='', count=-1,
                        adjust='front', fill_data=True):
    context = _easyxt_context_required()
    if getattr(context, 'do_back_test', False):
        bar_end = _easyxt_date(_easyxt_now())
        if not end or _easyxt_date(end) > bar_end:
            end = bar_end
    return context.get_market_data_ex(
        fields=list(fields or ['open', 'high', 'low', 'close', 'volume', 'amount']),
        stock_code=_easyxt_codes(codes), period=period,
        start_time=_easyxt_date(start), end_time=_easyxt_date(end), count=count if count is not None else -1,
        dividend_type=_easyxt_adjust(adjust), fill_data=fill_data)


def _easyxt_full_tick(codes):
    context = _easyxt_context_required()
    if getattr(context, 'do_back_test', False):
        data = _easyxt_market_data(codes, fields=['close'], period='1d',
                                   end=_easyxt_now(), count=1, adjust='none')
        return {code: {'lastPrice': float(frame['close'].iloc[-1])}
                for code, frame in data.items()
                if frame is not None and len(frame) and 'close' in frame}
    return context.get_full_tick(_easyxt_codes(codes))


def _easyxt_to_dataframe(data):
    frames = []
    for code, frame in (data or {}).items():
        if frame is None or not len(frame):
            continue
        item = frame.copy()
        item['code'] = code
        frames.append(item)
    return pd.concat(frames, axis=0) if frames else pd.DataFrame()


def _easyxt_detail(detail_type, account_id=None, strategy_name=''):
    account_id = account_id or ACCOUNT_ID
    try:
        if strategy_name:
            return get_trade_detail_data(account_id, ACCOUNT_TYPE, detail_type, strategy_name)
        return get_trade_detail_data(account_id, ACCOUNT_TYPE, detail_type)
    except Exception:
        return []


def _easyxt_position_code(position):
    code = str(getattr(position, 'm_strInstrumentID', getattr(position, 'stock_code', '')))
    exchange = str(getattr(position, 'm_strExchangeID', ''))
    if '.' not in code and exchange:
        code += '.' + exchange
    return code


def _easyxt_submit(side, account_id, code, volume, price=0, price_type='market',
                    strategy_name=STRATEGY_NAME, remark=''):
    global _EASYXT_ORDER_SEQUENCE
    context = _easyxt_context_required()
    if side in (23, 'buy', 'BUY', _Constants.STOCK_BUY):
        side_value = 23
    elif side in (24, 'sell', 'SELL', _Constants.STOCK_SELL):
        side_value = 24
    else:
        raise ValueError('不支持的买卖方向: %s' % side)
    if price_type in ('limit', '限价', 11, _Constants.FIX_PRICE):
        qmt_price_type, qmt_price = 11, float(price or 0)
    elif price_type in ('market', '市价', 14, 5):
        qmt_price_type, qmt_price = 14, -1
        if price_type == 5:
            qmt_price_type = 5
    else:
        raise ValueError('报价类型需要显式迁移: %s' % price_type)
    volume = int(float(volume or 0))
    if qmt_price_type == 11 and qmt_price <= 0:
        raise ValueError('限价委托价格必须大于0')
    if volume <= 0:
        print('[转换策略] 跳过0股委托: %s' % code)
        return None
    raw = passorder(side_value, 1101, str(account_id or ACCOUNT_ID), code,
                    qmt_price_type, qmt_price, volume, strategy_name,
                    0 if getattr(context, 'do_back_test', False) else 1,
                    remark or ('EASYXT_%s_%s' % (side_value, code)), context)
    # A local request token is only a submission marker, never a broker ID.
    if isinstance(raw, (int, float)) and raw < 0:
        return raw
    _EASYXT_ORDER_SEQUENCE += 1
    if side_value == 23:
        _EASYXT_STATS['buy_orders'] += 1
    else:
        _EASYXT_STATS['sell_orders'] += 1
    return raw if raw not in (None, 0, '0', '') else _EASYXT_ORDER_SEQUENCE


def _easyxt_is_last_backtest_bar(context):
    """根据大QMT回测区间结束时间判断最后一根回测K线。"""
    if not getattr(context, 'do_back_test', False):
        return False
    # is_last_bar() 的语义是“右侧最新实时K线”，不能用于判断历史回测结束。
    # ContextInfo.end 是回测界面设定的结束时间；未在 init 中覆盖时也会保留界面值。
    end_value = getattr(context, 'end', '')
    end_digits = ''.join(ch for ch in _easyxt_date(end_value) if ch.isdigit())
    current_digits = _easyxt_now().strftime('%Y%m%d%H%M%S')
    if not end_digits:
        return False
    if len(end_digits) == 8:
        end_digits += '235959'
    else:
        end_digits = end_digits[:14]
    # 回测结束日期可能落在周末/节假日，QMT 不会为非交易日触发 handlebar。
    # 先处理结束日为交易日（含精确时分秒）的常规场景。
    if current_digits >= end_digits:
        return True
    current_date = current_digits[:8]
    end_date = end_digits[:8]
    try:
        trade_dates = context.get_trading_dates('SH', current_date, end_date, -1)
        trade_dates = [''.join(ch for ch in _easyxt_date(item) if ch.isdigit())[:8]
                       for item in (trade_dates or [])]
        last_trade_date = trade_dates[-1] if trade_dates else ''
        if current_date != last_trade_date:
            return False
        # 日线策略每个交易日仅有一根bar；分钟级策略则等待收盘附近再通知。
        period = str(getattr(context, 'period', '')).lower()
        return period in ('', '1d', 'd', 'day', 'daily') or current_digits[8:14] >= '145900'
    except Exception:
        return False


def _easyxt_report_backtest_finish(context, force=False):
    global _EASYXT_BACKTEST_FINISHED
    if _EASYXT_BACKTEST_FINISHED or (not force and not _easyxt_is_last_backtest_bar(context)):
        return
    _EASYXT_BACKTEST_FINISHED = True
    print('============================================================')
    print('[转换策略] 回测结束（stop回调）' if force else '[转换策略] 回测完成')
    print('[转换策略] 最后一根K线: %s | 已处理K线: %d' %
          (_easyxt_now().strftime('%Y-%m-%d %H:%M:%S'), _EASYXT_STATS['bars']))
    print('[转换策略] 回测区间结束: %s' % getattr(context, 'end', ''))
    print('[转换策略] 本策略委托统计: 买入%d笔，卖出%d笔' %
          (_EASYXT_STATS['buy_orders'], _EASYXT_STATS['sell_orders']))
    print('============================================================')


class _EasyXTCompat(object):
    @property
    def data(self):
        return self

    @property
    def trade(self):
        return self

    @property
    def account(self):
        return self

    def init_data(self):
        return True

    def init_trade(self, userdata_path='', session_id=None):
        return True

    def connect(self, *args, **kwargs):
        return True

    def start(self):
        return True

    def stop(self):
        return True

    def add_account(self, account_id, account_type='STOCK'):
        global ACCOUNT_ID, ACCOUNT_TYPE
        ACCOUNT_ID, ACCOUNT_TYPE = str(account_id), account_type
        if _EASYXT_CONTEXT is not None:
            _EASYXT_CONTEXT.set_account(ACCOUNT_ID)
        return True

    def get_account_id(self):
        return [ACCOUNT_ID]

    def get_price(self, codes, start=None, end=None, period='1d', count=None,
                  fields=None, adjust='front', **kwargs):
        data = _easyxt_market_data(codes, fields, period, start or '', end or '',
                                   count if count is not None else -1, adjust,
                                   fill_data=kwargs.get('fill_data', True))
        return _easyxt_to_dataframe(data)

    def get_price_with_fallback(self, *args, **kwargs):
        return self.get_price(*args, **kwargs)

    def get_current_price(self, codes):
        ticks = _easyxt_full_tick(codes)
        rows = []
        for code, tick in ticks.items():
            price = float(tick.get('lastPrice', 0) or 0)
            rows.append({'code': code, 'price': price, 'lastPrice': price})
        return pd.DataFrame(rows)

    def get_order_book(self, codes):
        rows = []
        for code, tick in _easyxt_full_tick(codes).items():
            row = {'code': code, 'lastPrice': tick.get('lastPrice', 0)}
            for index in range(5):
                row['bid%d' % (index + 1)] = (tick.get('bidPrice') or [0] * 5)[index]
                row['ask%d' % (index + 1)] = (tick.get('askPrice') or [0] * 5)[index]
                row['bidVol%d' % (index + 1)] = (tick.get('bidVol') or [0] * 5)[index]
                row['askVol%d' % (index + 1)] = (tick.get('askVol') or [0] * 5)[index]
            rows.append(row)
        return pd.DataFrame(rows)

    def get_l2_quote(self, codes):
        return _easyxt_full_tick(codes)

    def get_stock_list(self, sector=None):
        return _easyxt_context_required().get_stock_list_in_sector(sector or '沪深A股')

    def get_instrument_detail(self, code):
        context = _easyxt_context_required()
        try:
            return context.get_instrument_detail(code) or {}
        except Exception:
            # 兼容部分旧版内置QMT接口名称。
            try:
                return context.get_instrumentdetail(code) or {}
            except Exception:
                return {}

    def get_trading_dates(self, market='SH', start=None, end=None, count=-1):
        context = _easyxt_context_required()
        try:
            return context.get_trading_dates(market, _easyxt_date(start), _easyxt_date(end), count)
        except Exception:
            try:
                return context.get_trade_dates(market, _easyxt_date(start), _easyxt_date(end), count)
            except Exception:
                return []

    def get_financial_data(self, codes, tables=None, start=None, end=None,
                           report_type='report_time', fields=None):
        context = _easyxt_context_required()
        requested = fields or tables or []
        return context.get_financial_data(requested, _easyxt_codes(codes),
                                          _easyxt_date(start), _easyxt_date(end), report_type)

    def download_data(self, *args, **kwargs):
        print('[转换策略] 大QMT内置模式不在策略中下载数据，请使用数据管理界面')
        return True

    download_history_data_batch = download_data

    def subscribe(self, codes, period='tick', callback=None):
        _EASYXT_SUBSCRIPTIONS.append((_easyxt_codes(codes), period, callback))
        return len(_EASYXT_SUBSCRIPTIONS)

    subscribe_whole = subscribe

    def unsubscribe(self, seq_id):
        if isinstance(seq_id, int) and 1 <= seq_id <= len(_EASYXT_SUBSCRIPTIONS):
            codes, period, callback = _EASYXT_SUBSCRIPTIONS[seq_id - 1]
            _EASYXT_SUBSCRIPTIONS[seq_id - 1] = (codes, period, None)
            return True
        return False

    def run_forever(self, *args, **kwargs):
        return None

    def buy(self, account_id, code, volume, price=0, price_type='market'):
        return _easyxt_submit('buy', account_id, code, volume, price, price_type)

    def sell(self, account_id, code, volume, price=0, price_type='market'):
        return _easyxt_submit('sell', account_id, code, volume, price, price_type)

    def quick_buy(self, account_id, code, amount, price_type='market'):
        price_data = self.get_current_price(code)
        if price_data.empty:
            return None
        price = float(price_data.iloc[0]['price'])
        volume = int(float(amount) / price / 100) * 100 if price > 0 else 0
        return self.buy(account_id, code, volume, 0, price_type)

    def quick_sell(self, account_id, code, amount, price_type='market'):
        positions = self.get_positions(account_id, code)
        price_data = self.get_current_price(code)
        if positions.empty or price_data.empty:
            return None
        price = float(price_data.iloc[0]['price'])
        available = int(positions.iloc[0]['can_use_volume'])
        volume = min(available, int(float(amount) / price / 100) * 100) if price > 0 else 0
        return self.sell(account_id, code, volume, 0, price_type)

    def get_account_asset(self, account_id=None):
        details = _easyxt_detail('ACCOUNT', account_id)
        if not details:
            return None
        item = details[0]
        return _CompatRecord({
            'account_id': account_id or ACCOUNT_ID,
            'cash': float(getattr(item, 'm_dAvailable', 0)),
            'available_cash': float(getattr(item, 'm_dAvailable', 0)),
            'total_asset': float(getattr(item, 'm_dBalance', getattr(item, 'm_dTotalAsset', 0))),
            'market_value': float(getattr(item, 'm_dInstrumentValue', 0)),
            'frozen_cash': float(getattr(item, 'm_dFrozenCash', 0)),
        })

    get_account_info = get_account_asset
    get_account = get_account_asset

    def get_positions(self, account_id=None, code=None):
        rows = []
        for item in _easyxt_detail('POSITION', account_id):
            stock_code = _easyxt_position_code(item)
            if code and stock_code != code:
                continue
            rows.append({
                'code': stock_code,
                'stock_code': stock_code,
                'volume': int(getattr(item, 'm_nVolume', 0)),
                'can_use_volume': int(getattr(item, 'm_nCanUseVolume', 0)),
                'open_price': float(getattr(item, 'm_dOpenPrice', 0)),
                'market_value': float(getattr(item, 'm_dMarketValue', 0)),
                'frozen_volume': int(getattr(item, 'm_nFrozenVolume', 0)),
            })
        return pd.DataFrame(rows)

    def get_orders(self, account_id=None, cancelable_only=False):
        rows = []
        for item in _easyxt_detail('ORDER', account_id, STRATEGY_NAME):
            rows.append({
                'order_id': getattr(item, 'm_strOrderSysID', getattr(item, 'm_nOrderID', '')),
                'code': _easyxt_position_code(item),
                'volume': int(getattr(item, 'm_nVolumeTotalOriginal', 0)),
                'traded_volume': int(getattr(item, 'm_nVolumeTraded', 0)),
                'price': float(getattr(item, 'm_dLimitPrice', 0)),
                'status': getattr(item, 'm_nOrderStatus', ''),
            })
        return pd.DataFrame(rows)

    def get_trades(self, account_id=None):
        rows = []
        for item in _easyxt_detail('DEAL', account_id, STRATEGY_NAME):
            rows.append({
                'trade_id': getattr(item, 'm_strTradeID', ''),
                'order_id': getattr(item, 'm_strOrderSysID', ''),
                'stock_code': _easyxt_position_code(item),
                'traded_volume': int(getattr(item, 'm_nVolume', 0)),
                'traded_price': float(getattr(item, 'm_dPrice', 0)),
            })
        return pd.DataFrame(rows)

    def cancel_order(self, account_id, order_id):
        raise NotImplementedError('MiniQMT订单号不能直接作为大QMT任务号撤单；请迁移原生撤单接口')


class _XtDataCompat(object):
    def get_market_data_ex(self, field_list=None, stock_list=None, period='1d',
                           start_time='', end_time='', count=-1, dividend_type='none',
                           fill_data=True, **kwargs):
        fields = field_list or kwargs.get('fields') or kwargs.get('field_name')
        stocks = stock_list or kwargs.get('stock_code') or kwargs.get('codes')
        return _easyxt_market_data(stocks, fields, period, start_time, end_time,
                                   count, dividend_type, fill_data)

    def get_full_tick(self, code_list):
        return _easyxt_full_tick(code_list)

    def get_stock_list_in_sector(self, sector_name):
        return _easyxt_context_required().get_stock_list_in_sector(sector_name)

    def get_trading_dates(self, market='SH', start_time='', end_time='', count=-1):
        return api.get_trading_dates(market, start_time, end_time, count)

    def get_financial_data(self, field_list, stock_list, start_time='', end_time='',
                           report_type='report_time'):
        return _easyxt_context_required().get_financial_data(
            field_list, stock_list, start_time, end_time, report_type)

    def subscribe_quote(self, stock_code, period='tick', start_time='', end_time='',
                        count=0, callback=None):
        return api.subscribe(stock_code, period, callback)

    def subscribe_whole_quote(self, code_list, callback=None):
        return api.subscribe(code_list, 'tick', callback)

    def unsubscribe_quote(self, seq_id):
        return api.unsubscribe(seq_id)

    def download_history_data(self, *args, **kwargs):
        return api.download_data(*args, **kwargs)

    download_history_data2 = download_history_data
    download_financial_data = download_history_data

    def run(self):
        return None


class _XtTraderCompat(object):
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        return 0

    def connect(self):
        return 0

    def stop(self):
        return 0

    def subscribe(self, account):
        api.add_account(getattr(account, 'account_id', account))
        return 0

    def order_stock(self, account=None, stock_code=None, order_type=None,
                    order_volume=0, price_type=14, price=0, strategy_name='',
                    order_remark='', *args, **kwargs):
        account_id = getattr(account, 'account_id', account or ACCOUNT_ID)
        if price_type not in (11, 5, 14):
            raise ValueError('MiniQMT报价类型%s未建立大QMT映射' % price_type)
        price_kind = price_type
        return _easyxt_submit(order_type, account_id, stock_code, order_volume,
                              price, price_kind, strategy_name or STRATEGY_NAME, order_remark)

    def query_stock_asset(self, account):
        return api.get_account_asset(getattr(account, 'account_id', account))

    def query_stock_positions(self, account):
        frame = api.get_positions(getattr(account, 'account_id', account))
        return [_CompatRecord(row.to_dict()) for _, row in frame.iterrows()]

    def query_stock_position(self, account, code):
        frame = api.get_positions(getattr(account, 'account_id', account), code)
        return None if frame.empty else _CompatRecord(frame.iloc[0].to_dict())

    def query_stock_orders(self, account, cancelable_only=False):
        frame = api.get_orders(getattr(account, 'account_id', account), cancelable_only)
        return [_CompatRecord(row.to_dict()) for _, row in frame.iterrows()]

    def query_stock_trades(self, account):
        frame = api.get_trades(getattr(account, 'account_id', account))
        return [_CompatRecord(row.to_dict()) for _, row in frame.iterrows()]

    def cancel_order_stock(self, account, order_id):
        return api.cancel_order(getattr(account, 'account_id', account), order_id)

    def register_callback(self, callback):
        raise NotImplementedError('XtQuantTrader异步回报需迁移为大QMT原生委托/成交回调')

    def run_forever(self):
        return None


class _BaseStrategyCompat(object):
    """EasyXT BaseStrategy在大QMT中的最小事件式实现。"""
    def __init__(self, params=None):
        self.params = params or {}
        self.api = api
        self.adjust = self.params.get('adjust', 'none')
        self.positions = {}
        self.orders = []
        self.is_running = False
        self.start_time = None

    def initialize(self):
        pass

    def on_data(self, data):
        pass

    def buy(self, stock_code, quantity, price=None):
        return api.buy(ACCOUNT_ID, stock_code, quantity, price or 0,
                       'market' if price is None else 'limit')

    def sell(self, stock_code, quantity, price=None):
        return api.sell(ACCOUNT_ID, stock_code, quantity, price or 0,
                        'market' if price is None else 'limit')

    def get_position(self, stock_code):
        frame = api.get_positions(ACCOUNT_ID, stock_code)
        return None if frame.empty else _CompatRecord(frame.iloc[0].to_dict())

    def get_account_info(self):
        return api.get_account_asset(ACCOUNT_ID)

    def get_historical_data(self, stock_code, start_date=None, end_date=None,
                            period='1d', count=None):
        return api.get_price(stock_code, start=start_date, end=end_date,
                             period=period, count=count, adjust=self.adjust)

    def log(self, message):
        print('[%s] %s' % (_easyxt_now().strftime('%Y-%m-%d %H:%M:%S'), message))

    def start(self):
        self.is_running = True
        self.start_time = _easyxt_now()
        self.initialize()

    def stop(self):
        self.is_running = False


def _easyxt_init_class_strategy(strategy_class, run_style=False):
    global _EASYXT_STRATEGY_INSTANCE, _EASYXT_CLASS_RUN_STYLE
    _EASYXT_CLASS_RUN_STYLE = bool(run_style)
    try:
        _EASYXT_STRATEGY_INSTANCE = strategy_class(api=api, account_id=ACCOUNT_ID)
    except TypeError:
        _EASYXT_STRATEGY_INSTANCE = strategy_class()
    _EASYXT_STRATEGY_INSTANCE.is_running = True
    _EASYXT_STRATEGY_INSTANCE.start_time = _easyxt_now()
    initialize = getattr(_EASYXT_STRATEGY_INSTANCE, 'initialize', None)
    if callable(initialize):
        initialize()


def _easyxt_run_class_strategy():
    global _EASYXT_LAST_CLASS_RUN_DATE
    strategy = _EASYXT_STRATEGY_INSTANCE
    if strategy is None:
        return
    if _EASYXT_CLASS_RUN_STYLE and callable(getattr(strategy, 'run', None)):
        today = _easyxt_now().strftime('%Y%m%d')
        if _EASYXT_LAST_CLASS_RUN_DATE == today:
            return
        _EASYXT_LAST_CLASS_RUN_DATE = today
        print('[转换策略] %s 开始执行 %s.run()' % (today, strategy.__class__.__name__))
        try:
            strategy.run(dry_run=False)
            print('[转换策略] %s 策略执行完成' % today)
        except Exception as exc:
            print('[转换策略][异常] %s: %s' % (type(exc).__name__, exc))
            print(_easyxt_traceback.format_exc())
        return
    code = getattr(strategy, 'stock_code', None)
    if not code:
        code = getattr(strategy, 'params', {}).get('股票代码', '000001.SZ')
    count = max(2, int(getattr(strategy, 'long_period', 100)))
    data = api.get_price(code, period='1d', count=count,
                         fields=['open', 'high', 'low', 'close', 'volume'],
                         adjust=getattr(strategy, 'adjust', 'none'))
    if data is not None and not data.empty:
        strategy.on_data(data)


def _easyxt_snapshot():
    codes = []
    for subscribed, _, _ in _EASYXT_SUBSCRIPTIONS:
        codes.extend(subscribed)
    return _easyxt_full_tick(list(dict.fromkeys(codes))) if codes else {}


def _easyxt_dispatch_subscriptions():
    for codes, period, callback in list(_EASYXT_SUBSCRIPTIONS):
        if not callable(callback):
            continue
        if period == 'tick':
            callback(_easyxt_full_tick(codes))
        else:
            callback(_easyxt_market_data(codes, period=period, count=1, adjust='none'))


api = _EasyXTCompat()


def round_price(code, price):
    if not price or price <= 0:
        return price
    clean = str(code).replace('.SH', '').replace('.SZ', '')
    return round(float(price), 3 if clean.startswith(('1', '5', '15', '16')) else 2)


def get_safe_sell_volume(positions, code, default=100):
    if positions is None or getattr(positions, 'empty', True):
        return default
    clean = str(code).replace('.SH', '').replace('.SZ', '')
    if 'code' not in positions.columns:
        return default
    codes = positions['code'].astype(str).str.replace('.SH', '', regex=False).str.replace('.SZ', '', regex=False)
    matched = positions[codes == clean]
    if matched.empty:
        return default
    row = matched.iloc[0]
    available = int(row.get('enable_amount', 0) or row.get('can_use_volume', 0) or 0)
    return available if available > 0 else int(row.get('volume', 0) or default)
xtdata = _XtDataCompat()
EasyXT = _EasyXTCompat
XtQuantTrader = _XtTraderCompat
StockAccount = _StockAccountCompat
BaseStrategy = _BaseStrategyCompat


class _EasyXTModuleCompat(object):
    EasyXT = _EasyXTCompat

    @staticmethod
    def get_api():
        return api


class _XtTypeCompat(object):
    StockAccount = _StockAccountCompat


easy_xt = _EasyXTModuleCompat()
xt_type = _XtTypeCompat()


def get_api():
    return api
'''


def convert_easyxt_to_daqmt(source: str, account_id: str = "请填写资金账号") -> str:
    return EasyXTToDaQmtConverter(account_id=account_id, verbose=False).convert(source)
