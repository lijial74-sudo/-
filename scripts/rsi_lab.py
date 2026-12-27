#!/usr/bin/env python3
"""dafeiyu-lite Code-RSI 实验命令行工具（诊断扫描 / 离线基准验证 / 账本汇总）。

用法示例：
    python scripts/rsi_lab.py scan
    python scripts/rsi_lab.py report --db runtime/rsi_lab.sqlite3
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dafeiyu_lite.rsi import RsiLedger, scan_codebase_diagnostics  # noqa: E402


def cmd_scan(args: argparse.Namespace) -> int:
    findings = scan_codebase_diagnostics(REPO_ROOT)
    if args.json:
        print(json.dumps([f.to_dict() for f in findings], ensure_ascii=False, indent=2))
        return 0
    print(f"Code-RSI 静态体检共发现 {len(findings)} 条候选工程信号：")
    for f in findings:
        print(f"  [{f.severity.upper():6s}] {f.finding_id} ({f.category}) {f.rel_path}:{f.lineno} {f.symbol} -> {f.summary}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"账本文件不存在：{db_path}", file=sys.stderr)
        return 1
    ledger = RsiLedger(db_path)
    exps = ledger.list_experiments(limit=args.limit)
    payload = {
        "experiments_count": len(exps),
        "activations_24h": ledger.count_activations_last_24h(),
        "m0_stats": ledger.meta_policy_stats("m0_naive"),
        "m1_stats": ledger.meta_policy_stats("m1_structured_surgical"),
        "recent_experiments": exps,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="dafeiyu-lite Code-RSI Lab CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="运行确定性静态代码体检，发现真实潜在 Bug 与性能热点")
    p_scan.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_scan.set_defaults(func=cmd_scan)

    p_rep = sub.add_parser("report", help="导出 SQLite RSI 账本实验统计")
    p_rep.add_argument("--db", required=True, help="SQLite 账本路径")
    p_rep.add_argument("--limit", type=int, default=30, help="最多展示近期实验条数")
    p_rep.set_defaults(func=cmd_report)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
