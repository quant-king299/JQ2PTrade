# JQ2PTrade - 聚宽策略转 PTrade 代码转换器

将聚宽（JoinQuant）策略代码自动转换为 PTrade 平台格式，帮助快速迁移策略。内置 **MiniPTrade** 本地回测引擎，无需上传云端即可在本地验证策略。

## 快速开始

```bash
pip install -r requirements.txt

# 转换单个文件
python cli.py your_strategy.py

# 指定输出文件
python cli.py your_strategy.py -o output.py

# GUI 模式
python run_converter_gui.py
```

## 转换后离线检查

QMT 和 PTrade 的行情接口契约不同，转换后可先运行静态检查，不需要安装或连接任一平台：

```bash
python utils/strategy_contract_checker.py "大QMT代码/五福策略.txt" --platform qmt
python utils/strategy_contract_checker.py "ptrade代码/五福策略.txt" --platform ptrade
```

检查器只验证 Python 语法、QMT/PTrade 参数、`handlebar` 重复调用和明显的 0 股委托；它不替代目标平台的真实回测。

## 项目结构

```
JQ2PTrade/
├── cli.py                  # 命令行入口
├── run_converter_gui.py    # GUI 入口
├── run_converter.bat       # Windows 一键启动
├── api_mapping.json        # API 映射规则
├── converters/             # 核心转换逻辑
│   ├── jq_to_ptrade_unified_v3.py   # 聚宽 → PTrade 转换器
│   ├── jq_to_easyxt.py              # 聚宽 → EasyXT 转换器
│   └── ptrade_strategy_unified.py   # PTrade 策略模板
├── utils/                  # 工具模块
│   ├── code_parser.py      # 代码解析
│   └── code_generator.py   # 代码生成
├── samples/                # 聚宽示例策略
├── ptrade_local/           # MiniPTrade 本地回测引擎
│   ├── engine/             # 核心引擎代码
│   │   ├── __init__.py     # 公开接口
│   │   ├── data_loader.py  # DuckDB 数据加载
│   │   ├── context.py      # Position/Portfolio/Context
│   │   ├── api.py          # PTrade API 兼容层
│   │   ├── backtester.py   # 回测主循环
│   │   └── report.py       # 绩效报告
│   ├── strategies/         # 示例策略
│   └── run_backtest.py     # 回测 CLI 入口
└── ptrade代码/             # 转换后的 PTrade 策略示例
    ├── MACD.txt
    ├── rsi.txt
    └── ETF均线_241217.txt
```

## 支持的转换

| 源平台 | 目标平台 | 状态 |
|--------|----------|------|
| 聚宽 JoinQuant | PTrade | ✅ |
| 聚宽 JoinQuant | EasyXT (miniQMT) | ✅ |
| 聚宽 JoinQuant | 大QMT（内置Python） | ✅ |
| MiniQMT / EasyXT | 大QMT（内置Python） | ✅（事件式兼容转换） |

## MiniQMT / EasyXT 转大QMT

该转换器用于把本地独立进程策略迁移到大QMT内置Python。它会生成标准
`init(ContextInfo)` / `handlebar(ContextInfo)` 入口，并注入 EasyXT、`xtdata`、
`XtQuantTrader` 常用接口的兼容层。

```bash
python easyxt_to_daqmt_cli.py my_easyxt_strategy.py

# 指定账号与输出文件
python easyxt_to_daqmt_cli.py my_strategy.py \
  -a 你的资金账号 -o my_strategy_大QMT.txt
```

自动支持：

- 已经采用 `init/handlebar` 的 EasyXT 或 MiniQMT 策略；
- `initialize + run_strategy/on_data/on_bar` 等函数式独立策略；
- 继承 EasyXT `BaseStrategy` 并实现 `initialize/on_data` 的类式策略；
- EasyXT 行情、板块、交易日、财务、账户、持仓、委托、成交和交易接口；
- `xtdata` 常用行情接口与事件式订阅适配，`XtQuantTrader` 常用下单、查询接口；
- 将订阅回调调度到大QMT `handlebar`，移除独立脚本的 `run_forever` 主循环；
- 常见无参数 `datetime.now/today`（含导入别名）绑定到回测K线时间，历史行情结束时间不超过当前K线。

v1.1 加强了 AST 调用改写、导入别名、输出编码一致性、报价类型验证及撤订阅行为。
默认输出实际 GBK 文件；`--gb18030` 显式切换编码。使用 `--report report.json`
保存分析报告。输入输出不能是同一文件。

能力边界：撤单和异步交易回报需要迁移到大QMT原生接口；订阅回调是 handlebar
事件适配，不是逐笔行情订阅的等价实现。委托返回值不代表成交或柜台订单号。
这里只支持显式映射的报价类型，未知类型报错。`market` 兼容映射为对手价，
并不等于交易所市价单。时区参数、其他时间函数、第三方数据源及日内信号时点
仍需人工审计，不能据此保证策略完全没有未来数据。

转换后仍需人工核对线程、异步任务、永久循环、第三方数据源和自定义本地模块。
数据下载调用会变为空操作，历史行情和财务数据需要提前在QMT数据管理中下载。

## 使用说明

### 1. 准备聚宽策略代码

从聚宽平台导出你的策略 `.py` 文件，或参考 `samples/` 目录下的示例。

### 2. 运行转换

```bash
python cli.py samples/jq_sample_strategy.py -o my_ptrade_strategy.py
```

### 3. 在 PTrade 中使用

将生成的 `.py` 文件内容复制到 PTrade 策略编辑器中运行。

## MiniPTrade 本地回测

转换后的 PTrade 策略可以用 MiniPTrade 在本地直接回测验证，零三方回测框架依赖，直接从 DuckDB 加载数据。

```bash
cd ptrade_local

# 回测指定策略
python run_backtest.py strategies/ma_cross_demo.py

# 指定参数
python run_backtest.py strategies/ma_cross_demo.py --start 2024-01-01 --end 2024-06-30 --capital 200000

# 指定 DuckDB 路径
python run_backtest.py strategies/my_strategy.py --duckdb-path D:/StockData/stock_data.ddb
```

### 支持的 PTrade API

| 类别 | API |
|------|-----|
| 数据 | `get_history`, `get_price`, `get_fundamentals`, `get_Ashares`, `get_stock_status` |
| 交易 | `order`, `order_target`, `order_value`, `order_target_value` |
| 持仓 | `get_position`, `get_positions`, `set_yesterday_position` |
| 配置 | `set_benchmark`, `set_slippage`, `set_commission`, `set_universe` |
| 工具 | `log.info/warning/error`, `g` 全局对象 |

### 依赖

仅需 `duckdb`、`pandas`、`numpy`（项目已有，无需额外安装）。

## 许可证

MIT License
