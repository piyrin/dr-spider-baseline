package com.horsecoder.common.whuTalent.core.flow.Run.code;

import cc.eamon.open.flow.core.FlowEngine;
import cc.eamon.open.flow.config.flow.FlowConfig;
import cc.eamon.open.flow.core.context.FlowContextHolder;
import cc.eamon.open.flow.core.context.initializer.InitializerEnums;
import cc.eamon.open.flow.core.stereotype.Flow;
import cc.eamon.open.flow.core.stereotype.definition.FlowCode;
import cc.eamon.open.flow.core.stereotype.support.route.ExecutorHolder;
import cc.eamon.open.flow.model.enums.TypeEnums;
import cc.eamon.open.flow.route.Routes;
import cc.eamon.open.flow.spring.FlowComponent;
import com.alibaba.fastjson.JSON;
import com.alibaba.fastjson.JSONArray;
import com.alibaba.fastjson.JSONObject;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.TreeMap;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

@FlowComponent
public class CourseDynamicFlows {
    private static final String ENTRY = "@course/DR_SPIDER_DYNAMIC";
    private static final String EXAMPLE = "@course/DR_SPIDER_EXAMPLE";
    private static final String RETRIEVE = "@course/FLOW_RETRIEVE";
    private static final AtomicInteger REGISTRATIONS = new AtomicInteger();
    private static final Map<String, Seed> SEEDS = new ConcurrentHashMap<>();
    private static final ThreadLocal<Run> ACTIVE = new ThreadLocal<>();
    private static final ScheduledThreadPoolExecutor TIMEOUT = new ScheduledThreadPoolExecutor(1, task -> {
        Thread thread = new Thread(task, "course-dynamic-worker-timeout");
        thread.setDaemon(true);
        return thread;
    });
    static { TIMEOUT.setRemoveOnCancelPolicy(true); }

    private JSONObject catalog() throws IOException {
        try (InputStream source = getClass().getResourceAsStream("/course-dynamic/skills.json")) {
            if (source == null) throw new IOException("Missing course dynamic skill contract");
            JSONObject catalog = JSON.parseObject(source, JSONObject.class);
            for (Object entry : catalog.getJSONArray("skills")) {
                JSONObject skill = (JSONObject) entry;
                String reference = skill.getString("reference");
                FlowCode code = InitializerEnums.getFlowCode(reference);
                JSONArray inputs = skill.getJSONArray("params");
                if (code == null || code.getParamTypes().size() != inputs.size()) {
                    throw new IOException("Missing atomic event or wrong arity: " + reference);
                }
                List<TypeEnums> types = code.getParamTypes();
                for (int i = 0; i < inputs.size(); i++) {
                    if (types.get(i) != TypeEnums.getTypeByKeyword(inputs.getJSONObject(i).getString("type"))) {
                        throw new IOException("Event input type differs from contract: " + reference);
                    }
                }
            }
            return catalog;
        }
    }

    @Flow("CD_RETRIEVE")
    public void retrieve() {
        FlowEngine engine = FlowEngine.instance();
        JSONArray skills = new JSONArray();
        for (Map.Entry<String, FlowConfig> item : new TreeMap<>(engine.getFlows()).entrySet()) {
            String id = item.getKey();
            boolean atomic = id.startsWith("@course/SKILL_");
            if ((!atomic && !id.startsWith("@course/EVO_STAGE")) || InitializerEnums.getFlowHolder(id) == null) continue;
            FlowConfig config = item.getValue();
            JSONObject skill = new JSONObject();
            skill.put("id", id);
            String description = config.getDescription();
            if (description == null || description.trim().isEmpty()) {
                description = id.startsWith("@course/EVO_STAGE1_")
                        ? "Build a read-only SQLite draft from question, schema and evidence."
                        : "Execute an evolved SQLite workflow and return the final result.";
            }
            skill.put("description", description);
            skill.put("params", publicPorts(config.getParams()));
            skill.put("results", publicPorts(config.getResults()));
            skill.put("kind", atomic ? "atomic" : "composite");
            skills.add(skill);
        }
        JSONObject result = new JSONObject();
        result.put("skills", skills);
        engine.register(RETRIEVE, "result", result.toJSONString());
    }

    private JSONArray publicPorts(Object ports) {
        JSONArray result = new JSONArray();
        for (Object entry : (JSONArray) JSON.toJSON(ports)) {
            JSONObject port = (JSONObject) entry;
            JSONObject output = new JSONObject();
            for (String key : Arrays.asList("name", "type", "notnull")) output.put(key, port.get(key));
            result.add(output);
        }
        return result;
    }

