#!/usr/bin/env python3
"""Deterministic pure futures/perp risk control & Monte Carlo stress-test engine.

Zero external dependencies (Python 3 stdlib only). Zero spot or prediction-market assumptions.
Commands:
  trade  - Structure stop, net R:R>=2.0 gate, Short-Term 3-slice 10x/5x cap, ATR/liq safety & 0.8x-1.1x reversal check
  sim    - Monte Carlo drawdown, losing-streak & ruin stress test for risk_pct sizing
  log    - Append 1 closed futures trade to isolated horizon CSV & auto-rebuild _实盘归因总览.md
  reset  - Reset Short-Term current-epoch -30% drawdown & 100-trade counter to 0 after review & level step-down
  audit  - Compute realized R, equity/max-DD, Wilson 95%% win-rate CI, strategy & leakage attribution & Tier-0 progress
  test   - Run built-in deterministic self-tests
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import random
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_JOURNAL_DIR = os.environ.get(
    "FUTURES_JOURNAL_DIR",
    os.path.expanduser("~/ObsidianVault/04-期货实盘与归因账本"),
)
JOURNAL_CSV_NAME = "实盘流水.csv"
AUDIT_MD_NAME = "_实盘归因总览.md"
ACCOUNT_HORIZONS = ("短线4H", "长线趋势")
HORIZON_CSV_MAP = {
    "短线4H": "实盘流水-短线4H.csv",
    "长线趋势": "实盘流水-长线趋势.csv",
}
HORIZON_MD_MAP = {
    "短线4H": "_实盘归因总览-短线4H.md",
    "长线趋势": "_实盘归因总览-长线趋势.md",
}
EPOCH_STATE_NAME = ".epoch_state.json"
SHORT_TERM_DD_LIMIT = 0.30
LONG_TERM_DD_LIMIT = 0.20
LONG_TERM_DEEP_DD_LIMIT = 0.30
LONG_TERM_RECOVERY_CLEAR_DD = 0.10
LONG_TERM_HALF_RISK_CAP = 0.01


def _load_epoch_state(journal_dir: str) -> dict[str, Any]:
    path = Path(journal_dir) / EPOCH_STATE_NAME
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_epoch_state(journal_dir: str, state: dict[str, Any]) -> Path:
    base = Path(journal_dir)
    base.mkdir(parents=True, exist_ok=True)
    path = base / EPOCH_STATE_NAME
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def resolve_journal_files(horizon: str | None = None) -> tuple[str, str]:
    """Map horizon ('短线4H' / '长线趋势') to its isolated CSV & overview MD; fallback to legacy single file."""
    if horizon in HORIZON_CSV_MAP:
        return HORIZON_CSV_MAP[horizon], HORIZON_MD_MAP[horizon]
    return JOURNAL_CSV_NAME, AUDIT_MD_NAME


def tier1_required_samples(horizon: str | None = None) -> int:
    """Short-term 4H requires 100 disciplined +EV trades to unlock Tier-1/reversal; long-term requires 30."""
    return 100 if horizon == "短线4H" else 30

VALID_STRATEGIES = ("趋势波段", "震荡反转", "事件驱动")
VALID_HORIZONS = ("短线4H", "长线趋势", "未标注")
VALID_MARKET_STATES = ("未标注", "单边趋势", "宽幅震荡", "窄幅压缩", "恐慌插针", "情绪狂热", "其他")
VALID_MY_STATES = ("未标注", "冷静按计划", "急躁/想回本", "刚赢飘了", "害怕缩手", "无聊/FOMO", "疲劳/熬夜", "其他")
VALID_SOURCES = ("有宏观/预案支撑", "纯裸K无观点")
VALID_LOG_SOURCES = ("有宏观/预案支撑", "纯裸K无观点", "未标注")
VALID_DIRECTIONS = ("LONG", "SHORT")
VALID_LOG_TIERS = ("normal", "a_plus", "reversal")
VALID_LEAK_TAGS = ("无", "滑点穿损", "手动移损", "手痒早平", "上头连开", "假破扫损", "其他")
CSV_COLUMNS = (
    "date",
    "symbol",
    "direction",
    "horizon",
    "source",
    "strategy",
    "tier",
    "risk_pct",
    "planned_rr",
    "realized_r",
    "disciplined",
    "leak_tag",
    "market_state",
    "my_state",
    "note",
)


def _round(v: float, digits: int = 4) -> float:
    return round(float(v), digits)


def _validate_prob(p: float, label: str = "prob") -> float:
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"{label} must be between 0 and 1 (got {p})")
    return p


def _percentile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _parse_trade_timestamp(raw: str) -> tuple[dt.date, dt.datetime | None]:
    """Parse 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM[:SS]' into (date, optional naive datetime)."""
    s = raw.strip()
    if "T" in s or " " in s:
        norm = s.replace(" ", "T")
        parsed_dt = dt.datetime.fromisoformat(norm)
        if parsed_dt.tzinfo is not None:
            parsed_dt = parsed_dt.astimezone().replace(tzinfo=None)
        return parsed_dt.date(), parsed_dt
    return dt.date.fromisoformat(s), None


def _format_trade_timestamp(trade_date: str | None) -> str:
    """Format timestamp cleanly (default: current local minute 'YYYY-MM-DDTHH:MM')."""
    if not trade_date:
        return dt.datetime.now().strftime("%Y-%m-%dT%H:%M")
    d, dt_obj = _parse_trade_timestamp(trade_date)
    if dt_obj is not None:
        return dt_obj.strftime("%Y-%m-%dT%H:%M")
    return d.isoformat()


def _evaluate_tier1_status(
    rows: list[dict[str, Any]],
    today: dt.date,
    strategy: str | None = None,
    require_explicit_strategy: bool = False,
    horizon: str | None = None,
) -> dict[str, Any]:
    """Unified Tier-0 -> Tier-1 eligibility check shared by trade guardrails & audit."""
    target_n = tier1_required_samples(horizon)
    disc_by_strat: dict[str, list[dict[str, Any]]] = {s: [] for s in VALID_STRATEGIES}
    for r in rows:
        if r["disciplined"] and r["strategy"] in disc_by_strat:
            disc_by_strat[r["strategy"]].append(r)

    qualifying: list[str] = []
    strat_counts: dict[str, int] = {}
    for s in VALID_STRATEGIES:
        grp = disc_by_strat[s]
        cnt = len(grp)
        strat_counts[s] = cnt
        if cnt >= target_n:
            exp_r = sum(x["realized_r"] for x in grp) / cnt
            if exp_r > 0:
                qualifying.append(s)

    best_strat_disc_n = max(strat_counts.values(), default=0)
    recent_10 = rows[-10:] if rows else []
    recent_10_clean = len(recent_10) >= 10 and all(r["disciplined"] for r in recent_10)

    no_violation_30d = True
    for r in rows:
        if r["disciplined"]:
            continue
        try:
            rd, _ = _parse_trade_timestamp(r["date"])
        except Exception:
            continue
        if 0 <= (today - rd).days <= 30:
            no_violation_30d = False
            break

    discipline_clean = recent_10_clean and no_violation_30d
    if strategy is not None:
        strat_disc_n = strat_counts.get(strategy, 0)
        tier1_ready = (strategy in qualifying) and discipline_clean
    elif require_explicit_strategy:
        # Hot-path without --strategy defaults strictly to TIER_0 (prevents borrowing another strategy's badge)
        strat_disc_n = 0
        tier1_ready = False
    else:
        strat_disc_n = best_strat_disc_n
        tier1_ready = bool(qualifying) and discipline_clean

    return {
        "tier_level": "TIER_1_ELIGIBLE" if tier1_ready else "TIER_0",
        "target_count": target_n,
        "strategy_disciplined_count": strat_disc_n,
        "best_single_strategy_disciplined_count": best_strat_disc_n,
        "qualifying_strategies": qualifying,
        "recent_10_zero_violations": recent_10_clean,
        "no_violation_last_30d": no_violation_30d,
        "ready_for_tier1": tier1_ready,
    }


