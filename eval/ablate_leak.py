"""消融实验：剔除「文件名可推断类别」的泄漏样本后重新度量。

为什么需要这个脚本
------------------
v2 数据集中有 40 个财务样本命名为 `doc/inv_000.txt` 到 `doc/inv_039.txt`。
`inv` 是 invoice 的缩写，模型不读正文也能猜出「财务」—— 这属于数据泄漏，
会让指标虚高。复盘里记录了这一发现，但「剔除之后是多少」需要能一键复现，
否则这个数字就只是口头说法。

结论方向值得注意
----------------
剔除后**准确率上升的是规则基线，不是 Agent**：
那 40 个 `.txt` 对「只按扩展名分类」的基线是必错项，剔掉它们，基线自然变好。
所以这个消融真正证明的是「泄漏低估了基线」，而不是「Agent 靠泄漏拿分」。

用法
----
    python eval/ablate_leak.py                      # 用默认计划复现 README 里的数字
    python eval/ablate_leak.py --pattern inv_       # 换泄漏特征
    python eval/ablate_leak.py --dry-run            # 只准备过滤后的输入，不跑评测
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent
TMP = EVAL_DIR / "tmp"

# 默认要复现的计划：规则基线与 Agent 存档
DEFAULT_PLANS = {
    "规则基线": EVAL_DIR / "plans" / "baseline_v2.json",
    "Agent": EVAL_DIR / "plans" / "dataset_v2.json",
}


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def dump_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def prepare(pattern: str, labels_path: Path) -> tuple[Path, dict[str, Path]]:
    """生成过滤后的标注与计划文件，返回路径。"""
    labels = load_json(labels_path)
    kept_labels = {k: v for k, v in labels.items() if pattern not in k}

    tag = pattern.strip("_") or "leak"
    labels_out = TMP / f"labels_no_{tag}.json"
    dump_json(labels_out, kept_labels)

    plans_out: dict[str, Path] = {}
    for name, plan_path in DEFAULT_PLANS.items():
        if not plan_path.exists():
            continue
        plan = load_json(plan_path)
        kept = [item for item in plan if pattern not in item.get("src", "")]
        out = TMP / f"plan_{tag}_{'baseline' if name == '规则基线' else 'agent'}.json"
        dump_json(out, kept)
        plans_out[name] = out
        print(f"  {name}: {len(plan)} → {len(kept)} 条")

    removed = len(labels) - len(kept_labels)
    print(f"  标注: {len(labels)} → {len(kept_labels)}（剔除 {removed} 条含「{pattern}」的样本）")
    return labels_out, plans_out


def run_eval(labels: Path, plan: Path) -> None:
    cmd = [
        sys.executable,
        str(EVAL_DIR / "run_eval.py"),
        "--root", str(TMP / "dataset_v2"),
        "--labels", str(labels),
        "--plan", str(plan),
    ]
    subprocess.run(cmd, check=False, cwd=str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="剔除泄漏样本后重新度量")
    parser.add_argument("--pattern", default="inv_", help="命中即视为泄漏的文件名片段")
    parser.add_argument("--labels", default=str(EVAL_DIR / "labels_v2.json"))
    parser.add_argument("--dry-run", action="store_true", help="只准备输入，不执行评测")
    args = parser.parse_args()

    print(f"泄漏特征: 「{args.pattern}」")
    labels_out, plans = prepare(args.pattern, Path(args.labels))

    if args.dry_run:
        print("\n已准备过滤后的输入：")
        print(f"  标注 {labels_out}")
        for plan in plans.values():
            print(f"  计划 {plan}")
        return 0

    if not plans:
        print("\n没有找到计划文件。先跑一遍基线或 Agent，生成 eval/plans/*.json。")
        return 1

    for name, plan in plans.items():
        print(f"\n{'=' * 56}\n{name}（已剔除泄漏样本）\n{'=' * 56}")
        run_eval(labels_out, plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
