"""规则基线：不看 LLM，纯按扩展名分类。

为什么需要它：
    没有基线，就没有"提升"。任何 LLM 方案都必须证明自己比"20 行规则"
    更强，否则就是过度工程。这个脚本产出的计划，格式与 Agent 完全一致，
    可以直接喂给 run_eval.py 打分，两者用同一套指标对比。

用法：
    # v1 数据集
    python eval/baseline.py
    python eval/run_eval.py --plan eval/plans/baseline.json

    # v2 数据集（含内容型/命名型样本）
    python eval/baseline.py --root eval/tmp/dataset_v2 --out eval/plans/baseline_v2.json
    python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json ^
        --plan eval/plans/baseline_v2.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL_DIR.parent))

from app.tools import list_files  # noqa: E402

ROOT = EVAL_DIR / "tmp" / "dataset"
OUT = EVAL_DIR / "plans" / "baseline.json"

# 扩展名（不含点） → 目标目录
EXT_TO_DIR = {
    "txt": "文档", "md": "文档",
    "jpg": "图片", "png": "图片",
    "csv": "表格", "xlsx": "表格",
    "mp3": "音频", "wav": "音频",
    "zip": "压缩包", "7z": "压缩包",
}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="规则基线")
    ap.add_argument("--root", default=str(ROOT), help="数据集目录")
    ap.add_argument("--out", default=str(OUT), help="输出计划 JSON 路径")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    root = Path(args.root)
    out_path = Path(args.out)

    if not root.exists():
        raise SystemExit(f"数据集不存在: {root}\n请先运行: python eval/make_dataset.py")

    files = list_files(root, max_items=100_000)
    plan = []

    for f in files:
        name = f["name"]                       # 相对路径，如 "sub1/f0003.txt"
        target = EXT_TO_DIR.get(f["ext"], "其他")
        plan.append({
            "src": name,
            "dst": f"{target}/{Path(name).name}",
            "action": "move",
            "reason": "规则基线：按扩展名",
            "status": "ok",
        })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"基线计划 {len(plan)} 条 → {out_path}")
    print(f"下一步: python eval/run_eval.py --plan {out_path}")


if __name__ == "__main__":
    main()
