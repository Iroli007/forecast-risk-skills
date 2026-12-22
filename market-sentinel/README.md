# Market Sentinel（纯 Bark 零隐私轻量行情 & 实时快讯哨兵）

纯 Python 标准库实现，零 `pip install`，用 `cron` 定时运行（空闲内存 0 MB），**只需填一个 `BARK_KEY` 就能跑通**（无需 QQ 邮箱授权码、无需短信验证）。

## 1. 三个定时任务（全部免 VPN 直达 iPhone）
- **`news`（每 2 分钟）**：实时抓取 **方程式新闻（BWEnews）** 公开 RSS，新消息立即推 **Bark 普通通知**（命中重点关键词标题带 `【重点:...】`，点击通知直接打开原文，**绝不触发强响铃**）。
- **`spike`（每 2 分钟）**：盯 `BTC` / `ETH` / `黄金 PAXG`（15m/1h）与 `DXY` / `USDJPY` / `SPY` / `QQQ`（日内每 10 分钟）。1011 级极端波动触发 **Bark `critical + call=1`（穿透静音/勿扰持续响铃叫醒）**，带冷却防轰炸。
- **`digest`（每天北京时间 08:30）**：静默推一条 **Bark 波动率晨报（`passive`）**，监控低波动安乐区连续天数。

## 2. 10 秒启用（只填一个 `BARK_KEY`）
1. iPhone App Store 免费装 **`Bark`**，允许通知并开启 **「重要警告」** 权限。
2. 复制 App 里的专属 Key（`https://api.day.app/XXXXXXX/` 中间的 `XXXXXXX`）。
3. SSH 上 VPS：
```bash
cp /opt/market-sentinel/.env.example /opt/market-sentinel/.env
nano /opt/market-sentinel/.env   # 只填 BARK_KEY=你的Key
chmod 600 /opt/market-sentinel/.env
python3 /opt/market-sentinel/sentinel.py test
```

## 3. 常用调节（改 `/opt/market-sentinel/config.json` 即刻生效）
- 只想推含关键词的快讯（觉得全推太吵时）：把 `"realtime_push_all": true` 改成 `false`。
- 调整极端波动阈值或新增监控币种：改 `crypto_spike` / `tradfi_spike`。
- 查看运行日志：`tail -n 30 /opt/market-sentinel/sentinel.log`
