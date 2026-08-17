# -*- coding: utf-8 -*-
"""
聚宽转大QMT（内置Python）智能转换器 V1.0
将聚宽策略自动转换为大QMT内置策略引擎可直接运行的代码

大QMT 内置 Python 策略引擎特点：
- init(ContextInfo) + handlebar(ContextInfo) 框架
- ContextInfo.run_time() 定时任务
- passorder() 下单
- get_trade_detail_data() 查持仓/资产/委托
- ContextInfo.get_market_data_ex() 获取行情
- Python 3.6+，支持 f-string

作者：王者Quant
版本：v3.0.0
"""

import re
import textwrap
import os
from typing import Dict, List, Optional
from datetime import datetime

# 尝试导入 tushare 注入模块（从同目录加载）
try:
    from .tushare_data_functions import get_injection_code as _get_tushare_injection
except ImportError:
    try:
        from tushare_data_functions import get_injection_code as _get_tushare_injection
    except ImportError:
        _get_tushare_injection = None


class JQToDaQmtConverter:
    """聚宽到 大QMT（内置Python）转换器 V1.0"""

    def __init__(self, verbose: bool = True, account_id: str = "xxxxxxxxxxxx"):
        self.verbose = verbose
        self.account_id = account_id
        self.conversion_report = {
            'api_mappings': [],
            'warnings': [],
            'errors': [],
            'changes': [],
            'added_functions': [],
        }

        # API 名称映射（聚宽 → 大QMT）
        self.api_mapping = {
            'get_price': '_get_price',
            'get_bars': '_get_price',
            'history': '_get_price',
            'attribute_history': '_get_price',
            'get_trade_days': '_get_trading_dates',
            'get_trading_dates': '_get_trading_dates',
            'get_all_securities': '_get_all_securities',
            'get_security_info': '_get_security_info',
            'get_current_data': '_get_current_data_compat',
            'get_index_stocks': 'ContextInfo.get_stock_list_in_sector',
            'get_fundamentals': '_get_fundamentals_continuously',  # tushare 替代
        }

        # log 映射
        self.log_mapping = {
            'log.info': 'log_info', 'log.warn': 'log_info', 'log.warning': 'log_info',
            'log.error': 'log_info', 'log.debug': 'log_info',
        }

        # 不支持的 API → 直接移除
        self.unsupported_apis = [
            'set_option', 'set_order_cost', 'set_commission',
            'set_slippage', 'set_price_limit', 'enable_profile', 'log.set_level',
        ]

        # 注释掉的 API
        self.comment_apis = ['set_benchmark', 'set_universe', 'run_daily', 'run_weekly', 'run_monthly']

        # run_daily 时间映射
        self.time_mapping = {
            'before_open': '09:00:00',
            'open': '09:30:00',
            'close': '14:50:00',
            'after_close': '15:30:00',
        }

    # ================================================================
    #  主转换入口
    # ================================================================

    def convert(self, jq_code: str, output_file: Optional[str] = None) -> str:
        self._reset_report()

        if self.verbose:
            print("=" * 70)
            print("聚宽 → 大QMT（内置Python）智能转换器 V1.0")
            print("=" * 70)

        # Step 1: 分析
        analysis = self._analyze_code(jq_code)

        # Step 2: 移除不支持API & 清理导入
        code = self._remove_unsupported(jq_code)

        # Step 3: 提取函数体和全局变量
        extracted = self._extract_code_blocks(code)

        # 从 initialize() 提取全局变量到模块级 + 保留非赋值行注入 init()
        init_body_lines = []
        if 'initialize' in extracted['functions']:
            init_lines = extracted['functions']['initialize']['body'].split('\n')
            i = 0
            while i < len(init_lines):
                line = init_lines[i]
                g_match = re.match(r'(\s*)g\.(\w+)\s*=\s*(.*)', line)
                if g_match:
                    var_name = g_match.group(2)
                    var_value = g_match.group(3).strip()
                    # 检测多行赋值
                    clean_val = var_value.split('#')[0].rstrip()
                    if clean_val and clean_val[-1] in ['[', '(', '{']:
                        close_b = {'[': ']', '(': ')', '{': '}'}[clean_val[-1]]
                        j = i + 1
                        while j < len(init_lines):
                            var_value += '\n' + init_lines[j].rstrip()
                            if init_lines[j].strip().startswith(close_b):
                                break
                            j += 1
                        i = j
                    var_value = re.sub(r'\bg\.(\w+)', r'gvar.\1', var_value)
                    full = f'gvar.{var_name} = {var_value}'
                    if not any(v.startswith(f'gvar.{var_name} =') for v in extracted['global_vars']):
                        extracted['global_vars'].append(self._standardize_codes(full))
                        self._add_mapping(f'g.{var_name} → gvar.{var_name}')
                else:
                    line = re.sub(r'\bg\.(\w+)', r'gvar.\1', line)
                    init_body_lines.append(line)
                i += 1
            body_text = '\n'.join(init_body_lines)
            body_text = body_text.replace('gvar.gvar.', 'gvar.')
            extracted['functions']['initialize']['body'] = body_text

        # Step 4: 对每个函数体应用转换管道
        all_func_names = set(extracted['functions'].keys())
        converted_functions = {}
        for func_name, func_info in extracted['functions'].items():
            body = func_info['body']
            body = self._convert_function_body(body)
            body = self._convert_trading_apis(body)
            body = self._convert_context_access(body)
            body = self._convert_bare_context(body)
            body = self._standardize_codes(body)
            body = self._fix_get_price_params(body)
            body = self._fix_date_formats(body)
            converted_functions[func_name] = {
                'body': body,
                'params': func_info['params'],
            }

        # 修正函数调用参数
        for func_name in converted_functions:
            converted_functions[func_name]['body'] = self._fix_func_calls(
                converted_functions[func_name]['body'], all_func_names)
        self._enforce_ranked_rotation(converted_functions)
        self._ensure_daily_state_resets(converted_functions)

        # Step 5: 生成最终脚本
        final_code = self._generate_script(
            global_vars=extracted['global_vars'],
            functions=converted_functions,
            analysis=analysis,
        )

        if output_file:
            with open(output_file, 'w', encoding='gbk') as f:
                f.write(final_code)

        if self.verbose:
            self._print_report()

        return final_code

    # ================================================================
    #  Step 1: 代码分析
    # ================================================================

    def _analyze_code(self, code: str) -> Dict:
        analysis = {
            'has_initialize': bool(re.search(r'def\s+initialize\s*\(', code)),
            'has_handle_data': bool(re.search(r'def\s+handle_data\s*\(', code)),
            'has_trading': False,
            'uses_get_current_data': False,
            'uses_fundamentals': False,
            'uses_get_factor_values': False,
            'uses_index_stocks': False,
            'timing_functions': [],
            'strategy_name': 'JQ转大QMT策略',
            'tushare_functions': [],  # 需要注入的 tushare 函数列表
        }

        if re.search(r'\b(order|order_value|order_target|order_target_value|order_target_percent)\s*\(', code):
            analysis['has_trading'] = True

        if re.search(r'\bget_current_data\s*\(', code):
            analysis['uses_get_current_data'] = True
            analysis['tushare_functions'].append('get_current_data')

        if re.search(r'\bget_fundamentals\s*\(', code):
            analysis['uses_fundamentals'] = True
            analysis['tushare_functions'].append('get_fundamentals_continuously')

        if re.search(r'\bget_factor_values\s*\(', code):
            analysis['uses_get_factor_values'] = True
            analysis['tushare_functions'].append('get_factor_values')

        if re.search(r'\bget_index_stocks\s*\(', code):
            analysis['uses_index_stocks'] = True

        if re.search(r'\bget_all_securities\s*\(', code):
            analysis['tushare_functions'].append('get_all_securities')

        if re.search(r'\bget_extras\s*\(', code):
            analysis['tushare_functions'].append('get_extras')

        if re.search(r'\bget_industry\s*\(', code):
            analysis['tushare_functions'].append('get_industry')

        # 去重
        analysis['tushare_functions'] = list(set(analysis['tushare_functions']))

        # 提取 timing_functions
        timing_patterns = [
            (r'^[^#]*\brun_daily\s*\(\s*(\w+)\s*,\s*([^)]+)\)', 'run_daily'),
            (r'^[^#]*\brun_weekly\s*\(\s*(\w+)\s*,\s*([^)]+)\)', 'run_weekly'),
            (r'^[^#]*\brun_monthly\s*\(\s*(\w+)\s*,\s*([^)]+)\)', 'run_monthly'),
        ]
        for pattern, ttype in timing_patterns:
            for m in re.finditer(pattern, code, re.MULTILINE):
                analysis['timing_functions'].append(
                    (ttype, m.group(1), m.group(2).strip()))

        return analysis

    # ================================================================
    #  Step 2: 移除不支持API
    # ================================================================

    def _remove_unsupported(self, code: str) -> str:
        for pattern in [r'^import\s+jqdata.*\n?', r'^from\s+jqdata\s+import.*\n?',
                         r'^from\s+jqfactor\s+import.*\n?']:
            if re.search(pattern, code, re.MULTILINE):
                code = re.sub(pattern, '', code, flags=re.MULTILINE)
                self._add_change('移除导入: jqdata/jqfactor')

        for api in self.unsupported_apis:
            pattern = rf'^[ \t]*{re.escape(api)}\s*\([^)]*\).*\n?'
            if re.search(pattern, code, re.MULTILINE):
                code = re.sub(pattern, '', code, flags=re.MULTILINE)
                self._add_change(f'移除不支持API: {api}()')

        for api in self.comment_apis:
            pattern = rf'^([ \t]*)({re.escape(api)}\s*\([^)]*\))'
            if re.search(pattern, code, re.MULTILINE):
                code = re.sub(pattern, r'\1# \2  # 大QMT在回测界面配置',
                              code, flags=re.MULTILINE)
                self._add_change(f'注释: {api}()')

        return code

    # ================================================================
    #  Step 3: 提取代码块
    # ================================================================

    def _extract_code_blocks(self, code: str) -> Dict:
        result = {'global_vars': [], 'functions': {}}
        lines = code.split('\n')
        i = 0
        global_lines = []

        while i < len(lines):
            line = lines[i]
            func_match = re.match(r'def\s+(\w+)\s*\(([^)]*)\)\s*:', line)

            if func_match:
                for gl in global_lines:
                    stripped = gl.strip()
                    if not stripped or stripped.startswith('#'):
                        continue
                    if stripped.startswith('import ') or stripped.startswith('from '):
                        continue
                    result['global_vars'].append(gl)
                global_lines = []

                func_name = func_match.group(1)
                func_params_str = func_match.group(2).strip()
                params = [p.strip() for p in func_params_str.split(',') if p.strip()]
                kept_params = [p for p in params
                               if p not in ('context',) and not p.startswith('context:')]
                new_params = ['ContextInfo'] + kept_params

                body_lines = []
                i += 1
                while i < len(lines):
                    # 只在遇到下一个 def 时才结束 body
                    if re.match(r'^def\s+\w+\s*\(', lines[i]):
                        break
                    body_lines.append(lines[i])
                    i += 1

                result['functions'][func_name] = {
                    'body': '\n'.join(body_lines),
                    'params': ', '.join(new_params),
                }
                continue
            else:
                stripped = line.strip()
                # 过滤掉多行赋值的续行（以引号/逗号/方括号开头的缩进行）
                if line.startswith(' ') or line.startswith('\t'):
                    if stripped.startswith("'") or stripped.startswith('"'):
                        pass  # skip continuation
                    elif stripped.startswith(',') or stripped.startswith(']') or stripped.startswith(')'):
                        pass  # skip continuation
                    elif stripped.startswith('#') or stripped == '':
                        pass  # skip indented comments/blanks
                    else:
                        global_lines.append(line)  # keep other indented lines
                elif stripped.startswith('#') or stripped == '':
                    global_lines.append(line)
                elif stripped.startswith('import ') or stripped.startswith('from '):
                    global_lines.append(line)
                else:
                    global_lines.append(line)
            i += 1

        return result

    # ================================================================
    #  Step 4a: 函数体基础转换
    # ================================================================

    def _convert_function_body(self, body: str) -> str:
        # log 映射
        for jq_log, daqmt_log in self.log_mapping.items():
            body = re.sub(rf'\b{re.escape(jq_log)}\s*\(', f'{daqmt_log}(', body)

        # g.xxx → gvar.xxx (but not gvar.gvar.)
        body = re.sub(r'\bg\.(\w+)', r'gvar.\1', body)
        body = body.replace('gvar.gvar.', 'gvar.')

        # portfolio.xxx → _get_portfolio(ContextInfo).xxx
        body = re.sub(r'\bportfolio\.', '_get_portfolio(ContextInfo).', body)

        # _get_all_securities( → get_all_securities(
        body = body.replace('_get_all_securities(', 'get_all_securities(')

        # current_dt → gvar._today_dt (全局替换，回测/实盘通用当前bar时间)
        body = body.replace('current_dt', 'gvar._today_dt')
        # record(key=val) → log_info(f'key={val}')
        body = re.sub(r"record\((\w+)=(\w+)\)", r"log_info(f'\1={\2}')", body)
        body = re.sub(r"record\(([^)]+)\)", r"log_info(f'\1')", body)
        # getattr(g, / hasattr(g, → gvar
        body = body.replace('getattr(g,', 'getattr(gvar,')
        body = body.replace('hasattr(g,', 'hasattr(gvar,')
        # previous_date → _previous_date(ContextInfo) (用\b避免匹配_previous_date中的previous_date)
        body = re.sub(r'\bprevious_date\b', '_previous_date(ContextInfo)', body)
        # context.current_dt 也已在前面的 context_access 中处理

        # API 名称映射（最长优先）
        sorted_apis = sorted(self.api_mapping.items(), key=lambda x: -len(x[0]))
        for jq_api, daqmt_api in sorted_apis:
            body = re.sub(rf'(?<![.\w]){re.escape(jq_api)}\s*\(', f'{daqmt_api}(', body)

        # 清理：移除 context 参数引用
        body = re.sub(r'\bcontext\.', '', body)

        return body

    def _ensure_daily_state_resets(self, functions: Dict[str, Dict]) -> None:
        """修补常见的日内下单标志，避免第一天后永久跳过买入。"""
        uses_buy_flag = any(
            re.search(r'\bgvar\.buy_executed_today\s*=\s*True\b', info['body'])
            for info in functions.values()
        )
        if not uses_buy_flag or 'reset_daily_flags' not in functions:
            return

        reset_body = textwrap.dedent(functions['reset_daily_flags']['body']).rstrip()
        has_reset = re.search(
            r'\bgvar\.buy_executed_today\s*=\s*False\b', reset_body)
        if not has_reset:
            functions['reset_daily_flags']['body'] = (
                reset_body + '\n'
                'gvar.buy_executed_today = False  # 允许下一个交易日重新执行买入'
            )
            self._add_change('补充 buy_executed_today 每日重置，避免轮动策略首日后停止买入')

    def _enforce_ranked_rotation(self, functions: Dict[str, Dict]) -> None:
        """修补五福类策略的旧候选池保留逻辑，严格按当日排名轮动。"""
        func = functions.get('get_final_ranked_etfs')
        if not func:
            return
        body = func['body']
        pattern = re.compile(
            r'^(?P<indent>[ \t]*)# ========== 第四步：结合当前持仓进行调整 ==========\s*$'
            r'.*?(?=^[ \t]*log_buffer\.append\(f"【最终目标】)',
            re.MULTILINE | re.DOTALL,
        )
        match = pattern.search(body)
        if not match:
            return
        indent = match.group('indent')
        lines = [
            '# ========== 第四步：严格按当天排名确定目标持仓 ==========',
            '# 旧逻辑会保留仍在候选池内的旧持仓，导致 holdings_num=1 时无法每日轮动。',
            'log_buffer.append("")',
            'log_buffer.append(">>> 第四步：按当天排名确定目标持仓 <<<")',
            'current_holdings = [sec for sec, pos in _get_portfolio(ContextInfo).positions.items() if pos.total_amount > 0]',
            'final_result = candidate_pool[:gvar.holdings_num]',
            "target_codes = [item['etf'] for item in final_result]",
            'rotated_out = [code for code in current_holdings if code not in target_codes]',
            'rotated_in = [code for code in target_codes if code not in current_holdings]',
            'log_buffer.append(f"当前持仓ETF：{current_holdings}")',
            'log_buffer.append(f"【当日排名目标】{target_codes}")',
            'log_buffer.append(f"【轮动卖出】{rotated_out or \'无\'}")',
            'log_buffer.append(f"【轮动买入】{rotated_in or \'无\'}")',
        ]
        replacement = '\n'.join(indent + line for line in lines) + '\n'
        func['body'] = body[:match.start()] + replacement + body[match.end():]
        self._add_change('将候选池旧持仓保留逻辑改为严格按当日排名轮动')

    # ================================================================
    #  Step 4b: 交易API转换
    # ================================================================

    def _convert_trading_apis(self, body: str) -> str:
        result_lines = []
        for line in body.split('\n'):
            stripped = line.strip()
            indent = line[:len(line) - len(line.lstrip())]

            if 'order_target_percent(' in stripped:
                result_lines.append(self._conv_order_target_percent(stripped, indent))
            elif 'order_target_value(' in stripped:
                result_lines.append(self._conv_order_target_value(stripped, indent))
            elif 'order_target(' in stripped:
                result_lines.append(self._conv_order_target(stripped, indent))
            elif 'order_value(' in stripped:
                result_lines.append(self._conv_order_value(stripped, indent))
            elif re.search(r'\border\s*\(', stripped) and 'cancel_order' not in stripped:
                result_lines.append(self._conv_order(stripped, indent))
            elif 'cancel_order(' in stripped:
                result_lines.append(self._conv_cancel_order(stripped, indent))
            else:
                result_lines.append(line)

        return '\n'.join(result_lines)

    def _conv_order(self, stripped: str, indent: str) -> str:
        m = re.search(r'\border\s*\(\s*([^,]+)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)', stripped)
        if m:
            sec, amt = m.group(1), m.group(2)
            if float(amt) > 0:
                self._add_mapping(f'order({sec}, {amt}) → passorder(买入)')
                return (
                    f'{indent}_price = ContextInfo.get_market_data_ex('
                    f'fields=["close"], stock_code=[{sec}], period="1d", count=1, '
                    f'dividend_type="front", subscribe=True)\n'
                    f'{indent}_price = _price[{sec}]["close"].iloc[-1] if {sec} in _price else 0\n'
                    f'{indent}if _price > 0:\n'
                    f"{indent}    _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                    f'{indent}    passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                    f'PRTYPE_OPPOSITEBEST, -1, {int(float(amt))}, STRATEGY_NAME, 0, _uoi, ContextInfo)'
                )
            elif float(amt) < 0:
                self._add_mapping(f'order({sec}, {amt}) → passorder(卖出)')
                return (
                    f'{indent}_price = ContextInfo.get_market_data_ex('
                    f'fields=["close"], stock_code=[{sec}], period="1d", count=1, '
                    f'dividend_type="front", subscribe=True)\n'
                    f'{indent}_price = _price[{sec}]["close"].iloc[-1] if {sec} in _price else 0\n'
                    f'{indent}if _price > 0:\n'
                    f"{indent}    _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                    f'{indent}    passorder(OPTYPE_SELL, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                    f'PRTYPE_OPPOSITEBEST, -1, {int(abs(float(amt)))}, STRATEGY_NAME, 0, _uoi, ContextInfo)'
                )
            else:
                return f'{indent}# order({sec}, 0) — 无需操作'
        self._add_warning(f'order() 格式无法识别: {stripped[:60]}')
        return f'{indent}{stripped}'

    def _conv_order_value(self, stripped: str, indent: str) -> str:
        m = re.search(r'order_value\s*\(\s*([^,]+)\s*,\s*([^)]+)\s*\)', stripped)
        if m:
            sec, val = m.group(1), m.group(2)
            self._add_mapping(f'order_value({sec}, {val}) → 按金额买入')
            return (
                f'{indent}# order_value({sec}, {val}) → 按金额买入\n'
                f'{indent}_price = ContextInfo.get_market_data_ex('
                f'fields=["close"], stock_code=[{sec}], period="1d", count=1, '
                f'dividend_type="front", subscribe=True)\n'
                f'{indent}_price = _price[{sec}]["close"].iloc[-1] if {sec} in _price else 0\n'
                f'{indent}if _price > 0:\n'
                f'{indent}    _volume = int(({val}) / _price / 100) * 100\n'
                f'{indent}    if _volume > 0:\n'
                f"{indent}        _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}        passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _volume, STRATEGY_NAME, 0, _uoi, ContextInfo)'
            )
        return f'{indent}{stripped}'

    def _conv_order_target(self, stripped: str, indent: str) -> str:
        m = re.search(r'order_target\s*\(\s*([^,]+)\s*,\s*([^)]+)\s*\)', stripped)
        if m:
            sec, target = m.group(1), m.group(2)
            self._add_mapping(f'order_target({sec}, {target}) → 调仓')
            return (
                f'{indent}# order_target({sec}, {target}) → 调整持仓\n'
                f'{indent}_current, _closeable = _get_position_volumes({sec})\n'
                f'{indent}_diff = ({target}) - _current\n'
                f'{indent}if _diff > 0:\n'
                f"{indent}    _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}    passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _diff, STRATEGY_NAME, 0, _uoi, ContextInfo)\n'
                f'{indent}elif _diff < 0:\n'
                f'{indent}    _sell_volume = min(abs(_diff), _closeable)\n'
                f'{indent}    if _sell_volume > 0:\n'
                f"{indent}        _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}        passorder(OPTYPE_SELL, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _sell_volume, STRATEGY_NAME, 0, _uoi, ContextInfo)'
            )
        return f'{indent}{stripped}'

    def _conv_order_target_value(self, stripped: str, indent: str) -> str:
        m = re.search(r'order_target_value\s*\(\s*([^,]+)\s*,\s*([^)]+)\s*\)', stripped)
        if m:
            sec, tval = m.group(1), m.group(2)
            if tval.strip() == '0':
                return self._conv_order_target(
                    stripped.replace('order_target_value', 'order_target'), indent)
            self._add_mapping(f'order_target_value({sec}, {tval}) → 按金额调仓')
            return (
                f'{indent}# order_target_value({sec}, {tval}) → 按金额调仓\n'
                f'{indent}_price = ContextInfo.get_market_data_ex('
                f'fields=["close"], stock_code=[{sec}], period="1d", count=1, '
                f'dividend_type="front", subscribe=True)\n'
                f'{indent}_price = _price[{sec}]["close"].iloc[-1] if {sec} in _price else 0\n'
                f'{indent}if _price > 0:\n'
                f'{indent}    _target_vol = int(({tval}) / _price / 100) * 100\n'
                f'{indent}    _current, _closeable = _get_position_volumes({sec})\n'
                f'{indent}    _diff = _target_vol - _current\n'
                f'{indent}    if _diff > 0:\n'
                f"{indent}        _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}        passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _diff, STRATEGY_NAME, 0, _uoi, ContextInfo)\n'
                f'{indent}    elif _diff < 0:\n'
                f'{indent}        _sell_volume = min(abs(_diff), _closeable)\n'
                f'{indent}        if _sell_volume > 0:\n'
                f"{indent}            _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}            passorder(OPTYPE_SELL, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _sell_volume, STRATEGY_NAME, 0, _uoi, ContextInfo)'
            )
        return f'{indent}{stripped}'

    def _conv_order_target_percent(self, stripped: str, indent: str) -> str:
        m = re.search(r'order_target_percent\s*\(\s*([^,]+)\s*,\s*([^)]+)\s*\)', stripped)
        if m:
            sec, pct = m.group(1), m.group(2)
            self._add_mapping(f'order_target_percent({sec}, {pct}) → 百分比调仓')
            return (
                f'{indent}# order_target_percent({sec}, {pct}) → 百分比调仓\n'
                f'{indent}_acct = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ACCOUNT")[0]\n'
                f'{indent}_total = _acct.m_dBalance\n'
                f'{indent}_target_value = _total * ({pct})\n'
                f'{indent}_price = ContextInfo.get_market_data_ex('
                f'fields=["close"], stock_code=[{sec}], period="1d", count=1, '
                f'dividend_type="front", subscribe=True)\n'
                f'{indent}_price = _price[{sec}]["close"].iloc[-1] if {sec} in _price else 0\n'
                f'{indent}if _price > 0:\n'
                f'{indent}    _target_vol = int(_target_value / _price / 100) * 100\n'
                f'{indent}    _current, _closeable = _get_position_volumes({sec})\n'
                f'{indent}    _diff = _target_vol - _current\n'
                f'{indent}    if _diff > 0:\n'
                f"{indent}        _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}        passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _diff, STRATEGY_NAME, 0, _uoi, ContextInfo)\n'
                f'{indent}    elif _diff < 0:\n'
                f'{indent}        _sell_volume = min(abs(_diff), _closeable)\n'
                f'{indent}        if _sell_volume > 0:\n'
                f"{indent}            _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}            passorder(OPTYPE_SELL, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _sell_volume, STRATEGY_NAME, 0, _uoi, ContextInfo)'
            )
        return f'{indent}{stripped}'

    def _conv_cancel_order(self, stripped: str, indent: str) -> str:
        m = re.search(r'cancel_order\s*\(\s*([^)]+)\s*\)', stripped)
        if m:
            self._add_mapping(f'cancel_order({m.group(1)}) → cancel()')
            return (
                f'{indent}# cancel_order({m.group(1)}) → 大QMT 撤单\n'
                f'{indent}cancel({m.group(1)}, ACCOUNT_ID, ACCOUNT_TYPE, ContextInfo)'
            )
        return f'{indent}{stripped}'

    # ================================================================
    #  Step 4c: context 访问转换
    # ================================================================

    def _convert_context_access(self, body: str) -> str:
        # context.portfolio.total_value
        body = re.sub(
            r'context\.portfolio\.total_value',
            'get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ACCOUNT")[0].m_dBalance',
            body)

        # context.portfolio.available_cash
        body = re.sub(
            r'context\.portfolio\.available_cash',
            'get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ACCOUNT")[0].m_dAvailable',
            body)

        # context.portfolio.positions[code].total_amount
        body = re.sub(
            r"context\.portfolio\.positions\[([^\]]+)\]\.total_amount",
            r"_get_position_amount(\1)",
            body)

        # context.portfolio.positions[code].value
        body = re.sub(
            r"context\.portfolio\.positions\[([^\]]+)\]\.value",
            r"_get_position_value(\1)",
            body)

        # context.portfolio.positions[code].closeable_amount
        body = re.sub(
            r"context\.portfolio\.positions\[([^\]]+)\]\.closeable_amount",
            r"_get_position_available(\1)",
            body)

        # context.run_info → ContextInfo
        body = re.sub(r'\bcontext\.run_info\b', 'ContextInfo', body)

        return body

    def _convert_bare_context(self, body: str) -> str:
        """处理单独出现的 context 变量（不是 context.xxx 的）"""
        # context 作为独立变量出现：context) → ContextInfo), (context, → (ContextInfo, etc.
        body = body.replace('context)', 'ContextInfo)')
        body = body.replace('(context,', '(ContextInfo,')
        body = body.replace(', context)', ', ContextInfo)')
        body = body.replace('(context)', '(ContextInfo)')
        body = re.sub(r', context\b', ', ContextInfo', body)
        body = re.sub(r'\bcontext\b(?=\s*[=,])', 'ContextInfo', body)
        return body

    # ================================================================
    #  Step 4d: 代码标准化
    # ================================================================

    def _standardize_codes(self, body: str) -> str:
        body = body.replace('.XSHG', '.SH')
        body = body.replace('.XSHE', '.SZ')
        return body

    def _fix_get_price_params(self, body: str) -> str:
        """移除大QMT不支持的 get_market_data_ex 参数"""
        import re as re2
        body = re2.sub(r"\bperiod\s*=\s*['\"]daily['\"]", 'period="1d"', body)
        body = re2.sub(r"\bperiod\s*=\s*['\"]minute['\"]", 'period="1m"', body)
        body = re2.sub(r',\s*skip_paused\s*=\s*(True|False)', '', body)
        body = re2.sub(r',\s*fq\s*=\s*.pre.', '', body)
        body = re2.sub(r',\s*panel\s*=\s*(True|False)', '', body)
        body = re2.sub(r',\s*fill_paused\s*=\s*(True|False)', '', body)
        return body

    def _fix_date_formats(self, body: str) -> str:
        """日期格式修正"""
        # datetime.date(2024,1,1) → '20240101'
        body = re.sub(
            r'datetime\.date\((\d+)\s*,\s*(\d+)\s*,\s*(\d+)\)',
            r"f'{\1}{\2:02d}{\3:02d}'", body)
        # datetime.datetime(...) → 保留，大QMT 支持
        return body

    def _fix_func_calls(self, body: str, all_func_names: set) -> str:
        """将策略函数调用补充 ContextInfo 第一参数"""
        for fname in all_func_names:
            if fname in ('initialize', 'handle_data'):
                continue
            # func(x, ...) → func(ContextInfo, ...) 除非第一个参数已经是 ContextInfo
            body = re.sub(
                rf'\b{fname}\((?!ContextInfo)',
                f'{fname}(ContextInfo, ', body)
        return body

    # ================================================================
    #  Step 5: 生成脚本
    # ================================================================

    def _generate_script(self, global_vars: List[str],
                         functions: Dict[str, Dict], analysis: Dict) -> str:
        parts = []

        # ---- 文件头 ----
        parts.extend([
            '#encoding:gbk',
            '"""',
            f'聚宽策略 → 大QMT 自动转换 (V3.0) — 回测实盘一体版',
            '"""',
            '',
            'import os',
            'import json',
            'import math',
            'import numpy as np',
            'import pandas as pd',
            'from datetime import datetime, time, timedelta',
            '',
            '# ========================================',
            '# 参数配置（请修改为实际值）',
            '# ========================================',
            f"ACCOUNT_ID = '{self.account_id}'",
            "ACCOUNT_TYPE = 'STOCK'",
            "ACCOUNT_MODE = 'MONEY'      # MONEY=固定金额, RATIO=按账户比例",
            "ACCOUNT_MONEY = 50000       # ACCOUNT_MODE为MONEY时有效",
            "ACCOUNT_RATIO = 0.3         # ACCOUNT_MODE为RATIO时有效",
            "ORDER_TIMEOUT = 60             # 订单超时秒数",
            "STRATEGY_TRADETIME = '09:45:00'  # 实盘交易时间 HH:MM:SS",
            "STRATEGY_PATH = r'D:\\量化策略'  # 策略文件存储路径",
            "STRATEGY_NAME = 'JQ转大QMT策略'",
            "TOKEN = '请填入自己Tushare的token'  # 使用tushare数据函数时必填",
            '',
            '# ========================================',
            '# 首次使用：安装 tushare 到大QMT内置Python',
            '# ========================================',
            '# 大QMT内置Python默认不包含tushare，需手动安装一次：',
            '#   打开命令行，执行（路径改为你的QMT安装目录）：',
            '#   "D:\\国金QMT交易端模拟\\bin.x64\\python.exe" -m pip install tushare',
            '# 安装完成后重启大QMT即可',
            '',
            '# ========================================',
            '# passorder 下单常量（勿修改）',
            '# ========================================',
            'OPTYPE_BUY = 23',
            'OPTYPE_SELL = 24',
            'ORDER_TYPE_VOLUME = 1101',
            'ORDER_TYPE_MONEY = 1102',
            'PRTYPE_FIXED = 11',
            'PRTYPE_OPPOSITEBEST = 14',
            '',
            '# ========================================',
            '# 全局变量',
            '# ========================================',
            'class GlobalVariable:',
            '    pass',
            'gvar = GlobalVariable()',
            'gvar.is_backtest = True    # init()中自动设置',
            'gvar.quick_trade = 0       # 回测=0, 实盘=1',
            'gvar.stg_start_dt = datetime.now()',
            'gvar.strategy_position = {}  # 策略持仓 {code: {"volume": int}}',
            'gvar.canceling_order_id_list = []  # 待撤单ID列表',
            'gvar.strategy_folder = None',
            'gvar.position_file = None',
            'gvar.tradelog_file = None',
        ])

        if global_vars:
            parts.extend(global_vars)
        else:
            parts.append('# 无全局变量')
        parts.append('')

        # ---- 辅助函数 ----
        parts.append('# ========================================')
        parts.append('# 辅助函数')
        parts.append('# ========================================')
        parts.append('')
        parts.append('# 注: timetag_to_datetime 是大QMT内置函数，无需定义')
        parts.append('')

        # ---- DataAPI 兼容层（聚宽风格 DataFrame）----
        parts.append('# ========================================')
        parts.append('# DataAPI 兼容层')
        parts.append('# ========================================')
        parts.extend(self._gen_data_compat())
        parts.append('')

        # ---- V2 实盘基础设施（交易策略必需）----
        if analysis.get('has_trading'):
            parts.append('')
            parts.extend(self._gen_v2_infrastructure())
            parts.append('')

        # _get_position_amount 辅助
        if analysis.get('has_trading'):
            parts.extend([
                'def _get_position_volumes(code):',
                '    """返回(总持仓, 可卖持仓)，兼容QMT回测中可卖数量延迟刷新。"""',
                '    for _p in get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION"):',
                '        if _p.m_strInstrumentID + "." + _p.m_strExchangeID == code:',
                '            _total = int(getattr(_p, "m_nVolume", 0) or 0)',
                '            _closeable = int(getattr(_p, "m_nCanUseVolume", 0) or 0)',
                '            if getattr(gvar, "is_backtest", False) and _total > 0 and _closeable <= 0:',
                '                _closeable = _total',
                '            return _total, _closeable',
                '    return 0, 0',
                '',
                'def _get_position_amount(code):',
                '    """获取持仓数量"""',
                '    return _get_position_volumes(code)[0]',
                '',
                'def _get_position_available(code):',
                '    """获取可用持仓"""',
                '    return _get_position_volumes(code)[1]',
                '',
                'def _get_position_value(code):',
                '    """获取持仓市值"""',
                '    _pos_list = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION")',
                '    for _p in _pos_list:',
                '        if _p.m_strInstrumentID + "." + _p.m_strExchangeID == code:',
                '            return _p.m_dMarketValue',
                '    return 0',
                '',
            ])

        # _get_trading_dates 辅助
        parts.extend([
            'def _get_trading_dates(start_date=None, end_date=None, start_time=None, end_time=None):',
            '    """获取交易日期列表"""',
            '    _st = start_time or start_date or ""',
            '    _et = end_time or end_date or ""',
            '    if hasattr(_st, "strftime"): _st = _st.strftime("%Y%m%d")',
            '    if hasattr(_et, "strftime"): _et = _et.strftime("%Y%m%d")',
            '    _df = gvar._ctx.get_market_data_ex(',
            '        fields=["close"], stock_code=["000300.SH"], period="1d",',
            '        start_time=str(_st), end_time=str(_et), dividend_type="none")',
            '    if "000300.SH" in _df:',
            '        return list(_df["000300.SH"].index)',
            '    return []',
            '',
        ])

        # _previous_date helper
        parts.extend([
            'def _previous_date(ContextInfo):',
            '    """获取上一个交易日"""',
            '    today = timetag_to_datetime(ContextInfo.get_bar_timetag(ContextInfo.barpos), \"%Y%m%d\")',
            '    dl = ContextInfo.get_market_data_ex(fields=[\"close\"], stock_code=[\"000300.SH\"], period=\"1d\", end_time=today, count=3, dividend_type=\"none\")',
            '    if \"000300.SH\" in dl:',
            '        idx = list(dl[\"000300.SH\"].index)',
            '        return idx[-2] if len(idx) >= 2 else today',
            '    return today',
            '',
        ])

        # _get_position_dict + _PortfolioCompat (trading strategies)
        if analysis.get('has_trading'):
            parts.extend([
                'def _get_position_dict(ContextInfo):',
                '    """获取持仓字典 {code: Pos对象}"""',
                '    import types',
                '    result = {}',
                '    for p in get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION"):',
                '        code = p.m_strInstrumentID + "." + p.m_strExchangeID',
                '        total_volume, closeable_volume = _get_position_volumes(code)',
                '        pos = types.SimpleNamespace()',
                '        pos.security = code',
                '        pos.total_amount = total_volume',
                '        pos.closeable_amount = closeable_volume',
                '        pos.avg_cost = p.m_dOpenPrice',
                '        pos.price = 0',
                '        pos.value = p.m_dMarketValue',
                '        result[code] = pos',
                '    return result',
                '',
                'class _PortfolioCompat:',
                '    """聚宽 portfolio 兼容对象"""',
                '    def __init__(self, ContextInfo):',
                '        self._ctx = ContextInfo',
                '        self._acct = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ACCOUNT")[0]',
                '    @property',
                '    def total_value(self):',
                '        return self._acct.m_dBalance',
                '    @property',
                '    def available_cash(self):',
                '        return self._acct.m_dAvailable',
                '    @property',
                '    def positions(self):',
                '        return _get_position_dict(self._ctx)',
                '',
                'def _get_portfolio(ContextInfo):',
                '    return _PortfolioCompat(ContextInfo)',
                '',
            ])

        if analysis.get('uses_get_current_data'):
            parts.extend([
                'class _CurrentDataDict(dict):',
                '    """容错字典：不存在的代码返回默认对象"""',
                '    def __missing__(self, key):',
                '        obj = type("_DefaultData", (), {})()',
                '        obj.last_price = np.nan; obj.close = np.nan; obj.paused = False',
                '        obj.high_limit = 9999; obj.low_limit = 0',
                '        obj.is_st = False; obj.day_open = 0; obj.volume = 0',
                '        obj.name = key',
                '        return obj',
                '',
                'def _get_current_data_compat(codes=None):',
                '    """兼容聚宽 get_current_data 的数据结构',
                '    回测用 get_market_data_ex(1d)，实盘用 get_full_tick"""',
                '    _result = _CurrentDataDict()',
                '    if codes is None:',
                '        return _result',
                '    if gvar.is_backtest:',
                '        today = gvar._today',
                '        raw = gvar._ctx.get_market_data_ex(fields=[\"close\"], stock_code=codes, period=\"1d\", end_time=today, count=1, dividend_type=\"front\")',
                '        for _code in codes:',
                '            if _code in raw and raw[_code] is not None and len(raw[_code]) > 0:',
                '                _tick = raw[_code][\"close\"].iloc[-1]',
                '                obj = type(\"_DataObj\", (), {})()',
                '                obj.close = _tick; obj.last_price = _tick; obj.high = _tick; obj.low = _tick',
                '                obj.open = _tick; obj.volume = 0; obj.openInt = 0; obj.paused = False',
                '                obj.high_limit = _tick * 1.1; obj.low_limit = _tick * 0.9',
                '                obj.is_st = False; obj.day_open = _tick; obj.name = _code',
                '                _result[_code] = obj',
                '    else:',
                '        _ticks = ContextInfo.get_full_tick(codes)',
                '        for _code, _tick in _ticks.items():',
                '            if _tick:',
                '                obj = type(\"_DataObj\", (), {})()',
                '                obj.close = _tick.get(\"lastPrice\", 0)',
                '                obj.high = _tick.get(\"high\", 0)',
                '                obj.low = _tick.get(\"low\", 0)',
                '                obj.open = _tick.get(\"open\", 0)',
                '                obj.volume = _tick.get(\"volume\", 0)',
                '                obj.last_price = _tick.get(\"lastPrice\", 0)',
                '                obj.openInt = _tick.get(\"openInt\", 0)',
                '                obj.paused = _tick.get(\"openInt\", 0) in [1, 17]',
                '                _result[_code] = obj',
                '    return _result',
                '',
            ])

        if analysis.get('uses_index_stocks'):
            parts.extend([
                'def _get_all_securities():',
                '    """获取所有A股"""',
                '    return ContextInfo.get_stock_list_in_sector("沪深A股")',
                '',
                'def _get_security_info(code):',
                '    """获取标的信息"""',
                '    return ContextInfo.get_instrument_detail(code)',
                '',
            ])

        # ---- Tushare 数据函数注入 ----
        tushare_funcs = analysis.get('tushare_functions', [])
        if tushare_funcs and _get_tushare_injection:
            try:
                tushare_code = _get_tushare_injection(tushare_funcs, tushare_token='')
                if tushare_code:
                    # 修正 tushare 初始化：使用 TOKEN 变量
                    tushare_code = tushare_code.replace(
                        "ts.set_token('test_token')",
                        "ts.set_token(TOKEN)")
                    tushare_code = tushare_code.replace(
                        '_ts_pro = ts.pro_api()',
                        'pro = ts.pro_api()')
                    parts.append(tushare_code)
                    parts.append('')
                    self._add_change('注入 tushare 数据函数（ts.set_token(TOKEN)）')
            except Exception:
                pass

        # ---- 策略函数 ----
        parts.append('# ========================================')
        parts.append('# 策略函数')
        parts.append('# ========================================')
        parts.append('')

        for func_name, func_info in functions.items():
            if func_name in ('initialize',):
                continue  # 已注入 init()
            if func_name in ('handle_data',):
                continue  # 已注入 handlebar
            body = func_info['body']
            params = func_info['params']
            parts.append(f'def {func_name}({params}):')
            if body.strip():
                dedented = textwrap.dedent(body)
                parts.append(textwrap.indent(dedented, '    '))
            else:
                parts.append('    pass')
            parts.append('')
            parts.append('')

        # ---- init 函数 ----
        parts.append('# ========================================')
        parts.append('# 策略入口')
        parts.append('# ========================================')
        parts.append('')
        parts.append('def init(ContextInfo):')
        parts.append('    """策略初始化"""')
        parts.append('    ContextInfo.set_account(ACCOUNT_ID)')
        parts.append('')
        parts.append('    # 判断回测/实盘模式')
        parts.append('    gvar.is_backtest = ContextInfo.do_back_test')
        parts.append('    gvar.quick_trade = 0 if gvar.is_backtest else 1')
        parts.append(f"    print(f'{{STRATEGY_NAME}}: {{\"回测\" if gvar.is_backtest else \"实盘\"}}模式')")
        parts.append('')

        # 注入 initialize() 非赋值行（run_daily / log.info 等）
        if 'initialize' in functions:
            init_body = functions['initialize']['body']
            if init_body.strip():
                parts.append('    # ===== 原聚宽 initialize() =====')
                for line in init_body.split('\n'):
                    stripped = line.strip()
                    # 跳过不支持的API
                    skip = False
                    for api in self.unsupported_apis + self.comment_apis:
                        if stripped.startswith(api):
                            parts.append(f'    # {stripped}  # 大QMT不支持，已移除')
                            skip = True
                            break
                    if skip:
                        continue
                    if stripped and not stripped.startswith('#'):
                        parts.append(f'    {line}' if not line.startswith('    ') else line)
                    elif stripped.startswith('#'):
                        parts.append(line)
                    else:
                        parts.append('')
                parts.append('')
        parts.append('')
        # V2 实盘基础设施初始化
        if analysis.get('has_trading'):
            parts.append('')
            parts.append('    # 初始化策略文件（仅实盘）')
            parts.append('    init_strategy_files()')
            parts.append('    load_strategy_position()')
            parts.append('    verify_and_update_position()')
            parts.append('    handle_history_orders(ContextInfo)')

        parts.append('    if gvar.is_backtest:')
        parts.append('        print(\'回测模式 — 通过 handlebar K线驱动\')')
        parts.append('    else:')
        parts.append('        print(\'实盘模式 — 通过 run_time 定时任务驱动\')')

        # 生成 run_time 调用（实盘模式）+ V2 订单管理
        if analysis['timing_functions'] or analysis.get('has_trading'):
            parts.append('')
            parts.append('        # ===== 实盘定时任务 =====')
            parts.append('')
            parts.append('        # 交易时间计算')
            parts.append('        from datetime import datetime, timedelta')
            parts.append('        if datetime.now().strftime("%H:%M:%S") <= STRATEGY_TRADETIME:')
            parts.append('            stg_run_time = gvar.stg_start_dt.strftime("%Y-%m-%d") + " " + STRATEGY_TRADETIME')
            parts.append('        elif datetime.now().strftime("%H:%M:%S") < "15:00:00":')
            parts.append('            stg_run_time = (datetime.now() + timedelta(seconds=3)).strftime("%Y-%m-%d %H:%M:%S")')
            parts.append('        else:')
            parts.append('            stg_run_time = (gvar.stg_start_dt + timedelta(days=1)).strftime("%Y-%m-%d") + " " + STRATEGY_TRADETIME')
            parts.append('')

            # V2 order management timers
            if analysis.get('has_trading'):
                parts.append('        # 订单超时检查（每10秒）')
                parts.append("        ContextInfo.run_time('handle_pending_orders', '10nSecond', stg_run_time)")
                parts.append('        # 撤单重下（每2秒）')
                parts.append("        ContextInfo.run_time('handle_canceling_orders', '2nSecond', stg_run_time)")
                parts.append('')

            # Trade time
            for ttype, fname, params in analysis['timing_functions']:
                if ttype == 'run_daily':
                    time_str = self._parse_run_daily_time(params)
                    parts.append(f"        # 原: {ttype}({fname}, {params})")
                    parts.append(f"        _run_time = gvar.stg_start_dt.strftime('%Y-%m-%d') + ' ' + STRATEGY_TRADETIME")
                    parts.append(f"        ContextInfo.run_time('{fname}', '1nDay',"
                                 f" gvar.stg_start_dt.strftime('%Y-%m-%d') + ' {time_str}')")
                elif ttype == 'run_weekly':
                    parts.append(f"        # 原: {ttype}({fname}, {params})")
                    parts.append(f"        # 注: 大QMT 不直接支持指定星期，在 {fname} 内判断 weekday")
                    parts.append(f"        ContextInfo.run_time('{fname}', '1nDay',"
                                 f" gvar.stg_start_dt.strftime('%Y-%m-%d') + ' 09:30:00')")
                elif ttype == 'run_monthly':
                    parts.append(f"        # 原: {ttype}({fname}, {params})")
                    parts.append(f"        ContextInfo.run_time('{fname}', '1nDay',"
                                 f" gvar.stg_start_dt.strftime('%Y-%m-%d') + ' 09:30:00')")
            self._add_change(f'添加实盘 run_time 定时任务 ({len(analysis["timing_functions"])}个)')

        parts.append('')
        parts.append('')
        parts.append('def handlebar(ContextInfo):')
        parts.append('    """K线驱动回调（仅回测模式执行）"""')
        parts.append('    if not gvar.is_backtest:')
        parts.append('        return')
        parts.append('    today = timetag_to_datetime('
                      "ContextInfo.get_bar_timetag(ContextInfo.barpos), '%Y%m%d')")
        parts.append('    if getattr(gvar, "_last_handlebar_date", None) == today:')
        parts.append('        return  # 分钟回测同一天可能多次回调，日调仓只执行一次')
        parts.append('    gvar._last_handlebar_date = today')
        parts.append(f"    print(f'---{{today}}---')")
        parts.append('    gvar._ctx = ContextInfo')
        parts.append('    gvar._today = today')
        parts.append('    gvar._today_dt = datetime.strptime(today, \"%Y%m%d\")')
        parts.append('')
        # 回测时：按顺序调用 run_daily 注册的函数（同一个 handlebar 只调用一次）
        if analysis['timing_functions']:
            called = set()
            for ttype, fname, _ in analysis['timing_functions']:
                if fname not in called and fname in functions:
                    parts.append(f'    {fname}(ContextInfo)')
                    called.add(fname)
            if called:
                self._add_change(f'handlebar 回测调用: {list(called)}')
        elif analysis['has_handle_data'] and 'handle_data' in functions:
            parts.append('    handle_data(ContextInfo)')

        parts.append('')

        # ---- 回测实盘一体说明 ----
        parts.append('# ========================================')
        parts.append('# 回测实盘一体说明')
        parts.append('# ========================================')
        parts.append('# 回测模式: handlebar() 按K线周期驱动策略逻辑')
        parts.append('# 实盘模式: init() 中的 ContextInfo.run_time() 定时任务驱动')
        parts.append('# 切换方式: 由 ContextInfo.do_back_test 自动判断')
        parts.append('# 回测模式 quick_trade=0，实盘模式 quick_trade=1')
        if analysis['timing_functions']:
            parts.append('# 实盘定时任务已在 init() 中注册:')
            for ttype, fname, params in analysis['timing_functions']:
                parts.append(f'#   {ttype}({fname}, {params})')
        parts.append('')

        # ---- 转换报告注释 ----
        parts.append('# ========================================')
        parts.append('# 转换信息')
        parts.append('# ========================================')
        parts.append(f"# 转换时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        parts.append(f'# 转换器版本: JQToDaQmtConverter V3.0')
        parts.append('# 原始平台: 聚宽 (JoinQuant)')
        parts.append('# 目标平台: 大QMT (内置 Python 策略引擎)')
        if analysis['timing_functions']:
            parts.append('# 定时任务:')
            for ttype, fname, params in analysis['timing_functions']:
                parts.append(f'#   {ttype}({fname}, {params})')
        parts.append('')

        return '\n'.join(parts)

    # ================================================================
    #  辅助：解析 run_daily 时间参数
    # ================================================================

    def _parse_run_daily_time(self, params: str) -> str:
        """解析 run_daily 的时间参数，返回 HH:MM:SS"""
        params = params.strip()

        # run_daily(func, time='09:30')
        time_match = re.search(r"time\s*=\s*['\"](\d{2}:\d{2})['\"]", params)
        if time_match:
            return time_match.group(1) + ':00'

        # run_daily(func, 'open') / run_daily(func, 'close') etc.
        for key, val in self.time_mapping.items():
            if key in params:
                return val

        # run_daily(func, time='every_bar')
        if 'every_bar' in params:
            return '09:30:00'

        return '09:30:00'

    def _parse_run_weekly_params(self, params: str):
        """解析 run_weekly 参数，返回 (weekday, time_str)"""
        parts = [p.strip() for p in params.split(',')]
        weekday = 1  # 默认周一
        time_str = '09:30:00'

        for p in parts:
            if 'weekday' in p:
                wm = re.search(r'weekday\s*=\s*(\d+)', p)
                if wm:
                    weekday = int(wm.group(1))
            elif 'time' in p:
                tm = re.search(r"time\s*=\s*['\"](\d{2}:\d{2})['\"]", p)
                if tm:
                    time_str = tm.group(1) + ':00'

        return weekday, time_str

    # ================================================================
    #  DataAPI 兼容层
    # ================================================================

    def _gen_data_compat(self) -> List[str]:
        """生成 {code: DataFrame} → 聚宽风格 DataFrame 的兼容层"""
        return [
            '# ---- 聚宽数据兼容层 ----',
            'class _PriceData:',
            '    """聚宽多标的 DataFrame 兼容（支持 df[code]/df[field]/iloc/loc/pivot/groupby）"""',
            '    def __init__(self, data):',
            '        self._df = data  # pandas DataFrame with columns: time, code, field1, field2...',
            '',
            '    def __getitem__(self, key):',
            '        if key in self._df.columns and key != \"code\":',
            '            return self._df.pivot(index=\"time\", columns=\"code\", values=key)',
            '        df = self._df[self._df[\"code\"] == key]',
            '        if not df.empty:',
            '            return df.set_index(\"time\").drop(columns=[\"code\"])',
            '        return pd.DataFrame()',
            '',
            '    @property',
            '    def empty(self):',
            '        return self._df.empty',
            '',
            '    @property',
            '    def iloc(self):',
            '        return self._df.iloc',
            '',
            '    @property',
            '    def loc(self):',
            '        return self._df.loc',
            '',
            '    def pivot(self, **kwargs):',
            '        return self._df.pivot(**kwargs)',
            '',
            '    def groupby(self, *args, **kwargs):',
            '        return self._df.groupby(*args, **kwargs)',
            '',
            '    @property',
            '    def index(self):',
            '        return self._df.index',
            '',
            '    @property',
            '    def columns(self):',
            '        return self._df.columns',
            '',
            '',
            'def _get_price(stock_code=None, count=None, period=\"1d\", fields=None,',
            '               end_time=None, start_time=None, skip_paused=False,',
            '               start_date=None, security=None):',
            '    """聚宽 get_price/attribute_history/history 兼容',
            '    将 大QMT {code: DataFrame} → 聚宽风格 DataFrame',
            '    单标的返回简单 DataFrame，多标的返回 _PriceData 包装"""',
            '    if stock_code is None:',
            '        stock_code = security',
            '    elif security is not None:',
            '        raise TypeError(\"stock_code 与 security 不能同时传入\")',
            '    if stock_code is None:',
            '        raise TypeError(\"缺少 stock_code/security\")',
            '    if isinstance(stock_code, str):',
            '        stock_codes = [stock_code]',
            '    else:',
            '        stock_codes = list(stock_code)',
            '    if fields is None:',
            '        fields = [\"close\"]',
            '    if isinstance(fields, str):',
            '        fields = [fields]',
            '    if start_time is None:',
            '        start_time = start_date or \"\"',
            '    if end_time is None:',
            '        end_time = \"\"',
            '    if isinstance(start_time, datetime):',
            '        start_time = start_time.strftime(\"%Y%m%d%H%M%S\")',
            '    if isinstance(end_time, datetime):',
            '        end_time = end_time.strftime(\"%Y%m%d%H%M%S\")',
            '    if count is None:',
            '        count = -1',
            '    period = {\"daily\": \"1d\", \"day\": \"1d\", \"minute\": \"1m\", \"min\": \"1m\"}.get(period, period)',
            '    if isinstance(fields, str):',
            '        fields = [fields]',
            '    field_aliases = {\"money\": \"amount\"}',
            '    qmt_fields = [field_aliases.get(field, field) for field in fields]',
            '',
            '    raw = gvar._ctx.get_market_data_ex(',
            '        fields=qmt_fields, stock_code=stock_codes, period=period,',
            '        start_time=str(start_time), end_time=str(end_time), count=count,',
            '        dividend_type=\"front\", subscribe=True)',
            '',
            '    # {code: DataFrame} → flat DataFrame',
            '    rows = []',
            '    for code in stock_codes:',
            '        if code not in raw:',
            '            continue',
            '        df_item = raw[code]',
            '        if df_item is None or len(df_item) == 0:',
            '            continue',
            '        for idx in df_item.index:',
            '            row = {\"time\": idx, \"code\": code}',
            '            for f, qmt_field in zip(fields, qmt_fields):',
            '                row[f] = df_item.loc[idx, qmt_field] if qmt_field in df_item.columns else None',
            '            rows.append(row)',
            '',
            '    if not rows:',
            '        return pd.DataFrame()',
            '',
            '    result = pd.DataFrame(rows)',
            '    if result.empty:',
            '        return pd.DataFrame()',
            '    def _normalize_qmt_time(value):',
            '        if isinstance(value, (int, float)) or str(value).isdigit():',
            '            text = str(int(value))',
            '            if len(text) == 8:',
            '                return pd.to_datetime(text, format=\"%Y%m%d\", errors=\"coerce\")',
            '            if len(text) in (12, 14):',
            '                fmt = \"%Y%m%d%H%M\" if len(text) == 12 else \"%Y%m%d%H%M%S\"',
            '                return pd.to_datetime(text, format=fmt, errors=\"coerce\")',
            '            if len(text) >= 13:',
            '                return pd.to_datetime(int(text), unit=\"ms\", errors=\"coerce\")',
            '        return pd.to_datetime(value, errors=\"coerce\")',
            '    result[\"time\"] = result[\"time\"].map(_normalize_qmt_time)',
            '    result = result.dropna(subset=[\"time\"])',
            '    result = result.sort_values([\"code\", \"time\"]).reset_index(drop=True)',
            '',
            '    if len(stock_codes) == 1:',
            '        return result.drop(columns=[\"code\"]).set_index(\"time\")',
            '    return _PriceData(result)',
            '',
        ]

    # ================================================================
    #  V2 实盘基础设施模板（参考大QMT代码/小市值基础策略V2）
    # ================================================================

    def _gen_v2_infrastructure(self) -> List[str]:
        """生成回测实盘一体所需的完整基础设施"""
        return [
            '# ========================================',
            '# V2 实盘基础设施（回测实盘一体）',
            '# ========================================',
            '',
            '# ===== 委托状态枚举 =====',
            'ORDER_STATUS = {',
            "    'WAIT_REPORTING': 49, 'REPORTED': 50,",
            "    'REPORTED_CANCEL': 51, 'PARTSUCC_CANCEL': 52,",
            "    'PART_CANCELED': 53, 'CANCELED': 54,",
            "    'PART_SUCC': 55, 'SUCCEEDED': 56, 'JUNK': 57",
            '}',
            '',
            '# ===== 委托方向枚举 =====',
            'ORDER_DIRECTION = {',
            "    'BUY': 48, 'SELL': 49",
            '}',
            '',
            'def log_info(message):',
            '    """日志输出（回测: print, 实盘: print + 写文件）"""',
            '    print(message)',
            '    if (not gvar.is_backtest) and hasattr(gvar, "tradelog_file") and gvar.tradelog_file:',
            '        try:',
            '            from datetime import datetime',
            '            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")',
            '            with open(gvar.tradelog_file, "a", encoding="utf-8") as f:',
            '                f.write(f"[{timestamp}] {message}\\n")',
            '        except Exception as e:',
            '            print(f"写入日志失败: {e}")',
            '',
            'def is_trading_time():',
            '    """判断当前是否在交易时段"""',
            '    from datetime import datetime, time',
            '    now = datetime.now().time()',
            '    return (time(9, 30) <= now < time(11, 30)) or (time(13, 0) <= now < time(15, 0))',
            '',
            'def init_strategy_files():',
            '    """初始化策略文件夹和文件路径（仅实盘）"""',
            '    if gvar.is_backtest:',
            '        return',
            '    import os',
            '    gvar.strategy_folder = os.path.join(STRATEGY_PATH, STRATEGY_NAME)',
            '    if not os.path.exists(gvar.strategy_folder):',
            '        os.makedirs(gvar.strategy_folder)',
            '    gvar.position_file = os.path.join(gvar.strategy_folder, "position.json")',
            '    gvar.tradelog_file = os.path.join(gvar.strategy_folder, "tradelog.txt")',
            '',
            'def load_strategy_position():',
            '    """从文件加载策略持仓（仅实盘）"""',
            '    if gvar.is_backtest:',
            '        gvar.strategy_position = {}',
            '        return',
            '    import json, os',
            '    if os.path.exists(gvar.position_file):',
            '        try:',
            '            with open(gvar.position_file, "r", encoding="utf-8") as f:',
            '                gvar.strategy_position = json.load(f)',
            '            log_info(f"加载策略持仓成功: {gvar.strategy_position}")',
            '        except Exception as e:',
            '            log_info(f"加载策略持仓失败: {e}")',
            '            gvar.strategy_position = {}',
            '    else:',
            '        log_info("策略持仓文件不存在，初始化持仓为空")',
            '        gvar.strategy_position = {}',
            '',
            'def save_strategy_position():',
            '    """保存策略持仓到文件（仅实盘）"""',
            '    if gvar.is_backtest:',
            '        return',
            '    import json',
            '    try:',
            '        with open(gvar.position_file, "w", encoding="utf-8") as f:',
            '            json.dump(gvar.strategy_position, f)',
            '    except Exception as e:',
            '        log_info(f"保存策略持仓失败: {e}")',
            '',
            'def update_strategy_position(code, direction, volume):',
            '    """更新策略持仓（仅实盘）"""',
            '    if gvar.is_backtest:',
            '        return',
            '    if code not in gvar.strategy_position:',
            '        gvar.strategy_position[code] = {"volume": 0}',
            '    old = gvar.strategy_position[code]["volume"]',
            '    if direction.upper() == "BUY":',
            '        gvar.strategy_position[code]["volume"] += volume',
            '    else:',
            '        gvar.strategy_position[code]["volume"] -= volume',
            '    new = gvar.strategy_position[code]["volume"]',
            '    if new <= 0:',
            '        del gvar.strategy_position[code]',
            '    save_strategy_position()',
            '',
            'def verify_and_update_position():',
            '    """校验策略持仓与实际账户持仓一致性（仅实盘）"""',
            '    if gvar.is_backtest:',
            '        return',
            '    log_info("校验策略持仓与实际账户持仓...")',
            '    pos_list = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION")',
            '    actual = {p.m_strInstrumentID + "." + p.m_strExchangeID: p.m_nVolume for p in pos_list}',
            '    for code in list(gvar.strategy_position.keys()):',
            '        if code not in actual:',
            '            del gvar.strategy_position[code]',
            '            log_info(f"实际账户无 {code}，从策略持仓删除")',
            '        elif gvar.strategy_position[code]["volume"] > actual[code]:',
            '            gvar.strategy_position[code]["volume"] = actual[code]',
            '            log_info(f"{code} 策略持仓超实际，以实际为准")',
            '    save_strategy_position()',
            '',
            'def handle_history_orders(ContextInfo):',
            '    """处理策略重启前的历史委托（仅实盘）"""',
            '    if gvar.is_backtest:',
            '        return',
            '    log_info("检查历史订单...")',
            '    from datetime import datetime',
            '    orders = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ORDER", STRATEGY_NAME)',
            '    if not orders:',
            '        return',
            '    stg_time = gvar.stg_start_dt.strftime("%Y%m%d%H%M%S")',
            '    for o in orders:',
            '        if o.m_strInsertDate + o.m_strInsertTime >= stg_time:',
            '            continue',
            '        if o.m_nOrderStatus in [ORDER_STATUS["WAIT_REPORTING"], ORDER_STATUS["REPORTED"], ORDER_STATUS["PART_SUCC"]]:',
            '            code = o.m_strInstrumentID + "." + o.m_strExchangeID',
            '            cancel(o.m_strOrderSysID, ACCOUNT_ID, ACCOUNT_TYPE, ContextInfo)',
            '            log_info(f"撤销历史订单: {code}")',
            '    log_info("历史订单检查完成")',
            '',
            'def handle_pending_orders(ContextInfo):',
            '    """超时未成交委托撤单（仅实盘，每10秒检查）"""',
            '    if gvar.is_backtest or not is_trading_time():',
            '        return',
            '    from datetime import datetime',
            '    orders = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ORDER", STRATEGY_NAME)',
            '    if not orders:',
            '        return',
            '    stg_time = gvar.stg_start_dt.strftime("%Y%m%d%H%M%S")',
            '    now = datetime.now().strftime("%H%M%S")',
            '    for o in orders:',
            '        if o.m_strInsertDate + o.m_strInsertTime < stg_time:',
            '            continue',
            '        if o.m_strOrderSysID in gvar.canceling_order_id_list:',
            '            continue',
            '        if o.m_nOrderStatus in [ORDER_STATUS["WAIT_REPORTING"], ORDER_STATUS["REPORTED"], ORDER_STATUS["PART_SUCC"]]:',
            '            interval = datetime.strptime(now, "%H%M%S") - datetime.strptime(o.m_strInsertTime, "%H%M%S")',
            '            if interval.total_seconds() > ORDER_TIMEOUT:',
            '                gvar.canceling_order_id_list.append(o.m_strOrderSysID)',
            '                cancel(o.m_strOrderSysID, ACCOUNT_ID, ACCOUNT_TYPE, ContextInfo)',
            '                log_info(f"超时撤单: {o.m_strInstrumentID}.{o.m_strExchangeID} ({interval.total_seconds():.0f}s)")',
            '',
            'def handle_canceling_orders(ContextInfo):',
            '    """处理已撤单委托的重新下单（仅实盘，每2秒检查）"""',
            '    if gvar.is_backtest or not gvar.canceling_order_id_list:',
            '        return',
            '    if not is_trading_time():',
            '        return',
            '    from datetime import datetime',
            '    orders = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ORDER", STRATEGY_NAME)',
            '    if not orders:',
            '        return',
            '    canceling = gvar.canceling_order_id_list[:]',
            '    for o in orders:',
            '        if o.m_strOrderSysID not in canceling:',
            '            continue',
            '        if o.m_nOrderStatus not in [ORDER_STATUS["PART_CANCELED"], ORDER_STATUS["CANCELED"]]:',
            '            continue',
            '        gvar.canceling_order_id_list.remove(o.m_strOrderSysID)',
            '        code = o.m_strInstrumentID + "." + o.m_strExchangeID',
            '        rem = o.m_nVolumeTotalOriginal - o.m_nVolumeTraded',
            '        if o.m_nOffsetFlag == ORDER_DIRECTION["BUY"]:',
            '            rem = int(rem / 100) * 100',
            '        else:',
            '            rem = -int(rem / 100) * 100',
            '        if rem >= 100:',
            '            uoi = STRATEGY_NAME + "_" + datetime.now().strftime("%Y%m%d%H%M%S")',
            '            passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, code, PRTYPE_OPPOSITEBEST, -1, rem, STRATEGY_NAME, gvar.quick_trade, uoi, ContextInfo)',
            '            log_info(f"撤单重买: {code} x{rem}")',
            '        elif rem <= -100:',
            '            uoi = STRATEGY_NAME + "_" + datetime.now().strftime("%Y%m%d%H%M%S")',
            '            passorder(OPTYPE_SELL, ORDER_TYPE_VOLUME, ACCOUNT_ID, code, PRTYPE_OPPOSITEBEST, -1, abs(rem), STRATEGY_NAME, gvar.quick_trade, uoi, ContextInfo)',
            '            log_info(f"撤单重卖: {code} x{abs(rem)}")',
            '',
            'def deal_callback(ContextInfo, dealInfo):',
            '    """成交回报回调（仅实盘，由系统自动调用）"""',
            '    if gvar.is_backtest:',
            '        return',
            '    if dealInfo.m_strRemark.strip().split("_")[0] != STRATEGY_NAME:',
            '        return',
            '    from datetime import datetime',
            '    stg_time = gvar.stg_start_dt.strftime("%Y%m%d%H%M%S")',
            '    if dealInfo.m_strTradeDate + dealInfo.m_strTradeTime < stg_time:',
            '        return',
            '    try:',
            '        code = dealInfo.m_strInstrumentID + "." + dealInfo.m_strExchangeID',
            '        direction = "BUY" if dealInfo.m_nOffsetFlag == ORDER_DIRECTION["BUY"] else "SELL"',
            '        update_strategy_position(code, direction, dealInfo.m_nVolume)',
            '    except Exception as e:',
            '        log_info(f"deal_callback异常: {e}")',
            '',
        ]

    # ================================================================
    #  报告相关
    # ================================================================

    def _reset_report(self):
        self.conversion_report = {
            'api_mappings': [], 'warnings': [], 'errors': [],
            'changes': [], 'added_functions': [],
        }

    def _add_mapping(self, msg: str):
        if msg not in self.conversion_report['api_mappings']:
            self.conversion_report['api_mappings'].append(msg)

    def _add_warning(self, msg: str):
        if msg not in self.conversion_report['warnings']:
            self.conversion_report['warnings'].append(msg)

    def _add_change(self, msg: str):
        if msg not in self.conversion_report['changes']:
            self.conversion_report['changes'].append(msg)

    def get_conversion_report(self) -> Dict:
        return self.conversion_report

    def _print_report(self):
        report = self.conversion_report
        if report['api_mappings']:
            print('\n📋 API 映射:')
            for m in report['api_mappings']:
                print(f'  ✓ {m}')
        if report['changes']:
            print('\n🔧 变更:')
            for c in report['changes']:
                print(f'  • {c}')
        if report['warnings']:
            print('\n⚠️ 警告:')
            for w in report['warnings']:
                print(f'  ! {w}')


# ================================================================
#  便捷函数
# ================================================================

def convert_jq_to_daqmt(jq_code: str, account_id: str = 'xxxxxxxxxxxx') -> str:
    """快捷转换函数"""
    converter = JQToDaQmtConverter(verbose=False, account_id=account_id)
    return converter.convert(jq_code)


if __name__ == '__main__':
    import sys
    if len(sys.argv) < 2:
        print('用法: python jq_to_daqmt.py <聚宽策略文件> [-o 输出文件]')
        sys.exit(1)

    input_file = sys.argv[1]
    output_file = None
    if '-o' in sys.argv:
        idx = sys.argv.index('-o')
        if idx + 1 < len(sys.argv):
            output_file = sys.argv[idx + 1]

    with open(input_file, 'r', encoding='utf-8') as f:
        jq_code = f.read()

    converter = JQToDaQmtConverter(verbose=True)
    result = converter.convert(jq_code, output_file=output_file)

    if not output_file:
        print('\n' + '=' * 70)
        print(result)