def _check_journal_guardrails(
    journal_dir: str,
    today: dt.date,
    tier_norm: str,
    risk_pct: float,
    strategy: str | None,
    reversal: bool,
    prev_risk_pct: float | None,
    now_dt: dt.datetime | None = None,
    horizon: str | None = None,
) -> dict[str, Any]:
    """Read isolated account CSV to enforce circuit breakers, Tier-0/1 locks & reversal bounds.

    Supports both legacy 'YYYY-MM-DD' dates and minute-level 'YYYY-MM-DDTHH:MM' timestamps.
    Daily breakers: >=3 consecutive losses (incl. cross-day), >=3 daily losses, 24h <= -3R,
    24h drawdown <= -10%, or reversal double-stop -> 24h hard lock.
    Weekly breaker: <= -6R -> pause week.
    Account drawdown breakers (decoupled by horizon):
      - 短线4H: current-epoch DD >= 30% triggers review + level step-down lock until `risk.py reset` resets DD to 0%.
      - 长线趋势 (Option A):
          * First crossing of >= 20% overall DD locks 7 days (rest 1-2 weeks & re-evaluate macro regime/reversal);
          * After 7d rest, enters Half-Risk Recovery Mode (risk_pct <= 1.0% cap; normal underwater losses do NOT re-lock 24h);
          * Recovers full 2% sizing once DD climbs back inside <= 10% (if DD worsens across >= 30%, locks 14 days).
    """
    csv_name, _ = resolve_journal_files(horizon)
    csv_path = Path(journal_dir) / csv_name
    journal_checked = csv_path.is_file()
    rows = _load_journal_rows(journal_dir, csv_name=csv_name) if journal_checked else []

    epoch_state = _load_epoch_state(journal_dir) if horizon == "短线4H" else {}
    h_epoch = epoch_state.get("短线4H", {}) if horizon == "短线4H" else {}
    reset_idx = min(int(h_epoch.get("reset_row_count", 0) or 0), len(rows)) if horizon == "短线4H" else 0
    epoch_num = int(h_epoch.get("epoch", 1) or 1) if horizon == "短线4H" else 1

    yesterday = today - dt.timedelta(days=1)
    cur_iso_week = today.isocalendar()[:2]

    today_losses = 0
    today_pnl_pct = 0.0
    today_r = 0.0
    iso_week_pnl_pct = 0.0
    iso_week_r = 0.0
    rolling_7d_pnl_pct = 0.0
    rolling_7d_r = 0.0
    had_loss_24h = False
    had_aplus_loss_72h = False
    had_reversal_loss_today = False
    last_loss_risk_pct: float | None = None
    last_loss_in_24h = False
    eq = 1.0
    peak = 1.0
    epoch_eq = 1.0
    epoch_peak = 1.0
    epoch_trade_count = 0
    consecutive_losses = 0
    lt_in_half_risk_recovery = False
    lt_breach_20_rd: dt.date | None = None
    lt_breach_20_dt: dt.datetime | None = None
    lt_breach_30_rd: dt.date | None = None
    lt_breach_30_dt: dt.datetime | None = None
    lt_prev_dd = 0.0

    for idx, r in enumerate(rows):
        try:
            rd, r_dt = _parse_trade_timestamp(r["date"])
        except Exception:
            continue

        if now_dt is not None and r_dt is not None:
            delta_sec = (now_dt - r_dt).total_seconds()
            if delta_sec < -60:
                continue
            # Full 24h rolling window prevents midnight resets and enforces 1 full day of cooling-off
            in_daily = (rd == today) or (0 <= delta_sec <= 24 * 3600)
            in_24h = 0 <= delta_sec <= 24 * 3600
            in_72h = 0 <= delta_sec <= 72 * 3600
            in_7d = 0 <= delta_sec <= 7 * 86400
        else:
            if rd > today:
                continue
            in_daily = rd == today
            in_24h = rd in (today, yesterday)
            in_72h = 0 <= (today - rd).days <= 3
            in_7d = 0 <= (today - rd).days < 7

        pnl_pct = r["risk_pct"] * r["realized_r"]
        r_val = r["realized_r"]
        is_loss = r_val < 0

        # Track compounded equity & peak-to-trough drawdown across account history
        eq = max(0.0, eq * (1.0 + pnl_pct))
        if eq > peak:
            peak = eq
        step_dd = (1.0 - eq / peak) if peak > 0 else 1.0

        if idx >= reset_idx:
            epoch_trade_count += 1
            epoch_eq = max(0.0, epoch_eq * (1.0 + pnl_pct))
            if epoch_eq > epoch_peak:
                epoch_peak = epoch_eq
            if is_loss:
                consecutive_losses += 1
            elif r_val > 0:
                consecutive_losses = 0

        if horizon != "短线4H":
            if not lt_in_half_risk_recovery:
                if step_dd >= LONG_TERM_DD_LIMIT - 1e-9:
                    lt_in_half_risk_recovery = True
                    lt_breach_20_rd, lt_breach_20_dt = rd, r_dt
                    consecutive_losses = 0  # 7-day macro cooldown absorbs prior loss streak
                    if step_dd >= LONG_TERM_DEEP_DD_LIMIT - 1e-9:
                        lt_breach_30_rd, lt_breach_30_dt = rd, r_dt
            else:
                if step_dd <= LONG_TERM_RECOVERY_CLEAR_DD + 1e-9:
                    lt_in_half_risk_recovery = False
                    lt_breach_20_rd = lt_breach_20_dt = None
                    lt_breach_30_rd = lt_breach_30_dt = None
                elif lt_prev_dd < LONG_TERM_DEEP_DD_LIMIT - 1e-9 and step_dd >= LONG_TERM_DEEP_DD_LIMIT - 1e-9:
                    lt_breach_30_rd, lt_breach_30_dt = rd, r_dt
                    consecutive_losses = 0  # 14-day secondary cooldown absorbs prior streak
            lt_prev_dd = step_dd

        if idx < reset_idx and horizon == "短线4H":
            # Pre-reset completed epoch does not lock the freshly stepped-down new epoch
            continue

        if in_daily:
            today_pnl_pct += pnl_pct
            today_r += r_val
            if is_loss:
                today_losses += 1
                last_loss_risk_pct = r["risk_pct"]
                if r["tier"] == "reversal":
                    had_reversal_loss_today = True
        if in_24h and is_loss:
            had_loss_24h = True
            last_loss_in_24h = True
            last_loss_risk_pct = r["risk_pct"]
        if is_loss and r["tier"] == "a_plus" and in_72h:
            had_aplus_loss_72h = True
        if rd.isocalendar()[:2] == cur_iso_week:
            iso_week_pnl_pct += pnl_pct
            iso_week_r += r_val
        if in_7d:
            rolling_7d_pnl_pct += pnl_pct
            rolling_7d_r += r_val

    week_pnl_pct = min(iso_week_pnl_pct, rolling_7d_pnl_pct)
    week_r = min(iso_week_r, rolling_7d_r)
    lifetime_dd = (1.0 - eq / peak) if peak > 0 else 0.0
    epoch_dd = (1.0 - epoch_eq / epoch_peak) if epoch_peak > 0 else 0.0
    cur_dd = epoch_dd if horizon == "短线4H" else lifetime_dd

    t1 = _evaluate_tier1_status(
        rows,
        today=today,
        strategy=strategy,
        require_explicit_strategy=True,
        horizon=horizon,
    )
    tier_level = t1["tier_level"]
    strat_disc_n = t1["strategy_disciplined_count"]
    strat_hint = (
        f" (tip: pass --strategy {t1['qualifying_strategies'][0]} explicitly to activate Tier-1 permissions)"
        if (strategy is None and t1["qualifying_strategies"] and t1["recent_10_zero_violations"] and t1["no_violation_last_30d"])
        else ""
    )

    resolved_prev = prev_risk_pct
    if reversal and resolved_prev is None and last_loss_risk_pct is not None:
        resolved_prev = last_loss_risk_pct

    def _in_lt_cooldown(b_rd: dt.date | None, b_dt: dt.datetime | None, days: int) -> bool:
        if b_rd is None:
            return False
        if now_dt is not None and b_dt is not None:
            return 0.0 <= (now_dt - b_dt).total_seconds() < days * 86400.0
        return 0 <= (today - b_rd).days < days

    lt_in_30_cooldown = horizon != "短线4H" and lt_in_half_risk_recovery and _in_lt_cooldown(lt_breach_30_rd, lt_breach_30_dt, 14)
    lt_in_20_cooldown = horizon != "短线4H" and lt_in_half_risk_recovery and _in_lt_cooldown(lt_breach_20_rd, lt_breach_20_dt, 7)

    hard_lock: str | None = None
    g_warnings: list[str] = []

    if horizon == "短线4H" and cur_dd >= SHORT_TERM_DD_LIMIT - 1e-9:
        hard_lock = "LOCKED_SHORT_TERM_30PCT_REVIEW_RESET"
        g_warnings.append(
            f"HARD LOCK (短线 -30% 复盘降级触发): 本轮(第{epoch_num}轮)累计回撤已达 {cur_dd:.2%} (>={SHORT_TERM_DD_LIMIT:.0%})！"
            "请开启冷静期并进入大复盘阶段，将短线账户降级至下一/下两级或起始点（仓位依旧切 1/3），"
            "完成后运行 `risk.py reset --horizon 短线4H --note '降级复盘重开'` 将 -30% 回撤重置归 0%"
        )
    elif lt_in_30_cooldown:
        hard_lock = "LOCKED_LONG_TERM_30PCT_14D_COOLDOWN"
        g_warnings.append(
            f"HARD LOCK (长线 -30% 二次停机 14 天): 水下回撤进一步跌破 -30%（当前 {cur_dd:.2%}），强制空仓休整 14 天重审宏观大周期结构（低谷期绝不充钱）"
        )
    elif lt_in_20_cooldown:
        hard_lock = "LOCKED_LONG_TERM_20PCT_7D_COOLDOWN"
        g_warnings.append(
            f"HARD LOCK (长线 -20% 强制空仓冷静 7–14 天): 整体累计回撤突破 -20%（当前 {cur_dd:.2%}），强制空仓休息至少 7 天（跳出执念审视大周期牛熊是否已反转该换方向；低谷期绝不充钱）"
        )
    elif consecutive_losses >= 3 and (last_loss_in_24h or today_losses >= 1):
        hard_lock = "LOCKED_CONSECUTIVE_3_LOSSES_24H"
        g_warnings.append(
            f"HARD LOCK: {consecutive_losses} consecutive stop-outs (including cross-day) — rest a full 24h AND enable exchange Cooling-off Period"
        )
    elif (
        today_losses >= 3
        or today_r <= -3.0 + 1e-9
        or today_pnl_pct <= -0.10 + 1e-9
        or had_reversal_loss_today
    ):
        hard_lock = "LOCKED_DAILY_CIRCUIT_BREAKER"
        g_warnings.append(
            f"HARD LOCK: active 24h window has {today_losses} loss(es), {today_r:+.2f}R, {today_pnl_pct:+.2%} (limits: 3 losses, -3R, -10% daily drawdown, or reversal double-stop); rest 24h & enable exchange Cooling-off"
        )
    elif week_r <= -6.0 + 1e-9:
        hard_lock = "LOCKED_WEEKLY_CIRCUIT_BREAKER"
        g_warnings.append(
            f"HARD LOCK: weekly/7d PnL is {week_r:+.2f}R ({week_pnl_pct:+.2%}, <= -6R weekly limit); PAUSE LIVE TRADING THIS WEEK"
        )
    elif horizon != "短线4H" and lt_in_half_risk_recovery and risk_pct > LONG_TERM_HALF_RISK_CAP + 1e-9:
        hard_lock = "REJECT_LONG_TERM_UNDERWATER_HALF_RISK_CAP"
        g_warnings.append(
            f"长线水下砍半爬坑上限生效：当前回撤 {cur_dd:.2%}（尚未爬回峰值 -10% 以内），单笔风险强制减半 <= 1.00%（传入 {risk_pct:.2%}）；请将 --risk-pct 降至 0.01 以下爬坑"
        )
    elif reversal and tier_level == "TIER_0":
        hard_lock = "REJECT_TIER0_NO_REVERSAL"
        g_warnings.append(
            f"Tier-0 (治上头期, requires {t1['target_count']} disciplined +EV trades) BLOCKS immediate stop-out reversal: cool down at least 1 main-timeframe candle (4H) and evaluate as an independent normal trade"
            + strat_hint
        )
    elif reversal and resolved_prev is None:
        hard_lock = "REJECT_REVERSAL_MISSING_PREV_LOSS"
        g_warnings.append(
            f"Reversal BLOCKED: no recent stopped-out trade found in {csv_name}; run `risk.py log` for the stopped-out trade first (or pass --prev-risk-pct explicitly)"
        )
    elif tier_norm == "a_plus" and tier_level == "TIER_1_ELIGIBLE" and had_aplus_loss_72h:
        hard_lock = "REJECT_A_PLUS_72H_COOLDOWN_LOCK"
        g_warnings.append(
            "Tier-1 A+ tier BLOCKED: A+ stop-loss recorded within past 72h; downgrade to normal tier or wait out cooldown"
        )
    elif tier_norm == "a_plus" and had_loss_24h:
        hard_lock = "REJECT_A_PLUS_24H_LOSS_LOCK"
        g_warnings.append(
            "A+ tier BLOCKED: loss recorded within past 24h; downgrade to normal tier"
        )
    elif horizon == "长线趋势" and tier_norm == "a_plus" and risk_pct > 0.05 + 1e-9:
        hard_lock = "REJECT_LONG_TERM_LOTTERY_5PCT_CAP_EXCEEDED"
        g_warnings.append(
            f"长线 A+ 年度共振期权彩票仓硬上限为 5.00%（传入 {risk_pct:.2%}）；请压回 3%–5% 以内并单切独立逐仓"
        )
    elif tier_level == "TIER_0" and not (horizon == "长线趋势" and tier_norm == "a_plus") and risk_pct > 0.03 + 1e-9:
        hard_lock = "REJECT_TIER0_RISK_CAP_EXCEEDED"
        g_warnings.append(
            f"Tier-0 hard-caps risk_pct at 3.00% (got {risk_pct:.2%}; confirmed short-term 1R=3%, long-term normal 1R=2%)"
            + strat_hint
        )

    if horizon == "短线4H" and epoch_trade_count >= 100:
        g_warnings.append(
            f"REVIEW_MILESTONE_100_TRADES: 本轮短线已满 {epoch_trade_count} 笔订单（>=100 笔复盘触发条件），请执行阶段大复盘（如需重开新一轮计数可运行 `risk.py reset --horizon 短线4H`）"
        )
    if horizon != "短线4H" and lt_in_half_risk_recovery and hard_lock is None:
        g_warnings.append(
            f"LONG_TERM_HALF_RISK_RECOVERY_ACTIVE: 长线处于水下砍半爬坑模式（当前回撤 {cur_dd:.2%}，单笔风险 <=1.00% 正常开单不再每亏一单锁 24h；净值爬回峰值 -10% 以内自动恢复 2% 常规档位）"
        )

    return {
        "journal_checked": journal_checked,
        "journal_csv": csv_name,
        "today": now_dt.strftime("%Y-%m-%dT%H:%M") if now_dt is not None else today.isoformat(),
        "epoch": epoch_num,
        "epoch_trade_count": epoch_trade_count,
        "long_term_half_risk_recovery": lt_in_half_risk_recovery,
        "today_losses": today_losses,
        "consecutive_losses": consecutive_losses,
        "today_r": _round(today_r, 3),
        "today_pnl_pct": _round(today_pnl_pct, 4),
        "week_r": _round(week_r, 3),
        "week_pnl_pct": _round(week_pnl_pct, 4),
        "current_peak_drawdown": _round(cur_dd, 4),
        "lifetime_peak_drawdown": _round(lifetime_dd, 4),
        "had_loss_24h": had_loss_24h,
        "had_aplus_loss_72h": had_aplus_loss_72h,
        "tier_level": tier_level,
        "tier1_target_count": t1["target_count"],
        "strategy_disciplined_count": strat_disc_n,
        "resolved_prev_risk_pct": resolved_prev,
        "hard_lock": hard_lock,
        "warnings": g_warnings,
    }


