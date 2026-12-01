# 证据门禁与难度筛查

本文说明 repo-datagen 新增的两层质量闭环：**本地 Docker 证据门禁**和**基于目标模型采样的难度筛查**。它们的目标是解决“生成的数据集难度太低、质量不高”：不再用补丁行数猜难度，也不再把 `git apply --check` 当作质量证据。

## 1. 为什么需要这两层

旧流程的缺口：

- 难度只来自 `complexity()` 的静态估计，未写入 SFT/Harbor 元数据；
- 缺陷注入样本没有 verifier 和隐藏测试，无法进入 Harbor；
- 唯一真实的 F2P/P2P 逻辑依赖未安装的 `harbor` CLI；
- 判分只看整套测试退出码，无法区分“测试没收集到”“测试被改”“部分修复也能过”；
- 模型服务异常会丢样本，题面泄漏只做少量字符串匹配。

新流程用同一份任务产物做两件事：

1. **证明判分可信**：NOP=0、ORACLE=1、逐测试 F2P/P2P、部分补丁/噪声补丁 canary。
2. **测量真实难度**：用目标模型在同一任务环境中采样 k 次，按有效尝试的通过率分档。

## 2. 证据门禁

### 2.1 执行链路

```
HarborCandidates.render()
  → task/environment/Dockerfile + repo + tests/files + solution/fix.patch
  → classify_test_environment()          # UI/DB/网络/外部服务预筛
  → DockerTrialRunner.build()            # 内容哈希 tag，可复用
  → NOP × trials                         # 不应用补丁
  → ORACLE × trials                      # solution/solve.sh
  → stable_outcomes()                    # 重复试验必须完全一致
  → compare_outcomes()                   # fail→pass / pass→pass
  → canary: partial_patch / noise_patch  # 必须为 0
  → freeze tests/verification.json       # evidence_version=2, F2P/P2P
  → tests/evidence.json                  # 逐次奖励、镜像、内容哈希
```

`tests/test.sh` 调用任务自带的 `candidate_verifier.py`，把逐测试结果写到 `/logs/verifier/test-outcomes.json`，奖励写到 `/logs/verifier/reward.txt`。门禁只读这两个文件。

### 2.2 通过条件

- NOP 与 ORACLE 各重复 `trials` 次（默认 2），每个条件下的逐测试结果必须完全一致；
- 只允许 `fail→pass`（F2P）、`pass→pass`（P2P）、`skip→skip`；其他转移直接拒绝；
- F2P 至少一条来自变更测试模块；默认要求 P2P 非空；
- 测试模块必须真的被执行；零收集、`error`、缺模块都判无效；
- 去掉最大 hunk 的部分补丁必须仍为 0；给非测试源码加无行为注释的噪声补丁必须仍为 0；
- 构建失败、超时、容器错误归为基础设施错误，不伪装成“任务太难”。

### 2.3 环境预筛

命中以下模式的任务默认不进 Docker（可用 `allow_external: true` 放开）：

| 标记 | 典型内容 |
| --- | --- |
| `ui` | jsdom、@testing-library、playwright、cypress、selenium、`.tsx` |
| `db` | psycopg、asyncpg、mysql、pymongo、redis、SQLAlchemy、`DATABASE_URL` |
| `network` | requests、httpx、aiohttp、`fetch(`、`localhost:<port>` |
| `external` | testcontainers、docker-compose、`SERVICE_*`、`CONNECT_*` |

SQLite 内存/临时库不在此列，允许尝试。

### 2.4 依赖安装

`evidence.install`：

- `none`：不安装，只适合标准库/unittest；
- `auto`：识别 `pyproject.toml`/`setup.py` → `pip install -e .`，`requirements.txt` → `pip install -r`；
- 任意字符串：作为 Dockerfile `RUN` 命令执行。

依赖只在 **build 阶段**联网安装；`docker run` 默认 `--network=none`。

## 3. 难度筛查

