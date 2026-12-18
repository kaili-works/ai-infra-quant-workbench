# AI INFRA 量化工作台 · AI INFRA QUANT WORKBENCH

> 聚焦 AI 基础设施关键硬件环节，把产业判断变成可执行、可复核的规则。

AI INFRA 量化工作台是一个本地运行的 A 股科技基础设施投研与组合回测工具。它把研究范围限定在 AI 基础设施建设的关键硬件环节（半导体与芯片、光模块与光通信、IDC 与算力运营、电源与液冷配套），按盈利质量、成长能力、估值安全边际、长期风险抗性给个股打分，并结合赛道权重、赛道纯度生成目标仓位，支持 ETF/基金补位（含海外）、历史回测、定期追踪、持仓复盘与研究质量检查等。

项目采用 Python + Streamlit + SQLite，数据、计算过程与运行结果都保存在本机。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> [!WARNING]
> **免责声明**：本项目是一个 **VibeCoding** 项目，主要由 AI 辅助完成；开发者本人并不具备丰富的投资经验或代码经验。项目中的策略、指标、回测结果与输出内容仅供学习与研究参考，可能存在错误、遗漏或偏差，不构成任何投资建议或收益承诺。使用前请自行判断是否适合你的情况以及如何使用，并自行承担由此产生的风险与后果。

## 界面预览

> 截图来自本地数据与展示模式（`?present=1`），已隐藏侧栏与工具栏；不代表任何真实持仓或收益承诺。

| 景气度看板 | 选股与回测 |
|---|---|
| ![景气度看板](docs/images/prosperity.png) | ![选股与回测](docs/images/workbench.png) |
| 四赛道的财务、估值、动量与拥挤度 | 四维选股设置、权重编辑与回测入口 |

| 混合组合 | 研究质量 |
|---|---|
| ![混合组合](docs/images/hybrid.png) | ![研究质量](docs/images/quality.png) |
| 股票 + 海外基金/ETF + 现金的权重建议 | 因子诊断与研究质量检查 |

## 这是什么

**这是一个单一产业链的主题投资工作台，不是价值投资，也不是多行业配置工具。**

- 方法论：人工设定 AI 基础设施四条赛道与分层权重（自上而下）→ 赛道内按四维评分与纯度做横截面排名（选谁、分多少）→ 季度调仓。
- 它回答：在“已经决定投资 AI 基础设施”的前提下，选谁、分多少、怎么执行、怎么复核。
- 它不回答：AI 基础设施值不值得投；任何企业的内在价值；跨行业资产配置。
- 与价值投资的区别：没有绝对估值（DCF/EPV）与安全边际；估值维度是 TTM 盈利收益率的横截面分位；换手率按单边口径统计，具体数值取决于本地数据与运行参数。

## 功能概览

- **赛道景气度**：按赛道聚合财务、估值分位、动量、成交额占比与拥挤度，支持多期趋势与人工观察记录。
- **四维选股**：盈利质量、成长能力、估值安全边际、长期风险抗性四个维度横截面评分，支持赛道权重编辑、版本保存与候选池归档。
- **历史回测**：季度调仓回测、净值/回撤/交易/拒绝/期末持仓、ETF 对照与滚动起点。
- **混合组合**：股票袖套 + 场内跨境 ETF/海外基金袖套 + 现金，输出穿透暴露、权重建议与方案回测。
- **定期追踪**：建立跟踪基线（虚拟 / 真实持仓双模式），自动补齐行情，输出调仓专项、日报与周报。
- **持仓复盘**：导入真实或虚拟持仓，查看估值、赛道暴露、告警与理想模型差异。
- **研究质量**：因子诊断、样本外与敏感性、压力测试、基金映射、全球映射、基金质量与归因、风险监控、估值风险与风险叠加。
- **本地归档**：每次运行有唯一 `run_id`，支持历史筛选、重跑、对比以及 Markdown / Excel / PNG 导出。
- **展示模式**：页面地址加 `?present=1`（或首页按钮）隐藏侧栏与工具栏、放大字号，便于截图与投屏。

## 核心方法与口径

- **赛道与纯度**：默认四条赛道的层级、默认权重、覆盖业务与主要边界见下表；赛道按核心 60% / 次核心 25% / 间接 15% 分层配置，默认单赛道 30%、单票 15%、最多 18 只；纯度 = 业务暴露 × 证据置信度 × 层级系数（1.0 / 0.6 / 0.3），赛道内权重正比于 `评分^α × 纯度^β`（默认 α=β=1）。

