# 数据字典（M0 基线）

字段命名统一为 `snake_case`。日期时间默认 `Asia/Shanghai`；金额单位默认人民币元，字段名带 `_pct` 的表示百分比数值（0.15 表示 15%）。

## 通用审计字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `created_at` | datetime | 入库时间 |
| `updated_at` | datetime | 最后更新时间 |
| `source` | text | 供应商或 `manual` |
| `source_record_id` | text | 供应商原始主键 |
| `snapshot_id` | text | 所属数据快照 |
| `valid_from` / `valid_to` | date | 生效区间，`valid_to` 为空表示当前有效 |
| `schema_version` | text | 结构版本 |

## instrument 证券主数据

| 字段 | 类型 | 说明 |
|---|---|---|
| `instrument_id` | text | 统一代码，如 `600000.SH` |
| `market` | text | `CN` / `HK` / `US` |
| `asset_type` | text | `stock` / `etf` / `fund` |
| `currency` | text | `CNY` / `USD` / `HKD` |
| `list_date` / `delist_date` | date | 上市与退市日期 |
| `name` | text | 当前名称 |

## market_price 行情

| 字段 | 说明 |
|---|---|
| `instrument_id` / `trade_date` | 联合主键 |
| `open` / `high` / `low` / `close` | 未复权价格 |
| `volume` / `amount` | 成交量（股）、成交额（元） |
| `adj_factor` | 复权因子，仅用于展示序列 |
| `is_st` | 当日是否风险警示，来源 baostock 日线 `isST` |
| `trade_status` | 当日交易状态，`1` 正常、`0` 停牌；停牌日保留记录 |

## fundamental_record 财务（长表）

| 字段 | 说明 |
|---|---|
| `instrument_id` / `report_period` / `metric` | 联合主键 |
| `value` | 指标数值 |
| `unit` | `元` 或 `%` |
| `source` | `akshare.stock_yjbb_em` |

已注册指标：`eps`、`revenue`、`revenue_yoy`、`net_profit`、`net_profit_yoy`、`bps`、`roe`、`ocfps`、`gross_margin`。

公告时间不在本表重复保存，按（`instrument_id`, `report_period`）关联 `disclosure_date`；缺少公告日的记录不得用于时点回测。入库时按报告期剔除新三板与报告期后上市的证券，保证是当期研究池。

## corporate_action 公司行动

| 字段 | 说明 |
|---|---|
| `instrument_id` / `ex_date` | 联合主键，除权除息日 |
| `record_date` / `announce_date` | 股权登记日、预案公告日 |
| `report_period` | 所属报告期 |
| `cash_per_share` | 每股现金分红（税前，已由每 10 股换算） |
| `share_ratio` | 每股送转股数（已由每 10 股换算） |
| `plan_status` | 方案进度，仅入库“实施分配” |

## adjust_factor 复权因子

| 字段 | 说明 |
|---|---|
| `instrument_id` / `action_date` | 联合主键，除权除息日 |
| `fore_factor` / `back_factor` / `adjust_factor` | baostock 原始前复权、后复权与复权因子 |
| `source` | `baostock.query_adjust_factor` |

复权因子只保存原始值，复权价由分析层按口径计算，入库阶段不做换算。

## benchmark_daily 外部指数基准

| 字段 | 说明 |
|---|---|
| `benchmark_code` / `trade_date` | 联合主键，指数代码（如 `sh.000300`）与交易日 |
| `close` | 指数收盘点位 |
| `source` | `baostock.query_history_k_data_plus` |

回测按策略交易日取“最近一个可用收盘价”，缺失日沿用前值；本地无数据时回退为策略股票池等权，报告标注实际基准。

## fund_holding_record 基金持仓

| 字段 | 说明 |
|---|---|
| `fund_id` / `report_period` | 基金与报告期 |
| `instrument_id` / `weight` | 底层标的与占净值比例 |
| `announcement_datetime` | 披露公告日；免费源缺失时为空 |
| `available_datetime` | 推断可用日：季报 +15 工作日、年报 +90 天 |
| `availability_source` | `disclosure` / `inferred` |
| `coverage_ratio` | 持仓覆盖率 |

## track_membership 赛道归属

| 字段 | 说明 |
|---|---|
| `track_id` / `instrument_id` | 赛道与标的 |
| `tier` | `core` / `sub_core` / `indirect` |
| `business_exposure` | 赛道业务收入占比 0—1 |
| `confidence` | 证据置信度 0—1 |
| `evidence` | 证据摘要与来源链接 |
| `valid_from` / `valid_to` | 生效区间 |

## track_membership 赛道归属

| 字段 | 说明 |
|---|---|
| `instrument_id` / `track_id` | 联合主键 |
| `tier` | `core` / `sub_core` / `indirect` |
| `business_exposure` | 赛道业务收入占比 0—1；分段未披露时为人工估计 |
| `confidence` | 证据置信度 0—1 |
| `source` | `auto_zygc`（主营构成自动匹配）/ `manual_review`（人工改判） |
| `evidence` / `evidence_date` | 命中分段与报告期，供复核 |
| `valid_from` / `valid_to` | 生效区间 |

纯度 = `business_exposure × confidence × 层级系数`（核心 1.0 / 次核心 0.6 / 间接 0.3）。

## 组合与账本

| 实体 | 关键字段 |
|---|---|
| `target_portfolio` | `run_id`、`instrument_id`、`weight`、`track_id` |
| `order` | `order_id`、`instrument_id`、`side`、`quantity`、`status`、`reason` |
| `fill` | `fill_id`、`order_id`、`trade_date`、`price`、`quantity`、`fee` |
| `position` | `run_id`、`instrument_id`、`quantity`、`cost_basis` |
| `cash_ledger` | `run_id`、`trade_date`、`amount`、`event_type` |

## research_run 运行

| 字段 | 说明 |
|---|---|
| `run_id` | 唯一运行标识 |
| `strategy_id` / `strategy_version` | 方案与版本 |
| `config_snapshot_path` | 配置快照路径 |
| `data_snapshot_id` | 数据快照 |
| `algorithm_version` | 算法版本 |
| `status` | `draft` / `validating` / `queued` / `running` / `completed` / `partial` / `failed` / `cancelled` |
