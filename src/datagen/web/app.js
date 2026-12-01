"use strict";

const $ = (id) => document.getElementById(id);
const form = $("run-form");
const cleanForm = $("clean-form");
const statuses = {queued: "排队中", running: "处理中", completed: "已完成", failed: "失败"};
const stages = {generate: "生成候选", input: "输入结构校验", length_filter: "长度检查", secret_filter: "疑似密钥检查",
  workbench_quality: "补丁与题面质量准入",
  python_syntax_check: "Python 语法检查", patch_check: "参考补丁检查", exact_dedup: "精确去重", minhash_dedup: "近重复过滤",
  decontaminate: "留出评测去污染", calibration: "基线通过率与判分证据", model_review: "模型质量评审",
  harbor_format: "Harbor 格式校验", harbor_grader: "Test 评测器校验", harbor_difficulty: "基准模型难度校验"};
const levels = {easy: "入门", medium: "中等", hard: "高难"};
const harborReasons = {unsupported_runtime: "该仓库语言暂无 Harbor 运行环境", no_changed_python_test: "缺少变更的 Python 测试", no_target_test_module: "缺少可收集的目标测试模块", snapshot_too_large: "仓库快照超出限制",
  node_no_behavioral_test: "没有支持的 Node 行为测试", node_external_dependency: "Node 测试需要外部依赖环境",
  node_missing_dependency: "本地 Git 缺少 Node 源码或依赖", node_unsupported_import: "Node 导入需要额外的模块解析配置",
  node_unsupported_dynamic_dependency: "Node 测试或源码需要文件系统或动态依赖",
  node_scope_too_large: "Node 测试依赖范围超过限制", node_no_import_of_changed_source: "测试未跟踪到变更源码",
  instruction_leak_or_missing_intent: "题面有答案泄露线索或缺少有效任务描述", duplicate_base_patch: "相同快照和补丁已打包",
  unsupported_snapshot_entry: "快照含不支持的文件类型", snapshot_contains_possible_secret: "快照含疑似密钥",
  package_or_patch_check_failed: "打包或补丁检查失败", invalid_task_structure: "目录结构校验失败",
  unsafe_snapshot_path: "不支持的快照路径", unsafe_test_path: "不支持的测试路径"};
let runs = [];
let currentPage = "workbench";
let detailKey = "";
let listKey = "";
let syncing = false;
let lastDatasets = "";

function element(tag, message, css) {
  const node = document.createElement(tag);
  if (message !== undefined) node.textContent = message;
  if (css) node.className = css;
  return node;
}

