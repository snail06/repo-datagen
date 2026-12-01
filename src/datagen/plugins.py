"""导入即注册所有内置插件。自定义插件：在自己的模块里用 @register 装饰，然后在配置的 plugins 列表中声明模块路径。"""
from datagen.sources import git_repo  # noqa: F401
from datagen.generators import bug_injection, commit_history  # noqa: F401
from datagen.processors import basic, dedup, distill, governance, harbor_checks, quality  # noqa: F401
from datagen.verifiers import tests  # noqa: F401
from datagen.exporters import harbor, sft_jsonl  # noqa: F401
