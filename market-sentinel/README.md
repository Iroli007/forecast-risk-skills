# Market Sentinel（纯 Bark 零隐私轻量合约行情 & 实时快讯哨兵）

纯 Python 标准库实现，零 `pip install`，用 `cron` 定时运行（空闲内存 0 MB），**只需填一个 `BARK_KEY` 就能跑通**（无需 QQ 邮箱授权码、无需短信验证）。

> **数据源四层自动降级路由**：
> - **加密 (`BTC` / `ETH`)**：币安 U 本位合约 `fapi` → **OKX 永续合约 `SWAP`** → 币安现货镜像 `data-api.binance.vision`（仅白名单活跃币）→ Yahoo Finance；
> - **美股/股指永续 (`纳指QQQ` / `NVDA` / `ANT`)**：币安合约 `fapi` → **OKX 永续合约 `SWAP`** → *(跳过现货镜像，防撞已下架老币)* → Yahoo Finance；
> - **黄金 (`XAUUSD`)**：现价与 `price_alerts` 直取 **Swissquote 外汇/CFD 实时中间价**（波动率历史日 K 走 `GC=F`）；
> - **外汇/美元指数 (`DXY` / `USD/JPY`)**：Yahoo Finance。
> - 若 VPS 位于美国导致 `fapi` 返回 `451`，自动无感降级至 OKX 真永续合约与免封锁数据源，换到非美机房后自动切回币安合约优先。

## 1. 三个定时任务（状态文件按子命令独立隔离，零并发冲突）
- **`news`（每 2 分钟，`state_news.json`）**：实时抓取 **方程式新闻（BWEnews）** 公开 RSS，默认仅推送命中重点关键词的快讯（标题带 `重点 · 关键词`，点击直达原文，**绝不触发强响铃**，守护大周期专注力）。
- **`spike`（每 2 分钟，`state_spike.json`）**：盯币安合约 `BTCUSDT` / `ETHUSDT` / `PAXGUSDT`（15m/1h）与 `SPYUSDT` / `QQQUSDT` / `NVDAUSDT` / `ANTUSDT` / `DXY` / `USDJPY`（日内每 10 分钟）及单次价格位提醒。极端波动触发 **Bark `critical + call=1`（穿透静音/勿扰持续响铃叫醒）**，带冷却防轰炸。
- **`digest`（每天北京时间 08:30，`state_digest.json`）**：静默推一条 **Bark `RV14` 波动率晨报（`passive`）**，监控低波动安乐区连续天数与单日无抵抗阴跌极值。

## 2. 10 秒启用（只填一个 `BARK_KEY`）
1. iPhone App Store 免费装 **`Bark`**，允许通知并开启 **「重要警告」** 权限。
2. 复制 App 里的专属 Key（`https://api.day.app/XXXXXXX/` 中间的 `XXXXXXX`）。
3. SSH 上海外 VPS（可直连 `fapi.binance.com`）：
```bash
cp /opt/market-sentinel/.env.example /opt/market-sentinel/.env
nano /opt/market-sentinel/.env   # 只填 BARK_KEY=你的Key
chmod 600 /opt/market-sentinel/.env
python3 /opt/market-sentinel/sentinel.py test
```

## 3. 常用调节（改 `/opt/market-sentinel/config.json` 即刻生效）
- 想全量推送所有快讯（不局限于关键词过滤）：把 `"realtime_push_all": false` 改成 `true`。
- 调整极端波动阈值或新增监控合约：改 `crypto_spike` / `tradfi_spike` / `price_alerts`。
- 查看运行日志：`tail -n 30 /opt/market-sentinel/sentinel.log`
