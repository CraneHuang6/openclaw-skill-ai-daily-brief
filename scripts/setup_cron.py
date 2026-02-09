#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

JOB_NAME = "AI日报-21源"


def run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="安装或更新 AI 日报 cron")
    parser.add_argument("--workspace", default="/Users/crane/.openclaw/workspace")
    parser.add_argument("--tz", default="Asia/Shanghai")
    parser.add_argument("--cron", default="0 9 * * *")
    args = parser.parse_args()

    workspace = Path(args.workspace)
    script = workspace / "skills" / "ai-daily-brief" / "scripts" / "run_ai_daily.py"
    sources = workspace / "skills" / "ai-daily-brief" / "config" / "sources.yaml"
    scoring = workspace / "skills" / "ai-daily-brief" / "config" / "scoring.yaml"
    db = workspace / "state" / "ai-daily-brief.db"
    out_dir = workspace / "outputs" / "ai-daily"

    message = (
        "【AI日报-21源】现在是北京时间09:00，请执行以下流程：\n"
        f"1) 运行命令：python3 {script} --config {sources} --scoring-config {scoring} --db {db} --window-hours 24 --top-k 10 --out {out_dir} --mode scheduled --mark-reported true\n"
        "2) 若最近24小时无新增 AI 命中，发送无更新提醒；若有命中，发送详细中文日报\n"
        "3) 回复时必须附上日报文件绝对路径和抓取统计"
    )

    jobs_raw = run(["openclaw", "cron", "list", "--json"])
    jobs_data = json.loads(jobs_raw)
    jobs = jobs_data.get("jobs", [])

    existing = None
    for job in jobs:
        if job.get("name") == JOB_NAME:
            existing = job
            break

    if existing:
        job_id = existing["id"]
        run(
            [
                "openclaw",
                "cron",
                "edit",
                job_id,
                "--name",
                JOB_NAME,
                "--cron",
                args.cron,
                "--tz",
                args.tz,
                "--session",
                "isolated",
                "--wake",
                "next-heartbeat",
                "--message",
                message,
                "--announce",
                "--agent",
                "main",
                "--enable",
            ]
        )
        print(json.dumps({"action": "updated", "job_id": job_id, "name": JOB_NAME}, ensure_ascii=False))
        return 0

    add_out = run(
        [
            "openclaw",
            "cron",
            "add",
            "--name",
            JOB_NAME,
            "--cron",
            args.cron,
            "--tz",
            args.tz,
            "--session",
            "isolated",
            "--wake",
            "next-heartbeat",
            "--message",
            message,
            "--announce",
            "--agent",
            "main",
            "--json",
        ]
    )

    try:
        add_data = json.loads(add_out)
        job_id = add_data.get("job", {}).get("id") or add_data.get("id")
    except Exception:
        job_id = None

    if not job_id:
        refreshed = json.loads(run(["openclaw", "cron", "list", "--json"]))
        for job in refreshed.get("jobs", []):
            if job.get("name") == JOB_NAME:
                job_id = job.get("id")
                break

    print(json.dumps({"action": "created", "job_id": job_id, "name": JOB_NAME}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