| 赛道 | 层级 / 默认权重 | 覆盖业务 | 主要边界 |
|---|---|---|---|
| 半导体与芯片 | 核心 / 30% | 设备与零部件、半导体材料、芯片设计、晶圆制造/代工、封装测试、接口/存储/交换芯片、IP/EDA | 严格 AI/算力口径；功率半导体、分立器件、LED/显示、光伏、PCB、消费电子等不计入 |
| 光模块与光通信 | 核心 / 30% | 光模块、光芯片与光器件、光纤光缆、光连接/光互联、光通信传输与接入设备 | 排除激光加工、光伏、LED/照明、显示、电缆电线、有线电视等非通信光互联业务 |
| IDC 与算力运营 | 次核心 / 25% | 数据中心/IDC 运营与托管、服务器/算力硬件、云计算/云服务、智算中心与算力服务、机房基础设施 | 不纳入纯 SaaS/AI 应用、泛 IT 服务及未拆分的服务器贸易业务 |
| 电源与液冷配套 | 间接配套 / 15% | 数据中心/通信/服务器电源、UPS 与电源模块、液冷/冷板/CDU、精密空调/机房温控、散热与导热材料器件 | 以数据中心/算力场景为主；排除家电、汽车、锂电、照明等消费或新能源场景 |

> 赛道归属按公司定期报告披露的主营业务构成逐条判定；具体成员、收入暴露、证据与置信度见 `configs/tracks_membership.csv` 与 `configs/membership_overrides.csv`，关键词规则见 `configs/track_keywords.yaml`。

- **四维评分**：盈利质量（ROE、毛利率、现金含量）、成长能力（营收/净利同比）、估值安全边际（TTM 盈利收益率，缺失历史时回退最新报告期 EPS）、长期风险抗性（基于复权收盘价的 252 日年化波动率、252 日最大回撤，以及近 8 季 ROE 同比波动）。横截面 MAD 去极值后按分位打分，缺失维度按可用权重归一化，并在选股结果页提示覆盖比例；配置风险权重大于 0 时要求风险维度可计算。默认维度权重为前三项各 28.33%、长期风险抗性 15%。

- **景气度看板**：赛道层中位数聚合财务、估值分位（历史序列剔除当前点）、20/60 日动量、20 日成交额占比与拥挤度，只做描述性展示，不改写默认评分与权重。
- **历史回测**：信号日收盘生成目标、下一交易日开盘成交；100 股整手、先卖后买、开盘涨跌停（含一字板）与停牌不成交、权重偏离小于 1% 不交易；默认佣金 0.03%（最低 5 元）、卖出印花税按历史区间（2023-08-28 前 0.1%，之后 0.05%）、滑点 0.2%；换手按单边口径展示，夏普按 2% 无风险利率计算。绩效指标口径与已知偏差见完整文档。
- **混合组合**：股票袖套 + 海外 ETF/基金袖套 + 现金；海外基金按“全球吸引力 × 置信度 + 可交易质量”乘折溢价系数评分，袖套建议用风险预算（波动率倒数）。
- **定期追踪与研究质量**：追踪按不交易带（默认 2%）输出基线与本期目标的差异、单边换手和调仓草案，不自动下单；估值风险、压力测试等研究质量模块只做诊断，不进入默认评分。

### 历史回测示例（仅供参考）

以下为特定数据时点与配置下的历史回测示例：A 股日线与历史 ST 来自 baostock，财务指标与分红送转来自 AkShare，公告日来自巨潮披露接口；使用初始本金 100 万元、当前 277 只赛道归属名单、方案 `v0.3.0`、默认 15% 风险权重、季度调仓、开盘涨跌停不成交、1% 不交易带与 2% 无风险利率回测，纯 A 股口径的实际回测交易日为 2021-01-04 至 2026-12-11（行情截至 2026-12-11）。混合组合采用“股票袖套 30% + 海外基金袖套 60% + 现金 10%”的固定目标权重，海外袖套为 3 只场内跨境 ETF，同样使用初始本金 100 万元；受海外基金历史行情覆盖限制，实际回测交易日为 2024-01-02 至 2026-12-11，且未计跨境 ETF 溢价、额度与申赎费。