    @Flow("CD_RUN")
    public void run(String structure) throws Exception {
        FlowEngine engine = FlowEngine.instance();
        try (Worker worker = new Worker()) {
            JSONObject request = new JSONObject();
            JSONObject input = JSON.parseObject(structure);
            String action = input.getString("action");
            request.put("request", input);
            request.put("catalog", catalog());
            request.put("example", engine.getFlows().get(EXAMPLE));
            request.put("run_id", UUID.randomUUID().toString().replace("-", ""));
            try {
                if ("evo_seed".equals(action) || "evo_extend".equals(action)) {
                    JSONObject available = JSON.parseObject((String) execute(engine, RETRIEVE, "result"));
                    request.put("registry", available.getJSONArray("skills"));
                    String seedId = input.getString("seed_id");
                    Seed seed = seedId == null ? null : SEEDS.get(seedId);
                    if (seed != null && seed.sample.equals(input.getString("sample_id"))) {
                        request.put("seed", seed.plan);
                    }
                }
                JSONObject reply = (JSONObject) worker.request("begin", request);
                JSONObject plan = reply.getJSONObject("plan");
                String output = plan == null ? reply.toJSONString() : runPlan(engine, worker, plan);
                if ("evo_seed".equals(action) && plan != null) {
                    SEEDS.put(plan.getJSONObject("flow").getString("id"), new Seed(input.getString("sample_id"), plan));
                }
                engine.register(ENTRY, "result", output);
            } catch (Exception error) {
                String detail = error.getMessage();
                JSONObject failure = new JSONObject();
                try {
                    failure.putAll((JSONObject) worker.request("fail", detail));
                } catch (IOException ignored) { }
                failure.put("run_id", request.getString("run_id"));
                failure.put("status", "failed");
                failure.put("error", detail);
                engine.register(ENTRY, "result", failure.toJSONString());
            }
        }
    }

    private String runPlan(FlowEngine engine, Worker worker, JSONObject plan) throws Exception {
        JSONObject flow = plan.getJSONObject("flow");
        String id = flow.getString("id");
        if (REGISTRATIONS.incrementAndGet() > 256) {
            throw new IOException("Dynamic registry batch limit reached. Restart the isolated backend for a new batch.");
        }
        if (engine.getFlows().containsKey(id) || InitializerEnums.getFlowHolder(id) != null) {
            throw new IOException("Unexpected existing runtime flow ID");
        }
        Run run = new Run(worker, plan.getJSONArray("steps"));
        ACTIVE.set(run);
        try {
            engine.addFlow(flow.toJSONString());
            if (!engine.getFlows().containsKey(id) || InitializerEnums.getFlowHolder(id) == null) {
                throw new IOException("addFlow did not produce an executable holder");
            }
            worker.request("registered", id);
            for (Object item : plan.getJSONArray("literals")) {
                JSONObject literal = (JSONObject) item;
                engine.register(literal.getString("scope"), literal.getString("name"), literal.getString("value"));
            }
            String port = flow.getJSONArray("results").getJSONObject(0).getString("name");
            Object result = execute(engine, id, port);
            if (run.position != run.steps.size() || !(result instanceof String)) {
                throw new IOException("Incomplete execution or missing terminal result");
            }
            return (String) worker.request("finish", result);
        } finally {
            ACTIVE.remove();
        }
    }

    private Object execute(FlowEngine engine, String id, String port) throws Exception {
        Routes outer = ExecutorHolder.get().getRoutes();
        try {
            return engine.run(id).retrieveFlowResults(id).get(port);
        } finally {
            // Nested FlowHolders can leave several route frames on an exception.
            try {
                while (ExecutorHolder.get().getRoutes() != outer) {
                    Routes current = ExecutorHolder.get().getRoutes();
                    ExecutorHolder.recoverRoutes();
                    if (ExecutorHolder.get().getRoutes() == current) throw new IOException("Could not restore outer routes");
                }
            } finally {
                engine.setFlowScope(ENTRY);
            }
        }
    }

    private static final class Seed {
        final String sample;
        final JSONObject plan;
        Seed(String sample, JSONObject plan) { this.sample = sample; this.plan = plan; }
    }

