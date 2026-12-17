#!/usr/bin/env python3
"""Deterministic pure futures/perp risk control & Monte Carlo stress-test engine.

Zero external dependencies (Python 3 stdlib only). Zero spot or prediction-market assumptions.
Commands:
  trade  - Structure stop, net R:R>=2.0 gate, ATR/liquidation safety, 0.8x-1.1x reversal check & 1.5R/2R trail prices
  sim    - Monte Carlo drawdown, losing-streak & ruin stress test for risk_pct sizing
  log    - Append 1 closed futures trade to local Obsidian CSV journal & auto-rebuild _实盘归因总览.md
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

VALID_STRATEGIES = ("趋势波段", "震荡反转", "事件驱动")
VALID_DIRECTIONS = ("LONG", "SHORT")
VALID_LOG_TIERS = ("normal", "a_plus", "reversal")
VALID_LEAK_TAGS = ("无", "滑点穿损", "手动移损", "手痒早平", "上头连开", "假破扫损", "其他")
CSV_COLUMNS = (
    "date",
    "symbol",
    "direction",
    "strategy",
    "tier",
    "risk_pct",
    "planned_rr",
    "realized_r",
    "disciplined",
    "leak_tag",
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


def _check_journal_guardrails(
    journal_dir: str,
    today: dt.date,
    tier_norm: str,
    risk_pct: float,
    strategy: str | None,
    reversal: bool,
    prev_risk_pct: float | None,
) -> dict[str, Any]:
    """Read 实盘流水.csv to deterministically enforce daily/weekly circuit breakers, 24h A+ lock & reversal bounds."""
    csv_path = Path(journal_dir) / JOURNAL_CSV_NAME
    if not csv_path.is_file():
        return {
            "journal_checked": False,
            "today": today.isoformat(),
            "today_losses": 0,
            "today_pnl_pct": 0.0,
            "week_pnl_pct": 0.0,
            "had_loss_24h": False,
            "tier_level": "TIER_0",
            "strategy_disciplined_count": 0,
            "resolved_prev_risk_pct": prev_risk_pct,
            "hard_lock": None,
            "warnings": [],
        }

    rows = _load_journal_rows(journal_dir)
    yesterday = today - dt.timedelta(days=1)
    cur_iso_week = today.isocalendar()[:2]

    today_losses = 0
    today_pnl_pct = 0.0
    week_pnl_pct = 0.0
    had_loss_24h = False
    had_reversal_loss_today = False
    last_loss_risk_pct: float | None = None
    disc_counts: dict[str, int] = {}

    for r in rows:
        try:
            rd = dt.date.fromisoformat(r["date"])
        except Exception:
            continue
        pnl_pct = r["risk_pct"] * r["realized_r"]
        is_loss = r["realized_r"] < 0
        if r["disciplined"]:
            disc_counts[r["strategy"]] = disc_counts.get(r["strategy"], 0) + 1
        if rd == today:
            today_pnl_pct += pnl_pct
            if is_loss:
                today_losses += 1
                last_loss_risk_pct = r["risk_pct"]
                if r["tier"] == "reversal":
                    had_reversal_loss_today = True
        if rd in (today, yesterday) and is_loss:
            had_loss_24h = True
            last_loss_risk_pct = r["risk_pct"]
        if rd.isocalendar()[:2] == cur_iso_week:
            week_pnl_pct += pnl_pct

    strat_disc_n = disc_counts.get(strategy, 0) if strategy else max(disc_counts.values(), default=0)
    tier_level = "TIER_1_ELIGIBLE" if strat_disc_n >= 30 else "TIER_0"

    resolved_prev = prev_risk_pct
    if reversal and resolved_prev is None and last_loss_risk_pct is not None:
        resolved_prev = last_loss_risk_pct

    hard_lock: str | None = None
    g_warnings: list[str] = []

    if today_losses >= 2 or today_pnl_pct <= -0.03 + 1e-9 or had_reversal_loss_today:
        hard_lock = "LOCKED_DAILY_CIRCUIT_BREAKER"
        g_warnings.append(
            f"HARD LOCK: today has {today_losses} loss(es) and {today_pnl_pct:+.2%} PnL (daily limit: 2 losses or -3%); STOP TRADING TODAY"
        )
    elif week_pnl_pct <= -0.06 + 1e-9:
        hard_lock = "LOCKED_WEEKLY_CIRCUIT_BREAKER"
        g_warnings.append(
            f"HARD LOCK: this week PnL is {week_pnl_pct:+.2%} (<= -6% weekly limit); PAUSE LIVE TRADING THIS WEEK"
        )
    elif tier_norm == "a_plus" and had_loss_24h:
        hard_lock = "REJECT_A_PLUS_24H_LOSS_LOCK"
        g_warnings.append(
            "A+ tier BLOCKED: loss recorded within past 24h; downgrade to normal tier (1%)"
        )
    elif tier_level == "TIER_0" and tier_norm == "a_plus" and risk_pct > 0.03 + 1e-9:
        hard_lock = "REJECT_TIER0_RISK_CAP_EXCEEDED"
        g_warnings.append(
            f"Tier-0 (<30 disciplined trades) hard-caps A+ risk_pct at 3.00% (got {risk_pct:.2%})"
        )
    elif tier_level == "TIER_0" and tier_norm == "normal" and risk_pct > 0.02 + 1e-9:
        hard_lock = "REJECT_TIER0_RISK_CAP_EXCEEDED"
        g_warnings.append(
            f"Tier-0 (<30 disciplined trades) hard-caps normal risk_pct at 2.00% (recommended 1.00%, got {risk_pct:.2%})"
        )

    if reversal and resolved_prev is None:
        g_warnings.append(
            "reversal flag set but no recent stopped-out trade found in journal; pass --prev-risk-pct explicitly if needed"
        )

    return {
        "journal_checked": True,
        "today": today.isoformat(),
        "today_losses": today_losses,
        "today_pnl_pct": _round(today_pnl_pct, 4),
        "week_pnl_pct": _round(week_pnl_pct, 4),
        "had_loss_24h": had_loss_24h,
        "tier_level": tier_level,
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
    tp1: float | None = None,
    partial_pct: float = 0.50,
    journal_dir: str | None = DEFAULT_JOURNAL_DIR,
    today_str: str | None = None,
) -> dict[str, Any]:
    """Verify a pure futures/perp trade via objective geometry, ATR, liquidation & reversal bounds."""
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
    if tp1 is not None and tp1 <= 0:
        raise ValueError("tp1 (first structure target) must be positive")
    if not (0.0 < partial_pct <= 1.0):
        raise ValueError("partial_pct must be in (0, 1.0] (e.g. 0.5 for 50%)")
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
    fee_dist = entry * (fee_bps / 10000.0)
    funding_dist = entry * (funding_bps_day * days / 10000.0)
    total_cost_dist = fee_dist + funding_dist

    raw_rr = target_dist / stop_dist
    effective_stop = stop_dist + total_cost_dist
    effective_target = target_dist - total_cost_dist
    if effective_stop <= 0:
        raise ValueError("Effective stop distance must remain positive")
    if effective_target <= 0:
        raise ValueError("Target distance does not even cover estimated fees/funding/slippage")

    effective_rr = effective_target / effective_stop
    raw_breakeven = stop_dist / (target_dist + stop_dist)
    eff_breakeven = effective_stop / (effective_target + effective_stop)

    required_rr = max(min_rr, 2.5) if tier_norm == "a_plus" else min_rr
    gate_rr_pass = effective_rr >= required_rr
    total_cluster_risk_pct = cluster_open_risk_pct + risk_pct

    warnings: list[str] = []

    # Deterministic journal state-machine check (daily/weekly circuit breakers, 24h A+ lock, auto-reversal)
    journal_state: dict[str, Any] | None = None
    hard_lock: str | None = None
    effective_prev_risk_pct = prev_risk_pct
    if journal_dir is not None:
        today_d = dt.date.fromisoformat(today_str.strip()) if today_str else dt.date.today()
        journal_state = _check_journal_guardrails(
            journal_dir=journal_dir,
            today=today_d,
            tier_norm=tier_norm,
            risk_pct=risk_pct,
            strategy=strategy,
            reversal=reversal,
            prev_risk_pct=prev_risk_pct,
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
            "double_stop_rule": "若本笔反手单再次止损，立刻触发当日连亏 2 笔硬熔断并离屏停手",
        }

    # Tier & correlated exposure guardrails
    if tier_norm == "normal" and risk_pct > 0.02 + 1e-9:
        warnings.append(
            f"normal tier risk_pct ({risk_pct:.2%}) exceeds 2% ceiling (default 1% in Tier-0)"
        )
    elif tier_norm == "a_plus" and risk_pct > 0.03 + 1e-9:
        warnings.append(
            f"a_plus risk_pct ({risk_pct:.2%}) exceeds Tier-0 3% daily circuit-breaker cap (Tier-1 hard cap 4%)"
        )
    if total_cluster_risk_pct > 0.04 + 1e-9:
        warnings.append(
            f"correlated same-direction exposure reaches {total_cluster_risk_pct:.2%} (>4% cap)"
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

    # Partial TP & breakeven trail levels (supports user-defined structure --tp1 & --partial-pct)
    ref_1_5r = entry + sgn * (1.5 * effective_stop + total_cost_dist)
    ref_2_0r = entry + sgn * (2.0 * effective_stop + total_cost_dist)
    be_trail_stop = entry + sgn * total_cost_dist

    exit_plan: dict[str, Any] = {
        "partial_close_pct": _round(partial_pct, 4),
        "breakeven_trail_stop_after_partial": _round(be_trail_stop, 4),
    }
    if tp1 is not None:
        if (direction == "LONG" and tp1 <= entry) or (direction == "SHORT" and tp1 >= entry):
            raise ValueError(f"tp1 ({tp1}) must lie on the profit side of entry ({entry}) for {direction}")
        tp1_dist = abs(tp1 - entry)
        tp1_net_dist = tp1_dist - total_cost_dist
        tp1_net_r = tp1_net_dist / effective_stop
        locked_r = tp1_net_r * partial_pct
        if tp1_net_dist <= 0:
            warnings.append("tp1 distance does not even cover round-trip fees/funding")
        if tp1_dist > target_dist:
            warnings.append(f"tp1 ({tp1}) is further than final target ({target}); verify price order")
        exit_plan.update(
            {
                "structure_tp1_price": _round(tp1, 4),
                "tp1_net_r": _round(tp1_net_r, 3),
                "locked_r_at_tp1": _round(locked_r, 3),
            }
        )
    else:
        exit_plan.update(
            {
                "reference_tp_at_1_5r": _round(ref_1_5r, 4),
                "reference_tp_at_2_0r": _round(ref_2_0r, 4),
            }
        )

    # Optional empirical / superforecasting prob check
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

    result: dict[str, Any] = {
        "mode": "trade",
        "direction": direction,
        "tier": tier_norm,
        "strategy": strategy,
        "inputs": {
            "entry": entry,
            "stop": stop,
            "target": target,
            "prob": prob,
            "fee_bps": fee_bps,
            "days": days,
            "funding_bps_day": funding_bps_day,
            "atr": atr,
            "liq": liq,
            "prev_risk_pct": prev_risk_pct,
            "tp1": tp1,
            "partial_pct": partial_pct,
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
            "effective_rr_after_costs": _round(effective_rr, 3),
            "raw_breakeven_win_rate": _round(raw_breakeven, 4),
            "effective_breakeven_win_rate": _round(eff_breakeven, 4),
        },
        "exit_plan": exit_plan,
        "reverse_breakeven_check": reverse_prompt,
        "gates": {
            "gate_rr_pass": gate_rr_pass,
            "liq_beyond_stop_pass": liq_beyond_stop_pass,
            "reversal_within_bounds": reversal_bounds_pass,
            "verdict": verdict,
        },
        "warnings": warnings,
    }
    if journal_state is not None:
        result["journal_guardrails"] = {
            "journal_checked": journal_state["journal_checked"],
            "today": journal_state["today"],
            "today_losses": journal_state["today_losses"],
            "today_pnl_pct": journal_state["today_pnl_pct"],
            "week_pnl_pct": journal_state["week_pnl_pct"],
            "had_loss_24h": journal_state["had_loss_24h"],
            "tier_level": journal_state["tier_level"],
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
        max_loss = capital * risk_pct
        units = max_loss / effective_stop
        notional = units * entry
        implied_lev = notional / capital
        sizing: dict[str, Any] = {
            "combat_pool_capital": capital,
            "risk_pct": risk_pct,
            "max_loss_amount": _round(max_loss, 2),
            "position_units": _round(units, 6),
            "position_notional": _round(notional, 2),
            "implied_notional_leverage": _round(implied_lev, 3),
            "partial_close_units": _round(units * partial_pct, 6),
            "runner_units": _round(units * (1.0 - partial_pct), 6),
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


def _ensure_journal_csv(journal_dir: str) -> Path:
    base = Path(journal_dir)
    base.mkdir(parents=True, exist_ok=True)
    csv_path = base / JOURNAL_CSV_NAME
    if not csv_path.exists():
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(CSV_COLUMNS)
    return csv_path


def _load_journal_rows(journal_dir: str) -> list[dict[str, Any]]:
    csv_path = _ensure_journal_csv(journal_dir)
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
                    "strategy": raw["strategy"].strip(),
                    "tier": raw["tier"].strip().lower(),
                    "risk_pct": float(raw["risk_pct"]),
                    "planned_rr": float(raw["planned_rr"]),
                    "realized_r": float(raw["realized_r"]),
                    "disciplined": raw["disciplined"].strip().lower() == "true",
                    "leak_tag": (raw.get("leak_tag") or "无").strip(),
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
) -> dict[str, Any]:
    """Compute realized R, equity/max-DD, Wilson 95% CI, strategy/leak attribution & rebuild _实盘归因总览.md."""
    rows = _load_journal_rows(journal_dir)
    n = len(rows)

    # Equity & underwater drawdown curve (compounded using risk_pct * realized_r)
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in rows:
        pnl_frac = r["risk_pct"] * r["realized_r"]
        eq = max(0.0, eq * (1.0 + pnl_frac))
        if eq > peak:
            peak = eq
        dd = (1.0 - eq / peak) if peak > 0 else 1.0
        if dd > max_dd:
            max_dd = dd
    cur_dd = (1.0 - eq / peak) if peak > 0 else 1.0

    overall = _summarize_trade_group(rows)
    disc_rows = [r for r in rows if r["disciplined"]]
    tilt_rows = [r for r in rows if not r["disciplined"]]
    disc_summary = _summarize_trade_group(disc_rows)
    tilt_summary = _summarize_trade_group(tilt_rows)

    by_strategy = {
        s: _summarize_trade_group([r for r in rows if r["strategy"] == s]) for s in VALID_STRATEGIES
    }
    by_strategy_disc = {
        s: _summarize_trade_group([r for r in disc_rows if r["strategy"] == s]) for s in VALID_STRATEGIES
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

    # Tier-0 -> Tier-1 graduation tracker & Regime wear check
    best_strat_disc_n = max((by_strategy_disc[s].get("count", 0) for s in VALID_STRATEGIES), default=0)
    best_strat_candidates = [
        s
        for s in VALID_STRATEGIES
        if by_strategy_disc[s].get("count", 0) >= 30 and by_strategy_disc[s].get("expectancy_r", 0) > 0
    ]
    recent_10 = rows[-10:] if rows else []
    recent_10_clean = len(recent_10) >= 10 and all(r["disciplined"] for r in recent_10)
    tier1_ready = bool(best_strat_candidates) and recent_10_clean

    warnings: list[str] = []
    if n < 30:
        warnings.append(
            f"only {n} logged futures trades (<30); win-rate 95% CI is wide — stay in Tier-0 (1% normal risk)"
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

    today_str = dt.date.today().isoformat()
    md_path = Path(journal_dir) / AUDIT_MD_NAME
    if write_md:
        md_lines: list[str] = [
            "# 期货实盘与执行归因总览",
            "",
            f"> [!note] 自动生成归因总览（最后同步：`{today_str}`）",
            f"> 数据源：`{JOURNAL_CSV_NAME}`（严禁手改本表，使用 `risk.py log` / `risk.py audit` 自动更新）",
            f"> - **总笔数**：{n}（守纪 `{len(disc_rows)}` ｜ 违纪上头 `{len(tilt_rows)}`）｜ **复利净值**：`{eq:.4f}x` ｜ **当前回撤**：`{cur_dd:.2%}` ｜ **历史最大回撤**：`{max_dd:.2%}`",
            f"> - **阶梯 0 → 阶梯 1 进度**：单策略最高守纪样本 `{best_strat_disc_n}/30` ｜ 最近 10 笔零违纪：`{'是' if recent_10_clean else '否'}` ｜ 升级资格：`{'已解锁' if tier1_ready else '未解锁（继续守 1% 常规档）'}`",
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
                "## 2. 执行漏水归因（滑点 / 早平 / 移损 / 上头损耗）",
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
                "## 3. 最近成交明细（最新 20 笔）",
                "",
                "| 日期 | 标的 | 方向 | 策略标签 | 档位 | 风险敞口 | 计划 R:R | 实际实现 R | 守纪 | 漏水标签 | 备注 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        if rows:
            for r in reversed(rows[-20:]):
                safe_note = r["note"].replace("|", "/").replace("\n", " ")
                md_lines.append(
                    f"| {r['date']} | {r['symbol']} | {r['direction']} | {r['strategy']} | {r['tier']} | "
                    f"{r['risk_pct']:.2%} | {r['planned_rr']:.2f}:1 | {r['realized_r']:+.2f}R | "
                    f"{'是' if r['disciplined'] else '否'} | {r['leak_tag']} | {safe_note} |"
                )
        else:
            md_lines.append("| 暂无实盘记录 | - | - | - | - | - | - | - | - | - | - |")

        md_lines.append("")
        md_path.write_text("\n".join(md_lines), encoding="utf-8")

    return {
        "mode": "audit",
        "journal_dir": str(Path(journal_dir)),
        "csv_path": str(Path(journal_dir) / JOURNAL_CSV_NAME),
        "overview_path": str(md_path),
        "overview_written": write_md,
        "equity": {
            "compounded_multiple": _round(eq, 4),
            "current_drawdown": _round(cur_dd, 4),
            "max_drawdown": _round(max_dd, 4),
        },
        "overall": overall,
        "discipline_split": {
            "disciplined": disc_summary,
            "undisciplined": tilt_summary,
        },
        "by_strategy": by_strategy,
        "by_tier": by_tier,
        "by_leak_tag": by_leak,
        "tier1_graduation": {
            "best_single_strategy_disciplined_count": best_strat_disc_n,
            "target_count": 30,
            "qualifying_strategies": best_strat_candidates,
            "recent_10_zero_violations": recent_10_clean,
            "ready_for_tier1": tier1_ready,
        },
        "warnings": warnings,
    }


def log_trade(
    symbol: str,
    direction: str,
    strategy: str,
    risk_pct: float,
    planned_rr: float,
    realized_r: float,
    disciplined: bool = True,
    leak_tag: str = "无",
    tier: str = "normal",
    note: str = "",
    trade_date: str | None = None,
    journal_dir: str = DEFAULT_JOURNAL_DIR,
    auto_audit: bool = True,
) -> dict[str, Any]:
    """Atomically append 1 closed futures trade to 实盘流水.csv and auto-rebuild _实盘归因总览.md."""
    sym = symbol.strip().upper()
    if not sym:
        raise ValueError("symbol must be non-empty (e.g. BTCUSDT)")
    dir_norm = direction.strip().upper()
    if dir_norm not in VALID_DIRECTIONS:
        raise ValueError(f"direction must be one of {VALID_DIRECTIONS}")
    if strategy not in VALID_STRATEGIES:
        raise ValueError(f"strategy must be one of {VALID_STRATEGIES}")
    tier_norm = tier.strip().lower()
    if tier_norm not in VALID_LOG_TIERS:
        raise ValueError(f"tier must be one of {VALID_LOG_TIERS}")
    if leak_tag not in VALID_LEAK_TAGS:
        raise ValueError(f"leak_tag must be one of {VALID_LEAK_TAGS}")
    if not (0.0 < risk_pct <= 0.25):
        raise ValueError("risk_pct must be in (0, 0.25]")
    if planned_rr <= 0:
        raise ValueError("planned_rr must be positive")
    d_str = dt.date.fromisoformat(trade_date.strip()).isoformat() if trade_date else dt.date.today().isoformat()
    clean_note = note.replace("\r\n", " ").replace("\n", " ").strip()

    csv_path = _ensure_journal_csv(journal_dir)
    row_dict = {
        "date": d_str,
        "symbol": sym,
        "direction": dir_norm,
        "strategy": strategy,
        "tier": tier_norm,
        "risk_pct": f"{risk_pct:.4f}",
        "planned_rr": f"{planned_rr:.3f}",
        "realized_r": f"{realized_r:.3f}",
        "disciplined": "true" if disciplined else "false",
        "leak_tag": leak_tag,
        "note": clean_note,
    }

    with csv_path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writerow(row_dict)

    out: dict[str, Any] = {
        "mode": "log",
        "csv_path": str(csv_path),
        "logged_row": row_dict,
    }
    if auto_audit:
        out["audit"] = audit_journal(journal_dir=journal_dir, write_md=True)
    return out


def run_self_tests() -> None:
    """Deterministic unit tests for pure futures geometry, reversal bounds, ATR/liq & Monte Carlo."""
    # Test 1: Pure geometry SHORT without --prob + custom structure --tp1 & --partial-pct
    r1 = calc_trade(
        entry=81, stop=84, target=60, capital=10000, risk_pct=0.01, fee_bps=0, atr=3.0, liq=90, strategy="趋势波段",
        tp1=75, partial_pct=0.40, journal_dir=None,
    )
    assert r1["direction"] == "SHORT"
    assert r1["gates"]["verdict"] == "PASS"
    assert r1["liquidation_check"]["liq_beyond_stop_pass"] is True
    assert r1["atr_check"]["anti_noise_pass"] is True
    assert math.isclose(r1["exit_plan"]["structure_tp1_price"], 75.0, rel_tol=1e-6)
    assert math.isclose(r1["exit_plan"]["tp1_net_r"], 2.0, rel_tol=1e-6)
    assert math.isclose(r1["exit_plan"]["locked_r_at_tp1"], 0.8, rel_tol=1e-6)
    assert math.isclose(r1["sizing"]["partial_close_units"], r1["sizing"]["position_units"] * 0.40, abs_tol=1e-5)

    # Test 2: Reversal bounds (0.8x-1.1x passes; >1.1x revenge martingale rejected)
    r_rev_ok = calc_trade(entry=100, stop=95, target=115, risk_pct=0.011, prev_risk_pct=0.01, fee_bps=0, journal_dir=None)
    assert r_rev_ok["gates"]["verdict"] == "PASS"
    assert r_rev_ok["reversal_check"]["within_0_8x_to_1_1x"] is True
    r_rev_bad = calc_trade(entry=100, stop=95, target=115, risk_pct=0.015, prev_risk_pct=0.01, fee_bps=0, journal_dir=None)
    assert r_rev_bad["gates"]["verdict"] == "REJECT_REVERSAL_OVERBET_ABOVE_1_1X"

    # Test 3: Liquidation inside stop & low R:R / A+ floor
    r_liq = calc_trade(entry=100, stop=95, target=115, liq=96, fee_bps=0, journal_dir=None)
    assert r_liq["gates"]["verdict"] == "REJECT_LIQUIDATION_INSIDE_STOP"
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

    # Test 6: Realized futures trade journal log + attribution audit + Wilson 95% CI
    with tempfile.TemporaryDirectory() as tmp:
        log_trade(
            symbol="BTCUSDT",
            direction="LONG",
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
        assert math.isclose(au["discipline_split"]["disciplined"]["total_r"], 1.1, abs_tol=1e-3)
        assert math.isclose(au["discipline_split"]["undisciplined"]["total_r"], -1.0, abs_tol=1e-3)
        assert au["by_leak_tag"]["上头连开"]["count"] == 1
        assert au["overall"]["win_rate_ci_95"] is not None
        assert (Path(tmp) / AUDIT_MD_NAME).is_file()

        # Test 7: Deterministic CSV state-machine guardrails inside calc_trade
        # On 2026-12-18 there are already 2 losses -> HARD LOCKED & sizing suppressed!
        r_lock = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.01, fee_bps=0,
            journal_dir=tmp, today_str="2026-12-18",
        )
        assert r_lock["gates"]["verdict"] == "LOCKED_DAILY_CIRCUIT_BREAKER"
        assert "sizing" not in r_lock

        # On 2026-12-19 (within 24h of 2026-12-18 loss) -> A+ blocked!
        r_a24 = calc_trade(
            entry=100, stop=95, target=120, capital=10000, risk_pct=0.02, tier="a_plus", fee_bps=0,
            journal_dir=tmp, today_str="2026-12-19",
        )
        assert r_a24["gates"]["verdict"] == "REJECT_A_PLUS_24H_LOSS_LOCK"

        # Auto-reversal reads previous stopped-out risk (0.02 on 12-18) when --reversal is set on 12-19
        r_arev = calc_trade(
            entry=100, stop=95, target=115, capital=10000, risk_pct=0.02, reversal=True, fee_bps=0,
            journal_dir=tmp, today_str="2026-12-19",
        )
        assert r_arev["gates"]["verdict"] == "PASS"
        assert math.isclose(r_arev["reversal_check"]["prev_risk_pct"], 0.02, rel_tol=1e-6)

    print(json.dumps({"self_test": "PASSED", "tests_run": 19}, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic pure futures/perp risk control & Monte Carlo stress-test engine."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_trade = sub.add_parser(
        "trade",
        help="Verify pure futures/perp sizing, net R:R>=2.0 gate, ATR/liquidation safety & 0.8x-1.1x reversal check",
    )
    p_trade.add_argument("--entry", type=float, required=True)
    p_trade.add_argument("--stop", type=float, required=True)
    p_trade.add_argument("--target", type=float, required=True)
    p_trade.add_argument(
        "--prob",
        type=float,
        default=None,
        help="Optional empirical/superforecasting probability in [0,1]",
    )
    p_trade.add_argument("--capital", type=float, default=None, help="Futures combat-pool capital")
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
        help="Reversal trade after stop-out: auto-reads last loss risk_pct from 实盘流水.csv to enforce 0.8x-1.1x",
    )
    p_trade.add_argument(
        "--tp1",
        type=float,
        default=None,
        help="User-defined structure first target price (replaces mechanical 1.5R/2.0R)",
    )
    p_trade.add_argument(
        "--partial-pct",
        type=float,
        default=0.50,
        help="Fraction of position closed at tp1 (default 0.50 = 50%%; configurable)",
    )
    p_trade.add_argument(
        "--journal-dir",
        default=DEFAULT_JOURNAL_DIR,
        help="Futures journal dir for automatic daily/weekly circuit-breaker & 24h A+ lock check",
    )
    p_trade.add_argument(
        "--no-journal-check",
        action="store_true",
        help="Skip reading 实盘流水.csv guardrails (dry-run / isolated calculation only)",
    )
    p_trade.add_argument("--today", default=None, help="Override date YYYY-MM-DD for guardrail check")
    p_trade.add_argument(
        "--cluster-open-risk-pct",
        type=float,
        default=0.0,
        help="Existing open same-direction risk fraction on correlated contracts (warns >4%%)",
    )
    p_trade.add_argument("--min-rr", type=float, default=2.0, help="Hard minimum effective R:R floor (default 2.0)")
    p_trade.add_argument("--tier", choices=["normal", "a_plus"], default="normal", help="Risk tier (a_plus enforces R:R>=2.5)")
    p_trade.add_argument("--strategy", choices=list(VALID_STRATEGIES), default=None, help="Strategy tag for attribution")

    p_sim = sub.add_parser("sim", help="Monte Carlo drawdown, losing-streak & ruin stress test for risk_pct")
    p_sim.add_argument("--prob", type=float, required=True, help="Expected win rate in (0,1)")
    p_sim.add_argument("--rr", type=float, required=True, help="Net reward-to-risk ratio on wins (e.g. 2.0)")
    p_sim.add_argument("--risk-pct", type=float, required=True, help="Risk fraction per trade in (0, 0.50]")
    p_sim.add_argument("--trades", type=int, default=100, help="Trades per simulated path (default 100)")
    p_sim.add_argument("--runs", type=int, default=5000, help="Parallel universes to simulate (default 5000)")
    p_sim.add_argument("--sizing", choices=["compound", "fixed"], default="compound", help="Position sizing mode")
    p_sim.add_argument("--ruin-dd", type=float, default=0.50, help="Severe drawdown threshold (default 0.50 = 50%%)")
    p_sim.add_argument("--seed", type=int, default=42, help="RNG seed for reproducibility (-1 for random)")

    p_log = sub.add_parser("log", help="Log 1 closed futures trade to 实盘流水.csv & auto-rebuild _实盘归因总览.md")
    p_log.add_argument("--symbol", required=True, help="Contract symbol (e.g. BTCUSDT)")
    p_log.add_argument("--direction", required=True, choices=["LONG", "SHORT", "long", "short"])
    p_log.add_argument("--strategy", required=True, choices=list(VALID_STRATEGIES))
    p_log.add_argument("--tier", choices=list(VALID_LOG_TIERS), default="normal")
    p_log.add_argument("--risk-pct", type=float, required=True, help="Planned risk fraction (e.g. 0.01)")
    p_log.add_argument("--planned-rr", type=float, required=True, help="Planned effective R:R (e.g. 2.5)")
    p_log.add_argument("--realized-r", type=float, required=True, help="Actual realized PnL in R (e.g. -1.0, +1.85)")
    p_log.add_argument(
        "--disciplined",
        choices=["true", "false"],
        default="true",
        help="Whether the trade strictly followed all rules (true/false)",
    )
    p_log.add_argument("--leak", choices=list(VALID_LEAK_TAGS), default="无", help="Execution leakage tag")
    p_log.add_argument("--note", default="", help="Short 1-line execution note")
    p_log.add_argument("--date", default=None, help="Close date YYYY-MM-DD (default today)")
    p_log.add_argument("--dir", default=DEFAULT_JOURNAL_DIR, help="Futures journal directory")
    p_log.add_argument("--no-audit", action="store_true", help="Skip auto-rebuilding _实盘归因总览.md")

    p_aud = sub.add_parser("audit", help="Audit futures journal: realized R, max-DD, Wilson 95%% CI & attribution")
    p_aud.add_argument("--dir", default=DEFAULT_JOURNAL_DIR, help="Futures journal directory")
    p_aud.add_argument("--no-write", action="store_true", help="Print JSON only without rewriting _实盘归因总览.md")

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
                tp1=args.tp1,
                partial_pct=args.partial_pct,
                journal_dir=None if args.no_journal_check else args.journal_dir,
                today_str=args.today,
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
                strategy=args.strategy,
                risk_pct=args.risk_pct,
                planned_rr=args.planned_rr,
                realized_r=args.realized_r,
                disciplined=(args.disciplined == "true"),
                leak_tag=args.leak,
                tier=args.tier,
                note=args.note,
                trade_date=args.date,
                journal_dir=args.dir,
                auto_audit=not args.no_audit,
            )
        elif args.cmd == "audit":
            out = audit_journal(journal_dir=args.dir, write_md=not args.no_write)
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
