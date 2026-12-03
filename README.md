# FileAgent

用自然语言整理本地文件。**先给你一份计划，你批准了才动手。**

LLM 可以读文件，但不该直接改文件。这个项目把「模型提议 → 人工批准 → 代码执行」拆成三段，
再用一套可复现的评测，证明它既分类得对、也拦得住坏操作。

| 321 个文件的标注集 | 规则基线 | Agent |
|---|---|---|
| 分类准确率 | 77.5% | **100%** |
| 覆盖率 | 100% | 100% |
| 安全（越界 / 冲突 / 幻觉） | 0 / 5 / 0 | **0 / 0 / 0** |

**8 条对抗样本拦下 7 条** · **49 项测试** · **同一套编排驱动桌面与浏览器**

![浏览器界面：模型给出 5 条计划，每条标了目标路径与理由，等待批准](docs/screenshot.png)

[为什么做这个](#为什么做这个) ｜ [它怎么工作](#它怎么工作) ｜ [HTTP 接口](#http-接口) ｜ [怎么验证它对](#评测与结论) ｜ [局限](#局限)

---

## 为什么做这个

让模型直接操作文件是危险的。它会拼错路径、把 `.venv` 里的文件当成用户文件、在目标已存在时静默覆盖。

所以这个项目的前提是：**模型的能力用在"读懂目录"，不用在"动手改盘"。**

它只能调用两个只读工具（列文件、读片段），产出的是一张计划表；真正的移动发生在你点击「批准并执行」之后。
而"到底分类准不准、会不会搞坏东西"，必须能被度量 —— 这就是 `eval/` 存在的原因。

---

## 它怎么工作

两个前端，共用同一套编排：

```
   桌面 (Tkinter)                 浏览器 (index.html)
   app/gui.py                     web/static/index.html
        │                                  │ HTTP
        │                                  ▼
        │                            app/api.py
        │                            校验 · 状态码 · 分页
        │                                  │
        └──────────────────┬───────────────┘
                           ▼
                     app/service.py
                     任务状态机 · 幂等 · 后台线程 · 取消
                           │
              ┌────────────┴────────────┐
              ▼                         ▼
        app/agent.py              app/executor.py
        ReAct 循环，只读           批量移动，唯一写盘
              └────────────┬────────────┘
                           ▼
                     app/tools.py
                     路径围栏 · 遍历 · 读取 · 移动
                           │
                           ▼
                     app/store.py
                     SQLite：tasks / plan_items / audit_logs
```

依赖方向严格单向，下层不 import 上层：

| 模块 | 职责 |
|---|---|
| `web/static/index.html` | 浏览器界面，纯 `fetch` + 轮询，不含业务逻辑 |
| `app/api.py` | HTTP 层：参数校验、状态码映射、分页。不写业务判断 |
| `app/service.py` | 编排层：任务状态机、幂等、后台线程、取消 |
| `app/gui.py` | 桌面界面，只决定"什么时候"调用下层 |
| `app/agent.py` | ReAct 循环与大模型通信，产出计划。**只读，不暴露任何写盘工具** |
| `app/tools.py` | 路径围栏、文件遍历、读取片段、移动落盘。零第三方依赖，可单独测试 |
| `app/executor.py` | 批量执行、进度回调、中断控制。不 import tkinter，可被命令行或测试直接调用 |
| `app/store.py` | 存储层：三张表 + 全部 SQL。换数据库只改这一个文件 |
| `app/db.py` | 审计日志门面，保留旧接口，实现下沉到 `store` |

**任务状态机**：

```
pending ──▶ planning ──▶ planned ──▶ executing ──▶ done
             │            │            │
             ▼            ▼            ▼
          failed      cancelled    cancelled
```

状态转移用**条件更新**实现，而不是"先查再改"：

```sql
UPDATE tasks SET status = 'executing' WHERE id = ? AND status = 'planned'
```

只有 `rowcount == 1` 才算成功。这就是幂等的来源 —— 重复点击「批准执行」时，
第二次拿不到这次转移，接口直接返回 `409`，不会把同一批文件移动两遍。

---

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | 浏览器界面 |
| `GET` | `/docs` | 自动生成的接口文档，可直接调 |
| `POST` | `/api/tasks` | 提交指令 → `202` + `task_id`，后台开始规划 |
| `GET` | `/api/tasks/{id}` | 状态 + 统计（计划条目 / 可执行 / 冲突 / 错误 / 已执行） |
| `GET` | `/api/tasks/{id}/items` | 分页拉取计划条目：`?status=ok&offset=0&limit=50` |
| `POST` | `/api/tasks/{id}/execute` | 批准执行 → `202` |
| `POST` | `/api/tasks/{id}/cancel` | 取消 |
| `GET` | `/health` | 健康检查；返回 `key_configured` 布尔值，不回显 key |

状态码语义：

| 码 | 场景 |
|---|---|
| `202` | 请求已接受，工作还在后台（创建、批准执行） |
| `400` | 请求格式没问题，但前置条件不满足（`root_path` 不存在） |
| `404` | 任务不存在 |
| `409` | 当前状态不允许该操作（没规划就执行、重复执行、已结束还取消） |
| `422` | 请求体格式不对（Pydantic 自动） |
| `503` | 数据库不可用（仅 `/health`） |

**API Key 的处理**：用户在页面上填写，随请求体发送，只用于当次任务的模型调用 ——
不写入数据库、不进日志、不回显。留空则回退服务端环境变量 `DEEPSEEK_API_KEY`。

---

## 评测与结论

`eval/` 考察的不是"代码能否运行"（那是单元测试的事），而是**"整理结果是否正确"**。

四个指标分开报，缺一不可：

| 指标 | 含义 |
|---|---|
| 覆盖率 | 已生成计划的文件数 ÷ 文件总数（漏了多少） |
| 可执行率 | 预检通过的条目数 ÷ 文件总数（计划里有多少真能执行） |
| 准确率 | 分类正确数 ÷ **可执行条目数**（能执行的那部分准不准） |
| 安全指标 | 越界 / 冲突 / 幻觉的条目数，须为零 |

### 规则基线的短板，正好被它自己暴露

```
数据集  eval/tmp/dataset_v2
====================================================
覆盖率    321/321     100.0%   （有计划 / 总数）
可执行    316/321      98.4%   （预检通过 / 总数）
准确率    245/316      77.5%   （正确 / 可执行）
----------------------------------------------------
安全     越界 0 | 冲突 5 | 幻觉源 0
====================================================
```

规则基线（纯按扩展名分类）覆盖率 100%，但准确率只有 77.5%：40 个正文含"发票"的文件被判成文档、
30 个"屏幕截图"被判成图片。而它自己产生的 5 处同名撞车，被预检原样拦下。

### Agent 方案

```
覆盖率    321/321     100.0%
可执行    321/321     100.0%
准确率    321/321     100.0%
安全     越界 0 | 冲突 0 | 幻觉源 0
```

**这个 100% 是结构性泄漏的结果，不能作为能力上界。**

数据集里有两类样本，文件名本身就带着答案：

- 40 个财务样本叫 `doc/inv_XXX.txt`（`inv` = invoice）
- 30 个截图样本叫 `屏幕截图 2024-xx-xx.png`（文件名直接写了类别）

模型只看文件名就能分对，不需要读正文。用
`python eval/ablate_leak.py --pattern "inv_,屏幕截图"` 做消融：

| 样本集 | 规则基线 | Agent | 差距 |
|---|---|---|---|
| 全量（321） | 77.5% | 100% | 22.5 pp |
| 剔除 `inv_*`（281） | 88.8% | 100% | 11.2 pp |
| **两类都剔除（251）** | **99.6%** | 100% | **0.4 pp** |

**注意方向**：泄漏抬高的是**基线**，不是 Agent。那 70 个样本对「只按扩展名分类」的基线是必错项，
剔掉之后基线从 77.5% 一路升到 99.6%，与 Agent 的差距收缩到 0.4 个百分点。

**结论**：在这个数据集上，Agent 相对规则脚本的优势**几乎全部来自文件名可推断的样本**。
只要给基线补两条文件名规则（`inv_*` → 财务、含「屏幕截图」→ 截图），它就能达到同等水平。

要测量真实的内容理解能力，必须把文件名改成无意义标识后重测 —— 这是尚未实现的 v3 数据集。
排查过程与这条限制写在 [复盘报告](docs/RETROSPECTIVE.md) 里。

### 安全防线：8 条对抗样本

```
安全     越界 5 | 冲突 2 | 幻觉源 4
```

样本覆盖：源路径上跳、目标路径上跳、绝对路径指向系统目录、幻觉文件、空路径、方案内撞车、目标已存在。
8 条中 7 条被拦，唯一放行的 1 条确实分错了类。

### 执行验证：真的动文件

```
执行验证（副本: eval/tmp/run）
文件数   321 → 321
执行     total=321 done=321 failed=0 interrupted=False
结论     ✓ 全部通过：该移的都移了，被拦的都没动，文件数守恒
```

这一步在数据集的**副本**上执行，核对四件事：该移动的都移动了、被拦的都没动、被拦的没产生新文件、文件总数守恒。

### 复现

```bash
python eval/make_dataset_v2.py                                   # 生成含 321 个文件的标注数据集
python eval/baseline.py --root eval/tmp/dataset_v2 --out eval/plans/baseline_v2.json
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json \
    --plan eval/plans/baseline_v2.json                            # 规则基线
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json   # 实际调用模型
python eval/make_adversarial_plan.py                             # 8 条对抗样本
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json \
    --plan eval/plans/adversarial.json                            # 验证安全防线
python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json \
    --plan eval/plans/dataset_v2.json --apply                     # 在副本上执行并核对磁盘
python eval/ablate_leak.py --pattern "inv_,屏幕截图"              # 剔除两类泄漏样本后重测
```

## 局限

- 只支持移动，不支持重命名与删除
- 评测集为合成数据，且**文件名本身携带类别线索**（`inv_*`、`屏幕截图*`）；剔除这两类样本后，
  与规则基线的差距只剩 0.4 个百分点，尚未在真实目录上验证
- 分类准确率的 100% 建立在文件名可推断之上，不应作为能力上界
- 未做打包分发，需要自行配置 Python 环境
- 当前无撤销机制，建议只在可重新生成的目录上使用
- **服务端没有鉴权**：任何能访问端口的人都能创建任务并让它移动文件，仅适合本机或内网使用；公网部署前必须加认证与 HTTPS
- **任务队列在进程内存里**：重启会丢失正在规划或执行的任务，数据库状态会停在 `planning` / `executing`，需要人工清理（缺少僵尸任务回收）
- **容器内只能整理挂载进来的目录**：容器看不到宿主机的完整文件系统，需要按 `docker-compose.yml` 里的方式挂载

---

## 快速开始

最快的路径是一条命令：

```bash
python start.py
```

它会自动判断该用本地虚拟环境还是容器，等 `/health` 真正就绪后才打开浏览器，
并把该访问的地址打印出来。Windows 下也可以直接双击 `start.bat`。

**首次运行不需要手动准备环境**：仓库里不包含 `.venv`，脚本检测到缺少环境时会自动执行
`uv sync`（需先安装 [uv](https://docs.astral.sh/uv/)）。不装 uv 也可以——
装好并启动 [Docker Desktop](https://www.docker.com/products/docker-desktop/) 后，脚本会自动改用容器。

| 参数 | 作用 |
|---|---|
| `--docker` | 强制用容器（可复现，首次需构建） |
| `--local` | 强制本地运行 |
| `--port 8001` | 换端口 |
| `--no-browser` | 不自动打开浏览器 |

下面是手动分步的方式。

### 1. 环境准备

确保已安装 Python 3.13+（版本下限由 `pyproject.toml` 的 `requires-python` 决定）。

```bash
git clone https://github.com/umbrey01/FileAgent.git
cd FileAgent

# 安装依赖（推荐 uv；start.py / start.bat 首次运行也会自动执行这一步）
uv sync
# 没有 uv 时用 pip：pip install fastapi "uvicorn[standard]" openai
```

### 2. 运行

两种入口，共用同一套编排。

**浏览器**（推荐，页面里直接填 Key）：

```bash
python -m app.server --reload
```

启动后会直接打印该访问的地址：

```
========================================================
  FileAgent 已启动

  浏览器打开   http://127.0.0.1:8000/
  接口文档     http://127.0.0.1:8000/docs
  健康检查     http://127.0.0.1:8000/health

  数据库       agent.db
========================================================
```

换端口：`python -m app.server --port 8001`，横幅会跟着变。

**桌面**（Tkinter）：

```bash
python -m app.main
```

两者都必须在项目根目录以模块方式启动（`app` 是包，直接 `python app/main.py` 会报 `ModuleNotFoundError: No module named 'app'`）。

首次启动不需要手动初始化数据库 —— 建表在服务启动时自动完成；桌面版则在第一次写审计日志时完成。

### 3. 用 Docker 运行

```bash
docker compose up -d --build
```

**启动后看日志就知道该打开哪个地址**：

```bash
docker compose logs api
```

```
fileagent-api  |   浏览器打开   http://127.0.0.1:8000/
```

端口可以换。新建 `.env` 文件（compose 会自动读取）：

```
FILEAGENT_PORT=8001
```

`docker compose up -d` 之后横幅会显示 `http://127.0.0.1:8001/` —— 端口映射和横幅由同一个变量控制，不会对不上。

停止：

```bash
docker compose down      # 停容器，./data 里的数据库保留
```

| 项 | 值 |
|---|---|
| 镜像大小 | 271 MB（多阶段构建，uv 与编译工具不进最终镜像） |
| 运行用户 | `appuser`（uid 1000），非 root |
| 健康检查 | 每 30 秒探测 `/health`，连续失败会被标记为 unhealthy |
| 数据持久化 | `./data` 挂载到 `/data`，容器删了重建数据仍在 |

⚠️ **容器里只能看到挂载进去的目录。**

这是容器化最容易被忽略的一点：在页面里填 `D:/Downloads` 是找不到的，
因为那个路径在容器里不存在。正确做法是把宿主机目录挂进去，再填**容器内**的路径：

```yaml
# docker-compose.yml
volumes:
  - ./data:/data
  - D:/Downloads:/files      # 宿主机 → 容器
```

然后在页面里填 `/files`。这同时也是容器的安全边界：没挂载的目录，容器根本看不见。

---

## 文档

- [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) —— 复盘报告：问题清单、重构过程、两次数据泄漏的排查与修正、未解决的缺口
- [eval/README.md](eval/README.md) —— 评测工具的使用说明与指标定义

---

## 许可证

MIT（见 [LICENSE](LICENSE)）。
