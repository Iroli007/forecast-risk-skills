#!/usr/bin/env python3
"""Minimal two-pool asset ledger & Obsidian summary generator for futures-risk.

Zero external dependencies. Does NOT touch any bank or exchange API.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import pathlib
import sys

LEDGER_DIR = pathlib.Path(os.environ.get("FUTURES_JOURNAL_DIR", os.path.expanduser("~/ObsidianVault/04-期货实盘与归因账本")))
CSV_PATH = LEDGER_DIR / "资产总账.csv"
OVERVIEW_PATH = LEDGER_DIR / "_资产总览.md"
HEADERS = ["date", "pool1_trade", "pool2_safe", "net_flow_pool1", "net_flow_pool2", "note"]


def ensure_csv() -> None:
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    if not CSV_PATH.exists():
        with CSV_PATH.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(HEADERS)


def load_rows() -> list[dict]:
    ensure_csv()
    rows = []
    with CSV_PATH.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if not r.get("date"):
                continue
            rows.append(
                {
                    "date": r["date"].strip(),
                    "pool1": float(r.get("pool1_trade") or 0),
                    "pool2": float(r.get("pool2_safe") or 0),
                    "flow1": float(r.get("net_flow_pool1") or 0),
                    "flow2": float(r.get("net_flow_pool2") or 0),
                    "note": (r.get("note") or "").strip(),
                }
            )
    return rows


def detect_stage(total: float) -> tuple[str, float | None, float | None, str]:
    """Return (stage_name, trigger_cap_pct, target_pct, rule_text)."""
    if total < 70_000:
        return "0A · 种子验证期 (0→7w)", None, 100.0, "不拆池；每相对高水位翻倍（+100%），单向抽 50% 净利润回池 2"
    if total < 1_000_000:
        return "0B · 防返贫加速期 (7w→100w)", 25.0, 20.0, "池 1 超总身家 25% 时，将超出 20% 的利润单向提进池 2"
    if total < 5_000_000:
        return "1 · 百万守成复利期 (100w→500w)", 20.0, 15.0, "池 1 超总身家 20% 时，将超出 15% 的利润单向提进池 2"
    return "2 · 生命周期自由期 (500w+)", 15.0, 10.0, "池 1 超总身家 15% 时，将超出 10% 的利润单向提进池 2"


def compute_stats(rows: list[dict]) -> dict:
    if not rows:
        return {"count": 0}
    last = rows[-1]
    first = rows[0]
    total = last["pool1"] + last["pool2"]
    p1_pct = (last["pool1"] / total * 100.0) if total > 0 else 0.0
    stage, cap_pct, target_pct, rule = detect_stage(total)

    # Strip internal/external flows from pool 1 to approximate pure trading PnL since row 0
    # Change in pool1 = (last.pool1 - first.pool1) - sum(flow1 for rows[1:])
    flows_after_first_p1 = sum(r["flow1"] for r in rows[1:])
    est_trade_pnl = (last["pool1"] - first["pool1"]) - flows_after_first_p1
    total_ext_savings = sum(r["flow2"] for r in rows[1:])

    action = "保持现状"
    if cap_pct is not None and total > 0:
        if p1_pct > cap_pct:
            withdraw = last["pool1"] - total * (target_pct / 100.0)
            action = f"⚠️ 触发封顶！建议单向提现 **{withdraw:,.0f}** 元进池 2，压回 {target_pct:.0f}%，并开交易所 72h 冷静期"
        else:
            gap_amt = total * (cap_pct / 100.0) - last["pool1"]
            action = f"安全（距 {cap_pct:.0f}% 提现线还差约 {gap_amt:,.0f} 元）"

    return {
        "count": len(rows),
        "last": last,
        "total": total,
        "p1_pct": p1_pct,
        "stage": stage,
        "rule": rule,
        "est_trade_pnl": est_trade_pnl,
        "total_ext_savings": total_ext_savings,
        "action": action,
    }


def write_overview(rows: list[dict], st: dict) -> None:
    today = dt.date.today().isoformat()
    if st["count"] == 0:
        md = f"""# 双池资产总览

> [!note] 自动生成总览（最后同步：`{today}`）
> 数据源：`资产总账.csv`（每月 1 号花 10 秒运行 `ledger.py add` 记录，不接任何银行网银爬虫）
> - **当前记录数**：0 条
> - **录入示例**：
>   ```bash
>   python3 ~/.agents/skills/futures-risk/scripts/ledger.py add --pool1 10000 --pool2 50000 --note "月初盘点"
>   ```