| 组合口径 | 初始本金 | 年化收益 | 最大回撤 | 年化单边换手 |
|---|---:|---:|---:|---:|
| 不开板块权限选股版（`fundized_tracks`） | 100 万 | 13.37% | −48.70% | 1.21 |
| 权限全开版（`default`） | 100 万 | 20.54% | −53.62% | 1.52 |
| 混合组合·不开板块权限选股版 | 100 万 | 25.33% | −17.12% | 0.26 |
| 混合组合·权限全开版 | 100 万 | 28.44% | −21.64% | 0.24 |

以上数据仅供参考，不代表未来收益，也不构成投资建议；不同用户同步时点、数据完整性、导入名单与本地实现不同，结果可能不同，**请以用户本地实测数据为准**。详见 [数据源实测结论](docs/spike_data_feasibility.md)。

完整公式、参数和边界条件见 [方法与口径说明](docs/07_方法与口径说明.md)。

## 快速开始

### 环境要求

- Python 3.10+
- 复现安装：`pip install -r requirements.lock`，再执行 `pip install --no-deps -e .`
- 开发安装：`pip install -e ".[dev,ui,data]"`（UI 与数据适配器也可分别使用 `[ui]`、`[data]`）

### 不联网验证

```powershell
pip install -e ".[dev]"
python -m pytest
```

测试使用 `tests/fixtures/` 下的合成数据，不需要本地数据库。

### 跑起本地工作台

本仓库不分发真实行情/财务数据库，数据需要从数据源在本地同步。最小数据路径与各页面所需数据见 [docs/06_最小示例数据.md](docs/06_最小示例数据.md)，简要步骤如下：

```powershell
# 1. 同步证券主数据与公告日
python -m quant_workbench.cli data-sync --period 2025三季 --period 2025年报

# 2. 同步少量行情、财务与分红送转（以下 4 只为快速冒烟，完整 18 只跨赛道样例见 docs/06）
python -m quant_workbench.cli price-sync --start 2025-01-01 --symbols 002371.SZ,688012.SH,300308.SZ,688041.SH --max-symbols 4
python -m quant_workbench.cli fundamental-sync --period 2024三季 --period 2024年报 --period 2025三季
python -m quant_workbench.cli dividend-sync --period 2024年报

# 3. 导入赛道归属（仓库自带示例映射）
python -m quant_workbench.cli membership-import --csv configs/tracks_membership.csv

# 4. 跑一次选股
python -m quant_workbench.cli select --as-of 2025-12-01 --config configs/fundized_tracks.yaml

# 5. 启动工作台（默认 8502，仅本机；可选 -Port 8503 -NoBrowser）
powershell -ExecutionPolicy Bypass -File scripts/start.ps1
# Windows 也可直接双击仓库根目录的 start_workbench.bat
```

上述同步命令会直接写入 `data/quant_workbench.db`（可用 `--db` 改路径），不需要额外的导入或加载步骤；工作台默认读取同一个数据库，也可以在侧栏「数据源」里修改路径。

打开 `http://127.0.0.1:8502`，即可在深蓝终端风格的工作台中查看结果。Windows 下双击 `start_workbench.bat` 即可启动（无需手动输入命令；出错时会暂停显示错误）。直接运行 `streamlit run ui/app.py` 也可以，此时请先设置 `$env:PYTHONPATH="src"`；macOS / Linux 可使用 `export PYTHONPATH=src && streamlit run ui/app.py`（`scripts/start.ps1` 与 `start_workbench.bat` 仅适用于 Windows）。

### 完整数据初始化

以下流程用于从空数据库构建可跑完整选股、历史回测与研究质量的本地数据。需要本机能联网访问 AkShare / baostock / 东财 / 巨潮等数据源；全量行情和财务同步可能耗时数小时，并可能遇到数据源限流，`backfill` 支持断点续跑。把仓库克隆到本地后，可将本节直接交给有终端权限的 AI 助手按顺序执行。

1. **安装依赖并设置环境**：

```powershell
pip install -r requirements.lock
pip install --no-deps -e .
$env:PYTHONPATH="src"   # Linux/macOS 使用 export PYTHONPATH=src
```

2. **同步主数据、公告日、财务与分红**。仓库当前财务覆盖 23 个报告期（2021一季—2026三季）；如需更早的 TTM/ROE 历史，可向前补 2020 年报及更早报告期：

