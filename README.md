# Dr.Spider 与 RSI Data

本页记录已完成的 Dr.Spider 基线、错误分析、课程引擎自底向上原子演化编排（路线 A）主线实验及历史对比归档与复现入口。

## 任务 3（主线更新）· 路线 A 自底向上原子编排与演化

针对“**禁止将人工编排经验（`structure` / `planning_note`）直接作为方法**”的学术要求，我们在课程引擎 `dev_rsi`（`FlowEngine.addFlow`、`AUTO_RETRIEVE` / `getFlows()`）上设计了 **11 → 13 个数据库无关原子 Skill**（`@course/ATOM_*`）与原生 JEXL 分支/有界循环机制，参考 **AFlow**、**ADAS**、**Voyager**、**CHESS**、**DIN-SQL** 与 **Dr.Spider** 实现严格 `original_id` 互斥的无先验自底向上架构演化（统一使用 `gpt-6-sol`、`reasoning_effort=high`）：

- **扩大演化主实验（`evo-dev=16`, `evo-test=48`）**：从最小线性种子 `G0` 出发，4 代演化自发长出嵌套复合流 `@course/AUTO_FLOW_G3_P2`（复用库值接地子流程 `@course/AUTO_SUB_G2_P1`、`row_count==0` 触发的条件诊断子流程 `@course/AUTO_SUB_G3_P2` 与外层输出契约修复环）。互斥 `evo-test=48`（覆盖 17 类扰动）上 EX 从 `G0` 的 **22/48（45.83%）** 升至 **`34/48（70.83%）`**，**+25.00 pp**（95% CI `[+12.50, +39.58]` pp，Exact McNemar **`p = 0.001831`**）。
- **实验组 A · 全量开发集无关双侧基准（`152` 对 / `304` 唯一样本 × 2 组）**：覆盖全部与 `evo-dev` 严格 `original_id` 互斥的 `repair-87`（69 对）和 `stratified-85`（84 对）。合并全集上 `G3_P2` 将 `post` EX 从 `G0` 的 **76/152（50.00%）** 提升至 **`105/152（69.08%）`**（**+19.08 pp**，`35 W→R / 6 R→W`，`p = 5e-06`），`both` EX 从 **48.03%** 提升至 **`64.47%`**（**+16.45 pp**，`p = 0.000112`），扰动衰减由 `34.21 pp` 收窄至 `18.42 pp`；在完全相同的 152 对样本上，比历史任务 2 固定流程 `without`（`post 57.24%`）高 **+11.84 pp**（`p = 0.000912`）、比 `retrieved`（`post 55.26%`）高 **+13.82 pp**（`p = 0.000192`）。
- **实验组 B · 6-Arm 消融对照（`evo-test=48`）**：`G0` **45.83%**、仅验证环 `G_VERIFY_ONLY` **47.92%**（+2.08 pp，p=1.0）、仅语义/值接地 `G_GROUND_ONLY` **`70.83%`**（**+25.00 pp**，`12 W→R / 0 R→W`，`p = 0.000488`）、`G1_P1` **68.75%**、`G2_P1` **68.75%**、`G3_P2` **66.67%**，清晰证明前置接地在结构演化增益中占主导作用。
- **实验组 C · 独立划分种子 `split_seed=2` 复现（`dev=16`, `test=48`）**：更换互斥划分重新从零演化，首代再次长出分层分支+循环流 `@course/AUTO_FLOW_G1_P1`，测试 EX 从 **21/48（43.75%）** 升至 **`32/48（66.67%）`**（**+22.92 pp**，`12 W→R / 1 R→W`，`p = 0.003418`）。
- **实验组 D · 去结构示例 + 单步长增量受限（`--unbiased --max-node-growth 2`）纯渐进演化**：去掉提示词内一切组合模式举例并约束每代最多新增 2 个原子，在无暗示条件下仍自发经历 **`4 → 6 → 8 → 10` 原子渐进生长**（`evo-dev`: `3/16 → 6/16 → 9/16 → 11/16`），互斥 `evo-test=48` 从 **22/48（45.83%）** 升至 **`32/48（66.67%）`**（**+20.83 pp**，`11 W→R / 1 R→W`，`p = 0.006348`，零网络未完成）。
- **实验组 E1 & E2 · 13 原子库扩展（`ATOM_GROUND_CHECK` + `ATOM_SEMANTIC_ALIGN`）与结构类 22 对 3-Arm 验证**：在无示例渐进演化下自主发掘出「Schema Linking + 两轮 `SAMPLE → LOOKUP` 多列取证 + 语义粒度对齐」结构，将互斥 `evo-test=48` 提升至项目最优 **`35/48（72.92%）`**（**+27.08 pp**，`14 W→R / 1 R→W`，Exact McNemar **`p = 0.000977`**；其中 `repair-87` `4/24 → 16/24` 达 `66.67%` 零回退）；在 `SQL_comparison`/`SQL_sort_order`/`NLQ_others` 22 对定向 3-Arm 双侧对照中，`post` EX 由 `11/22` 升至 **`13/22（59.09%）`**（`SQL_sort_order` 由 `40%` 升至 **`80%`**），同时诚实定位 `SQL_comparison`/`NLQ_others` 的模型能力边界。
- **课程前后端端到端联调**：通过默认 `FLOW_RUN`（端口 `30845`）与前端工作台（`http://127.0.0.1:3000/?case=case3` 与 `localhost:3000`）完成 `G3_P2` 与在线 JSON 编辑实时同步画布实测（`run_id=8b016cb683aa4406938457f576ece44e`，9 步动态路径，12 行结果与参考查询一致 `gold_match_ex=True`），并已同步收录 13 原子最优流预设 `G4`。

