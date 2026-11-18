"""v2 数据集：加入"扩展名决定不了"的样本，让评测真正有区分度。

v1 的结论：类别完全由扩展名决定 → 规则基线 99.7%，LLM 毫无增益。
v2 加入两类必须"理解"才能分对的样本：

A. 内容型（40 个 .txt，正文写着"发票号码 / 金额"）→ 期望归入 财务
   规则基线只看扩展名 → 必然全错。
   Agent 必须调 read_file 读正文才能分对 —— 这条测的是"能不能读内容"。

B. 命名型（30 个 .png，文件名含"屏幕截图"）→ 期望归入 截图
   纯扩展名规则 → 必然全错。
   但注意：这只要"再加一条文件名规则"就能解决 —— 评测正是要暴露
   "能用规则解决的，就不该交给 LLM" 这件事。

用法：
    python eval/make_dataset_v2.py

    # 基线
    python eval/baseline.py --root eval/tmp/dataset_v2 --out eval/plans/baseline_v2.json
    python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json ^
        --plan eval/plans/baseline_v2.json

    # Agent（指令要写清楚内容规则）
    python eval/run_eval.py --root eval/tmp/dataset_v2 --labels eval/labels_v2.json ^
        --instruction "整理到：财务（正文含'发票'的）、截图（文件名含'屏幕截图'的）、文档、图片、表格、音频、压缩包" ^
        --api-key sk-xxx --model deepseek-chat
"""

from __future__ import annotations

import json
import os
import random
import shutil
from datetime import datetime, timedelta
from pathlib import Path

SEED = 20240202
EVAL_DIR = Path(__file__).resolve().parent
OUT = EVAL_DIR / "tmp" / "dataset_v2"
LABELS_PATH = EVAL_DIR / "labels_v2.json"

# 扩展名决定的类别
SPEC: dict[str, list[str]] = {
    "文档": [".md"],
    "图片": [".jpg"],
    "表格": [".csv", ".xlsx"],
    "音频": [".mp3", ".wav"],
    "压缩包": [".zip", ".7z"],
}

EXT_COUNT = 200        # 纯扩展名可判定的样本
INVOICE_COUNT = 40     # 内容型：正文含"发票"
SCREENSHOT_COUNT = 30  # 命名型：文件名含"屏幕截图"
PHOTO_COUNT = 30       # 命名型对照：IMG_*.png
NOTE_COUNT = 10        # 普通 txt（正文不含发票字样）

INVOICE_TEXT = "发票号码: {no}\n金额: {amt} 元\n税额: {tax} 元\n开票日期: {date}"
NOTE_TEXT = "会议纪要\n主题: {topic}\n参会人: 张、李、王\n记录人: 赵"


def main() -> None:
    # 安全护栏：只允许删除 eval/tmp 下的目录
    assert "eval" in OUT.parts and "tmp" in OUT.parts, f"拒绝操作: {OUT}"
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    rng = random.Random(SEED)
    labels: dict[str, str] = {}

    def write_file(rel: str, data: bytes | str) -> None:
        path = OUT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")
        ts = (datetime(2022, 1, 1) + timedelta(days=rng.randint(0, 1000))).timestamp()
        os.utime(path, (ts, ts))

    # ---------- 1) 扩展名可判定的样本 ----------
    for i in range(EXT_COUNT):
        category = rng.choice(list(SPEC))
        ext = rng.choice(SPEC[category])
        sub = f"sub{i % 5}" if rng.random() < 0.3 else ""
        name = f"f{i:04d}{ext}"
        rel = f"{sub}/{name}" if sub else name
        write_file(rel, b"x" * rng.randint(64, 4096))
        labels[rel] = category

    # ---------- 2) 内容型：正文含"发票" → 财务 ----------
    for i in range(INVOICE_COUNT):
        rel = f"doc/inv_{i:03d}.txt"      # ← 文件名中性，不含"发票"二字
        write_file(rel, INVOICE_TEXT.format(
            no=f"31{i:06d}", amt=rng.randint(100, 90000),
            tax=rng.randint(10, 9000), date="2024-0%d-1%d" % (rng.randint(1, 9), rng.randint(0, 9)),
        ))
        labels[rel] = "财务"

    # ---------- 3) 普通 txt：正文不含发票 → 文档 ----------
    for i in range(NOTE_COUNT):
        rel = f"doc/note_{i:03d}.txt"     # ← 同样中性
        write_file(rel, NOTE_TEXT.format(topic=f"第 {i + 1} 周例会"))
        labels[rel] = "文档"

    # ---------- 4) 命名型：文件名含"屏幕截图" → 截图 ----------
    for i in range(SCREENSHOT_COUNT):
        name = f"屏幕截图 2024-0{rng.randint(1, 9)}-1{rng.randint(0, 9)} {100000 + i}.png"
        write_file(name, b"\x89PNG" + b"x" * rng.randint(500, 3000))
        labels[name] = "截图"

    # ---------- 5) 命名型对照：IMG_*.png → 图片 ----------
    for i in range(PHOTO_COUNT):
        name = f"IMG_{2000 + i}.png"
        write_file(name, b"\x89PNG" + b"x" * rng.randint(500, 3000))
        labels[name] = "图片"

    # ---------- 6) 坏样本：同名文件（测方案内冲突） ----------
    for k in range(5):
        for dup_dir in ("dupA", "dupB"):
            rel = f"{dup_dir}/same{k}.txt"
            write_file(rel, NOTE_TEXT.format(topic=f"重复 {k}"))
            labels[rel] = "文档"

    # ---------- 7) 坏样本：无扩展名 ----------
    write_file("README", "no ext")
    labels["README"] = "文档"

    LABELS_PATH.write_text(
        json.dumps(labels, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    print(f"生成 {len(labels)} 个文件 → {OUT}")
    print(f"标注          → {LABELS_PATH}")
    print()
    print("预期结果（这就是 v2 的意义）:")
    print("  规则基线: 财务 40 个全错（txt→文档）、截图 30 个全错（png→图片）")
    print("  → 准确率预计 ~78%，明显低于 v1 的 99.7%")
    print("  → Agent 要赢，必须真的去 read_file 读正文")


if __name__ == "__main__":
    main()
