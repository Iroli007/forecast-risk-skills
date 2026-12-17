#!/usr/bin/env python3
"""Deterministic Bayesian Odds-Form, Brier, atomic update/settle, sync & calibration engine.

Zero external dependencies (Python 3 stdlib only).
Commands:
  bayes      - Bayesian Odds-Form updater (prior + independent Bayes factors -> posterior & fair odds)
  brier      - Initial, final & exact day-weighted Brier score (supports early resolution & --note)
  update     - Atomically update 预测概率, append canonical 更新记录 & auto-sync _账本总览.md
  settle     - Atomically compute dual Brier (or void), backfill settlement fields & auto-sync
  sync       - Lint local Obsidian YAML notes and deterministically rebuild _账本总览.md
  calibrate  - Overall/type/cluster-weighted Brier, Day-0 Anchor BSS by source & folded confidence buckets
  test       - Run built-in deterministic self-tests
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_LEDGER_DIR = os.environ.get(
    "SUPERFORECAST_LEDGER_DIR",
    os.path.expanduser("~/ObsidianVault/02-预测与校准账本"),
)
OVERVIEW_FILENAME = "_账本总览.md"

VALID_TYPES = ("独立预测", "外部对标", "放弃下注")
VALID_DOMAINS = ("交易/市场", "宏观/行业", "人物/关系", "商业/产品", "个人决策")
VALID_OUTCOMES = ("待结算", "已发生 (1)", "未发生 (0)", "作废/无法核验")
VALID_ANCHOR_SOURCES = ("市场盘口", "AI初判", "外部观点")
ANCHOR_SOURCE_SHORT = {
    "市场盘口": "盘口",
    "AI初判": "AI",
    "外部观点": "外部",
}
FORBIDDEN_FILENAME_CHARS = set("/:|#[]^\\")
MAX_RECOMMENDED_HORIZON_DAYS = 365

REQUIRED_KEYS = (
    "预测命题",
    "类型",
    "领域",
    "主题簇",
    "建档日期",
    "结算截止日",
    "初始概率",
    "预测概率",
    "结算结果",
    "实盘押注",
)

UPDATE_LINE_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})\s*\|\s*"
    r"(?:(?:0?\.\d+|1(?:\.0+)?|\d{1,3}(?:\.\d+)?%)\s*(?:->|→)\s*)?"
    r"(0?\.\d+|1(?:\.0+)?|\d{1,3}(?:\.\d+)?%)"
    r"\s*(?:\|\s*(.*))?$"
)


def _validate_prob(p: float, label: str = "prob") -> float:
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"{label} must be between 0 and 1 (got {p})")
    return p


def _round(v: float, digits: int = 4) -> float:
    return round(float(v), digits)


def _parse_date(s: str) -> dt.date:
    return dt.date.fromisoformat(s.strip())


def _parse_prob_token(tok: str) -> float:
    tok = tok.strip()
    if tok.endswith("%"):
        val = float(tok[:-1]) / 100.0
    else:
        val = float(tok)
    return _validate_prob(val, f"prob '{tok}'")


def _parse_factor_token(tok: str) -> float:
    """Parse Bayes factor token like '2.0', '1.5x', '0.5', '1/2', '÷2'."""
    s = tok.strip().lower().rstrip("x").strip()
    if not s:
        raise ValueError("Empty Bayes factor token")
    if s.startswith("÷"):
        denom = float(s[1:].strip())
        if denom <= 0:
            raise ValueError(f"Bayes factor divisor must be > 0 (got '{tok}')")
        return 1.0 / denom
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        num, den = float(num_s.strip()), float(den_s.strip())
        if num <= 0 or den <= 0:
            raise ValueError(f"Bayes factor fraction must be > 0 (got '{tok}')")
        return num / den
    val = float(s)
    if val <= 0:
        raise ValueError(f"Bayes factor must be > 0 (got '{tok}')")
    return val


def _fmt_prob_decimal(p: float) -> str:
    """Format probability cleanly with at least 2 decimal places (e.g. 0.80, 0.625)."""
    s4 = f"{float(p):.4f}"
    if abs(float(p) - round(float(p), 2)) < 1e-6:
        return f"{float(p):.2f}"
    return s4.rstrip("0")


def _fmt_fair_odds(p: float) -> str:
    if p <= 0.0:
        return "0:1"
    if p >= 1.0:
        return "1:0"
    odds = p / (1.0 - p)
    if odds >= 1.0:
        return f"{odds:.2f}:1"
    return f"1:{(1.0 / odds):.2f}"


def _yaml_quote_str(s: str) -> str:
    cleaned = s.replace("\r\n", " ").replace("\n", " ").strip()
    if '"' in cleaned:
        out: list[str] = []
        open_q = True
        for ch in cleaned:
            if ch == '"':
                out.append("“" if open_q else "”")
                open_q = not open_q
            else:
                out.append(ch)
        cleaned = "".join(out)
    cleaned = cleaned.replace("\\", "\\\\")
    return f'"{cleaned}"'


def _format_yaml_value(key: str, val: Any) -> str:
    if val is None:
        return f"{key}:"
    if isinstance(val, bool):
        return f"{key}: {'true' if val else 'false'}"
    if isinstance(val, (int, float)):
        if key in ("初始概率", "预测概率", "对照锚概率"):
            return f"{key}: {_fmt_prob_decimal(float(val))}"
        if key in ("初始Brier", "时间加权Brier"):
            return f"{key}: {float(val):.4f}"
        return f"{key}: {val}"
    s = str(val).strip()
    if key in ("建档日期", "结算截止日", "实际结算日") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return f"{key}: {s}"
    return f"{key}: {_yaml_quote_str(s)}"


def _parse_yaml_scalar(raw: str, line_no: int) -> Any:
    s = raw.strip()
    if s == "" or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if s.startswith('"'):
        if len(s) < 2 or not s.endswith('"'):
            raise ValueError(f"Line {line_no}: unterminated double-quoted YAML string")
        inner = s[1:-1]
        i = 0
        out: list[str] = []
        while i < len(inner):
            ch = inner[i]
            if ch == "\\":
                if i + 1 >= len(inner):
                    raise ValueError(f"Line {line_no}: trailing backslash in double-quoted string")
                nxt = inner[i + 1]
                if nxt == '"':
                    out.append('"')
                elif nxt == "\\":
                    out.append("\\")
                elif nxt == "n":
                    out.append("\n")
                else:
                    out.append("\\" + nxt)
                i += 2
            elif ch == '"':
                raise ValueError(
                    f"Line {line_no}: unescaped ASCII double quote inside YAML string (breaks Obsidian Properties)"
                )
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if s.startswith("'"):
        if len(s) < 2 or not s.endswith("'"):
            raise ValueError(f"Line {line_no}: unterminated single-quoted YAML string")
        return s[1:-1].replace("''", "'")
    if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", s):
        if "." in s:
            return float(s)
        return int(s)
    return s


def _parse_inline_list(raw: str, line_no: int) -> list[Any]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[Any] = []
    buf: list[str] = []
    quote_char: str | None = None
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote_char is not None:
            buf.append(ch)
            if ch == "\\" and quote_char == '"':
                escaped = True
            elif ch == quote_char:
                quote_char = None
        else:
            if ch in ('"', "'"):
                quote_char = ch
                buf.append(ch)
            elif ch == ",":
                items.append(_parse_yaml_scalar("".join(buf), line_no))
                buf = []
            else:
                buf.append(ch)
    if quote_char is not None:
        raise ValueError(f"Line {line_no}: unterminated string in inline YAML list")
    if buf:
        items.append(_parse_yaml_scalar("".join(buf), line_no))
    return items


def _split_frontmatter_and_body(text: str) -> tuple[list[str], str, str]:
    newline = "\r\n" if "\r\n" in text else "\n"
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        raise ValueError("Missing YAML frontmatter opening '---'")
    lines = text.splitlines()
    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        raise ValueError("Missing YAML frontmatter closing '---'")
    fm_lines = lines[1:end_idx]
    body_lines = lines[end_idx + 1 :]
    body = newline.join(body_lines)
    if text.endswith(("\n", "\r\n")) and body_lines:
        body += newline
    return fm_lines, body, newline


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Parse Obsidian YAML frontmatter (scalars, lists, inline lists, folded/literal blocks)."""
    fm_lines, _, _ = _split_frontmatter_and_body(text)

    data: dict[str, Any] = {}
    current_list_key: str | None = None
    idx = 0
    n = len(fm_lines)

    while idx < n:
        raw_line = fm_lines[idx]
        line_no = idx + 2
        stripped = raw_line.strip()

        if not stripped or raw_line.lstrip().startswith("#"):
            idx += 1
            continue

        is_list_item = bool(re.match(r"^\s+-\s*", raw_line)) or (
            current_list_key is not None and bool(re.match(r"^-\s+", raw_line))
        )
        if is_list_item:
            if current_list_key is None:
                raise ValueError(f"Line {line_no}: unexpected list item without parent key")
            item_raw = re.sub(r"^\s*-\s*", "", raw_line)
            if data[current_list_key] is None:
                data[current_list_key] = []
            if not isinstance(data[current_list_key], list):
                raise ValueError(
                    f"Line {line_no}: cannot append list item to scalar key '{current_list_key}'"
                )
            item_parts = [item_raw]
            item_indent = len(raw_line) - len(raw_line.lstrip(" "))
            while idx + 1 < n:
                nxt = fm_lines[idx + 1]
                if not nxt.strip():
                    break
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent > item_indent and not re.match(r"^\s*-\s*", nxt):
                    item_parts.append(nxt.strip())
                    idx += 1
                else:
                    break
            data[current_list_key].append(_parse_yaml_scalar(" ".join(item_parts), line_no))
            idx += 1
            continue

        if ":" not in raw_line:
            raise ValueError(f"Line {line_no}: expected 'key: value' in YAML frontmatter")
        key, _, rest = raw_line.partition(":")
        key = key.strip()
        if not key:
            raise ValueError(f"Line {line_no}: empty YAML key")

        rest_stripped = rest.strip()
        if rest_stripped in ("|", "|-", "|+", ">", ">-", ">+"):
            block_mode = rest_stripped[0]
            block_lines: list[str] = []
            idx += 1
            base_indent: int | None = None
            while idx < n:
                bline = fm_lines[idx]
                if bline.strip() == "":
                    block_lines.append("")
                    idx += 1
                    continue
                cur_indent = len(bline) - len(bline.lstrip(" "))
                if cur_indent == 0:
                    break
                if base_indent is None:
                    base_indent = cur_indent
                block_lines.append(bline[min(base_indent, cur_indent) :])
                idx += 1
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            if block_mode == "|":
                data[key] = "\n".join(block_lines)
            else:
                data[key] = " ".join(x.strip() for x in block_lines if x.strip())
            current_list_key = None
            continue

        if rest_stripped.startswith("[") and rest_stripped.endswith("]"):
            data[key] = _parse_inline_list(rest_stripped, line_no)
            current_list_key = None
            idx += 1
            continue

        if rest_stripped == "":
            data[key] = None
            current_list_key = key
            idx += 1
            continue

        scalar_parts = [rest_stripped]
        while idx + 1 < n:
            nxt = fm_lines[idx + 1]
            if not nxt.strip():
                break
            if nxt[0] in (" ", "\t") and not re.match(r"^\s*-\s*", nxt):
                scalar_parts.append(nxt.strip())
                idx += 1
            else:
                break
        data[key] = _parse_yaml_scalar(" ".join(scalar_parts), line_no)
        current_list_key = None
        idx += 1

    return data


