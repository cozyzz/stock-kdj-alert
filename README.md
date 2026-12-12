# KDJ 死叉监控 + Bark 推送

监控指定 A 股的 **60分钟K + 日K KDJ(9,3,3) 死叉**，出现死叉通过 Bark 推送到 iPhone。
文本如：「📉山东威达 日KKDJ死叉（高位 K:87.0）@ 2026-12-07，注意止损」

## 依赖

```bash
pip install requests
```

## 配置

1. **BARK_KEY**：从 [Bark App](https://bark.day.app) 获取，设为环境变量。
2. **STOCK_LIST**：编辑 `kdj_alert.py` 顶部的 `STOCK_LIST`，加你要监控的票（6位代码，仅A股）。
3. **可调参数**：`SCAN_INTERVAL_SEC`（扫描间隔，默认1200秒=20分钟）、`FILTER_K_BELOW`（超卖区过滤，默认20）、`PERIODS`（监控周期）。

## 运行

```bash
# 测试推送（验证铃声是否生效，需设 BARK_KEY）
python kdj_alert.py --test

# 常驻（默认，每20分钟一轮，同 while True+sleep 风格）
python kdj_alert.py

# 调试：强制跑一轮，盘外也能测，未设BARK_KEY则DRY RUN只打印
python kdj_alert.py --force

# cron模式：跑一轮退出（受交易时段限制）
python kdj_alert.py --once
```

## 部署到 Linux 服务器

```bash
# 1. 持久化 BARK_KEY（别用临时 export，重启会丢）
echo 'export BARK_KEY=你的key' >> ~/.bashrc
source ~/.bashrc

# 2. 常驻跑
nohup python3 kdj_alert.py >> /data/stock-kdj-alert/kdj_alert.log 2>&1 &

# 3. 看日志
tail -f /data/stock-kdj-alert/kdj_alert.log
```

或用 systemd service 更稳（`Environment=BARK_KEY=xxx` + `ExecStart=python3 kdj_alert.py`）。

## 核心机制

| 机制 | 说明 |
|---|---|
| 只看已收盘K线 | `drop_unclosed_bar` 剔除最后一根未收盘K线，盘中穿过不算死叉（以收盘值为准） |
| 扫描补检 | 记 `last_day`，扫描自上次以来所有新增K线逐根判断，避免漏检中间死叉（如10:30死叉、脚本11:30后才跑） |
| armed 去重 | 死叉推一次→armed False→金叉才复位，同一波下跌只推一次 |
| 死叉位置分级 | 文案标 高位(>80)/中位(50-80)/低位(20-50)，K<20超卖区过滤不推；铃声统一用 `BARK_SOUND`（默认 multiwayinvitation，改顶部常量即可） |
| 多周期共振 | 60分钟+日K死叉且日期≤2天加⚠️（>2天各自独立推） |
| 日K补丁 | 新浪日K当天不更新，15:00收盘后用实时价拼今天日K，当天就能检测日K死叉 |

## 数据源

新浪 `getKLineData` 接口（免费、无需Key、零依赖只 requests）：
- `scale=60` → 60分钟K线
- `scale=240` → 日K线
- 实时行情用 `hq.sinajs.cn`（日K补丁拼接今天收盘价）
- 取数偶发限流已加重试3次；规模≤30只票新浪承受得住

## KDJ 算法（通达信口径 9,3,3）

```
RSV = (C - LLV(L,9)) / (HHV(H,9) - LLV(L,9)) * 100
K   = SMA(RSV, 3, 1) = 2/3·K昨 + 1/3·RSV
D   = SMA(K, 3, 1)   = 2/3·D昨 + 1/3·K
J   = 3K - 2D
死叉 = 前根 K≥D 且 当根 K<D（以收盘值为准）
```

## 死叉判定标准（对齐用户给的定义）

- 前一根收盘 K≥D，当根收盘 K<D
- 以收盘值为准，盘中短暂穿过不算
- 只看 K 下穿 D 这一条（J 不参与判定）
- 80以上高位死叉卖出价值高 / 50中性 / 20低位弱势延续 / 纠缠反复降权（armed去重缓解）
