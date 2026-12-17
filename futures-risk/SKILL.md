---
name: futures-risk
description: >-
  纯期货与永续合约下单风控、仓位计算、止损复盘反手与 GTO 资金分层管理。
  仅在用户明确讨论实盘期货/合约开单、过风控闸门、算仓位/盈亏比/强平缓冲、止损后复盘反手、或规划合约作战池资金与提现/蒙特卡洛压测时触发。
  纯认知概率预测与事件判断走独立的 superforecasting Skill；日常闲聊与概念学习时严禁触发。
---

# 期货/合约风控系统（三模块解耦版）

> **边界与定位**：本 Skill **仅面向期货与永续合约交易**（零预测市场、不买现货，仅通过降杠杆与双池隔离控险）。
> **与 `superforecasting` 的关系**：判断是判断，下单是下单——平时可只看图过本 Skill 控险；好交易由 `superforecasting` 判断出事件概率后，再交由本 Skill 按结构与风险敞口落地执行（两者解耦、按需联动）。

## 三模块按需加载路由（严禁一次全塞满上下文）

按当前场景**只读取对应模块文件**，保持低摩擦：

1. **开单前 / 算仓位 / 过风控（高频，30 秒闭环）** → 读取 [references/02-order-control.md](./references/02-order-control.md)
   - 两条主线：`[结构] ↔ 盈亏比` ｜ `风险敞口(分数凯利) + 波动率(ATR) → 推出仓位大小 → [推止损]`
   - 强制调用确定性脚本（严禁 AI 心算）：`python3 ~/.agents/skills/futures-risk/scripts/risk.py trade ...`
2. **刚触发止损 / 平仓记账 / 考虑反手 / 实盘归因复盘（离场触发）** → 读取 [references/03-stop-review.md](./references/03-stop-review.md)
   - 1 分钟止损微复盘（假破 / 真破位合法反手 `0.8x–1.1x` / 情绪上头熔断）；
   - 每笔平仓后 1 行记入本地 Obsidian 实盘账本（`04-期货实盘与归因账本/实盘流水.csv`）并自动刷新 `_实盘归因总览.md`：
     `python3 ~/.agents/skills/futures-risk/scripts/risk.py log ...` ｜ `risk.py audit`
3. **调作战池 / 赚大钱提现 / 阶梯升档 / 蒙特卡洛压测（低频，月/季看一次）** → 读取 [references/01-gto-capital.md](./references/01-gto-capital.md)
   - `提现 + 收入 + 场外资产 + 场内分仓位 = GTO`
   - 压测脚本：`python3 ~/.agents/skills/futures-risk/scripts/risk.py sim ...`

## 通用底线（所有场景常驻）

- **严禁 AI 心算**仓位张数、加权有效盈亏比、强平缓冲或蒙特卡洛回撤，一律跑 `scripts/risk.py`。
- **严禁盘前凭空编造主观胜率**：`risk.py trade` 默认走纯几何硬门槛（不传 `--prob`）；仅当由 `superforecasting` 给出独立判断概率，或同类实盘攒满 30+ 笔测出真实胜率时，才可选传入 `--prob` 作参考。
- **阶梯 0 禁即时反手**：未解锁阶梯 1 前（`<30` 笔同策略守纪 `+EV` 且近 10 笔/近 30 天零违纪），止损后一律不允许 1 分钟即时反手，强制冷却至少 1 根主周期 K 线（4H）。
- **日/周硬熔断与关联红线**：当日连亏 2 笔或累计亏达 `-3%` 强制当日离屏停手；当周 `-6%` 暂停实盘；同向高相关敞口 `> 4%` 硬拒。