    @Flow("CD_EVIDENCE") public void evidence() throws IOException { emit("CD_EVIDENCE"); }
    @Flow("CD_SAMPLE") public void sample(String evidence, String table, String column) throws IOException {
        emit("CD_SAMPLE", evidence, table, column);
    }
    @Flow("CD_LOOKUP") public void lookup(String evidence, String table, String column, String term) throws IOException {
        emit("CD_LOOKUP", evidence, table, column, term);
    }
    @Flow("CD_SEMANTICS") public void semantics(String evidence) throws IOException { emit("CD_SEMANTICS", evidence); }
    @Flow("CD_GENERATE") public void generate() throws IOException { emit("CD_GENERATE"); }
    @Flow("CD_GENERATE_EVIDENCE") public void generateWithEvidence(String evidence) throws IOException {
        emit("CD_GENERATE_EVIDENCE", evidence);
    }
    @Flow("CD_EXECUTE") public void execute(String sql) throws IOException { emit("CD_EXECUTE", sql); }
    @Flow("CD_REVIEW") public void review(String result) throws IOException { emit("CD_REVIEW", result); }
    @Flow("CD_FINALIZE") public void finish(String decision) throws IOException { emit("CD_FINALIZE", decision); }

    private static void emit(String reference, String... arguments) throws IOException {
        Run run = ACTIVE.get();
        if (run == null || run.position >= run.steps.size()) throw new IOException("Missing active serial run");
        JSONObject step = run.steps.getJSONObject(run.position);
        JSONArray inputs = step.getJSONArray("params");
        if (!reference.equals(step.getString("reference")) || inputs.size() != arguments.length) {
            throw new IOException("Unexpected event in serial run: " + reference);
        }
        // Check the named scope directly, since retrieveVariable can fall back to defaultScope.
        for (int i = 0; i < inputs.size(); i++) {
            JSONObject port = inputs.getJSONObject(i);
            Map<String, Object> values = FlowContextHolder.get().getScopeParams(port.getString("scope"));
            if (values == null || arguments[i] == null || !arguments[i].equals(values.get(port.getString("name")))) {
                throw new IOException("Missing local value for port " + port.getString("name"));
            }
        }
        JSONObject message = new JSONObject();
        message.put("id", step.getString("id"));
        message.put("reference", reference);
        message.put("arguments", Arrays.asList(arguments));
        String value = (String) run.worker.request("step", message);
        JSONObject output = step.getJSONObject("output");
        FlowEngine.instance().register(output.getString("scope"), output.getString("name"), value);
        run.position++;
    }

    private static final class Run {
        final Worker worker;
        final JSONArray steps;
        int position;
        Run(Worker worker, JSONArray steps) { this.worker = worker; this.steps = steps; }
    }

    private static final class Worker implements AutoCloseable {
        final Process process;
        final BufferedReader output;
        final BufferedWriter input;
        final ScheduledFuture<?> deadline;

        Worker() throws IOException {
            Path root = Paths.get(System.getProperty("course.dynamic.root")).toAbsolutePath();
            Path script = root.resolve("task2-rsi-data/experiment/course_dynamic/worker.py");
            process = new ProcessBuilder(System.getProperty("course.dynamic.python"), "-B", "-X", "utf8", script.toString(),
                    System.getProperty("course.dynamic.index"), System.getProperty("course.dynamic.records"))
                    .directory(root.toFile()).redirectError(ProcessBuilder.Redirect.INHERIT).start();
            output = new BufferedReader(new InputStreamReader(process.getInputStream(), StandardCharsets.UTF_8));
            input = new BufferedWriter(new OutputStreamWriter(process.getOutputStream(), StandardCharsets.UTF_8));
            deadline = TIMEOUT.schedule(process::destroyForcibly, 5, TimeUnit.MINUTES);
        }

        Object request(String action, Object value) throws IOException {
            JSONObject message = new JSONObject();
            message.put("action", action);
            message.put("value", value);
            input.write(message.toJSONString());
            input.newLine();
            input.flush();
            String line = output.readLine();
            if (line == null) throw new IOException("Course worker exited or timed out");
            JSONObject reply = JSON.parseObject(line);
            if (reply.containsKey("error")) throw new IOException(reply.getString("stage") + ": " + reply.getString("error"));
            return reply.get("value");
        }

        @Override public void close() {
            deadline.cancel(false);
            process.destroy();
            try { input.close(); } catch (IOException ignored) { }
            try { output.close(); } catch (IOException ignored) { }
        }
    }
}
