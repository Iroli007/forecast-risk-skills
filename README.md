# 预测和风控 Skill 合集 (`forecast-risk-skills`)

> **架构总览与冻结宣言**：先读 [**`ARCHITECTURE.md`（v1.0 冻结版总图 + v2.0 灵感暂存区）**](./ARCHITECTURE.md)

一套面向个人交易者与独立思考者的 **AI Agent Skills**（兼容 Antigravity / Claude Code / Codex / Cursor 等 `SKILL.md` 规范），核心设计原则是**「判断归判断、应对归预案、下单靠物理与数学控险、零外部依赖（Python 3 标准库）」**。

---

## 包含的两个解耦 Skill

### 1. [`superforecasting`](./superforecasting/) — 纯认知概率判断与校准系统
只管**「判断」**（评估事件发生概率、贝叶斯赔率更新与长期校准），不与下单耦合：
- **贝叶斯赔率形式（Odds Form）**：用 `1.0x–1.2x` / `1.5x–2x` / `3x–5x+` 似然比取代拍脑袋线性加减；先合并因果绑死的同类项防重复计分，再连乘 2–3 个独立维度变量；
- **Obsidian 单源零双写账本**：精简 15 字段纯结构化 YAML + 通用笔记模板 [`_模板-超预测标准.md`](./superforecasting/templates/_模板-超预测标准.md)；
- **确定性引擎 [`calc.py`](./superforecasting/scripts/calc.py)**：
  - `bayes`：贝叶斯赔率连乘与公平赔率比计算；
  - `update` / `settle`：原子更新当前概率与更新记录、自动计算并回填双轨 Brier（初始 + 时间加权），并重建 `_账本总览.md`；
  - `sync` / `calibrate`：YAML 健壮校验、按类型拆分 Brier、动态更新技能分（`初始 - 时权 Brier`）、按主题簇等权去重、按对照锚来源分池计算 Day-0 静态 BSS、50%–100% 置信度折叠校准桶。

### 2. [`futures-risk`](./futures-risk/) — 纯期货/永续合约三模块风控系统
只管**「期货与永续合约下单风控与执行归因」**（零预测市场、不买现货、严禁盘前凭空编造主观胜率），按使用频率拆成三个按需加载模块：
- **[模块 1 · GTO 资金层](./futures-risk/references/01-gto-capital.md)**（低频）：存量场外安全池 + 流量年净储蓄 + 阶梯 0/1 升级锁 + `+50%/+100%` 高水位单向提现 + 蒙特卡洛仓位回撤压测；
- **[模块 2 · 单笔下单层](./futures-risk/references/02-order-control.md)**（高频，极简 4 参热路径）：`结构 ↔ 有效盈亏比 (≥2.0:1，含 --tp1 分批加权折算)`、`风险敞口 + ATR 波动率 → 仓位大小 → 推含费保本`、负资费防放仓保护、强平防穿仓缓冲、同向关联敞口 `>4%` 硬拒；
- **[模块 3 · 止损复盘与执行归因层](./futures-risk/references/03-stop-review.md)**（离场触发）：阶梯 0 禁即时反手（冷却至少 1 根 4H）、阶梯 1+ 先 `log` 后启用合法反手（锁定原单 `0.8x–1.1x`），配合极简书面计划与心态复盘卡 [`_模板-交易复盘单.md`](./futures-risk/templates/_模板-交易复盘单.md) + CSV 流水（含开单来源双标）自动归因；
- **确定性引擎 [`risk.py`](./futures-risk/scripts/risk.py)**：
  - `trade`：纯几何/TP1 分批加权盈亏比闸门、ATR 抗噪与 `3×ATR` 动态杠杆参考、负资费止损侧保护、强平缓冲与同向敞口 `>4%` 硬拒、阶梯 0/1 统一校验与 A+ 72h 冷却、阶梯 1+ 反手 `0.8x–1.1x` 边界校验；
  - `sim`：5,000 平行宇宙蒙特卡洛最大回撤、连亏与腰斩压力测试；
  - `log` / `audit`：极简 CSV 流水记账（含 `--source` 开单来源）+ 自动生成 `_实盘归因总览.md`（理论复利净值/最大回撤、守纪单 vs 违纪单对比、胜率 95% Wilson 置信区间、按策略标签/开单来源/执行漏水标签归因、Regime 磨损预警与阶梯升级进度）。

---

## 快速安装与使用

### 1. 复制到你的 Agent Skills 目录
```bash
cp -r superforecasting futures-risk ~/.agents/skills/
```

### 2. 配置你的本地 Obsidian 账本目录（可选）
脚本默认读写 `~/ObsidianVault/02-预测与校准账本` 与 `~/ObsidianVault/04-期货实盘与归因账本`，你也可以通过环境变量指定自定义路径：
```bash
export SUPERFORECAST_LEDGER_DIR="/path/to/your/ObsidianVault/02-预测与校准账本"
export FUTURES_JOURNAL_DIR="/path/to/your/ObsidianVault/04-期货实盘与归因账本"
```
如使用超预测模板，将 `superforecasting/templates/_模板-超预测标准.md` 复制到你的账本目录即可。

### 3. 运行内置自测验证（零外部依赖，Python 3.10+）
```bash
python3 superforecasting/scripts/calc.py test
python3 futures-risk/scripts/risk.py test
```

## License

MIT
