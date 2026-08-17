"""离线策略契约检查器。

这个检查器只做语法和静态契约检查，不导入 QMT/PTrade，也不模拟行情，
因此可以在封闭环境之外运行。目标是把平台会在回测时才暴露的明显问题，
提前变成转换后的报告。
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple


@dataclass
class Finding:
    level: str
    line: int
    message: str

    def __str__(self) -> str:
        return "{}:{}:{}: {}".format(self.level, self.line, self.level, self.message)


def _read_source(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _literal(node: Optional[ast.AST]):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Str):  # Python 3.7 compatibility
        return node.s
    return None


def _keyword(call: ast.Call, name: str) -> Optional[ast.AST]:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _list_literals(node: Optional[ast.AST]) -> List[object]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [_literal(item) for item in node.elts]
    value = _literal(node)
    return [value] if value is not None else []


def _find_function(tree: ast.AST, name: str) -> Optional[ast.FunctionDef]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _function_calls(function: ast.FunctionDef) -> Iterable[ast.Call]:
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            yield node


def _check_qmt(tree: ast.AST) -> List[Finding]:
    findings: List[Finding] = []

    # 轮动策略常用这个标志防止同一交易日重复下单；如果只设置 True
    # 而没有在每日收盘流程恢复 False，策略会在第一天买入后永久跳过买入。
    buy_flag_true_lines: List[int] = []
    buy_flag_reset_lines: List[int] = []
    reset_daily_flags = _find_function(tree, "reset_daily_flags")
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not (isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "gvar"
                    and target.attr == "buy_executed_today"):
                continue
            value = _literal(node.value)
            if value is True:
                buy_flag_true_lines.append(node.lineno)
            elif value is False:
                # 只有每日重置函数中的 False 才算重置；文件初始化不算。
                if reset_daily_flags and node in ast.walk(reset_daily_flags):
                    buy_flag_reset_lines.append(node.lineno)
    if buy_flag_true_lines and not buy_flag_reset_lines:
        findings.append(Finding(
            "ERROR", buy_flag_true_lines[0],
            "gvar.buy_executed_today 被设置为 True，但没有每日重置为 False；后续交易日会永久跳过买入",
        ))

    # QMT 内置 Python 文档的 get_market_data_ex 周期/字段契约。
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name == "get_market_data_ex":
            period = _literal(_keyword(node, "period"))
            if period in ("daily", "minute", "day", "min"):
                findings.append(Finding(
                    "ERROR", node.lineno,
                    "QMT get_market_data_ex 不接受 period={!r}，请使用 1d/1m 等周期".format(period),
                ))
            fields = _list_literals(_keyword(node, "fields"))
            if "money" in fields:
                findings.append(Finding(
                    "ERROR", node.lineno,
                    "QMT get_market_data_ex 字段应使用 amount，money 是 PTrade/聚宽字段",
                ))
            if _keyword(node, "security") is not None:
                findings.append(Finding(
                    "ERROR", node.lineno,
                    "QMT get_market_data_ex 的代码参数是 stock_code，不是 security",
                ))

        if name == "_get_price":
            period = _literal(_keyword(node, "period"))
            if period in ("daily", "minute", "day", "min"):
                findings.append(Finding(
                    "WARNING", node.lineno,
                    "兼容层正在替换 QMT 周期别名 {!r}；建议生成器输出 1d/1m".format(period),
                ))

        if name == "passorder":
            # passorder 的第 7 个参数是 volume，不能发送 0。
            volume = node.args[6] if len(node.args) > 6 else _keyword(node, "volume")
            if _literal(volume) == 0:
                findings.append(Finding(
                    "ERROR", node.lineno,
                    "passorder 的 volume 为 0，QMT 会报下单量小于1；下单前按100股取整并跳过0",
                ))
            order_type = node.args[1] if len(node.args) > 1 else None
            if isinstance(order_type, ast.Name) and order_type.id == "ORDER_TYPE_MONEY":
                findings.append(Finding(
                    "WARNING", node.lineno,
                    "QMT 按金额下单可能换算成0股；ETF 建议先按价格计算并使用 ORDER_TYPE_VOLUME",
                ))

        if name == "run_time":
            findings.append(Finding(
                "WARNING", node.lineno,
                "QMT_API文档和本地 qmttools/contextinfo.py 未发现 ContextInfo.run_time；需在目标 QMT 版本实盘确认",
            ))

    handlebar = _find_function(tree, "handlebar")
    if handlebar:
        calls: List[Tuple[str, int]] = []
        for call in _function_calls(handlebar):
            name = _call_name(call)
            if name and name not in ("print", "strptime", "timetag_to_datetime"):
                calls.append((name, call.lineno))
        counts = {}
        for name, line in calls:
            counts.setdefault(name, []).append(line)
        for name, lines in counts.items():
            if len(lines) > 1:
                findings.append(Finding(
                    "ERROR", lines[1],
                    "handlebar 内 {} 被调用{}次；每根K线应只执行一遍调度流水线".format(name, len(lines)),
                ))

    return findings


def _check_ptrade(tree: ast.AST) -> List[Finding]:
    findings: List[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name in ("get_price", "_price"):
            frequency = _literal(_keyword(node, "frequency"))
            if frequency in ("daily", "minute"):
                # PTrade 文档明确支持 daily；这里仅提示兼容性，不报错。
                findings.append(Finding(
                    "INFO", node.lineno,
                    "PTrade 使用 frequency={!r} 合法；不要将该字段规则复制到 QMT".format(frequency),
                ))
    return findings


def check_file(path: str, platform: str = "auto") -> List[Finding]:
    source_path = Path(path)
    try:
        source = _read_source(source_path)
        tree = ast.parse(source, filename=str(source_path))
    except SyntaxError as exc:
        return [Finding("ERROR", exc.lineno or 0, "Python 语法错误: {}".format(exc.msg))]
    except OSError as exc:
        return [Finding("ERROR", 0, "无法读取文件: {}".format(exc))]

    if platform == "auto":
        platform = "ptrade" if "ptrade" in str(source_path).lower() else "qmt"
    if platform == "qmt":
        return _check_qmt(tree)
    if platform == "ptrade":
        return _check_ptrade(tree)
    return [Finding("ERROR", 0, "未知平台: {}".format(platform))]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="检查 QMT/PTrade 策略的离线 API 契约")
    parser.add_argument("path", nargs="+", help="策略文件")
    parser.add_argument("--platform", choices=("auto", "qmt", "ptrade"), default="auto")
    args = parser.parse_args(argv)

    all_findings: List[Finding] = []
    for filename in args.path:
        findings = check_file(filename, args.platform)
        all_findings.extend(findings)
        print("[{}] {}".format(args.platform, filename))
        if findings:
            for finding in findings:
                print("  {}".format(finding))
        else:
            print("  OK: 未发现静态契约问题")

    return 1 if any(finding.level == "ERROR" for finding in all_findings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
