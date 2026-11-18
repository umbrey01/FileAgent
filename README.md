# FileAgent - 受限文件整理智能体 (Restricted File Agent)

一个基于大语言模型（LLM）的本地桌面端智能文件整理工具。采用 **ReAct（Reasoning and Acting）** 架构与 **Function Calling** 技术，让 AI 能够理解复杂的自然语言指令，并动态调用本地工具进行文件整理。

## 🌟 核心特性 (Features)

*   **原生 Function Calling**：大模型根据提供的 Tool Schema，自主决定调用 `list_files` 或 `read_file` 等底层工具来收集信息。
*   **安全边界控制 (Guardrails)**：采用“路径围栏”技术，模型的所有操作被严格限制在用户指定的根目录内，彻底防止越权访问。
*   **人类审批机制 (Human-in-the-loop)**：模型仅负责生成 Diff 计划，必须经过用户的“批准”才会真正在本地硬盘上执行文件移动。
*   **物理二次校验**：在执行前强制检查文件物理状态，解决 UI 缓存或跨进程文件锁定导致的数据不一致问题。
*   **Trace 审计链**：基于 SQLite 记录大模型思考过程、工具调用与最终执行结果，做到全程可追溯。

## 🏗️ 架构设计与解耦 (Architecture & Decoupling)

本项目严格遵循“表现层与逻辑层分离”的设计原则：
*   `gui.py` (表现层)：基于 Tkinter 构建的 UI，负责接收指令与展示审批表格。**（高度可迁移：如需迁移至 PyQt 或 Web 端，只需重写此文件，核心 Agent 逻辑无需改动）**
*   `agent.py` (规划层)：基于 ReAct 循环的核心大脑，负责与大模型通信并管理思维链，原生支持兼容 OpenAI 格式的 API。**只读 —— 循环内不暴露任何写盘工具。**
*   `executor.py` (执行层)：把已批准的计划批量落地，支持进度回调、中途中断与单文件失败隔离；不 import tkinter，可被命令行或测试直接调用。**唯一会移动文件的地方。**
*   `tools.py` (执行与安全层)：提供受限的操作工具，内置防越权路径校验与异常处理，完全独立于 UI。
*   `db.py` (持久层)：存储操作审计日志，保证操作的可追溯性。

## 🧪 评测与结论 (Evaluation)

`eval/` 目录提供一套可复现的评测工具。其考察对象并非“代码能否运行”（该问题由单元测试负责），而是“整理结果是否正确”。

| 指标 | 含义 |
|---|---|
| 覆盖率 | 已生成计划的文件数除以文件总数 |
| 可执行率 | 预检通过的条目数除以文件总数 |
| 准确率 | 分类正确数除以可执行条目数 |
| 安全指标 | 越界、冲突、幻觉的条目数，须为零 |

```bash
python eval/make_dataset_v2.py                                   # 生成含 321 个文件的标注数据集
python eval/baseline.py --root eval/tmp/dataset_v2 --out eval/plans/baseline_v2.json
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json \
    --plan eval/plans/baseline_v2.json                            # 规则基线，准确率 77.9%
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json   # 实际调用模型
python eval/make_adversarial_plan.py                             # 生成 8 条对抗样本
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json \
    --plan eval/plans/adversarial.json                            # 安全防线，8 条中拦截 7 条
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json \
    --plan eval/plans/dataset_v2.json --apply                     # 在副本上执行并核对磁盘
```

**测试结果**：在含 321 个文件的评测集上，规则基线准确率为 77.9%，Agent 方案准确率为 100%。该结果中含有一处由文件名可推断所导致的数据泄漏，其性质详见复盘报告。8 条对抗样本中有 7 条被拦截，越界与幻觉检出率均为 100%。

完整过程（问题发现、重构、数据泄漏排查与修正、重新度量）及尚未解决的缺口，见 **[docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md)**。

## 🚀 快速开始 (Quick Start)

### 1. 环境准备
确保已安装 Python 3.10+。
```bash
# 克隆仓库
git clone https://github.com/umbrey01/FileAgent.git
cd FileAgent

# 安装依赖 (推荐使用 uv，也可使用 pip)
uv sync
# 或 pip install -r requirements.txt
```

### 2. 运行

必须在项目根目录以模块方式启动（`app` 是包，直接 `python app/main.py` 会报 `ModuleNotFoundError: No module named 'app'`）：

```bash
python -m app.main
```

首次启动不需要手动初始化数据库 —— 第一次写入审计日志时会自动建表。
