# 课程引擎动态 SQL 编排与路线 A 自底向上演化说明

本文档说明课程引擎动态编排与**路线 A（自底向上原子组合演化）**的本地构建、接口契约与复现命令。

> 口径说明：按最新要求，人工编排经验（`structure` / `planning_note`）**不能作为解题方法输入模型**；早期带 `structure` 的对照实验（`ten-cases`、`coverage-fixed`、`stratified`）仅作为历史归档与引擎上界对照留存，不再代表当前主线方法。当前主线统一采用路线 A（`auto_catalog` / `auto_register` / `auto_exec`），严格禁止任何 `structure` 注入，全部探查、链接、生成、执行、校验与修复均在 `FlowEngine` 内完成。

## 路线 A 复现与运行

1. 构建隔离后端（包含路线 A 原子 Skill 与原有兼容入口）：

```powershell
& ./task2-rsi-data/experiment/build-dynamic-course.ps1 -BuildRoot runs/course-dynamic/build-route-a
```

2. 运行单元测试、原有 HTTP 回归与路线 A 真实 `FlowEngine` 分支/循环/嵌套 HTTP 测试：

```powershell
& ./.venv/Scripts/python.exe -m unittest discover -s tests
& ./.venv/Scripts/python.exe -m unittest discover -s task2-rsi-data/experiment
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/test_course_dynamic_http.py --build runs/course-dynamic/build-route-a
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/test_route_a_http.py --build runs/course-dynamic/build-route-a
```

3. 运行自底向上演化实验（支持 `--mode fixture` 本地验证与 `--mode live` 在线运行，支持 `--resume` 断点续跑）：

```powershell
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/run_bottom_up_evo.py --mode live --build runs/course-dynamic/build-route-a --output runs/course-dynamic/route-a-scaled-20261206 --generations 4 --proposals-per-gen 2 --dev-size 16 --test-size 48 --workers 4 --resume
```

---

## 历史接口说明（兼容留存）

课程后端接收 `flowId=@course/DR_SPIDER_DYNAMIC`（或外部 `FLOW_RUN`）及 `params.structure` 中的 JSON 字符串。`action=dataset` 按 `sample_id` 读取公开样本与表结构；`action=catalog` 导出历史 `SKILL_*` 契约；`action=run` 与 `evo_seed`/`evo_extend` 为历史回归接口。以下为早期任务 3 历史批测说明：

## 本地复现

按仓库根目录 [README.md](../../../README.md) 的步骤准备 `.venv`、固定版本的 Dr.Spider 数据集与评测脚本。将课程 `dev_rsi` 引擎构建到独立 Maven 仓库，并使用 `.local/upstream/checkouts` 下的官方 `dev_examples` 后端检出。默认构建参数与本地已验证的 IntelliJ JDK、Maven 设置、本地 Maven 仓库和 H2 文件路径一致；若本机路径不同，可通过 `-JavaHome` 和 `-MavenRepository` 覆盖。模型配置来自现有 `.env` 文件，或环境变量 `THINGO_BASE_URL` 与 `THINGO_API_KEY`。

```powershell
& ./task2-rsi-data/experiment/build-dynamic-course.ps1
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/test_course_dynamic_http.py
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/run_course_dynamic.py --output runs/course-dynamic/repro
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/score_course_dynamic.py runs/course-dynamic/repro
```

默认测试集覆盖课程第 1、3、4、5、7、8、10 题的双侧样本；传入 `--cases 1 2 3 4 5 6 7 8 9 10` 可运行完整十题。每次运行都会使用新的结果目录，并启动仅监听本机回环地址（loopback）的后端。HTTP 集成测试使用本机确定性模型替身对接真实引擎，检验非法计划校验失败后的重试恢复、并发请求下反向探针顺序隔离、证据累计及审校流程；实验运行器则调用配置好的在线模型。

## 课程前端联调

构建完成后，在仓库根目录运行 `& ./task2-rsi-data/experiment/serve-dynamic-course.ps1`。在同级目录的 `rsi-data-platform` 检出中运行 `pnpm dev`，打开 `http://127.0.0.1:3000/?case=case3`。课程页面默认仍为历史固定流程，切换到两种动态模式之一并点击「运行」即可。前端将动态编排流量代理至 `127.0.0.1:30846`，固定流程继续使用既有后端的 `30845` 端口。若通过 `-Port` 更改动态后端端口，需在前端开发环境中将 `RSI_TASK3_BACKEND` 设为对应的本机回环地址；静态部署时则需在 Web 服务器中配置相同的路径转发。

