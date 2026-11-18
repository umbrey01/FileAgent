"""生成确定性的测试目录 + 标注文件。

设计要点：
1. 固定 SEED —— 任何人、任何机器生成的目录完全一致，评测才可复现
2. 文件名中性（f0001.txt），绝不含类别信息 —— 防止"看着文件名就能分类"的数据泄漏
3. 文件与标注由同一份 SPEC 产出，保证两者永远一致（手写标注一定会写错）
4. 故意混入"坏样本"：同名文件、无扩展名文件

用法：
    python eval/make_dataset.py
"""

from __future__ import annotations

import json
import os
import random
import shutil
from datetime import datetime, timedelta
from pathlib import Path

SEED = 20240101
EVAL_DIR = Path(__file__).resolve().parent
OUT = EVAL_DIR / "tmp" / "dataset"
LABELS_PATH = EVAL_DIR / "labels.json"

# 类别 → 该类文件可能出现的扩展名
SPEC: dict[str, list[str]] = {
    "文档": [".txt", ".md"],
    "图片": [".jpg", ".png"],
    "表格": [".csv", ".xlsx"],
    "音频": [".mp3", ".wav"],
    "压缩包": [".zip", ".7z"],
}

FILE_COUNT = 300


def main() -> None:
    # 安全护栏：只允许删除 eval/tmp 下的目录，防止误删别处
    assert "eval" in OUT.parts and "tmp" in OUT.parts, f"拒绝操作: {OUT}"
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    rng = random.Random(SEED)
    labels: dict[str, str] = {}

    for i in range(FILE_COUNT):
        category = rng.choice(list(SPEC))
        ext = rng.choice(SPEC[category])

        # 三成文件放进子目录，模拟真实层级
        sub = f"sub{i % 5}" if rng.random() < 0.3 else ""
        name = f"f{i:04d}{ext}"          # ← 中性命名，防止泄漏答案
        rel = f"{sub}/{name}" if sub else name

        path = OUT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * rng.randint(64, 4096))

        # 打散修改时间，让"按年份归档"这类用例将来也有数据可用
        ts = (datetime(2022, 1, 1) + timedelta(days=rng.randint(0, 1000))).timestamp()
        os.utime(path, (ts, ts))

        labels[rel] = category

    # 坏样本 1：5 组同名文件，用来测"方案内冲突"能否被预检发现
    for k in range(5):
        for dup_dir in ("dupA", "dupB"):
            path = OUT / dup_dir / f"same{k}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("dup", encoding="utf-8")
            labels[f"{dup_dir}/same{k}.txt"] = "文档"

    # 坏样本 2：无扩展名文件（模型很容易归错）
    (OUT / "README").write_text("no ext", encoding="utf-8")
    labels["README"] = "文档"

    LABELS_PATH.write_text(
        json.dumps(labels, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    print(f"生成 {len(labels)} 个文件 → {OUT}")
    print(f"标注          → {LABELS_PATH}")


if __name__ == "__main__":
    main()