def calc_trade(
    entry: float,
    stop: float,
    target: float,
    prob: float | None = None,
    capital: float | None = None,
    risk_pct: float = 0.01,
    fee_bps: float = 20.0,
    days: int = 0,
    funding_bps_day: float = 0.0,
    atr: float | None = None,
    liq: float | None = None,
    cluster_open_risk_pct: float = 0.0,
    min_rr: float = 2.0,
    tier: str = "normal",
    strategy: str | None = None,
    prev_risk_pct: float | None = None,
    reversal: bool = False,
    journal_dir: str | None = DEFAULT_JOURNAL_DIR,
    today_str: str | None = None,
    reason: str | None = None,
    horizon: str | None = None,
    symbol: str | None = None,
    max_slice_lev: float | None = None,
) -> dict[str, Any]:
    """Verify a pure futures/perp trade via objective geometry, 3-slice cap, ATR, liquidation & reversal bounds."""
    if entry <= 0 or stop <= 0 or target <= 0:
        raise ValueError("entry, stop, and target must be positive numbers")
    if entry == stop or entry == target:
        raise ValueError("entry cannot equal stop or target")
    if prob is not None:
        _validate_prob(prob, "prob")
    if not (0.0 < risk_pct <= 0.25):
        raise ValueError("risk_pct should be in (0, 0.25] (e.g. 0.01 for 1%)")
    if fee_bps < 0 or days < 0 or cluster_open_risk_pct < 0:
        raise ValueError("fee_bps, days, and cluster_open_risk_pct cannot be negative")
    if min_rr <= 0:
        raise ValueError("min_rr must be positive")
    if atr is not None and atr <= 0:
        raise ValueError("atr must be positive")
    if liq is not None and liq <= 0:
        raise ValueError("liq (liquidation price) must be positive")
    if max_slice_lev is not None and max_slice_lev <= 0:
        raise ValueError("max_slice_lev must be positive")
    if prev_risk_pct is not None and not (0.0 < prev_risk_pct <= 0.25):
        raise ValueError("prev_risk_pct must be in (0, 0.25]")
    tier_norm = tier.strip().lower()
    if tier_norm not in ("normal", "a_plus"):
        raise ValueError("tier must be 'normal' or 'a_plus'")
    if strategy is not None and strategy not in VALID_STRATEGIES:
        raise ValueError(f"strategy must be one of {VALID_STRATEGIES}")

    if target > entry > stop:
        direction = "LONG"
        sgn = 1.0
    elif target < entry < stop:
        direction = "SHORT"
        sgn = -1.0
    else:
        raise ValueError(
            f"Invalid price geometry: entry={entry}, stop={stop}, target={target}. "
            "Must satisfy target > entry > stop (LONG) or target < entry < stop (SHORT)."
        )

    stop_dist = abs(entry - stop)
    target_dist = abs(target - entry)
    half_fee_rate = (fee_bps / 2.0) / 10000.0
    stop_fee_dist = (entry + stop) * half_fee_rate
    target_fee_dist = (entry + target) * half_fee_rate
    funding_dist = entry * (funding_bps_day * days / 10000.0)
    # Stop side NEVER shrinks below stop_fee_dist when receiving negative funding (never upsize on uncollected funding)
    stop_cost_dist = stop_fee_dist + max(0.0, funding_dist)
    target_cost_dist = target_fee_dist + funding_dist

    raw_rr = target_dist / stop_dist
    effective_stop = stop_dist + stop_cost_dist
    effective_target = target_dist - target_cost_dist
    if effective_stop <= 0:
        raise ValueError("Effective stop distance must remain positive")
    if effective_target <= 0:
        raise ValueError("Target distance does not even cover estimated fees/funding/slippage")

    full_target_effective_rr = effective_target / effective_stop
    raw_breakeven = stop_dist / (target_dist + stop_dist)

    warnings: list[str] = []

    # Exact round-trip fee breakeven trail stop & 1.5R / 2.0R reference prices (single clean exit; TP1 partial exits dropped)
    ref_1_5r = entry + sgn * (1.5 * effective_stop + target_cost_dist)
    ref_2_0r = entry + sgn * (2.0 * effective_stop + target_cost_dist)
    if direction == "LONG":
        be_trail_stop = entry * (1.0 + half_fee_rate) / max(1e-9, 1.0 - half_fee_rate)
    else:
        be_trail_stop = entry * max(0.0, 1.0 - half_fee_rate) / (1.0 + half_fee_rate)

    effective_rr = full_target_effective_rr
    exit_plan: dict[str, Any] = {
        "breakeven_trail_stop": _round(be_trail_stop, 4),
        "reference_tp_at_1_5r": _round(ref_1_5r, 4),
        "reference_tp_at_2_0r": _round(ref_2_0r, 4),
    }

    eff_breakeven = 1.0 / (1.0 + effective_rr)

    required_rr = max(min_rr, 2.5) if tier_norm == "a_plus" else min_rr
    gate_rr_pass = effective_rr >= required_rr
    total_cluster_risk_pct = cluster_open_risk_pct + risk_pct
    cluster_cap_limit = 0.05 if (horizon == "长线趋势" and tier_norm == "a_plus" and cluster_open_risk_pct <= 1e-9) else 0.04
    cluster_cap_pass = total_cluster_risk_pct <= cluster_cap_limit + 1e-9

    # Deterministic journal state-machine check (isolated by horizon when provided)
    journal_state: dict[str, Any] | None = None
    hard_lock: str | None = None
    effective_prev_risk_pct = prev_risk_pct
    if journal_dir is not None:
        if today_str:
            today_d, now_dt = _parse_trade_timestamp(today_str)
        else:
            now_dt = dt.datetime.now()
            today_d = now_dt.date()
        journal_state = _check_journal_guardrails(
            journal_dir=journal_dir,
            today=today_d,
            tier_norm=tier_norm,
            risk_pct=risk_pct,
            strategy=strategy,
            reversal=reversal,
            prev_risk_pct=prev_risk_pct,
            now_dt=now_dt,
            horizon=horizon,
        )
        hard_lock = journal_state["hard_lock"]
        effective_prev_risk_pct = journal_state["resolved_prev_risk_pct"]
        warnings.extend(journal_state["warnings"])

    # Reversal check (0.8x - 1.1x of stopped-out trade risk)
    reversal_check: dict[str, Any] | None = None
    reversal_bounds_pass = True
    if effective_prev_risk_pct is not None:
        ratio = risk_pct / effective_prev_risk_pct
        lo_allowed = effective_prev_risk_pct * 0.80
        hi_allowed = effective_prev_risk_pct * 1.10
        reversal_bounds_pass = 0.80 - 1e-6 <= ratio <= 1.10 + 1e-6
        if ratio > 1.10 + 1e-6:
            warnings.append(
                f"DANGER: reversal risk ({risk_pct:.2%}) is {ratio:.2f}x of previous trade ({effective_prev_risk_pct:.2%}), exceeding 1.10x anti-martingale cap"
            )
        elif ratio < 0.80 - 1e-6:
            warnings.append(
                f"reversal risk ({risk_pct:.2%}) is {ratio:.2f}x of previous trade (below 0.80x band; fine if intentionally conservative)"
            )
        reversal_check = {
            "prev_risk_pct": _round(effective_prev_risk_pct, 4),
            "reversal_ratio_vs_prev": _round(ratio, 3),
            "allowed_risk_band": [_round(lo_allowed, 4), _round(hi_allowed, 4)],
            "within_0_8x_to_1_1x": reversal_bounds_pass,
            "double_stop_rule": "若本笔反手单再次止损，立刻触发反手双损当日硬熔断并离屏停手",
        }

    # Tier & correlated exposure guardrails
    if tier_norm == "normal" and risk_pct > 0.03 + 1e-9:
        warnings.append(
            f"normal tier risk_pct ({risk_pct:.2%}) exceeds 3% ceiling (confirmed short-term 1R=3%, long-term normal 1R=2%)"
        )
    elif tier_norm == "a_plus" and horizon == "长线趋势" and risk_pct > 0.02 + 1e-9:
        warnings.append(
            f"LONG_TERM_LOTTERY_TICKET_REMINDER: 长线 A+ 期权彩票仓 ({risk_pct:.2%}, 封顶 <=5%) 必须单切独立逐仓，脱离成本立刻推含费保本，推保本前绝不加码"
        )
    elif tier_norm == "a_plus" and risk_pct > 0.03 + 1e-9:
        warnings.append(
            f"a_plus risk_pct ({risk_pct:.2%}) exceeds Tier-0 3% cap (Tier-1 hard cap 4%)"
        )
    if not (reason or "").strip():
        warnings.append(
            "PAUSE_CHECK: pass --reason '符合什么结构 + 确认不是情绪赌博/FOMO' before clicking Buy (stops impulsive autopilot)"
        )
    if not cluster_cap_pass:
        warnings.append(
            f"HARD REJECT: correlated same-direction exposure reaches {total_cluster_risk_pct:.2%} (>4.00% hard cap)"
        )

    # ATR anti-noise & dynamic leverage reference
    atr_check: dict[str, Any] | None = None
    if atr is not None:
        stop_to_atr = stop_dist / atr
        atr_pct = atr / entry
        dyn_max_lev = 1.0 / (3.0 * atr_pct)
        atr_noise_ok = stop_to_atr >= 0.80
        if not atr_noise_ok:
            warnings.append(
                f"stop distance is only {stop_to_atr:.2f}x ATR (<0.80x); high risk of getting wicked out by normal noise"
            )
        atr_check = {
            "atr": _round(atr, 4),
            "atr_pct": _round(atr_pct, 4),
            "stop_to_atr_ratio": _round(stop_to_atr, 3),
            "anti_noise_pass": atr_noise_ok,
            "dynamic_max_margin_leverage_3x_atr": _round(dyn_max_lev, 2),
        }

    # Liquidation buffer check
    liq_check: dict[str, Any] | None = None
    liq_beyond_stop_pass = True
    if liq is not None:
        if direction == "LONG":
            liq_beyond_stop_pass = liq < stop
            stop_to_liq = stop - liq
        else:
            liq_beyond_stop_pass = liq > stop
            stop_to_liq = liq - stop
        buf_ratio = stop_to_liq / stop_dist
        if not liq_beyond_stop_pass:
            warnings.append(
                f"DANGER: liquidation price ({liq}) triggers BEFORE structure stop ({stop}); widen margin or reduce leverage"
            )
        elif buf_ratio < 1.0:
            warnings.append(
                f"liquidation buffer beyond stop is only {buf_ratio:.2f}x stop distance (<1.0x); extreme wick/slippage could liquidate"
            )
        liq_check = {
            "liquidation_price": liq,
            "liq_beyond_stop_pass": liq_beyond_stop_pass,
            "buffer_beyond_stop_in_r": _round(buf_ratio, 3),
        }

    if not gate_rr_pass:
        warnings.append(
            f"effective R:R ({effective_rr:.2f}:1) is below {required_rr:.1f}:1 floor; wait for better entry or pass (never tighten stop arbitrarily)"
        )

    # Optional empirical path win-rate check (ONLY from 30+ logged same-strategy trades; NEVER terminal event prob)
    emp_stats: dict[str, Any] | None = None
    kelly_ref: dict[str, Any] | None = None
    prob_ev_fail = False
    if prob is not None:
        edge = prob - eff_breakeven
        ev_in_r = prob * effective_rr - (1.0 - prob) * 1.0
        full_kelly = prob - (1.0 - prob) / effective_rr
        quarter_kelly = max(0.0, full_kelly * 0.25)
        recommended_risk_pct = min(risk_pct, quarter_kelly) if ev_in_r > 0 else 0.0
        exceeds_quarter_kelly = ev_in_r > 0 and risk_pct > quarter_kelly + 1e-9
        exceeds_full_kelly = ev_in_r > 0 and risk_pct > full_kelly + 1e-9
        if ev_in_r <= 0:
            prob_ev_fail = True
            warnings.append(f"negative EV ({ev_in_r:+.2f}R) at prob {prob:.1%}")
        elif exceeds_full_kelly:
            warnings.append(
                f"DANGER: risk_pct ({risk_pct:.2%}) exceeds FULL Kelly ({full_kelly:.2%}); negative long-run growth risk"
            )
        elif exceeds_quarter_kelly:
            warnings.append(
                f"risk_pct ({risk_pct:.2%}) exceeds quarter-Kelly ({quarter_kelly:.2%}); consider capping risk at {quarter_kelly:.2%}"
            )
        emp_stats = {
            "reference_prob": _round(prob, 4),
            "edge_over_breakeven": _round(edge, 4),
            "ev_in_r": _round(ev_in_r, 4),
        }
        kelly_ref = {
            "full_kelly_risk_fraction": _round(full_kelly, 4),
            "quarter_kelly_risk_fraction": _round(quarter_kelly, 4),
            "recommended_risk_pct": _round(recommended_risk_pct, 4),
            "risk_exceeds_quarter_kelly": exceeds_quarter_kelly,
        }

    reversal_overbet = effective_prev_risk_pct is not None and (risk_pct / effective_prev_risk_pct) > 1.10 + 1e-6

    if hard_lock is not None:
        verdict = hard_lock
    elif not liq_beyond_stop_pass:
        verdict = "REJECT_LIQUIDATION_INSIDE_STOP"
    elif not cluster_cap_pass:
        verdict = "REJECT_CLUSTER_EXPOSURE_CAP"
    elif reversal_overbet:
        verdict = "REJECT_REVERSAL_OVERBET_ABOVE_1_1X"
    elif prob_ev_fail:
        verdict = "REJECT_NEGATIVE_EV"
    elif not gate_rr_pass:
        verdict = "REJECT_LOW_RR"
    else:
        verdict = "PASS"

    reverse_prompt = (
        f"扣费后盈亏平衡胜率为 {eff_breakeven:.1%}（有效盈亏比 {effective_rr:.2f}:1）。"
        f"无需编造主观胜率，诚实自检：此类形态长期真实胜率是否显著高于 {eff_breakeven:.1%}？"
    )

    sym_clean = (symbol or "").strip().upper() or None
    result: dict[str, Any] = {
        "mode": "trade",
        "direction": direction,
        "symbol": sym_clean,
        "tier": tier_norm,
        "horizon": horizon,
        "strategy": strategy,
        "reason": (reason or "").strip() or None,
        "inputs": {
            "entry": entry,
            "stop": stop,
            "target": target,
            "symbol": sym_clean,
            "prob": prob,
            "fee_bps": fee_bps,
            "days": days,
            "funding_bps_day": funding_bps_day,
            "atr": atr,
            "liq": liq,
            "max_slice_lev": max_slice_lev,
            "prev_risk_pct": prev_risk_pct,
            "cluster_open_risk_pct": cluster_open_risk_pct,
            "required_min_rr": required_rr,
        },
        "geometry": {
            "stop_distance": _round(stop_dist, 4),
            "stop_pct": _round(stop_dist / entry, 4),
            "target_distance": _round(target_dist, 4),
            "target_pct": _round(target_dist / entry, 4),
            "funding_cost_pct": _round(funding_dist / entry, 4),
            "raw_rr": _round(raw_rr, 3),
            "full_target_effective_rr": _round(full_target_effective_rr, 3),
            "effective_rr_after_costs": _round(effective_rr, 3),
            "raw_breakeven_win_rate": _round(raw_breakeven, 4),
            "effective_breakeven_win_rate": _round(eff_breakeven, 4),
        },
        "exit_plan": exit_plan,
        "reverse_breakeven_check": reverse_prompt,
        "gates": {
            "gate_rr_pass": gate_rr_pass,
            "liq_beyond_stop_pass": liq_beyond_stop_pass,
            "cluster_cap_pass": cluster_cap_pass,
            "reversal_within_bounds": reversal_bounds_pass,
            "verdict": verdict,
        },
        "warnings": warnings,
    }
    if journal_state is not None:
        result["journal_guardrails"] = {
            "journal_checked": journal_state["journal_checked"],
            "journal_csv": journal_state["journal_csv"],
            "today": journal_state["today"],
            "epoch": journal_state["epoch"],
            "epoch_trade_count": journal_state["epoch_trade_count"],
            "long_term_half_risk_recovery": journal_state["long_term_half_risk_recovery"],
            "today_losses": journal_state["today_losses"],
            "consecutive_losses": journal_state["consecutive_losses"],
            "today_r": journal_state["today_r"],
            "today_pnl_pct": journal_state["today_pnl_pct"],
            "week_r": journal_state["week_r"],
            "week_pnl_pct": journal_state["week_pnl_pct"],
            "current_peak_drawdown": journal_state["current_peak_drawdown"],
            "lifetime_peak_drawdown": journal_state["lifetime_peak_drawdown"],
            "had_loss_24h": journal_state["had_loss_24h"],
            "had_aplus_loss_72h": journal_state["had_aplus_loss_72h"],
            "tier_level": journal_state["tier_level"],
            "tier1_target_count": journal_state["tier1_target_count"],
            "strategy_disciplined_count": journal_state["strategy_disciplined_count"],
        }
    if atr_check is not None:
        result["atr_check"] = atr_check
    if liq_check is not None:
        result["liquidation_check"] = liq_check
    if reversal_check is not None:
        result["reversal_check"] = reversal_check
    if emp_stats is not None:
        result["empirical_ev_reference"] = emp_stats
    if kelly_ref is not None:
        result["kelly_reference"] = kelly_ref

    # Hard circuit-breaker lock: refuse to output position sizing!
    if capital is not None and not verdict.startswith("LOCKED_"):
        if capital <= 0:
            raise ValueError("capital must be positive")
        uncapped_max_loss = capital * risk_pct
        uncapped_units = uncapped_max_loss / effective_stop
        uncapped_notional = uncapped_units * entry

        if horizon == "短线4H":
            slice_margin = capital / 3.0
            if max_slice_lev is not None:
                static_slice_cap = max_slice_lev
            elif sym_clean is not None:
                static_slice_cap = 10.0 if sym_clean.startswith("BTC") else 5.0
            else:
                static_slice_cap = 10.0
            if atr is not None:
                dyn_slice_cap = 1.0 / (3.0 * (atr / entry))
                effective_slice_cap = min(static_slice_cap, dyn_slice_cap)
            else:
                effective_slice_cap = static_slice_cap

            max_allowed_notional = slice_margin * effective_slice_cap
            if uncapped_notional > max_allowed_notional + 1e-9:
                capped_by_slice = True
                notional = max_allowed_notional
                units = notional / entry
                max_loss = units * effective_stop
                eff_risk_pct = max_loss / capital
                warnings.append(
                    f"THREE_SLICE_LEVERAGE_CAP_APPLIED: 窄止损触发三分法逐仓杠杆上限 ({effective_slice_cap:.2f}x, 单份保证金 {slice_margin:.2f})，"
                    f"已自动缩仓至名义 {notional:.2f}（实际最大亏损 {max_loss:.2f} / {eff_risk_pct:.2%}），严禁破三分法加保证金"
                )
            else:
                capped_by_slice = False
                notional = uncapped_notional
                units = uncapped_units
                max_loss = uncapped_max_loss
                eff_risk_pct = risk_pct

            sizing: dict[str, Any] = {
                "sizing_mode": "short_term_3slice_isolated",
                "combat_pool_capital": capital,
                "isolated_slice_margin_1_of_3": _round(slice_margin, 2),
                "slice_leverage_cap": _round(effective_slice_cap, 2),
                "isolated_slice_leverage": _round(notional / slice_margin, 3),
                "capped_by_slice_leverage": capped_by_slice,
                "risk_pct": risk_pct,
                "effective_risk_pct": _round(eff_risk_pct, 4),
                "max_loss_amount": _round(max_loss, 2),
                "position_units": _round(units, 6),
                "position_notional": _round(notional, 2),
                "implied_notional_leverage": _round(notional / capital, 3),
                "total_cluster_risk_pct": _round(cluster_open_risk_pct + eff_risk_pct, 4),
            }
            if sym_clean is None and max_slice_lev is None:
                sizing["asset_cap_note"] = "未传 --symbol 默认按 BTC<=10x 校验；做山寨请传 --symbol ETHUSDT 自动按 <=5x 截断"
        else:
            max_loss = uncapped_max_loss
            units = uncapped_units
            notional = uncapped_notional
            implied_lev = notional / capital
            sizing = {
                "sizing_mode": "long_term_whole_account_compound",
                "combat_pool_capital": capital,
                "risk_pct": risk_pct,
                "max_loss_amount": _round(max_loss, 2),
                "position_units": _round(units, 6),
                "position_notional": _round(notional, 2),
                "implied_notional_leverage": _round(implied_lev, 3),
                "total_cluster_risk_pct": _round(total_cluster_risk_pct, 4),
            }

        if kelly_ref is not None:
            rec_pct = float(kelly_ref["recommended_risk_pct"])
            rec_max_loss = capital * rec_pct
            sizing["kelly_capped_max_loss"] = _round(rec_max_loss, 2)
            sizing["kelly_capped_units"] = _round(
                rec_max_loss / effective_stop if rec_pct > 0 else 0.0, 6
            )
        result["sizing"] = sizing

    return result