启动脚本会打印运行记录目录，可通过 `-OutputRoot` 指定新目录，或通过 `-BuildRoot` 指定其他构建产物。联调期间保持该进程运行，结束后按 `Ctrl+C` 停止。动态接口响应包含运行 ID、注册状态、实际执行的 Skill 序列及最终 SQLite 输出；完整原始执行记录保存在后端，EX 分数由离线脚本计算。

## 分层扩测题单

公开的冻结题单为 `results/task3/stratified/suite.json`。每轮重复运行应写入各自独立的目录，并在父目录中放一份相同的 `suite.json`。

```powershell
$python = './.venv/Scripts/python.exe'
$experiment = 'task2-rsi-data/experiment'
$output = 'runs/course-dynamic/stratified-repro'
New-Item -ItemType Directory -Path $output | Out-Null
Copy-Item results/task3/stratified/suite.json "$output/suite.json"
& $python "$experiment/run_stratified_dynamic.py" "$output/suite.json" --output "$output/live-1" --round 1
& $python "$experiment/run_stratified_dynamic.py" "$output/suite.json" --output "$output/live-2" --round 2
& $python "$experiment/score_stratified_dynamic.py" $output --write-summary
& $python "$experiment/score_stratified_dynamic.py" --verify-archive
```

复核历史完整运行记录时，可通过 `--source-root` 传入与运行清单匹配的源码快照，并用 `--build` 指定原始构建目录。只读归档校验会基于全部已公开的逐侧评分重新计算汇总指标；归档目录保留了代表性原始执行记录，完整留存清单见其索引文件。

## 契约与评测机制

- `spring/dynamic/resources/course-dynamic/skills.json` 为每个事件提供带版本的统一契约。Java 端校验已注册输入，引擎导出实际注册的影子示例；规划模型看到的是去除引擎分配作用域后的同一示例。
- 校验器遍历从 `start` 到 `end` 的单一链路，逐项检查每个依赖是否由直接前驱产出。绑定器为每个节点分配私有作用域，并在该作用域内预注册经校验的探针字面量。模型生成的原始 JSON 与引擎注册 JSON 分开留存；Java 端与 Python worker 会核对执行顺序、探针字面量、前驱输出值及终态回执。
- 公开索引仅包含题面、样本标识与 SQLite 路径。规划与执行阶段只读取该索引及对应只读数据库，离线评分命令在请求完成后再读取参考 SQL；模型提示词与 HTTP 响应均不含参考 SQL 或 EX 分数。历史课程归档仅作为对照运行器的只读输入。
- `course_dynamic/structure.py` 同时兼容扁平结构载荷与原生 `visual-core` 画布 `ViewState`。规划器仅接收结构 ID、节点 ID 与类型、连线端点及可选规划说明，画布探针（`probe`）、提示（`hint`）及 UI 元数据在构造规划提示词前均会被剥离。
- 目录区分 `kind: atomic` 与 `kind: composite`。全部 9 个原子 Skill 同时注册为独立流程（`@course/SKILL_*`），并在运行时通过 `FLOW_RETRIEVE`（`FlowEngine.instance().getFlows()`）动态枚举。在递归进化（`run_recursive_evo.py`）中，第 1 轮注册复合流程（`@course/EVO_STAGE1_*`），第 2 轮通过 `type: "flow"` 引用该复合流程并组合其他原子 Skill，相关嵌套执行与失败恢复均已通过专项 HTTP 测试验证。
- 可解释结构检索（`retriever.py`、`structure_library.json`）对应的批量运行器（`run_retrieved_dynamic.py`）支持 `--resume` 断点续跑、离线评分（`score_retrieved_dynamic.py`）、翻转归因（`eval_retriever_offline.py`），以及完整的离线与本机 Spring Boot HTTP 核验（`verify_task3_optional.py`）。

评分脚本汇报单侧 EX、双侧通过数、注册成功率与 SQLite 执行数，并校验同一题面的前两次规划请求是否仅在 `structure` 上存在差异。运行清单固定了源码与引擎哈希，单次尝试记录完整保留模型服务端响应、可用模型指纹、原始计划、校验报错、执行轨迹及最终返回行。