## 物理锁提醒（每月/每次提现顺手核对）
- [ ] 池 2 利润放入 **7–30 天封闭理财 / 定期 / T+1 债基** 或无快捷支付的独立卡，拉高补血摩擦力
- [ ] 触发大赚提现后，去币安 / OKX 合约设置开启 **72h 官方冷静期（Cooling-off Period）**
- [ ] 阶梯 0 尽量保持 **单品种持仓**（避免同向高相关叠加风险）

## 历史快照（最新 24 条）

| 日期 | 池 1（合约） | 池 2（安全） | 总资产 | 池 1 占比 | 净转入/提现(池1) | 主业注入(池2) | 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 暂无记录 | - | - | - | - | - | - | - |
"""
    else:
        last = st["last"]
        table_rows = []
        for r in reversed(rows[-24:]):
            tot = r["pool1"] + r["pool2"]
            pct = (r["pool1"] / tot * 100.0) if tot > 0 else 0.0
            table_rows.append(
                f"| {r['date']} | {r['pool1']:,.0f} | {r['pool2']:,.0f} | {tot:,.0f} | {pct:.1f}% | {r['flow1']:+,.0f} | {r['flow2']:+,.0f} | {r['note'] or '-'} |"
            )
        md = f"""# 双池资产总览

> [!note] 自动生成总览（最后同步：`{today}`）
> 数据源：`资产总账.csv`（严禁手改本表，使用 `ledger.py add` / `ledger.py status` 刷新）
> - **最新盘点日**：`{last['date']}` ｜ **总资产**：`{st['total']:,.0f}` 元
> - **池 1（合约作战池）**：`{last['pool1']:,.0f}` 元（占 **`{st['p1_pct']:.1f}%`**）｜ **池 2（安全蓄水池）**：`{last['pool2']:,.0f}` 元
> - **所处阶段**：`{st['stage']}`
> - **阶段规则**：{st['rule']}
> - **当前动作**：{st['action']}
> - **累计估算交易盈亏（剔除池 1 净转入转出）**：`{st['est_trade_pnl']:+,.0f}` 元 ｜ **累计主业注入池 2**：`{st['total_ext_savings']:+,.0f}` 元

## 物理锁提醒
- [ ] 池 2 资金放 **7–30 天封闭理财 / 定期 / T+1 债基**（防盘中冲动回流补血）
- [ ] 大赚提现后去币安 / OKX 合约设置开启 **72h 官方冷静期**
- [ ] 阶梯 0 尽量保持 **单品种持仓**（避免同向高相关叠加）

## 历史快照（最新 24 条）

| 日期 | 池 1（合约） | 池 2（安全） | 总资产 | 池 1 占比 | 净转入/提现(池1) | 主业注入(池2) | 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
{chr(10).join(table_rows)}
"""
    OVERVIEW_PATH.write_text(md, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Two-pool asset ledger for futures-risk")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Append one asset snapshot and refresh overview")
    p_add.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD")
    p_add.add_argument("--pool1", type=float, required=True, help="Pool 1 futures balance")
    p_add.add_argument("--pool2", type=float, required=True, help="Pool 2 safe reserve balance")
    p_add.add_argument("--flow1", type=float, default=0.0, help="Net deposit(+) or withdrawal(-) to Pool 1 since last entry")
    p_add.add_argument("--flow2", type=float, default=0.0, help="External savings added to Pool 2 since last entry (exclude transfers from Pool 1)")
    p_add.add_argument("--note", default="", help="Optional note")

    sub.add_parser("status", help="Print status and refresh _资产总览.md")
    args = parser.parse_args()

    ensure_csv()
    if args.cmd == "add":
        with CSV_PATH.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow([args.date, args.pool1, args.pool2, args.flow1, args.flow2, args.note])

    rows = load_rows()
    st = compute_stats(rows)
    write_overview(rows, st)

    if st["count"] == 0:
        print(f"OK (0 entries). Overview refreshed: {OVERVIEW_PATH}")
    else:
        print(f"Date: {st['last']['date']} | Total: {st['total']:,.0f} | Pool1: {st['last']['pool1']:,.0f} ({st['p1_pct']:.1f}%) | Pool2: {st['last']['pool2']:,.0f}")
        print(f"Stage: {st['stage']}")
        print(f"Action: {st['action']}")
        print(f"Est. Trading PnL (ex-flows): {st['est_trade_pnl']:+,.0f} | Ext. Savings -> Pool2: {st['total_ext_savings']:+,.0f}")
        print(f"Overview refreshed: {OVERVIEW_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