def calc_sim(
    prob: float,
    rr: float,
    risk_pct: float,
    trades: int = 100,
    runs: int = 5000,
    sizing: str = "compound",
    ruin_dd: float = 0.50,
    seed: int = 42,
) -> dict[str, Any]:
    """Run Monte Carlo drawdown, losing-streak & equity stress test for a given risk_pct."""
    if not (0.0 < prob < 1.0):
        raise ValueError("prob must be strictly between 0 and 1")
    if rr <= 0:
        raise ValueError("rr (net reward-to-risk ratio) must be positive")
    if not (0.0 < risk_pct <= 0.50):
        raise ValueError("risk_pct must be in (0, 0.50] (e.g. 0.02 for 2%)")
    if not (1 <= trades <= 2000):
        raise ValueError("trades must be in [1, 2000]")
    if not (100 <= runs <= 50000):
        raise ValueError("runs must be in [100, 50000]")
    if not (0.05 <= ruin_dd <= 0.99):
        raise ValueError("ruin_dd must be in [0.05, 0.99] (e.g. 0.50 for 50% drawdown)")
    sizing_norm = sizing.strip().lower()
    if sizing_norm not in ("compound", "fixed"):
        raise ValueError("sizing must be 'compound' or 'fixed'")

    ev_in_r = prob * rr - (1.0 - prob)
    full_kelly = prob - (1.0 - prob) / rr
    quarter_kelly = max(0.0, full_kelly * 0.25)

    if ev_in_r <= 0:
        kelly_status = "NEGATIVE_EV"
    elif risk_pct > full_kelly:
        kelly_status = "DANGER_ABOVE_FULL_KELLY"
    elif risk_pct > quarter_kelly:
        kelly_status = "ABOVE_QUARTER_KELLY"
    else:
        kelly_status = "SAFE_UNDER_QUARTER_KELLY"

    rng = random.Random(None if seed < 0 else seed)
    rand = rng.random
    win_mult = 1.0 + risk_pct * rr
    loss_mult = 1.0 - risk_pct
    win_delta = risk_pct * rr
    loss_delta = risk_pct

    max_dds: list[float] = []
    end_eqs: list[float] = []
    max_streaks: list[int] = []
    dd_ge_20 = 0
    dd_ge_30 = 0
    dd_ge_ruin = 0
    streak_ge_5 = 0
    streak_ge_8 = 0
    profitable = 0

    for _ in range(runs):
        eq = 1.0
        peak = 1.0
        mdd = 0.0
        cur_streak = 0
        best_streak = 0

        if sizing_norm == "compound":
            for _t in range(trades):
                if rand() < prob:
                    eq *= win_mult
                    cur_streak = 0
                    if eq > peak:
                        peak = eq
                else:
                    eq *= loss_mult
                    cur_streak += 1
                    if cur_streak > best_streak:
                        best_streak = cur_streak
                    dd = 1.0 - eq / peak
                    if dd > mdd:
                        mdd = dd
        else:
            for _t in range(trades):
                if eq <= 0.0:
                    mdd = 1.0
                    break
                if rand() < prob:
                    eq += win_delta
                    cur_streak = 0
                    if eq > peak:
                        peak = eq
                else:
                    eq = max(0.0, eq - loss_delta)
                    cur_streak += 1
                    if cur_streak > best_streak:
                        best_streak = cur_streak
                    dd = 1.0 - eq / peak if peak > 0 else 1.0
                    if dd > mdd:
                        mdd = dd

        max_dds.append(mdd)
        end_eqs.append(eq)
        max_streaks.append(best_streak)
        if mdd >= 0.20:
            dd_ge_20 += 1
        if mdd >= 0.30:
            dd_ge_30 += 1
        if mdd >= ruin_dd:
            dd_ge_ruin += 1
        if best_streak >= 5:
            streak_ge_5 += 1
        if best_streak >= 8:
            streak_ge_8 += 1
        if eq > 1.0:
            profitable += 1

    max_dds.sort()
    end_eqs.sort()
    max_streaks_f = [float(x) for x in sorted(max_streaks)]

    p50_dd = _percentile(max_dds, 0.50)
    p95_dd = _percentile(max_dds, 0.95)
    p_ruin = dd_ge_ruin / runs

    warnings: list[str] = []
    if ev_in_r <= 0:
        warnings.append("strategy has zero or negative EV; no risk_pct can make it profitable")
    if ev_in_r > 0 and risk_pct > full_kelly:
        warnings.append(
            f"DANGER: risk_pct ({risk_pct:.2%}) exceeds FULL Kelly ({full_kelly:.2%}); overbetting destroys compounding"
        )
    elif ev_in_r > 0 and risk_pct > quarter_kelly:
        warnings.append(
            f"risk_pct ({risk_pct:.2%}) exceeds quarter-Kelly ({quarter_kelly:.2%}); expect sharp drawdown swings"
        )
    if p95_dd >= 0.35:
        warnings.append(
            f"worst-5% max drawdown reaches {p95_dd:.1%} (>=35%); consider lowering --risk-pct for survivability"
        )
    if p_ruin >= 0.05:
        warnings.append(
            f"{p_ruin:.1%} chance of hitting >={ruin_dd:.0%} drawdown over {trades} trades"
        )

    return {
        "mode": "sim",
        "inputs": {
            "prob": prob,
            "rr": rr,
            "risk_pct": risk_pct,
            "trades": trades,
            "runs": runs,
            "sizing": sizing_norm,
            "ruin_dd_threshold": ruin_dd,
            "seed": seed,
        },
        "analytical_reference": {
            "ev_in_r": _round(ev_in_r, 4),
            "full_kelly_risk_fraction": _round(full_kelly, 4),
            "quarter_kelly_risk_fraction": _round(quarter_kelly, 4),
            "risk_vs_kelly": kelly_status,
        },
        "drawdown_stress": {
            "median_max_drawdown": _round(p50_dd, 4),
            "p75_max_drawdown": _round(_percentile(max_dds, 0.75), 4),
            "p90_max_drawdown": _round(_percentile(max_dds, 0.90), 4),
            "p95_max_drawdown": _round(p95_dd, 4),
            "p99_max_drawdown": _round(_percentile(max_dds, 0.99), 4),
            "prob_dd_ge_20pct": _round(dd_ge_20 / runs, 4),
            "prob_dd_ge_30pct": _round(dd_ge_30 / runs, 4),
            "prob_dd_ge_ruin_threshold": _round(p_ruin, 4),
        },
        "losing_streak_stress": {
            "median_longest_losing_streak": int(round(_percentile(max_streaks_f, 0.50))),
            "p95_longest_losing_streak": int(round(_percentile(max_streaks_f, 0.95))),
            "prob_streak_ge_5": _round(streak_ge_5 / runs, 4),
            "prob_streak_ge_8": _round(streak_ge_8 / runs, 4),
        },
        "ending_equity_multiple": {
            "p05": _round(_percentile(end_eqs, 0.05), 4),
            "p25": _round(_percentile(end_eqs, 0.25), 4),
            "median": _round(_percentile(end_eqs, 0.50), 4),
            "p75": _round(_percentile(end_eqs, 0.75), 4),
            "p95": _round(_percentile(end_eqs, 0.95), 4),
            "prob_profitable": _round(profitable / runs, 4),
        },
        "warnings": warnings,
    }


def _wilson_ci_95(wins: int, n: int) -> tuple[float, float] | None:
    """Exact Wilson score 95% confidence interval for binomial win rate."""
    if n <= 0:
        return None
    z = 1.96
    p = wins / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p)) / n + (z * z) / (4.0 * n * n))) / denom
    return (_round(max(0.0, center - half), 4), _round(min(1.0, center + half), 4))


def _ensure_journal_csv(journal_dir: str, csv_name: str = JOURNAL_CSV_NAME) -> Path:
    base = Path(journal_dir)
    base.mkdir(parents=True, exist_ok=True)
    csv_path = base / csv_name
    if not csv_path.exists():
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(CSV_COLUMNS)
    return csv_path


def _load_journal_rows(journal_dir: str, csv_name: str = JOURNAL_CSV_NAME) -> list[dict[str, Any]]:
    csv_path = _ensure_journal_csv(journal_dir, csv_name=csv_name)
    rows: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for idx, raw in enumerate(reader, start=2):
            if not raw or not (raw.get("date") or "").strip():
                continue
            rows.append(
                {
                    "row_num": idx,
                    "date": raw["date"].strip(),
                    "symbol": raw["symbol"].strip().upper(),
                    "direction": raw["direction"].strip().upper(),
                    "horizon": (raw.get("horizon") or "未标注").strip(),
                    "source": (raw.get("source") or "未标注").strip(),
                    "strategy": raw["strategy"].strip(),
                    "tier": raw["tier"].strip().lower(),
                    "risk_pct": float(raw["risk_pct"]),
                    "planned_rr": float(raw["planned_rr"]),
                    "realized_r": float(raw["realized_r"]),
                    "disciplined": raw["disciplined"].strip().lower() == "true",
                    "leak_tag": (raw.get("leak_tag") or "无").strip(),
                    "market_state": (raw.get("market_state") or "未标注").strip(),
                    "my_state": (raw.get("my_state") or "未标注").strip(),
                    "note": (raw.get("note") or "").strip(),
                }
            )
    return rows


def _summarize_trade_group(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"count": 0}
    wins = [r for r in rows if r["realized_r"] > 0]
    losses = [r for r in rows if r["realized_r"] < 0]
    breakevens = [r for r in rows if r["realized_r"] == 0]
    decisive = len(wins) + len(losses)
    win_rate = len(wins) / n
    ci = _wilson_ci_95(len(wins), n)
    total_r = sum(r["realized_r"] for r in rows)
    expectancy_r = total_r / n
    avg_win_r = (sum(r["realized_r"] for r in wins) / len(wins)) if wins else 0.0
    avg_loss_r = (sum(r["realized_r"] for r in losses) / len(losses)) if losses else 0.0
    realized_payoff = (avg_win_r / abs(avg_loss_r)) if avg_loss_r < 0 else None
    planned_rr_avg = sum(r["planned_rr"] for r in rows) / n
    return {
        "count": n,
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "win_rate": _round(win_rate, 4),
        "win_rate_ci_95": list(ci) if ci else None,
        "decisive_win_rate": _round(len(wins) / decisive, 4) if decisive > 0 else None,
        "total_r": _round(total_r, 3),
        "expectancy_r": _round(expectancy_r, 4),
        "avg_planned_rr": _round(planned_rr_avg, 3),
        "avg_win_r": _round(avg_win_r, 3),
        "avg_loss_r": _round(avg_loss_r, 3),
        "realized_payoff_ratio": _round(realized_payoff, 3) if realized_payoff is not None else None,
        "best_r": _round(max(r["realized_r"] for r in rows), 3),
        "worst_r": _round(min(r["realized_r"] for r in rows), 3),
    }


def _fmt_ci(ci: list[float] | None) -> str:
    if not ci:
        return "-"
    return f"{ci[0]*100:.1f}%–{ci[1]*100:.1f}%"