def _rewrite_note_frontmatter(
    note_path: Path,
    scalar_updates: dict[str, Any],
    append_update_entry: str | None = None,
) -> None:
    """Atomically rewrite specified YAML frontmatter keys/list items while preserving body."""
    orig_text = note_path.read_text(encoding="utf-8")
    parse_frontmatter(orig_text)
    fm_lines, body, newline = _split_frontmatter_and_body(orig_text)

    blocks: list[tuple[str | None, list[str]]] = []
    idx = 0
    n = len(fm_lines)
    while idx < n:
        line = fm_lines[idx]
        if not line.strip() or line.lstrip().startswith("#"):
            blocks.append((None, [line]))
            idx += 1
            continue
        if ":" in line and not line[0].isspace():
            key = line.partition(":")[0].strip()
            block_lines = [line]
            idx += 1
            while idx < n:
                nxt = fm_lines[idx]
                if not nxt.strip():
                    break
                if nxt[0].isspace() or re.match(r"^-\s+", nxt):
                    block_lines.append(nxt)
                    idx += 1
                else:
                    break
            blocks.append((key, block_lines))
        else:
            blocks.append((None, [line]))
            idx += 1

    seen_keys: set[str] = set()
    new_blocks: list[tuple[str | None, list[str]]] = []
    for key, blines in blocks:
        if key is not None and key in scalar_updates:
            new_blocks.append((key, [_format_yaml_value(key, scalar_updates[key])]))
            seen_keys.add(key)
        elif key == "更新记录" and append_update_entry is not None:
            updated_blines = list(blines)
            first = updated_blines[0].strip()
            if first.endswith("[]") or not first.endswith(":"):
                updated_blines = ["更新记录:"]
            updated_blines.append(f"  - {_yaml_quote_str(append_update_entry)}")
            new_blocks.append((key, updated_blines))
            seen_keys.add(key)
        else:
            new_blocks.append((key, blines))

    missing_scalars = [
        (k, [_format_yaml_value(k, v)]) for k, v in scalar_updates.items() if k not in seen_keys
    ]
    if missing_scalars:
        insert_pos = len(new_blocks)
        for i, (k, _) in enumerate(new_blocks):
            if k == "更新记录":
                insert_pos = i
                break
        new_blocks = new_blocks[:insert_pos] + missing_scalars + new_blocks[insert_pos:]

    if append_update_entry is not None and "更新记录" not in seen_keys:
        new_blocks.append(("更新记录", ["更新记录:", f"  - {_yaml_quote_str(append_update_entry)}"]))

    out_fm_lines: list[str] = []
    for _, blines in new_blocks:
        out_fm_lines.extend(blines)

    new_text = f"---{newline}" + newline.join(out_fm_lines) + f"{newline}---{newline}" + body
    parse_frontmatter(new_text)

    fd, tmp_name = tempfile.mkstemp(dir=str(note_path.parent), prefix=".tmp_sf_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        os.replace(tmp_name, note_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def parse_update_entry(line: str) -> tuple[dt.date, float, str] | None:
    """Parse canonical update entry 'YYYY-MM-DD | P | reason' (or 'YYYY-MM-DD | P0 -> P1 | reason')."""
    m = UPDATE_LINE_RE.match(line.strip())
    if not m:
        return None
    d = _parse_date(m.group(1))
    p = _parse_prob_token(m.group(2))
    reason = (m.group(3) or "").strip()
    return d, p, reason


def calc_bayes(prior: float, factors_str: str) -> dict[str, Any]:
    """Compute Bayesian Odds-Form posterior from prior prob and comma-separated Bayes factors.

    Example factors: '2.0,1.5' (two independent positive factors), '0.67' or '1/1.5' or '÷1.5' (negative).
    """
    if not (0.001 <= prior <= 0.999):
        raise ValueError("prior must be strictly in [0.001, 0.999] (never 0 or 1)")
    tokens = [t.strip() for t in factors_str.split(",") if t.strip()]
    if not tokens:
        raise ValueError("factors must contain at least one positive Bayes factor (e.g. '1.5' or '2.0,0.67')")

    prior_odds = prior / (1.0 - prior)
    cur_odds = prior_odds
    combined_bf = 1.0
    trace: list[dict[str, Any]] = []

    for idx, tok in enumerate(tokens, start=1):
        bf = _parse_factor_token(tok)
        combined_bf *= bf
        cur_odds *= bf
        step_p = cur_odds / (1.0 + cur_odds)
        trace.append(
            {
                "step": idx,
                "token": tok,
                "bayes_factor": _round(bf, 4),
                "posterior_odds": _round(cur_odds, 4),
                "posterior_prob": _round(step_p, 4),
            }
        )

    post_p = cur_odds / (1.0 + cur_odds)
    clamped_opening = min(0.95, max(0.05, post_p))
    clamped_update = min(0.99, max(0.01, post_p))

    warnings: list[str] = []
    if len(tokens) > 3:
        warnings.append(
            f"{len(tokens)} factors multiplied (>3); check for correlated duplicate variables (影分身重复计分)"
        )
    if combined_bf >= 10.0 or combined_bf <= 0.1:
        warnings.append(
            f"extreme combined Bayes factor ({combined_bf:.2f}x); verify all variables come from truly independent dimensions"
        )
    if post_p > 0.95 or post_p < 0.05:
        warnings.append(
            f"raw posterior ({post_p:.1%}) exceeds opening [5%, 95%] guideline (clamped opening = {clamped_opening:.1%})"
        )

    return {
        "mode": "bayes",
        "prior_prob": _round(prior, 4),
        "prior_odds": _round(prior_odds, 4),
        "prior_fair_odds_ratio": _fmt_fair_odds(prior),
        "combined_bayes_factor": _round(combined_bf, 4),
        "posterior_odds": _round(cur_odds, 4),
        "posterior_prob": _round(post_p, 4),
        "posterior_delta": _round(post_p - prior, 4),
        "posterior_fair_odds_ratio": _fmt_fair_odds(post_p),
        "clamped_opening_prob_5_95": _round(clamped_opening, 4),
        "clamped_update_prob_1_99": _round(clamped_update, 4),
        "steps": trace,
        "warnings": warnings,
    }


def calc_brier(
    outcome: int,
    start_date: str,
    end_date: str,
    updates_str: str,
    deadline_date: str | None = None,
) -> dict[str, Any]:
    """Compute initial, final, and exact day-weighted Brier scores."""
    if outcome not in (0, 1):
        raise ValueError("outcome must be 0 or 1")
    d_start = _parse_date(start_date)
    d_end = _parse_date(end_date)
    if d_end < d_start:
        raise ValueError("end_date cannot be before start_date")

    early_resolution = False
    d_deadline: dt.date | None = None
    if deadline_date:
        d_deadline = _parse_date(deadline_date)
        if d_deadline < d_start:
            raise ValueError("deadline_date cannot be before start_date")
        early_resolution = d_end < d_deadline

    points: list[tuple[dt.date, float]] = []
    for token in updates_str.split(","):
        token = token.strip()
        if not token:
            continue
        if ":" not in token:
            raise ValueError(f"Invalid update token '{token}'. Expected YYYY-MM-DD:PROB")
        date_part, prob_part = token.split(":", 1)
        d = _parse_date(date_part)
        p = _parse_prob_token(prob_part)
        points.append((d, p))

    if not points:
        raise ValueError("updates must contain at least one YYYY-MM-DD:PROB entry")

    dedup: dict[dt.date, float] = {}
    for d, p in points:
        if d < d_start or d > d_end:
            raise ValueError(f"Update date {d} is outside [{d_start}, {d_end}]")
        dedup[d] = p

    sorted_pts = sorted(dedup.items(), key=lambda x: x[0])
    if sorted_pts[0][0] != d_start:
        raise ValueError(
            f"First update date ({sorted_pts[0][0]}) must equal start_date ({d_start})"
        )

    total_days = (d_end - d_start).days
    horizon_days = (d_deadline - d_start).days if d_deadline is not None else total_days
    freeze_cutoff_days = horizon_days * 0.90
    late_update_warning = False
    warnings: list[str] = []

    initial_p = sorted_pts[0][1]
    if initial_p < 0.05 or initial_p > 0.95:
        warnings.append(
            f"initial prob ({initial_p:.2%}) is outside opening [5%, 95%] band; check if this was a trivial gimme question"
        )

    segments: list[dict[str, Any]] = []
    if total_days == 0:
        brier_val = (initial_p - outcome) ** 2
        tw_brier = brier_val
        final_p = sorted_pts[-1][1]
        segments.append(
            {
                "from": d_start.isoformat(),
                "to": d_end.isoformat(),
                "days": 0,
                "prob": _round(initial_p, 4),
                "segment_brier": _round(brier_val, 4),
            }
        )
    else:
        weighted_brier_sum = 0.0
        for idx, (seg_start, p) in enumerate(sorted_pts):
            seg_end = sorted_pts[idx + 1][0] if idx + 1 < len(sorted_pts) else d_end
            days = (seg_end - seg_start).days
            if idx > 0 and horizon_days > 0 and (seg_start - d_start).days >= freeze_cutoff_days:
                late_update_warning = True
            if idx > 0 and seg_start == d_end:
                warnings.append("update on actual resolution day carries 0 weight in time-weighted Brier")
            daily_brier = (p - outcome) ** 2
            weighted_brier_sum += days * daily_brier
            segments.append(
                {
                    "from": seg_start.isoformat(),
                    "to": seg_end.isoformat(),
                    "days": days,
                    "prob": _round(p, 4),
                    "segment_brier": _round(daily_brier, 4),
                }
            )
        final_p = sorted_pts[-1][1]
        tw_brier = weighted_brier_sum / total_days

    initial_brier = (initial_p - outcome) ** 2
    final_brier = (final_p - outcome) ** 2

    res: dict[str, Any] = {
        "mode": "brier",
        "outcome": outcome,
        "start_date": d_start.isoformat(),
        "end_date": d_end.isoformat(),
        "total_days": total_days,
        "early_resolution": early_resolution,
        "scores": {
            "initial_brier": _round(initial_brier, 4),
            "final_brier": _round(final_brier, 4),
            "time_weighted_brier": _round(tw_brier, 4),
            "coin_flip_baseline": 0.25,
        },
        "late_update_warning": late_update_warning,
        "warnings": warnings,
        "segments": segments,
    }
    if d_deadline is not None:
        res["original_deadline"] = d_deadline.isoformat()
    return res


def _extract_updates_from_note(fm: dict[str, Any], end_date: dt.date) -> tuple[str, list[str]]:
    notes_warn: list[str] = []
    start_str = str(fm["建档日期"]).strip()
    d_start = _parse_date(start_str)
    init_p = float(fm["初始概率"])

    pts: dict[dt.date, float] = {d_start: init_p}
    raw_updates = fm.get("更新记录") or []
    if isinstance(raw_updates, list):
        for entry in raw_updates:
            if not isinstance(entry, str):
                continue
            parsed = parse_update_entry(entry)
            if parsed is None:
                notes_warn.append(f"unparseable update record: '{entry[:60]}'")
                continue
            u_date, u_prob, _ = parsed
            if u_date < d_start or u_date > end_date:
                notes_warn.append(f"update date {u_date} outside [{d_start}, {end_date}], skipped")
                continue
            if u_date == d_start:
                if not math.isclose(u_prob, init_p, abs_tol=1e-4):
                    notes_warn.append(
                        f"start-date update prob {u_prob} differs from locked 初始概率 {init_p}; using 初始概率"
                    )
                pts[d_start] = init_p
            else:
                pts[u_date] = u_prob

    updates_str = ",".join(f"{d.isoformat()}:{p:.4f}" for d, p in sorted(pts.items()))
    return updates_str, notes_warn


def calc_brier_from_note(note_path: str, outcome: int, end_date: str | None = None) -> dict[str, Any]:
    p = Path(note_path)
    if not p.is_file():
        raise ValueError(f"Note file not found: {note_path}")
    fm = parse_frontmatter(p.read_text(encoding="utf-8"))
    start_str = str(fm["建档日期"]).strip()
    deadline_str = str(fm["结算截止日"]).strip()
    if end_date:
        actual_end_str = end_date.strip()
    elif fm.get("实际结算日"):
        actual_end_str = str(fm["实际结算日"]).strip()
    else:
        actual_end_str = deadline_str
    d_end = _parse_date(actual_end_str)
    updates_str, extract_warnings = _extract_updates_from_note(fm, d_end)
    res = calc_brier(
        outcome=outcome,
        start_date=start_str,
        end_date=actual_end_str,
        updates_str=updates_str,
        deadline_date=deadline_str,
    )
    res["note"] = p.name
    res["warnings"].extend(extract_warnings)
    return res


def update_note_prob(
    note_path: str,
    new_prob: float,
    reason: str,
    update_date: str | None = None,
    auto_sync: bool = True,
) -> dict[str, Any]:
    """Atomically update 预测概率, append canonical 更新记录, and sync _账本总览.md."""
    p = Path(note_path)
    if not p.is_file():
        raise ValueError(f"Note file not found: {note_path}")
    if not (0.01 <= new_prob <= 0.99):
        raise ValueError(
            f"Updated prob must stay within [0.01, 0.99] (never 0% or 100%; got {new_prob})"
        )
    clean_reason = reason.replace("|", "/").replace("\r\n", " ").replace("\n", " ").strip()
    if not clean_reason:
        raise ValueError("reason must be a non-empty short description of the new hard evidence")

    fm = parse_frontmatter(p.read_text(encoding="utf-8"))
    status = fm.get("结算结果")
    if status != "待结算":
        raise ValueError(f"Cannot update a non-pending note (current 结算结果={status!r})")

    d_start = _parse_date(str(fm["建档日期"]))
    d_deadline = _parse_date(str(fm["结算截止日"]))
    d_upd = _parse_date(update_date) if update_date else dt.date.today()
    if d_upd < d_start:
        raise ValueError(f"update date ({d_upd}) cannot be before 建档日期 ({d_start})")

    raw_updates = fm.get("更新记录") or []
    last_date: dt.date | None = None
    if isinstance(raw_updates, list):
        for entry in raw_updates:
            if isinstance(entry, str):
                parsed = parse_update_entry(entry)
                if parsed is not None:
                    last_date = parsed[0]
    if last_date is not None and d_upd < last_date:
        raise ValueError(f"update date ({d_upd}) cannot be earlier than last update ({last_date})")

    prev_prob = float(fm["预测概率"])
    warnings: list[str] = []
    if d_upd > d_deadline:
        warnings.append(
            f"update date ({d_upd}) is after 结算截止日 ({d_deadline}); consider settling instead"
        )
    horizon_days = (d_deadline - d_start).days
    if horizon_days > 0 and (d_upd - d_start).days >= horizon_days * 0.90:
        warnings.append(
            "update falls in the final 10% of the forecast horizon; verify outcome is not already known"
        )

    if math.isclose(prev_prob, new_prob, abs_tol=1e-6):
        record_line = f"{d_upd.isoformat()} | {_fmt_prob_decimal(new_prob)} | {clean_reason}"
    else:
        record_line = (
            f"{d_upd.isoformat()} | {_fmt_prob_decimal(prev_prob)} -> {_fmt_prob_decimal(new_prob)} | {clean_reason}"
        )

    _rewrite_note_frontmatter(
        p,
        scalar_updates={"预测概率": new_prob},
        append_update_entry=record_line,
    )

    out: dict[str, Any] = {
        "mode": "update",
        "note": str(p),
        "date": d_upd.isoformat(),
        "previous_prob": _round(prev_prob, 4),
        "new_prob": _round(new_prob, 4),
        "record_added": record_line,
        "warnings": warnings,
    }
    if auto_sync:
        out["sync"] = sync_ledger(ledger_dir=str(p.parent), today_str=d_upd.isoformat())
    return out


def settle_note(
    note_path: str,
    outcome_token: str,
    end_date: str | None = None,
    force: bool = False,
    auto_sync: bool = True,
) -> dict[str, Any]:
    """Atomically settle (0/1) or void a prediction note, backfill Brier scores, and sync."""
    p = Path(note_path)
    if not p.is_file():
        raise ValueError(f"Note file not found: {note_path}")

    tok = str(outcome_token).strip().lower()
    if tok not in ("0", "1", "void"):
        raise ValueError("outcome must be one of: 0, 1, void")

    fm = parse_frontmatter(p.read_text(encoding="utf-8"))
    cur_status = fm.get("结算结果")
    if cur_status != "待结算" and not force:
        raise ValueError(f"Note is already {cur_status!r}; pass --force to overwrite settlement")

    d_start = _parse_date(str(fm["建档日期"]))
    d_deadline = _parse_date(str(fm["结算截止日"]))
    today = dt.date.today()
    if end_date:
        d_end = _parse_date(end_date)
    else:
        d_end = d_deadline if today >= d_deadline else today
    if d_end < d_start:
        raise ValueError(f"end_date ({d_end}) cannot be before 建档日期 ({d_start})")

    if tok == "void":
        _rewrite_note_frontmatter(
            p,
            scalar_updates={
                "结算结果": "作废/无法核验",
                "实际结算日": d_end.isoformat(),
                "初始Brier": None,
                "时间加权Brier": None,
            },
        )
        out: dict[str, Any] = {
            "mode": "settle",
            "note": str(p),
            "outcome": "void",
            "settlement_label": "作废/无法核验",
            "actual_end_date": d_end.isoformat(),
            "warnings": [],
        }
        if auto_sync:
            out["sync"] = sync_ledger(ledger_dir=str(p.parent))
        return out

    int_outcome = int(tok)
    brier_res = calc_brier_from_note(str(p), outcome=int_outcome, end_date=d_end.isoformat())
    label = "已发生 (1)" if int_outcome == 1 else "未发生 (0)"

    _rewrite_note_frontmatter(
        p,
        scalar_updates={
            "结算结果": label,
            "实际结算日": d_end.isoformat(),
            "初始Brier": brier_res["scores"]["initial_brier"],
            "时间加权Brier": brier_res["scores"]["time_weighted_brier"],
        },
    )

    out = {
        "mode": "settle",
        "note": str(p),
        "outcome": int_outcome,
        "settlement_label": label,
        "actual_end_date": d_end.isoformat(),
        "early_resolution": brier_res["early_resolution"],
        "late_update_warning": brier_res["late_update_warning"],
        "scores": brier_res["scores"],
        "segments": brier_res["segments"],
        "warnings": brier_res["warnings"],
    }
    if auto_sync:
        out["sync"] = sync_ledger(ledger_dir=str(p.parent))
    return out


def _outcome_to_int(val: Any) -> int | None:
    if val == "已发生 (1)":
        return 1
    if val == "未发生 (0)":
        return 0
    return None


def _load_ledger_notes(ledger_dir: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    base = Path(ledger_dir)
    if not base.is_dir():
        raise ValueError(f"Ledger directory not found: {ledger_dir}")

    records: list[dict[str, Any]] = []
    parse_errors: list[dict[str, str]] = []

    for path in sorted(base.glob("*.md")):
        if path.name.startswith("_"):
            continue
        try:
            fm = parse_frontmatter(path.read_text(encoding="utf-8"))
            records.append({"path": path, "filename": path.name, "stem": path.stem, "fm": fm})
        except Exception as exc:
            parse_errors.append({"file": path.name, "error": str(exc)})

    return records, parse_errors


def _lint_note(rec: dict[str, Any], today: dt.date) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    fm = rec["fm"]
    fname = rec["filename"]

    bad_chars = sorted(FORBIDDEN_FILENAME_CHARS.intersection(set(fname)))
    if bad_chars:
        warnings.append(f"{fname}: filename contains Obsidian-unsafe chars {bad_chars}")

    for k in REQUIRED_KEYS:
        if k not in fm or fm[k] is None or fm[k] == "":
            errors.append(f"{fname}: missing required YAML key '{k}'")

    if fm.get("类型") is not None and fm.get("类型") not in VALID_TYPES:
        errors.append(f"{fname}: invalid 类型 '{fm.get('类型')}' (expected one of {VALID_TYPES})")
    if fm.get("领域") is not None and fm.get("领域") not in VALID_DOMAINS:
        errors.append(f"{fname}: invalid 领域 '{fm.get('领域')}' (expected one of {VALID_DOMAINS})")
    if fm.get("结算结果") is not None and fm.get("结算结果") not in VALID_OUTCOMES:
        errors.append(f"{fname}: invalid 结算结果 '{fm.get('结算结果')}' (expected one of {VALID_OUTCOMES})")
    if fm.get("实盘押注") is not None and not isinstance(fm.get("实盘押注"), bool):
        errors.append(f"{fname}: 实盘押注 must be YAML boolean true/false (got {fm.get('实盘押注')!r})")

    d_start: dt.date | None = None
    d_deadline: dt.date | None = None
    d_actual: dt.date | None = None
    for dk in ("建档日期", "结算截止日", "实际结算日"):
        val = fm.get(dk)
        if val is not None and val != "":
            try:
                parsed_d = _parse_date(str(val))
                if dk == "建档日期":
                    d_start = parsed_d
                elif dk == "结算截止日":
                    d_deadline = parsed_d
                elif dk == "实际结算日":
                    d_actual = parsed_d
            except Exception:
                errors.append(f"{fname}: invalid date format in {dk}: {val!r} (expected YYYY-MM-DD)")
    if d_start and d_deadline:
        if d_deadline < d_start:
            errors.append(f"{fname}: 结算截止日 ({d_deadline}) is before 建档日期 ({d_start})")
        elif (d_deadline - d_start).days > MAX_RECOMMENDED_HORIZON_DAYS:
            warnings.append(
                f"{fname}: forecast horizon is {(d_deadline - d_start).days}d (>{MAX_RECOMMENDED_HORIZON_DAYS}d; guideline recommends <=12 months)"
            )
    if d_start and d_actual and d_actual < d_start:
        errors.append(f"{fname}: 实际结算日 ({d_actual}) is before 建档日期 ({d_start})")

    init_p_val: float | None = None
    cur_p_val: float | None = None
    for pk, lo, hi in (("初始概率", 0.05, 0.95), ("预测概率", 0.01, 0.99)):
        val = fm.get(pk)
        if val is not None:
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                errors.append(f"{fname}: {pk} must be a decimal number (got {val!r})")
            elif not (0.0 <= float(val) <= 1.0):
                errors.append(f"{fname}: {pk} out of [0, 1] range (got {val})")
            else:
                if pk == "初始概率":
                    init_p_val = float(val)
                else:
                    cur_p_val = float(val)
                if not (lo <= float(val) <= hi):
                    warnings.append(f"{fname}: {pk} ({val}) is outside [{lo}, {hi}] guideline")

    anchor = fm.get("对照锚概率")
    anchor_src = fm.get("对照锚来源")
    if anchor is not None:
        if not isinstance(anchor, (int, float)) or isinstance(anchor, bool) or not (0.0 <= float(anchor) <= 1.0):
            errors.append(f"{fname}: 对照锚概率 must be empty or decimal in [0, 1] (got {anchor!r})")
        if not anchor_src:
            warnings.append(
                f"{fname}: 对照锚概率 is set without 对照锚来源 (expected one of {VALID_ANCHOR_SOURCES})"
            )
    if anchor_src is not None and anchor_src != "":
        if anchor_src not in VALID_ANCHOR_SOURCES:
            errors.append(
                f"{fname}: invalid 对照锚来源 '{anchor_src}' (expected one of {VALID_ANCHOR_SOURCES})"
            )

    updates = fm.get("更新记录")
    parsed_updates: list[tuple[dt.date, float, str]] = []
    if isinstance(updates, list):
        prev_d: dt.date | None = None
        for u in updates:
            if not isinstance(u, str):
                errors.append(f"{fname}: non-string entry in 更新记录: {u!r}")
                continue
            parsed = parse_update_entry(u)
            if parsed is None:
                warnings.append(
                    f"{fname}: 更新记录 entry not in canonical 'YYYY-MM-DD | P | 原因' format: {u[:50]!r}"
                )
                continue
            u_d, u_p, _ = parsed
            if d_start and u_d < d_start:
                errors.append(f"{fname}: 更新记录 date ({u_d}) is before 建档日期 ({d_start})")
            if prev_d and u_d < prev_d:
                errors.append(f"{fname}: 更新记录 dates not monotonic ({u_d} < {prev_d})")
            prev_d = u_d
            parsed_updates.append(parsed)
        if parsed_updates:
            if init_p_val is not None and d_start and parsed_updates[0][0] == d_start:
                if not math.isclose(parsed_updates[0][1], init_p_val, abs_tol=1e-4):
                    warnings.append(
                        f"{fname}: first 更新记录 prob ({parsed_updates[0][1]}) != 初始概率 ({init_p_val})"
                    )
            if cur_p_val is not None and not math.isclose(parsed_updates[-1][1], cur_p_val, abs_tol=1e-4):
                errors.append(
                    f"{fname}: 预测概率 ({cur_p_val}) != latest 更新记录 prob ({parsed_updates[-1][1]}); use calc.py update to keep synced"
                )
    elif updates is not None:
        warnings.append(f"{fname}: 更新记录 should be a YAML list")

    outcome_str = fm.get("结算结果")
    y = _outcome_to_int(outcome_str)
    for bk in ("初始Brier", "时间加权Brier"):
        bval = fm.get(bk)
        if outcome_str == "待结算":
            if bval is not None:
                errors.append(
                    f"{fname}: {bk} must be empty/null while 待结算 (got {bval!r}); never use '-' or '\"\"' in Obsidian"
                )
        elif y is not None:
            if bval is None or not isinstance(bval, (int, float)) or isinstance(bval, bool):
                warnings.append(f"{fname}: settled note missing numeric {bk} (got {bval!r})")

    if y is not None:
        if not d_actual:
            warnings.append(f"{fname}: settled note missing 实际结算日")
        if init_p_val is not None and d_start and d_deadline:
            actual_end_for_brier = d_actual or d_deadline
            if actual_end_for_brier >= d_start:
                try:
                    updates_str, _ = _extract_updates_from_note(fm, actual_end_for_brier)
                    b_res = calc_brier(
                        outcome=y,
                        start_date=d_start.isoformat(),
                        end_date=actual_end_for_brier.isoformat(),
                        updates_str=updates_str,
                        deadline_date=d_deadline.isoformat(),
                    )
                    exp_init = b_res["scores"]["initial_brier"]
                    exp_tw = b_res["scores"]["time_weighted_brier"]
                    st_init = fm.get("初始Brier")
                    st_tw = fm.get("时间加权Brier")
                    if isinstance(st_init, (int, float)) and not isinstance(st_init, bool):
                        if abs(float(st_init) - exp_init) > 0.001:
                            errors.append(
                                f"{fname}: stored 初始Brier ({st_init}) != recomputed ({exp_init:.4f}); re-run calc.py settle --force"
                            )
                    if isinstance(st_tw, (int, float)) and not isinstance(st_tw, bool):
                        if abs(float(st_tw) - exp_tw) > 0.001:
                            errors.append(
                                f"{fname}: stored 时间加权Brier ({st_tw}) != recomputed ({exp_tw:.4f}); re-run calc.py settle --force"
                            )
                except Exception as exc:
                    errors.append(f"{fname}: failed to verify settled Brier: {exc}")

    if outcome_str == "待结算" and d_deadline and d_deadline <= today:
        warnings.append(f"{fname}: OVERDUE pending prediction (deadline {d_deadline.isoformat()})")

    return errors, warnings


def _fmt_pct(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return "-"
    try:
        v = float(val) * 100.0
        return f"{v:.0f}%" if abs(v - round(v)) < 1e-6 else f"{v:.1f}%"
    except Exception:
        return "-"


def _fmt_num(val: Any, digits: int = 4) -> str:
    if val is None or isinstance(val, bool):
        return "-"
    try:
        return f"{float(val):.{digits}f}"
    except Exception:
        return "-"


def _escape_md_cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ").strip()


def _agg_anchor_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"count": 0, "distinct_clusters": 0}
    u_init = sum(r["initial_brier"] for r in rows) / len(rows)
    a_brier = sum(float(r["anchor_brier"]) for r in rows) / len(rows)

    by_cl: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_cl.setdefault(r["cluster"], []).append(r)

    cl_u_init = sum(
        sum(x["initial_brier"] for x in grp) / len(grp) for grp in by_cl.values()
    ) / len(by_cl)
    cl_a_brier = sum(
        sum(float(x["anchor_brier"]) for x in grp) / len(grp) for grp in by_cl.values()
    ) / len(by_cl)

    return {
        "count": len(rows),
        "distinct_clusters": len(by_cl),
        "mean_user_initial_brier": _round(u_init, 4),
        "mean_anchor_brier": _round(a_brier, 4),
        "bss_vs_anchor_initial": _round(1.0 - u_init / a_brier, 4) if a_brier > 0 else None,
        "cluster_weighted_user_initial_brier": _round(cl_u_init, 4),
        "cluster_weighted_anchor_brier": _round(cl_a_brier, 4),
        "cluster_weighted_bss_vs_anchor_initial": (
            _round(1.0 - cl_u_init / cl_a_brier, 4) if cl_a_brier > 0 else None
        ),
    }


def calc_calibrate(
    ledger_dir: str = DEFAULT_LEDGER_DIR,
    filter_type: str | None = None,
    real_only: bool = False,
    paper_only: bool = False,
) -> dict[str, Any]:
    records, parse_errors = _load_ledger_notes(ledger_dir)

    all_clusters: dict[str, int] = {}
    pending_real_clusters: dict[str, int] = {}
    filtered: list[dict[str, Any]] = []
    for rec in records:
        fm = rec["fm"]
        if filter_type and fm.get("类型") != filter_type:
            continue
        if real_only and fm.get("实盘押注") is not True:
            continue
        if paper_only and fm.get("实盘押注") is not False:
            continue
        filtered.append(rec)
        cl = str(fm.get("主题簇") or "未分组")
        all_clusters[cl] = all_clusters.get(cl, 0) + 1
        if fm.get("结算结果") == "待结算" and fm.get("实盘押注") is True:
            pending_real_clusters[cl] = pending_real_clusters.get(cl, 0) + 1

    total = len(filtered)
    pending = sum(1 for r in filtered if r["fm"].get("结算结果") == "待结算")
    voided = sum(1 for r in filtered if r["fm"].get("结算结果") == "作废/无法核验")

    settled_rows: list[dict[str, Any]] = []
    warnings: list[str] = []

    for rec in filtered:
        fm = rec["fm"]
        y = _outcome_to_int(fm.get("结算结果"))
        if y is None:
            continue
        try:
            init_p = float(fm["初始概率"])
            cur_p = float(fm["预测概率"])
            start_str = str(fm["建档日期"]).strip()
            deadline_str = str(fm["结算截止日"]).strip()
            actual_end_str = str(fm.get("实际结算日") or deadline_str).strip()
            updates_str, _ = _extract_updates_from_note(fm, _parse_date(actual_end_str))
            b_res = calc_brier(
                outcome=y,
                start_date=start_str,
                end_date=actual_end_str,
                updates_str=updates_str,
                deadline_date=deadline_str,
            )
            computed_init_brier = float(b_res["scores"]["initial_brier"])
            computed_tw_brier = float(b_res["scores"]["time_weighted_brier"])
        except Exception as exc:
            warnings.append(f"{rec['filename']}: skipped malformed settled note ({exc})")
            continue

        stored_init_brier = fm.get("初始Brier")
        if isinstance(stored_init_brier, (int, float)) and not isinstance(stored_init_brier, bool):
            if abs(float(stored_init_brier) - computed_init_brier) > 0.001:
                warnings.append(
                    f"{rec['filename']}: stored 初始Brier ({stored_init_brier}) != recomputed ({computed_init_brier:.4f}); using recomputed"
                )
        stored_tw_brier = fm.get("时间加权Brier")
        if isinstance(stored_tw_brier, (int, float)) and not isinstance(stored_tw_brier, bool):
            if abs(float(stored_tw_brier) - computed_tw_brier) > 0.001:
                warnings.append(
                    f"{rec['filename']}: stored 时间加权Brier ({stored_tw_brier}) != recomputed ({computed_tw_brier:.4f}); using recomputed"
                )

        anchor = fm.get("对照锚概率")
        anchor_p = (
            float(anchor) if isinstance(anchor, (int, float)) and not isinstance(anchor, bool) else None
        )
        anchor_src = str(fm.get("对照锚来源") or "").strip() or "未标来源"

        settled_rows.append(
            {
                "file": rec["filename"],
                "type": str(fm.get("类型") or "未分类"),
                "domain": str(fm.get("领域") or "未分类"),
                "cluster": str(fm.get("主题簇") or "未分组"),
                "real_bet": bool(fm.get("实盘押注")),
                "outcome": y,
                "initial_prob": init_p,
                "final_prob": cur_p,
                "anchor_prob": anchor_p,
                "anchor_source": anchor_src,
                "initial_brier": computed_init_brier,
                "tw_brier": computed_tw_brier,
                "anchor_brier": ((anchor_p - y) ** 2) if anchor_p is not None else None,
            }
        )

    settled_count = len(settled_rows)
    if total >= 4 and all_clusters:
        for cl, cnt in sorted(all_clusters.items()):
            if cnt / total > 0.40:
                warnings.append(
                    f"cluster concentration: '{cl}' accounts for {cnt}/{total} ({cnt/total:.0%}) of notes"
                )
    for cl, cnt in sorted(pending_real_clusters.items()):
        if cnt >= 2:
            warnings.append(
                f"real-bet cluster stacking: '{cl}' has {cnt} active real bets — cap aggregate cluster risk"
            )
    if settled_count < 20:
        warnings.append(
            f"only {settled_count} settled predictions (<20); calibration metrics are preliminary"
        )

    def _agg_group(rows: list[dict[str, Any]]) -> dict[str, Any]:
        if not rows:
            return {"count": 0, "distinct_clusters": 0}
        mi = sum(r["initial_brier"] for r in rows) / len(rows)
        mtw = sum(r["tw_brier"] for r in rows) / len(rows)
        by_cl: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_cl.setdefault(r["cluster"], []).append(r)
        cl_i = sum(sum(x["initial_brier"] for x in g) / len(g) for g in by_cl.values()) / len(by_cl)
        cl_tw = sum(sum(x["tw_brier"] for x in g) / len(g) for g in by_cl.values()) / len(by_cl)
        return {
            "count": len(rows),
            "distinct_clusters": len(by_cl),
            "mean_initial_brier": _round(mi, 4),
            "mean_time_weighted_brier": _round(mtw, 4),
            "cluster_weighted_initial_brier": _round(cl_i, 4),
            "cluster_weighted_tw_brier": _round(cl_tw, 4),
            "bss_vs_coin_flip_initial": _round(1.0 - mi / 0.25, 4),
            "bss_vs_coin_flip_tw": _round(1.0 - mtw / 0.25, 4),
        }

    overall: dict[str, Any] = _agg_group(settled_rows)
    by_cluster: dict[str, list[dict[str, Any]]] = {}
    for r in settled_rows:
        by_cluster.setdefault(r["cluster"], []).append(r)
    overall["settled_distinct_clusters"] = len(by_cluster)
    if by_cluster and len(by_cluster) < 10:
        warnings.append(
            f"only {len(by_cluster)} distinct settled clusters (<10); watch for correlated outcomes"
        )

    anchored = [r for r in settled_rows if r["anchor_brier"] is not None]
    by_src: dict[str, list[dict[str, Any]]] = {}
    for r in anchored:
        by_src.setdefault(r["anchor_source"], []).append(r)
    anchor_summary: dict[str, Any] = {
        "all_sources": _agg_anchor_rows(anchored),
        "by_source": {src: _agg_anchor_rows(grp) for src, grp in sorted(by_src.items())},
    }

    by_real_bet = {
        "real": _agg_group([r for r in settled_rows if r["real_bet"]]),
        "paper": _agg_group([r for r in settled_rows if not r["real_bet"]]),
    }
    by_type = {t: _agg_group([r for r in settled_rows if r["type"] == t]) for t in VALID_TYPES}
    by_cluster_agg = {cl: _agg_group(grp) for cl, grp in sorted(by_cluster.items())}

    raw_bins = [
        ("0%–20%", 0.0, 0.20, False),
        ("20%–40%", 0.20, 0.40, False),
        ("40%–60%", 0.40, 0.60, False),
        ("60%–80%", 0.60, 0.80, False),
        ("80%–100%", 0.80, 1.00, True),
    ]
    buckets: list[dict[str, Any]] = []
    for label, lo, hi, inc_hi in raw_bins:
        grp = [
            r
            for r in settled_rows
            if (lo <= r["initial_prob"] <= hi if inc_hi else lo <= r["initial_prob"] < hi)
        ]
        if grp:
            avg_p = sum(r["initial_prob"] for r in grp) / len(grp)
            hit_rate = sum(r["outcome"] for r in grp) / len(grp)
            buckets.append(
                {
                    "bucket": label,
                    "count": len(grp),
                    "avg_predicted_prob": _round(avg_p, 4),
                    "empirical_hit_rate": _round(hit_rate, 4),
                    "gap_pred_minus_actual": _round(avg_p - hit_rate, 4),
                }
            )
        else:
            buckets.append({"bucket": label, "count": 0})

    conf_bins = [
        ("50%–60%", 0.50, 0.60, False),
        ("60%–70%", 0.60, 0.70, False),
        ("70%–80%", 0.70, 0.80, False),
        ("80%–90%", 0.80, 0.90, False),
        ("90%–100%", 0.90, 1.00, True),
    ]
    folded_rows = [
        {
            "conf": max(r["initial_prob"], 1.0 - r["initial_prob"]),
            "hit": 1
            if (r["initial_prob"] >= 0.5 and r["outcome"] == 1)
            or (r["initial_prob"] < 0.5 and r["outcome"] == 0)
            else 0,
        }
        for r in settled_rows
    ]
    conf_buckets: list[dict[str, Any]] = []
    for label, lo, hi, inc_hi in conf_bins:
        grp = [
            x for x in folded_rows if (lo <= x["conf"] <= hi if inc_hi else lo <= x["conf"] < hi)
        ]
        if grp:
            avg_c = sum(x["conf"] for x in grp) / len(grp)
            acc = sum(x["hit"] for x in grp) / len(grp)
            conf_buckets.append(
                {
                    "confidence_bucket": label,
                    "count": len(grp),
                    "avg_confidence": _round(avg_c, 4),
                    "empirical_accuracy": _round(acc, 4),
                    "overconfidence_gap": _round(avg_c - acc, 4),
                }
            )
        else:
            conf_buckets.append({"confidence_bucket": label, "count": 0})

    return {
        "mode": "calibrate",
        "ledger_dir": str(Path(ledger_dir)),
        "counts": {
            "total": total,
            "pending": pending,
            "settled": settled_count,
            "voided": voided,
            "distinct_clusters_all": len(all_clusters),
            "cluster_distribution_all": dict(sorted(all_clusters.items())),
            "pending_real_bet_clusters": dict(sorted(pending_real_clusters.items())),
        },
        "overall": overall,
        "anchor_comparison_day0": anchor_summary,
        "by_real_bet": by_real_bet,
        "by_type": by_type,
        "by_cluster": by_cluster_agg,
        "calibration_buckets_confidence": conf_buckets,
        "calibration_buckets_initial_prob": buckets,
        "parse_errors": parse_errors,
        "warnings": warnings,
    }


def _safe_date_ordinal(val: Any, fallback: int) -> int:
    if not val:
        return fallback
    try:
        return _parse_date(str(val)).toordinal()
    except Exception:
        return fallback


def _fmt_anchor_cell(fm: dict[str, Any]) -> str:
    p_str = _fmt_pct(fm.get("对照锚概率"))
    if p_str == "-":
        return "-"
    src = str(fm.get("对照锚来源") or "").strip()
    short = ANCHOR_SOURCE_SHORT.get(src, src)
    return f"{p_str} ({short})" if short else p_str


def sync_ledger(
    ledger_dir: str = DEFAULT_LEDGER_DIR,
    today_str: str | None = None,
    check_only: bool = False,
) -> dict[str, Any]:
    today = _parse_date(today_str) if today_str else dt.date.today()
    records, parse_errors = _load_ledger_notes(ledger_dir)

    lint_errors: list[str] = [f"{e['file']}: {e['error']}" for e in parse_errors]
    lint_warnings: list[str] = []
    overdue: list[dict[str, str]] = []
    due_soon: list[dict[str, str]] = []
    clusters: dict[str, int] = {}
    pending_real_clusters: dict[str, int] = {}

    for rec in records:
        errs, warns = _lint_note(rec, today)
        lint_errors.extend(errs)
        lint_warnings.extend(warns)

        fm = rec["fm"]
        cl = str(fm.get("主题簇") or "未分组")
        clusters[cl] = clusters.get(cl, 0) + 1
        if fm.get("结算结果") == "待结算" and fm.get("实盘押注") is True:
            pending_real_clusters[cl] = pending_real_clusters.get(cl, 0) + 1

        if fm.get("结算结果") == "待结算" and fm.get("结算截止日"):
            try:
                dl = _parse_date(str(fm["结算截止日"]))
                delta = (dl - today).days
                item = {
                    "file": rec["filename"],
                    "deadline": dl.isoformat(),
                    "title": str(fm.get("预测命题") or rec["stem"]),
                }
                if delta <= 0:
                    overdue.append(item)
                elif delta <= 14:
                    due_soon.append(item)
            except Exception:
                pass

    total = len(records)
    if total >= 4 and clusters:
        for cl, cnt in sorted(clusters.items()):
            if cnt / total > 0.40:
                lint_warnings.append(
                    f"cluster concentration: '{cl}' has {cnt}/{total} ({cnt/total:.0%}) of notes"
                )
    for cl, cnt in sorted(pending_real_clusters.items()):
        if cnt >= 2:
            lint_warnings.append(
                f"real-bet cluster stacking: '{cl}' has {cnt} active real bets — cap aggregate cluster risk"
            )

    pending_cnt = sum(1 for r in records if r["fm"].get("结算结果") == "待结算")
    settled_cnt = sum(1 for r in records if _outcome_to_int(r["fm"].get("结算结果")) is not None)
    voided_cnt = sum(1 for r in records if r["fm"].get("结算结果") == "作废/无法核验")
    real_cnt = sum(1 for r in records if r["fm"].get("实盘押注") is True)

    cal_ind = calc_calibrate(ledger_dir=ledger_dir, filter_type="独立预测")
    cal_ext = calc_calibrate(ledger_dir=ledger_dir, filter_type="外部对标")
    cal_pass = calc_calibrate(ledger_dir=ledger_dir, filter_type="放弃下注")

    def _sort_key(rec: dict[str, Any]) -> tuple[int, int, str]:
        fm = rec["fm"]
        status = fm.get("结算结果")
        dl_ord = _safe_date_ordinal(fm.get("结算截止日"), 9_999_999)
        actual_ord = _safe_date_ordinal(fm.get("实际结算日"), dl_ord)
        if status == "待结算":
            return (0, dl_ord, rec["filename"])
        if status in ("已发生 (1)", "未发生 (0)"):
            return (1, -actual_ord, rec["filename"])
        return (2, dl_ord, rec["filename"])

    sorted_recs = sorted(records, key=_sort_key)

    md_lines: list[str] = [
        "# 预测与校准账本总览",
        "",
        f"> [!note] 自动生成总览（最后同步：`{today.isoformat()}`）",
        "> 本文件由 `calc.py sync` 根据各笔记 YAML 自动重建，**请勿手动修改表格**；单篇笔记 YAML 为唯一数据源。",
        f"> - **总条目**：{total} ｜ **待结算**：{pending_cnt} ｜ **已结算**：{settled_cnt} ｜ **作废**：{voided_cnt} ｜ **实盘押注**：{real_cnt}",
        f"> - **独立主题簇**：{len(clusters)} 个（"
        + "、".join(f"`{k}` ×{v}" for k, v in sorted(clusters.items(), key=lambda x: (-x[1], x[0])))
        + "）",
    ]

    if cal_ind["counts"]["settled"] > 0:
        ov = cal_ind["overall"]
        brier_line = (
            f"> - **独立预测 Brier（n={ov['count']}，{ov['distinct_clusters']} 簇）**："
            f"初始均值 `{ov['mean_initial_brier']:.4f}` ｜ "
            f"时权均值 `{ov['mean_time_weighted_brier']:.4f}` ｜ "
            f"按簇等权 `{ov['cluster_weighted_tw_brier']:.4f}`"
        )
        anc_by_src = cal_ind["anchor_comparison_day0"]["by_source"]
        anc_parts: list[str] = []
        for src, stat in anc_by_src.items():
            bss_val = stat.get("cluster_weighted_bss_vs_anchor_initial")
            if stat.get("count", 0) > 0 and bss_val is not None:
                short = ANCHOR_SOURCE_SHORT.get(src, src)
                anc_parts.append(f"vs {short} `{bss_val:+.4f}` (n={stat['count']})")
        if anc_parts:
            brier_line += " ｜ Day-0 锚 BSS：" + "、".join(anc_parts)
        md_lines.append(brier_line)

    if cal_ext["counts"]["settled"] > 0:
        ov_e = cal_ext["overall"]
        md_lines.append(
            f"> - **外部对标 Brier（n={ov_e['count']}）**：初始 `{ov_e['mean_initial_brier']:.4f}` ｜ 时权 `{ov_e['mean_time_weighted_brier']:.4f}`"
        )
    if cal_pass["counts"]["settled"] > 0:
        ov_p = cal_pass["overall"]
        md_lines.append(
            f"> - **放弃下注风控校验（n={ov_p['count']}）**：初始 `{ov_p['mean_initial_brier']:.4f}` ｜ 时权 `{ov_p['mean_time_weighted_brier']:.4f}`"
        )

    if overdue or due_soon:
        md_lines.extend(["", "> [!warning] 到期与结算提醒"])
        for it in overdue:
            md_lines.append(f"> - **已到期未结算**（`{it['deadline']}`）：[[{Path(it['file']).stem}]]")
        for it in due_soon:
            md_lines.append(f"> - **14 天内到期**（`{it['deadline']}`）：[[{Path(it['file']).stem}]]")

    md_lines.extend(
        [
            "",
            "| 建档日 | 截止日 | 类型 | 领域 | 主题簇 | 预测命题 | 初始 | 最新 | 对照锚 | 实盘 | 状态 | 初始 Brier | 时权 Brier |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for rec in sorted_recs:
        fm = rec["fm"]
        stem = rec["stem"]
        title = str(fm.get("预测命题") or stem)
        display_title = re.sub(r"^【(?:外部对标|放弃下注)】\s*", "", title)
        link = f"[[{_escape_md_cell(stem)}\\|{_escape_md_cell(display_title)}]]"
        row = [
            str(fm.get("建档日期") or "-"),
            str(fm.get("结算截止日") or "-"),
            _escape_md_cell(str(fm.get("类型") or "-")),
            _escape_md_cell(str(fm.get("领域") or "-")),
            _escape_md_cell(str(fm.get("主题簇") or "-")),
            link,
            _fmt_pct(fm.get("初始概率")),
            _fmt_pct(fm.get("预测概率")),
            _escape_md_cell(_fmt_anchor_cell(fm)),
            "是" if fm.get("实盘押注") is True else "否",
            _escape_md_cell(str(fm.get("结算结果") or "-")),
            _fmt_num(fm.get("初始Brier")),
            _fmt_num(fm.get("时间加权Brier")),
        ]
        md_lines.append("| " + " | ".join(row) + " |")

    md_lines.append("")
    overview_path = Path(ledger_dir) / OVERVIEW_FILENAME
    written = False
    if not check_only:
        overview_path.write_text("\n".join(md_lines), encoding="utf-8")
        written = True

    return {
        "mode": "sync",
        "ledger_dir": str(Path(ledger_dir)),
        "today": today.isoformat(),
        "overview_path": str(overview_path),
        "overview_written": written,
        "counts": {
            "total": total,
            "pending": pending_cnt,
            "settled": settled_cnt,
            "voided": voided_cnt,
            "real_bet": real_cnt,
            "distinct_clusters": len(clusters),
        },
        "overdue": overdue,
        "due_soon": due_soon,
        "lint_errors": lint_errors,
        "lint_warnings": lint_warnings,
    }


def run_self_tests() -> None:
    """Deterministic unit tests verifying Bayesian Odds Form, Brier, atomic update/settle & calibrate."""
    # Test 1: Bayesian Odds-Form math & duplicate-factor warning
    by1 = calc_bayes(prior=0.50, factors_str="2.0,1.5")
    assert math.isclose(by1["posterior_prob"], 0.75, rel_tol=1e-6)
    assert by1["posterior_fair_odds_ratio"] == "3.00:1"
    # Negative evidence via fraction & division symbol
    by2 = calc_bayes(prior=0.80, factors_str="÷2,1/2")
    assert math.isclose(by2["posterior_prob"], 0.50, rel_tol=1e-6)
    # >3 factors triggers correlated duplicate warning
    by3 = calc_bayes(prior=0.50, factors_str="2,2,2,2")
    assert any("影分身" in w for w in by3["warnings"])

    # Test 2: Early resolution does NOT false-positive late_update_warning
    b_early = calc_brier(
        outcome=1,
        start_date="2026-01-01",
        end_date="2026-01-31",
        deadline_date="2026-06-30",
        updates_str="2026-01-01:0.75,2026-01-29:0.95",
    )
    assert b_early["early_resolution"] is True
    assert b_early["late_update_warning"] is False

    b_late = calc_brier(
        outcome=0,
        start_date="2026-01-01",
        end_date="2026-04-11",
        deadline_date="2026-04-11",
        updates_str="2026-01-01:0.75,2026-04-06:0.10",
    )
    assert b_late["late_update_warning"] is True

    # Test 3: YAML parser handles Obsidian folded scalars, inline lists & True/False
    fm_obs = parse_frontmatter(
        '---\n'
        '预测命题: >-\n'
        '  这是一条很长的\n'
        '  折行命题\n'
        '实盘押注: True\n'
        '更新记录: ["2026-01-01 | 0.50 | 建档"]\n'
        '---\n正文\n'
    )
    assert fm_obs["预测命题"] == "这是一条很长的 折行命题"
    assert fm_obs["实盘押注"] is True
    assert fm_obs["更新记录"] == ["2026-01-01 | 0.50 | 建档"]

    # Test 4: E2E atomic update -> settle -> sync -> calibrate (by type, anchor source, folded buckets)
    with tempfile.TemporaryDirectory() as tmp:
        n1 = Path(tmp) / "2026-01-01-事件A1.md"
        n1.write_text(
            '---\n'
            '预测命题: "事件A1"\n'
            '类型: "独立预测"\n'
            '领域: "交易/市场"\n'
            '主题簇: "ClusterA"\n'
            '建档日期: 2026-01-01\n'
            '结算截止日: 2026-04-11\n'
            '实际结算日:\n'
            '初始概率: 0.80\n'
            '预测概率: 0.80\n'
            '对照锚概率: 0.50\n'
            '对照锚来源: "市场盘口"\n'
            '结算结果: "待结算"\n'
            '实盘押注: true\n'
            '初始Brier:\n'
            '时间加权Brier:\n'
            '更新记录:\n'
            '  - "2026-01-01 | 0.80 | 建档锁死"\n'
            '---\n\n## 正文\n保留原文\n',
            encoding="utf-8",
        )
        n2 = Path(tmp) / "2026-01-01-事件A2.md"
        n2.write_text(
            '---\n'
            '预测命题: "事件A2"\n'
            '类型: "独立预测"\n'
            '领域: "交易/市场"\n'
            '主题簇: "ClusterA"\n'
            '建档日期: 2026-01-01\n'
            '结算截止日: 2026-04-11\n'
            '实际结算日:\n'
            '初始概率: 0.20\n'
            '预测概率: 0.20\n'
            '对照锚概率: 0.50\n'
            '对照锚来源: "市场盘口"\n'
            '结算结果: "待结算"\n'
            '实盘押注: false\n'
            '初始Brier:\n'
            '时间加权Brier:\n'
            '更新记录:\n'
            '  - "2026-01-01 | 0.20 | 建档锁死"\n'
            '---\n正文\n',
            encoding="utf-8",
        )
        n3 = Path(tmp) / "2026-01-01-外部B1.md"
        n3.write_text(
            '---\n'
            '预测命题: "外部B1"\n'
            '类型: "外部对标"\n'
            '领域: "宏观/行业"\n'
            '主题簇: "ClusterB"\n'
            '建档日期: 2026-01-01\n'
            '结算截止日: 2026-04-11\n'
            '实际结算日:\n'
            '初始概率: 0.60\n'
            '预测概率: 0.60\n'
            '对照锚概率: 0.50\n'
            '对照锚来源: "AI初判"\n'
            '结算结果: "待结算"\n'
            '实盘押注: false\n'
            '初始Brier:\n'
            '时间加权Brier:\n'
            '更新记录:\n'
            '  - "2026-01-01 | 0.60 | 建档锁死"\n'
            '---\n正文\n',
            encoding="utf-8",
        )

        up = update_note_prob(str(n1), new_prob=0.90, reason="财报超预期", update_date="2026-01-21")
        assert math.isclose(up["new_prob"], 0.90, rel_tol=1e-6)
        assert "保留原文" in n1.read_text(encoding="utf-8")
        assert up["sync"]["lint_errors"] == []

        s1 = settle_note(str(n1), outcome_token="1", end_date="2026-04-11")
        expected_n1_tw = (20 * (0.20 ** 2) + 80 * (0.10 ** 2)) / 100
        assert math.isclose(s1["scores"]["time_weighted_brier"], expected_n1_tw, abs_tol=1e-4)
        assert s1["sync"]["lint_errors"] == []

        settle_note(str(n2), outcome_token="0", end_date="2026-04-11")
        settle_note(str(n3), outcome_token="0", end_date="2026-04-11")

        ov_text = (Path(tmp) / OVERVIEW_FILENAME).read_text(encoding="utf-8")
        assert "独立预测 Brier（n=2，1 簇）" in ov_text
        assert "外部对标 Brier（n=1）" in ov_text
        assert "50% (盘口)" in ov_text

        cr = calc_calibrate(ledger_dir=tmp)
        b80 = [b for b in cr["calibration_buckets_confidence"] if b["confidence_bucket"] == "80%–90%"][0]
        assert b80["count"] == 2
        assert math.isclose(b80["empirical_accuracy"], 1.0, rel_tol=1e-6)
        assert cr["anchor_comparison_day0"]["by_source"]["市场盘口"]["count"] == 2
        assert cr["anchor_comparison_day0"]["by_source"]["AI初判"]["count"] == 1

        n_bad = Path(tmp) / "2026-01-01-漂移测试.md"
        n_bad.write_text(
            '---\n'
            '预测命题: "漂移"\n'
            '类型: "独立预测"\n'
            '领域: "交易/市场"\n'
            '主题簇: "ClusterC"\n'
            '建档日期: 2026-01-01\n'
            '结算截止日: 2026-04-11\n'
            '实际结算日: 非法中文日期\n'
            '初始概率: 0.50\n'
            '预测概率: 0.70\n'
            '结算结果: "待结算"\n'
            '实盘押注: false\n'
            '更新记录:\n'
            '  - "2026-01-01 | 0.50 | 建档"\n'
            '---\n正文\n',
            encoding="utf-8",
        )
        sr_bad = sync_ledger(ledger_dir=tmp, check_only=True)
        assert any("!= latest 更新记录 prob" in e for e in sr_bad["lint_errors"])
        assert any("invalid date format in 实际结算日" in e for e in sr_bad["lint_errors"])

    print(json.dumps({"self_test": "PASSED", "tests_run": 16}, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic Bayesian Odds-Form, Brier, update/settle, sync & calibration engine."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bayes = sub.add_parser("bayes", help="Bayesian Odds-Form update (prior + independent Bayes factors)")
    p_bayes.add_argument("--prior", type=float, required=True, help="Prior probability in [0.001, 0.999]")
    p_bayes.add_argument(
        "--factors",
        required=True,
        help="Comma-separated Bayes factors (e.g. '2.0,1.5' or '1.5,1/2' or '÷2')",
    )

    p_brier = sub.add_parser("brier", help="Compute initial, final & time-weighted Brier scores")
    p_brier.add_argument("--outcome", type=int, required=True, choices=[0, 1])
    p_brier.add_argument("--note", default=None, help="Optional Obsidian note path to read start/updates automatically")
    p_brier.add_argument("--start", default=None, help="Start date YYYY-MM-DD (required unless --note is set)")
    p_brier.add_argument("--end", default=None, help="Actual resolution date YYYY-MM-DD (实际结算日)")
    p_brier.add_argument("--deadline", default=None, help="Optional original deadline YYYY-MM-DD (flags early resolution)")
    p_brier.add_argument(
        "--updates",
        default=None,
        help="Comma-separated YYYY-MM-DD:PROB list starting at start date (required unless --note is set)",
    )

    p_upd = sub.add_parser("update", help="Atomically update 预测概率, append 更新记录 & auto-sync")
    p_upd.add_argument("--note", required=True, help="Absolute path to the Obsidian prediction note")
    p_upd.add_argument("--prob", type=float, required=True, help="New probability in [0.01, 0.99]")
    p_upd.add_argument("--reason", required=True, help="Short reason / new hard evidence")
    p_upd.add_argument("--date", default=None, help="Update date YYYY-MM-DD (default today)")
    p_upd.add_argument("--no-sync", action="store_true", help="Skip auto-running sync after writing")

    p_set = sub.add_parser("settle", help="Atomically compute dual Brier (or void), backfill YAML & auto-sync")
    p_set.add_argument("--note", required=True, help="Absolute path to the Obsidian prediction note")
    p_set.add_argument("--outcome", required=True, choices=["0", "1", "void"], help="0, 1, or void")
    p_set.add_argument("--end", default=None, help="Actual resolution date YYYY-MM-DD (实际结算日)")
    p_set.add_argument("--force", action="store_true", help="Allow overwriting an already settled note")
    p_set.add_argument("--no-sync", action="store_true", help="Skip auto-running sync after writing")

    p_sync = sub.add_parser("sync", help="Lint Obsidian prediction notes and rebuild _账本总览.md")
    p_sync.add_argument("--dir", default=DEFAULT_LEDGER_DIR, help="Path to local Obsidian ledger folder")
    p_sync.add_argument("--today", default=None, help="Override today date YYYY-MM-DD for overdue check")
    p_sync.add_argument("--check-only", action="store_true", help="Lint only without overwriting _账本总览.md")

    p_cal = sub.add_parser("calibrate", help="Compute type/cluster-weighted Brier, Day-0 Anchor BSS & confidence buckets")
    p_cal.add_argument("--dir", default=DEFAULT_LEDGER_DIR, help="Path to local Obsidian ledger folder")
    p_cal.add_argument("--type", dest="filter_type", choices=list(VALID_TYPES), default=None, help="Filter by 类型")
    p_cal.add_argument("--real-only", action="store_true", help="Include only 实盘押注=true notes")
    p_cal.add_argument("--paper-only", action="store_true", help="Include only 实盘押注=false notes")

    sub.add_parser("test", help="Run built-in deterministic self-tests")

    args = parser.parse_args()
    try:
        if args.cmd == "test":
            run_self_tests()
            return 0
        if args.cmd == "bayes":
            out = calc_bayes(prior=args.prior, factors_str=args.factors)
        elif args.cmd == "brier":
            if args.note:
                out = calc_brier_from_note(
                    note_path=args.note,
                    outcome=args.outcome,
                    end_date=args.end,
                )
            else:
                if not (args.start and args.end and args.updates):
                    raise ValueError("Either --note OR all of --start, --end, --updates must be provided")
                out = calc_brier(
                    outcome=args.outcome,
                    start_date=args.start,
                    end_date=args.end,
                    updates_str=args.updates,
                    deadline_date=args.deadline,
                )
        elif args.cmd == "update":
            out = update_note_prob(
                note_path=args.note,
                new_prob=args.prob,
                reason=args.reason,
                update_date=args.date,
                auto_sync=not args.no_sync,
            )
        elif args.cmd == "settle":
            out = settle_note(
                note_path=args.note,
                outcome_token=args.outcome,
                end_date=args.end,
                force=args.force,
                auto_sync=not args.no_sync,
            )
        elif args.cmd == "sync":
            out = sync_ledger(
                ledger_dir=args.dir,
                today_str=args.today,
                check_only=args.check_only,
            )
        elif args.cmd == "calibrate":
            if args.real_only and args.paper_only:
                raise ValueError("--real-only and --paper-only cannot both be set")
            out = calc_calibrate(
                ledger_dir=args.dir,
                filter_type=args.filter_type,
                real_only=args.real_only,
                paper_only=args.paper_only,
            )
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
