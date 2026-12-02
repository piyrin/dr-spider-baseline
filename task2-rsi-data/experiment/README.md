# Dr.Spider 十题人工编排

[人工编排报告](../../reports/任务2先验知识与人工编排实验.md) · [版本迭代汇总](../../reports/任务2先验知识与人工编排实验.md#版本迭代汇总) · [画布截图与实测证据](../../results/task2/submission/README.md)

本目录保存课程十题验收的 Python 实现和历版复测的编排源码。正式验收由课程首页和 `FlowCodeRun` 接入，Spring Boot 调用各原子流程，并在单次案例运行期间通过标准输入输出调用 Python。[课程前端](https://github.com/piyrin/rsi-data-platform) · [课程后端](https://github.com/piyrin/rsi-data-spring-boot) · [Python 节点入口](stdio_canvas.py) · [先验实验程序](prior_round1.py)

历史实验工作台支持编辑画布、运行历版预设。[工作台源码](web/page.tsx) · [历史 Spring Boot 接入](spring/) · [历史 HTTP 节点服务](serve_canvas.py)

| 题号 | 节点源码 | 课程页面预设 |
|---:|---|---|
| 1 | [v1](projection_canvas.py) · [v2](projection_generalization.py) | `projection`、`projection_v2` |
| 2 | [筛选值核验](format_canvas.py) | `filter_format` |
| 3 | [候选同义配对](synonym_canvas.py) | `filter_synonym` |
| 4 | [编码核验](boolean_canvas.py) · [字段取样](boolean_evidence_canvas.py) | `filter_boolean`、`filter_boolean_evidence` |
| 5 | [v1](count_scope_canvas.py) · [v2](count_scope_v2.py) · [v3](count_scope_v3.py) | `count_scope`、`count_scope_v2`、`count_scope_v3` |
| 6 | [v1](split_output_canvas.py) · [v2](split_output_v2.py) · [v3](split_output_v3.py) | `split_output`、`split_output_v2`、`split_output_v3` |
| 7 | [v1](top_n_canvas.py) · [v2](top_n_original.py) · [v3](top_n_v3.py) · [v4](top_n_v4.py) | `top_n`、`top_n_interactive`、`top_n_original`、`top_n_v3`、`top_n_v3_interactive`、`top_n_v4` |
| 8 | [v1](sort_direction_canvas.py) · [v2](sort_direction_v2.py) · [v3](sort_direction_v3.py) | `sort_direction`、`sort_meaning_v2`、`sort_direction_v3` |
| 9 | [筛选列核验](filter_column_canvas.py) · [初稿局部修订 v2](filter_column_v2.py) | `filter_column` · `filter_column_v2` |
| 10 | [筛选条件和统计对象](filter_count_canvas.py) | `filter_count` |

## 课程画布

课程 Visual 提交节点、连线和样本 ID。课程默认入口按案例 ID 执行注册的后端 JSON，再由 `rsi-flow` 调度各个原子流程。生成 SQL 与参考 SQL 在对应题面的同一个 SQLite 库上执行。[十题前后端 JSON 与运行结果](../../results/task2/submission/acceptance/README.md)

各题的画布图、结构、浏览器响应、课程流程 ID、逐节点调用及执行评分见[验收证据目录](../../results/task2/submission/README.md)。Thinking 以请求中的 `reasoning_effort=none/high` 表示，各批结果以其冻结题单和原始运行配置为准。

## LLM 自主编排

规划器读取当前题面、SQLite schema 和可调用节点说明，输出 JSON 节点、参数和连线。运行器校验表列、原词、节点数量和依赖，然后执行至多三个只读查值节点，以及生成、执行和可选的一轮审查。`lookup_value` 在模型选定的同一列依次尝试精确值和大小写、空白归一化。仍未命中时，小值域会返回至多 24 个同列候选供模型核对语义。字段值取样同时返回 SQLite 存储类型。若审查是终点，该节点会执行修订 SQL 或返回已确认的查询结果。模型的请求、原始回答、流程、查库证据和 SQL 均保存在本地运行记录。Dr.Spider 参考 SQL 在流程结束后用于评测。

课程实验页 `/task2-experiment` 提供「LLM 自主编排」。可使用开发题原题，或在同一 SQLite 库上输入新题。页面请求只提交题目和选库所需的样本标识，Java 控制器按通过校验的顺序注册 RSI flow 事件。页面显示生成的结构、节点轨迹、最终 SQL 和结果预览。无效结构显示校验错误。课程实验页使用开发模式代理和本地服务。

命令行也支持单条样本、本地 SQLite 上的自定义题，以及三组配对比较。准备数据、评测器和 `.env` 后，在仓库根目录运行。

~~~powershell
& ./.venv/Scripts/python.exe -X utf8 task2-rsi-data/experiment/run_auto_sql.py --sample DB_DBcontent_equivalence-00143-post --output runs/auto-one
& ./.venv/Scripts/python.exe -X utf8 task2-rsi-data/experiment/run_auto_sql.py --pilot --output runs/auto-pilot
& ./.venv/Scripts/python.exe -X utf8 task2-rsi-data/experiment/run_auto_sql.py --question "How many ships were captured?" --database path/to/database.sqlite --output runs/auto-custom
~~~

配对比较包含直接生成 SQL、固定查证、自主编排三组。固定查证组让模型绑定一个筛选列，绑定成功时执行三个查值节点，每题执行一轮审查。自主编排组自己选择查值和审查节点。固定和自主组每题的上限均为三个查值节点和三次模型调用。五对内置试跑题为开发题。也可重复传入 `--pair` 指定另一份 Dr.Spider 配对题单。

工作台的本地构建入口为 `build-course.ps1` 和 `install-preview.ps1`。启动 Spring Boot、运行 `serve_canvas.py`，再以开发模式运行已安装工作台的课程前端。控制器 `POST /api/task2-experiment/run` 支持 `{"mode":"auto","sample_id":"DB_DBcontent_equivalence-00143-post"}`，并可带 `question` 字段覆盖题面。每次运行对应的原始模型响应和查询行保存在 `experiment/runs/canvas` 下。

逐题规划和工具执行的拆分参考 [LLMCompiler §3.1](https://arxiv.org/html/2312.04511#S3.SS1)，库值核验和保留合法空结果参考 [Tool-SQL §6](https://arxiv.org/html/2408.16991v1)。