[路线 A 实验正式报告](reports/任务3路线A自底向上演化编排实验报告.md) · [路线 A 实测归档索引](results/route-a/index.json) · [端到端联调截图](results/route-a/browser-e2e/route-a-127-json-editor.png) · [演化脚本](task2-rsi-data/experiment/run_bottom_up_evo.py) · [全量与消融评测脚本](task2-rsi-data/experiment/run_route_a_eval.py)

---

## 任务 3（历史归档）· 课程引擎 LLM 动态编排与人工结构对照

在课程引擎 `dev_rsi`（`FlowEngine.addFlow`、`FLOW_RETRIEVE` / `getFlows()`）与后端上注册 9 个 `@Flow` 原子 Skill 并接入 Dr.Spider 全部 30,538 个题面侧和 250 个 SQLite 路径，完成了三层递进实验：
- **人工结构受控对照与前端端到端**：完成七题、十题、**20 对 12 类两轮分层扩测**（按已知题类人工匹配结构的上界对照）及 `n=1` 浏览器画布链路联调。分层扩测中两组各 **80/80 成功注册**（79/80 走到终点、78/80 返回 SQLite 结果），预期 Skill 采纳（指令遵从）由 **60/80 升至 80/80（+25.0 pp）**，扰动后 EX 由 **18/40 升至 22/40**，双侧 EX 由 **17/40 升至 21/40**（探索性 95% 区间 −5.00 至 +27.50 pp，跨零，统计不显著；补跑敏感性双侧 18/40 → 21/40；原课程十题持平 9/20 → 9/20，增益均来自新增 10 对 8/20 → 12/20）。
- **选做 2 · 递归进化演示（n=3）**：3 道扰动题均完成“第 1 轮在结构引导下动态注册复合 Skill（引擎目录 9 → 10）→ 第 2 轮以 `type: "flow"` 复用第 1 轮复合流程并做无/有结构对照”，2/3 题在第 2 轮附加结构引导下追加审校定稿节点，离线 EX 均为 2/3。
- **选做 1 · 自动结构检索大批量扩测**：构建 15 套抽象结构库与纯公开特征检索器，在 **87 对修复候选**与 **17 类 85 对分层抽样**（去重 342 侧 × 2 组 = 684 次请求）上实测。命中后指令采纳率为 **96.1%–98.1%**，87 对已标注样本中词法检索类别对齐率为 **37.9%（39/103）**；受错配负迁移、模型随机波动及少数执行失败共同影响，整体 EX 与无结构基线基本持平或略降（原始主结果：87 对双侧 **33/87 → 33/87**、85 对双侧 **58/85 → 57/85**；补跑敏感性核对分别为 36/87 → 38/87、61/85 → 59/85）。

