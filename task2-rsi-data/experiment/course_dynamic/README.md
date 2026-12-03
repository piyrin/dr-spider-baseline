# Course-engine dynamic SQL workflows

The course backend receives `flowId=@course/DR_SPIDER_DYNAMIC` and a JSON string in `params.structure`. `action=dataset` reads the public sample and schema by `sample_id`. `action=catalog` exports the contract and registered shadow flow. `action=run` lets the model choose a serial plan. The verified engine registers and executes the bound JSON. The runner sends both conditions to the same entry point.

## Local reproduction

Prepare the repository `.venv`, pinned Dr.Spider data and evaluator as in the root README. Build the course `dev_rsi` engine into an isolated Maven repository and use the official `dev_examples` backend checkout under `.local/upstream/checkouts`. The build defaults match the locally verified IntelliJ JDK, Maven settings, local Maven repository and H2 files. Pass `-JavaHome` and `-MavenRepository` if the paths differ. Model configuration comes from the existing `.env` or `THINGO_BASE_URL` and `THINGO_API_KEY` environment variables.

```powershell
& ./task2-rsi-data/experiment/build-dynamic-course.ps1
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/test_course_dynamic_http.py
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/run_course_dynamic.py --output runs/course-dynamic/repro
& ./.venv/Scripts/python.exe -B -X utf8 task2-rsi-data/experiment/score_course_dynamic.py runs/course-dynamic/repro
```

The default suite covers course cases 1, 3, 4, 5, 7, 8 and 10 on both sides. Pass `--cases 1 2 3 4 5 6 7 8 9 10` for the ten-case suite. Each invocation uses a fresh result directory and starts a loopback-only backend. The HTTP integration test uses a deterministic local model fixture against the real engine. It checks failed validation followed by successful runs, concurrent requests with reversed probe order, evidence accumulation and review. The experiment runner uses the configured live model.

## Course frontend

After building, run `& ./task2-rsi-data/experiment/serve-dynamic-course.ps1` from the repository root. In the sibling `rsi-data-platform` checkout, run `pnpm dev` and open `http://127.0.0.1:3000/?case=case3`. The course page defaults to the historical fixed flow. Select one of the two dynamic modes and click 运行. The frontend proxies dynamic traffic to `127.0.0.1:30846`. The fixed flow uses its existing backend on port 30845. When changing the dynamic `-Port`, set `RSI_TASK3_BACKEND` in the frontend development environment to the corresponding loopback URL. A static deployment needs the same path routed by its web server.

The launcher prints the run-record directory. Pass `-OutputRoot` to name a fresh directory and `-BuildRoot` to use another build. Keep it running during integration and stop it with Ctrl+C. The dynamic response includes the run ID, registration status, actual Skill sequence and final SQLite output. The raw execution record is saved on the backend, and EX is computed offline.

## Stratified suite

The published frozen suite is `results/task3/stratified/suite.json`. Run each repetition into a separate directory, with the same suite copied to the parent directory as `suite.json`.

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

For historical full runs, pass `--source-root` with the source snapshot matching the run manifest and `--build` with its original build. The read-only archive check recomputes the aggregates from all published per-side scores. The archive contains a selection of the raw execution records. Its index lists the retained files.

## Contracts and evaluation

- `spring/dynamic/resources/course-dynamic/skills.json` provides one versioned contract per event. Java checks registered inputs and the engine exports the registered shadow example. The planner sees the same example with engine-assigned scopes omitted.
- The validator walks the single `start` to `end` chain and checks the immediate producer for every dependency. The binder assigns each node a private scope and pre-registers validated probe literals in that scope. The recorded model JSON and registered JSON are separate artifacts. Java and the worker check execution order, probe literals, the preceding value and the final receipt.
- The public index contains only the question, identifiers and SQLite path. Planning and execution read this index and the selected read-only database, while the offline scoring command reads references after requests finish. Model prompts and HTTP results carry no reference SQL or EX score. Historical course archives serve as read-only inputs to the comparison runner.
- `course_dynamic/structure.py` accepts the flat payload and the native visual-core `ViewState`. The planner receives only the structure ID, node IDs and kinds, link endpoints and optional planning note. Canvas probe, hint and UI metadata are dropped before constructing the planning prompt.
- The catalog distinguishes `kind: atomic` from `kind: composite`. All 9 atomic Skills are also registered as standalone flows (`@course/SKILL_*`) and enumerated at runtime via `FLOW_RETRIEVE` (`FlowEngine.instance().getFlows()`). In recursive evolution (`run_recursive_evo.py`), Stage 1 registers a composite flow (`@course/EVO_STAGE1_*`) and Stage 2 references it via `type: "flow"` together with additional atomic Skills, verified by dedicated nested-execution and failure-recovery HTTP tests.
- For explainable structure retrieval (`retriever.py`, `structure_library.json`), the batch runner (`run_retrieved_dynamic.py`) supports `--resume` recovery, offline scoring (`score_retrieved_dynamic.py`), flip attribution (`eval_retriever_offline.py`), and full offline + local Spring Boot HTTP verification (`verify_task3_optional.py`).

The scorer reports per-side EX, paired successes, registration and SQLite execution counts. It checks the first two planner requests for each sample differ only by structure. The manifest pins source and engine hashes. Attempt records preserve provider responses, any model fingerprint, raw plans, validation errors, execution traces and final rows.