async function request(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

function updateForm() {
  const {source, location, ref} = form.elements;
  const demo = source.value === "demo";
  $("location-field").hidden = demo;
  location.required = !demo;
  location.disabled = demo;
  ref.disabled = demo;
  $("location-label").textContent = source.value === "remote" ? "HTTPS Git URL" : "本地仓库绝对路径";
  location.placeholder = source.value === "remote" ? "https://github.com/org/repo.git" : "D:\\work\\my-repo";
  const strategies = new FormData(form).getAll("strategies");
  const outputs = new FormData(form).getAll("outputs");
  $("generate-runner-field").hidden = !outputs.includes("harbor");
  $("generate-verify-field").hidden = !outputs.includes("harbor");
  $("generate-evidence-fields").hidden = !outputs.includes("harbor");
  const sources = {demo: "内置示例", local: "本地 Git", remote: "远程 Git"};
  drawMetadata($("config-summary"), [
    ["仓库来源", sources[source.value]],
    ["生成策略", strategies.map((value) => value === "commits" ? "提交记录" : "缺陷注入").join("、") || "未选择"],
    ["要求生成", form.elements.target_count.value || "未设置"],
    ["质量档", form.elements.quality_profile.value],
    ["过采样", form.elements.oversample.value],
    ["预估难度", levels[form.elements.difficulty.value] || "不限"],
    ["产物", outputs.map((value) => value === "sft" ? "SFT JSONL" : "Harbor 任务包").join("、") || "未选择"],
  ]);
}

function updateCleanForm() {
  const {input_id, input_path, recipe, evidence_path, baseline} = cleanForm.elements;
  const harbor = cleanForm.elements.input_format.value === "harbor";
  const harborMode = cleanForm.elements.harbor_mode.value;
  $("input-path-label").textContent = harbor ? "本地 Harbor 任务目录或 ZIP 绝对路径" : "本地 JSONL 绝对路径";
  $("jsonl-clean-fields").hidden = $("jsonl-clean-fields").disabled = harbor;
  $("harbor-clean-fields").hidden = $("harbor-clean-fields").disabled = !harbor;
  $("harbor-model-fields").hidden = $("harbor-model-fields").disabled = harborMode !== "calibrated";
  $("harbor-trust-field").hidden = harborMode === "format";
  $("harbor-evidence-field").hidden = harborMode === "format";
  cleanForm.elements.trust_harbor_tasks.required = harbor && harborMode !== "format";
  const local = !input_id.value;
  $("input-path-field").hidden = !local;
  input_path.required = local;
  input_path.disabled = !local;
  const calibrated = recipe.value === "calibrated";
  $("calibration-fields").hidden = !calibrated;
  evidence_path.required = calibrated;
  baseline.required = calibrated;
  const selected = input_id.selectedOptions[0];
  drawMetadata($("clean-summary"), [
    ["输入数据", selected?.textContent || "未选择"],
    ["清洗配方", harbor ? cleanForm.elements.harbor_mode.selectedOptions[0].textContent : calibrated ? "严格清洗" : "规则清洗"],
    ["产物", harbor ? "Harbor 任务包" : "SFT JSONL"],
  ]);
}

function showJob(operation) {
  const clean = operation !== "generate";
  const format = operation === "clean-harbor" ? "harbor" : "jsonl";
  if (clean && cleanForm.elements.input_format.value !== format) {
    cleanForm.elements.input_format.value = format;
    cleanForm.elements.input_path.value = "";
    drawDatasets(runs);
  }
  form.hidden = clean;
  cleanForm.hidden = !clean;
  $("show-generate").setAttribute("aria-pressed", String(!clean));
  $("show-clean-jsonl").setAttribute("aria-pressed", String(operation === "clean-jsonl"));
  $("show-clean-harbor").setAttribute("aria-pressed", String(operation === "clean-harbor"));
  $("generate-guide").hidden = clean;
  $("clean-guide").hidden = !clean;
  updateCleanForm();
}

function selectable(row, format) {
  if (row?.status !== "completed") return false;
  const jsonl = row.artifacts?.some((file) => ["generated.jsonl", "cleaned.jsonl"].includes(file.name) && file.bytes > 0)
    || (!row.config.operation && row.funnel[0]?.total > 0);
  const harbor = row.artifacts?.some((file) => ["harbor-candidates.zip", "harbor-cleaned.zip"].includes(file.name));
  return format === "harbor" ? harbor : format === "jsonl" ? jsonl : jsonl || harbor;
}

function drawDatasets(rows) {
  const select = $("input-dataset");
  const format = cleanForm.elements.input_format.value;
  const previous = select.value;
  const local = element("option", format === "harbor" ? "本地 Harbor 目录或 ZIP" : "本地 JSONL 文件");
  local.value = "";
  select.replaceChildren(local);
  for (const row of rows.filter((row) => selectable(row, format))) {
    const type = row.config.operation === "clean" ? "已清洗" : "原始候选";
    const option = element("option", `${row.config.name} · ${type} · ${row.id.slice(0, 8)}`);
    option.value = row.id;
    select.append(option);
  }
  if ([...select.options].some((option) => option.value === previous)) select.value = previous;
  updateCleanForm();
}

function status(value, run) {
  if (value === "completed" && Object.values(run?.report?.delivery || {}).some((item) => item.shortfall)) {
    return element("span", "未达标", "status shortfall");
  }
  return element("span", statuses[value] || value, `status ${value}`);
}

function metric(label, value) {
  const card = element("div", undefined, "metric");
  card.append(element("b", value), element("small", label));
  return card;
}

function heading(text) {
  return element("h3", text, "subhead");
}

const types = {raw: "原始候选", clean: "清洗数据", legacy: "历史导出"};
const kinds = {code_edit: "提交记录", bug_fix: "缺陷注入", imported_sft: "导入对话"};
const harborLevels = {format: "格式校验通过", grader: "评测器校验通过", calibrated: "基准模型难度校验通过"};
const artifactLabels = {
  "train.jsonl": ["训练集", "交给微调训练器的对话样本"],
  "val.jsonl": ["验证集", "供训练评估使用，与训练集按来源提交分组"],
  "harbor-candidates.zip": ["Harbor 候选任务包", "包含运行环境、测试、参考解和任务说明"],
  "harbor-rl-train.zip": ["Harbor RL 训练包", "仅包含通过 Docker 证据、难度筛查及训练划分的入选任务"],
  "harbor-cleaned.zip": ["清洗后 Harbor 任务包", "包含通过本次所选校验级别的任务"],
  "generated.jsonl": ["原始候选", "用于重新清洗和追溯样本来源"],
  "cleaned.jsonl": ["清洗后样本", "保留内部结构和清洗结果，可再次清洗"],
  "dropped.jsonl": ["淘汰记录", "记录未保留样本的原因"],
  "report.json": ["运行报告", "记录各阶段计数及输出结果"],
  "dataset_card.json": ["数据集说明", "记录 SFT 格式与样本统计"],
  "harbor-summary.json": ["Harbor 校验明细", "记录每个任务的校验结果和淘汰原因"],
};
const dateFormat = new Intl.DateTimeFormat("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});

function dataType(run) {
  if (run.config.operation === "generate") return "raw";
  return run.config.operation === "clean" ? "clean" : "legacy";
}

function drawMetadata(container, pairs) {
  container.replaceChildren();
  for (const [key, value] of pairs) {
    if (value === undefined || value === null || value === "") continue;
    const row = element("div");
    row.append(element("dt", key), element("dd", value));
    container.append(row);
  }
}

function dataRows() {
  return runs.filter((row) => ["completed", "failed"].includes(row.status));
}

function outputInfo(run) {
  const exports = run.report?.exports || {};
  const sft = exports.sft_jsonl;
  const harbor = exports.harbor_cleaned || exports.harbor_candidates;
  const requested = run.config.input_format === "harbor" ? ["harbor"] : run.config.outputs || [];
  const last = (run.report?.funnel || run.funnel || []).at(-1);
  return {sft, harbor, candidateTasks: exports.harbor_candidates?.num_tasks, rlTasks: exports.harbor_candidates?.num_rl ?? 0,
    cleanedTasks: exports.harbor_cleaned?.num_tasks, requested,
    train: sft?.num_train ?? 0, validation: sft?.num_val ?? 0,
    tasks: harbor?.num_tasks ?? 0, raw: run.config.operation === "generate" ? run.report?.count ?? last?.alive : undefined,
    cleaned: run.config.operation === "clean" && run.config.input_format !== "harbor" ? last?.alive : undefined};
}

function outputLine(run) {
  const info = outputInfo(run);
  if (run.status === "failed") return "运行失败";
  if (run.report?.delivery) {
    return Object.entries(run.report.delivery).map(([kind, result]) =>
      `${kind === "sft" ? "SFT" : "Harbor"} ${result.delivered} / ${result.target} 已交付`).join(" · ");
  }
  const values = [];
  if (info.sft || info.requested.includes("sft")) values.push(`SFT ${info.train} 条`);
  if (info.harbor || info.requested.includes("harbor")) values.push(`Harbor 正式训练 ${info.rlTasks} 个`);
  return values.join(" · ") || "无训练产物";
}

function hasTrainingOutput(run) {
  if (run.report?.delivery) return Object.values(run.report.delivery).some((result) => result.delivered > 0);
  const {train, rlTasks} = outputInfo(run);
  return train > 0 || rlTasks > 0;
}

function hasDatasetIssues(run) {
  return Boolean(outputProblem(run) || issueGroups(run).length);
}

function matchesDatasetFilter(run, filter) {
  if (filter === "has-output") return hasTrainingOutput(run);
  if (filter === "has-issues") return hasDatasetIssues(run);
  return dataType(run) === filter;
}

function issueGroups(run) {
  const {harbor} = outputInfo(run);
  return [
    ["Harbor 打包跳过", harbor?.skipped, harborReasons],
    [run.config.operation === "generate" ? "生成质量筛选" : "清洗淘汰", run.report?.drop_reasons, {
      "dedup:exact": "相同样本重复", "harbor_grader:invalid_trial": "试验无有效结果",
      "harbor_grader:no_stable_f2p_p2p": "没有稳定的 F2P/P2P 测试",
      "harbor_grader:test_evidence_not_available": "任务包未提供测试级证据",
      "harbor_difficulty:outside_range": "基准模型通过率不在目标区间",
    }],
    ["提交未入选", run.report?.skipped_commits, commitReasons],
  ].filter(([, counts]) => Object.keys(counts || {}).length);
}

function outputProblem(run) {
  const {sft, harbor, requested, train, tasks} = outputInfo(run);
  if (run.status === "failed") return run.error || "运行失败，未形成产物。";
  if (run.report?.legacy_harbor_run && !run.report.exports?.harbor_candidates?.num_rl) {
    const count = run.report.exports?.harbor_candidates?.num_tasks || 0;
    const runtime = run.report.harbor_verification?.status === "runtime_unavailable"
      ? "当次运行环境不可用。" : "";
    return `旧版作业只留下 ${count} 个 Harbor 候选，正式训练集 0 个。${runtime}请重启工作台后按正式交付配置重新提交。`;
  }
  if (run.report?.delivery) {
    const shortages = Object.entries(run.report.delivery).filter(([, result]) => result.shortfall > 0)
      .map(([kind, result]) => `${kind === "sft" ? "SFT" : "Harbor"} 合格 ${result.qualified} / ${result.target}，还差 ${result.shortfall}`)
    if (shortages.length && run.report.harbor_verification?.status === "runtime_unavailable") {
      shortages.push("本机缺少 Docker");
    }
    return shortages.join("；");
  }
  const messages = [];
  const verification = run.report?.harbor_verification;
  if (verification?.status === "runtime_unavailable") messages.push("当前工作台没有可用的 Docker，未完成动态验收");
  if (verification?.status === "runtime_failed") messages.push("动态验收环境启动失败");
  if (verification?.status === "no_verified_tasks") messages.push("未有任务通过动态验收");
  if ((sft || requested.includes("sft")) && !train) messages.push("未生成 SFT 训练集");
  if ((harbor || requested.includes("harbor")) && !tasks) messages.push("未生成 Harbor 任务包");
  if (!sft && !harbor && !requested.length) messages.push("运行记录没有训练导出");
  if (tasks && (harbor.verification === "static-only" || harbor.level === "format" ||
      (!harbor.level && harbor.verification !== "docker-evidence"))) messages.push("Harbor 尚未通过动态评测");
  if (harbor?.verification === "docker-evidence" && tasks && !harbor.num_rl) messages.push("没有任务进入 RL 训练包");
  if (tasks && harbor.level === "grader") messages.push("Harbor 尚未标定基准模型难度");
  return messages.join("。");
}

function drawList(rows, selected, page) {
  const data = page === "datasets";
  const title = data ? "数据集" : "任务";
  const count = $(data ? "dataset-count" : "run-count");
  const container = $(data ? "dataset-list" : "run-list");
  count.textContent = `${rows.length} 个`;
  if (!rows.length) {
    container.replaceChildren(element("p", `没有符合条件的${title}。`, "empty"));
    return;
  }
  const list = element("ul", undefined, "record-list");
  for (const row of rows) {
    const li = element("li");
    const link = element("a", undefined, "record");
    link.href = `#${page}/${row.id}`;
    if (row.id === selected) link.setAttribute("aria-current", "true");
    const text = element("span", undefined, "record-name");
    const operation = row.config.operation === "clean" ? "清洗" : "生成";
    const stage = row.funnel?.at(-1)?.stage;
    const type = dataType(row);
    const detail = data || row.status === "completed" ? outputLine(row) :
      [operation, row.status === "running" && stage ? stages[stage] || stage : ""].filter(Boolean).join(" · ");
    text.append(element("strong", row.config.name),
      element("small", `${detail} · ${dateFormat.format(new Date(row.created))}`));
    const badge = data && row.status !== "failed" && !outputProblem(row)
      ? element("span", types[type], `type-badge ${type}`) : status(row.status, row);
    link.append(text, badge);
    li.append(link);
    list.append(li);
  }
  container.replaceChildren(list);
}

function appendReasons(container, title, counts, names = {}) {
  const entries = Object.entries(counts || {});
  if (!entries.length) return;
  container.append(heading(title));
  const list = element("ul", undefined, "funnel");
  for (const [reason, count] of entries) {
    const line = element("li");
    line.append(element("span", names[reason] || reason), element("b", count));
    list.append(line);
  }
  container.append(list);
}

const commitReasons = {
  commit_message: "提交说明不符合筛选条件", too_many_files: "变更文件过多",
  unsupported_changes: "包含未支持的文件或变更", source_scope: "缺少已有源码或源码范围过大",
  unsupported_patch: "补丁过大或格式不支持", blob_budget: "文件不可读或超过大小限制",
  harbor_no_supported_tests: "缺少受支持的 Harbor 评测测试",
  git_object_unavailable: "本地 Git 对象不可用", dataset_budget: "已达到历史候选数据大小上限",
  invalid_source: "源码解析失败", no_source_delta: "无有效源码变更",
  difficulty: "难度不匹配", no_regression_evidence: "缺少回归证据",
};

function appendDatasetIssues(body, run) {
  const message = outputProblem(run);
  if (!message) return;
  const panel = element("section", undefined, "dataset-issues");
  panel.append(element("p", message, run.status === "failed" ? "error" : "issue-summary"));
  body.append(panel);
}

function appendOutputSummary(body, run) {
  if (!run.report && run.status !== "failed") return;
  const {requested, sft, harbor, candidateTasks, cleanedTasks} = outputInfo(run);
  const cards = element("div", undefined, "output-grid");
  function card(title, value, description, ready) {
    const item = element("section", undefined, "output-card");
    item.append(element("h3", title), element("strong", value, ready ? "" : "output-empty"),
      element("p", description));
    cards.append(item);
  }
  if (run.report?.delivery) {
    for (const [kind, result] of Object.entries(run.report.delivery)) {
      card(kind === "sft" ? "SFT 训练集" : "Harbor 训练集", `${result.delivered} / ${result.target} 已交付`,
        result.shortfall ? "待达到目标数量" : "已达到目标数量", result.delivered > 0);
    }
    body.append(cards);
    return;
  }
  if (sft || requested.includes("sft")) {
    card("SFT JSONL", sft?.num_train ? `${sft.num_train} 条训练样本` : "未产出训练样本",
      sft?.num_val ? `另有 ${sft.num_val} 条独立验证样本` : sft?.num_train
        ? run.config.operation === "generate" ? "由原始候选直接导出，可另行清洗" : "训练入口为 train.jsonl"
        : "可在本次运行中查看候选或淘汰原因。",
      Boolean(sft?.num_train));
  }
  if (run.config.operation === "generate" && (harbor || requested.includes("harbor"))) {
    const count = outputInfo(run).rlTasks;
    card("Harbor 训练集", `${count} 个已交付`,
      count ? "已通过训练准入" : "历史候选与报告可在过程文件中查看", count > 0);
  } else if (harbor || requested.includes("harbor")) {
    if (candidateTasks && Number.isInteger(cleanedTasks)) {
      card("Harbor 任务包", `${candidateTasks} 个候选 · ${cleanedTasks} 个通过动态验收`,
        cleanedTasks ? "通过验收的任务另存为清洗后 Harbor 包" : "候选包已保存，动态验收未保留任务。",
        cleanedTasks > 0);
    } else card("Harbor 任务包", harbor?.num_tasks ? `${harbor.num_tasks} 个任务` : "未产出 Harbor 任务",
      harbor?.num_tasks ? (harborLevels[harbor.level] || "已打包，等待评测器和难度校验") +
        (harbor.num_f2p_p2p ? ` · ${harbor.num_f2p_p2p} 个有 F2P/P2P 证据` : "") :
        "查看 Harbor 跳过原因或清洗明细。", Boolean(harbor?.num_tasks));
  }
  if (cards.childElementCount) body.append(cards);
}

function drawResult(run) {
  const body = $("result-body");
  body.replaceChildren();
  $("run-status").replaceChildren();
  if (!run) {
    $("result-title").textContent = "选择一条运行查看详情";
    body.append(element("p", "选择左侧任务查看处理详情。", "empty"));
    return;
  }
  $("result-title").textContent = run.config.name;
  $("run-status").append(status(run.status, run));
  body.append(element("p", `任务 ID · ${run.id} · ${dateFormat.format(new Date(run.created))}`, "revision"));
  if (run.commit) body.append(element("p", `Git 快照 · ${run.commit}`, "revision"));
  if (run.report?.target != null) {
    const reason = {target_met: "已达到目标", supply_exhausted: "候选供给耗尽", max_rounds: "达到最大补轮次数"}[run.report.stop_reason] || "";
    body.append(element("p", `要求生成 ${run.report.target} 条 · 最终生成 ${run.report.delivered} 条${reason ? " · " + reason : ""}`,
      run.report.target_met === false ? "issue-summary" : "revision"));
  }
  if (run.error) body.append(element("p", run.error, "error"));
  const total = run.funnel[0]?.total ?? "—";
  const kept = run.funnel.at(-1)?.alive ?? "—";
  const metrics = element("div", undefined, "metrics");
  if (run.config.operation === "generate") {
    metrics.append(metric("原始候选", total), metric("提交记录", run.report?.kinds?.code_edit ?? "—"),
      metric("缺陷注入", run.report?.kinds?.bug_fix ?? "—"));
  } else {
    metrics.append(metric("输入样本", total), metric("清洗后保留", kept),
      metric("淘汰样本", typeof kept === "number" ? total - kept : "—"));
  }
  appendOutputSummary(body, run);
  body.append(metrics);
  if (run.funnel.length) {
    body.append(heading(run.config.operation === "generate" ? "生成进度" : "清洗漏斗"));
    const list = element("ul", undefined, "funnel");
    for (const stage of run.funnel) {
      const li = element("li");
      const name = stages[stage.stage] || stage.stage;
      const bar = element("progress");
      bar.max = stage.total || 1;
      bar.value = stage.alive;
      bar.setAttribute("aria-label", name);
      const duration = typeof stage.seconds === "number" ? ` · ${stage.seconds.toFixed(1)} s` : "";
      li.append(element("span", name), element("span", `${stage.alive} / ${stage.total}${duration}`), bar);
      list.append(li);
    }
    body.append(list);
  }
  if (run.status === "queued" || run.status === "running") {
    body.append(element("p", run.status === "queued" ? "等待工作进程领取任务。" :
      "提交阶段结果后，此处会自动更新。", "result-note"));
  }
  const diagnostic = element("details", undefined, "diagnostics");
  diagnostic.append(element("summary", "筛选与诊断"));
  appendReasons(diagnostic, "Harbor 跳过原因", run.report?.exports?.harbor_candidates?.skipped, harborReasons);
  appendReasons(diagnostic, "未进入 Harbor RL 训练集", run.report?.exports?.harbor_candidates?.rl_exclusions, {
    static_only: "仅通过静态打包", difficulty_not_measured: "未启用难度筛查",
    insufficient_trials: "有效难度试验不足", budget_exhausted: "难度筛查预算耗尽",
    runner_unavailable: "动态运行环境不可用", missing_test_evidence: "缺少 F2P/P2P 测试证据",
    insufficient_controls: "空解或参考解对照次数不足", instruction_quality: "题面未通过质量检查",
    validation_split: "划入验证集", "model_route:sft_only": "基准模型全部解决，仅适合 SFT",
    "model_route:reserve": "基准模型未完整解决，进入储备",
  });
  appendReasons(diagnostic, "预估难度分布", run.report?.difficulties, levels);
  appendReasons(diagnostic, "样本语言", run.report?.languages);
  appendReasons(diagnostic, "提交跳过原因", run.report?.skipped_commits, commitReasons);
  appendReasons(diagnostic, "合成缺陷算子", run.report?.mutation_operators, {
    comparison_boundary: "比较边界", arithmetic_operator: "算术运算符", integer_offset: "整数偏移",
  });
  appendReasons(diagnostic, "样本的模型辅助状态", run.report?.generation_model, {
    disabled: "使用规则", used: "采用模型建议", budget_exhausted: "未调用或已停止调用",
    invalid_output: "返回无效，使用规则", input_skipped: "跳过发送，使用规则",
    service_error: "服务异常，使用规则",
  });
  appendReasons(diagnostic, run.config.operation === "generate" ? "生成质量筛选原因" : "清洗淘汰原因", run.report?.drop_reasons, {
    "harbor_grader:test_evidence_not_available": "任务包未提供测试级证据",
    "harbor_grader:no_stable_f2p_p2p": "重复对照未获得稳定的 F2P/P2P 测试",
    "harbor_grader:test_manifest_mismatch": "实际测试 ID 与已封存清单不符",
    "harbor_grader:frozen_manifest_failed": "封存后复跑未通过",
  });
  appendReasons(diagnostic, "模型质量调用", run.report?.generation_quality?.calls,
    {draft: "生成题面", review: "独立复核", repair: "修订题面"});
  appendReasons(diagnostic, "质量准入结果", run.report?.generation_quality?.decisions,
    {static_pass: "静态检查通过", model_pass: "模型复核通过", budget_exhausted: "模型预算耗尽",
      service_error: "模型请求失败", service_unavailable: "模型服务暂不可用", model_rejected: "模型复核未通过"});
  appendReasons(diagnostic, "Harbor 动态验收淘汰", run.report?.harbor_verification?.drop_reasons);
  if (diagnostic.childElementCount > 1) {
    diagnostic.open = kept === 0 || run.report?.exports?.harbor_candidates?.num_tasks === 0;
    body.append(diagnostic);
  }
  if (run.status === "completed" && run.config.operation === "generate" && total === 0) {
    body.append(element("p", "没有候选符合当前设置。可提高处理上限或选择其他预估难度。", "result-note"));
  }
  if (dataRows().some((dataset) => dataset.id === run.id)) {
    body.append(action("查看数据与产物", `#datasets/${run.id}`));
  }
}

function action(label, href) {
  const link = element("a", label, "quiet-button dataset-action");
  link.href = href;
  return link;
}

function drawDataset(run) {
  const body = $("dataset-body");
  const title = $("dataset-title");
  $("dataset-type").replaceChildren();
  body.replaceChildren();
  if (!run) {
    title.textContent = "数据集详情";
    body.append(element("p", "选择一个数据集查看版本信息和文件。", "empty"));
    return;
  }
  title.textContent = run.config.name;
  const type = dataType(run);
  $("dataset-type").append(element("span", types[type], `type-badge ${type}`));
  appendOutputSummary(body, run);
  appendDatasetIssues(body, run);
  const metadata = element("dl", undefined, "metadata");
  const input = runs.find((row) => row.id === run.config.input_id);
  drawMetadata(metadata, [
    ["运行 ID", run.id], ["Git 提交", run.commit],
    ["来源", input?.config.name || run.config.input_id || run.config.input_path ||
      (run.config.source === "demo" ? "内置示例仓库" : run.config.location)],
    ["数据集 SHA-256", run.report?.dataset_sha256], ["输入 SHA-256", run.report?.input_sha256],
  ]);
  const buttons = element("div", undefined, "actions");
  buttons.append(action("查看关联运行", `#history/${run.id}`));
  if (input && dataRows().some((row) => row.id === input.id)) {
    buttons.append(action("查看来源数据", `#datasets/${input.id}`));
  }
  body.append(buttons);
  appendArtifacts(body, run);
  const lineage = element("details", undefined, "diagnostics");
  lineage.append(element("summary", "来源与数据摘要"), metadata);
  appendReasons(lineage, "预估难度", run.report?.difficulties, levels);
  appendReasons(lineage, "任务类型", run.report?.kinds || run.report?.exports?.sft_jsonl?.kinds, kinds);
  body.append(lineage);
}

function locationRow(path, label) {
  const row = element("div", undefined, "file-location");
  const code = element("code", path);
  const copy = element("button", "复制路径", "quiet-button");
  const notice = element("span", undefined, "path-notice");
  notice.setAttribute("role", "status");
  copy.type = "button";
  copy.setAttribute("aria-label", `复制${label}路径`);
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(path);
      notice.textContent = "已复制";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      notice.textContent = "已选中，请手动复制";
    }
  });
  row.append(code, copy, notice);
  return row;
}