### 3.1 求解器

| solver | 说明 |
| --- | --- |
| `llm_patch` | 用 OpenAI 兼容接口，把题面和可见源码给模型，要求输出 unified diff；模型看不到隐藏测试和参考解 |
| `command` | 命令模板 `{task_dir} {sample_id} {attempt} {out}`，从 `{out}` 读取 `{"resolved": bool, "patch": "..."}`；用于对接真实训练 harness/Agent |

`llm_patch` 的标签 `eval_harness=llm_patch` 表示“给了定位信息的一次性补丁求解”，通过率可能高估难度；发布 RL 前建议用实际训练模型和同构 harness 复筛。

### 3.2 分档与路由

| 通过率 p | 档位 | 路由 |
| --- | --- | --- |
| 无有效尝试 | `unmeasured` | `keep` |
| p = 0 | `unsolved` | `reserve`（返修/储备） |
| 0 < p < 0.25 | `hard` | `rl` |
| 0.25 ≤ p < 0.75 | `medium` | `rl` |
| 0.75 ≤ p < 1 | `easy` | `rl` |
| p = 1 | `trivial` | `sft_only` |

- 模型/容器故障计为 `infra_errors`，**不进分母**；有效尝试不足标 `unmeasured`，样本保留。
- 通过率附带 Wilson 95% 区间；小 k 只能初筛，正式发布前补采样。
- 阈值与路由可通过 `screening.thresholds`、`screening.policy` 覆盖。

### 3.3 标签与产物

样本 `labels`：

```json
{
  "evidence": {"status": "verified", "f2p": ["tests/test_x.py::test_y"],
               "p2p": ["tests/test_x.py::test_z"], "nop": [0, 0], "oracle": [1, 1],
               "canaries": {"partial_patch": 0, "noise": 0},
               "verification": "docker-evidence", "image": "datagen-task:..."},
  "difficulty": {"level": "medium", "pass_rate": 0.33, "passes": 1, "k": 3, "valid": 3,
                 "infra_errors": 0, "ci_low": 0.06, "ci_high": 0.79,
                 "solver": "llm_patch", "model": "...", "policy": "rl",
                 "method": "solver_sampling_v1"},
  "split": "train"
}
```

任务产物：

- `task.toml`：`difficulty`、`pass_rate`、`pass_rate_k`、`ci_low/high`、`eval_model`、`eval_harness`、`verification`、`split`、`[verifier] fail_to_pass/pass_to_pass`。
- `tests/verification.json`：`evidence_version=2` 与冻结的 F2P/P2P；运行时按 `f2p_rate × p2p_rate` 判分。
- `tests/evidence.json`：逐次 NOP/ORACLE/canary 证据。
- `export/harbor_candidates/dataset_summary.json`：`difficulty` 分布、`routes`、`skipped`、每任务证据。
- `export/harbor_candidates/selection.json`：配额选择结果。

## 4. 使用方式

### 4.1 工作台

生成时勾选「Docker 证据校验」（Harbor 输出默认勾选）。需要难度标签时再勾选「按目标模型采样测难度」并填写生成模型；服务异常只会得到 `unmeasured`，不会清空数据。

### 4.2 CLI

```bash
# 证据门禁
datagen verify workbench-runs/<id>/export/harbor_candidates --trials 2

# 难度筛查
datagen screen workbench-runs/<id>/export/harbor_candidates \
  --solver llm_patch --model <model> --base-url <url> \
  --api-key-env OPENAI_API_KEY --k 3

# 统计
datagen stats workbench-runs/<id>
```

### 4.3 YAML

