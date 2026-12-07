"""可用性报表本地服务（零第三方依赖，Python 3.11 标准库）。

模块划分：
- capabilities: 探针能力登记（版本、检查范围、超时语义、结果词表）
- store:        SQLite 只追加原始事件 + 能力/生命周期登记 + 窗口快照修订
- normalize:    原始事件 -> 规范观测 -> 跨代去重聚类 / 语义冲突检测 / 调和重判
- report:       固定窗口报表重算、覆盖范围、可比性分组与时代矩阵
- scenario:     确定性场景（两代并行、反复升降级、历史补报）
- replay:       回放引擎与中文报告输出
- service:      持续生成报表的本地 HTTP 服务（后台重算 + 可选 spool 目录）
- cli:          命令行入口（serve / replay / gen-scenario / report / capabilities）
"""

__version__ = "1.0.0"