```powershell
$periods = @(
  "2021一季","2021半年","2021三季","2021年报",
  "2022一季","2022半年","2022三季","2022年报",
  "2023一季","2023半年","2023三季","2023年报",
  "2024一季","2024半年","2024三季","2024年报",
  "2025一季","2025半年","2025三季","2025年报",
  "2026一季","2026半年","2026三季"
)
foreach ($p in $periods) {
  python -m quant_workbench.cli data-sync --period $p
  python -m quant_workbench.cli fundamental-sync --period $p
  python -m quant_workbench.cli dividend-sync --period $p
}
```

3. **回补日线行情、历史 ST 与复权因子，并同步沪深300基准**。`backfill` 默认回补 `prices,adjust`，支持断点续跑；baostock 同时只运行一个任务，不要并行启动多个回补：

```powershell
python -m quant_workbench.cli backfill --start 2021-01-01
python -m quant_workbench.cli benchmark-sync --code sh.000300 --start 2021-01-01
```

4. **导入当前赛道归属并重建时点归属**：

```powershell
python -m quant_workbench.cli membership-import --csv configs/tracks_membership.csv
python -m quant_workbench.cli membership-history --start 2021-01-01
```

> `membership-history` 会先通过 AkShare 同步当前名单（277 只）的历史主营构成，再生成 `track_membership_history`。若中断可重跑；抓取完成后可用 `--skip-sync` 只做重建。**不要省略这一步**：未重建时点归属时，选股/回测会回退到当前名单回溯历史，存在前视偏差。

5. **校验并启动**：

```powershell
python -m quant_workbench.cli data-check
python -m quant_workbench.cli config-check --config configs/fundized_tracks.yaml
powershell -ExecutionPolicy Bypass -File scripts/start.ps1
```

6. **可选数据**：混合组合、基金映射、ETF 质量、全球映射与风险监控还需要基金持仓/净值、ETF 行情、QDII 持仓与公告快讯等数据，对应命令见下方“常用 CLI”；这些不影响 A 股选股与历史回测主流程。初始化完成后建议执行 `python scripts/db_backup.py` 备份数据库与运行产物。

**日常更新**：新增报告期时，用新的 `--period` 重复执行 `data-sync`、`fundamental-sync`、`dividend-sync`；行情与复权因子执行 `backfill --start <起始日>` 断点续跑；若赛道规则或名单有调整，先更新配置/CSV，再执行 `membership-import` 与 `membership-history` 重建归属，然后重跑选股、回测及依赖名单的研究质量结果。

## 工作台

| 页面 | 作用 |
|---|---|
| 首页 | 工作台入口、方法说明、数据准备与常见问题 |
| 景气度看板 | 看 4 条赛道的财务、估值、动量，监测赛道热度并记录人工观察 |
| 选股与回测 | “运行选股”生成候选池与目标权重；“历史回测”查看净值、回撤、交易与 ETF 对照 |
| 混合组合 | 买不到的海外敞口用 ETF 和现金补，并给出仓位权重建议与回测 |
| 定期追踪 | 对已建好组合做追踪：自动补齐行情、生成简报并输出调仓方案 |
| 持仓复盘 | 支持虚拟和真实持仓双模式，查看持仓与理想模型的差异 |
| 研究质量 | 从因子有效性、策略稳定性、风险抗性等维度检查组合 |
| 运行历史 | 筛选、打开、重跑、克隆配置、比较运行与导出 |

页面与 CLI 共用应用服务，同一 `run_id` 的数值一致；导出只读取已保存产物。真实持仓与策略模拟组合分开估值，只在差异视图中对照。页面默认采用左右两栏与“图先表后”的布局，窄屏（<900px）仍按单列折行。

页面默认选中 `configs/fundized_tracks.yaml`（假设未开通任何板块权限，创业板/科创板个股换赛道 ETF），方案下拉会标注各方案的权限口径；CLI 的 `--config` 默认值仍是 `configs/default.yaml`。

## 常用 CLI

<details>
<summary>展开完整命令参考</summary>

