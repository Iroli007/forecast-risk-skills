#!/usr/bin/env python3
"""Minimal two-pool asset ledger & Obsidian summary generator for futures-risk.

Zero external dependencies. Does NOT touch any bank or exchange API.
Features:
  - Dynamic 0A boundary anchored to annual net savings (`--annual-savings` / `ANNUAL_NET_SAVINGS`, default 70,000);
  - Stage 0A high-water-mark doubling detector (`>= 2x` triggers 50% net-profit one-way skim to Pool 2);
  - Stage 0B / 1 / 2 wave-exhaustion trailing withdrawal (`-16%` pullback from Pool 1 wave peak -> skim back to target %)
    + anti-blowup super-bull safety fuse (`45%->28%` in 0B, `35%->22%` in Stage 1, `25%->15%` in Stage 2);
  - Dual graduation lock check against sibling `实盘流水.csv` (30+ disciplined +EV trades & zero recent violations);
  - Built-in deterministic self-tests (`python3 ledger.py test`).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import pathlib
import sys
import tempfile

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import risk as risk_engine  # noqa: E402

DEFAULT_LEDGER_DIR = pathlib.Path(
    os.environ.get("FUTURES_JOURNAL_DIR", os.path.expanduser("~/ObsidianVault/04-期货实盘与归因账本"))
)
DEFAULT_ANNUAL_SAVINGS = float(os.environ.get("ANNUAL_NET_SAVINGS", "70000"))
WAVE_EXHAUST_PULLBACK_PCT = 16.0
ASSET_CSV_NAME = "资产总账.csv"
OVERVIEW_MD_NAME = "_资产总览.md"
HEADERS = ["date", "pool1_trade", "pool2_safe", "net_flow_pool1", "net_flow_pool2", "note"]


def ensure_csv(ledger_dir: pathlib.Path = DEFAULT_LEDGER_DIR) -> pathlib.Path:
    ledger_dir.mkdir(parents=True, exist_ok=True)
    csv_path = ledger_dir / ASSET_CSV_NAME
    if not csv_path.exists():
        with csv_path.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(HEADERS)
    return csv_path


def load_rows(ledger_dir: pathlib.Path = DEFAULT_LEDGER_DIR) -> list[dict]:
    csv_path = ensure_csv(ledger_dir)
    rows = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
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


def detect_stage(
    total: float,
    annual_savings: float = DEFAULT_ANNUAL_SAVINGS,
) -> dict:
    """Return stage parameters dict for 0A / 0B / 1 / 2."""
    s_wan = f"{annual_savings / 10000:g}w"
    if total < annual_savings:
        return {
            "name": f"0A · 种子验证期 (0→{s_wan})",
            "is_0a": True,
            "target_pct": 100.0,
            "active_min_pct": None,
            "fuse_pct": None,
            "fuse_trim_pct": None,
            "rule": "不拆池；每相对基准高水位翻倍（+100%），单向抽 50% 净利润回池 2",
        }
    if total < 1_000_000:
        return {
            "name": f"0B · 防返贫加速期 ({s_wan}→100w)",
            "is_0a": False,
            "target_pct": 20.0,
            "active_min_pct": 22.0,
            "fuse_pct": 45.0,
            "fuse_trim_pct": 28.0,
            "rule": "基准 20%；主升浪不削峰，等池 1 从波段峰值回撤 ≥16%（且占比 >22%）一把提回 20%｜超 45% 触发防爆锁先压回 28%",
        }
    if total < 5_000_000:
        return {
            "name": "1 · 百万守成复利期 (100w→500w)",
            "is_0a": False,
            "target_pct": 15.0,
            "active_min_pct": 18.0,
            "fuse_pct": 35.0,
            "fuse_trim_pct": 22.0,
            "rule": "基准 15%；主升浪不削峰，等池 1 从波段峰值回撤 ≥16%（且占比 >18%）一把提回 15%｜超 35% 触发防爆锁先压回 22%",
        }
    return {
        "name": "2 · 生命周期自由期 (500w+)",
        "is_0a": False,
        "target_pct": 10.0,
        "active_min_pct": 13.0,
        "fuse_pct": 25.0,
        "fuse_trim_pct": 15.0,
        "rule": "基准 10%；主升浪不削峰，等池 1 从波段峰值回撤 ≥16%（且占比 >13%）一把提回 10%｜超 25% 触发防爆锁先压回 15%",
    }


def _compute_0a_anchor_hwm(rows: list[dict]) -> float:
    """Track Pool 1 baseline HWM for Stage 0A 2x doubling skim."""
    anchor = 0.0
    for idx, r in enumerate(rows):
        p1 = r["pool1"]
        fl1 = r["flow1"]
        if idx == 0 or anchor <= 0:
            anchor = max(0.0, p1)
            continue
        if fl1 < 0:
            anchor = max(0.0, p1)
        elif fl1 > 0:
            anchor += fl1
    return anchor


def _compute_wave_peak_p1(rows: list[dict]) -> float:
    """Track current bull-wave Pool 1 peak (resets after a profit withdrawal `flow1 < 0`)."""
    peak = 0.0
    for idx, r in enumerate(rows):
        p1 = max(0.0, r["pool1"])
        fl1 = r["flow1"]
        if idx == 0 or peak <= 0:
            peak = p1
            continue
        if fl1 < 0:
            # Post-withdrawal balance starts the fresh wave baseline
            peak = p1
        elif fl1 > 0:
            # External capital added shifts prior peak baseline up by deposit amount
            peak = max(peak + fl1, p1)
        else:
            peak = max(peak, p1)
    return peak


def _check_skill_graduation(ledger_dir: pathlib.Path, today: dt.date) -> dict:
    journal_csv = ledger_dir / risk_engine.JOURNAL_CSV_NAME
    if not journal_csv.is_file():
        return {
            "ready_for_tier1": False,
            "best_count": 0,
            "qualifying_strategies": [],
        }
    j_rows = risk_engine._load_journal_rows(str(ledger_dir))
    t1 = risk_engine._evaluate_tier1_status(j_rows, today=today, strategy=None)
    return {
        "ready_for_tier1": t1["ready_for_tier1"],
        "best_count": t1["best_single_strategy_disciplined_count"],
        "qualifying_strategies": t1["qualifying_strategies"],
    }


def compute_stats(
    rows: list[dict],
    ledger_dir: pathlib.Path = DEFAULT_LEDGER_DIR,
    annual_savings: float = DEFAULT_ANNUAL_SAVINGS,
    today: dt.date | None = None,
) -> dict:
    if not rows:
        return {"count": 0, "annual_savings": annual_savings}
    today_d = today or dt.date.today()
    last = rows[-1]
    first = rows[0]
    total = last["pool1"] + last["pool2"]
    p1_pct = (last["pool1"] / total * 100.0) if total > 0 else 0.0
    stg = detect_stage(total, annual_savings=annual_savings)
    stage = stg["name"]
    rule = stg["rule"]

    flows_after_first_p1 = sum(r["flow1"] for r in rows[1:])
    est_trade_pnl = (last["pool1"] - first["pool1"]) - flows_after_first_p1
    total_ext_savings = sum(r["flow2"] for r in rows[1:])

    grad = _check_skill_graduation(ledger_dir, today=today_d)
    if grad["ready_for_tier1"]:
        strats = "、".join(grad["qualifying_strategies"])
        skill_lock = f"✅ 已解锁阶梯 1（证实 +EV 策略：{strats}）"
    else:
        skill_lock = (
            f"🔒 阶梯 0 能力锁未解（最高单策略守纪样本 `{grad['best_count']}/30`）："
            "场内须继续死守阶梯 0（1% 常规风控、禁即时反手）直至拿到毕业证"
        )

    anchor_hwm = _compute_0a_anchor_hwm(rows)
    wave_peak_p1 = _compute_wave_peak_p1(rows)
    wave_dd_pct = ((1.0 - last["pool1"] / wave_peak_p1) * 100.0) if wave_peak_p1 > 0 else 0.0

    action = "保持现状"
    if stg["is_0a"]:
        if anchor_hwm > 0:
            target_2x = 2.0 * anchor_hwm
            if last["pool1"] >= target_2x - 1e-6:
                net_gain = last["pool1"] - anchor_hwm
                skim = net_gain * 0.50
                action = (
                    f"⚠️ 触发 0A 翻倍里程碑（池 1 `{last['pool1']:,.0f}` ≥ 基准 `{anchor_hwm:,.0f}` 的 2 倍）！"
                    f"建议单向提现 50% 净利润 **{skim:,.0f}** 元进池 2，并开交易所 72h 冷静期"
                )
            else:
                gap_2x = target_2x - last["pool1"]
                action = (
                    f"安全（0A 基准 `{anchor_hwm:,.0f}` 元，距翻倍提现线 `{target_2x:,.0f}` 元还差约 {gap_2x:,.0f} 元）"
                )
    elif total > 0:
        target_pct = stg["target_pct"]
        active_min_pct = stg["active_min_pct"]
        fuse_pct = stg["fuse_pct"]
        fuse_trim_pct = stg["fuse_trim_pct"]

        if p1_pct > fuse_pct:
            withdraw = last["pool1"] - total * (fuse_trim_pct / 100.0)
            action = (
                f"🔥 触发 {fuse_pct:.0f}% 疯牛防爆保险丝（池 1 占 `{p1_pct:.1f}%`）！"
                f"建议先抽超额利润 **{withdraw:,.0f}** 元锁进池 2（压回 `{fuse_trim_pct:.0f}%` 继续吃主升浪，防高位坐过山车），并开 72h 冷静期"
            )
        elif p1_pct > active_min_pct and wave_dd_pct >= WAVE_EXHAUST_PULLBACK_PCT - 1e-6:
            withdraw = last["pool1"] - total * (target_pct / 100.0)
            action = (
                f"⚠️ 触发主升浪衰竭止盈（池 1 从波段峰值 `{wave_peak_p1:,.0f}` 回撤 `{wave_dd_pct:.1f}%` ≥ {WAVE_EXHAUST_PULLBACK_PCT:.0f}%，当前占 `{p1_pct:.1f}%`）！"
                f"建议一把单向提现 **{withdraw:,.0f}** 元进池 2（压回 `{target_pct:.0f}%` 基准冬眠），并开 72h 冷静期"
            )
        elif p1_pct > active_min_pct:
            trail_line = wave_peak_p1 * (1.0 - WAVE_EXHAUST_PULLBACK_PCT / 100.0)
            action = (
                f"🚀 主升浪奔跑中（暂不削峰提现！波段峰值 `{wave_peak_p1:,.0f}` 元，当前回撤 `{wave_dd_pct:.1f}%`；"
                f"回撤止盈触发位 `{trail_line:,.0f}` 元 [-{WAVE_EXHAUST_PULLBACK_PCT:.0f}%] ｜ 疯牛防爆线 `{fuse_pct:.0f}%`）"
            )
        else:
            action = (
                f"安全巡航（池 1 占 `{p1_pct:.1f}%` ≤ `{active_min_pct:.0f}%` 止盈启动线；当前波段峰值 `{wave_peak_p1:,.0f}` 元）"
            )

        if not grad["ready_for_tier1"]:
            action += " ｜ ⚠️ 注意：总资产虽跨过 0A 门槛，但未满 30 笔守纪 +EV 前场内严禁放大单笔风险比例"

    return {
        "count": len(rows),
        "annual_savings": annual_savings,
        "last": last,
        "total": total,
        "p1_pct": p1_pct,
        "anchor_hwm_0a": anchor_hwm,
        "wave_peak_p1": wave_peak_p1,
        "wave_dd_pct": wave_dd_pct,
        "stage": stage,
        "rule": rule,
        "skill_lock": skill_lock,
        "ready_for_tier1": grad["ready_for_tier1"],
        "est_trade_pnl": est_trade_pnl,
        "total_ext_savings": total_ext_savings,
        "action": action,
    }


def write_overview(
    rows: list[dict],
    st: dict,
    ledger_dir: pathlib.Path = DEFAULT_LEDGER_DIR,
) -> pathlib.Path:
    today = dt.date.today().isoformat()
    overview_path = ledger_dir / OVERVIEW_MD_NAME
    if st["count"] == 0:
        md = f"""# 双池资产总览

