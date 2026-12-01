# repo-datagen

## 本地数据集工作台

需要 Python 3.11+、Git 和 PyYAML。在 PowerShell 中进入本项目后运行：

```powershell
python -m pip install PyYAML
$env:PYTHONPATH = "src"
python -m datagen.workbench
```

完整安装本项目后也可运行 `datagen-workbench`。打开 [本地工作台](http://127.0.0.1:8765)，先「生成数据集」，再单独发起「清洗数据集」。默认路径为启动目录下的 `workbench-runs/<运行 ID>/`，可通过 `--data-dir` 修改。

界面分为「生成工作台」「运行历史」「数据与产物」。生成、清洗 JSONL、清洗 Harbor 都从生成工作台发起；清洗页面按输入格式列出可用数据集。在工作台提交任务后自动进入运行历史。数据与产物按运行展示 SFT 条数、Harbor 任务数、筛选原因和待完成的验收，零产出和失败记录也可查看。点击文件名可预览 JSONL 前十条，或在 Harbor ZIP 中选择一个任务查看说明。每个文件提供下载和可复制的本机路径，运行目录、原始候选和报告可展开查看。

生成表单的「最终交付数量」适用于每种所选格式，SFT 验证集另计。生成器会扩大候选池，再按现有质量门槛筛选；仓库或模型预算耗尽时，在运行记录说明缺口。达到数量的格式才显示正式训练文件。正式 Harbor 训练包解压后只有 Harbor 任务目录，报告和候选另存。正式 Harbor 交付需要 Docker 证据与模型难度筛查。

更新后请停止旧工作台进程，重新启动并刷新页面。HTTP 生成请求需要回传 `GET /api/capabilities` 提供的 `generation_api`，并提交 `target_count`。正式 Harbor 作业在扫描前检查 Docker 服务和 Linux 容器模式。启用 OpenAI 难度筛查时还会检查凭据是否已加载。运行详情会区分打包失败和正式 RL 准入失败。

工作台的生成与清洗是两个独立作业。生成基于固定的 Git 快照，用提交记录和缺陷注入策略构造候选，保存 `generated.jsonl` 并导出勾选的格式。直接导出的 SFT 适合先查看样本；发布训练版本前，可从候选再发起 JSONL 清洗。Harbor 任务包也可独立清洗，逐级校验目录结构、评测器和基准模型通过率。清洗写入新的运行目录，并记录来源版本。

### 工作台的数据流与质量边界

| 步骤 | 操作与结果 |
| --- | --- |
| 生成 | 冻结 Git SHA → 提取完整支持的源码变更或构造缺陷 → 估算难度 → 保存原始候选。提交回放覆盖 JS/TS（含 JSX/TSX）、Rust、Go、Python、Java、C/C++ 等源码，以及受支持的文本依赖配置。相同来源、提交、策略、题面与答案产生稳定样本 ID。 |
| 清洗 | 读取指定版本 → 校验输入、长度、疑似密钥、语法与补丁 → 按配方核查外部校准证据 → 去重、可选去污染及模型评审 → 输出独立清洗版本与淘汰原因。重新清洗时重新计算本次评审标签，上一版结论可从来源版本追溯。 |
| 导出 | SFT 输出对话 JSONL。Linux Harbor 候选输出任务包、来源样本 ID 与文件内容摘要。包内判分脚本记录实际执行的测试模块，零收集或遗漏指定模块时不会生成有效奖励。 |

测试模块覆盖是最低要求。工作台现在默认对 Harbor 候选执行本地 Docker 证据门禁：重复 NOP/ORACLE 对照、逐测试 F2P/P2P、部分补丁与噪声补丁 canary；不再依赖 `harbor` CLI。发布为训练环境前仍建议在目标系统原生试跑。详细契约与命令见 [证据门禁与难度筛查](docs/EVIDENCE-SCREENING.md)。跨平台验收见 [Harbor 试点方案](HARBOR-PILOT.md)。

- **提交记录生成**读取固定 Git 提交，分离源码、测试和常见项目配置，保存变更前上下文和完整源码补丁。新增意图过滤：拒绝 chore/docs/style/ci/build/test/refactor/revert、纯格式和小于 3 行的琐碎改动；Harbor 单选项要求 fix/regression 意图与变更测试。复杂度使用 `patch_complexity_v2`（文件、hunk、改动行、符号、跨模块、分支、issue 引用），并限制单顶层模块候选数。
- **合成缺陷生成**当前使用 Python AST，优先使用能静态关联现有测试的函数，并接受有 docstring 的函数。支持比较边界、算术运算符、整数偏移。每个函数最多选一个局部计算变异，参考补丁由原始源码反向构造。变异现在会附带关联测试文件并写入 verifier，因此可以进入 Harbor；排除 UI/数据库/网络/外部服务测试，按关联测试数和分支数排序，并允许 hard 档。其他语言可从提交记录生成 SFT 和历史回归候选；工作台 Harbor 候选包仍使用 Linux Python 运行环境。
- **生成质量准入**先保存原始候选，再检查长度、密钥、Python 语法、补丁可应用性、文件/函数去重和基线补丁去重。Harbor 单选时，Node 候选还要通过依赖快照预检。配置生成模型后，模型撰写题面，另一次调用独立复核题面的清晰度、证据一致性、训练价值和答案泄露，必要时修订一次并复评。默认预算 20 次请求。模型服务异常、预算耗尽或密钥缺失时**保留静态合格的样本**并标记 `instruction_quality.fallback`，不再清空整批数据。未配置模型时执行静态题面检查（长度、期望行为、文件/符号/测试名/commit hash/补丁泄漏）。
- **生成模型配置**位于「生成工作台 → 生成模型（可选）」。填写模型 ID、OpenAI 兼容 Base URL 和密钥环境变量名，并允许发送必要的仓库片段。模型作用于题面，原始候选写入 `generated.jsonl`，模型请求次数、准入结果和淘汰原因写入 `report.json`。勾选「Docker 证据校验」后，导出前直接构建任务镜像并跑 NOP/ORACLE/F2P/P2P/canary；没有 Docker 时回退为静态准入，并在报告注明。
- **清洗**可以选择历史生成或清洗成果，也可以输入本机 JSONL 绝对路径。外部文件支持 `messages` 对话或 `problem` / `reference` 样本。原始输入保持原样。规则配方执行长度、疑似密钥、Python 语法、补丁应用、精确去重、文件/函数去重、题面语义去重和时间切分，支持额外开启 MinHash 和留出评测集重叠检查。产生 `cleaned.jsonl`、`dropped.jsonl`、报告和所选导出。
- **模型质量评审**使用 OpenAI 兼容 Chat Completions 接口，核查题面清晰性、参考答案正确性和训练价值。填入模型 ID、兼容 Base URL、密钥环境变量名，并确认代码出站。该功能需要安装 `openai`。基础规则通过后才会发送题面、上下文与参考答案。每个维度至少 4 分才能保留。
- **生成格式**可单选 SFT、单选 Harbor 或同时选择。直接生成 SFT 时，`train.jsonl` 是训练文件；`val.jsonl` 优先按提交时间切分（最近窗口为 eval），无日期时按独立提交分组另产出。SFT 的 `meta.labels` 保留 `estimated_difficulty`、`difficulty`、`evidence`、`split`。Harbor 生成产物是 `harbor-candidates.zip`；证据门禁通过后任务状态为 `docker-evidence`，并写入 F2P/P2P、NOP/ORACLE 奖励和 canary 结果。
- **Harbor 运行环境**支持 Python 和有限的 Node 路线。Node 只打包能用原生 `node:test` 执行、且通过相对导入覆盖变更源码的 JS/TS 行为测试。对无扩展名导入，只有在 Git 快照中找到唯一目标时才封存解析映射。快照只包含所需源码，不使用工作树的 `node_modules`、忽略的锁文件或机器上的缓存。需要 React/TSX、外部依赖、路径别名、源码文本断言或浏览器的任务不会自动进入这条路线。生成阶段可自动注入 `pip install -e .`（`evidence.install: auto`）或自定义安装命令；运行阶段默认禁网。
- **Harbor 清洗**接受工作台内的 Harbor ZIP、本地 ZIP 或本地任务目录。格式检查核对目录结构和 TOML。评测器校验通过 Harbor Docker 对同一任务分别进行两次 Oracle 和 NOP 试验，要求参考解全过、空解全败。难度校验在此基础上使用指定 Harbor Agent 和基准模型多次试跑，按有效二值奖励计算通过率。该路径仍需 `harbor` CLI；生成阶段的证据门禁不需要。 [Harbor 原生任务格式](https://docs.harborframework.com/tasks/overview) · [运行 Harbor 作业](https://docs.harborframework.com/jobs/run-a-job)

### 证据门禁与难度筛查（新增）

```bash
# 对已有任务目录做证据门禁（只依赖 Docker）
datagen verify workbench-runs/<id>/export/harbor_candidates --trials 2

# 用目标模型采样测难度（llm_patch 或 command harness）
datagen screen workbench-runs/<id>/export/harbor_candidates \
  --solver llm_patch --model <model> --base-url <OpenAI-compatible-url> \
  --api-key-env OPENAI_API_KEY --k 3

# 查看静态/实测难度、证据与路由分布
datagen stats workbench-runs/<id>
```

难度分档：`p=0 unsolved`、`0<p<0.25 hard`、`0.25≤p<0.75 medium`、`0.75≤p<1 easy`、`p=1 trivial`；`unsolved → reserve`、`trivial → sft_only`、其余 `rl`，基础设施错误不计入分母并标记 `unmeasured`，样本保留。阈值与路由可在 `screening.thresholds` / `screening.policy` 中覆盖。

### 目标条数、质量档与自动补轮（新增）

工作台生成不再让用户填“候选上限”，而是填**目标条数**：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `target` | 20 | 最终希望交付的合格任务数 |
| `oversample` | 1.8 | 每轮候选数 = `target × oversample`，上限 200 |
| `max_rounds` | 3 | 达标前最多自动补几轮（1–50）；每轮通过 commit skip / mutation offset 换候选 |
| `quality_profile` | `standard` | `strict`：Docker 证据 + 模型难度都必须成功；`standard`：Docker 证据必须成功，难度可 `unmeasured`；`static`：仅规则检查 |

- `strict` 要求配置模型；缺失时请求直接报错，不会静默降级。
- `standard` / `strict` 会在**只导出 SFT** 时也先渲染 Harbor 任务并跑证据，SFT 继承 `evidence/difficulty/split` 标签；验证产物写入 `export/harbor_candidates`，但不发布 ZIP（`publish=false`）。
- 达到目标后停止；未达标时 `report.json` / `dataset_summary.json` 记录 `target_met=false`、`shortfall` 与 `stop_reason`（`target_met` / `supply_exhausted` / `max_rounds`）。
- 界面顶部显示「计划生成 N 条」；运行结果区显示「计划交付 N 条 · 最终交付 M 条」及停止原因。
- 发布 ZIP 只包含 `selected=true` 的任务；`harbor-rl.zip` 是宽口径 RL，`harbor-rl-train.zip` 只含 `rl_eligible` 的正式训练任务，并写 `release.json`。
- 清洗阶段默认读取 `final.jsonl`（带证据/难度标签）；对工作台内同源数据可勾选“重跑 Docker 证据”，外部导入的 JSONL 只能做规则清洗（没有仓库快照）。
- Harbor 清洗新增 `docker` 模式：直接复用本地 `EvidenceGate` 跑 NOP/ORACLE/F2P/P2P，不再要求 `harbor` CLI。

对标 Repo2RLEnv 的路线差异、测试级验收门槛和横向比较方法见 [Repo2RLEnv 对照与验收标准](REPO2RLENV-COMPARISON.md)。

### 严格清洗的校准证据

严格配方参考 DaisyRose 对目标模型的失败模式、适中的通过率、多步任务和判分质量的筛选。规则检查后，要求每个样本有外部评测和人工复核记录。用独立的 Harbor 或评测工具实际运行基线并复核，按样本生成一行 JSON。把样本 ID 和生成报告的 SHA-256 填入对应字段。 [DaisyRose 数据构建流程](https://www.radixark.com/blog/daisyrose-27b)

```json
{"sample_id":"原始样本的 ID","dataset_sha256":"输入数据集的 SHA-256","model":"基线模型 ID","evaluation_id":"可追溯的评测运行 ID","attempts":["fail","pass","fail","pass","fail","infra_error"],"target_failure":"模型遗漏折扣阈值的等号边界","dependent_steps":["更新分档配置","修订边界判断并验证订单总额"],"oracle_pass":true,"empty_fails":true,"grader_reviewed":true}
```

严格配方默认要求至少 5 次有效试验，通过率在 20%–80%（含边界），且有通过和失败结果。`infra_error` 单独统计。判分复核通过时才填 `grader_reviewed: true`。复核需确认测试能区分未修复与正确修复，并检查未完成任务也得满分的情况。严格配方接受并筛选已收集的证据，不会替代外部评测和人工复核。对于重新清洗的派生版本，请按该输入文件的 SHA-256 提供证据。

实施路线见 [平台实施方案](PLATFORM-DESIGN.md)。

从本地或远程 git 仓库生成、清洗训练数据的平台框架。两条输出线：

- **SFT 线**：输出 JSONL（messages / alpaca / preference），可直接用于 LLaMA-Factory、TRL、ms-swift 等。
- **Harbor 线**：输出 Harbor 任务目录（指令、环境、测试、参考解答），用于 Agent 评测、可验证奖励 RL、拒绝采样产出轨迹。

蒸馏不是第三条线，而是插在流水线中间的一个处理阶段（`teacher_sampling`），产物仍走 SFT 线导出。

## 一、能否直接用这个平台获取蒸馏数据

可以，而且很合适。区别在于蒸馏的类型：

| 蒸馏方式 | 需要的数据 | 平台支持情况 |
| --- | --- | --- |
| 数据蒸馏（黑盒，最常用） | 题目 + 教师回答（可含思维链） | 直接支持：`teacher_sampling` + 验证器拒绝采样 + `sft_jsonl` 导出 |
| 推理蒸馏 | 题目 + 教师长思维链 + 正确答案 | 直接支持：保留 `reasoning_content`，可导出为字段或 `<think>` 标签 |
| 偏好蒸馏（DPO） | 同一题目的通过 / 未通过回答对 | 直接支持：`keep_rejected: true` + `format: preference` |
| Agent 轨迹蒸馏 | 教师 Agent 在环境中的多轮轨迹 | 支持：Harbor 任务做环境，`agent_calibration` 的通过轨迹回流（需按 Harbor 版本补全轨迹解析） |
| logit 蒸馏（白盒） | 教师 top-k logprobs | 部分支持：自部署教师可存 top-k logprobs；要求师生 tokenizer 一致，且只能覆盖 top-k |
| 在线 / on-policy 蒸馏 | 训练时实时调用教师 | 不在平台范围：平台只提供题目和环境，蒸馏发生在训练框架内 |

平台对蒸馏的价值主要有三点：

1. **题目来源**：仓库生成的问题贴近真实业务，比通用指令集更有针对性。
2. **质量保证**：有测试或答案的样本用验证器做拒绝采样，只保留正确回答，这是蒸馏数据质量的关键。
3. **难度信息**：教师采样的通过率（`teacher_pass_rate`）可直接当难度标签，用于课程学习或筛掉过易样本。

需要注意的事项：

- **合规**：许多商用模型的使用条款限制用其输出训练竞争模型，选教师前请确认许可；开源教师也要看许可证。
- **成本**：教师采样 n 次 × 样本数是主要开销，务必把便宜的清洗和去重放在蒸馏之前（配置里已按此顺序排列）。
- **分布一致**：训练时的 prompt 必须与采样时一致，因此教师采样和导出共用 `prompts.py`。
- **思维链格式**：不同学生模型的思维链模板不同（`<think>` 标签或独立字段），导出时用 `reasoning` 参数切换。

## 二、总体架构

```
Source(仓库快照) ─► Generator(生成策略) ─► 统一中间样本 Sample
                                             │
                    Processor 链（按“便宜在前、昂贵在后”排列）
   基础清洗 → 去重/去污染 → [teacher_sampling 蒸馏] → 质量评估
   [Harbor] 格式校验 → 判分校验 → 难度标定 → 难度筛选
                                             │
                     Exporter ─► SFT JSONL / 偏好 JSONL / Harbor 任务目录
```

五类插件通过 `@register(kind, name)` 注册，流水线完全由 YAML 配置描述。清洗、校验、蒸馏都实现为 `Processor`：输入一批样本，淘汰的样本打上 `dropped="阶段:原因"`，不直接删除。因此每次运行都会得到完整的漏斗统计和淘汰原因分布（`report.json`、`dropped.jsonl`）。

## 三、代码结构

```
repo-datagen/
├── pyproject.toml
├── configs/
│   ├── sft_commits.yaml        # 提交记录 → SFT（无需 LLM，可直接跑）
│   ├── distill.yaml            # 蒸馏：教师采样 + 拒绝采样 + 偏好对
│   └── harbor_swe.yaml         # Harbor 任务集：生成 + 格式/判分/难度校验
├── src/datagen/
│   ├── cli.py                  # datagen run / plugins / validate-harbor
│   ├── plugins.py              # 导入即注册所有内置插件
│   ├── prompts.py              # 按样本类型构造对话（采样与导出共用）
│   ├── core/
│   │   ├── schema.py           # RepoSnapshot / Sample / Trajectory / VerifyResult
│   │   ├── registry.py         # 插件注册与构建
│   │   ├── base.py             # Source / Generator / Processor / Exporter / Verifier 基类
│   │   ├── context.py          # 共享 LLM 客户端、沙箱、验证器
│   │   ├── pipeline.py         # 编排、checkpoint 断点续跑、漏斗统计
│   │   └── utils.py
│   ├── llm/client.py           # OpenAI 兼容客户端（vLLM/SGLang/商用 API），磁盘缓存
│   ├── sources/git_repo.py     # 本地/远程仓库、固定 commit、仓库画像
│   ├── generators/
│   │   ├── commit_history.py   # 提交记录 → code_edit / commit_message
│   │   └── bug_injection.py    # LLM 注入 bug → bug_fix（SWE-smith 思路）
│   ├── processors/
│   │   ├── basic.py            # 长度、密钥/PII、语法检查
│   │   ├── dedup.py            # 精确去重、MinHash 去重、基准去污染
│   │   ├── quality.py          # LLM-as-judge
│   │   ├── distill.py          # 教师采样 + 拒绝采样（蒸馏核心）
│   │   └── harbor_checks.py    # 格式校验、判分校验、Agent 难度标定、难度筛选
│   ├── verifiers/tests.py      # tests（沙箱执行）、exact_match、math
│   ├── sandbox/
│   │   ├── docker.py           # 资源和网络受限的 Docker 沙箱
│   │   └── workspace.py        # 按样本准备干净工作目录
│   └── exporters/
│       ├── sft_jsonl.py        # messages / alpaca / preference + dataset_card
│       └── harbor.py           # Harbor 任务渲染与校验（版本适配集中在此）
└── tests/                      # 冒烟测试与蒸馏流程测试
```

## 四、快速开始

```bash
pip install -e ".[dev]"
datagen plugins                         # 查看已注册插件
datagen run configs/sft_commits.yaml    # 在当前仓库上跑一遍
pytest -q
```

输出位于 `outputs/<name>/`：`checkpoints/`（每阶段中间结果，重跑时自动续跑，`--no-resume` 可从头开始）、`export/`（最终数据集）、`report.json`（漏斗和淘汰原因）、`dropped.jsonl`。

在 pallets/itsdangerous 仓库上实测：300 个 commit 生成 600 条样本，去重后剩 596 条，耗时约 2 秒（不含克隆）。

## 五、扩展方式

- **新生成策略**：继承 `Generator`，实现 `generate(snapshot)`，用 `@register("generator", "xxx")` 注册。
- **新清洗规则**：继承 `Processor`，逐条处理实现 `process_one`，需要全局视角时重写 `process`。
- **推理类数据**：新增 Source（题库）和 Generator（种子扩增），`prompts.py` 里加对应的 kind，验证器用 `math` 或 `exact_match`，然后复用 `teacher_sampling`、`difficulty_filter` 和导出器即可。
- **自定义插件模块**：在配置中写 `plugins: [my_pkg.my_plugins]`，流水线启动时会自动导入。

## 六、当前为骨架、需按环境补全的部分

- `exporters/harbor.py` 中的 task.toml 字段、reward 文件路径需与所用 Harbor 版本的官方文档核对。
- `agent_calibration` 的命令模板和结果解析需按 Harbor CLI 版本调整；Agent 轨迹回流 SFT 尚未实现解析。
- `bug_injection` 目前只支持 Python（基于 ast），多语言请换成 tree-sitter。
- 沙箱为单机 Docker；规模化时按 `DockerSandbox` 接口实现 K8s / Modal 等版本。
- 依赖安装（`setup_cmd`）每次运行都会重复执行，生产环境应预构建并缓存仓库镜像。
