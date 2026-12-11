#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiniQMT / EasyXT 转大QMT命令行入口。"""

import argparse
import json
from pathlib import Path

from converters.easyxt_to_daqmt import EasyXTToDaQmtConverter


def _read_source(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError("无法识别输入文件编码，请保存为UTF-8或GBK")


def main():
    parser = argparse.ArgumentParser(description="MiniQMT/EasyXT策略转大QMT内置Python")
    parser.add_argument("input_file", help="MiniQMT或EasyXT策略文件")
    parser.add_argument("-o", "--output", help="输出文件，默认 *_大QMT.txt")
    parser.add_argument("-a", "--account", default="请填写资金账号", help="大QMT资金账号")
    parser.add_argument("--gb18030", action="store_true", help="输出GB18030并使用对应编码声明；默认GBK")
    parser.add_argument("--report", help="将转换分析和迁移警告保存为JSON")
    args = parser.parse_args()

    input_path = Path(args.input_file)
    output_path = Path(args.output) if args.output else input_path.with_name(
        input_path.stem + "_大QMT.txt")
    if input_path.resolve() == output_path.resolve():
        parser.error("输出文件不能覆盖源策略")
    if args.report and Path(args.report).resolve() in (input_path.resolve(), output_path.resolve()):
        parser.error("报告路径不能覆盖源策略或输出策略")
    converter = EasyXTToDaQmtConverter(account_id=args.account, verbose=True)
    result = converter.convert(_read_source(input_path))
    if args.gb18030:
        result = result.replace('#encoding:gbk', '#encoding:gb18030', 1)
        output_path.write_bytes(result.encode("gb18030"))
    else:
        output_path.write_bytes(result.encode("gbk"))
    print("已保存: %s" % output_path)
    if args.report:
        Path(args.report).write_text(json.dumps(converter.get_conversion_report(),
                                               ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == "__main__":
    main()