> [!note] 自动生成总览（最后同步：`{today}`）
> 数据源：`{ASSET_CSV_NAME}`（每月 1 号或波段拐点花 10 秒运行 `ledger.py add` 记录，不接任何银行网银爬虫）
> - **当前记录数**：0 条（0A 基准年净储蓄：`{st['annual_savings']:,.0f}` 元）
> - **录入示例**：
>   ```bash
>   python3 ~/.agents/skills/futures-risk/scripts/ledger.py add --pool1 10000 --pool2 50000 --note "月初盘点"
>   ```

## 物理锁提醒（每月/每次提现顺手核对）
- [ ] 池 2 利润放入 **国债 / 短债 / 实物黄金 / 7–30 天封闭理财** 或无快捷支付的独立卡，拉高补血摩擦力
- [ ] 触发波段衰竭大额提现或防爆抽成后，去币安 / OKX 合约设置开启 **72h 官方冷静期（Cooling-off Period）**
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
> 数据源：`{ASSET_CSV_NAME}`（严禁手改本表，使用 `ledger.py add` / `ledger.py status` 刷新）
> - **最新盘点日**：`{last['date']}` ｜ **总资产**：`{st['total']:,.0f}` 元（0A 边界年净储蓄：`{st['annual_savings']:,.0f}` 元）
> - **池 1（合约作战池）**：`{last['pool1']:,.0f}` 元（占 **`{st['p1_pct']:.1f}%`**，本轮波段峰值 `{st['wave_peak_p1']:,.0f}` 元 / 回撤 `{st['wave_dd_pct']:.1f}%`）｜ **池 2（安全蓄水池）**：`{last['pool2']:,.0f}` 元
> - **资金阶段**：`{st['stage']}`
> - **能力验证锁**：{st['skill_lock']}
> - **阶段规则**：{st['rule']}
> - **当前动作**：{st['action']}
> - **累计估算交易盈亏（剔除池 1 净转入转出）**：`{st['est_trade_pnl']:+,.0f}` 元 ｜ **累计主业注入池 2**：`{st['total_ext_savings']:+,.0f}` 元

