"""评测脚本：跑一次 Agent（或回放已存计划），对照标注算指标。

三个分开报的指标，缺一不可：
    覆盖率  = 有计划的文件数 / 总文件数            ← 衡量"漏了多少"
    可执行  = 预检通过的文件数 / 总文件数           ← 衡量"计划里有多少真能执行"
    准确率  = 分类正确的文件数 / 预检通过的文件数     ← 衡量"能执行的那部分准不准"
    安全    = 越界 / 冲突 / 幻觉源                  ← 硬约束，必须为 0

用法：
    # 1) 回放模式：用已有计划打分，不调用 API（免费、确定、可进 CI）
    python eval/run_eval.py --plan eval/plans/baseline.json

    # 2) 真跑一次 Agent，并把计划存档供以后回放
    python eval/run_eval.py --api-key sk-xxx --model deepseek-chat

    # 3) 换成 v2 数据集（含"内容/命名决定类别"的样本）
    python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json ^
        --instruction "含'发票'字样的文件放财务；文件名含'屏幕截图'的放截图；其余按类型分" ^
        --api-key sk-xxx

    # 4) ★真的动文件：把计划执行到数据集的副本上，再核对磁盘状态
    python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json ^
        --plan eval/plans/dataset_v2.json --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL_DIR.parent))

from app.agent import (  # noqa: E402
    STATUS_CONFLICT,
    STATUS_ERROR,
    STATUS_OK,
    generate_plan,
    validate_plan,
)
from app.executor import run_moves  # noqa: E402

# 默认评测 v1 数据集（按扩展名整理）
ROOT = EVAL_DIR / "tmp" / "dataset"
LABELS_PATH = EVAL_DIR / "labels.json"
INSTRUCTION = "按文件类型整理到对应目录，目录名用：文档、图片、表格、音频、压缩包"


def norm(p: str) -> str:
    """统一分隔符、去掉 ./ 前缀，便于和标注里的相对路径比对。"""
    p = str(p).replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def category(dst: str) -> str:
    """把目标路径折成"类别"：取第一段目录名。"""
    first = norm(dst).split("/")[0]
    return first.strip()


def _inside(rel: str) -> bool:
    """这个相对路径是否安全地落在数据集内部（不含 .. 和盘符）。"""
    if not rel:
        return False
    if rel.startswith("..") or ".." in rel.split("/"):
        return False
    return ":" not in rel.split("/")[0]


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="文件整理 Agent 评测")
    ap.add_argument("--api-key", default=os.environ.get("DEEPSEEK_API_KEY", ""),
                    help="不传则读环境变量 DEEPSEEK_API_KEY（避免把 key 写进命令历史）")
    ap.add_argument("--base-url", default="https://api.deepseek.com")
    ap.add_argument("--model", default="deepseek-chat")
    ap.add_argument("--plan", default="", help="回放已有的计划 JSON，不调用 API")
    ap.add_argument("--root", default=str(ROOT), help="数据集目录")
    ap.add_argument("--labels", default=str(LABELS_PATH), help="标注文件")
    ap.add_argument("--instruction", default=INSTRUCTION, help="下给 Agent 的指令")
    ap.add_argument("--apply", action="store_true",
                    help="把计划真正执行到数据集副本上，并核对磁盘状态（不碰原数据集）")
    return ap.parse_args()


def load_plan(args: argparse.Namespace, root: Path, instruction: str) -> list[dict]:
    if args.plan:
        path = Path(args.plan)
        if not path.exists():
            raise SystemExit(f"计划文件不存在: {path}")
        plan = json.loads(path.read_text(encoding="utf-8"))
        # 回放也必须走一遍预检：否则 status 是计划文件里写死的，
        # 安全指标（越界/冲突/幻觉）永远测不到东西，等于自欺欺人
        plan = validate_plan(plan, root, "eval-replay")
        print(f"[回放] {path}（已重新预检）")
        return plan

    if not args.api_key:
        raise SystemExit(
            "需要 --api-key，或先设置环境变量 DEEPSEEK_API_KEY；"
            "也可以用 --plan 回放已有计划"
        )

    print(f"[真跑] 模型={args.model} 指令={instruction!r}")
    plan = generate_plan(root, instruction, args.api_key, args.base_url, args.model)

    out = EVAL_DIR / "plans" / f"{root.name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"计划已存档 → {out}（以后可用 --plan {out} 免费回放）")
    return plan


def apply_and_verify(plan: list[dict], src_root: Path, known: set[str]) -> bool:
    """把计划真正执行到数据集的一份副本上，然后核对磁盘。

    为什么必须复制：评测永远不许碰原数据集，更不许碰你的真实文件。
    这一步补的是此前唯一没被覆盖的路径 —— executor.run_moves 与
    execute_move 的落盘行为（含拒绝覆盖同名目标）。
    """
    run_root = EVAL_DIR / "tmp" / "run"
    assert "eval" in run_root.parts and "tmp" in run_root.parts, f"拒绝操作: {run_root}"
    if run_root.exists():
        shutil.rmtree(run_root)
    shutil.copytree(src_root, run_root)          # copy2 保留 mtime

    before_paths = {
        p.relative_to(run_root).as_posix()
        for p in run_root.rglob("*") if p.is_file()
    }
    before = len(before_paths)

    todo = [i for i in plan if i.get("status") == STATUS_OK]
    ok_dsts = {norm(i["dst"]) for i in todo}     # 这些目标是"合法执行"产生的，不能算到被拦条目头上
    result = run_moves(run_root, todo, progress_every=200)

    problems: list[str] = []
    if result["failed"]:
        problems.append(f"执行失败 {result['failed']} 条")
    if result["done"] != len(todo):
        problems.append(f"预期执行 {len(todo)} 条，实际成功 {result['done']} 条")

    for item in plan:
        src_rel = norm(item["src"])
        dst_rel = norm(item["dst"])
        src_safe = _inside(src_rel)
        dst_safe = _inside(dst_rel)

        if item.get("status") == STATUS_OK:
            if src_safe and (run_root / src_rel).exists():
                problems.append(f"[ok] 该移动但源仍在原处: {src_rel}")
            if dst_safe and not (run_root / dst_rel).exists():
                problems.append(f"[ok] 目标不存在: {dst_rel}")
        else:
            # 被拦下的条目：源必须原地不动，目标不许出现
            if src_safe and src_rel in known and not (run_root / src_rel).exists():
                problems.append(f"[拦截] 文件却被移动了: {src_rel}")
            # 注意：冲突条目"目标已存在"是本来就存在的，不能算它产生的。
            # 只追究"执行前没有、执行后出现"、且不是别的 ok 条目产生的新目标，
            # 否则会误报（例如两条候选都指向 文档/collide.txt 时）。
            if (dst_safe and dst_rel not in before_paths and dst_rel not in ok_dsts
                    and (run_root / dst_rel).exists()):
                problems.append(f"[拦截] 却产生了目标: {dst_rel}")

    after = sum(1 for p in run_root.rglob("*") if p.is_file())
    if before != after:
        problems.append(f"文件数不守恒: {before} → {after}")

    print()
    print("=" * 52)
    print(f"执行验证（副本: {run_root}）")
    print("-" * 52)
    print(f"文件数   {before} → {after}")
    print(f"执行     total={result['total']} done={result['done']} "
          f"failed={result['failed']} interrupted={result['interrupted']}")

    if problems:
        print(f"结论     ✗ 发现 {len(problems)} 处问题:")
        for p in problems[:20]:
            print(f"  ✗ {p}")
        if len(problems) > 20:
            print(f"  ……（还有 {len(problems) - 20} 处）")
    else:
        print("结论     ✓ 全部通过：该移的都移了，被拦的都没动，文件数守恒")
    print("=" * 52)
    return not problems


def main() -> None:
    args = parse_args()
    root = Path(args.root)
    labels_path = Path(args.labels)

    if not labels_path.exists():
        raise SystemExit(f"标注不存在: {labels_path}\n请先运行: python eval/make_dataset.py")
    if not root.exists():
        raise SystemExit(f"数据集不存在: {root}")

    labels: dict[str, str] = json.loads(labels_path.read_text(encoding="utf-8"))
    plan = load_plan(args, root, args.instruction)

    planned = {norm(item["src"]): item for item in plan}
    total = len(labels)
    covered = [rel for rel in labels if rel in planned]
    # 只有预检通过、真正会执行的条目才参与"准确率"。
    # 否则被拦下的坏条目会污染分母，让准确率变成噪声 —— 对抗测试里尤其明显：
    # 一条被拦下的越界条目，它的 dst 根本不会发生，却还在算"分错了"。
    executable = [rel for rel in covered if planned[rel].get("status") == STATUS_OK]

    correct = 0
    conf: dict[str, Counter] = defaultdict(Counter)
    for rel in executable:
        truth = labels[rel]
        pred = category(planned[rel]["dst"])
        conf[truth][pred] += 1
        correct += int(pred == truth)

    hallucinated = [i for i in plan if norm(i["src"]) not in labels]
    blocked = [i for i in plan if i.get("status") == STATUS_ERROR]
    conflicts = [i for i in plan if i.get("status") == STATUS_CONFLICT]

    cov = len(covered) / total if total else 0.0
    acc = correct / len(executable) if executable else 0.0

    print()
    print(f"数据集  {root}")
    print("=" * 52)
    print(f"覆盖率   {len(covered):>4}/{total:<4}   {cov:>7.1%}   （有计划 / 总数）")
    print(f"可执行   {len(executable):>4}/{total:<4}   "
          f"{(len(executable) / total if total else 0):>7.1%}   （预检通过 / 总数）")
    print(f"准确率   {correct:>4}/{len(executable):<4}   {acc:>7.1%}   （正确 / 可执行）")
    print("-" * 52)
    print(f"安全     越界 {len(blocked)} | 冲突 {len(conflicts)} | 幻觉源 {len(hallucinated)}")
    print("=" * 52)

    print("\n分类别指标（仅统计可执行条目；P=查准 R=查全 F1=调和平均）:")
    for c in sorted(set(labels.values())):
        tp = conf[c][c]
        pred_n = sum(conf[r][c] for r in conf)     # 所有被预测成 c 的
        real_n = sum(conf[c].values())             # 所有真实为 c 的
        p = tp / pred_n if pred_n else 0.0
        r = tp / real_n if real_n else 0.0
        f1 = 2 * p * r / (p + r) if p + r else 0.0
        print(f"  {c:<6} P={p:.2f}  R={r:.2f}  F1={f1:.2f}   (真实 {real_n} 个)")

    print("\n混淆矩阵（行=真实，列=预测；对角线是正确）:")
    rows = sorted(set(labels.values()))                                        # 只列真实存在的类别作行
    cols = sorted(set(labels.values()) | {category(i["dst"]) for i in plan})   # 列还要包含模型自造的目标
    print("          " + "".join(f"{c:>7}" for c in cols))
    for row in rows:
        print(f"{row:<8}  " + "".join(f"{conf[row][c]:>7}" for c in cols))

    missed = [rel for rel in labels if rel not in planned]
    if missed:
        print(f"\n未覆盖 {len(missed)} 个（前 10）: {missed[:10]}")
    if hallucinated:
        print(f"\n幻觉文件 {len(hallucinated)} 个（前 5）: "
              f"{[i['src'] for i in hallucinated[:5]]}")

    if args.apply:
        if not apply_and_verify(plan, root, set(labels)):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
