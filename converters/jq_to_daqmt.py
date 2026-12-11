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
import ast
import textwrap
import os
import json
import builtins
import hashlib
import math
try:
    from .jq_pandas_index import repair_history_positions
except ImportError:
    from jq_pandas_index import repair_history_positions
from pathlib import Path
try:
    from .source_config_adapter import preserve_source_configuration, bind_source_configuration, CONFIG_CALLS
except ImportError:
    from source_config_adapter import preserve_source_configuration, bind_source_configuration, CONFIG_CALLS
from typing import Dict, List, Optional
from datetime import datetime
try:
    from .local_dependency_bundle import LocalDependencyBundle
except ImportError:
    from local_dependency_bundle import LocalDependencyBundle
try:
    from .qmt_python_compat import normalize_target_python, validate_qmt_syntax
except ImportError:
    from qmt_python_compat import normalize_target_python, validate_qmt_syntax

# 尝试导入 tushare 注入模块（从同目录加载）
try:
    from .tushare_data_functions import (
        FUNCTION_MAP as _TUSHARE_FUNCTION_MAP,
        get_injection_code as _get_tushare_injection,
    )
except ImportError:
    try:
        from tushare_data_functions import (
            FUNCTION_MAP as _TUSHARE_FUNCTION_MAP,
            get_injection_code as _get_tushare_injection,
        )
    except ImportError:
        _TUSHARE_FUNCTION_MAP = {}
        _get_tushare_injection = None

_TUSHARE_DATA_FUNCTIONS = frozenset(_TUSHARE_FUNCTION_MAP) - {'order_target_percent'}
_REWRITTEN_SOURCE_CONSTRUCTORS = frozenset({
    'OrderCost', 'PerTrade', 'FixedSlippage', 'PriceRelatedSlippage',
    'SubPortfolioConfig', 'MarketOrderStyle', 'LimitOrderStyle', 'record',
})


def _rewrite_safe_global_lookup(source):
    """Replace the one legacy eval idiom that is only a dynamic g-attribute lookup.

    This is intentionally not a general eval compatibility layer: any other eval
    form remains visible to the restricted-I/O validator and is rejected.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, 0, set()

    # Do not reinterpret locally shadowed eval/getattr names as builtins.
    for node in ast.walk(tree):
        if (isinstance(node, ast.Name) and node.id in ('eval', 'getattr')
                and isinstance(node.ctx, ast.Store)):
            return source, 0, set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            arg_names = [arg.arg for arg in args.posonlyargs + args.args + args.kwonlyargs]
            if args.vararg:
                arg_names.append(args.vararg.arg)
            if args.kwarg:
                arg_names.append(args.kwarg.arg)
            if {'eval', 'getattr'} & set(arg_names):
                return source, 0, set()
        if isinstance(node, ast.Import):
            if any((alias.asname or alias.name.split('.')[0]) in ('eval', 'getattr')
                   for alias in node.names):
                return source, 0, set()
        if isinstance(node, ast.ImportFrom):
            if any((alias.asname or alias.name) in ('eval', 'getattr')
                   for alias in node.names):
                return source, 0, set()

    encoded = source.encode('utf-8')
    line_starts = [0]
    for match in re.finditer(b'\n', encoded):
        line_starts.append(match.end())
    replacements = []
    safe_sites = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == 'eval' and len(node.args) == 1
                and not node.keywords):
            continue
        expression = node.args[0]
        if not (isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Mod)
                and isinstance(expression.left, ast.Constant)
                and expression.left.value == 'g.%s'
                and isinstance(expression.right, ast.Name)):
            continue
        start = line_starts[node.lineno - 1] + node.col_offset
        end = line_starts[node.end_lineno - 1] + node.end_col_offset
        replacement = ('getattr(g, %s)' % expression.right.id).encode('utf-8')
        replacements.append((start, end, replacement))
        safe_sites.add((node.lineno, 'getattr(g, %s)' % expression.right.id))
    for start, end, replacement in sorted(replacements, reverse=True):
        encoded = encoded[:start] + replacement + encoded[end:]
    return encoded.decode('utf-8'), len(replacements), safe_sites


def _is_embedded_csv_buffer(node):
    return (isinstance(node, ast.Call) and not node.keywords and
            isinstance(node.func, ast.Attribute) and node.func.attr == 'BytesIO' and
            isinstance(node.func.value, ast.Name) and node.func.value.id == 'io' and
            len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and
            isinstance(node.args[0].value, bytes))


def _is_embedded_csv_read(node):
    return (isinstance(node, ast.Call) and
            isinstance(node.func, ast.Attribute) and node.func.attr == 'read_csv' and
            isinstance(node.func.value, ast.Name) and node.func.value.id == 'pd' and
            ((bool(node.args) and _is_embedded_csv_buffer(node.args[0])) or
             any(kw.arg == 'filepath_or_buffer' and _is_embedded_csv_buffer(kw.value)
                 for kw in node.keywords)))


def _rewrite_static_csv_reads(source, source_path, max_file_bytes=1024 * 1024,
                              max_total_bytes=4 * 1024 * 1024):
    """Embed bounded, static CSV inputs so generated restricted QMT code is offline."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # Preserve the converter's established target-version syntax diagnostic.
        return source, []
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == 'read_csv' and isinstance(node.func.value, ast.Name)
             and node.func.value.id == 'pd']
    if not calls:
        return source, []
    if not source_path:
        raise ValueError('策略使用pd.read_csv静态文件；需提供源文件路径，才能校验并嵌入CSV')
    strategy_path = Path(source_path).resolve()
    if not strategy_path.is_file():
        raise ValueError('策略源文件路径不存在，不能解析相对CSV依赖: %s' % strategy_path)
    root = strategy_path.parent.resolve()
    lines = source.encode('utf-8')
    line_starts = [0]
    for match in re.finditer(b'\n', lines):
        line_starts.append(match.end())

    replacements = []
    records = []
    total_bytes = 0
    seen_paths = {}
    for call in calls:
        path_node = call.args[0] if call.args else None
        if path_node is None:
            path_keywords = [kw.value for kw in call.keywords
                             if kw.arg == 'filepath_or_buffer']
            path_node = path_keywords[0] if len(path_keywords) == 1 else None
        if not isinstance(path_node, ast.Constant) or not isinstance(path_node.value, str):
            # Keep dynamic paths intact; the restricted file-I/O gate will reject them.
            continue
        relative = path_node.value
        normalized = relative.replace('\\', '/')
        if (not normalized or normalized.startswith('/') or
                any(part == '..' for part in normalized.split('/')) or
                '\x00' in normalized or ':' in normalized.split('/')[0]):
            raise ValueError('pd.read_csv只允许策略目录内的普通相对路径: %r' % relative)
        if Path(normalized).suffix.lower() != '.csv':
            raise ValueError('只自动嵌入扩展名为.csv的静态pd.read_csv输入: %r' % relative)
        target = (root / normalized).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise ValueError('CSV路径解析后越出策略源目录: %r' % relative)
        if not target.is_file():
            raise FileNotFoundError('策略CSV依赖不存在: %s' % relative)
        payload = target.read_bytes()
        if len(payload) > max_file_bytes:
            raise ValueError('CSV文件超过静态嵌入上限%d字节: %s (%d bytes)' %
                             (max_file_bytes, relative, len(payload)))
        if relative not in seen_paths:
            total_bytes += len(payload)
            if total_bytes > max_total_bytes:
                raise ValueError('策略CSV总大小超过静态嵌入上限%d字节' % max_total_bytes)
            seen_paths[relative] = payload
            records.append({'path': relative, 'size_bytes': len(payload),
                            'sha256': hashlib.sha256(payload).hexdigest()})
        elif seen_paths[relative] != payload:
            raise ValueError('同一CSV路径读取内容不一致: %s' % relative)

        buffer = ast.Call(
            func=ast.Attribute(value=ast.Name(id='io', ctx=ast.Load()),
                                attr='BytesIO', ctx=ast.Load()),
            args=[ast.Constant(value=payload)], keywords=[])
        start = line_starts[path_node.lineno - 1] + path_node.col_offset
        end = line_starts[path_node.end_lineno - 1] + path_node.end_col_offset
        replacement = ast.unparse(buffer).encode('utf-8')
        replacements.append((start, end, replacement))

    for start, end, replacement in sorted(replacements, reverse=True):
        lines = lines[:start] + replacement + lines[end:]
    return lines.decode('utf-8'), records


def _rewrite_unreachable_empty_wizard_sort(source):
    """Remove a kuanke sort helper only when every call is proven to be identity.

    Some archived wizard strategies keep a generic ``get_sort_dataframe`` branch
    although their strategy-local sort configuration factory always returns an
    empty dict. In that exact case the source guard returns ``security_list``
    before the undocumented helper can run. Anything less certain is untouched.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, 0

    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    factories = [node for node in functions
                 if node.name == 'get_check_stocks_sort_input_dict']
    if len(factories) != 1:
        return source, 0
    factory = factories[0]
    if factory.decorator_list or factory.args.args or factory.args.vararg or factory.args.kwarg:
        return source, 0
    assigned_empty = set()
    factory_return = None
    for stmt in factory.body:
        if (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)):
            continue
        if isinstance(stmt, ast.Pass):
            continue
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Dict) and not stmt.value.keys):
            assigned_empty.add(stmt.targets[0].id)
            continue
        if isinstance(stmt, ast.Return):
            if factory_return is not None:
                return source, 0
            factory_return = stmt.value
            continue
        return source, 0
    if factory_return is None:
        return source, 0
    if not (isinstance(factory_return, ast.Dict) and not factory_return.keys) and not (
            isinstance(factory_return, ast.Name) and factory_return.id in assigned_empty):
        return source, 0
    if any(isinstance(node, ast.Name) and node.id in assigned_empty
           and isinstance(node.ctx, (ast.Store, ast.Del)) and node not in
           [target for stmt in factory.body if isinstance(stmt, ast.Assign)
            for target in stmt.targets]
           for node in ast.walk(factory)):
        return source, 0

    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    sort_calls = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == 'get_sort_dataframe']
    if not sort_calls:
        return source, 0
    containing = []
    for call in sort_calls:
        parent = parents.get(call)
        while parent is not None and not isinstance(parent, ast.FunctionDef):
            parent = parents.get(parent)
        if not isinstance(parent, ast.FunctionDef):
            return source, 0
        containing.append(parent)
    sort_functions = set(containing)
    if len(sort_functions) != 1:
        return source, 0
    sort_function = next(iter(sort_functions))
    if sort_function.decorator_list:
        return source, 0
    sort_calls = [node for node in ast.walk(sort_function)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == 'get_sort_dataframe']
    if len(sort_calls) != len([node for node in ast.walk(tree)
                               if isinstance(node, ast.Call)
                               and isinstance(node.func, ast.Name)
                               and node.func.id == 'get_sort_dataframe']):
        return source, 0

    sort_name = sort_function.name
    call_sites = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == sort_name]
    loaded_names = [node for node in ast.walk(tree)
                    if isinstance(node, ast.Name) and node.id == sort_name
                    and isinstance(node.ctx, ast.Load)]
    if not call_sites or len(loaded_names) != len(call_sites):
        return source, 0
    positional = [arg.arg for arg in sort_function.args.posonlyargs + sort_function.args.args]
    if 'security_list' not in positional or 'input_dict' not in positional:
        return source, 0
    security_index, config_index = positional.index('security_list'), positional.index('input_dict')

    def tests_empty_config(test):
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
            return any(tests_empty_config(value) for value in test.values)
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq) and len(test.comparators) == 1):
            return False
        left, right = test.left, test.comparators[0]
        if isinstance(left, ast.Constant) and left.value == 0:
            left, right = right, left
        return (isinstance(right, ast.Constant) and right.value == 0
                and isinstance(left, ast.Call) and isinstance(left.func, ast.Name)
                and left.func.id == 'len' and len(left.args) == 1
                and isinstance(left.args[0], ast.Name)
                and left.args[0].id == 'input_dict' and not left.keywords)

    executable_body = [stmt for stmt in sort_function.body
                       if not (isinstance(stmt, ast.Pass) or
                               (isinstance(stmt, ast.Expr) and
                                isinstance(stmt.value, ast.Constant) and
                                isinstance(stmt.value.value, str)))]
    if not executable_body or not isinstance(executable_body[0], ast.If):
        return source, 0
    empty_guard = executable_body[0]
    if (not tests_empty_config(empty_guard.test) or len(empty_guard.body) != 1
            or not isinstance(empty_guard.body[0], ast.Return)
            or not isinstance(empty_guard.body[0].value, ast.Name)
            or empty_guard.body[0].value.id != 'security_list'):
        return source, 0

    def is_after_identity_guard(call):
        child = call
        while parents.get(child) is not sort_function and parents.get(child) is not None:
            child = parents[child]
        if parents.get(child) is not sort_function:
            return False
        if child is empty_guard:
            return any(node is call for stmt in empty_guard.orelse for node in ast.walk(stmt))
        return sort_function.body.index(child) > sort_function.body.index(empty_guard)

    if any(not is_after_identity_guard(call) for call in sort_calls):
        return source, 0

    replacements = []

    def expression_shape(node):
        """Compare a read expression to its assignment target, ignoring Load/Store."""
        if isinstance(node, ast.AST):
            return (type(node).__name__, tuple(
                (field, expression_shape(value)) for field, value in ast.iter_fields(node)
                if field != 'ctx'))
        if isinstance(node, list):
            return tuple(expression_shape(value) for value in node)
        return node

    for call in call_sites:
        if (call.keywords or len(call.args) <= max(security_index, config_index)
                or any(isinstance(arg, ast.Starred) for arg in call.args)):
            return source, 0
        security_arg, config_arg = call.args[security_index], call.args[config_index]
        if not isinstance(config_arg, ast.Name):
            return source, 0
        assign = parents.get(call)
        if not (isinstance(assign, ast.Assign) and assign.value is call
                and len(assign.targets) == 1):
            return source, 0
        if expression_shape(assign.targets[0]) != expression_shape(security_arg):
            return source, 0
        caller = parents.get(assign)
        while caller is not None and not isinstance(caller, ast.FunctionDef):
            caller = parents.get(caller)
        if not isinstance(caller, ast.FunctionDef) or caller is sort_function:
            return source, 0
        # Require a preceding simple assignment from the verified empty factory
        # in the same straight-line function body, and no rebinding or mutation.
        direct_body = caller.body
        if assign not in direct_body:
            return source, 0
        assignment_index = direct_body.index(assign)
        initializers = []
        for index, stmt in enumerate(direct_body[:assignment_index]):
            if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and stmt.targets[0].id == config_arg.id
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)
                    and stmt.value.func.id == factory.name
                    and not stmt.value.args and not stmt.value.keywords):
                initializers.append((index, stmt))
        if len(initializers) != 1:
            return source, 0
        init_index, init_stmt = initializers[0]
        # No intervening reads, aliases, rebinding, or mutations: retain a
        # deliberately narrow proof rather than attempting alias analysis.
        if any(isinstance(node, ast.Name) and node.id == config_arg.id
               for stmt in direct_body[init_index + 1:assignment_index]
               for node in ast.walk(stmt)):
            return source, 0
        replacement = ast.get_source_segment(source, security_arg)
        if not replacement:
            return source, 0
        replacements.append((call, replacement))

    # Every use of the sorter is now replaced by its identical security-list
    # argument, so its definition (and the unreachable undocumented helper) can
    # be removed without leaving a runtime reference.
    encoded = source.encode('utf-8')
    line_starts = [0]
    for match in re.finditer(b'\n', encoded):
        line_starts.append(match.end())
    edits = []
    for node, replacement in replacements:
        start = line_starts[node.lineno - 1] + node.col_offset
        end = line_starts[node.end_lineno - 1] + node.end_col_offset
        edits.append((start, end, replacement.encode('utf-8')))
    start = line_starts[sort_function.lineno - 1] + sort_function.col_offset
    end = line_starts[sort_function.end_lineno - 1] + sort_function.end_col_offset
    edits.append((start, end, b''))
    for start, end, replacement in sorted(edits, reverse=True):
        encoded = encoded[:start] + replacement + encoded[end:]
    return encoded.decode('utf-8'), len(replacements)


def _validate_handle_data_data(body, helper_functions=None, data_name='data', _seen=None):
    """Allow documented previous-bar properties on JQ's lazy data map."""
    supported_fields = frozenset({
        'open', 'high', 'low', 'close', 'volume', 'money', 'avg', 'price',
        'pre_close', 'returns', 'security', 'paused', 'high_limit', 'low_limit',
    })
    normalized = textwrap.dedent(body).strip() or 'pass'
    tree = ast.parse('def _handle_data_probe(ContextInfo, data):\n' +
                     textwrap.indent(normalized, '    '))
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    data_names = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Name) and node.id == data_name]
    if not data_names:
        return False
    helper_functions = helper_functions or {}
    seen = set(_seen or ())
    for node in data_names:
        subscript = parents.get(node)
        access = parents.get(subscript)
        if (not isinstance(subscript, ast.Subscript) or subscript.value is not node or
                not isinstance(access, ast.Attribute) or access.value is not subscript):
            parent = parents.get(node)
            call, argument_index, keyword_name = None, None, None
            if isinstance(parent, ast.Call) and node in parent.args:
                call = parent
                argument_index = parent.args.index(node)
            elif isinstance(parent, ast.keyword) and parent.value is node:
                keyword_name = parent.arg
                call = parents.get(parent)
            forwarded = (isinstance(call, ast.Call) and
                         isinstance(call.func, ast.Name) and
                         call.func.id in helper_functions)
            if forwarded:
                helper_name = call.func.id
                helper = helper_functions[helper_name]
                if keyword_name is not None:
                    target_name = keyword_name
                    if target_name not in helper['names']:
                        forwarded = False
                elif argument_index is not None:
                    if argument_index >= len(helper['positional']):
                        forwarded = False
                    else:
                        target_name = helper['positional'][argument_index]
                visit_key = (helper_name, target_name) if forwarded else None
                if forwarded and visit_key not in seen:
                    _validate_handle_data_data(
                        helper['body'], helper_functions, target_name,
                        seen | {visit_key})
            if forwarded:
                # The helper and any direct helper-to-helper forwarding are
                # statically checked using the same supported-field contract.
                continue
            raise ValueError(
                'handle_data中的data仅支持已映射的上一单位时间行情属性'
                '(open/high/low/close/volume/money/avg/price/pre_close/returns/security/paused/high_limit/low_limit)；'
                '仅支持mavg(days, field="close"/"avg"/"price")、vwap(days)、stddev(days)、isnan()方法；'
                '涨跌停价、factor及其他方法需先提供可验证的历史语义')
        parent = parents.get(access)
        if access.attr in supported_fields:
            if isinstance(parent, ast.Call) and parent.func is access:
                raise ValueError('行情属性不能作为方法调用: ' + access.attr)
        elif (access.attr not in ('mavg', 'vwap', 'stddev', 'isnan')
              or not isinstance(parent, ast.Call) or parent.func is not access):
            raise ValueError('handle_data暂仅支持mavg/vwap/stddev/isnan已映射的方法')
        elif access.attr == 'mavg' and (
                len(parent.args) > 2 or any(keyword.arg not in ('days', 'field')
                                            for keyword in parent.keywords)
                or not (parent.args or any(keyword.arg == 'days' for keyword in parent.keywords))
                or (parent.args and any(keyword.arg == 'days' for keyword in parent.keywords))
                or (len(parent.args) >= 2 and any(keyword.arg == 'field'
                                                  for keyword in parent.keywords))):
            raise ValueError('mavg仅支持mavg(days, field="close"/"avg"/"price")参数形式')
        elif access.attr == 'mavg':
            field_node = (parent.args[1] if len(parent.args) > 1 else
                          next((keyword.value for keyword in parent.keywords
                                if keyword.arg == 'field'), None))
            literal_field = (getattr(field_node, 'value', None)
                             if isinstance(field_node, ast.Constant) else
                             getattr(field_node, 's', None))
            if (isinstance(literal_field, str) and
                    literal_field not in ('close', 'avg', 'price')):
                raise ValueError('mavg field仅支持close、avg或旧别名price')
        elif access.attr == 'vwap' and (
                len(parent.args) > 1 or any(keyword.arg not in ('days',)
                                            for keyword in parent.keywords)
                or (len(parent.args) + sum(keyword.arg == 'days'
                                           for keyword in parent.keywords)) != 1):
            raise ValueError('vwap仅支持vwap(days)参数形式')
        elif access.attr == 'stddev' and (
                len(parent.args) > 1 or any(keyword.arg not in ('days',)
                                            for keyword in parent.keywords)
                or (len(parent.args) + sum(keyword.arg == 'days'
                                           for keyword in parent.keywords)) != 1):
            raise ValueError('stddev仅支持stddev(days)参数形式')
        elif access.attr == 'isnan' and (parent.args or parent.keywords):
            raise ValueError('isnan仅支持无参数调用')
    return True


