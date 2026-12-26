# 预测和风控 Skill 合集 (`forecast-risk-skills`)

> **架构总览与冻结宣言**：先读 [**`ARCHITECTURE.md`（v1.1 双账户分轨对齐版 + v2.0 灵感暂存区）**](./ARCHITECTURE.md)

一套面向个人交易者与独立思考者的 **AI Agent Skills**（兼容 Antigravity / Claude Code / Codex / Cursor 等 `SKILL.md` 规范），核心设计原则是**「判断归判断、执行分双轨、下单靠物理与数学控险、零外部依赖（Python 3 标准库）」**。

---

## 包含的两个解耦 Skill

### 1. [`superforecasting`](./superforecasting/) — 纯认知概率判断与校准系统
只管**「判断」**（评估事件发生概率、贝叶斯赔率更新与长期校准），不与下单耦合：
- **贝叶斯赔率形式（Odds Form）**：用 `1.0x–1.2x` / `1.5x–2x` / `3x–5x+` 似然比取代拍脑袋线性加减；先合并因果绑死的同类项防重复计分，再连乘 2–3 个独立维度变量；
- **Obsidian 单源零双写账本**：精简 15 字段纯结构化 YAML + 通用笔记模板 [`_模板-超预测标准.md`](./superforecasting/templates/_模板-超预测标准.md)；
- **确定性引擎 [`calc.py`](./superforecasting/scripts/calc.py)**：`bayes` / `update` / `settle` / `sync` / `calibrate` 全闭环。

### 2. [`futures-risk`](./futures-risk/) — 纯期货/永续合约三模块风控系统（双账户独立分账版）
只管**「期货与永续合约下单风控、双账户隔离与执行归因」**（零预测市场、不买现货、严禁盘前凭空编造主观胜率），按使用频率拆成三个按需加载模块：
- **[模块 1 · GTO 资金层](./futures-risk/references/01-gto-capital.md)**（低频）：`0A` 翻倍抽半利按真实余额重算 `1R`、回撤 `≥20%` 不提现按余额 `3%` 缩档 → `0B/1/2` 池 1 统一基准 `20%`（短/长 `10/10 → 6/14 → 3–4/16–17`）、波段峰值回撤 `≥20%` 衰竭止盈 + `45%→28%` 防爆锁 + 低谷 `-20%` 提出散心退级 + **低谷期绝不充钱**（配套 [`ledger.py`](./futures-risk/scripts/ledger.py)）；
- **[模块 2 · 单笔下单层](./futures-risk/references/02-order-control.md)**（高频）：`--horizon` 代码级必填路由独立账本（`实盘流水-短线4H.csv` / `实盘流水-长线趋势.csv`）；`有效盈亏比 ≥ 2.0:1`（一进一出，不含 TP1 分批）、短线内置 `1/3` 逐仓保证金与 `BTC≤10x / 山寨≤5x` 自动截断、ATR 抗噪与 `3×ATR` 动态杠杆参考、负资费保护、强平缓冲、合并同向敞口 `>4%` 硬拒；
- **[模块 3 · 止损复盘与执行归因层](./futures-risk/references/03-stop-review.md)**（离场触发）：单账户独立硬熔断（连损 3 次 / 24h `-3R` / 单日回撤 `≥10%` / 反手双损 → 休 24h；7d `-6R` 停本周）；大回撤分轨：短线 `100` 单或本轮 `-30%` 触发复盘降级并跑 `risk.py reset` 重置回撤归 `0%`，长线破 `-20%` 强制冷静 `7–14` 天后进入 `≤1%` 水下砍半爬坑模式（爬回 `-10%` 内恢复 `2%`）；短线满 `100` 单 / 长线满 `30` 单守纪 `+EV` 解锁阶梯 1 与合法反手（`0.8x–1.1x`）；
- **确定性引擎 [`risk.py`](./futures-risk/scripts/risk.py)**：`trade` / `sim` / `log` / `reset` / `audit`（默认刷新双账户分表与统一总入口 `_实盘归因总览.md`）。

---

## 配套独立工具（非 Skill）

### 3. [`market-sentinel`](./market-sentinel/) — 纯 Bark 零依赖 VPS 合约行情与快讯哨兵
独立于两个 Skill 的轻量级 `cron` 守护脚本（纯 Python 标准库，零 `pip install`，**只需填一个 `BARK_KEY` 即可推送至 iPhone**；所有行情**优先拉取币安 U 本位永续合约 `fapi`**，自动级联回退 OKX USDT-SWAP / Vision / Yahoo Finance，黄金对接 Swissquote XAUUSD 现货报价）：
- **`news`（每 2 分钟）**：实时抓取 BWEnews 公开 RSS，黑名单过滤噪音后直推原文链接；
- **`spike`（每 2 分钟）**：极端急涨急跌强提醒（按需开关）+ 定点水平支撑/阻力位提醒（`price_alerts`）；
- **`digest`（每天 08:30）**：静默推送 `RV14` 近半年波动率分位晨报 + `≥17/24` 阴线极值与大实体日检测。

## 快速安装与验证

```bash
cp -r superforecasting futures-risk ~/.agents/skills/
export SUPERFORECAST_LEDGER_DIR="/path/to/your/ObsidianVault/02-预测与校准账本"
export FUTURES_JOURNAL_DIR="/path/to/your/ObsidianVault/04-期货实盘与归因账本"

python3 superforecasting/scripts/calc.py test
python3 futures-risk/scripts/risk.py test
python3 futures-risk/scripts/ledger.py test
```

## License

MIT