def audit_journal(
    journal_dir: str = DEFAULT_JOURNAL_DIR,
    write_md: bool = True,
    horizon: str | None = None,
) -> dict[str, Any]:
    """Compute realized R, equity/max-DD, Wilson 95% CI, strategy/leak attribution & rebuild account overview."""
    csv_name, md_name = resolve_journal_files(horizon)
    rows = _load_journal_rows(journal_dir, csv_name=csv_name)
    n = len(rows)
    target_n = tier1_required_samples(horizon)
    acct_label = horizon if horizon in HORIZON_CSV_MAP else "综合账本"

    epoch_state = _load_epoch_state(journal_dir) if horizon == "短线4H" else {}
    h_epoch = epoch_state.get("短线4H", {}) if horizon == "短线4H" else {}
    reset_idx = min(int(h_epoch.get("reset_row_count", 0) or 0), n) if horizon == "短线4H" else 0
    epoch_num = int(h_epoch.get("epoch", 1) or 1) if horizon == "短线4H" else 1

    # Equity & underwater drawdown curve (compounded using risk_pct * realized_r)
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    epoch_eq = 1.0
    epoch_peak = 1.0
    epoch_max_dd = 0.0
    lt_half_risk_active = False
    for idx, r in enumerate(rows):
        pnl_frac = r["risk_pct"] * r["realized_r"]
        eq = max(0.0, eq * (1.0 + pnl_frac))
        if eq > peak:
            peak = eq
        dd = (1.0 - eq / peak) if peak > 0 else 1.0
        if dd > max_dd:
            max_dd = dd
        if horizon != "短线4H":
            if not lt_half_risk_active and dd >= LONG_TERM_DD_LIMIT - 1e-9:
                lt_half_risk_active = True
            elif lt_half_risk_active and dd <= LONG_TERM_RECOVERY_CLEAR_DD + 1e-9:
                lt_half_risk_active = False
        if idx >= reset_idx:
            epoch_eq = max(0.0, epoch_eq * (1.0 + pnl_frac))
            if epoch_eq > epoch_peak:
                epoch_peak = epoch_eq
            edd = (1.0 - epoch_eq / epoch_peak) if epoch_peak > 0 else 1.0
            if edd > epoch_max_dd:
                epoch_max_dd = edd
    lifetime_cur_dd = (1.0 - eq / peak) if peak > 0 else 1.0
    epoch_cur_dd = (1.0 - epoch_eq / epoch_peak) if epoch_peak > 0 else 1.0
    cur_dd = epoch_cur_dd if horizon == "短线4H" else lifetime_cur_dd
    epoch_trade_count = n - reset_idx

    overall = _summarize_trade_group(rows)
    disc_rows = [r for r in rows if r["disciplined"]]
    tilt_rows = [r for r in rows if not r["disciplined"]]
    disc_summary = _summarize_trade_group(disc_rows)
    tilt_summary = _summarize_trade_group(tilt_rows)

    by_strategy = {
        s: _summarize_trade_group([r for r in rows if r["strategy"] == s]) for s in VALID_STRATEGIES
    }
    by_horizon = {
        h: _summarize_trade_group([r for r in rows if r["horizon"] == h]) for h in VALID_HORIZONS
    }
    by_market_state = {
        ms: _summarize_trade_group([r for r in rows if r["market_state"] == ms]) for ms in VALID_MARKET_STATES
    }
    by_my_state = {
        st: _summarize_trade_group([r for r in rows if r["my_state"] == st]) for st in VALID_MY_STATES
    }
    by_source = {
        src: _summarize_trade_group([r for r in rows if r["source"] == src]) for src in VALID_LOG_SOURCES
    }
    by_tier = {t: _summarize_trade_group([r for r in rows if r["tier"] == t]) for t in VALID_LOG_TIERS}

    # Execution leakage attribution
    leak_map: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        tag = r["leak_tag"] or "无"
        if tag != "无":
            leak_map.setdefault(tag, []).append(r)
    by_leak: dict[str, dict[str, Any]] = {}
    for tag, grp in sorted(leak_map.items(), key=lambda kv: sum(x["realized_r"] for x in kv[1])):
        by_leak[tag] = {
            "count": len(grp),
            "total_r": _round(sum(x["realized_r"] for x in grp), 3),
            "avg_r": _round(sum(x["realized_r"] for x in grp) / len(grp), 3),
        }

    # Unified Tier-0 -> Tier-1 graduation tracker & Regime wear check
    today_d = dt.date.today()
    t1 = _evaluate_tier1_status(rows, today=today_d, strategy=None, horizon=horizon)
    best_strat_disc_n = t1["best_single_strategy_disciplined_count"]
    best_strat_candidates = t1["qualifying_strategies"]
    recent_10_clean = t1["recent_10_zero_violations"]
    no_violation_30d = t1["no_violation_last_30d"]
    tier1_ready = t1["ready_for_tier1"]

    warnings: list[str] = []
    if n < 30:
        warnings.append(
            f"only {n} logged trades in {acct_label} (<30); sample too small for EV proof — treat first 30 trades as discipline & leakage check"
        )
    elif horizon == "短线4H" and len(disc_rows) < 100:
        warnings.append(
            f"短线4H disciplined sample is {len(disc_rows)}/100; mid-check done, keep Tier-0 (no immediate reversal) until 100 disciplined +EV trades"
        )
    short_disc = [r for r in disc_rows if r["horizon"] == "短线4H"] if horizon != "长线趋势" else []
    if len(short_disc) >= 30:
        short_wr = sum(1 for r in short_disc if r["realized_r"] > 0) / len(short_disc)
        short_exp = sum(r["realized_r"] for r in short_disc) / len(short_disc)
        if short_exp <= 0:
            warnings.append(
                f"DOWNGRADE_3PCT_TO_2PCT_WARNING: 短线4H disciplined sample (n={len(short_disc)}) E[R]={short_exp:+.3f}R (<=0, win_rate={short_wr:.1%}) — consider stepping down 1R to 2%/1% while refining setup"
            )
    if horizon == "短线4H":
        if cur_dd >= SHORT_TERM_DD_LIMIT - 1e-9:
            warnings.append(
                f"SHORT_TERM_30PCT_REVIEW_TRIGGER: 本轮(第{epoch_num}轮)累计回撤已达 {cur_dd:.2%} (>={SHORT_TERM_DD_LIMIT:.0%})！"
                "请开启冷静期并进入大复盘阶段，随后账户降级至下一/下两级或起始点（仓位依旧 1/3），"
                "完成后运行 `risk.py reset --horizon 短线4H --note '...'` 将回撤重置归 0%"
            )
        if epoch_trade_count >= 100:
            warnings.append(
                f"SHORT_TERM_100_TRADES_REVIEW_TRIGGER: 本轮(第{epoch_num}轮)已满 {epoch_trade_count} 笔订单（>=100 笔复盘触发线），请执行阶段大复盘"
            )
    elif lt_half_risk_active:
        warnings.append(
            f"LONG_TERM_OPTION_A_HALF_RISK_ACTIVE: 长线账户当前回撤为 {cur_dd:.2%}（已触发过 -20% 线且尚未回到 -10% 以内）—"
            "首次破 -20% 强制空仓冷静 7–14 天审视大周期反手，恢复后单笔风险强制砍半 <= 1% 爬坑（水下正常止损不再复锁 24h），爬回 -10% 以内恢复 2%（低谷绝不充钱）"
        )
    if tilt_rows:
        tilt_r = sum(r["realized_r"] for r in tilt_rows)
        warnings.append(
            f"{len(tilt_rows)} undisciplined/tilted trades logged (cumulative {tilt_r:+.2f}R); review triggers before sizing up"
        )
    if disc_rows:
        avg_loss_disc = disc_summary.get("avg_loss_r", 0.0)
        if avg_loss_disc < -1.15:
            warnings.append(
                f"average disciplined loss is {avg_loss_disc:.2f}R (worse than -1.15R); check stop slippage or manual stop-widening"
            )
    recent_disc_10 = disc_rows[-10:]
    if len(recent_disc_10) >= 10:
        rec_r = sum(r["realized_r"] for r in recent_disc_10)
        if rec_r <= -3.0:
            warnings.append(
                f"REGIME_WEAR_WARNING: last 10 disciplined trades sum to {rec_r:+.2f}R (<= -3R); check if market shifted into choppy regime and cut frequency"
            )

    today_str = today_d.isoformat()
    md_path = Path(journal_dir) / md_name
    if write_md:
        title_suffix = f" · {horizon}" if horizon in HORIZON_CSV_MAP else ""
        if horizon == "短线4H":
            milestone_line = (
                f"> - **短线4H 本轮闯关（第 `{epoch_num}` 轮）**：本轮订单 **`{epoch_trade_count}/100`** ｜ 本轮回撤 **`{cur_dd:.2%}`**（`-30%` 或 `100` 笔触发复盘降级并重置回 `0%`）｜ 历史总守纪 **`{len(disc_rows)}/100`**"
            )
        elif horizon == "长线趋势":
            lt_mode_tag = "水下砍半爬坑中 (`1R≤1%`)" if lt_half_risk_active else "正常巡航 (`1R=2%`)"
            milestone_line = (
                f"> - **长线趋势 样本与状态**：守纪 **`{len(disc_rows)}/30`** ｜ 当前档位：**{lt_mode_tag}**"
                "（`-20%` 休 7–14 天审视大周期反手 + 水下 `1%` 砍半爬坑至 `-10%` 恢复）"
            )
        else:
            short_disc_n = len([r for r in disc_rows if r["horizon"] == "短线4H"])
            long_disc_n = len([r for r in disc_rows if r["horizon"] == "长线趋势"])
            milestone_line = f"> - **分周期样本进度**：短线4H 守纪 **`{short_disc_n}/100`** ｜ 长线趋势 守纪 **`{long_disc_n}/30`**"

        md_lines: list[str] = [
            f"# 期货实盘与执行归因总览{title_suffix}",
            "",
            f"> [!note] 自动生成归因总览（最后同步：`{today_str}`）",
            f"> 数据源：`{csv_name}`（严禁手改本表，使用 `risk.py log` / `risk.py audit` 自动更新）",
            f"> - **总笔数**：{n}（守纪 `{len(disc_rows)}` ｜ 违纪上头 `{len(tilt_rows)}`）｜ **理论复利净值**：`{eq:.4f}x` ｜ **当前回撤**：`{cur_dd:.2%}` ｜ **历史最大回撤**：`{max_dd:.2%}`（注：单账户独立核算；低谷期严禁充钱补血）",
            milestone_line,
            f"> - **阶梯 0 → 阶梯 1 进度**：单策略最高守纪样本 `{best_strat_disc_n}/{target_n}` ｜ 证实 +EV 策略：`{'、'.join(best_strat_candidates) if best_strat_candidates else '无'}` ｜ 近 10 笔且近 30 天零违纪：`{'是' if (recent_10_clean and no_violation_30d) else '否'}` ｜ 升级资格：`{'已解锁（允许阶梯 1 档位与合法反手）' if tier1_ready else '未解锁（阶梯 0，禁即时反手）'}`",
        ]
        if n > 0:
            md_lines.extend(
                [
                    f"> - **总体实现**：总盈亏 `{overall['total_r']:+.2f}R` ｜ 期望 `E[R] = {overall['expectancy_r']:+.3f}R` ｜ 胜率 `{overall['win_rate']:.1%}`（95% CI：`{_fmt_ci(overall['win_rate_ci_95'])}`）｜ 均赢 `{overall['avg_win_r']:+.2f}R` / 均亏 `{overall['avg_loss_r']:.2f}R`",
                    f"> - **纪律照妖镜**：守纪单 `{disc_summary.get('total_r', 0.0):+.2f}R`（n={len(disc_rows)}） vs 违纪单 `{tilt_summary.get('total_r', 0.0):+.2f}R`（n={len(tilt_rows)}）",
                ]
            )
        if warnings:
            md_lines.extend(["", "> [!warning] 风控与统计预警"])
            for w in warnings:
                md_lines.append(f"> - {w}")

        md_lines.extend(
            [
                "",
                "## 1. 按策略标签归因（谁在赚钱 vs 谁在放血）",
                "",
                "| 策略标签 | 笔数 | 胜率 | 胜率 95% 置信区间 | 期望 E[R] | 总盈亏 (R) | 均赢 / 均亏 (R) | 计划平均 R:R |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for s in VALID_STRATEGIES:
            st = by_strategy[s]
            if st["count"] == 0:
                md_lines.append(f"| {s} | 0 | - | - | - | - | - | - |")
            else:
                md_lines.append(
                    f"| {s} | {st['count']} | {st['win_rate']:.1%} | {_fmt_ci(st['win_rate_ci_95'])} | "
                    f"{st['expectancy_r']:+.3f}R | {st['total_r']:+.2f}R | "
                    f"{st['avg_win_r']:+.2f} / {st['avg_loss_r']:.2f} | {st['avg_planned_rr']:.2f}:1 |"
                )

        md_lines.extend(
            [
                "",
                "## 2. 按开单来源归因（有宏观/预案支撑 vs 纯裸K无观点）",
                "",
                "| 开单来源 | 笔数 | 胜率 | 胜率 95% 置信区间 | 期望 E[R] | 总盈亏 (R) | 均赢 / 均亏 (R) |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for src in VALID_LOG_SOURCES:
            st = by_source[src]
            if st["count"] == 0 and src == "未标注":
                continue
            if st["count"] == 0:
                md_lines.append(f"| {src} | 0 | - | - | - | - | - |")
            else:
                md_lines.append(
                    f"| {src} | {st['count']} | {st['win_rate']:.1%} | {_fmt_ci(st['win_rate_ci_95'])} | "
                    f"{st['expectancy_r']:+.3f}R | {st['total_r']:+.2f}R | "
                    f"{st['avg_win_r']:+.2f} / {st['avg_loss_r']:.2f} |"
                )

        md_lines.extend(
            [
                "",
                "## 3. 执行漏水归因（滑点 / 早平 / 移损 / 上头损耗）",
                "",
                "| 漏水标签 | 次数 | 累计盈亏 (R) | 单笔均值 (R) |",
                "| --- | --- | --- | --- |",
            ]
        )
        if by_leak:
            for tag, info in by_leak.items():
                md_lines.append(
                    f"| {tag} | {info['count']} | {info['total_r']:+.2f}R | {info['avg_r']:+.2f}R |"
                )
        else:
            md_lines.append("| 暂无漏水记录 | 0 | 0.00R | - |")

        md_lines.extend(
            [
                "",
                "## 4. 状态归因（什么市场状态 & 什么自身状态最容易流血）",
                "",
                "| 市场状态 | 笔数 | 胜率 | 期望 E[R] | 总盈亏 (R) |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        ms_any = False
        for ms in VALID_MARKET_STATES:
            st = by_market_state[ms]
            if st["count"] == 0:
                continue
            ms_any = True
            md_lines.append(f"| {ms} | {st['count']} | {st['win_rate']:.1%} | {st['expectancy_r']:+.3f}R | {st['total_r']:+.2f}R |")
        if not ms_any:
            md_lines.append("| 暂无记录 | 0 | - | - | - |")

        md_lines.extend(
            [
                "",
                "| 当时自身状态 | 笔数 | 胜率 | 期望 E[R] | 总盈亏 (R) |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        my_any = False
        for st_name in VALID_MY_STATES:
            st = by_my_state[st_name]
            if st["count"] == 0:
                continue
            my_any = True
            md_lines.append(f"| {st_name} | {st['count']} | {st['win_rate']:.1%} | {st['expectancy_r']:+.3f}R | {st['total_r']:+.2f}R |")
        if not my_any:
            md_lines.append("| 暂无记录 | 0 | - | - | - |")

        md_lines.extend(
            [
                "",
                "## 5. 最近成交明细（最新 20 笔）",
                "",
                "| 日期 | 周期 | 标的 | 方向 | 来源 | 策略 | 风险 | 计划 R:R | 实际 R | 守纪 | 漏水 | 市场状态 | 自身状态 | 备注（含直觉类型） |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        if rows:
            for r in reversed(rows[-20:]):
                safe_note = r["note"].replace("|", "/").replace("\n", " ")
                md_lines.append(
                    f"| {r['date']} | {r['horizon']} | {r['symbol']} | {r['direction']} | {r['source']} | {r['strategy']} | "
                    f"{r['risk_pct']:.2%} | {r['planned_rr']:.2f}:1 | {r['realized_r']:+.2f}R | "
                    f"{'是' if r['disciplined'] else '否'} | {r['leak_tag']} | {r['market_state']} | {r['my_state']} | {safe_note} |"
                )
        else:
            md_lines.append("| 暂无实盘记录 | - | - | - | - | - | - | - | - | - | - | - | - | - |")

        md_lines.append("")
        md_path.write_text("\n".join(md_lines), encoding="utf-8")

    return {
        "mode": "audit",
        "account": acct_label,
        "journal_dir": str(Path(journal_dir)),
        "csv_path": str(Path(journal_dir) / csv_name),
        "overview_path": str(md_path),
        "overview_written": write_md,
        "equity": {
            "compounded_multiple": _round(eq, 4),
            "current_drawdown": _round(cur_dd, 4),
            "lifetime_drawdown": _round(lifetime_cur_dd, 4),
            "max_drawdown": _round(max_dd, 4),
            "epoch": epoch_num,
            "epoch_trade_count": epoch_trade_count,
            "epoch_compounded_multiple": _round(epoch_eq, 4),
        },
        "overall": overall,
        "discipline_split": {
            "disciplined": disc_summary,
            "undisciplined": tilt_summary,
        },
        "by_strategy": by_strategy,
        "by_horizon": by_horizon,
        "by_market_state": by_market_state,
        "by_my_state": by_my_state,
        "by_source": by_source,
        "by_tier": by_tier,
        "by_leak_tag": by_leak,
        "tier1_graduation": {
            "best_single_strategy_disciplined_count": best_strat_disc_n,
            "target_count": target_n,
            "qualifying_strategies": best_strat_candidates,
            "recent_10_zero_violations": recent_10_clean,
            "no_violation_last_30d": no_violation_30d,
            "ready_for_tier1": tier1_ready,
        },
        "warnings": warnings,
    }


def audit_all_accounts(
    journal_dir: str = DEFAULT_JOURNAL_DIR,
    write_md: bool = True,
) -> dict[str, Any]:
    """Audit isolated Short-Term 4H and Long-Term Trend ledgers independently & write combined index."""
    accounts: dict[str, dict[str, Any]] = {}
    for h in ACCOUNT_HORIZONS:
        accounts[h] = audit_journal(journal_dir=journal_dir, write_md=write_md, horizon=h)

    today_str = dt.date.today().isoformat()
    index_path = Path(journal_dir) / AUDIT_MD_NAME
    if write_md:
        lines = [
            "# 期货实盘与执行归因总览（双账户独立分账）",
            "",
            f"> [!note] 自动生成双账户总入口（最后同步：`{today_str}`）",
            "> 短线 4H 与长线趋势各自独立记录 CSV、独立计算净值/回撤与连损熔断，互不污染（仅在同向高相关总敞口上合并控制在 `≤ 4%`）。",
            "",
            "| 独立账户 | 数据源 CSV | 笔数（守纪/违纪） | 净值 | 当前回撤 | 历史最大回撤 | 期望 E[R] | 胜率 | 阶梯 1 进度 | 详情页 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for h in ACCOUNT_HORIZONS:
            a = accounts[h]
            ov = a["overall"]
            disc_n = a["discipline_split"]["disciplined"].get("count", 0)
            tilt_n = a["discipline_split"]["undisciplined"].get("count", 0)
            eq_m = a["equity"]["compounded_multiple"]
            cur_dd = a["equity"]["current_drawdown"]
            max_dd = a["equity"]["max_drawdown"]
            exp_s = f"{ov['expectancy_r']:+.3f}R" if ov["count"] > 0 else "-"
            wr_s = f"{ov['win_rate']:.1%}" if ov["count"] > 0 else "-"
            t1 = a["tier1_graduation"]
            prog = f"{t1['best_single_strategy_disciplined_count']}/{t1['target_count']} ({'已解锁' if t1['ready_for_tier1'] else '阶梯0'})"
            md_link = Path(a["overview_path"]).stem
            csv_name = Path(a["csv_path"]).name
            lines.append(
                f"| **{h}** | `{csv_name}` | {ov['count']}（{disc_n}/{tilt_n}） | `{eq_m:.4f}x` | `{cur_dd:.2%}` | `{max_dd:.2%}` | {exp_s} | {wr_s} | {prog} | [[{md_link}]] |"
            )

        all_warns: list[str] = []
        for h in ACCOUNT_HORIZONS:
            for w in accounts[h]["warnings"]:
                all_warns.append(f"**[{h}]** {w}")
        if all_warns:
            lines.extend(["", "> [!warning] 当前分账户风控与统计预警"])
            for w in all_warns:
                lines.append(f"> - {w}")
        lines.append("")
        index_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "mode": "audit_all",
        "journal_dir": str(Path(journal_dir)),
        "index_path": str(index_path),
        "overview_written": write_md,
        "accounts": accounts,
    }


def log_trade(
    symbol: str,
    direction: str,
    strategy: str,
    risk_pct: float,
    planned_rr: float,
    realized_r: float,
    horizon: str = "未标注",
    source: str = "未标注",
    disciplined: bool = True,
    leak_tag: str = "无",
    market_state: str = "未标注",
    my_state: str = "未标注",
    tier: str = "normal",
    note: str = "",
    trade_date: str | None = None,
    journal_dir: str = DEFAULT_JOURNAL_DIR,
    auto_audit: bool = True,
) -> dict[str, Any]:
    """Atomically append 1 closed futures trade to its isolated horizon CSV & refresh overviews."""
    sym = symbol.strip().upper()
    if not sym:
        raise ValueError("symbol must be non-empty (e.g. BTCUSDT)")
    dir_norm = direction.strip().upper()
    if dir_norm not in VALID_DIRECTIONS:
        raise ValueError(f"direction must be one of {VALID_DIRECTIONS}")
    if horizon not in VALID_HORIZONS:
        raise ValueError(f"horizon must be one of {VALID_HORIZONS}")
    if source not in VALID_LOG_SOURCES:
        raise ValueError(f"source must be one of {VALID_LOG_SOURCES}")
    if strategy not in VALID_STRATEGIES:
        raise ValueError(f"strategy must be one of {VALID_STRATEGIES}")
    tier_norm = tier.strip().lower()
    if tier_norm not in VALID_LOG_TIERS:
        raise ValueError(f"tier must be one of {VALID_LOG_TIERS}")
    if leak_tag not in VALID_LEAK_TAGS:
        raise ValueError(f"leak_tag must be one of {VALID_LEAK_TAGS}")
    if market_state not in VALID_MARKET_STATES:
        raise ValueError(f"market_state must be one of {VALID_MARKET_STATES}")
    if my_state not in VALID_MY_STATES:
        raise ValueError(f"my_state must be one of {VALID_MY_STATES}")
    if not (0.0 < risk_pct <= 0.25):
        raise ValueError("risk_pct must be in (0, 0.25]")
    if planned_rr <= 0:
        raise ValueError("planned_rr must be positive")
    d_str = _format_trade_timestamp(trade_date)
    clean_note = note.replace("\r\n", " ").replace("\n", " ").strip()

    routed_horizon = horizon if horizon in HORIZON_CSV_MAP else None
    csv_name, _ = resolve_journal_files(routed_horizon)
    csv_path = _ensure_journal_csv(journal_dir, csv_name=csv_name)
    # Upgrade legacy CSV header in-place if any new column is missing
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        existing_header = next(csv.reader(fh), [])
    if existing_header and any(col not in existing_header for col in CSV_COLUMNS):
        legacy_rows = _load_journal_rows(journal_dir, csv_name=csv_name)
        fd, tmp_name = tempfile.mkstemp(dir=str(csv_path.parent), prefix=".tmp_csv_", suffix=".csv")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as out_fh:
                w = csv.DictWriter(out_fh, fieldnames=CSV_COLUMNS)
                w.writeheader()
                for lr in legacy_rows:
                    w.writerow(
                        {
                            "date": lr["date"],
                            "symbol": lr["symbol"],
                            "direction": lr["direction"],
                            "horizon": lr["horizon"],
                            "source": lr["source"],
                            "strategy": lr["strategy"],
                            "tier": lr["tier"],
                            "risk_pct": f"{lr['risk_pct']:.4f}",
                            "planned_rr": f"{lr['planned_rr']:.3f}",
                            "realized_r": f"{lr['realized_r']:.3f}",
                            "disciplined": "true" if lr["disciplined"] else "false",
                            "leak_tag": lr["leak_tag"],
                            "market_state": lr["market_state"],
                            "my_state": lr["my_state"],
                            "note": lr["note"],
                        }
                    )
            os.replace(tmp_name, csv_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    row_dict = {
        "date": d_str,
        "symbol": sym,
        "direction": dir_norm,
        "horizon": horizon,
        "source": source,
        "strategy": strategy,
        "tier": tier_norm,
        "risk_pct": f"{risk_pct:.4f}",
        "planned_rr": f"{planned_rr:.3f}",
        "realized_r": f"{realized_r:.3f}",
        "disciplined": "true" if disciplined else "false",
        "leak_tag": leak_tag,
        "market_state": market_state,
        "my_state": my_state,
        "note": clean_note,
    }

    with csv_path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writerow(row_dict)

    out: dict[str, Any] = {
        "mode": "log",
        "account": routed_horizon or "综合账本",
        "csv_path": str(csv_path),
        "logged_row": row_dict,
    }
    if auto_audit:
        if routed_horizon is not None:
            out["audit"] = audit_journal(journal_dir=journal_dir, write_md=True, horizon=routed_horizon)
            audit_all_accounts(journal_dir=journal_dir, write_md=True)
        else:
            out["audit"] = audit_journal(journal_dir=journal_dir, write_md=True, horizon=None)
    return out


def reset_account_epoch(
    horizon: str = "短线4H",
    note: str = "",
    new_capital: float | None = None,
    reset_date: str | None = None,
    journal_dir: str = DEFAULT_JOURNAL_DIR,
    auto_audit: bool = True,
) -> dict[str, Any]:
    """Reset Short-Term current-epoch -30% drawdown & 100-trade counter back to 0 after review & level step-down."""
    if horizon != "短线4H":
        raise ValueError("reset_account_epoch currently only applies to --horizon 短线4H (长线趋势 maintains overall -20% curve)")
    clean_note = (note or "").replace("\r\n", " ").replace("\n", " ").strip()
    if not clean_note:
        raise ValueError("note is required when resetting epoch (e.g. '触发-30%复盘，从3000U降级至1500U重开')")
    if new_capital is not None and new_capital <= 0:
        raise ValueError("new_capital must be positive")

    csv_name, _ = resolve_journal_files(horizon)
    rows = _load_journal_rows(journal_dir, csv_name=csv_name)
    state = _load_epoch_state(journal_dir)
    prev = state.get(horizon, {})
    next_epoch = int(prev.get("epoch", 1) or 1) + 1
    history = list(prev.get("history", []))
    ts = _format_trade_timestamp(reset_date)
    entry_rec = {
        "from_epoch": next_epoch - 1,
        "to_epoch": next_epoch,
        "reset_at": ts,
        "reset_row_count": len(rows),
        "new_capital": new_capital,
        "note": clean_note,
    }
    history.append(entry_rec)
    state[horizon] = {
        "epoch": next_epoch,
        "reset_row_count": len(rows),
        "reset_at": ts,
        "new_capital": new_capital,
        "note": clean_note,
        "history": history,
    }
    state_path = _save_epoch_state(journal_dir, state)
    out: dict[str, Any] = {
        "mode": "reset",
        "account": horizon,
        "state_path": str(state_path),
        "new_epoch": next_epoch,
        "reset_row_count": len(rows),
        "current_drawdown_after_reset": 0.0,
        "new_capital": new_capital,
        "note": clean_note,
    }
    if auto_audit:
        out["audit"] = audit_journal(journal_dir=journal_dir, write_md=True, horizon=horizon)
        audit_all_accounts(journal_dir=journal_dir, write_md=True)
    return out


def run_self_tests() -> None:
    """Deterministic unit tests for pure futures geometry, 3-slice caps, -30% reset vs -20% long-term, & Monte Carlo."""
    # Test 1: Pure geometry SHORT without --prob (single clean target, no TP1)
    r1 = calc_trade(
        entry=81, stop=84, target=60, capital=10000, risk_pct=0.01, fee_bps=0, atr=3.0, liq=90,
        strategy="趋势波段", horizon="长线趋势", journal_dir=None,
    )
    assert r1["direction"] == "SHORT"
    assert r1["gates"]["verdict"] == "PASS"
    assert r1["liquidation_check"]["liq_beyond_stop_pass"] is True
    assert r1["atr_check"]["anti_noise_pass"] is True
    assert math.isclose(r1["geometry"]["full_target_effective_rr"], 7.0, rel_tol=1e-6)
    assert math.isclose(r1["geometry"]["effective_rr_after_costs"], 7.0, rel_tol=1e-6)
    assert r1["sizing"]["sizing_mode"] == "long_term_whole_account_compound"

    # Test 1b: Short-term 3-slice isolated margin + 5x altcoin / 10x BTC leverage cap auto-truncates narrow-stop sizing!
    # 2000U short-term -> 1/3 slice = 666.67U; altcoin ETHUSDT 5x cap -> max notional = 3333.33U.
    # With 1% stop (entry=100, stop=99, target=103, fee_bps=0), 1R=60U uncapped notional would be 6000U (9x slice lev) -> auto-capped to 3333.33U (max loss 33.33U)!
    r_3slice_alt = calc_trade(
        entry=100, stop=99, target=103, capital=2000, risk_pct=0.03, fee_bps=0,
        horizon="短线4H", symbol="ETHUSDT", journal_dir=None,
    )
    assert r_3slice_alt["gates"]["verdict"] == "PASS"
    assert r_3slice_alt["sizing"]["sizing_mode"] == "short_term_3slice_isolated"
    assert r_3slice_alt["sizing"]["capped_by_slice_leverage"] is True
    assert math.isclose(r_3slice_alt["sizing"]["isolated_slice_leverage"], 5.0, rel_tol=1e-4)
    assert math.isclose(r_3slice_alt["sizing"]["position_notional"], 2000.0 / 3.0 * 5.0, rel_tol=1e-3)
    assert math.isclose(r_3slice_alt["sizing"]["max_loss_amount"], 33.33, abs_tol=0.02)

    # Same 1% stop on BTCUSDT (10x slice cap -> max notional 6666.67U > 6000U) -> NOT capped, full 60U 1R!
    r_3slice_btc = calc_trade(
        entry=100, stop=99, target=103, capital=2000, risk_pct=0.03, fee_bps=0,
        horizon="短线4H", symbol="BTCUSDT", journal_dir=None,
    )
    assert r_3slice_btc["sizing"]["capped_by_slice_leverage"] is False
    assert math.isclose(r_3slice_btc["sizing"]["max_loss_amount"], 60.0, rel_tol=1e-4)

    # Test 1c: Negative funding NEVER shrinks stop distance or pushes breakeven stop into loss territory
    r_neg_f = calc_trade(
        entry=100, stop=95, target=115, capital=10000, risk_pct=0.01, fee_bps=20, days=5, funding_bps_day=-10,
        horizon="长线趋势", journal_dir=None,
    )
    assert math.isclose(r_neg_f["sizing"]["position_units"], 100.0 / 5.195, rel_tol=1e-5)
    assert r_neg_f["exit_plan"]["breakeven_trail_stop"] >= 100.20 - 1e-6

    # Test 1d: Wide-trend fee scales with actual exit price & breakeven stop excludes unincurred future funding
    r_wide = calc_trade(
        entry=100, stop=80, target=200, capital=10000, risk_pct=0.01, fee_bps=20, days=20, funding_bps_day=5,
        horizon="长线趋势", journal_dir=None,
    )
    assert math.isclose(r_wide["geometry"]["full_target_effective_rr"], 98.70 / 21.18, rel_tol=1e-4)
    assert math.isclose(r_wide["exit_plan"]["breakeven_trail_stop"], 100.2002, abs_tol=1e-4)

    # Test 2: Reversal bounds (0.8x-1.1x passes in dry-run; >1.1x revenge martingale rejected)
    r_rev_ok = calc_trade(entry=100, stop=95, target=115, risk_pct=0.011, prev_risk_pct=0.01, fee_bps=0, journal_dir=None)
    assert r_rev_ok["gates"]["verdict"] == "PASS"
    assert r_rev_ok["reversal_check"]["within_0_8x_to_1_1x"] is True
    r_rev_bad = calc_trade(entry=100, stop=95, target=115, risk_pct=0.015, prev_risk_pct=0.01, fee_bps=0, journal_dir=None)
    assert r_rev_bad["gates"]["verdict"] == "REJECT_REVERSAL_OVERBET_ABOVE_1_1X"

    # Test 3: Liquidation inside stop, correlated exposure hard cap >4%, & low R:R / A+ floor
    r_liq = calc_trade(entry=100, stop=95, target=115, liq=96, fee_bps=0, journal_dir=None)
    assert r_liq["gates"]["verdict"] == "REJECT_LIQUIDATION_INSIDE_STOP"
    r_cl = calc_trade(entry=100, stop=95, target=115, risk_pct=0.02, cluster_open_risk_pct=0.03, fee_bps=0, journal_dir=None)
    assert r_cl["gates"]["verdict"] == "REJECT_CLUSTER_EXPOSURE_CAP"
    assert r_cl["gates"]["cluster_cap_pass"] is False
    r_low = calc_trade(entry=100, stop=95, target=108, fee_bps=0, journal_dir=None)
    assert r_low["gates"]["verdict"] == "REJECT_LOW_RR"
    r_aplus = calc_trade(entry=100, stop=95, target=111, tier="a_plus", risk_pct=0.02, fee_bps=0, journal_dir=None)
    assert r_aplus["gates"]["verdict"] == "REJECT_LOW_RR"

    # Test 4: Optional empirical prob Kelly warnings + ATR noise warning
    r_kf = calc_trade(entry=100, stop=95, target=115, prob=0.40, capital=10000, risk_pct=0.22, fee_bps=0, journal_dir=None)
    assert any("FULL Kelly" in w for w in r_kf["warnings"])
    r_kq = calc_trade(entry=100, stop=95, target=115, prob=0.40, capital=10000, risk_pct=0.08, fee_bps=0, journal_dir=None)
    assert any("quarter-Kelly" in w for w in r_kq["warnings"])
    r_noise = calc_trade(entry=100, stop=99, target=104, atr=2.0, fee_bps=0, journal_dir=None)
    assert r_noise["atr_check"]["anti_noise_pass"] is False

    # Test 5: Monte Carlo stress test
    sim_safe = calc_sim(prob=0.50, rr=2.0, risk_pct=0.02, trades=100, runs=1500, seed=42)
    sim_wild = calc_sim(prob=0.50, rr=2.0, risk_pct=0.10, trades=100, runs=1500, seed=42)
    assert sim_safe["analytical_reference"]["risk_vs_kelly"] == "SAFE_UNDER_QUARTER_KELLY"
    assert sim_safe["drawdown_stress"]["p95_max_drawdown"] < 0.30
    assert sim_wild["drawdown_stress"]["p95_max_drawdown"] > 0.50

    # Test 6: Realized futures trade journal log (with source) + attribution audit + Wilson 95% CI
    with tempfile.TemporaryDirectory() as tmp:
        log_trade(
            symbol="BTCUSDT",
            direction="LONG",
            source="有宏观/预案支撑",
            strategy="趋势波段",
            risk_pct=0.01,
            planned_rr=2.5,
            realized_r=2.4,
            disciplined=True,
            leak_tag="无",
            note="1.5R平半，尾仓追踪",
            trade_date="2026-12-17",
            journal_dir=tmp,
            auto_audit=False,
        )
        log_trade(
            symbol="BTCUSDT",
            direction="SHORT",
            source="纯裸K无观点",
            strategy="趋势波段",
            risk_pct=0.01,
            planned_rr=2.2,
            realized_r=-1.3,
            disciplined=True,
            leak_tag="滑点穿损",
            note="急拉滑点",
            trade_date="2026-12-18",
            journal_dir=tmp,
            auto_audit=False,
        )
        res_log = log_trade(
            symbol="ETHUSDT",
            direction="LONG",
            source="纯裸K无观点",
            strategy="震荡反转",
            risk_pct=0.02,
            planned_rr=2.0,
            realized_r=-1.0,
            disciplined=False,
            leak_tag="上头连开",
            tier="reversal",
            note="违纪追单",
            trade_date="2026-12-18",
            journal_dir=tmp,
            auto_audit=True,
        )
        au = res_log["audit"]
        assert au["overall"]["count"] == 3
        assert au["by_source"]["有宏观/预案支撑"]["count"] == 1
        assert au["by_source"]["纯裸K无观点"]["count"] == 2
        assert math.isclose(au["discipline_split"]["disciplined"]["total_r"], 1.1, abs_tol=1e-3)
        assert math.isclose(au["discipline_split"]["undisciplined"]["total_r"], -1.0, abs_tol=1e-3)
        assert au["by_leak_tag"]["上头连开"]["count"] == 1
        assert au["overall"]["win_rate_ci_95"] is not None
        assert (Path(tmp) / AUDIT_MD_NAME).is_file()

        # Test 7: Deterministic CSV state-machine guardrails inside calc_trade
        # On 2026-12-18 there is a reversal stop-loss AND -3.3% daily PnL -> HARD LOCKED & sizing suppressed!
        r_lock = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.01, fee_bps=0,
            journal_dir=tmp, today_str="2026-12-18",
        )
        assert r_lock["gates"]["verdict"] == "LOCKED_DAILY_CIRCUIT_BREAKER"
        assert "sizing" not in r_lock

        # Test 7b: Daily loss count limit is 3 normal losses (2 small normal losses still PASS, 3rd triggers LOCK)
        with tempfile.TemporaryDirectory() as tmp_3loss:
            for _i in range(2):
                log_trade(
                    symbol="BTCUSDT", direction="LONG", source="纯裸K无观点", strategy="趋势波段",
                    risk_pct=0.005, planned_rr=2.5, realized_r=-1.0, disciplined=True,
                    trade_date="2026-12-20", journal_dir=tmp_3loss, auto_audit=False,
                )
            r_2loss_ok = calc_trade(
                entry=100, stop=95, target=115, capital=10000, risk_pct=0.005, fee_bps=0,
                journal_dir=tmp_3loss, today_str="2026-12-20",
            )
            assert r_2loss_ok["gates"]["verdict"] == "PASS"
            log_trade(
                symbol="BTCUSDT", direction="LONG", source="纯裸K无观点", strategy="趋势波段",
                risk_pct=0.005, planned_rr=2.5, realized_r=-1.0, disciplined=True,
                trade_date="2026-12-20", journal_dir=tmp_3loss, auto_audit=False,
            )
            r_3loss_lock = calc_trade(
                entry=100, stop=95, target=115, capital=10000, risk_pct=0.005, fee_bps=0,
                journal_dir=tmp_3loss, today_str="2026-12-20",
            )
            assert r_3loss_lock["gates"]["verdict"] == "LOCKED_CONSECUTIVE_3_LOSSES_24H"
            assert "sizing" not in r_3loss_lock

        # Test 7c: Cross-day 3 consecutive losses lock for full 24h (only for that horizon!), then unlock;
        # Dual-account isolation: 短线4H lock NEVER locks 长线趋势!
        with tempfile.TemporaryDirectory() as tmp_xd:
            for d in ("2026-12-10", "2026-12-12", "2026-12-14"):
                log_trade(
                    symbol="BTCUSDT", direction="LONG", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
                    risk_pct=0.03, planned_rr=2.0, realized_r=-0.4, disciplined=True,
                    market_state="宽幅震荡", my_state="冷静按计划",
                    trade_date=f"{d}T10:00", journal_dir=tmp_xd, auto_audit=False,
                )
            # Even with small early-close losses (-0.4R each), 3 consecutive losses still HARD LOCK 短线4H!
            r_xd_lock = calc_trade(
                entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, fee_bps=0,
                horizon="短线4H", journal_dir=tmp_xd, today_str="2026-12-14T18:00",
            )
            assert r_xd_lock["gates"]["verdict"] == "LOCKED_CONSECUTIVE_3_LOSSES_24H"
            # Meanwhile 长线趋势 isolated account is NOT locked!
            r_long_free = calc_trade(
                entry=100, stop=95, target=115, capital=10000, risk_pct=0.02, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_xd, today_str="2026-12-14T18:00",
            )
            assert r_long_free["gates"]["verdict"] == "PASS"
            # After full 24h rest, 短线4H unlocks
            r_xd_after = calc_trade(
                entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, fee_bps=0,
                horizon="短线4H", journal_dir=tmp_xd, today_str="2026-12-15T12:00",
            )
            assert r_xd_after["gates"]["verdict"] == "PASS"

        # Test 7d: 24h daily -10% drawdown backstop (even with only 2 trades / slippage) triggers LOCKED_DAILY_CIRCUIT_BREAKER
        with tempfile.TemporaryDirectory() as tmp_d10:
            log_trade(
                symbol="BTCUSDT", direction="LONG", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
                risk_pct=0.03, planned_rr=2.0, realized_r=-1.8, disciplined=True, leak_tag="滑点穿损",
                trade_date="2026-12-20T10:00", journal_dir=tmp_d10, auto_audit=False,
            )
            log_trade(
                symbol="ETHUSDT", direction="SHORT", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
                risk_pct=0.03, planned_rr=2.0, realized_r=-1.6, disciplined=True, leak_tag="滑点穿损",
                trade_date="2026-12-20T12:00", journal_dir=tmp_d10, auto_audit=False,
            )
            # 2 trades totaling -3.4R (-10.2%) -> LOCKED!
            r_d10 = calc_trade(
                entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, fee_bps=0,
                horizon="短线4H", journal_dir=tmp_d10, today_str="2026-12-20T15:00",
            )
            assert r_d10["gates"]["verdict"] == "LOCKED_DAILY_CIRCUIT_BREAKER"

        # Test 7e: Decoupled drawdown rules!
        # (1) 长线趋势 Option A: first crossing >=20% locks 7 days -> then enforces <=1% half-risk cap -> normal underwater loss does NOT re-lock 24h -> climbing back <=10% DD restores full 2% sizing!
        with tempfile.TemporaryDirectory() as tmp_dd20:
            seq = [
                ("2026-11-01T10:00", -1.0), ("2026-11-02T10:00", -1.0), ("2026-11-03T10:00", +0.1),
                ("2026-11-10T10:00", -1.0), ("2026-11-11T10:00", -1.0), ("2026-11-12T10:00", +0.1),
                ("2026-11-20T10:00", -1.0), ("2026-11-21T10:00", -1.0), ("2026-11-22T10:00", +0.1),
                ("2026-12-01T10:00", -1.0), ("2026-12-02T10:00", -1.0),
            ]
            for ts_d, r_v in seq:
                log_trade(
                    symbol="BTCUSDT", direction="LONG", horizon="长线趋势", source="有宏观/预案支撑", strategy="趋势波段",
                    risk_pct=0.03, planned_rr=2.0, realized_r=r_v, disciplined=True,
                    trade_date=ts_d, journal_dir=tmp_dd20, auto_audit=False,
                )
            # Same day & 3 days later (<7d): locked in 7-day macro reflection cooldown!
            r_dd_lock = calc_trade(
                entry=100, stop=95, target=115, capital=8000, risk_pct=0.01, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-02T18:00",
            )
            assert r_dd_lock["gates"]["verdict"] == "LOCKED_LONG_TERM_20PCT_7D_COOLDOWN"
            r_dd_day3 = calc_trade(
                entry=100, stop=95, target=115, capital=8000, risk_pct=0.01, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-05T18:00",
            )
            assert r_dd_day3["gates"]["verdict"] == "LOCKED_LONG_TERM_20PCT_7D_COOLDOWN"

            # After 8 days (2026-12-10): 7d cooldown done -> 2% rejected by half-risk cap, 1% PASSES!
            r_dd_over_half = calc_trade(
                entry=100, stop=95, target=115, capital=8000, risk_pct=0.02, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-10T12:00",
            )
            assert r_dd_over_half["gates"]["verdict"] == "REJECT_LONG_TERM_UNDERWATER_HALF_RISK_CAP"
            r_dd_half_ok = calc_trade(
                entry=100, stop=95, target=115, capital=8000, risk_pct=0.01, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-10T12:00",
            )
            assert r_dd_half_ok["gates"]["verdict"] == "PASS"
            assert r_dd_half_ok["journal_guardrails"]["long_term_half_risk_recovery"] is True

            # Take a normal underwater -1R stop at 1% risk on Dec 11 -> MUST NOT re-lock 24h!
            log_trade(
                symbol="BTCUSDT", direction="SHORT", horizon="长线趋势", source="有宏观/预案支撑", strategy="趋势波段",
                risk_pct=0.01, planned_rr=3.0, realized_r=-1.0, disciplined=True,
                trade_date="2026-12-11T10:00", journal_dir=tmp_dd20, auto_audit=False,
            )
            r_dd_no_relock = calc_trade(
                entry=100, stop=95, target=115, capital=7920, risk_pct=0.01, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-11T16:00",
            )
            assert r_dd_no_relock["gates"]["verdict"] == "PASS"
            assert "sizing" in r_dd_no_relock

            # Catch a +20R macro trend at 1% (+20% gain brings ~0.78x equity back above 0.93x -> DD < 10%) -> full 2% restored!
            log_trade(
                symbol="BTCUSDT", direction="SHORT", horizon="长线趋势", source="有宏观/预案支撑", strategy="趋势波段",
                risk_pct=0.01, planned_rr=4.0, realized_r=20.0, disciplined=True,
                trade_date="2026-12-20T10:00", journal_dir=tmp_dd20, auto_audit=False,
            )
            r_dd_restored = calc_trade(
                entry=100, stop=95, target=115, capital=9500, risk_pct=0.02, fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-21T10:00",
            )
            assert r_dd_restored["gates"]["verdict"] == "PASS"
            assert r_dd_restored["journal_guardrails"]["long_term_half_risk_recovery"] is False

            # Above water on 长线趋势: A+ synthetic-option lottery ticket allows 3%-5% (including full 5% when single isolated), rejects >5%!
            r_lt_lotto_ok = calc_trade(
                entry=100, stop=95, target=120, capital=10000, risk_pct=0.05, tier="a_plus", fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-21T12:00",
            )
            assert r_lt_lotto_ok["gates"]["verdict"] == "PASS"
            r_lt_lotto_over = calc_trade(
                entry=100, stop=95, target=120, capital=10000, risk_pct=0.06, tier="a_plus", fee_bps=0,
                horizon="长线趋势", journal_dir=tmp_dd20, today_str="2026-12-21T12:00",
            )
            assert r_lt_lotto_over["gates"]["verdict"] == "REJECT_LONG_TERM_LOTTERY_5PCT_CAP_EXCEEDED"

        # (2) 短线4H does NOT lock at -21% DD (breathing room up to -30%), locks hard at >= -30% until review + reset to 0%!
        with tempfile.TemporaryDirectory() as tmp_dd30:
            seq30 = [
                ("2026-11-01T10:00", -1.0), ("2026-11-02T10:00", -1.0), ("2026-11-03T10:00", +0.1),
                ("2026-11-10T10:00", -1.0), ("2026-11-11T10:00", -1.0), ("2026-11-12T10:00", +0.1),
                ("2026-11-20T10:00", -1.0), ("2026-11-21T10:00", -1.0), ("2026-11-22T10:00", +0.1),
                ("2026-12-01T10:00", -1.0), ("2026-12-02T10:00", -1.0),
            ]
            for ts_d, r_v in seq30:
                log_trade(
                    symbol="BTCUSDT", direction="LONG", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
                    risk_pct=0.03, planned_rr=2.0, realized_r=r_v, disciplined=True,
                    trade_date=ts_d, journal_dir=tmp_dd30, auto_audit=False,
                )
            # At ~21% DD on 短线4H: NOT locked!
            r_s21_ok = calc_trade(
                entry=100, stop=95, target=115, capital=2400, risk_pct=0.03, fee_bps=0,
                horizon="短线4H", journal_dir=tmp_dd30, today_str="2026-12-02T18:00",
            )
            assert r_s21_ok["gates"]["verdict"] == "PASS"
            # Push past -30% DD (~13 net -1R losses at 3% compound)
            more_losses = [
                ("2026-12-03T10:00", +0.1), ("2026-12-08T10:00", -1.0), ("2026-12-09T10:00", -1.0),
                ("2026-12-10T10:00", +0.1), ("2026-12-15T10:00", -1.0), ("2026-12-16T10:00", -1.0),
                ("2026-12-17T10:00", +0.1), ("2026-12-18T10:00", -1.0),
            ]
            for ts_d, r_v in more_losses:
                log_trade(
                    symbol="BTCUSDT", direction="LONG", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
                    risk_pct=0.03, planned_rr=2.0, realized_r=r_v, disciplined=True,
                    trade_date=ts_d, journal_dir=tmp_dd30, auto_audit=False,
                )
            # Even 5 days later without reset, 短线4H stays locked for review & level step-down!
            r_s30_locked = calc_trade(
                entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, fee_bps=0,
                horizon="短线4H", journal_dir=tmp_dd30, today_str="2026-12-21T10:00",
            )
            assert r_s30_locked["gates"]["verdict"] == "LOCKED_SHORT_TERM_30PCT_REVIEW_RESET"
            assert "sizing" not in r_s30_locked
            # Execute review + step down from 3000U to 1500U & reset DD to 0%!
            rst = reset_account_epoch(
                horizon="短线4H", new_capital=1500, note="触发-30%复盘，降级至1500U重开",
                reset_date="2026-12-22T10:00", journal_dir=tmp_dd30, auto_audit=True,
            )
            assert rst["new_epoch"] == 2
            assert rst["audit"]["equity"]["current_drawdown"] == 0.0
            r_s_reset_ok = calc_trade(
                entry=100, stop=95, target=115, capital=1500, risk_pct=0.03, fee_bps=0,
                horizon="短线4H", journal_dir=tmp_dd30, today_str="2026-12-22T12:00",
            )
            assert r_s_reset_ok["gates"]["verdict"] == "PASS"
            assert r_s_reset_ok["journal_guardrails"]["current_peak_drawdown"] == 0.0
            assert r_s_reset_ok["journal_guardrails"]["epoch"] == 2

        # Test 7f: 短线4H requires 100 disciplined +EV trades for Tier-1 (30 trades stays Tier-0!)
        with tempfile.TemporaryDirectory() as tmp_s100:
            for i in range(35):
                log_trade(
                    symbol="BTCUSDT", direction="LONG", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
                    risk_pct=0.03, planned_rr=2.0, realized_r=2.0 if i % 2 == 0 else -1.0, disciplined=True,
                    trade_date="2026-11-01T10:00", journal_dir=tmp_s100, auto_audit=False,
                )
            r_s35 = calc_trade(
                entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, strategy="趋势波段",
                horizon="短线4H", reversal=True, fee_bps=0, journal_dir=tmp_s100, today_str="2026-12-10T10:00",
            )
            assert r_s35["journal_guardrails"]["tier_level"] == "TIER_0"
            assert r_s35["gates"]["verdict"] == "REJECT_TIER0_NO_REVERSAL"
            # Verify audit_all_accounts writes dual-account index + per-account files
            aa = audit_all_accounts(tmp_s100, write_md=True)
            assert (Path(tmp_s100) / AUDIT_MD_NAME).is_file()
            assert (Path(tmp_s100) / HORIZON_MD_MAP["短线4H"]).is_file()
            assert (Path(tmp_s100) / HORIZON_MD_MAP["长线趋势"]).is_file()
            assert aa["accounts"]["短线4H"]["overall"]["count"] == 35
            assert aa["accounts"]["长线趋势"]["overall"]["count"] == 0

        # On 2026-12-19 (within 24h of 2026-12-18 loss) -> A+ blocked!
        r_a24 = calc_trade(
            entry=100, stop=95, target=120, capital=10000, risk_pct=0.02, tier="a_plus", fee_bps=0,
            journal_dir=tmp, today_str="2026-12-19",
        )
        assert r_a24["gates"]["verdict"] == "REJECT_A_PLUS_24H_LOSS_LOCK"

        # Tier-0 blocks immediate reversal!
        r_t0_rev = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.01, reversal=True, fee_bps=0,
            journal_dir=tmp, today_str="2026-12-19",
        )
        assert r_t0_rev["gates"]["verdict"] == "REJECT_TIER0_NO_REVERSAL"

    # Test 8: Tier-1 unlock requires 30+ disciplined +EV AND zero recent violations (negative EV stays Tier-0)
    with tempfile.TemporaryDirectory() as tmp_neg:
        for i in range(30):
            log_trade(
                symbol="BTCUSDT", direction="LONG", source="有宏观/预案支撑", strategy="趋势波段",
                risk_pct=0.01, planned_rr=2.0, realized_r=-0.2, disciplined=True,
                trade_date="2026-10-01", journal_dir=tmp_neg, auto_audit=False,
            )
        r_neg_t0 = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.01, strategy="趋势波段",
            reversal=True, fee_bps=0, journal_dir=tmp_neg, today_str="2026-12-19",
        )
        assert r_neg_t0["journal_guardrails"]["tier_level"] == "TIER_0"
        assert r_neg_t0["gates"]["verdict"] == "REJECT_TIER0_NO_REVERSAL"

    # Test 9: Qualified Tier-1 unlocks reversal (must have logged loss) & enforces 72h A+ stop cooldown
    with tempfile.TemporaryDirectory() as tmp_t1:
        for i in range(29):
            log_trade(
                symbol="BTCUSDT", direction="LONG", source="有宏观/预案支撑", strategy="趋势波段",
                risk_pct=0.02, planned_rr=2.5, realized_r=1.5 if i % 2 == 0 else -1.0, disciplined=True,
                trade_date="2026-11-01", journal_dir=tmp_t1, auto_audit=False,
            )
        # 30th trade: A+ stop-loss on 2026-12-17
        log_trade(
            symbol="BTCUSDT", direction="LONG", source="有宏观/预案支撑", strategy="趋势波段",
            tier="a_plus", risk_pct=0.02, planned_rr=2.5, realized_r=-1.0, disciplined=True,
            trade_date="2026-12-17", journal_dir=tmp_t1, auto_audit=False,
        )
        # On 2026-12-19 (2 days after A+ loss): Tier-1 A+ 72h cooldown blocks A+!
        r_t1_72h = calc_trade(
            entry=100, stop=95, target=120, capital=10000, risk_pct=0.03, tier="a_plus", strategy="趋势波段",
            fee_bps=0, journal_dir=tmp_t1, today_str="2026-12-19",
        )
        assert r_t1_72h["journal_guardrails"]["tier_level"] == "TIER_1_ELIGIBLE"
        assert r_t1_72h["gates"]["verdict"] == "REJECT_A_PLUS_72H_COOLDOWN_LOCK"

        # On 2026-12-19 (no loss on 12-18/12-19): reversal without logged recent loss is REJECTED!
        r_t1_rev_miss = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.02, strategy="趋势波段",
            reversal=True, fee_bps=0, journal_dir=tmp_t1, today_str="2026-12-19",
        )
        assert r_t1_rev_miss["gates"]["verdict"] == "REJECT_REVERSAL_MISSING_PREV_LOSS"

        # On 2026-12-18 (within 24h of 12-17 loss): Tier-1 auto-reads 0.02 loss & allows 0.8x-1.1x reversal!
        r_t1_rev_ok = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.02, strategy="趋势波段",
            reversal=True, fee_bps=0, journal_dir=tmp_t1, today_str="2026-12-18",
        )
        assert r_t1_rev_ok["gates"]["verdict"] == "PASS"
        assert math.isclose(r_t1_rev_ok["reversal_check"]["prev_risk_pct"], 0.02, rel_tol=1e-6)

        # Hot-path omitting --strategy defaults strictly to TIER_0 (cannot borrow 趋势波段 badge on unlabeled trade)
        r_hot_strict = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.035, strategy=None,
            fee_bps=0, journal_dir=tmp_t1, today_str="2026-12-18",
        )
        assert r_hot_strict["journal_guardrails"]["tier_level"] == "TIER_0"
        assert r_hot_strict["gates"]["verdict"] == "REJECT_TIER0_RISK_CAP_EXCEEDED"

    # Test 10: Minute-timestamp rolling 24h window blocks cross-midnight tilt (23:40 -> 00:10) & uses R-based daily -3R lock
    with tempfile.TemporaryDirectory() as tmp_ts:
        log_trade(
            symbol="BTCUSDT", direction="LONG", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
            risk_pct=0.03, planned_rr=2.0, realized_r=-1.5, disciplined=True,
            trade_date="2026-12-20T23:40", journal_dir=tmp_ts, auto_audit=False,
        )
        log_trade(
            symbol="BTCUSDT", direction="SHORT", horizon="短线4H", source="纯裸K无观点", strategy="趋势波段",
            risk_pct=0.03, planned_rr=2.0, realized_r=-1.5, disciplined=True,
            trade_date="2026-12-20T23:55", journal_dir=tmp_ts, auto_audit=False,
        )
        # 15 minutes later across midnight (00:10): -3.0R in 24h rolling window MUST HARD LOCK!
        r_mid_lock = calc_trade(
            entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, fee_bps=0,
            horizon="短线4H", journal_dir=tmp_ts, today_str="2026-12-21T00:10",
        )
        assert r_mid_lock["gates"]["verdict"] == "LOCKED_DAILY_CIRCUIT_BREAKER"
        assert "sizing" not in r_mid_lock

        # 19 hours later (next evening 19:00): still inside full 24h cooldown -> STILL LOCKED!
        r_19h_lock = calc_trade(
            entry=100, stop=95, target=115, capital=2000, risk_pct=0.03, fee_bps=0,
            horizon="短线4H", journal_dir=tmp_ts, today_str="2026-12-21T19:00",
        )
        assert r_19h_lock["gates"]["verdict"] == "LOCKED_DAILY_CIRCUIT_BREAKER"

        # 24h20m later (2026-12-22T00:15): full 24h elapsed -> daily & 24h A+ locks clear!
        r_after_24h_aplus = calc_trade(
            entry=100, stop=95, target=120, capital=2000, risk_pct=0.03, tier="a_plus", fee_bps=0,
            horizon="短线4H", journal_dir=tmp_ts, today_str="2026-12-22T00:15",
        )
        assert r_after_24h_aplus["gates"]["verdict"] == "PASS"

    print(json.dumps({"self_test": "PASSED", "tests_run": 57}, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic pure futures/perp risk control & Monte Carlo stress-test engine."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_trade = sub.add_parser(
        "trade",
        help="Verify pure futures/perp sizing, net R:R>=2.0 gate, Short-Term 3-slice cap, ATR/liq safety & 0.8x-1.1x reversal check",
    )
    p_trade.add_argument("--entry", type=float, required=True)
    p_trade.add_argument("--stop", type=float, required=True)
    p_trade.add_argument("--target", type=float, required=True)
    p_trade.add_argument(
        "--horizon",
        required=True,
        choices=list(ACCOUNT_HORIZONS),
        help="Account ledger switch (REQUIRED): 短线4H | 长线趋势",
    )
    p_trade.add_argument(
        "--symbol",
        default=None,
        help="Contract symbol (e.g. BTCUSDT -> <=10x slice cap; ETHUSDT/alt -> <=5x slice cap in 短线4H)",
    )
    p_trade.add_argument(
        "--max-slice-lev",
        type=float,
        default=None,
        help="Optional explicit override for Short-Term 1/3 isolated-slice max leverage",
    )
    p_trade.add_argument(
        "--prob",
        type=float,
        default=None,
        help="Optional empirical path win rate in [0,1] (ONLY from graduated logged same-strategy trades via audit; NEVER pass superforecasting terminal event prob)",
    )
    p_trade.add_argument("--capital", type=float, default=None, help="Futures account capital")
    p_trade.add_argument("--risk-pct", type=float, default=0.01, help="Max loss per trade (default 0.01 = 1%%)")
    p_trade.add_argument("--fee-bps", type=float, default=20.0, help="Round-trip fee+slippage bps (default 20)")
    p_trade.add_argument("--days", type=int, default=0, help="Expected holding days for funding cost")
    p_trade.add_argument(
        "--funding-bps-day",
        type=float,
        default=0.0,
        help="Daily funding cost in bps of notional (positive=pay, negative=receive)",
    )
    p_trade.add_argument("--atr", type=float, default=None, help="ATR in price units (anti-noise & 3xATR leverage check)")
    p_trade.add_argument("--liq", type=float, default=None, help="Estimated liquidation price (must lie strictly beyond stop)")
    p_trade.add_argument(
        "--prev-risk-pct",
        type=float,
        default=None,
        help="Previous stopped-out trade risk_pct (enforces 0.8x-1.1x reversal band)",
    )
    p_trade.add_argument(
        "--reversal",
        action="store_true",
        help="Reversal trade after stop-out: auto-reads last loss risk_pct from account CSV to enforce 0.8x-1.1x",
    )
    p_trade.add_argument(
        "--journal-dir",
        default=DEFAULT_JOURNAL_DIR,
        help="Futures journal dir for automatic daily/weekly circuit-breaker & drawdown lock check",
    )
    p_trade.add_argument(
        "--no-journal-check",
        action="store_true",
        help="Skip reading account CSV guardrails (dry-run / isolated calculation only)",
    )
    p_trade.add_argument("--today", default=None, help="Override date YYYY-MM-DD for guardrail check")
    p_trade.add_argument(
        "--cluster-open-risk-pct",
        type=float,
        default=0.0,
        help="Existing open same-direction risk fraction on correlated contracts (hard-rejects >4%%)",
    )
    p_trade.add_argument("--min-rr", type=float, default=2.0, help="Hard minimum effective R:R floor (default 2.0)")
    p_trade.add_argument("--tier", choices=["normal", "a_plus"], default="normal", help="Risk tier (a_plus enforces R:R>=2.5)")
    p_trade.add_argument("--strategy", choices=list(VALID_STRATEGIES), default=None, help="Strategy tag for attribution")
    p_trade.add_argument("--reason", default=None, help="1-sentence pre-trade pause reason (structure + not emotional gambling)")

    p_sim = sub.add_parser("sim", help="Monte Carlo drawdown, losing-streak & ruin stress test for risk_pct")
    p_sim.add_argument("--prob", type=float, required=True, help="Expected win rate in (0,1)")
    p_sim.add_argument("--rr", type=float, required=True, help="Net reward-to-risk ratio on wins (e.g. 2.0)")
    p_sim.add_argument("--risk-pct", type=float, required=True, help="Risk fraction per trade in (0, 0.50]")
    p_sim.add_argument("--trades", type=int, default=100, help="Trades per simulated path (default 100)")
    p_sim.add_argument("--runs", type=int, default=5000, help="Parallel universes to simulate (default 5000)")
    p_sim.add_argument("--sizing", choices=["compound", "fixed"], default="compound", help="Position sizing mode")
    p_sim.add_argument("--ruin-dd", type=float, default=0.50, help="Severe drawdown threshold (default 0.50 = 50%%)")
    p_sim.add_argument("--seed", type=int, default=42, help="RNG seed for reproducibility (-1 for random)")

    p_log = sub.add_parser("log", help="Log 1 closed futures trade to isolated account CSV & auto-rebuild _实盘归因总览.md")
    p_log.add_argument("--symbol", required=True, help="Contract symbol (e.g. BTCUSDT)")
    p_log.add_argument("--direction", required=True, choices=["LONG", "SHORT", "long", "short"])
    p_log.add_argument(
        "--horizon",
        required=True,
        choices=list(ACCOUNT_HORIZONS),
        help="Account ledger switch (REQUIRED): 短线4H | 长线趋势",
    )
    p_log.add_argument(
        "--source",
        choices=list(VALID_LOG_SOURCES),
        default="未标注",
        help="Trade source tag: 有宏观/预案支撑 | 纯裸K无观点 (default 未标注)",
    )
    p_log.add_argument("--strategy", required=True, choices=list(VALID_STRATEGIES))
    p_log.add_argument("--tier", choices=list(VALID_LOG_TIERS), default="normal")
    p_log.add_argument("--risk-pct", type=float, required=True, help="Planned risk fraction (e.g. 0.03)")
    p_log.add_argument("--planned-rr", type=float, required=True, help="Planned effective R:R (e.g. 2.0)")
    p_log.add_argument("--realized-r", type=float, required=True, help="Actual realized PnL in R (e.g. -1.0, +1.85)")
    p_log.add_argument(
        "--disciplined",
        choices=["true", "false"],
        default="true",
        help="Whether the trade strictly followed all rules (true/false)",
    )
    p_log.add_argument("--leak", choices=list(VALID_LEAK_TAGS), default="无", help="Execution leakage tag")
    p_log.add_argument("--market-state", choices=list(VALID_MARKET_STATES), default="未标注", help="Market regime state")
    p_log.add_argument("--my-state", choices=list(VALID_MY_STATES), default="未标注", help="Self emotional/energy state")
    p_log.add_argument("--note", default="", help="Short 1-line execution / root-cause note")
    p_log.add_argument(
        "--date",
        default=None,
        help="Close timestamp YYYY-MM-DDTHH:MM (default current local minute; include time to keep rolling 24h locks accurate)",
    )
    p_log.add_argument("--dir", default=DEFAULT_JOURNAL_DIR, help="Futures journal directory")
    p_log.add_argument("--no-audit", action="store_true", help="Skip auto-rebuilding overview markdowns")

    p_reset = sub.add_parser(
        "reset",
        help="Reset Short-Term current-epoch -30%% drawdown & 100-trade counter to 0 after review & level step-down",
    )
    p_reset.add_argument("--horizon", choices=["短线4H"], default="短线4H", help="Only 短线4H uses level step-down reset")
    p_reset.add_argument("--new-capital", type=float, default=None, help="New stepped-down short-term account level (e.g. 1500)")
    p_reset.add_argument("--note", required=True, help="Review & level step-down note (e.g. '触发-30%%复盘，从3000U降级至1500U重开')")
    p_reset.add_argument("--date", default=None, help="Optional reset timestamp YYYY-MM-DDTHH:MM")
    p_reset.add_argument("--dir", default=DEFAULT_JOURNAL_DIR, help="Futures journal directory")
    p_reset.add_argument("--no-audit", action="store_true", help="Skip auto-rebuilding overview markdowns")

    p_aud = sub.add_parser("audit", help="Audit futures journal (both isolated accounts by default, or filter by --horizon)")
    p_aud.add_argument("--dir", default=DEFAULT_JOURNAL_DIR, help="Futures journal directory")
    p_aud.add_argument(
        "--horizon",
        choices=["all", "短线4H", "长线趋势", "legacy"],
        default="all",
        help="Account ledger to audit: all (both isolated accounts + index, default), 短线4H, 长线趋势, or legacy",
    )
    p_aud.add_argument("--no-write", action="store_true", help="Print JSON only without rewriting overview markdowns")

    sub.add_parser("test", help="Run built-in deterministic self-tests")

    args = parser.parse_args()
    try:
        if args.cmd == "test":
            run_self_tests()
            return 0
        if args.cmd == "trade":
            out = calc_trade(
                entry=args.entry,
                stop=args.stop,
                target=args.target,
                prob=args.prob,
                capital=args.capital,
                risk_pct=args.risk_pct,
                fee_bps=args.fee_bps,
                days=args.days,
                funding_bps_day=args.funding_bps_day,
                atr=args.atr,
                liq=args.liq,
                cluster_open_risk_pct=args.cluster_open_risk_pct,
                min_rr=args.min_rr,
                tier=args.tier,
                strategy=args.strategy,
                prev_risk_pct=args.prev_risk_pct,
                reversal=args.reversal,
                journal_dir=None if args.no_journal_check else args.journal_dir,
                today_str=args.today,
                reason=args.reason,
                horizon=args.horizon,
                symbol=args.symbol,
                max_slice_lev=args.max_slice_lev,
            )
        elif args.cmd == "sim":
            out = calc_sim(
                prob=args.prob,
                rr=args.rr,
                risk_pct=args.risk_pct,
                trades=args.trades,
                runs=args.runs,
                sizing=args.sizing,
                ruin_dd=args.ruin_dd,
                seed=args.seed,
            )
        elif args.cmd == "log":
            out = log_trade(
                symbol=args.symbol,
                direction=args.direction,
                horizon=args.horizon,
                source=args.source,
                strategy=args.strategy,
                risk_pct=args.risk_pct,
                planned_rr=args.planned_rr,
                realized_r=args.realized_r,
                disciplined=(args.disciplined == "true"),
                leak_tag=args.leak,
                market_state=args.market_state,
                my_state=args.my_state,
                tier=args.tier,
                note=args.note,
                trade_date=args.date,
                journal_dir=args.dir,
                auto_audit=not args.no_audit,
            )
        elif args.cmd == "reset":
            out = reset_account_epoch(
                horizon=args.horizon,
                note=args.note,
                new_capital=args.new_capital,
                reset_date=args.date,
                journal_dir=args.dir,
                auto_audit=not args.no_audit,
            )
        elif args.cmd == "audit":
            if args.horizon == "all":
                out = audit_all_accounts(journal_dir=args.dir, write_md=not args.no_write)
            elif args.horizon == "legacy":
                out = audit_journal(journal_dir=args.dir, write_md=not args.no_write, horizon=None)
            else:
                out = audit_journal(journal_dir=args.dir, write_md=not args.no_write, horizon=args.horizon)
        else:
            parser.print_help()
            return 2
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        msg = str(exc) or type(exc).__name__
        print(json.dumps({"error": msg}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