function appendArtifacts(body, run) {
  const primary = element("ul", undefined, "artifacts primary-artifacts");
  const supporting = element("ul", undefined, "artifacts");
  const viewer = element("section", undefined, "viewer");
  viewer.tabIndex = -1;
  viewer.setAttribute("aria-label", "产物预览");
  const controls = element("div", undefined, "viewer-controls");
  const preview = element("pre", undefined, "preview");
  const taskList = element("div", undefined, "task-preview-list");
  taskList.hidden = true;
  const previewTitle = element("strong");
  const previous = element("button", "上一条", "quiet-button");
  const next = element("button", "下一条", "quiet-button");
  const position = element("span");
  previous.type = next.type = "button";
  const close = element("button", "关闭预览", "quiet-button");
  close.type = "button";
  const stepper = element("div", undefined, "preview-nav");
  stepper.append(previous, position, next);
  controls.append(previewTitle, stepper, close);
  viewer.append(controls, taskList, preview);
  viewer.hidden = true;
  const root = `/api/runs/${run.id}`;
  let rows = [];
  let index = 0;
  let jsonl = false;
  let requestNumber = 0;
  let taskRequest = 0;
  let previewTrigger;
  close.addEventListener("click", () => {
    requestNumber++;
    viewer.hidden = true;
    previewTrigger?.focus();
  });
  function showRow() {
    previous.disabled = index <= 0;
    next.disabled = index >= rows.length - 1;
    position.textContent = rows.length ? `${index + 1} / ${rows.length}` : "0 / 0";
    stepper.hidden = !jsonl;
    preview.textContent = rows.length ? JSON.stringify(rows[index], null, 2) : "文件中没有样本。";
    preview.scrollTop = 0;
  }
  function showHarborTasks(data, endpoint, current) {
    taskList.hidden = false;
    taskList.replaceChildren(element("p", data.task_count > data.tasks.length
      ? `共 ${data.task_count} 个任务，显示前 ${data.tasks.length} 个` : `共 ${data.task_count} 个任务`));
    const buttons = element("div", undefined, "task-preview-buttons");
    for (const name of data.tasks) {
      const button = element("button", name, "quiet-button");
      button.type = "button";
      button.setAttribute("aria-pressed", "false");
      button.addEventListener("click", async () => {
        const selected = ++taskRequest;
        for (const peer of buttons.children) peer.setAttribute("aria-pressed", String(peer === button));
        preview.textContent = "加载任务说明…";
        try {
          const task = await request(`${endpoint}?task=${encodeURIComponent(name)}`);
          if (current !== requestNumber || selected !== taskRequest) return;
          preview.textContent = task.instruction + (task.truncated ? "\n\n（预览到此为止）" : "");
          preview.scrollTop = 0;
        } catch (error) {
          if (current === requestNumber && selected === taskRequest) preview.textContent = error.message;
        }
      });
      buttons.append(button);
    }
    taskList.append(buttons);
    preview.textContent = data.tasks.length ? "选择一个任务查看说明。" : "包内没有可预览的任务。";
  }
  previous.addEventListener("click", () => { if (index > 0) { index--; showRow(); } });
  next.addEventListener("click", () => { if (index < rows.length - 1) { index++; showRow(); } });
  const info = outputInfo(run);
  const fileCounts = {"train.jsonl": info.sft?.num_train, "val.jsonl": info.sft?.num_val,
    "harbor-candidates.zip": info.candidateTasks, "harbor-cleaned.zip": info.cleanedTasks, "harbor-rl-train.zip": info.rlTasks,
    "generated.jsonl": info.raw, "cleaned.jsonl": info.cleaned};
  for (const artifact of run.artifacts || []) {
    const li = element("li");
    const [title, purpose] = artifactLabels[artifact.name] || [artifact.name, ""];
    const label = element("div", undefined, "artifact-name");
    const size = artifact.bytes < 1024 ? `${artifact.bytes} B` :
      artifact.bytes < 1024 ** 2 ? `${(artifact.bytes / 1024).toFixed(1)} KB` :
      `${(artifact.bytes / 1024 ** 2).toFixed(1)} MB`;
    const buttons = element("div", undefined, "file-actions");
    const download = element("a", "下载", "quiet-button");
    download.href = `${root}/files/${artifact.name}`;
    download.setAttribute("aria-label", `下载 ${artifact.name}`);
    if (/(?:\.jsonl?|\.zip)$/.test(artifact.name)) {
      const button = element("button", title, "artifact-open");
      button.type = "button";
      button.setAttribute("aria-label", `预览 ${artifact.name}`);
      button.addEventListener("click", async () => {
        const current = ++requestNumber;
        jsonl = artifact.name.endsWith(".jsonl");
        const zip = artifact.name.endsWith(".zip");
        previewTrigger = button;
        viewer.hidden = false;
        stepper.hidden = true;
        taskList.hidden = true;
        previewTitle.textContent = `${artifact.name}${jsonl ? " · 最多 10 条样本" : zip ? " · 任务目录" : ""}`;
        preview.textContent = "加载预览…";
        viewer.scrollIntoView({block: "nearest"});
        viewer.focus({preventScroll: true});
        try {
          const endpoint = `${root}/preview/${artifact.name}`;
          const data = await request(endpoint);
          if (current !== requestNumber) return;
          if (zip) {
            showHarborTasks(data, endpoint, current);
            return;
          }
          rows = jsonl ? data : [data];
          index = 0;
          showRow();
        } catch (error) {
          if (current === requestNumber) preview.textContent = error.message;
        }
      });
      label.append(button);
    } else label.append(element("strong", title));
    const quantity = Number.isInteger(fileCounts[artifact.name]) ?
      ` · ${fileCounts[artifact.name]} ${artifact.name.endsWith(".zip") ? "个任务" : "条"}` : "";
    label.append(element("small", `${artifact.name}${quantity} · ${size}`));
    if (purpose) label.append(element("p", purpose));
    buttons.append(download);
    const top = element("div", undefined, "artifact-top");
    top.append(label, buttons);
    li.append(top);
    if (artifact.path) li.append(locationRow(artifact.path, title));
    const main = ["train.jsonl", "val.jsonl", "harbor-rl-train.zip", "harbor-cleaned.zip"].includes(artifact.name);
    (main ? primary : supporting).append(li);
  }
  body.append(heading("产物与位置"));
  if (primary.childElementCount) body.append(primary);
  else body.append(element("p", "本次运行没有训练文件或 Harbor 任务包。", "empty"));
  body.append(viewer);
  if (supporting.childElementCount) {
    const details = element("details", undefined, "supporting-artifacts");
    details.append(element("summary", "过程文件与报告"), supporting);
    body.append(details);
  }
  if (run.directory) {
    const directory = element("details", undefined, "artifact-directory");
    directory.append(element("summary", "本地运行目录"), locationRow(run.directory, "运行目录"));
    body.append(directory);
  }
}

