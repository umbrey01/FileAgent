"""看一眼审计日志：Agent 到底调了哪些工具、读了哪些文件、每次任务各多少。

用途：验证「模型是真的读了文件，还是只靠文件名猜的」。
如果 read_file 是 0 次，那任何"按内容分类"的正确率都不作数。

关键设计：按 task_id 分组。audit_logs 是累积的，多次运行会混在一起，
不分组就会把上一次的调用算进这一次。

用法：
    python eval/inspect_log.py
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from pathlib import Path

# agent.db 用的是相对路径（跟随当前工作目录），这里假设从项目根目录运行
DB = Path(__file__).resolve().parent.parent / "agent.db"

FILE_PATH_RE = re.compile(r"file_path':\s*'([^']*)'")


def main() -> None:
    if not DB.exists():
        raise SystemExit(f"找不到 {DB}\n请先在项目根目录跑一次 Agent 或 GUI。")

    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)   # 只读打开，不影响正在跑的程序
    try:
        total = conn.execute("select count(*) from audit_logs").fetchone()[0]
        print(f"数据库   {DB}")
        print(f"日志总数 {total}\n")

        # ---------- 按任务分组 ----------
        tasks = list(conn.execute(
            "select task_id, min(created_at) as started, count(*) as n "
            "from audit_logs group by task_id order by min(id)"
        ))
        print(f"共 {len(tasks)} 次任务:")
        print(f"  {'task_id':<10}{'开始时间':<22}{'日志数':<8}{'list_files':<12}{'read_file'}")
        for task_id, started, n in tasks:
            details = [d or "" for (d,) in conn.execute(
                "select detail from audit_logs where task_id = ?", (task_id,)
            )]
            n_list = sum(1 for d in details if "list_files" in d)
            n_read = sum(1 for d in details if "read_file" in d)
            print(f"  {task_id:<10}{started:<22}{n:<8}{n_list:<12}{n_read}")

        # ---------- 最近一次任务：读了哪些文件 ----------
        if not tasks:
            return
        last_task = tasks[-1][0]
        rows = [d or "" for (d,) in conn.execute(
            "select detail from audit_logs where task_id = ? and detail like '%read_file%'",
            (last_task,),
        )]
        paths = []
        for detail in rows:
            m = FILE_PATH_RE.search(detail)
            if m:
                paths.append(m.group(1))

        print(f"\n最近一次任务 {last_task} 读过的文件（去重 {len(set(paths))} 个 / 共 {len(paths)} 次）:")
        if not paths:
            print("  （一个文件都没读 —— 正确率完全靠文件名/扩展名推断）")
        else:
            for p, cnt in sorted(Counter(paths).items()):
                print(f"  {p}  ×{cnt}" if cnt > 1 else f"  {p}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
