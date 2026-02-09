---
name: ai-daily-brief
description: 自动抓取并汇总21个AI资讯源，筛选最近24小时内容，按“影响力+与用户相关性（可立即上手工具与认知观点）”排序生成中文AI日报。用于每日9点定时投递、增量去重、Top10精选与源健康诊断。
---

# AI Daily Brief

生成中文AI日报，默认覆盖21个固定信息源并支持配置扩展。

## 用法

```bash
python3 scripts/run_ai_daily.py \
  --config config/sources.yaml \
  --scoring-config config/scoring.yaml \
  --db /Users/crane/.openclaw/workspace/state/ai-daily-brief.db \
  --window-hours 24 \
  --top-k 10 \
  --out /Users/crane/.openclaw/workspace/outputs/ai-daily/ \
  --mode manual \
  --mark-reported false
```

## 输出

- 日报文件：`/Users/crane/.openclaw/workspace/outputs/ai-daily/ai-daily-YYYY-MM-DD.md`
- 运行日志：`/Users/crane/.openclaw/workspace/state/ai-daily-runs/run-<id>.json`
- 数据库存储：`/Users/crane/.openclaw/workspace/state/ai-daily-brief.db`

## 特性

- 严格最近24小时窗口
- SQLite 跨天去重，避免重复发送
- Top10 不足则按实际条数输出
- 无命中时仍生成“无更新提醒”
- 每个源记录抓取健康状态与失败原因