function renderPage() {
  let [page, id] = location.hash.slice(1).split("/");
  if (page === "results") page = "datasets";
  if (!["workbench", "history", "datasets"].includes(page)) page = "workbench";
  const changed = currentPage !== page;
  currentPage = page;
  for (const link of document.querySelectorAll(".nav-item")) {
    const active = link.dataset.page === page;
    $(`page-${link.dataset.page}`).hidden = !active;
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (changed) {
    window.scrollTo(0, 0);
    const heading = $(`page-${page}`).querySelector("h1");
    heading.tabIndex = -1;
    heading.focus({preventScroll: true});
  }
  const running = runs.filter((row) => ["running", "queued"].includes(row.status)).length;
  $("active-count").hidden = !running;
  $("active-count").textContent = running;
  const datasetVersion = JSON.stringify(runs.filter((row) => selectable(row)).map((row) => row.id));
  if (datasetVersion !== lastDatasets) {
    drawDatasets(runs);
    lastDatasets = datasetVersion;
  }
  if (page === "workbench") return;
  const data = page === "datasets";
  const key = data ? "dataset" : "run";
  const records = data ? dataRows() : runs;
  const search = $(`${key}-search`).value.trim().toLowerCase();
  const filter = $(`${key}-filter`).value;
  const filtered = records.filter((row) =>
    (!filter || (data ? matchesDatasetFilter(row, filter) : row.status === filter)) &&
    (!search || row.config.name.toLowerCase().includes(search) || row.id.includes(search)));
  const record = (id && records.find((row) => row.id === id)) || filtered[0];
  const visible = JSON.stringify([page, record?.id, filtered.map((row) =>
    [row.id, row.status, row.funnel?.at(-1)?.stage, row.config.name]), records.length, running]);
  if (visible !== listKey) {
    drawList(filtered, record?.id, page);
    if (data) {
      $("dataset-stats").replaceChildren(metric("产出记录", records.length),
        metric("有训练产物", records.filter(hasTrainingOutput).length),
        metric("有问题或待验收", records.filter(hasDatasetIssues).length));
    } else {
      $("history-stats").replaceChildren(metric("全部任务", records.length), metric("进行中 / 排队", running),
        metric("已完成", records.filter((row) => row.status === "completed").length),
        metric("失败", records.filter((row) => row.status === "failed").length));
    }
    listKey = visible;
  }
  const detail = JSON.stringify([page, record]);
  if (detail !== detailKey) {
    if (data) drawDataset(record);
    else drawResult(record);
    detailKey = detail;
  }
}

async function refresh() {
  if (syncing) return;
  syncing = true;
  try {
    const nextRuns = await request("/api/runs");
    if (Array.isArray(nextRuns)) runs = nextRuns;
    $("sync-error").hidden = true;
    $("connection").classList.remove("offline");
    $("connection").lastElementChild.textContent = "本地工作区";
  } catch (error) {
    $("sync-error").textContent = `无法读取运行记录。 ${error.message}`;
    $("sync-error").hidden = false;
    $("connection").classList.add("offline");
    $("connection").lastElementChild.textContent = "连接中断";
  } finally {
    syncing = false;
    renderPage();
  }
}

async function submitJob(jobForm, errorId, body) {
  const submit = jobForm.querySelector('button[type="submit"]');
  submit.disabled = true;
  $(errorId).hidden = true;
  try {
    if (body.operation === "generate") {
      const capabilities = await request("/api/capabilities").catch(() => null);
      if (capabilities?.generation_api !== 3) {
        throw new Error("当前工作台后端不是正式交付版本，请停止旧进程、重启新版并刷新页面。");
      }
    }
    const run = await request("/api/runs", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)});
    runs = [run, ...runs.filter((row) => row.id !== run.id)];
    $("run-search").value = "";
    $("run-filter").value = "";
    location.hash = `#history/${run.id}`;
    renderPage();
    await refresh();
  } catch (error) {
    $(errorId).textContent = error.message;
    $(errorId).hidden = false;
  } finally {
    submit.disabled = false;
  }
}

