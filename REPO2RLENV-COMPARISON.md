# Repo2RLEnv 对照与验收标准

Repo2RLEnv 的快速路线 `pr_diff` 从合并 PR 生成补丁任务。生成阶段无需运行仓库，实际评分包含模型正确性判断。面向可验证训练的主要对标对象是 `pr_runtime` 和 `commit_runtime`。它们先构建并缓存仓库测试环境，从变更中拆开源码补丁和测试补丁，在基线与参考修复上运行测试，最后把题面、环境、隐藏测试和参考解组合成 Harbor 任务。Tasksmith 与研究配方另外提供任务创作、远程执行和复核。 [路线选择](https://huggingface.github.io/Repo2RLEnv/choose-a-pipeline/) · [PR 运行线](https://huggingface.github.io/Repo2RLEnv/pipelines/pr_runtime/) · [提交运行线](https://huggingface.github.io/Repo2RLEnv/pipelines/commit_runtime/)

| 维度 | Repo2RLEnv | 当前工作台 |
| --- | --- | --- |
| 输入 | PR、提交、任务种子、Agent 轨迹等按路线处理 | 本地 Git 和 HTTPS Git，支持多语言提交生成 SFT、历史回归和 Python AST 变异。尚无 PR/Issue 成对采集或轨迹转任务 |
| 环境 | 运行线先构建并缓存项目依赖与测试环境，覆盖 Python、Node、Go、Rust、Java、C/C++ 等 | 内置 Harbor 覆盖 Python 和无需第三方依赖的 Node.js 行为测试。可导入外部任务包。自动依赖构建、镜像缓存和通用多语言运行环境尚缺 |
| 题面与隐藏测试 | 清理 PR、Issue、提交引用和测试泄露，部分路线采用独立 verifier 容器 | Harbor 打包时清理常见引用、筛查明显答案泄露、隐藏变更后的测试文件并去重。仍使用共享容器 |
| 判分 | 运行线收集测试 ID，以 F2P 通过率乘 P2P 通过率评分 | 新生成的 Python Harbor 任务在动态清洗中做重复对照，冻结稳定测试 ID，重新运行封存版本；同样按 F2P 率乘 P2P 率评分 |
| 证据与发布 | 绑定任务版本和执行证据，支持复核、探针和新版本修复 | 分开记录静态、总分对照和测试级证据，保存输入与输出任务摘要、试验摘要及基准模型结果。没有独立的盲测探针、修复循环或云发布 |

## 当前测试级门槛

1. 对同一候选分别跑两次 Oracle、两次 NOP。每个条件下测试 ID 与结果必须稳定，两种条件必须覆盖相同的测试 ID。
2. F2P 至少有一条来自变更测试模块，P2P 至少有一条。跳过、缺失、收集错误或基础设施错误不能充当 F2P 证据。
3. 将两组 ID 写入新任务副本。再次运行 Oracle/NOP，确认该副本仍得到 1 和 0，且观察到的测试集合一致。
4. 保存候选副本与输出副本的内容摘要、对照试验摘要、F2P/P2P ID。基准模型只在判分通过后运行，通过率按完整解决（奖励等于 1）计数。

界面默认勾选「只保留具备 F2P/P2P 测试级证据的任务」。导入的旧版或第三方 Harbor 任务可取消这一要求，按原有 Oracle/NOP 总分进行清洗，结果不会计入本项目的测试级证据统计。原始任务目录或 ZIP 不会修改。

## 怎么验证“不比对方差”

需要固定同一批仓库和提交、两边的环境与耗时预算、同一基准 Agent/模型和尝试次数。逐项计算候选验收率、可重建率、F2P/P2P 覆盖、空解和已知错误补丁误通过率、重复试验波动、严格解决率及每个验收任务的成本。所有环境失败都单列。Repo2RLEnv 的公开产量和成本用于参考其口径，无法代替相同输入的对照。 [产量与成本](https://huggingface.github.io/Repo2RLEnv/pipelines/economics/) · [官方质量门槛](https://huggingface.github.io/Repo2RLEnv/concepts/quality/)