```yaml
processors:
  - type: length_filter
  - type: secret_filter
  - type: exact_dedup
  - type: file_function_dedup
  - type: instruction_jaccard_dedup
  - type: time_split

exporters:
  - type: harbor_candidates
    runner: pytest
    evidence:
      mode: docker
      trials: 2
      timeout: 600
      canaries: true
      require_p2p: true
      allow_external: false
      install: auto
    screening:
      enabled: true
      k: 3
      solver: llm_patch
      llm: solver
      max_tasks: 50
      thresholds: {hard: 0.25, medium: 0.75}
      policy: {unsolved: reserve, trivial: sft_only}
    selection:
      target: 20
      module_max: 2
      operator_max: 5

llms:
  solver:
    model: <model>
    base_url: <OpenAI-compatible-url>
    api_key_env: OPENAI_API_KEY
```

## 5. 成本与限制

- 每条任务至少 2 次 Docker build 缓存 + 4 次 NOP/ORACLE + 最多 2 次 canary；难度筛查再加 k 次求解 + k 次容器运行。先用 `max_tasks`/`limit` 小切片验证。
- `auto` 依赖安装需要 build 阶段网络；运行阶段禁网。依赖复杂或需要外部服务的仓库会被预筛或标记 `env:*`。
- 一次构建的镜像按任务内容哈希缓存；同一任务重复验证不会重复构建。
- 题型仍以 Python 提交回放和 Python AST 变异的稳定测试为主；Node 只支持自包含 `node:test` 路线。
- 求解器通过率是“难度信号”，不是绝对能力值；换模型/换 harness 后必须重筛。

## 6. 目标条数、质量档与自动补轮

工作台生成以 `target` 而不是“候选上限”为输入：

```yaml
target: 20
oversample: 1.8      # 每轮候选 = ceil(target * oversample)
max_rounds: 3        # 未达标时自动补轮（1–50）
quality_profile: standard   # strict | standard | static
```

| profile | Docker 证据 | 模型难度 | 未达标时 |
| --- | --- | --- | --- |
| `strict` | 必须成功 | 必须成功 | 继续补轮；仍不足则 `target_met=false` |
| `standard` | 必须成功 | 可选，缺失为 `unmeasured` | 继续补轮；`unmeasured` 计入交付 |
| `static` | 不运行 | 不运行 | 仅规则清洗，明确非高质量 |

- `strict` 缺模型 / 缺 Docker 直接报错；`standard` 缺 Docker 也报错（请显式选择 `static`）。
- `standard`/`strict` 在只导出 SFT 时也会先渲染并验证 Harbor 任务，`publish_harbor=false` 时不生成发布 ZIP。
- 每轮用 `--skip` / candidate offset 换历史窗口和变异函数；`round-2/`、`round-3/` 保留审计。
- 停止原因写入 `stop_reason`：`target_met`、`supply_exhausted`（连续两轮无新候选）或 `max_rounds`。
- 正式 Harbor 清洗可选 `docker` 模式，直接复用 `EvidenceGate`，不再要求 `harbor` CLI。
- 最终 `dataset_summary.json` 记录 `target`、`delivered`、`target_met`、`shortfall`、逐轮统计。
- 发布 ZIP 只含 `selected=true`；有 RL 任务时额外生成 `harbor-rl.zip`，并写 `release.json`。

## 7. 推荐发布口径

- RL 集：`route == "rl"`，且 `evidence.status == "verified"`、`difficulty.level in {hard, medium, easy}`。
- SFT 集：可使用 `route == "sft_only"` 的 p=1 任务做示范轨迹；不要把 `trivial` 混入 RL。
- 储备：`unsolved` 先检查题面/环境/测试，再返修；不要直接把 p=0 当 hard 发布。
- 发布前用实际训练模型跑一次 `datagen screen`，并保留 `dataset_summary.json` 与 `selection.json` 作为版本证据。

## 7. 训练包准入

`harbor-candidates.zip` 用于检查候选和证据。`harbor-rl-train.zip` 只包含同时通过 Docker 对照、具备 F2P/P2P、完成基准模型难度筛查、通过采样配额且属于训练划分的任务。零通过时不会生成训练包。工作台要求至少 3 次有效难度试验，基础设施失败不会充当有效结果。