class JQToDaQmtConverter:
    """聚宽到 大QMT（内置Python）转换器 V1.0"""

    def __init__(self, verbose: bool = True, account_id: str = "xxxxxxxxxxxx", restricted: bool = True,
                 asset_types=None, default_order_costs=None, strict_config=False,
                 repair_strategy_logic=False, bar_sessions=None, bar_volume_multipliers=None,
                 index_sectors=None, security_snapshots=None, security_universes=None,
                 current_data_snapshots=None, daily_limits=None, opening_costs=None,
                 industry_sectors=None, factor_fields=None, industry_catalog=None,
                 fundamental_fields=None, fundamental_universe=None, future_products=None,
                 concept_sectors=None, concept_catalog=None, finance_table_data=None,
                 finance_table_coverage=None, extra_data=None, extra_data_coverage=None,
                 source_table_data=None, source_table_coverage=None,
                 strict_compatibility=False, local_validation_only=False,
                 tushare_backend=False, target_python="3.6",
                 approved_target_imports=None):
        self.verbose = verbose
        self.account_id = account_id
        self.restricted = restricted
        self.asset_types = dict(asset_types or {})
        self.default_order_costs = dict(default_order_costs or {})
        self.strict_config = bool(strict_config)
        self.repair_strategy_logic = bool(repair_strategy_logic)
        self.strict_compatibility = bool(strict_compatibility)
        self.local_validation_only = bool(local_validation_only)
        self.tushare_backend = bool(tushare_backend)
        self.target_python = normalize_target_python(target_python)
        self.approved_target_imports = {
            str(name).strip().split('.')[0] for name in (approved_target_imports or [])
            if str(name).strip()
        }
        self._active_tushare_functions = set()
        self.bar_sessions = list(bar_sessions or [])
        self.bar_volume_multipliers = dict(bar_volume_multipliers or {})
        self.index_sectors = dict(index_sectors or {})
        self.industry_sectors = dict(industry_sectors or {})
        self.factor_fields = dict(factor_fields or {})
        self.industry_catalog = dict(industry_catalog or {})
        self.fundamental_fields = dict(fundamental_fields or {})
        self.fundamental_universe = list(fundamental_universe or [])
        self.future_products = dict(future_products or {})
        self.concept_sectors = dict(concept_sectors or {})
        self.concept_catalog = dict(concept_catalog or {})
        self.finance_table_data = list(finance_table_data or [])
        self.finance_table_coverage = list(finance_table_coverage or [])
        self.extra_data = list(extra_data or [])
        self.extra_data_coverage = list(extra_data_coverage or [])
        self.source_table_data = list(source_table_data or [])
        self.source_table_coverage = list(source_table_coverage or [])
        self.security_snapshots = list(security_snapshots or [])
        self.security_universes = list(security_universes or [])
        self.current_data_snapshots = list(current_data_snapshots or [])
        self.daily_limits = list(daily_limits or [])
        self.opening_costs = list(opening_costs or [])
        # 输出是独立策略中的普通字面量，不接受带任意对象repr的配置。
        json.dumps([self.security_snapshots, self.security_universes,
                    self.current_data_snapshots, self.daily_limits, self.opening_costs,
                    self.industry_sectors, self.factor_fields, self.industry_catalog,
                    self.fundamental_fields, self.fundamental_universe,
                    self.future_products, self.concept_sectors, self.concept_catalog,
                    self.finance_table_data, self.finance_table_coverage,
                    self.extra_data, self.extra_data_coverage,
                    self.source_table_data, self.source_table_coverage], allow_nan=False)
        self.conversion_report = {
            'api_mappings': [],
            'warnings': [],
            'errors': [],
            'changes': [],
            'added_functions': [],
            'api_compatibility': [],
            'import_dependencies': [],
        }

        # API 名称映射（聚宽 → 大QMT）
        self.api_mapping = {
            'get_price': '_jq_get_price',
            'get_bars': '_jq_get_bars',
            'history': '_history',
            'attribute_history': '_attribute_history',
            'get_trade_days': '_get_trading_dates',
            'get_trading_dates': '_get_trading_dates',
            'get_all_trade_days': '_jq_get_all_trade_days',
            'get_all_securities': '_jq_get_all_securities',
            'get_security_info': '_jq_get_security_info',
            'normalize_code': '_jq_normalize_code',
            'get_current_data': '_jq_get_current_data',
            'get_current_tick': '_jq_get_current_tick',
            'subscribe': '_jq_subscribe',
            'unsubscribe': '_jq_unsubscribe',
            'unsubscribe_all': '_jq_unsubscribe_all',
            'get_extras': '_jq_get_extras',
            'get_ticks': '_jq_get_ticks',
            'get_trades': '_jq_get_trades',
            'get_index_stocks': '_jq_get_index_stocks',
            'get_industry_stocks': '_jq_get_industry_stocks',
            'get_industries': '_jq_get_industries',
            'get_industry': '_jq_get_industry',
            'get_concept_stocks': '_jq_get_concept_stocks',
            'get_concepts': '_jq_get_concepts',
            'get_concept': '_jq_get_concept',
            'get_factor_values': '_jq_get_factor_values',
            'get_fundamentals': '_jq_get_fundamentals',
            'get_history_fundamentals': '_jq_get_history_fundamentals',
            'query': '_jq_query',
            # Common kuanke.wizard financial screening helpers. These are
            # deliberately finite adapters backed by the point-in-time
            # get_fundamentals implementation, not claims about the complete
            # wizard package.
            'financial_data_filter_dayu': '_jq_financial_data_filter_dayu',
            'financial_data_filter_xiaoyu': '_jq_financial_data_filter_xiaoyu',
            'financial_data_filter_qujian': '_jq_financial_data_filter_qujian',
            'get_dominant_future': '_jq_get_dominant_future',
            'get_future_contracts': '_jq_get_future_contracts',
            'enable_profile': '_jq_enable_profile',
        }
        self._active_api_mapping = dict(self.api_mapping)

        # log 映射
        self.log_mapping = {
            'log.info': 'log_info', 'log.warn': 'log_info', 'log.warning': 'log_info',
            'log.error': 'log_info', 'log.debug': 'log_info',
        }

        # 不支持的 API → 直接移除
        self.unsupported_apis = [
            'set_option', 'set_order_cost', 'set_commission',
            'set_slippage', 'set_price_limit', 'log.set_level',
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

    def convert(self, jq_code: str, output_file: Optional[str] = None,
                source_path: Optional[str] = None) -> str:
        self._reset_report()
        jq_code, legacy_print_count = self._normalize_python2_print_statements(jq_code)
        jq_code, pandas_position_count = repair_history_positions(jq_code)
        if pandas_position_count:
            self._add_change('将%s处已识别历史行情DataFrame的负整数位置读取改为iloc' % pandas_position_count)
        self.conversion_report['pandas_position_rewrites'] = pandas_position_count
        jq_code, embedded_csv_records = _rewrite_static_csv_reads(jq_code, source_path)
        jq_code, wizard_sort_rewrite_count = _rewrite_unreachable_empty_wizard_sort(jq_code)
        jq_code, safe_lookup_count, self._active_safe_global_lookup_sites = (
            _rewrite_safe_global_lookup(jq_code))
        try:
            source_tree = ast.parse(jq_code)
            source_lines = jq_code.splitlines()
            self._active_source_helpers = {}
            for node in ast.walk(source_tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                positional = [arg.arg for arg in node.args.posonlyargs + node.args.args]
                names = set(positional + [arg.arg for arg in node.args.kwonlyargs])
                if node.args.vararg:
                    names.add(node.args.vararg.arg)
                if node.args.kwarg:
                    names.add(node.args.kwarg.arg)
                body = '\n'.join(source_lines[node.body[0].lineno - 1:node.end_lineno])
                self._active_source_helpers[node.name] = {
                    'positional': positional, 'names': names,
                    'body': textwrap.dedent(body),
                }
        except SyntaxError:
            self._active_source_helpers = {}
        if self.restricted:
            self._validate_restricted_file_io(jq_code, allow_environment=self.tushare_backend)
        if legacy_print_count:
            self._add_change('将%s条简单Python 2 print语句改写为Python 3 print调用' %
                             legacy_print_count)
        if safe_lookup_count:
            self._add_change(
                '将%s处 eval("g.%%s" %% name) 只读属性查找改写为 getattr(g, name)；'
                '其他动态执行形式仍被受限环境拒绝' % safe_lookup_count)
        if embedded_csv_records:
            total_embedded = sum(row['size_bytes'] for row in embedded_csv_records)
            self._add_change(
                '将%s个策略目录内静态CSV（合计%d字节）以内嵌字节方式交给pandas读取；'
                '目标QMT不读取原CSV文件，SHA-256见embedded_csv_resources' %
                (len(embedded_csv_records), total_embedded))
            self.conversion_report['embedded_csv_resources'] = embedded_csv_records
        if wizard_sort_rewrite_count:
            self._add_change(
                '已静态证明聚宽向导排序配置恒为空，将%s处排序调用化简为原候选列表；'
                '移除不可达的 get_sort_dataframe 依赖' % wizard_sort_rewrite_count)
            self.conversion_report['wizard_sort_rewrites'] = wizard_sort_rewrite_count
        self._active_api_mapping = self._build_active_api_mapping(jq_code)

        dependency_bundle = None
        dependency_rows = []
        dependency_order = []
        if source_path:
            dependency_bundle = LocalDependencyBundle(source_path)
            dependency_rows, dependency_order = dependency_bundle.collect(jq_code)
            jq_code = dependency_bundle.rewrite_entry_imports(jq_code)

        if self.verbose:
            print("=" * 70)
            print("聚宽 → 大QMT（内置Python）智能转换器 V1.0")
            print("=" * 70)

        # Step 1: 分析
        analysis = self._analyze_code(jq_code)
        self.conversion_report['import_dependencies'] = self._audit_import_dependencies(jq_code)
        configured_target_imports = [row for row in self.conversion_report['import_dependencies']
                                     if row['status'] == 'third_party_target_configured']
        if configured_target_imports:
            self.conversion_report['warnings'].append(
                '以下第三方依赖按用户显式配置视为目标环境已准备；转换器不会安装或验证目标QMT中的包版本：%s' %
                ', '.join(sorted({row['module'] for row in configured_target_imports})))
        generated_runtime_imports = [row for row in self.conversion_report['import_dependencies']
                                     if row['status'] == 'generated_runtime_dependency']
        if generated_runtime_imports:
            self.conversion_report['warnings'].append(
                '生成适配器固定依赖以下运行库；源导入已保留，仍需确认目标QMT中的版本可用：%s' %
                ', '.join(sorted({row['module'] for row in generated_runtime_imports})))
        if dependency_bundle:
            embedded_lines = {row['line'] for row in dependency_rows
                              if row.get('imported_from') is None and row['status'] in
                              ('local_dependency_embedded', 'local_resource_embedded')}
            for row in self.conversion_report['import_dependencies']:
                if row['line'] in embedded_lines:
                    row['status'] = 'local_dependency_embedded'
                    row['note'] = '本地Python源文件已递归内嵌；未随策略复制额外文件'
            for native in (row for row in dependency_rows
                           if row['status'] == 'local_native_extension_unembedded'):
                match = next((row for row in self.conversion_report['import_dependencies']
                              if row['line'] == native['line'] and
                              row['module'] == native['module']), None)
                if match is not None:
                    match.update(status=native['status'], path=native['path'],
                                 note=native['note'])
            known = {(row['module'], row['line'])
                     for row in self.conversion_report['import_dependencies']}
            self.conversion_report['import_dependencies'].extend(
                row for row in dependency_rows if (row.get('imported_from') is not None or
                    row['status'] == 'local_native_extension_unembedded')
                and (row['module'], row['line']) not in known)
            analysis['local_dependency_bootstrap'] = dependency_bundle.render_bootstrap(
                dependency_order)
            analysis['local_import_statements'] = dependency_bundle.top_level_imports(jq_code)
            self.conversion_report['warnings'].append(
                '已将可解析的本地.py依赖及支持API读取的静态包资源递归嵌入单文件；动态导入/执行、动态包资源路径、__file__外部资源及依赖模块中的未映射API会被拒绝或标记；循环导入按Python初始化顺序执行，初始化顺序无效时会像普通Python一样报ImportError。'
                '本地原生扩展不会嵌入，报告会标出路径；须按目标QMT操作系统、Python ABI和架构独立部署。第三方包仍需目标QMT安装并核对版本。')
        self._active_tushare_functions = set(analysis['tushare_functions'])
        if self.tushare_backend and self.local_validation_only:
            raise ValueError('Tushare在线模式不能与本地验证专用模式混用；请使用离线快照适配进行本地回测')
        if analysis['direct_tushare_imports'] and not self.tushare_backend:
            raise ValueError('策略直接导入Tushare；请显式启用tushare_backend=True或CLI --tushare-backend')
        self.conversion_report['data_backend'] = (
            'tushare_online' if self.tushare_backend else 'qmt_local_or_snapshot')
        if analysis['tushare_functions'] or analysis['direct_tushare_imports']:
            self.conversion_report['warnings'].append(
                '策略使用Tushare在线数据%s（大QMT已支持该后端）。请按目标终端要求配置有效TOKEN及网络访问；'
                '在线返回值可能随数据修订变化，不保证历史时点可见性或与聚宽数据完全一致。'
                '本地运行器不访问Tushare网络，回测须另备可时点约束的数据快照。' %
                (': ' + ', '.join(analysis['tushare_functions'])
                 if analysis['tushare_functions'] else '（保留源策略中的直接导入）'))
            if 'get_all_securities' in analysis['tushare_functions']:
                self.conversion_report['warnings'].append(
                    'Tushare get_all_securities的历史股票池仅使用2016年起的bak_basic日列表；'
                    '更早日期与历史基金/指数全集会明确拒绝，不会回退为当前列表。'
                    '在线Tushare返回仍可能修订，回测结论须另核数据完整性与point-in-time来源。')
            if 'get_concept_stocks' in set(analysis['tushare_functions']):
                self.conversion_report['warnings'].append(
                    'Tushare concept_detail未提供经本适配器验证的历史时点成分语义；'
                    '历史回测会明确拒绝调用，不会静默使用最新成分。')
            if 'get_industry' in set(analysis['tushare_functions']):
                self.conversion_report['warnings'].append(
                    'Tushare get_industry按index_member_all的in_date/out_date筛选SW2021历史区间；'
                    '与聚宽行业分类口径及历史修订不保证一致。行业纳入/剔除边界日、重复冲突、'
                    '缺字段或单次达到2000行上限时会失败关闭；返回代码后缀按目标平台转换。')

        unresolved_imports = [row for row in self.conversion_report['import_dependencies']
                              if row['status'] in ('local_dependency_unresolved',
                                                   'local_import_unverified',
                                                   'local_native_extension_unembedded',
                                                   'third_party_import_unverified',
                                                   'third_party_dependency_unverified',
                                                   'qmt_module_unverified')]
        if unresolved_imports:
            self.conversion_report['warnings'].append(
                '导入依赖审计发现%s项未确认：未打包的本地模块或未验证的外部库需在目标QMT确认；详见import_dependencies。' %
                len(unresolved_imports))
            if self.strict_compatibility:
                raise ValueError('严格兼容性模式拒绝转换：存在未解析的本地/外部导入依赖；详见import_dependencies')

        # Step 2: 移除不支持API & 清理导入
        configured_code, config_records = preserve_source_configuration(jq_code)
        self.conversion_report['source_configuration'] = [row for row in config_records if row['category'] == 'configuration']
        self.conversion_report['source_order_calls'] = [row for row in config_records if row['category'] == 'order']
        self.conversion_report['api_compatibility'] = self._audit_api_compatibility(
            jq_code, config_records)
        unresolved_technical_ema_alias = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] in ('EMA', 'MA', 'EXPMA', 'ATR', 'MACD')
            and row['status'] == 'unsupported_blocked'
        ]
        if unresolved_technical_ema_alias:
            raise ValueError(
                '转换失败：聚宽技术指标通过变量别名调用，当前语法改写不能安全绑定到QMT适配器；'
                '请改为直接调用指标(...)或显式导入别名后直接调用。'
            )
        unresolved_step_slippage = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'StepRelatedSlippage'
            and row['status'] == 'unsupported_blocked'
        ]
        if unresolved_step_slippage:
            raise ValueError(
                '转换失败：源策略使用StepRelatedSlippage，但当前可核验的聚宽API文档'
                '未定义该构造器的参数单位和成交价换算；不能按QMT tick滑点接口猜测映射。'
                '请提供聚宽原回测的滑点/成交样本后再适配。'
            )
        local_step_slippage = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'StepRelatedSlippage'
            and row['status'] == 'local_validation_only'
        ]
        if local_step_slippage:
            self.conversion_report['warnings'].append(
                'StepRelatedSlippage仅在本地验证模式按“tick步数是买卖总价差、单边取一半”近似；'
                '聚宽官方未核验此构造器，正式QMT转换仍拒绝')
        unresolved_valuation_fields = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'get_valuation.fields'
            and row['status'] == 'unsupported_blocked'
        ]
        if unresolved_valuation_fields:
            details = '; '.join(row['note'] for row in unresolved_valuation_fields)
            raise ValueError(
                '转换失败：Tushare get_valuation适配未验证源策略请求的估值字段；'
                '不允许生成后再于QMT运行时报错或静默改变因子。' + details
            )
        if dependency_bundle:
            for module_name, module_source in dependency_bundle.modules.items():
                for row in self._audit_api_compatibility(module_source, []):
                    if row['status'] == 'mapped_adapter_unverified':
                        row['status'] = 'manual_review'
                    row = dict(row, module=module_name,
                               note=row.get('note', '') + '；该调用位于内嵌依赖模块，未经过聚宽API改写')
                    self.conversion_report['api_compatibility'].append(row)
        blocked_subportfolios = any(
            row['api'] == 'set_subportfolios' and row['status'] == 'unsupported_blocked'
            for row in self.conversion_report['api_compatibility'])
        if blocked_subportfolios and not self.local_validation_only:
            self.conversion_report['warnings'].append(
                'set_subportfolios包含静态可判定的不支持组合类型/结构；当前策略不能转换为原生QMT')
            raise ValueError(
                '转换失败：set_subportfolios包含原生适配不支持的静态组合配置；'
                '动态表达式会保留并在运行时严格验证')
        if blocked_subportfolios and self.local_validation_only:
            self.conversion_report['warnings'].append(
                '仅供EasyXT本地验证；多子组合在真实QMT运行时会明确拒绝，不得复制到QMT运行')
            for row in self.conversion_report['api_compatibility']:
                if row['api'] == 'set_subportfolios' and row['status'] == 'unsupported_blocked':
                    row['status'] = 'local_validation_only'
                    row['reason'] = ('本地运行器可模拟同质股票/基金或同质期货虚拟组合；'
                                     '不代表真实QMT账户路由已支持')
        gated_native_subportfolios = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'set_subportfolios' and
            row['status'] == 'rewritten_config_unverified' and
            '策略级虚拟账本' in row.get('note', '')
        ]
        if gated_native_subportfolios and not self.local_validation_only:
            self.conversion_report['warnings'].append(
                '静态股票/基金多子组合已生成同账号虚拟账本适配；生成策略默认关闭历史时点确认开关，'
                '在Windows QMT验证成交/账户快照前不得手动打开；实盘多组合运行仍不支持')
        native_virtual_transfers = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'transfer_cash' and row['status'] == 'mapped_adapter_unverified'
        ]
        if native_virtual_transfers:
            self.conversion_report['warnings'].append(
                'transfer_cash仅以回测期内存虚拟账本事件执行，不会调用QMT真实资金划转；'
                '跨K线成交/划款时点不明确时会拒绝继续')
        local_virtual_transfers = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'transfer_cash' and row['status'] == 'local_validation_only'
        ]
        if local_virtual_transfers:
            self.conversion_report['warnings'].append(
                'transfer_cash在EasyXT本地验证模式使用隔离账本；生成代码不得复制到QMT实盘运行')
        blocked_cash_transfers = [
            row for row in self.conversion_report['api_compatibility']
            if row['api'] == 'transfer_cash' and row['status'] == 'unsupported_blocked'
        ]
        if blocked_cash_transfers and not self.local_validation_only:
            self.conversion_report['warnings'].append(
                '聚宽transfer_cash只在本地虚拟子组合账本中模拟；内置QMT没有对应pindex现金划拨接口')
            raise ValueError(
                '转换失败：transfer_cash依赖聚宽虚拟子组合资金账本；内置QMT原生账户没有'
                '等价pindex现金划拨接口，不能生成会改变资金语义的策略')
        if blocked_cash_transfers and self.local_validation_only:
            self.conversion_report['warnings'].append(
                'transfer_cash仅由EasyXT本地运行器的虚拟子组合账本模拟；生成代码不得复制到QMT运行')
            for row in blocked_cash_transfers:
                row['status'] = 'local_validation_only'
                row['reason'] = '本地Runner执行立即可用资金划拨；不代表QMT原生账户支持'
        if any(row['api'] in CONFIG_CALLS and row['status'] == 'alias_requires_rewrite'
               for row in self.conversion_report['api_compatibility']):
            self.conversion_report['warnings'].append(
                '通过函数别名调用的配置/交易API未经过安全重写；请改为直接调用')
            raise ValueError('转换失败：聚宽配置/交易API不能通过函数别名调用；请先改为直接调用，防止生成未绑定API')
        uncertain = [row for row in self.conversion_report['api_compatibility']
                     if row['status'] in ('removed', 'unsupported_blocked', 'manual_review',
                                          'side_effect_degraded')]
        if uncertain:
            self.conversion_report['warnings'].append(
                'API兼容性审计发现%s项需人工核对；适配器映射不等于行为等价' % len(uncertain))
            if self.strict_compatibility:
                raise ValueError('严格兼容性模式拒绝转换：存在移除、不支持或未识别API；详见api_compatibility')
        if self.conversion_report['source_configuration']:
            self.conversion_report['warnings'].append(
                '保留原配置调用；费用/滑点仅在明确交易资产类型且可等价时应用，未闭合项在运行时提示')
        if any(row['api'] == 'log.set_level'
               for row in self.conversion_report['api_compatibility']):
            self.conversion_report['warnings'].append(
                '聚宽log.set_level仅为日志配置；该调用会移除，QMT日志分类/级别过滤未复现，不影响策略信号与委托逻辑。')
        code = self._remove_unsupported(configured_code)

        # Step 3: 提取函数体和全局变量
        extracted = self._extract_code_blocks(code)

        # initialize中的赋值仍留在初始化时执行，保留条件、调用顺序及上下文。
        # 将g.x提升到模块顶层会使动态代码/账户读取早于QMT init，甚至越过条件分支。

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
            # 聚宽常见的 set_slip_fee() 只包含滑点/手续费设置；这些调用在大QMT
            # 中由回测界面配置，移除后若留下 if/elif 空分支会造成语法错误。
            if func_name == 'set_slip_fee' and not re.search(
                r'\b(pass|return|log_info|passorder|_jq_config_order_cost|_jq_config_slippage)\b', body
            ):
                body = '    pass\n'
                self._add_change('set_slip_fee() 改为空函数（滑点与手续费由大QMT回测界面配置）')
            # 聚宽初始化函数常仅包含 set_option、set_benchmark 等设置；这些 API
            # 被移除后可能留下空函数，Python/QMT 会因此在加载阶段报 IndentationError。
            if not any(
                line.strip() and not line.lstrip().startswith('#')
                for line in body.splitlines()
            ):
                body = '    pass\n'
                self._add_change(f'为转换后为空的函数补充 pass: {func_name}()')
            converted_functions[func_name] = {
                'body': body,
                'params': func_info['params'],
                'uses_data': func_info.get('uses_data', False),
            }

        # 修正函数调用参数
        for func_name in converted_functions:
            converted_functions[func_name]['body'] = self._fix_func_calls(
                converted_functions[func_name]['body'], all_func_names)
        if self.repair_strategy_logic:
            self._enforce_ranked_rotation(converted_functions)
            self._ensure_daily_state_resets(converted_functions)
            self.conversion_report['warnings'].append('显式开启策略修复模式，输出不再保证保留原信号逻辑')

        # Step 5: 生成最终脚本
        final_code = self._generate_script(
            global_vars=extracted['global_vars'],
            functions=converted_functions,
            analysis=analysis,
        )
        final_code = bind_source_configuration(final_code, self.asset_types,
                                              self.default_order_costs, self.strict_config,
                                              self.bar_sessions, self.bar_volume_multipliers,
                                              self.index_sectors, self.security_snapshots,
                                              self.security_universes, self.current_data_snapshots,
                                              self.daily_limits, self.opening_costs,
                                              self.industry_sectors, self.factor_fields,
                                              self.industry_catalog, self.fundamental_fields,
                                              self.fundamental_universe, self.future_products,
                                              self.concept_sectors, self.concept_catalog,
                                              self.finance_table_data, self.finance_table_coverage,
                                              self.extra_data, self.extra_data_coverage,
                                              self.source_table_data, self.source_table_coverage)
        if self.restricted:
            final_code = self._restrict_runtime(
                final_code, allow_tushare=self.tushare_backend,
                allow_embedded_dependencies=bool(dependency_bundle))
            if self.tushare_backend:
                self._add_change('受限终端模式：无策略文件读写；显式允许Tushare联网，其余外网模块仍禁止')
            else:
                self._add_change('受限终端模式：不读写文件、不引入网络服务；持仓缓存仅驻留内存')

        validate_qmt_syntax(final_code, self.target_python, '<jq_to_daqmt>')
        self.conversion_report['target_python'] = '.'.join(map(str, self.target_python))

        if output_file:
            with open(output_file, 'w', encoding='gbk') as f:
                f.write(final_code)

        if self.verbose:
            self._print_report()

        return final_code

    @staticmethod
    def _normalize_python2_print_statements(source):
        """Normalize only simple Python 2 print statements; leave ambiguous forms for review."""
        output = []
        converted = 0
        for line in source.splitlines(True):
            ending = '\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''
            body = line[:-len(ending)] if ending else line
            match = re.match(r'^(?P<indent>[ \t]*)print\b(?P<space>[ \t]+)(?P<expr>.+)$', body)
            if not match:
                output.append(line)
                continue
            expression = match.group('expr').strip()
            # Parenthesized print calls, redirection, comments, continuations and
            # semicolon suites have Python 2-specific ambiguity; do not guess.
            if (not expression or expression.startswith(('(', '>>')) or
                    '#' in expression or ';' in expression or expression.endswith('\\')):
                output.append(line)
                continue
            trailing_comma = expression.endswith(',')
            if trailing_comma:
                expression = expression[:-1].rstrip()
                if not expression:
                    output.append(line)
                    continue
            rendered = 'print(' + expression
            if trailing_comma:
                rendered += ', end=" ")'
            else:
                rendered += ')'
            output.append(match.group('indent') + rendered + ending)
            converted += 1
        return ''.join(output), converted

    def _build_active_api_mapping(self, source: str) -> Dict[str, str]:
        """Build source-aware mappings for implicit JoinQuant globals without
        rewriting a strategy's own definitions, imports, parameters, or values.
        """
        mapping = dict(self.api_mapping)
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return mapping

        bare_calls = {node.func.id for node in ast.walk(tree)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        if not bare_calls:
            return mapping

        bound_names = set()
        shadowed_names = set()
        jqdata_star_import = False
        jqdata_module_import = False
        jq_technical_analysis_star_import = False
        jq_technical_analysis_imports = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound_names.add(node.name)
                shadowed_names.add(node.name)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = node.args
                    arg_names = {arg.arg for arg in
                                 args.posonlyargs + args.args + args.kwonlyargs}
                    bound_names.update(arg_names)
                    shadowed_names.update(arg_names)
                    if args.vararg:
                        bound_names.add(args.vararg.arg)
                        shadowed_names.add(args.vararg.arg)
                    if args.kwarg:
                        bound_names.add(args.kwarg.arg)
                        shadowed_names.add(args.kwarg.arg)
            elif isinstance(node, ast.Import):
                bound_names.update(alias.asname or alias.name.split('.')[0]
                                   for alias in node.names)
                if any(alias.name == 'jqdata' for alias in node.names):
                    jqdata_module_import = True
            elif isinstance(node, ast.ImportFrom):
                bound_names.update(alias.asname or alias.name for alias in node.names)
                if node.module == 'jqdata':
                    jqdata_module_import = True
                if node.module == 'jqdata' and any(alias.name == '*'
                                                   for alias in node.names):
                    jqdata_star_import = True
                if node.module == 'jqlib.technical_analysis' and any(
                        alias.name == '*' for alias in node.names):
                    jq_technical_analysis_star_import = True
                if node.module == 'jqlib.technical_analysis':
                    for alias in node.names:
                        if alias.name in ('EMA', 'MA', 'EXPMA', 'ATR', 'MACD'):
                            imported_name = alias.asname or alias.name
                            jq_technical_analysis_imports[imported_name] = alias.name
                if node.module in ('numpy', 'math'):
                    for alias in node.names:
                        if alias.name == '*':
                            continue
                        if node.module == 'numpy' and alias.name in (
                                'ones', 'isnan', 'array', 'float32'):
                            mapping[alias.asname or alias.name] = 'np.' + alias.name
                        elif node.module == 'math' and alias.name == 'isnan':
                            mapping[alias.asname or alias.name] = 'math.isnan'
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    target_names = {child.id for child in ast.walk(target)
                                    if isinstance(child, ast.Name)}
                    bound_names.update(target_names)
                    shadowed_names.update(target_names)
        for imported_name, api_name in jq_technical_analysis_imports.items():
            if imported_name in bare_calls and imported_name not in shadowed_names:
                mapping[api_name] = '_jq_' + api_name
                mapping[imported_name] = '_jq_' + api_name
        numpy_ones_aliases = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == 'numpy'
            for alias in node.names if alias.name == 'ones'
        }
        if 'ones' in bare_calls and 'ones' not in bound_names:
            # JoinQuant exposes ones() as a platform global in some exported
            # strategies; map only when the source does not define its own name.
            mapping['ones'] = 'np.ones'
        for alias in numpy_ones_aliases & bare_calls:
            mapping[alias] = 'np.ones'
        if jqdata_star_import or jqdata_module_import:
            # JoinQuant strategy globals commonly expose NumPy-style numeric
            # helpers through ``from jqdata import *``.  The target template
            # does not import jqdata, so preserve those calls explicitly via
            # the NumPy namespace already used by generated adapters.
            for name in ('isnan', 'array', 'float32', 'mean', 'exp'):
                if name in bare_calls and name not in bound_names:
                    mapping[name] = 'np.' + name
        numpy_star_import = any(
            isinstance(node, ast.ImportFrom) and node.module == 'numpy'
            and any(alias.name == '*' for alias in node.names)
            for node in ast.walk(tree)
        )
        if numpy_star_import:
            for name in ('isnan', 'array', 'float32'):
                if name in bare_calls and name not in bound_names:
                    mapping[name] = 'np.' + name
        numpy_import = any(
            (isinstance(node, ast.Import) and any(alias.name == 'numpy' for alias in node.names))
            or (isinstance(node, ast.ImportFrom) and node.module == 'numpy')
            for node in ast.walk(tree)
        )
        if numpy_import:
            # Some archived JoinQuant exports use these platform globals beside
            # an explicit NumPy import; bind only when the strategy has no local
            # definition/import/assignment with the same name.
            for name in ('isnan', 'mean'):
                if name in bare_calls and name not in bound_names:
                    mapping[name] = 'np.' + name
        math_star_import = any(
            isinstance(node, ast.ImportFrom) and node.module == 'math'
            and any(alias.name == '*' for alias in node.names)
            for node in ast.walk(tree)
        )
        if math_star_import and 'isnan' in bare_calls and 'isnan' not in bound_names:
            mapping['isnan'] = 'math.isnan'
        if (jq_technical_analysis_star_import and 'EMA' in bare_calls
                and 'EMA' not in shadowed_names):
            mapping['EMA'] = '_jq_EMA'
        if (jq_technical_analysis_star_import and 'MA' in bare_calls
                and 'MA' not in shadowed_names):
            mapping['MA'] = '_jq_MA'
        if (jq_technical_analysis_star_import and 'EXPMA' in bare_calls
                and 'EXPMA' not in shadowed_names):
            mapping['EXPMA'] = '_jq_EXPMA'
        if (jq_technical_analysis_star_import and 'ATR' in bare_calls
                and 'ATR' not in shadowed_names):
            mapping['ATR'] = '_jq_ATR'
        if (jq_technical_analysis_star_import and 'MACD' in bare_calls
                and 'MACD' not in shadowed_names):
            mapping['MACD'] = '_jq_MACD'
        if 'send_message' in bare_calls and 'send_message' not in bound_names:
            mapping['send_message'] = '_jq_send_message'
        return mapping

    @staticmethod
    def _validate_restricted_file_io(source, allow_environment=False):
        """Reject source-level filesystem access before import rewriting can hide it."""
        tree = ast.parse(source)
        forbidden_modules = {'pathlib', 'tempfile', 'shutil', 'glob',
                             'fileinput', 'mmap', 'sqlite3', 'shelve', 'dbm'}
        file_open_aliases = {'open'}
        blocked_calls = {'open', '__import__', 'eval', 'exec', 'read_csv', 'to_csv',
                         'read_pickle', 'to_pickle', 'read_excel', 'to_excel',
                         'read_json', 'to_json', 'loadtxt', 'savetxt', 'mkdir',
                         'makedirs', 'read_text', 'write_text', 'read_bytes',
                         'write_bytes', 'unlink', 'rmdir', 'touch', 'iterdir',
                         'rglob', 'glob', 'symlink_to', 'hardlink_to',
                         'copyfile', 'copytree', 'listdir', 'walk'}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name.split('.')[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [(node.module or '').split('.')[0]]
                if node.module in ('builtins', 'io'):
                    file_open_aliases.update(alias.asname or alias.name for alias in node.names
                                             if alias.name == 'open')
            else:
                modules = []
            blocked = sorted(set(modules) & forbidden_modules)
            if 'os' in modules and not allow_environment:
                blocked.append('os')
            if blocked:
                raise ValueError('策略包含受限环境不可用模块: %s' % blocked)
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else '')
                if isinstance(node.func, ast.Attribute):
                    receiver = node.func.value
                    is_os_receiver = isinstance(receiver, ast.Name) and receiver.id == 'os'
                    is_os_module_receiver = (
                        isinstance(receiver, ast.Attribute)
                        and isinstance(receiver.value, ast.Name)
                        and receiver.value.id == 'os')
                    is_env_get = (is_os_module_receiver and receiver.attr == 'environ'
                                  and node.func.attr == 'get')
                    if ((is_os_receiver or is_os_module_receiver)
                            and not (allow_environment and
                                     (is_env_get or (is_os_receiver and name == 'getenv')))):
                        raise ValueError('策略仍含受限os调用，需人工迁移: %s' % name)
                if (isinstance(node.func, ast.Name) and node.func.id in file_open_aliases):
                    raise ValueError('策略仍含文件/动态执行调用，需人工迁移: open')
                if name in blocked_calls and not (
                        name == 'read_csv' and _is_embedded_csv_read(node)):
                    raise ValueError('策略仍含文件/动态执行调用，需人工迁移: %s' % name)

    @staticmethod
    def _restrict_runtime(source, allow_tushare=False,
                          allow_embedded_dependencies=False):
        """Replace generated persistence, never silently erase user strategy I/O."""
        replacements = {
            'log_info': 'def log_info(message, *args):\n    if args:\n        message = str(message) % args\n    print(message)\n',
            'init_strategy_files': '''def init_strategy_files():
    gvar.strategy_folder = None
    gvar.position_file = None
    gvar.tradelog_file = None
''',
            'load_strategy_position': '''def load_strategy_position():
    gvar.strategy_position = {}
    if not gvar.is_backtest:
        print('受限终端：无文件读写，策略缓存仅内存保存；真实持仓由QMT账户接口查询')
''',
            'save_strategy_position': 'def save_strategy_position():\n    return None\n',
            'handle_history_orders': '''def handle_history_orders(ContextInfo):
    if not gvar.is_backtest:
        print('受限终端：启动时不自动撤销历史委托，请在QMT核对未成交委托')
''',
        }
        tree = ast.parse(source)
        body = []
        has_embedded_bootstrap = (allow_embedded_dependencies and any(
            isinstance(node, ast.ClassDef) and node.name == '_QmtBundledModuleLoader'
            for node in ast.walk(tree)))
        forbidden_modules = {'requests', 'urllib', 'http', 'socket', 'aiohttp',
                             'subprocess', 'importlib', 'pathlib', 'tempfile',
                             'shutil', 'glob', 'fileinput', 'mmap', 'sqlite3',
                             'shelve', 'dbm'}
        if not allow_tushare:
            forbidden_modules.add('tushare')
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in replacements:
                body.append(ast.parse(replacements[node.name]).body[0])
                continue
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'STRATEGY_PATH'
                                                   for t in node.targets):
                continue
            body.append(node)
        tree.body = body
        file_open_aliases = {'open'}
        for node in ast.walk(tree):
            if (isinstance(node, ast.ImportFrom) and node.module in ('builtins', 'io')):
                file_open_aliases.update(alias.asname or alias.name for alias in node.names
                                         if alias.name == 'open')
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = []
                for alias in node.names:
                    generated_import = (
                        has_embedded_bootstrap and alias.name in
                        ('importlib', 'importlib.abc', 'importlib.util') and
                        (alias.asname or '').startswith('_qmt_dep_'))
                    if not generated_import:
                        modules.append(alias.name.split('.')[0])
            elif isinstance(node, ast.ImportFrom):
                modules = [(node.module or '').split('.')[0]]
            else:
                modules = []
            if set(modules) & forbidden_modules or ('os' in modules and not allow_tushare):
                raise ValueError('策略包含受限环境不可用模块: %s' % modules)
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else '')
                if isinstance(node.func, ast.Attribute):
                    receiver = node.func.value
                    is_os_receiver = (isinstance(receiver, ast.Name) and receiver.id == 'os')
                    is_os_module_receiver = (
                        isinstance(receiver, ast.Attribute)
                        and isinstance(receiver.value, ast.Name)
                        and receiver.value.id == 'os')
                    is_env_get = (is_os_module_receiver and receiver.attr == 'environ'
                                  and node.func.attr == 'get')
                    if ((is_os_receiver or is_os_module_receiver)
                            and not (allow_tushare and
                                     (is_env_get or (is_os_receiver and name == 'getenv')))):
                        raise ValueError('策略/依赖仍含受限os调用，需人工迁移: %s' % name)
                if isinstance(node.func, ast.Name) and node.func.id in file_open_aliases:
                    raise ValueError('策略仍含文件/动态执行调用，需人工迁移: open')
                if name == 'exec' and allow_embedded_dependencies:
                    continue
                if name in {'open', '__import__', 'eval', 'exec', 'read_csv', 'to_csv',
                            'read_pickle', 'to_pickle', 'read_excel', 'to_excel',
                            'read_json', 'to_json', 'loadtxt', 'savetxt', 'mkdir',
                            'makedirs', 'read_text', 'write_text', 'read_bytes',
                            'write_bytes', 'unlink', 'rmdir', 'touch', 'iterdir',
                            'rglob', 'glob', 'symlink_to',
                            'hardlink_to', 'copyfile', 'copytree', 'listdir', 'walk'} and not (
                                name == 'read_csv' and _is_embedded_csv_read(node)):
                    raise ValueError('策略仍含文件/动态执行调用，需人工迁移: %s' % name)
        ast.fix_missing_locations(tree)
        network_note = ('允许Tushare在线数据' if allow_tushare else '无外部网络数据服务')
        result = '#coding:gbk\n# 受限QMT：无文件持久化，%s\n' % network_note + ast.unparse(tree) + '\n'
        compile(result, '<restricted_qmt>', 'exec')
        return result

    # ================================================================
    #  Step 1: 代码分析
    # ================================================================

    def _analyze_code(self, code: str) -> Dict:
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            target = '.'.join(map(str, self.target_python))
            raise ValueError(
                '源策略语法错误，或超出转换器宿主Python解析器能力；'
                '目标QMT Python %s：%s' % (target, exc))
        unsupported_source_queries = []
        analysis = {
            'has_initialize': bool(re.search(r'def\s+initialize\s*\(', code)),
            'has_handle_data': bool(re.search(r'def\s+handle_data\s*\(', code)),
            'has_trading': False,
            'uses_get_current_data': False,
            'uses_fundamentals': False,
            'uses_get_factor_values': False,
            'uses_index_stocks': False,
            'uses_portfolio': bool(re.search(r'\bportfolio\b', code)),
            'timing_functions': [],
            'strategy_name': 'JQ转大QMT策略',
            'tushare_functions': [],  # 需要注入的 tushare 函数列表
            'direct_tushare_imports': [],
            'preserved_import_statements': [],
            'unsupported_source_queries': unsupported_source_queries,
        }

        for node in tree.body:
            if isinstance(node, ast.Import) and any(
                    alias.name == 'tushare' or alias.name.startswith('tushare.')
                    for alias in node.names):
                analysis['direct_tushare_imports'].append(ast.get_source_segment(code, node))
            elif isinstance(node, ast.ImportFrom) and (node.module or '').split('.')[0] == 'tushare':
                analysis['direct_tushare_imports'].append(ast.get_source_segment(code, node))
            elif isinstance(node, ast.Import):
                aliases = [alias for alias in node.names
                           if alias.name.split('.')[0] in (self.approved_target_imports
                                                           | {'numpy', 'pandas'})
                           and alias.name.split('.')[0] not in ('tushare', 'jqdata', 'jqfactor')]
                if aliases:
                    analysis['preserved_import_statements'].append(
                        'import ' + ', '.join(
                            alias.name + (' as ' + alias.asname if alias.asname else '')
                            for alias in aliases))
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or '').split('.')[0]
                if (root in (self.approved_target_imports | {'numpy', 'pandas'})
                        and not node.level
                        and root not in ('tushare', 'jqdata', 'jqfactor')):
                    module = '.' * node.level + (node.module or '')
                    names = ', '.join(
                        alias.name + (' as ' + alias.asname if alias.asname else '')
                        for alias in node.names)
                    analysis['preserved_import_statements'].append(
                        'from %s import %s' % (module, names))

        if re.search(r'\b(order|order_value|order_target|order_target_value|order_target_percent)\s*\(', code):
            analysis['has_trading'] = True

        if re.search(r'\bget_current_data\s*\(', code):
            analysis['uses_get_current_data'] = True

        if re.search(r'\bget_fundamentals\s*\(', code):
            analysis['uses_fundamentals'] = True

        if re.search(r'\bget_factor_values\s*\(', code):
            analysis['uses_get_factor_values'] = True

        if re.search(r'\bget_index_stocks\s*\(', code):
            analysis['uses_index_stocks'] = True

        # 去重
        if self.tushare_backend:
            defined = {node.name for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            analysis['tushare_functions'] = sorted({
                node.func.id for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _TUSHARE_DATA_FUNCTIONS
                and node.func.id not in defined
            })
        else:
            analysis['tushare_functions'] = []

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

    def _audit_import_dependencies(self, source: str) -> List[Dict]:
        """Inventory source imports; a successful rewrite does not package dependencies."""
        tree = ast.parse(source)
        stdlib_modules = {
            '__future__', 'abc', 'argparse', 'array', 'ast', 'bisect', 'calendar',
            'collections', 'copy', 'csv', 'datetime', 'decimal', 'enum', 'functools',
            'hashlib', 'heapq', 'inspect', 'io', 'itertools', 'json', 'logging',
            'math', 'operator', 'os', 'pathlib', 'random', 're', 'statistics',
            'string', 'sys', 'time', 'traceback', 'typing', 'warnings', 'weakref',
        }
        rows = []

        def add(module, line):
            root = module.lstrip('.').split('.')[0]
            if module.startswith('.'):
                status = 'local_dependency_unresolved'
                note = '相对导入依赖未打包；请提供源文件目录并确认是否需要迁移'
            elif root in ('jqdata', 'jqfactor', 'jqlib'):
                status = 'joinquant_import_replaced'
                note = '聚宽平台导入会在生成策略中移除，并由大QMT适配层替代'
            elif root in ('numpy', 'pandas'):
                status = 'generated_runtime_dependency'
                note = '生成适配器固定使用该库；目标QMT版本仍需提供兼容包'
            elif root == 'tushare':
                status = ('tushare_backend_configured' if self.tushare_backend
                          else 'tushare_backend_not_enabled')
                note = ('已显式选择大QMT支持的Tushare后端；请按目标终端要求配置TOKEN及网络访问'
                        if self.tushare_backend else
                        '需显式启用大QMT的Tushare后端，并按目标终端要求配置TOKEN/网络')
            elif root in self.approved_target_imports:
                status = 'third_party_target_configured'
                note = '用户显式声明目标QMT环境已准备该依赖；转换器不安装或验证包版本'
            elif root == 'xtquant':
                status = 'qmt_module_unverified'
                note = '需确认目标大QMT内置Python可导入该模块及对应接口'
            elif root in stdlib_modules:
                status = 'python_stdlib'
                note = 'Python标准库；目标终端Python版本仍需满足源代码所用接口'
            else:
                status = 'third_party_dependency_unverified'
                note = '未随单文件转换自动安装；需确认目标QMT环境已安装且版本兼容'
            rows.append({'module': module, 'line': line, 'status': status, 'note': note})

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(alias.name, node.lineno)
            elif isinstance(node, ast.ImportFrom):
                add(('.' * node.level) + (node.module or ''), node.lineno)
        return rows

    def _audit_api_compatibility(self, source, config_records):
        """Report each global call without claiming that a name mapping is equivalent."""
        tree = ast.parse(source)
        local_names = {node.name for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        imported_names = set()
        parameter_scopes = {}
        parent_nodes = {}
        jq_technical_analysis_star_import = False
        jq_technical_analysis_aliases = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parent_nodes[child] = node
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                names = {arg.arg for arg in
                         args.posonlyargs + args.args + args.kwonlyargs}
                if args.vararg:
                    names.add(args.vararg.arg)
                if args.kwarg:
                    names.add(args.kwarg.arg)
                parameter_scopes[node] = names
            if isinstance(node, ast.Import):
                imported_names.update(alias.asname or alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported_names.update(alias.asname or alias.name for alias in node.names)
                if node.module == 'jqlib.technical_analysis' and any(
                        alias.name == '*' for alias in node.names):
                    jq_technical_analysis_star_import = True
                if node.module == 'jqlib.technical_analysis':
                    for alias in node.names:
                        if alias.name in ('EMA', 'MA', 'EXPMA', 'ATR', 'MACD'):
                            imported_name = alias.asname or alias.name
                            jq_technical_analysis_aliases[imported_name] = alias.name
                # The generated runtime always imports these datetime symbols;
                # JoinQuant's wildcard imports often supplied them implicitly.
                if node.module == 'datetime' and any(alias.name == '*' for alias in node.names):
                    imported_names.update({'date', 'datetime', 'time', 'timedelta'})
        imported_names.update({'datetime', 'time', 'timedelta'})
        config_names = set(CONFIG_CALLS)
        config_lines = {(row['api'], row['line']) for row in config_records}
        subportfolio_counts = {}
        subportfolio_safe_single = {}
        subportfolio_safe_native_virtual = {}
        for row in config_records:
            if row['api'] != 'set_subportfolios':
                continue
            try:
                expression = ast.parse(row['expression'], mode='eval').body
                configs = expression.args[0] if isinstance(expression, ast.Call) and expression.args else None
                subportfolio_counts[row['line']] = (len(configs.elts)
                    if isinstance(configs, (ast.List, ast.Tuple)) else None)
                subportfolio_safe_single[row['line']] = False
                subportfolio_safe_native_virtual[row['line']] = False
                if isinstance(configs, (ast.List, ast.Tuple)) and len(configs.elts) == 1:
                    item = configs.elts[0]
                    if isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == 'SubPortfolioConfig':
                        kind = next((kw.value for kw in item.keywords if kw.arg == 'type'), None)
                        if kind is None and len(item.args) >= 2:
                            kind = item.args[1]
                        kind_value = 'stock' if kind is None else ast.literal_eval(kind)
                        subportfolio_safe_single[row['line']] = kind_value in (
                            'stock', 'fund', 'index_futures', 'futures')
                elif isinstance(configs, (ast.List, ast.Tuple)) and len(configs.elts) > 1:
                    kinds = []
                    futures_count = 0
                    statically_sized = True
                    for item in configs.elts:
                        if not (isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                                and item.func.id == 'SubPortfolioConfig'):
                            statically_sized = False
                            break
                        cash_node = next((kw.value for kw in item.keywords if kw.arg == 'cash'),
                                         item.args[0] if item.args else None)
                        kind_node = next((kw.value for kw in item.keywords if kw.arg == 'type'),
                                         item.args[1] if len(item.args) > 1 else None)
                        cash_value = ast.literal_eval(cash_node) if cash_node is not None else None
                        kind_value = 'stock' if kind_node is None else ast.literal_eval(kind_node)
                        if (isinstance(cash_value, bool) or
                                not isinstance(cash_value, (int, float)) or
                                not math.isfinite(float(cash_value)) or cash_value <= 0 or
                                kind_value not in ('stock', 'fund', 'index_futures', 'futures')):
                            statically_sized = False
                            break
                        kinds.append(kind_value)
                        if kind_value in ('index_futures', 'futures'):
                            futures_count += 1
                    subportfolio_safe_native_virtual[row['line']] = (
                        statically_sized and len(kinds) == len(configs.elts) and
                        futures_count <= 1)
            except (SyntaxError, AttributeError, IndexError, ValueError, TypeError):
                subportfolio_counts[row['line']] = None
                subportfolio_safe_single[row['line']] = False
                subportfolio_safe_native_virtual[row['line']] = False
        has_safe_native_virtual_subportfolios = any(subportfolio_safe_native_virtual.values())
        # Some valid JoinQuant strategies build the config list in a helper or
        # variable.  The native adapter validates the resulting list, each
        # SubPortfolioConfig, supported asset type and cash at runtime, so an
        # opaque expression need not be rejected merely because static analysis
        # cannot count it.  A literal unsupported configuration remains blocked.
        has_dynamic_subportfolio_config = any(
            count is None for count in subportfolio_counts.values())
        known_api_names = (set(self._active_api_mapping) | set(self.log_mapping)
                           | config_names | set(self.unsupported_apis)
                           | set(_REWRITTEN_SOURCE_CONSTRUCTORS)
                           | {'set_price_limit', 'transfer_cash'})
        if jq_technical_analysis_star_import:
            known_api_names.update({'EMA', 'MA', 'EXPMA', 'ATR', 'MACD'})
        known_api_names.update(jq_technical_analysis_aliases.values())
        api_aliases = {}
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    value = node.value
                    if not isinstance(value, ast.Name):
                        continue
                    canonical = api_aliases.get(value.id, value.id)
                    if canonical not in known_api_names:
                        continue
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in api_aliases:
                            api_aliases[target.id] = canonical
                            changed = True
        audit = []
        seen = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            alias_call = False
            assigned_api_alias_call = False
            if isinstance(node.func, ast.Name):
                raw_name = node.func.id
                name = jq_technical_analysis_aliases.get(
                    raw_name, api_aliases.get(raw_name, raw_name))
                alias_call = raw_name != name
                assigned_api_alias_call = (raw_name in api_aliases and
                                           raw_name not in jq_technical_analysis_aliases)
                scope = parent_nodes.get(node)
                parameter_shadowed = False
                while scope is not None:
                    if raw_name in parameter_scopes.get(scope, ()):
                        parameter_shadowed = True
                        break
                    scope = parent_nodes.get(scope)
                is_joinquant_ta_api = (
                    name in ('EMA', 'MA', 'EXPMA', 'ATR', 'MACD') and
                    (jq_technical_analysis_star_import or
                     name in jq_technical_analysis_aliases.values()))
                if (raw_name in local_names or name in local_names or
                        parameter_shadowed or
                        (name in imported_names and not is_joinquant_ta_api) or
                        name in dir(builtins)):
                    continue
            elif (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                  and node.func.value.id == 'log'):
                name = 'log.' + node.func.attr
            elif isinstance(node.func, ast.Name) and node.func.id == 'getattr':
                # Handled below; dynamic attribute resolution cannot be proven safe.
                continue
            else:
                continue
            key = (name, node.lineno)
            if key in seen:
                continue
            seen.add(key)
            if alias_call and name in CONFIG_CALLS:
                status = 'alias_requires_rewrite'
            elif (name in ('EMA', 'MA', 'EXPMA', 'ATR', 'MACD')
                  and assigned_api_alias_call and name not in local_names):
                status = 'unsupported_blocked'
            elif name == 'send_message' and name in self._active_api_mapping:
                status = 'side_effect_degraded'
            elif name == 'enable_profile' and name in self._active_api_mapping:
                status = 'mapped_adapter_unverified'
            elif self.tushare_backend and name in self._active_tushare_functions:
                status = 'mapped_adapter_unverified'
            elif name == 'StepRelatedSlippage' and name not in local_names:
                status = ('local_validation_only' if self.local_validation_only
                          else 'unsupported_blocked')
            elif name in self._active_api_mapping or name in self.log_mapping:
                status = 'mapped_adapter_unverified'
            elif name == 'set_subportfolios' and key[1] in subportfolio_counts:
                if subportfolio_safe_single.get(key[1], False):
                    status = 'rewritten_config_unverified'
                elif subportfolio_safe_native_virtual.get(key[1], False):
                    status = ('local_validation_only' if self.local_validation_only
                              else 'rewritten_config_unverified')
                elif subportfolio_counts.get(key[1]) is None:
                    # Opaque config expressions are validated by
                    # _jq_set_subportfolios at runtime.  Keep literal
                    # unsupported multi-configs blocked below.
                    status = 'rewritten_config_unverified'
                else:
                    status = 'unsupported_blocked'
            elif name == 'transfer_cash':
                if self.local_validation_only:
                    status = 'local_validation_only'
                elif (has_safe_native_virtual_subportfolios or
                      has_dynamic_subportfolio_config):
                    status = 'mapped_adapter_unverified'
                else:
                    status = 'unsupported_blocked'
            elif name == 'log.set_level':
                status = 'rewritten_config_unverified'
            elif name in _REWRITTEN_SOURCE_CONSTRUCTORS:
                status = 'rewritten_config_unverified'
            elif name in config_names and key in config_lines:
                status = 'rewritten_config_unverified'
            elif name in self.unsupported_apis:
                status = 'removed'
            elif name == 'set_price_limit':
                status = 'unsupported_blocked'
            else:
                status = 'manual_review'
            note = '名称映射/重写不代表与聚宽或内置QMT行为等价'
            if (name == 'set_subportfolios' and
                    subportfolio_safe_native_virtual.get(key[1], False)):
                note = ('静态股票/基金及最多一个期货组合将映射到同一QMT账号的按类型策略级虚拟账本；'
                        '期货权益/保证金以FUTURE账户为准，跨类型transfer_cash仅转移虚拟预算；运行时默认关闭，'
                        '回测需先用qmt_virtual_subportfolio_log_probe确认目标终端历史bar成交/账户时点行为，'
                        '再显式设置QMT_NATIVE_VIRTUAL_LEDGER_ASOF_CONFIRMED=True；实盘跨重启恢复需确认'
                        'get_history_trade_detail_data覆盖范围和订单备注JQVP<pindex>_，配置历史起始日后，'
                        '再显式设置QMT_NATIVE_VIRTUAL_LEDGER_HISTORY_CONFIRMED=True。'
                        '多pindex交易仍受虚拟现金预算、在途委托状态和汇总账户对账门禁约束')
            elif (name == 'set_subportfolios' and
                  subportfolio_counts.get(key[1]) is None):
                note = ('配置表达式无法静态展开；转换器保留表达式并由运行时验证SubPortfolioConfig类型、'
                        '组合数量/资金/资产类型、回测模式及虚拟账本as-of开关，不满足条件会明确失败')
            elif name == 'EMA' and status == 'mapped_adapter_unverified':
                note = ('JoinQuant官方jqdatasdk technical_analysis提供EMA，公式为alpha=2/(N+1)递推；'
                        '当前复用EXPMA历史收盘递推实现并使用最多30*N根行情预热。公开封装未说明'
                        '服务端种子/最小历史细节，fq_ref_date非空及未支持周期会明确拒绝；'
                        '实际数值仍需对照聚宽和Windows QMT样本核验')
            elif name == 'EMA' and status == 'unsupported_blocked':
                note = 'EMA通过变量赋值别名调用，生成器不会猜测其绑定范围；请直接调用EMA或使用显式导入别名'
            elif name == 'MA' and status == 'mapped_adapter_unverified':
                note = ('实现收盘价N期简单均值并保留单标的/多标的字典形状；'
                        '仅覆盖QMT支持的日/分钟周期，指定fq_ref_date会明确拒绝；'
                        '复权基准、停牌填充与聚宽服务端历史边界仍需样本核验')
            elif name == 'EXPMA' and status == 'mapped_adapter_unverified':
                note = ('按公开公式对收盘价递推alpha=2/(N+1)，返回单标的/多标的字典；'
                        '使用最早可取close作为递推种子并请求最多30*N根预热数据，'
                        '公开Python封装未说明服务端种子/最小历史与复权细节，仍需样本核验')
            elif name == 'ATR' and status == 'mapped_adapter_unverified':
                note = ('按JoinQuant公开公式计算MTR及其N期简单移动平均ATR，返回两个代码字典；'
                        'QMT本地OHLC、停牌填充、复权和历史边界未与聚宽服务端逐值对照；'
                        '指定fq_ref_date会明确拒绝，结果仍需真实样本核验')
            elif name == 'MACD' and status == 'mapped_adapter_unverified':
                note = ('按JoinQuant公开公式返回DIF、DEA、MACD三个代码字典；EMA使用本地递推及最多'
                        '30倍周期预热。公开封装未说明服务端初始化种子/历史边界，复权与数值仍需样本核验；'
                        '指定fq_ref_date会明确拒绝')
            elif name == 'enable_profile' and status == 'mapped_adapter_unverified':
                note = ('改用Python cProfile在策略模块加载至QMT回测结束间采样并打印前30项累计耗时；'
                        '仅用于回测诊断，不改变交易逻辑，但开销与JoinQuant平台分析器/统计口径不同')
            elif name == 'get_current_tick' and status == 'mapped_adapter_unverified':
                note = ('单证券、dt=None时转调QMT get_full_tick，并改名current/datetime/money及五档盘口字段；'
                        '多证券和历史dt明确拒绝。QMT与聚宽volume/amount单位、空快照和内置QMT版本返回值'
                        '仍需Windows样本核验；本地结构测试不证明实时推送/回测撮合等价')
            elif name in ('subscribe', 'unsubscribe', 'unsubscribe_all') and status == 'mapped_adapter_unverified':
                note = ('仅适配Tick频率：通过内置QMT ContextInfo.subscribe_quote/unsubscribe_quote桥接，'
                        '将QMT按代码分组的dict回调载荷转为聚宽handle_tick(context, tick)；'
                        '聚宽仅在Tick级策略支持订阅，目标QMT版本、柜台实时推送和回调时序仍需Windows验证')
            elif name == 'StepRelatedSlippage' and status in (
                    'unsupported_blocked', 'local_validation_only'):
                note = ('聚宽当前可核验API PDF仅定义FixedSlippage和PriceRelatedSlippage，未给'
                        'StepRelatedSlippage参数单位/撮合换算。仅本地验证模式按第三方兼容实现常见约定'
                        '将参数解释为tick总价差、单边取一半，并要求逐日price_tick快照；这不是聚宽官方'
                        '定义或等价证明，正式内置QMT转换仍失败关闭')
            elif name == 'transfer_cash' and status == 'mapped_adapter_unverified':
                note = ('只改动同账号虚拟账本，不调用QMT资金转账；要求静态可验证或运行时校验通过的'
                        '股票/基金多子组合、'
                        '回测as-of开关已确认且来源现金充足。与成交在同一秒时无法排序会明确拒绝；'
                        '实盘调用明确拒绝，Windows QMT成交/账户历史时点行为仍待采样验证')
            elif name == 'transfer_cash' and status in (
                    'unsupported_blocked', 'local_validation_only'):
                note = ('本地Runner可划转隔离子组合现金；原生QMT仅对静态已支持或动态运行时校验通过的'
                        '股票/基金多组合回测以事件账本模拟，不会对柜台真实转账；其他配置/实盘均失败关闭')
            elif name == 'send_message' and status == 'side_effect_degraded':
                note = '转换为本地日志提示，不会向聚宽微信/短信等渠道发送消息；严格模式拒绝此副作用降级'
            elif name == 'get_money_flow' and status == 'manual_review':
                note = ('尚无已验证的数据源映射。聚宽字段含按金额或成交量双阈值划分的资金流；'
                        'Tushare moneyflow的分档口径不同，不能直接按字段名替换。QMT内置文档提供'
                        'transactioncount1d相近数据，但其金额单位和逐字段映射仍需目标Windows样本确认；'
                        '因此严格兼容模式拒绝，避免静默生成未绑定/错误数值')
            elif name in ('financial_data_filter_dayu', 'financial_data_filter_xiaoyu',
                          'financial_data_filter_qujian') and status == 'mapped_adapter_unverified':
                note = ('有限兼容kuanke.wizard常见筛选调用：(证券列表, 单个财务字段, 阈值/二元区间)；'
                        'dayu按字段>阈值、xiaoyu按字段<阈值、qujian按闭区间筛选，使用既有'
                        'point-in-time get_fundamentals及显式QMT_FUNDAMENTAL_FIELDS映射，并保留输入证券顺序。'
                        'wizard包的完整实现/边界规则未公开核验；只适用于该调用形状，结果仍需与原策略逐值对照')
            elif name == 'get_valuation' and status == 'mapped_adapter_unverified':
                note = ('仅Tushare在线后端提供daily_basic字段子集映射；市值单位按聚宽公开SDK的亿元'
                        '定义换算，未支持字段会运行时报错，不能用于离线QMT快照模式；Tushare权限、'
                        '历史数据可见时点及其与聚宽源数据数值一致性仍需实测')
            elif name == 'normalize_code' and status == 'mapped_adapter_unverified':
                note = ('按聚宽API文档中的A股/基金代码格式转换示例适配：裸6位代码、SH/SZ前置或后置、'
                        '点分隔交易所及.XSHG/.XSHE格式；无法明确归属沪深或非6位代码失败关闭，'
                        '不扩展至期货、港股、北交所或其他证券类型')
            elif (self.tushare_backend and name in self._active_tushare_functions
                  and status == 'mapped_adapter_unverified'):
                note = ('由显式Tushare在线后端注入；字段范围、账户积分权限、网络和历史时点语义'
                        '仍需目标QMT环境核验，不代表本地离线回测可用')
            audit.append({'api': name, 'line': node.lineno, 'status': status,
                          'note': note})
        if self.tushare_backend and 'get_valuation' in self._active_tushare_functions:
            supported_valuation_fields = {
                'pe_ratio', 'pe_ratio_lyr', 'turnover_ratio', 'pb_ratio', 'ps_ratio',
                'capitalization', 'market_cap', 'circulating_cap',
                'circulating_market_cap',
            }
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == 'get_valuation'):
                    continue
                fields_node = next((kw.value for kw in node.keywords if kw.arg == 'fields'),
                                   node.args[3] if len(node.args) > 3 else None)
                try:
                    fields_value = ast.literal_eval(fields_node) if fields_node is not None else None
                except (ValueError, TypeError):
                    fields_value = None
                if isinstance(fields_value, str):
                    fields_value = [fields_value]
                if not (isinstance(fields_value, (list, tuple)) and fields_value
                        and all(isinstance(value, str) and value for value in fields_value)):
                    audit.append({
                        'api': 'get_valuation.fields', 'line': node.lineno,
                        'status': 'manual_review',
                        'note': ('Tushare daily_basic适配要求静态显式fields受支持子集；'
                                 '默认全字段或动态字段无法证明完整映射'),
                    })
                    continue
                unsupported_fields = sorted(set(fields_value) - supported_valuation_fields)
                if unsupported_fields:
                    audit.append({
                        'api': 'get_valuation.fields', 'line': node.lineno,
                        'status': 'unsupported_blocked',
                        'note': 'Tushare daily_basic未验证这些聚宽估值字段: ' +
                                ', '.join(unsupported_fields),
                    })
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == 'getattr'):
                continue
            receiver = (ast.get_source_segment(source, node.args[0]) or '<expr>') if node.args else '<missing>'
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                api = node.args[1].value
                if api not in known_api_names:
                    continue
                status = ('mapped_adapter_unverified' if api in self._active_api_mapping
                          else 'rewritten_config_unverified' if api in config_names
                          else 'removed' if api in self.unsupported_apis
                          else 'unsupported_blocked' if api in ('set_price_limit', 'transfer_cash')
                          else 'manual_review')
                label = 'getattr(%s, %r)' % (receiver, api)
            else:
                segment = ast.get_source_segment(source, node) or ''
                if ((node.lineno, segment) in
                        getattr(self, '_active_safe_global_lookup_sites', set())):
                    status = 'rewritten_config_unverified'
                    label = 'eval("g.%s" %% name) -> getattr(g, name)'
                else:
                    status = 'manual_review'
                    label = 'getattr(%s, <dynamic>)' % receiver
            key = (label, node.lineno)
            if key not in seen:
                seen.add(key)
                audit.append({'api': label, 'line': node.lineno, 'status': status,
                              'note': ('仅将固定模板eval("g.%%s" %% name)替换为只读getattr；'
                                       '不等于策略整体行为已验证' if status == 'rewritten_config_unverified'
                                       else '动态属性访问不能由静态分析证明与聚宽/大QMT行为一致')})
        return sorted(audit, key=lambda row: (row['line'], row['api']))

    # ================================================================
    #  Step 2: 移除不支持API
    # ================================================================

    def _remove_unsupported(self, code: str) -> str:
        # 顶格/单独成行的三引号在聚宽策略中经常只是章节分隔注释。
        # 提取函数时它们会被误归入上一个函数，进而破坏大QMT脚本缩进。
        code = re.sub(r"(?ms)^[ \t]*'''[ \t]*\r?\n.*?^[ \t]*'''[ \t]*\r?\n?", '', code)
        code = re.sub(r'(?ms)^[ \t]*"""[ \t]*\r?\n.*?^[ \t]*"""[ \t]*\r?\n?', '', code)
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
                if func_name == 'handle_data' and 'data' in kept_params:
                    uses_data = _validate_handle_data_data(
                        '\n'.join(body_lines),
                        getattr(self, '_active_source_helpers', {}))
                    result['functions'][func_name]['uses_data'] = uses_data
                    if uses_data:
                        self.conversion_report['api_compatibility'].append({
                            'api': 'handle_data.data[security].bar_fields',
                            'line': None,
                            'status': 'mapped_adapter_unverified',
                            'note': ('只映射聚宽定义的前一单位时间基础行情属性；price按文档映射avg，'
                                     'returns按(close-pre_close)/pre_close计算，paused读取QMT历史suspendFlag'
                                     '(仅0/1有效)，high_limit/low_limit读取前一bar日期的显式QMT_DAILY_LIMITS快照；'
                                     'mavg支持日线close及use_real_price=True时由money/已归一化volume'
                                     '计算的avg/price，vwap仅支持原始价日线；stddev按收盘价窗口计算并暂用总体标准差ddof=0'
                                     '(聚宽公开资料未说明ddof，映射未核验)。这些统计跳过明确停牌日且历史不足返回NaN；'
                                     'isnan只在证券生命周期快照证明'
                                     '未上市/已退市时返回True，历史缺口会报错。按源use_real_price设置复权。'
                                    'data仅允许传入可静态追踪的本地辅助函数，helper链路中的字段继续按同一规则校验；'
                                    '动态转交或别名用法需显式改写。'
                                     '目标QMT历史字段、amount单位和点时结果仍须实测。')})
                    else:
                        result['functions'][func_name]['params'] = ', '.join(
                            item for item in new_params if item != 'data')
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
        # jqdata导出的datetime模块与生成器导入的datetime类不可混淆。
        body = re.sub(r'\bdatetime\.timedelta(?=\s*\()', 'timedelta', body)
        body = re.sub(r'\bdatetime\.datetime(?=\s*\()', 'datetime', body)
        body = re.sub(r'\bdatetime\.date(?=\s*\()', '_jq_history_dt.date', body)
        # log 映射
        for jq_log, daqmt_log in self.log_mapping.items():
            body = re.sub(rf'\b{re.escape(jq_log)}\s*\(', f'{daqmt_log}(', body)

        # g.xxx → gvar.xxx (but not gvar.gvar.)
        body = re.sub(r'\bg\.(\w+)', r'gvar.\1', body)
        body = body.replace('gvar.gvar.', 'gvar.')

        # Common Python 2 dictionary methods have direct Python 3 equivalents.
        body = re.sub(r'\.(iteritems|iterkeys|itervalues)(?=\s*\()',
                      lambda match: '.' + match.group(1)[4:], body)
        body = re.sub(r'\.has_key(?=\s*\()', '.__contains__', body)

        # 转换context.portfolio整体；不能改写用户自己命名的portfolio变量。
        body = re.sub(r'\bcontext\.portfolio\b', '_get_portfolio(ContextInfo)', body)
        # 单子组合映射到当前QMT绑定组合；多子组合在配置适配器中显式拒绝。
        body = re.sub(r'\bcontext\.subportfolios\b', 'ContextInfo.subportfolios', body)

        # _get_all_securities( → get_all_securities(
        body = body.replace('_get_all_securities(', 'get_all_securities(')

        # current_dt → gvar._today_dt (全局替换，回测/实盘通用当前bar时间)
        body = body.replace('current_dt', 'gvar._today_dt')
        # Preserve nested expressions such as record(value=round(x, 2)); a
        # closing-parenthesis regex truncated these calls and emitted invalid code.
        body = re.sub(r'(?<![\w.])record(?=\s*\()', '_jq_record', body)
        # getattr(g, / hasattr(g, → gvar
        body = body.replace('getattr(g,', 'getattr(gvar,')
        body = body.replace('hasattr(g,', 'hasattr(gvar,')
        # previous_date → _previous_date(ContextInfo) (用\b避免匹配_previous_date中的previous_date)
        body = re.sub(r'\bprevious_date\b', '_previous_date(ContextInfo)', body)
        # context.current_dt 也已在前面的 context_access 中处理

        # API 名称映射（最长优先）
        api_mapping = dict(self._active_api_mapping)
        for api in self._active_tushare_functions:
            api_mapping[api] = '_jq_tushare_' + api
        sorted_apis = sorted(api_mapping.items(), key=lambda x: -len(x[0]))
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
            if re.search(r'\b_jq_(?:order(?:_target_percent|_target_value|_target|_value)?|cancel_order)\s*\(', stripped):
                result_lines.append(line)
                continue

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
                f'{indent}print("[调仓检查]", {sec}, "持仓", _current, "可卖", _closeable, "目标", ({target}), "差额", _diff)\n'
                f'{indent}if _diff > 0:\n'
                f'{indent}    print("[委托调用] 买入", {sec}, _diff, "股；成交以QMT回报为准")\n'
                f"{indent}    _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}    passorder(OPTYPE_BUY, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _diff, STRATEGY_NAME, 0, _uoi, ContextInfo)\n'
                f'{indent}elif _diff < 0:\n'
                f'{indent}    _sell_volume = min(abs(_diff), _closeable)\n'
                f'{indent}    if _sell_volume > 0:\n'
                f'{indent}        print("[委托调用] 卖出", {sec}, _sell_volume, "股；成交以QMT回报为准")\n'
                f"{indent}        _uoi = f\"{{STRATEGY_NAME}}_{{datetime.now().strftime('%Y%m%d%H%M%S')}}\"\n"
                f'{indent}        passorder(OPTYPE_SELL, ORDER_TYPE_VOLUME, ACCOUNT_ID, {sec}, '
                f'PRTYPE_OPPOSITEBEST, -1, _sell_volume, STRATEGY_NAME, 0, _uoi, ContextInfo)\n'
                f'{indent}    else:\n'
                f'{indent}        print("[跳过委托] 可卖数量为0", {sec})\n'
                f'{indent}else:\n'
                f'{indent}    print("[跳过委托] 持仓已等于目标", {sec})'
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
        # 不改写源策略的字符串、字典键和比较条件，原生接口边界单独转换。
        return body

    def _fix_get_price_params(self, body: str) -> str:
        """移除大QMT不支持的 get_market_data_ex 参数"""
        import re as re2
        body = re2.sub(r"\bperiod\s*=\s*['\"]daily['\"]", 'period="1d"', body)
        body = re2.sub(r"\bperiod\s*=\s*['\"]minute['\"]", 'period="1m"', body)
        # 这些是聚宽适配器参数，不应在转换时删除停牌/复权/返回形状语义。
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
            '#coding:gbk',
            '"""',
            f'聚宽策略 → 大QMT 自动转换 (V3.0) — 回测实盘一体版',
            '"""',
            '# 目标QMT Python语法: %s.%s' % self.target_python,
            '',
            'import json',
            'import math',
            'import numpy as np',
            'import pandas as pd',
            'import cProfile',
            'import pstats',
            'import io',
            'from datetime import datetime, time, timedelta',
            '',
            '# ========================================',
            '# 参数配置（请修改为实际值）',
            '# ========================================',
            f"ACCOUNT_ID = '{self.account_id}'",
            "QMT_TARGET_PYTHON = '%s.%s'" % self.target_python,
            "ACCOUNT_TYPE = 'STOCK'",
            "ACCOUNT_MODE = 'MONEY'      # MONEY=固定金额, RATIO=按账户比例",
            "ACCOUNT_MONEY = 50000       # ACCOUNT_MODE为MONEY时有效",
            "ACCOUNT_RATIO = 0.3         # ACCOUNT_MODE为RATIO时有效",
            "ORDER_TIMEOUT = 60             # 订单超时秒数",
            "STRATEGY_TRADETIME = '09:45:00'  # 实盘交易时间 HH:MM:SS",
            "STRATEGY_PATH = r'D:\\量化策略'  # 策略文件存储路径",
            "STRATEGY_NAME = 'JQ转大QMT策略'",
            "TOKEN = '请填入自己Tushare的token'  # 使用Tushare数据函数时按目标环境要求配置",
            '',
            '# ========================================',
            '# Tushare 配置说明',
            '# ========================================',
            '# 大QMT已支持Tushare数据源；请按目标终端要求配置有效Token及网络访问',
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

        if analysis.get('local_dependency_bootstrap'):
            parts.extend(['', analysis['local_dependency_bootstrap']])
        if analysis.get('local_import_statements'):
            parts.extend(analysis['local_import_statements'])

        for import_line in analysis.get('direct_tushare_imports', []):
            if import_line and import_line not in parts:
                parts.append(import_line)

        for import_line in analysis.get('preserved_import_statements', []):
            if import_line and import_line not in parts:
                parts.append(import_line)

        if not analysis.get('tushare_functions') and not analysis.get('direct_tushare_imports'):
            # 纯行情策略不应携带外部服务安装说明和Token占位参数。
            start = parts.index('# Tushare 配置说明') - 1
            end = parts.index('# passorder 下单常量（勿修改）') - 1
            del parts[start:end]
            parts = [line for line in parts if not line.startswith('TOKEN = ')]

        parts.extend([
            '_jq_profile = None',
            'def _jq_enable_profile():',
            '    """Enable local cProfile diagnostics; this is not JoinQuant cloud profiling."""',
            '    global _jq_profile',
            '    if _jq_profile is None:',
            '        _jq_profile = cProfile.Profile()',
            '        _jq_profile.enable()',
            '        print("[QMT_PROFILE] cProfile已启用；有额外运行开销，统计口径不同于聚宽")',
            '    return True',
            '',
            'def _jq_finish_profile():',
            '    """Stop local profiling and print the hottest 30 cumulative-time entries."""',
            '    global _jq_profile',
            '    if _jq_profile is None:',
            '        return',
            '    _profile = _jq_profile',
            '    _jq_profile = None',
            '    _profile.disable()',
            '    _stream = io.StringIO()',
            '    pstats.Stats(_profile, stream=_stream).sort_stats("cumulative").print_stats(30)',
            '    print("[QMT_PROFILE] 回测性能统计\\n" + _stream.getvalue())',
            '',
        ])
        if global_vars:
            for global_line in global_vars:
                global_line = re.sub(r'\benable_profile\s*\(\s*\)',
                                     '_jq_enable_profile()', global_line)
                parts.append(global_line)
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
        if analysis.get('has_trading') or analysis.get('uses_portfolio'):
            parts.extend([
                'def _get_position_volumes(code):',
                '    """返回(总持仓, 可卖持仓)，兼容QMT回测中可卖数量延迟刷新。"""',
                '    code = _jq_native_code(code)',
                '    for _p in get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION"):',
                '        if _p.m_strInstrumentID + "." + _p.m_strExchangeID == code:',
                '            _total = int(getattr(_p, "m_nVolume", 0) or 0)',
                '            _closeable = int(getattr(_p, "m_nCanUseVolume", 0) or 0)',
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
                '    code = _jq_native_code(code)',
                '    _pos_list = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION")',
                '    for _p in _pos_list:',
                '        if _p.m_strInstrumentID + "." + _p.m_strExchangeID == code:',
                '            value = getattr(_p, "m_dMarketValue", getattr(_p, "m_dInstrumentValue", None))',
                '            if value is None:',
                '                raise ValueError("持仓缺少实际市值")',
                '            return value',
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

        parts.extend([
            'def _jq_get_all_trade_days():',
            '    """返回截止当前可见日期的交易日；本地验证必须提供完整市场日历快照。"""',
            '    import datetime as _jq_all_days_dt',
            '    import numpy as _jq_all_days_np',
            '    _ctx = gvar._ctx',
            '    _end = _jq_history_now().strftime("%Y%m%d")',
            '    _dates = _ctx.get_trading_dates("SH", "19900101", _end, -1, "1d")',
            '    if getattr(_ctx, "is_local_validation", False):',
            '        _log = _ctx._r.calendar_query_log',
            '        if not _log or _log[-1].get("origin") != "explicit_market_calendar":',
            '            raise NotImplementedError("get_all_trade_days本地模式需要覆盖19900101至当前日期的完整SH交易日历快照")',
            '    _result = []',
            '    for _value in _dates:',
            '        _day = _jq_market_date(_value)',
            '        if _day.strftime("%Y%m%d") > _end:',
            '            raise ValueError("QMT交易日历返回了未来日期: " + str(_day))',
            '        if _result and _day <= _result[-1]:',
            '            raise ValueError("QMT交易日历存在重复或倒序日期: " + str(_day))',
            '        _result.append(_day)',
            '    if not _result:',
            '        raise NotImplementedError("QMT没有返回SH完整交易日历")',
            '    return _jq_all_days_np.asarray(_result, dtype=object)',
            '',
        ])

        # _previous_date helper
        parts.extend([
            'def _previous_date(ContextInfo):',
            '    """返回真正的date对象，不用今天冒充上一交易日。"""',
            '    today = _jq_history_now().date()',
            '    dates = ContextInfo.get_trading_dates("SH", (today - timedelta(days=40)).strftime("%Y%m%d"), (today - timedelta(days=1)).strftime("%Y%m%d"), 1)',
            '    past = [_jq_market_date(value) for value in dates]',
            '    past = [value for value in past if value < today]',
            '    if not past:',
            '        raise ValueError("缺少前一交易日，不能使用当前日替代")',
            '    return max(past)',
            '',
        ])

        # _get_position_dict + _PortfolioCompat (trading strategies)
        if analysis.get('has_trading') or analysis.get('uses_portfolio'):
            parts.extend([
                'def _get_position_dict(ContextInfo, pindex=0):',
                '    """获取持仓字典 {code: Pos对象}"""',
                '    return _jq_positions(ContextInfo, pindex)',
                '',
                'class _PortfolioCompat:',
                '    """聚宽 portfolio 兼容对象"""',
                '    def __init__(self, ContextInfo, pindex=0):',
                '        self._ctx = ContextInfo',
                '        self._pindex = pindex',
                '    @property',
                '    def _acct(self):',
                '        if getattr(self._ctx, "is_local_validation", False):',
                '            rows = self._ctx.get_trade_detail_data(ACCOUNT_ID, _jq_portfolio_account_type(self._ctx, self._pindex), "ACCOUNT", pindex=self._pindex)',
                '        else:',
                '            if len(getattr(self._ctx, "_jq_subportfolio_configs", ())) > 1:',
                '                rows = [_jq_native_virtual_account(self._ctx, self._pindex)]',
                '            else:',
                '                if self._pindex != 0: raise NotImplementedError("QMT原生账户接口不支持虚拟子组合pindex")',
                '                rows = get_trade_detail_data(ACCOUNT_ID, ACCOUNT_TYPE, "ACCOUNT")',
                '        if not rows:',
                '            raise ValueError("缺少账户回报，不能假定可用资金")',
                '        return rows[0]',
                '    @property',
                '    def total_value(self):',
                '        return self._acct.m_dBalance',
                '    @property',
                '    def available_cash(self):',
                '        return self._acct.m_dAvailable',
                '    @property',
                '    def starting_cash(self):',
                '        if getattr(self._ctx, "is_local_validation", False) and getattr(self._ctx._r, "_portfolio_states", None):',
                '            return self._ctx._r._portfolio_states[self._pindex].configured_cash',
                '        capital = getattr(self._ctx, "capital", None)',
                '        if getattr(self._ctx, "do_back_test", False) and capital is not None and float(capital) > 0:',
                '            return float(capital)',
                '        value = getattr(self._acct, "m_dInitBalance", None)',
                '        if value is None:',
                '            value = getattr(self._ctx, "capital", None)',
                '        if value is None:',
                '            raise ValueError("账户回报缺少初始资金，不能推断子组合starting_cash")',
                '        return float(value)',
                '    @property',
                '    def returns(self):',
                "        if not getattr(self._ctx, 'do_back_test', False):",
                "            raise NotImplementedError('returns requires verified cash-flow accounting outside backtest')",
                '        initial = float(self.starting_cash)',
                '        if not np.isfinite(initial) or initial <= 0:',
                "            raise ValueError('Invalid initial capital for backtest returns')",
                '        return float(self.total_value) / initial - 1.0',
                '    @property',
                '    def positions(self):',
                '        return _get_position_dict(self._ctx, self._pindex)',
                '',
                'def _get_portfolio(ContextInfo, pindex=0):',
                '    return _PortfolioCompat(ContextInfo, pindex)',
                '',
            ])

        # ---- Tushare 数据函数注入 ----
        tushare_funcs = analysis.get('tushare_functions', [])
        if tushare_funcs:
            if not _get_tushare_injection:
                raise RuntimeError('Tushare数据函数注入模块不可用，拒绝生成不完整策略')
            tushare_code = _get_tushare_injection(
                tushare_funcs, tushare_token='', target_platform='qmt')
            if not tushare_code:
                raise RuntimeError('Tushare模式未能生成所需数据函数: %s' %
                                    ', '.join(tushare_funcs))
            tushare_code = tushare_code.replace(
                "ts.set_token('test_token')", "ts.set_token(TOKEN)")
            for function in tushare_funcs:
                tushare_code = re.sub(
                    rf'\b{re.escape(function)}\b',
                    '_jq_tushare_' + function, tushare_code)
            parts.append(tushare_code)
            parts.append('')
            self._add_change('注入Tushare数据函数并绑定TOKEN: %s' %
                             ', '.join(tushare_funcs))

        # ---- 策略函数 ----
        parts.append('# ========================================')
        parts.append('# 策略函数')
        parts.append('# ========================================')
        parts.append('')

        for func_name, func_info in functions.items():
            if func_name in ('initialize',):
                continue  # 已注入 init()
            # handlebar 会调用 handle_data，必须保留其转换后的函数定义。
            body = func_info['body']
            params = func_info['params']
            parts.append(f'def {func_name}({params}):')
            if body.strip():
                dedented = textwrap.dedent(body)
                if func_name == 'on_backtest_finished':
                    parts.append('    try:')
                    parts.append(textwrap.indent(dedented, '        '))
                    parts.append('    finally:')
                    parts.append('        _jq_finish_profile()')
                else:
                    parts.append(textwrap.indent(dedented, '    '))
            else:
                parts.append('    pass')
                if func_name == 'on_backtest_finished':
                    parts.append('    _jq_finish_profile()')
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
        if analysis.get('tushare_functions'):
            parts.append('    gvar._ctx = ContextInfo')
            parts.append('    if gvar.is_backtest:')
            parts.append('        gvar._today_dt = _jq_history_now()')
        parts.append(f"    print(f'{{STRATEGY_NAME}}: {{\"回测\" if gvar.is_backtest else \"实盘\"}}模式')")
        parts.append('')

        # 注入 initialize() 非赋值行（run_daily / log.info 等）
        if 'initialize' in functions:
            init_body = functions['initialize']['body']
            if init_body.strip():
                parts.append('    # ===== 原聚宽 initialize() =====')
                for line in init_body.split('\n'):
                    stripped = line.strip()
                    if stripped.startswith('enable_profile('):
                        parts.append('    _jq_enable_profile()')
                        continue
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
        parts.append('    gvar._ctx = ContextInfo')
        parts.append('    gvar._today_dt = _jq_history_now()')
        parts.append('    gvar._today = gvar._today_dt.strftime("%Y%m%d")')
        parts.append('    _jq_dispatch_schedule(ContextInfo)')
        parts.append('')
        if analysis['has_handle_data'] and 'handle_data' in functions:
            if functions['handle_data'].get('uses_data'):
                parts.append('    handle_data(ContextInfo, _jq_previous_bar_data(ContextInfo))')
            else:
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

        if 'on_backtest_finished' not in functions:
            parts.extend([
                '# QMT内置策略引擎在回测所有K线完成后调用此生命周期回调。',
                'def on_backtest_finished(ContextInfo):',
                '    if not getattr(ContextInfo, "do_back_test", False):',
                '        return',
                '    print("[QMT_BACKTEST_COMPLETED] strategy=%s barpos=%s" %',
                '          (STRATEGY_NAME, getattr(ContextInfo, "barpos", "unknown")))',
                '    _jq_finish_profile()',
                '',
            ])
            self.conversion_report['completion_notification'] = {
                'callback': 'on_backtest_finished',
                'generated': True,
                'marker': '[QMT_BACKTEST_COMPLETED]',
                'evidence': 'bundled xtquant.qmttools.stgframe calls it after backtest run_bar',
            }
        else:
            self.conversion_report['completion_notification'] = {
                'callback': 'on_backtest_finished',
                'generated': False,
                'marker': None,
                'reason': '源策略已定义同名生命周期函数；保留源函数，不覆盖其行为',
            }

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
            '               start_date=None, security=None, fq="pre", end_date=None, frequency=None, panel=True, fill_paused=None):',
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
            '    native_codes = [_jq_native_code(code) for code in stock_codes]',
            '    if len(set(native_codes)) != len(native_codes):',
            '        raise ValueError("同一证券不能用多个后缀重复查询")',
            '    if fields is None:',
            '        fields = [\"close\"]',
            '    if isinstance(fields, str):',
            '        fields = [fields]',
            '    if start_time is None:',
            '        start_time = start_date or \"\"',
            '    if end_time is None and end_date is not None:',
            '        end_time = end_date',
            '    if frequency is not None:',
            '        period = frequency',
            '    if end_time is None:',
            '        end_time = _jq_history_now().strftime("%Y%m%d%H%M%S")',
            '    if hasattr(start_time, "strftime"):',
            '        start_time = start_time.strftime("%Y%m%d%H%M%S") if isinstance(start_time, datetime) else start_time.strftime("%Y%m%d")',
            '    if hasattr(end_time, "strftime"):',
            '        end_time = end_time.strftime("%Y%m%d%H%M%S") if isinstance(end_time, datetime) else end_time.strftime("%Y%m%d")',
            '    start_time = str(start_time).replace("-", "").replace(":", "").replace(" ", "")',
            '    end_time = str(end_time).replace("-", "").replace(":", "").replace(" ", "")',
            '    if count is None:',
            '        count = -1',
            '    period = {\"daily\": \"1d\", \"day\": \"1d\", \"minute\": \"1m\", \"min\": \"1m\"}.get(period, period)',
            '    if isinstance(fields, str):',
            '        fields = [fields]',
            '    field_aliases = {\"money\": \"amount\"}',
            '    qmt_fields = [field_aliases.get(field, field) for field in fields]',
            '',
            '    if _SOURCE_CONFIG.options.get(\"avoid_future_data\") is True:',
            '        _visible_time = _jq_history_now()',
            '        _daily_periods = (\"1d\", \"2d\", \"3d\", \"5d\", \"1w\", \"1mon\", \"1q\", \"1hy\", \"1y\")',
            '        if period in _daily_periods or len(end_time) == 8:',
            '            _requested_time = _jq_history_dt.datetime.strptime(end_time[:8], \"%Y%m%d\").date()',
            '            if _requested_time > _visible_time.date():',
            '                raise ValueError(\"avoid_future_data禁止查询未来行情: \" + end_time)',
            '        else:',
            '            if len(end_time) == 13 and end_time.isdigit():',
            '                _requested_text = timetag_to_datetime(int(end_time), \"%Y%m%d%H%M%S\")',
            '                _requested_time = _jq_history_dt.datetime.strptime(_requested_text, \"%Y%m%d%H%M%S\")',
            '            elif len(end_time) == 12 and end_time.isdigit():',
            '                _requested_time = _jq_history_dt.datetime.strptime(end_time, \"%Y%m%d%H%M\")',
            '            else:',
            '                _requested_time = _jq_history_dt.datetime.strptime(end_time[:14], \"%Y%m%d%H%M%S\")',
            '            if _requested_time > _visible_time:',
            '                raise ValueError(\"avoid_future_data禁止查询未来行情: \" + end_time)',
            '    raw = gvar._ctx.get_market_data_ex(',
            '        fields=qmt_fields, stock_code=native_codes, period=period,',
            '        start_time=str(start_time), end_time=str(end_time), count=count,',
            '        dividend_type={"pre": "front", "post": "back", None: "none", "none": "none"}[fq],',
            '        fill_data=(not skip_paused) and (True if fill_paused is None else bool(fill_paused)), subscribe=not gvar.is_backtest)',
            '    print("[行情查询]", stock_codes, "周期", period, "起止", start_time, end_time, "请求根数", count)',
            '    if not isinstance(raw, dict):',
            '        raise TypeError("行情返回类型不是dict: " + str(type(raw)))',
            '    print("[行情返回] 证券键", list(raw.keys())[:5])',
            '',
            '    # {code: DataFrame} → flat DataFrame',
            '    rows = []',
            '    for code, native_code in zip(stock_codes, native_codes):',
            '        if native_code not in raw:',
            '            print("[行情缺失] 返回字典没有目标证券", code)',
            '            continue',
            '        df_item = raw[native_code]',
            '        if df_item is None or len(df_item) == 0:',
            '            print("[行情缺失] 目标证券数据为空", code)',
            '            continue',
            '        print("[原始行情]", code, "根数", len(df_item), "日期", str(df_item.index[0]), str(df_item.index[-1]), "字段", list(df_item.columns))',
            '        for idx in df_item.index:',
            '            row = {\"time\": idx, \"code\": code}',
            '            for f, qmt_field in zip(fields, qmt_fields):',
            '                row[f] = df_item.loc[idx, qmt_field] if qmt_field in df_item.columns else None',
            '                if f == "volume" and row[f] is not None:',
            '                    if not _jq_history_np.isfinite(float(row[f])) or float(row[f]) < 0:',
            '                        raise ValueError("成交量必须为有限非负数")',
            '                    row[f] = float(row[f]) * _jq_volume_multiplier(native_code)',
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
            '                return pd.to_datetime(timetag_to_datetime(int(text), "%Y%m%d%H%M%S"), format="%Y%m%d%H%M%S", errors="coerce")',
            '        return pd.to_datetime(value, errors=\"coerce\")',
            '    result[\"time\"] = result[\"time\"].map(_normalize_qmt_time)',
            '    result = result.dropna(subset=[\"time\"])',
            '    result = result.sort_values([\"code\", \"time\"]).reset_index(drop=True)',
            '    if result.duplicated(["code", "time"]).any():',
            '        raise ValueError("行情包含重复时间戳")',
            '    _end = pd.to_datetime(end_time, format="%Y%m%d" if len(end_time) == 8 else "%Y%m%d%H%M%S")',
            '    result = result[result["time"].dt.normalize() <= _end] if period == "1d" and len(end_time) == 8 else result[result["time"] <= _end]',
            '    if start_time:',
            '        _start = pd.to_datetime(start_time, format="%Y%m%d" if len(start_time) == 8 else "%Y%m%d%H%M%S")',
            '        result = result[result["time"] >= _start]',
            '    if count > 0:',
            '        result = result.groupby("code", group_keys=False).tail(count)',
            '',
            '    if len(stock_codes) == 1:',
            '        return result.drop(columns=[\"code\"]).set_index(\"time\")',
            '    if not panel:',
            '        return result',
            '    return _PriceData(result)',
            '',
            'def _jq_MA(security_list, check_date, timeperiod=5, unit="1d", include_now=True, fq_ref_date=None):',
            '    """JoinQuant jqlib MA: simple mean of close over selected bars."""',
            '    if isinstance(timeperiod, bool) or not isinstance(timeperiod, (int, np.integer)) or timeperiod <= 0:',
            '        raise ValueError("MA timeperiod必须是正整数")',
            '    if not isinstance(include_now, bool):',
            '        raise TypeError("MA include_now必须为布尔值")',
            '    if fq_ref_date is not None:',
            '        raise NotImplementedError("MA的历史复权基准日尚无QMT等价快照，不能静默改用当前复权")',
            '    periods = {"daily": "1d", "day": "1d", "minute": "1m", "min": "1m"}',
            '    period = periods.get(unit, unit)',
            '    if period not in ("1d", "1m", "5m", "15m", "30m", "60m", "120m"):',
            '        raise NotImplementedError("MA暂不支持此QMT周期: " + str(unit))',
            '    codes = [security_list] if isinstance(security_list, str) else list(security_list)',
            '    if not codes or any(not isinstance(code, str) or not code for code in codes):',
            '        raise ValueError("MA security_list必须为非空代码或代码列表")',
            '    cutoff = pd.Timestamp(check_date) if check_date is not None else pd.Timestamp(_jq_history_now())',
            '    end_time = cutoff.strftime("%Y%m%d" if period == "1d" and cutoff.time() == time(0, 0) else "%Y%m%d%H%M%S")',
            '    count = int(timeperiod) if include_now else int(timeperiod) + 1',
            '    result = {}',
            '    for code in codes:',
            '        frame = _get_price(stock_code=code, count=count, period=period, fields=["close"], end_time=end_time, skip_paused=False, fq="pre")',
            '        if frame is None or frame.empty or "close" not in frame:',
            '            result[code] = float("nan")',
            '            continue',
            '        stamps = pd.DatetimeIndex(pd.to_datetime(frame.index))',
            '        if period == "1d":',
            '            visible = frame.loc[stamps.date <= cutoff.date()] if include_now else frame.loc[stamps.date < cutoff.date()]',
            '        else:',
            '            visible = frame.loc[stamps <= cutoff] if include_now else frame.loc[stamps < cutoff]',
            '        values = pd.to_numeric(visible["close"], errors="coerce").tail(int(timeperiod))',
            '        if len(values) != int(timeperiod) or values.isna().any() or not np.isfinite(values.values).all():',
            '            result[code] = float("nan")',
            '        else:',
            '            result[code] = float(values.mean())',
            '    return result',
            '',
            'def _jq_EXPMA(security_list, check_date, timeperiod=12, unit="1d", include_now=True, fq_ref_date=None):',
            '    """JoinQuant jqlib EXPMA recurrence; first available close seeds the EMA."""',
            '    if isinstance(timeperiod, bool) or not isinstance(timeperiod, (int, np.integer)) or timeperiod <= 0:',
            '        raise ValueError("EXPMA timeperiod必须是正整数")',
            '    if not isinstance(include_now, bool):',
            '        raise TypeError("EXPMA include_now必须为布尔值")',
            '    if fq_ref_date is not None:',
            '        raise NotImplementedError("EXPMA的历史复权基准日尚无QMT等价快照，不能静默改用当前复权")',
            '    periods = {"daily": "1d", "day": "1d", "minute": "1m", "min": "1m"}',
            '    period = periods.get(unit, unit)',
            '    if period not in ("1d", "1m", "5m", "15m", "30m", "60m", "120m"):',
            '        raise NotImplementedError("EXPMA暂不支持此QMT周期: " + str(unit))',
            '    codes = [security_list] if isinstance(security_list, str) else list(security_list)',
            '    if not codes or any(not isinstance(code, str) or not code for code in codes):',
            '        raise ValueError("EXPMA security_list必须为非空代码或代码列表")',
            '    cutoff = pd.Timestamp(check_date) if check_date is not None else pd.Timestamp(_jq_history_now())',
            '    end_time = cutoff.strftime("%Y%m%d" if period == "1d" and cutoff.time() == time(0, 0) else "%Y%m%d%H%M%S")',
            '    count = max(int(timeperiod) * 30, 100) + (0 if include_now else 1)',
            '    result = {}',
            '    alpha = 2.0 / (int(timeperiod) + 1.0)',
            '    for code in codes:',
            '        frame = _get_price(stock_code=code, count=count, period=period, fields=["close"], end_time=end_time, skip_paused=False, fq="pre")',
            '        if frame is None or frame.empty or "close" not in frame:',
            '            result[code] = float("nan")',
            '            continue',
            '        stamps = pd.DatetimeIndex(pd.to_datetime(frame.index))',
            '        if period == "1d":',
            '            visible = frame.loc[stamps.date <= cutoff.date()] if include_now else frame.loc[stamps.date < cutoff.date()]',
            '        else:',
            '            visible = frame.loc[stamps <= cutoff] if include_now else frame.loc[stamps < cutoff]',
            '        values = pd.to_numeric(visible["close"], errors="coerce")',
            '        if len(values) < int(timeperiod) or values.isna().any() or not np.isfinite(values.values).all():',
            '            result[code] = float("nan")',
            '            continue',
            '        ema = float(values.iloc[0])',
            '        for value in values.iloc[1:]:',
            '            ema = alpha * float(value) + (1.0 - alpha) * ema',
            '        result[code] = ema',
            '    return result',
            '',
            'def _jq_EMA(security_list, check_date, timeperiod=30, unit="1d", include_now=True, fq_ref_date=None):',
            '    """JoinQuant technical_analysis.EMA; formula matches documented EMA recurrence."""',
            '    return _jq_EXPMA(security_list, check_date, timeperiod, unit, include_now, fq_ref_date)',
            '',
            'def _jq_ATR(security_list, check_date, timeperiod=14, unit="1d", include_now=True, fq_ref_date=None):',
            '    """JoinQuant ATR: MTR=max(H-L, abs(prev_close-H), abs(prev_close-L)); ATR=SMA(MTR,N)."""',
            '    if isinstance(timeperiod, bool) or not isinstance(timeperiod, (int, np.integer)) or timeperiod <= 0:',
            '        raise ValueError("ATR timeperiod必须是正整数")',
            '    if not isinstance(include_now, bool):',
            '        raise TypeError("ATR include_now必须为布尔值")',
            '    if fq_ref_date is not None:',
            '        raise NotImplementedError("ATR的历史复权基准日尚无QMT等价快照")',
            '    periods = {"daily": "1d", "day": "1d", "minute": "1m", "min": "1m"}',
            '    period = periods.get(unit, unit)',
            '    if period not in ("1d", "1m", "5m", "15m", "30m", "60m", "120m"):',
            '        raise NotImplementedError("ATR暂不支持此QMT周期: " + str(unit))',
            '    codes = [security_list] if isinstance(security_list, str) else list(security_list)',
            '    if not codes or any(not isinstance(code, str) or not code for code in codes):',
            '        raise ValueError("ATR security_list必须为非空代码或代码列表")',
            '    cutoff = pd.Timestamp(check_date) if check_date is not None else pd.Timestamp(_jq_history_now())',
            '    end_time = cutoff.strftime("%Y%m%d" if period == "1d" and cutoff.time() == time(0, 0) else "%Y%m%d%H%M%S")',
            '    count = int(timeperiod) + 1 + (0 if include_now else 1)',
            '    mtr_result, atr_result = {}, {}',
            '    for code in codes:',
            '        frame = _get_price(stock_code=code, count=count, period=period, fields=["high", "low", "close"], end_time=end_time, skip_paused=False, fq="pre")',
            '        if frame is None or frame.empty or any(field not in frame for field in ("high", "low", "close")):',
            '            mtr_result[code] = atr_result[code] = float("nan")',
            '            continue',
            '        stamps = pd.DatetimeIndex(pd.to_datetime(frame.index))',
            '        if period == "1d":',
            '            visible = frame.loc[stamps.date <= cutoff.date()] if include_now else frame.loc[stamps.date < cutoff.date()]',
            '        else:',
            '            visible = frame.loc[stamps <= cutoff] if include_now else frame.loc[stamps < cutoff]',
            '        high = pd.to_numeric(visible["high"], errors="coerce").values.astype(float)',
            '        low = pd.to_numeric(visible["low"], errors="coerce").values.astype(float)',
            '        close = pd.to_numeric(visible["close"], errors="coerce").values.astype(float)',
            '        if len(close) < int(timeperiod) + 1 or not (np.isfinite(high).all() and np.isfinite(low).all() and np.isfinite(close).all()):',
            '            mtr_result[code] = atr_result[code] = float("nan")',
            '            continue',
            '        true_range = np.maximum(high[1:] - low[1:], np.maximum(np.abs(close[:-1] - high[1:]), np.abs(close[:-1] - low[1:])))',
            '        window = true_range[-int(timeperiod):]',
            '        mtr_result[code] = float(true_range[-1])',
            '        atr_result[code] = float(window.mean())',
            '    return mtr_result, atr_result',
            '',
            'def _jq_MACD(security_list, check_date, SHORT=12, LONG=26, MID=9, unit="1d", include_now=True, fq_ref_date=None):',
            '    """JoinQuant MACD: DIF=EMA(C,SHORT)-EMA(C,LONG); DEA=EMA(DIF,MID); MACD=2*(DIF-DEA)."""',
            '    periods = (SHORT, LONG, MID)',
            '    if any(isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value <= 0 for value in periods):',
            '        raise ValueError("MACD SHORT/LONG/MID必须为正整数")',
            '    if not isinstance(include_now, bool):',
            '        raise TypeError("MACD include_now必须为布尔值")',
            '    if fq_ref_date is not None:',
            '        raise NotImplementedError("MACD的历史复权基准日尚无QMT等价快照")',
            '    units = {"daily": "1d", "day": "1d", "minute": "1m", "min": "1m"}',
            '    period = units.get(unit, unit)',
            '    if period not in ("1d", "1m", "5m", "15m", "30m", "60m", "120m"):',
            '        raise NotImplementedError("MACD暂不支持此QMT周期: " + str(unit))',
            '    codes = [security_list] if isinstance(security_list, str) else list(security_list)',
            '    if not codes or any(not isinstance(code, str) or not code for code in codes):',
            '        raise ValueError("MACD security_list必须为非空代码或代码列表")',
            '    cutoff = pd.Timestamp(check_date) if check_date is not None else pd.Timestamp(_jq_history_now())',
            '    end_time = cutoff.strftime("%Y%m%d" if period == "1d" and cutoff.time() == time(0, 0) else "%Y%m%d%H%M%S")',
            '    count = max(30 * max(int(SHORT), int(LONG), int(MID)), 100) + (0 if include_now else 1)',
            '    dif_result, dea_result, macd_result = {}, {}, {}',
            '    def _ema_path(values, span):',
            '        alpha = 2.0 / (float(span) + 1.0)',
            '        output = np.empty(len(values), dtype=float)',
            '        output[0] = float(values[0])',
            '        for index in range(1, len(values)):',
            '            output[index] = alpha * float(values[index]) + (1.0 - alpha) * output[index - 1]',
            '        return output',
            '    for code in codes:',
            '        frame = _get_price(stock_code=code, count=count, period=period, fields=["close"], end_time=end_time, skip_paused=False, fq="pre")',
            '        if frame is None or frame.empty or "close" not in frame:',
            '            dif_result[code] = dea_result[code] = macd_result[code] = float("nan")',
            '            continue',
            '        stamps = pd.DatetimeIndex(pd.to_datetime(frame.index))',
            '        if period == "1d":',
            '            visible = frame.loc[stamps.date <= cutoff.date()] if include_now else frame.loc[stamps.date < cutoff.date()]',
            '        else:',
            '            visible = frame.loc[stamps <= cutoff] if include_now else frame.loc[stamps < cutoff]',
            '        close = pd.to_numeric(visible["close"], errors="coerce").values.astype(float)',
            '        if len(close) < max(int(SHORT), int(LONG), int(MID)) or not np.isfinite(close).all():',
            '            dif_result[code] = dea_result[code] = macd_result[code] = float("nan")',
            '            continue',
            '        dif_path = _ema_path(close, SHORT) - _ema_path(close, LONG)',
            '        dea_path = _ema_path(dif_path, MID)',
            '        dif_result[code] = float(dif_path[-1])',
            '        dea_result[code] = float(dea_path[-1])',
            '        macd_result[code] = float(2.0 * (dif_path[-1] - dea_path[-1]))',
            '    return dif_result, dea_result, macd_result',
            '',
            'def _jq_send_message(message, *args, **kwargs):',
            '    """Degraded fallback: report locally without pretending a message was sent."""',
            '    print("[聚宽消息未外发]", message)',
            '    return None',
            '',
            'def _jq_record(**values):',
            '    """JoinQuant record adapter: emit key/value diagnostics without changing signals."""',
            '    if values:',
            '        log_info(", ".join("%s=%s" % (key, value) for key, value in values.items()))',
            '    return None',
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
            'def log_info(message, *args):',
            '    """日志输出（回测: print, 实盘: print + 写文件）"""',
            '    if args:',
            '        message = str(message) % args',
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
            'changes': [], 'added_functions': [], 'api_compatibility': [],
            'import_dependencies': [],
            'embedded_csv_resources': [],
            'wizard_sort_rewrites': 0,
            'target_python': '.'.join(map(str, self.target_python)),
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
        if report.get('api_compatibility'):
            print('\n🔎 API兼容性审计（映射不等于等价）:')
            for row in report['api_compatibility']:
                print('  %s:%s %s [%s]' %
                      (row['line'], row['api'], row['status'], row['note']))


# ================================================================
#  便捷函数
# ================================================================

def convert_jq_to_daqmt(jq_code: str, account_id: str = 'xxxxxxxxxxxx',
                        approved_target_imports=None) -> str:
    """快捷转换函数"""
    converter = JQToDaQmtConverter(verbose=False, account_id=account_id,
                                    approved_target_imports=approved_target_imports)
    return converter.convert(jq_code)


if __name__ == '__main__':
    from pathlib import Path
    import sys
    if len(sys.argv) < 2:
        print('用法: python jq_to_daqmt.py <聚宽策略文件> [-o 输出文件] [--report 报告.json] [--strict-compatibility] [--target-import 包名 ...] [--tushare-backend] [--target-python 3.6]')
        sys.exit(1)

    input_path = Path(sys.argv[1])
    output_file = None
    report_file = None
    strict_compatibility = '--strict-compatibility' in sys.argv
    local_validation_only = '--local-validation-only' in sys.argv
    tushare_backend = '--tushare-backend' in sys.argv
    approved_target_imports = []
    for idx, arg in enumerate(sys.argv):
        if arg == '--target-import':
            if idx + 1 >= len(sys.argv):
                print('--target-import需要包名，例如 --target-import sklearn', file=sys.stderr)
                sys.exit(2)
            package = sys.argv[idx + 1].strip()
            if not package or package.startswith('-'):
                print('--target-import需要包名，例如 --target-import sklearn', file=sys.stderr)
                sys.exit(2)
            approved_target_imports.append(package)
    target_python = '3.6'
    if '--target-python' in sys.argv:
        idx = sys.argv.index('--target-python')
        if idx + 1 >= len(sys.argv):
            print('--target-python需要版本号，例如3.8', file=sys.stderr)
            sys.exit(2)
        target_python = sys.argv[idx + 1]
    try:
        target_python = normalize_target_python(target_python)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
    if '-o' in sys.argv:
        idx = sys.argv.index('-o')
        if idx + 1 < len(sys.argv):
            output_file = sys.argv[idx + 1]
    if '--report' in sys.argv:
        idx = sys.argv.index('--report')
        if idx + 1 < len(sys.argv):
            report_file = sys.argv[idx + 1]

    output_path = Path(output_file).resolve() if output_file else None
    report_path = Path(report_file).resolve() if report_file else None
    if output_path and output_path == input_path.resolve():
        print('输出路径不能覆盖源策略', file=sys.stderr)
        sys.exit(2)
    if report_path and report_path in {input_path.resolve(), output_path}:
        print('报告路径不能覆盖源策略或转换结果', file=sys.stderr)
        sys.exit(2)

    raw = input_path.read_bytes()
    jq_code = None
    for encoding in ('utf-8-sig', 'gb18030', 'gbk'):
        try:
            jq_code = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if jq_code is None:
        print('无法识别源文件编码，请使用UTF-8或GBK/GB18030', file=sys.stderr)
        sys.exit(2)

    converter = JQToDaQmtConverter(verbose=True, strict_compatibility=strict_compatibility,
                                    local_validation_only=local_validation_only,
                                    tushare_backend=tushare_backend,
                                    target_python=target_python,
                                    approved_target_imports=approved_target_imports)
    try:
        result = converter.convert(jq_code, output_file=output_file,
                                  source_path=str(input_path))
    except Exception as exc:
        if report_path:
            with open(report_path, 'w', encoding='utf-8') as report_stream:
                json.dump(converter.get_conversion_report(), report_stream,
                          ensure_ascii=False, indent=2)
        print('转换失败: %s' % exc, file=sys.stderr)
        sys.exit(2)
    if report_path:
        with open(report_path, 'w', encoding='utf-8') as report_stream:
            json.dump(converter.get_conversion_report(), report_stream, ensure_ascii=False, indent=2)

    if not output_file:
        print('\n' + '=' * 70)
        print(result)
