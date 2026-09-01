#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiniQMT / EasyXT 转大QMT命令行入口。"""

import argparse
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
    parser.add_argument("--gb18030", action="store_true", help="输出GB18030（旧版QMT兼容）；默认输出UTF-8")
    args = parser.parse_args()

    input_path = Path(args.input_file)
    output_path = Path(args.output) if args.output else input_path.with_name(
        input_path.stem + "_大QMT.txt")
    converter = EasyXTToDaQmtConverter(account_id=args.account, verbose=True)
    result = converter.convert(_read_source(input_path))
    if args.gb18030:
        output_path.write_bytes(result.encode("gb18030"))
    else:
        output_path.write_text(result, encoding="utf-8")
    print("已保存: %s" % output_path)


if __name__ == "__main__":
    main()