[任务 3 实验汇报](reports/任务3动态编排与人工结构对照实验.md) · [主线结果索引](results/task3/index.json) · [选做递归进化](results/task3/recursive-evo/offline-ex.json) · [选做检索汇总](results/task3/retrieval-eval/summary.json) · [全量回归核验](results/task3/verification-optional.json) · [动态编排与复现说明](task2-rsi-data/experiment/course_dynamic/README.md)

## 课程十题验收

课程验收使用 Dr.Spider 的十道原题。历史基线 `pre` 通过 10/10、`post` 通过 0/10。课程后端注册了 45 份原子流程和 10 份案例流程，`FlowCodeRun` 按案例 ID 调度。「运行」固定使用 Thinking `high`，实测 **pre 10/10、post 10/10、双侧通过 10/10**。[十题验收明细](results/task2/submission/acceptance/README.md) · [运行索引](results/task2/submission/acceptance/verification.json) · [十题提交包](results/task2/submission/课程十题验收.zip)

课程项目独立提交。本仓库提供分析报告、Python 节点实现和验收材料。[课程前端](https://github.com/piyrin/rsi-data-platform) · [课程 Spring Boot 后端](https://github.com/piyrin/rsi-data-spring-boot)

## 项目与扩展实验

本阶段我在 Dr.Spider 上完成了 SQL 生成基线，逐对复核了 134 对扰动前通过、扰动后失败的样本。我从中选择 10 个问题，先比较加入先验知识前后的结果，再在画布中测试人工编排。

| 任务 | 提交内容 | 验收入口 |
| --- | --- | --- |
| 1 · Dr.Spider 基线 | 使用 `gpt-6-sol` 完成 **850 对、1,700 条预测**。执行准确率从 **78.24%（665/850）降至 64.00%（544/850）**。 | [基线实验报告](reports/任务1实验报告.md) · [134 对人工复核 Excel](results/drspider-17x50/Dr.Spider-850对基线与鲁棒性问题复核（汇报版）.xlsx) |
| 1 · 扩样与辅助对照 | 扩样和定向补测共 **344 对**。另完成三行样例对照与表数分层分析。 | [扩样结果](results/drspider-17x50/expansion/README.md) · [三行样例对照](results/drspider-17x50/select3/README.md) · [表数分层](results/drspider-17x50/diagnostics/table-count-summary.json) |
| 2 · Dr.Spider 课程十题验收 | 通过课程默认「运行」入口，用 Thinking `high` 实测 **pre 10/10、post 10/10、双侧通过 10/10**。 | [正式十题结果](results/task2/submission/acceptance/README.md) · [编排源码](task2-rsi-data/experiment/README.md) |
| 3 · 路线 A 自底向上原子演化编排（正式主线） | 基于 `FlowEngine` 定义 **11 → 13 个数据库无关原子 Skill** 与原生 JEXL 条件分支/有界循环，采用 AFlow/ADAS/Voyager 风格无先验自底向上演化，在严格 `original_id` 互斥 `evo-test=48` 最高达 **72.92%**（`+27.08 pp`，`p = 0.000977`），全量互斥 152 对 `post` EX **50.00% → 69.08%**（`p = 5e-06`），并完成 6-Arm 消融、无示例渐进生长与前后端 E2E 联调。（早期人工结构对照报告仅作历史归档留存） | [任务 3 路线 A 正式报告](reports/任务3路线A自底向上演化编排实验报告.md) · [路线 A 实测归档索引](results/route-a/index.json) · [端到端联调截图](results/route-a/browser-e2e/route-a-127-json-editor.png) · [历史人工对照归档](reports/任务3动态编排与人工结构对照实验.md) |

## 复现十题结果

### 准备数据和 Python 环境

在仓库根目录运行以下命令。实测环境使用 Python 3.13.6。数据准备脚本下载并校验固定版本的 Dr.Spider，评测准备脚本下载固定版本的 SQL 比较器。

```powershell
python -m venv .venv
& ./.venv/Scripts/python.exe -m pip install -r requirements.txt
& ./.venv/Scripts/python.exe ./scripts/prepare_data.py
& ./.venv/Scripts/python.exe ./scripts/setup_evaluator.py
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

核对归档结果可直接运行以下命令。脚本逐题检查案例文件和 SQLite 的 SHA-256，并在原数据库重执行 20 条已归档的 SQL，核对参考结果、行数和评分。此命令无需模型密钥和课程服务。

```powershell
& ./.venv/Scripts/python.exe ./scripts/verify_course_acceptance.py
```

如需从课程页面重新生成 SQL，在本地 `.env` 填入课程 API 地址和密钥，模型账户需可调用 `gpt-6-sol`。当前验收请求固定使用 Thinking `high`。新生成的 SQL 和评分取决于模型服务当次返回。

### 从课程页面复跑

将课程前端和后端放在本仓库同级目录，按两份 README 启动。后端在每次案例运行期间启动和回收 Python 子进程。打开验收页面，选择案例和 `pre` 或 `post` 并点击「运行」，即可查看最终 SQL、SQLite 返回行和评分。[课程前端](https://github.com/piyrin/rsi-data-platform) · [课程后端](https://github.com/piyrin/rsi-data-spring-boot) · [十题验收页面](http://127.0.0.1:3000/?case=case1)

### 十题数据库核验要点

| 十题编排入口 | SQLite 数据库 | 库内关键数据与参考结果 |
| --- | --- | --- |
| [第 1 题 · 输出字段匹配 v2](http://127.0.0.1:3000/?case=case1) | `network_1` | `Highschooler.grade = 10` 匹配 4 人，参考结果只输出 `name` 列。 |
| [第 2 题 · 筛选值归一化](http://127.0.0.1:3000/?case=case2) | `tvshow` | `TV_Channel.series_name` 实际存为 `Sky Radio`，对应套餐 `Sky Famiglia`。 |
| [第 3 题 · 筛选值同义配对](http://127.0.0.1:3000/?case=case3) | `flight_2` | `AIRLINES.Country` 存为 `USA`，匹配 12 家航司。 |
| [第 4 题 · 布尔字段取样](http://127.0.0.1:3000/?case=case4) | `battle_death` → `battle_death_0` | 原库用 `ship.disposition_of_ship = 'Captured'`。扰动库的 `ship.is_captured` 存文本 `F`、`T`，其中 `T` 有 4 条。 |
| [第 5 题 · 缺失明细与零值 v3](http://127.0.0.1:3000/?case=case5) | `world_1` | `country` 中有 6 个地区在 `countrylanguage` 中没有明细。扰动后的参考查询按已有语言明细计数，返回 21 行。 |
| [第 6 题 · 姓名分列 v3](http://127.0.0.1:3000/?case=case6) | `museum_visit` → `museum_visit_0` | `visitor` 中同一访客从 `name = 'Fernando Gago'` 改为 `first_name = 'Fernando'`、`last_name = 'Gago'`。 |
| [第 7 题 · Top N v4](http://127.0.0.1:3000/?case=case7) | `wta_1` | `matches` 中 Madison Keys 的排名 12 组合重复。按姓名和排名去重后，前 5 项的排名为 17、24、16、12、9。 |
| [第 8 题 · 替代字段排序 v3](http://127.0.0.1:3000/?case=case8) | `orchestra` → `orchestra_1` | `orchestra.Year_of_Founded` 降序对应扰动库 `year_of_existence` 升序。两侧参考结果各 12 行。 |
| [第 9 题 · 筛选列核验 v2](http://127.0.0.1:3000/?case=case9) | `car_1` | `car_makers.FullName` 存有 `Honda`，同一行的 `Maker` 是 `honda`。扰动后参考结果为 14 个车型。 |
| [第 10 题 · 筛选条件核验](http://127.0.0.1:3000/?case=case10) | `wta_1` | `matches` 中 WTA Championships 的 `winner_hand = 'L'` 匹配 3 条比赛明细，按获胜者姓名去重后为 2 人。 |

每题的 `pre` 和 `post` 均附 SQLite 路径、建表语句、核对查询与实际返回行，以及参考 SQL 和完整结果。[十题数据库证据](results/task2/submission/十题数据库证据.json) · [全部编排预设](task2-rsi-data/experiment/README.md) · [实验结果与画布证据](results/task2/submission/README.md)

## 目录与产物

```text
├── reports/                 实验报告与错误诊断
├── results/
│   ├── baseline/            两批样本标识、配置、预测 SQL、逐题评分与汇总
│   ├── diagnostics/         SQL 单点复核与 JetBlue 问句对照
│   ├── drspider-17x50/       17 类配对实验、参考检查及后续诊断
│   ├── route-a/             路线 A 自底向上演化编排实测归档、全量/消融/无示例渐进/13 原子与前后端联调证据
│   ├── task2/               课程流程复测、十题画布截图和验收证据
│   └── task3/               历史动态编排与人工结构对照公开清单、离线 EX、代表记录与浏览器联调证据
├── task2-rsi-data/           任务 2/3 流程、Agent/Skill 节点、演示页面和启动脚本
├── manifests/               Dr.Spider 数据版本、SHA-256 与规模盘点
├── scripts/                 数据准备、评测依赖下载、单题入口和配对批测
├── src/                     共用提示词和只读 SQLite 执行逻辑
├── .env.example             Thingo API 配置模板
└── requirements.txt         Python 依赖
```

## 人工复核附件

134 对前对后错样本的逐对判断、分类依据和备注见人工复核工作簿。[人工复核 Excel](results/drspider-17x50/Dr.Spider-850对基线与鲁棒性问题复核（汇报版）.xlsx) · [实验报告](reports/任务1实验报告.md) · [逐对判定 CSV](results/drspider-17x50/prepass-postfail-review.csv)

## Dr.Spider 基线

### 测试数据与评测

固定版本的 Dr.Spider 数据包包含 17 类扰动、15,269 对样本，基于 Spider-dev 的 1,034 道原题。主实验由 17 类各抽 50 对组成，每对包含扰动前（pre）和扰动后（post）两个问题侧。同一道原题可以出现在多个扰动类别中。[数据版本](manifests/data_source.json) · [规模盘点](manifests/data_inventory.json)

模型根据问题和 SQLite 建表语句生成一条查询。在每题对应的单个数据库上执行预测与标准 SQL，以执行结果一致的比例计算 EX。数据库扰动的 post 侧使用扰动后的数据库。评测实现固定到上游提交 `e97acc5`。[评测实现](https://github.com/taoyds/test-suite-sql-eval/tree/e97acc546ecbee8fa27fa8dbf025ef61493a876c)

### 主实验结果

850 对主批中，**前后都通过 531 对、前对后错 134 对、前错后对 13 对、前后都未通过 172 对**。134 对人工复核后，排除 38 对参考 SQL 错误和 9 对题意或判分争议，87 对进入修复研究。主批最常见的差异是返回内容多选（27 对）和筛选值与库内存法不符（26 对）。扩样明确候选与主批按类别合并统计。[主报告](reports/任务1实验报告.md#134-对前对后错的人工复核) · [合并统计](results/drspider-17x50/combined-category-counts.csv)

### 早期试跑与诊断

早期试跑覆盖五种扰动，共 75 对。

| 批次 | 种子 | 配对数 | 前 EX | 后 EX | 变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [首批](results/baseline/sol-25pairs.json) | 42 | 25 | 88%（22/25） | 88%（22/25） | 0 个百分点 |
| [主批](results/baseline/sol-50pairs-seed43.json) | 43 | 50 | 72%（36/50） | 66%（33/50） | −6 个百分点 |

- 主批中，问题列名同义表达的 EX 下降幅度最大，由 6/10 降至 3/10。首批和主批的排序类变化方向不同。
- 主批 31 条执行结果不一致，以关联或候选集合差异最多（11/31）。七条代表预测经 SQL 单点修改后，结果均与标准一致。[SQL 复核](results/diagnostics/sql-diagnostics.json)
- JetBlue 对照保持模型、表结构和参数一致。原问句复测得到 0，把问句中的航司名改为库内大小写后得到 100，与标准结果一致。每种条件新增一次请求。[模型对照](results/diagnostics/jetblue-model-control.json)

## 历史对照 · 仅加入人工先验

在接入课程画布编排之前，我用 Python 直接调用模型，在相同题面、模型和评测条件下比较有无人工先验。该轮配对复测中，扰动前从 **10/10 降至 9/10**，扰动后从 **1/10 提升至 10/10**，双侧同时通过从 **1/10 提升至 9/10**。[先验对照记录](reports/任务2先验知识与人工编排实验.md#增加先验知识后的鲁棒性)

正式十题成绩见本页顶部「课程十题验收」。同类与混合题单用于开发回归，独立泛化仍待验证。[历史编排对照](reports/任务2先验知识与人工编排实验.md#接入课程默认入口前的编排对照)