form.addEventListener("change", updateForm);
form.addEventListener("submit", (event) => {
  event.preventDefault();
  const data = new FormData(form);
  submitJob(form, "form-error", {operation: "generate", generation_api: 3, name: data.get("name"), source: data.get("source"),
    location: data.get("location") || "", ref: data.get("ref") || "HEAD",
    target_count: Number(data.get("target_count")),
    oversample: Number(data.get("oversample") || 1.8), max_rounds: Number(data.get("max_rounds") || 3),
    quality_profile: data.get("quality_profile"),
    strategies: data.getAll("strategies"), difficulty: data.get("difficulty"),
    outputs: data.getAll("outputs"), runner: data.get("runner"),
    verify_harbor: data.has("verify_harbor"),
    evidence_mode: data.get("quality_profile") === "static" ? "static"
      : (data.has("verify_harbor") ? "docker" : "static"),
    evidence_trials: Number(data.get("evidence_trials") || 2),
    screen_difficulty: data.has("screen_difficulty"),
    screen_k: Number(data.get("screen_k") || 3),
    extra_extensions: data.get("extra_extensions"),
    generator_model: data.get("generator_model"), generator_url: data.get("generator_url"),
    generator_env: data.get("generator_env"), model_budget: Number(data.get("model_budget")),
    default_model: data.get("default_model"), default_url: data.get("default_url"),
    default_env: data.get("default_env"), allow_default_input: data.has("allow_default_input"),
    allow_generator_input: data.has("allow_generator_input")});
});