```powershell
# 校验策略配置并打印赛道基线权重
python -m quant_workbench.cli config-check --config configs/default.yaml

# 同步证券主数据与公告日，并生成不可变快照
python -m quant_workbench.cli data-sync --period 2024三季

# 检查本地数据质量 / 查看快照
python -m quant_workbench.cli data-check
python -m quant_workbench.cli snapshot-list

# 同步日线行情与历史 ST 状态（默认最多 50 只，避免误拉全市场）
python -m quant_workbench.cli price-sync --start 2024-01-01 --max-symbols 50

# 同步财务指标并关联公告日
python -m quant_workbench.cli fundamental-sync --period 2024三季

# 同步分红送转与复权因子
python -m quant_workbench.cli dividend-sync --period 2024年报
python -m quant_workbench.cli adjust-sync --start 2024-01-01 --max-symbols 50

# 全量/增量回补（断点续跑）
python -m quant_workbench.cli backfill --start 2021-01-01

# 同步外部指数基准（默认沪深300）
python -m quant_workbench.cli benchmark-sync --code sh.000300 --start 2021-01-01

# 导入赛道归属（模板见 configs/tracks_membership.template.csv）
python -m quant_workbench.cli membership-import --csv configs/tracks_membership.csv

# 按主营构成生成赛道归属候选（关键词 + 人工覆盖）
python -m quant_workbench.cli membership-candidates --symbols configs/membership_seeds.csv
# 或用申万行业前缀扩展种子
python -m quant_workbench.cli membership-candidates --industries C39,C35,C40,C38,I65,I64 --out configs/tracks_membership.csv

# 按历史主营构成重建时点赛道归属（默认同步当前名单全部标的；已同步过可加 --skip-sync）
python -m quant_workbench.cli membership-history --start 2021-01-01

# 运行历史回测（季度调仓，默认相对沪深300）
python -m quant_workbench.cli backtest --start 2021-01-01 --benchmark sh.000300

# 赛道权重对照（configs/sensitivity/ 下 5 组变体，仅改分层权重，不走默认方案）
python -m quant_workbench.cli backtest --config configs/sensitivity/sens_70_20_10.yaml --start 2021-01-01 --benchmark sh.000300

# ETF 对照与滚动起点：同步累计净值并查看对比
python -m quant_workbench.cli etf-benchmark-sync --start 2021-01-01
python -m quant_workbench.cli benchmark-review --backtest-run <run_id>

# 研究质量：因子诊断、样本外、压力测试、风险因子与估值风险
python -m quant_workbench.cli diagnose --start 2021-01-01
python -m quant_workbench.cli risk-diagnose --start 2021-01-01
python -m quant_workbench.cli valuation-risk --selection-run <run_id>
python -m quant_workbench.cli overlay-whatif --start 2021-01-01
python -m quant_workbench.cli downside-validate --start 2021-01-01
python -m quant_workbench.cli validate --start 2021-01-01
python -m quant_workbench.cli stress --backtest-run <run_id> --selection-run <run_id>

# 持仓复盘：追加事件、导入（默认预览）、估值/暴露/模型差异归档
python -m quant_workbench.cli holding-add --instrument 600000.SH --type init --date 2026-01-05 --quantity 1000 --price 10
python -m quant_workbench.cli holding-import --file holdings.csv
python -m quant_workbench.cli holding-import --file holdings.csv --apply
python -m quant_workbench.cli holding-review --as-of 2026-12-01

# 赛道景气度：财务聚合、估值分位、动量、成交额占比、拥挤度与人工观察
python -m quant_workbench.cli prosperity --as-of 2026-12-01
python -m quant_workbench.cli prosperity-note --track optical_module --item 产品价格 --value 125.5 --unit 元 --source 行业调研

# 执行版组合：按执行本金整手化（不足 1 手按赛道改配 ETF，无映射转现金）
python -m quant_workbench.cli execution-portfolio --source-run <hybrid_run_id> --notional 100000

# 定期追踪：跟踪基线 vs 本期目标（只从混合组合取目标），首次为建仓，之后为调仓
python -m quant_workbench.cli tracking --as-of 2026-12-09 --profile default --report-type rebalance

# 计划状态与手动补跑（数据未更新会拒绝生成新报告）
python -m quant_workbench.cli schedule-status --as-of 2026-12-09
python -m quant_workbench.cli schedule-run --plan daily --if-due

# 安装/移除 Windows 任务计划（仅本地）
powershell -ExecutionPolicy Bypass -File scripts/install_scheduled_tasks.ps1
powershell -ExecutionPolicy Bypass -File scripts/install_scheduled_tasks.ps1 -Remove

# 基金映射（A 股一期）：同步科技基金持仓并生成覆盖率报告
python -m quant_workbench.cli fund-sync --max-funds 20 --years 2025,2026
python -m quant_workbench.cli fund-map --as-of 2026-12-09

# 海外基金与全球映射
python -m quant_workbench.cli global-sync --max-funds 10 --years 2025,2026

# 风险监控：公告/快讯（日批）、人工评分卡、复核与归档
python -m quant_workbench.cli risk-sync --as-of 2026-12-09
python -m quant_workbench.cli risk-note --theme 地缘政治 --score 65 --source 政策文件 --evidence https://example.com/policy
python -m quant_workbench.cli risk-report --as-of 2026-12-09 --days 7
python -m quant_workbench.cli risk-ack --event-id <event_id>

# 存储维护（默认 dry-run；--no-raw 可只清缓存）
python -m quant_workbench.cli prune --caches --no-raw --apply
python -m quant_workbench.cli prune --raw-keep 1 --snapshot-keep 2 --apply

# 备份数据库与运行产物（默认 backups/，保留 5 份；不含 data/raw）
python scripts/db_backup.py

# 恢复（先停服务；--force 覆盖，--restore-artifacts 同时恢复 output/snapshots）
python scripts/db_restore.py --backup backups/quant_workbench_YYYYMMDD_HHMMSS --force

# 生成某一日的候选池与目标权重
python -m quant_workbench.cli select --as-of 2026-12-01

# 测试
python -m pytest

# 性能基准（6 个核心场景，输出耗时与峰值内存）
powershell -ExecutionPolicy Bypass -File scripts/benchmark.ps1

# 代码检查（需安装 ruff）
ruff check src tests
```