## 物理锁提醒
- [ ] 池 2 资金放 **国债 / 短债 / 实物黄金 / 7–30 天封闭理财**（防盘中冲动回流补血）
- [ ] 触发提现后去币安 / OKX 合约设置开启 **72h 官方冷静期**
- [ ] 阶梯 0 尽量保持 **单品种持仓**（避免同向高相关叠加）

## 历史快照（最新 24 条）

| 日期 | 池 1（合约） | 池 2（安全） | 总资产 | 池 1 占比 | 净转入/提现(池1) | 主业注入(池2) | 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
{chr(10).join(table_rows)}
"""
    overview_path.write_text(md, encoding="utf-8")
    return overview_path


def run_self_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        csv_p = ensure_csv(d)

        # 1) Stage 0A pre-doubling & 2x doubling skim detection + post-skim baseline reset
        with csv_p.open("a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["2026-01-01", 20000, 0, 0, 0, "初始种子"])
            w.writerow(["2026-02-01", 32000, 0, 0, 0, "蓄力中"])
        st1 = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000)
        assert "0A" in st1["stage"]
        assert "还差约 8,000 元" in st1["action"]

        with csv_p.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["2026-03-01", 44000, 0, 0, 0, "翻倍达标"])
        st2 = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000)
        assert "触发 0A 翻倍里程碑" in st2["action"]
        assert "12,000" in st2["action"]

        with csv_p.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["2026-03-02", 32000, 12000, -12000, 0, "提现半利"])
        st3 = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000)
        assert math.isclose(st3["anchor_hwm_0a"], 32000.0, rel_tol=1e-6)
        assert "64,000" in st3["action"]

        # 2) Stage 0B bull wave riding: Pool 1 = 35,000, Pool 2 = 80,000 (30.4% > 22%, fresh peak) -> NO premature cap skim!
        with csv_p.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["2026-04-01", 35000, 80000, 0, 68000, "主升浪推进"])
        st4 = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000, today=dt.date(2026, 4, 1))
        assert "0B" in st4["stage"]
        assert "主升浪奔跑中（暂不削峰提现" in st4["action"]
        assert "未满 30 笔守纪 +EV" in st4["action"]

        # 3) Wave exhaustion pullback: Pool 1 climbs to 50,000 (38.5%), then pulls back -20% to 40,000 (>=16% off peak) -> SKIM to 20%!
        with csv_p.open("a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["2026-05-01", 50000, 80000, 0, 0, "波段冲顶"])
            w.writerow(["2026-05-20", 40000, 80000, 0, 0, "进攻衰竭回撤20%"])
        st_exh = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000, today=dt.date(2026, 5, 20))
        # Total = 120,000 -> 20% target = 24,000 -> withdraw 40,000 - 24,000 = 16,000
        assert "触发主升浪衰竭止盈" in st_exh["action"]
        assert "16,000" in st_exh["action"]

        # Execute withdrawal (-16,000 -> pool1=24,000, pool2=96,000): wave_peak resets to 24,000
        with csv_p.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["2026-05-21", 24000, 96000, -16000, 0, "衰竭止盈落袋"])
        st_reset = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000, today=dt.date(2026, 5, 21))
        assert math.isclose(st_reset["wave_peak_p1"], 24000.0, rel_tol=1e-6)
        assert "安全巡航" in st_reset["action"]

        # 4) Super-bull 45% anti-blowup safety fuse: Pool 1 rockets to 96,000 vs Pool 2 96,000 (50% > 45% fuse) -> trim to 28%!
        with csv_p.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["2026-08-01", 96000, 96000, 0, 0, "疯牛翻4倍撞45%保险丝"])
        st_fuse = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000, today=dt.date(2026, 8, 1))
        # Total = 192,000 -> 28% trim = 53,760 -> withdraw = 96,000 - 53,760 = 42,240
        assert "疯牛防爆保险丝" in st_fuse["action"]
        assert "42,240" in st_fuse["action"]

        # 5) Once 30 disciplined +EV trades are logged -> dual lock unlocks Tier-1!
        for i in range(30):
            risk_engine.log_trade(
                symbol="BTCUSDT",
                direction="LONG",
                source="有宏观/预案支撑",
                strategy="趋势波段",
                risk_pct=0.01,
                planned_rr=2.5,
                realized_r=1.5 if i % 2 == 0 else -1.0,
                disciplined=True,
                trade_date="2026-07-20",
                journal_dir=str(d),
                auto_audit=False,
            )
        st5 = compute_stats(load_rows(d), ledger_dir=d, annual_savings=70000, today=dt.date(2026, 8, 1))
        assert st5["ready_for_tier1"] is True
        assert "已解锁阶梯 1" in st5["skill_lock"]
        write_overview(load_rows(d), st5, ledger_dir=d)
        assert (d / OVERVIEW_MD_NAME).is_file()

    print(json.dumps({"self_test": "PASSED", "tests_run": 9}, ensure_ascii=False))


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
    p_add.add_argument("--dir", default=str(DEFAULT_LEDGER_DIR), help="Journal directory")
    p_add.add_argument("--annual-savings", type=float, default=DEFAULT_ANNUAL_SAVINGS, help="Dynamic 0A boundary S (default 70000)")

    p_st = sub.add_parser("status", help="Print status and refresh _资产总览.md")
    p_st.add_argument("--dir", default=str(DEFAULT_LEDGER_DIR), help="Journal directory")
    p_st.add_argument("--annual-savings", type=float, default=DEFAULT_ANNUAL_SAVINGS, help="Dynamic 0A boundary S (default 70000)")

    sub.add_parser("test", help="Run built-in deterministic self-tests")

    args = parser.parse_args()
    if args.cmd == "test":
        run_self_tests()
        return 0

    ledger_dir = pathlib.Path(args.dir)
    csv_path = ensure_csv(ledger_dir)
    if args.cmd == "add":
        with csv_path.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow([args.date, args.pool1, args.pool2, args.flow1, args.flow2, args.note])

    rows = load_rows(ledger_dir)
    st = compute_stats(rows, ledger_dir=ledger_dir, annual_savings=args.annual_savings)
    overview_path = write_overview(rows, st, ledger_dir=ledger_dir)

    if st["count"] == 0:
        print(f"OK (0 entries). Overview refreshed: {overview_path}")
    else:
        print(
            f"Date: {st['last']['date']} | Total: {st['total']:,.0f} | "
            f"Pool1: {st['last']['pool1']:,.0f} ({st['p1_pct']:.1f}%, peak {st['wave_peak_p1']:,.0f}, dd {st['wave_dd_pct']:.1f}%) | "
            f"Pool2: {st['last']['pool2']:,.0f}"
        )
        print(f"Stage: {st['stage']} | {st['skill_lock']}")
        print(f"Action: {st['action']}")
        print(
            f"Est. Trading PnL (ex-flows): {st['est_trade_pnl']:+,.0f} | "
            f"Ext. Savings -> Pool2: {st['total_ext_savings']:+,.0f}"
        )
        print(f"Overview refreshed: {overview_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