cleanForm.addEventListener("change", updateCleanForm);
cleanForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const data = new FormData(cleanForm);
  const input = {operation: "clean", name: data.get("name"), input_format: data.get("input_format"),
    input_id: data.get("input_id") || null, input_path: data.get("input_path")};
  if (input.input_format === "harbor") {
    const mode = data.get("harbor_mode");
    const calibrated = mode === "calibrated";
    submitJob(cleanForm, "clean-error", {...input, harbor_mode: mode,
      trust_harbor_tasks: data.has("trust_harbor_tasks"), harbor_agent: data.get("harbor_agent"),
      require_test_evidence: data.has("require_test_evidence"),
      harbor_model: data.get("harbor_model"), harbor_attempts: calibrated ? Number(data.get("harbor_attempts")) : 5,
      min_rate: calibrated ? Number(data.get("harbor_min_rate")) : .2,
      max_rate: calibrated ? Number(data.get("harbor_max_rate")) : .8});
    return;
  }
  const strict = data.get("recipe") === "calibrated";
  submitJob(cleanForm, "clean-error", {...input,
    recipe: data.get("recipe"), evidence_path: strict ? data.get("evidence_path") : null,
    baseline: strict ? data.get("baseline") : "", min_rate: strict ? Number(data.get("min_rate")) : .2,
    max_rate: strict ? Number(data.get("max_rate")) : .8, min_attempts: strict ? Number(data.get("min_attempts")) : 5,
    benchmark_path: data.get("benchmark_path"), near_dedup: data.has("near_dedup"),
    outputs: data.getAll("outputs"),
    evidence: data.has("clean_reverify") ? {mode: "docker", trials: 2, canaries: true} : {mode: "static"},
    quality_profile: data.has("clean_reverify") ? "standard" : "static",
    judge_model: data.get("judge_model"), judge_url: data.get("judge_url"),
    judge_env: data.get("judge_env"), allow_model_input: data.has("allow_model_input")});
});

$("show-generate").addEventListener("click", () => showJob("generate"));
$("show-clean-jsonl").addEventListener("click", () => showJob("clean-jsonl"));
$("show-clean-harbor").addEventListener("click", () => showJob("clean-harbor"));

window.addEventListener("hashchange", renderPage);
function applyListFilter() {
  if (location.hash.includes("/")) history.replaceState(null, "", `#${currentPage}`);
  renderPage();
}
for (const name of ["run-search", "dataset-search"]) $(name).addEventListener("input", applyListFilter);
for (const name of ["run-filter", "dataset-filter"]) $(name).addEventListener("change", applyListFilter);
$("refresh").addEventListener("click", refresh);
updateForm();
updateCleanForm();
renderPage();
refresh();
setInterval(refresh, 1800);