</details>

未安装包时可用 `$env:PYTHONPATH="src"` 直接运行。

## 目录结构

```text
requirements.lock  锁定的依赖版本（发布复现）
configs/           策略配置与 schema；versions/ 保存页面生成的方案版本，sensitivity/ 保存权重对照变体
docs/              需求、计划、ADR、数据字典、追踪表、spike 结论与最小示例数据说明
scripts/           验证脚本、备份恢复脚本与 Windows 任务计划安装脚本
ui/                Streamlit 入口、工作区页面与主题样式
src/quant_workbench/
  application/     运行编排、选股、回测、追踪、报告与导出
  domain/          领域核心：策略配置、赛道权重、回测账本、持仓执行
  infrastructure/  配置加载等基础设施
  cli.py           命令行入口
tests/             单元、回归与金样本
```

## 边界与风险提示

- 本项目为 **VibeCoding** 项目，开发者不具备丰富的投资或代码经验，代码、计算口径与结论仅供参考，请自行判断使用方式并独立决策；
- 本项目**仅用于研究与教育**，不构成任何投资建议或收益承诺；
- 不接券商接口，不自动下单；
- 个人持仓与本地数据只保存在本机 SQLite，不上传；
- 默认仅监听 `127.0.0.1` 且无鉴权；局域网演示可使用 `scripts/start.ps1 -Lan`，公网部署需自行增加反向代理、HTTPS 与鉴权；本项目不内置多用户、容器化或云平台部署配置；
- 不提供绝对估值与内在价值判断，估值分位只做横截面比较；
- 不为“是否投资某条产业链”提供结论，赛道与权重由人工设定并版本化；
- 回测为单一周期样本内结果，收益主要来自赛道 beta，不能作为未来收益预期；选股层是否具有长期稳定增量需用本地完整数据独立验证；敏感性、样本外等研究质量结果同样依赖本地数据，不应视为“优化”结论；
- 赛道归属按当前可获得的披露建立，历史上退出/退市或披露不足的公司可能缺失，存在幸存者偏差，可能高估历史收益；
- 小资金 ETF 结论仅覆盖 2021—2026，未做样本外与跨行业验证；
- 仓库不附带任何数据库、快照或原始行情/财务/持仓数据；使用前需由使用者自行通过公开第三方接口将数据同步到本地（如 AkShare、baostock、东财、巨潮、Sina 等）。第三方数据可能存在延迟、缺失、修订、字段口径变化或错误，且不同同步时点得到的数据也可能不同；作者不保证数据的准确性、完整性与时效性，请自行核对原始来源并遵守对应数据源条款，本项目的回测、指标和结论均依赖你本地同步的数据。

## 参与贡献

欢迎提交 Issue 与 Pull Request。开发环境、测试命令、架构约定与数据脱敏要求见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 文档导航

**使用与参考**

- [最小示例数据说明](docs/06_最小示例数据.md)
- [方法与口径说明](docs/07_方法与口径说明.md)
- [数据字典](docs/data_dictionary.md)
- [数据源实测结论](docs/spike_data_feasibility.md)
- [变更日志](CHANGELOG.md)
- [参与贡献](CONTRIBUTING.md)

## License

[MIT License](LICENSE)
