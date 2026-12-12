# -*- coding: utf-8 -*-
"""KDJ 死叉监控 + Bark 推送（60分钟K + 日K）

======================================================================
功能
======================================================================
常驻循环（每20分钟一轮）遍历指定个股，检测：
  1. 60分钟K线 KDJ(9,3,3) 是否出现死叉（K下穿D）
  2. 日K线    KDJ(9,3,3) 是否出现死叉
出现死叉则通过 Bark 推送到 iPhone，文本如：
  「江淮汽车 出现60分钟KDJ死叉（高位 K:82.3→78.1），注意止损」

======================================================================
核心机制（必读）
======================================================================
1. 只看「已收盘定型」的K线做KDJ，剔除最后一根未收盘K线。
   否则盘中未定型收盘价会让KDJ反复跳动，同一根K线反复推送假信号。
2. 同一波死叉只推送一次（去重）：死叉推送后 armed=False，
   直到重新出现金叉（K上穿D）才再次武装。状态持久化到 signal_state.json。
   ——不用参考代码里的时间戳冷却(20分钟)，因为60分钟死叉状态会持续好几小时，
     冷却到期会重复推送多次；armed标志精准实现「同一波下跌只推一次」。
3. 死叉位置分级（用于推送文案）：高位(>80) / 中位(50-80) / 低位(20-50) /
   超卖(<20)默认过滤不推（空头陷阱，多半快反弹）。铃声目前统一用 BARK_SOUND。
4. 多周期共振：同一只票 60分钟 + 日K 同时死叉 → 推送加 ⚠️ 标记。

======================================================================
数据源
======================================================================
新浪 getKLineData 接口（轻量、限流宽松、零依赖，只需 requests）：
  scale=60  → 60分钟K线（一天4根：10:30/11:30/14:00/15:00 收盘）
  scale=240 → 日K线（一天1根：15:00收盘）
返回 JSON：[{day,open,high,low,close,volume}, ...]，值均为字符串。
注：仅支持A股(sh/sz)；美股KDJ需另接数据源(雪球/Yahoo)，暂未支持。

======================================================================
运行方式（对齐 stock_watch.py 风格：常驻 while True + sleep）
======================================================================
依赖：pip install requests
环境变量：export BARK_KEY=你的BarkKey   （Windows: set BARK_KEY=xxx）

三种跑法：
  0) 测试推送（验证铃声）：python kdj_alert.py --test
     → 绕开死叉判断，发一条带当前 BARK_SOUND 的测试通知，听铃声对不对。需设 BARK_KEY。
  1) 常驻（推荐，同参考代码）：python kdj_alert.py
     → while True 每隔 SCAN_INTERVAL_SEC(默认1200秒=20分钟) 跑一轮，单次异常不中断循环。
     Linux 服务器：nohup python3 kdj_alert.py >> /data/stock-kdj-alert/kdj_alert.log 2>&1 &
  2) 只跑一轮（调试/cron模式）：python kdj_alert.py --once
     → 受交易时段限制，跑完即退出。可配 cron: */20 9-15 * * 1-5 python3 kdj_alert.py --once
  3) 强制跑一轮（盘外验证）：python kdj_alert.py --force
     → 跳过交易时段判断，BARK_KEY未设则DRY RUN只打印。

未设置 BARK_KEY 时自动 DRY RUN：只打印每只票KDJ值与死叉判断，不推送。
首次配置后建议先 --force 空跑验证：python kdj_alert.py --force

======================================================================
参考
======================================================================
运行模式/Bark调用参考 stock_watch.py；KDJ(9,3,3) 口径同 stock-analysis-system/tdx.py
（RSV=(C-LLV)/(HHV-LLV)*100, K=SMA(RSV,3,1), D=SMA(K,3,1), J=3K-2D）。
"""
import os
import sys
import json
import time
import traceback
import urllib.parse
from datetime import datetime

import requests

# Windows 控制台默认 GBK，打印含 emoji（📉⚠️🔔）的推送标题会 UnicodeEncodeError 崩溃，
# 统一把标准输出重配为 UTF-8（Python 3.7+）。Linux/Mac 本就是 UTF-8，无副作用。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ===================== 配置（用户自维护）=====================

# Bark Key（从 https://bark.day.app App 获取）；未设置则 DRY RUN
BARK_KEY = os.environ.get("BARK_KEY")

# 监控股票列表。code 为6位纯数字，内部自动转 sh/sz 前缀。（仅支持A股）
STOCK_LIST = [
    {"code": "600418", "name": "江淮汽车"},
    {"code": "603236", "name": "移远通信"},
    {"code": "002636", "name": "金安国纪"},
]

# K线周期：scale=新浪接口参数（60=60分钟, 240=日K），key=状态存储键名，label=推送文案
PERIODS = [
    {"key": "60min", "scale": 60,  "label": "60分钟"},
    {"key": "daily", "scale": 240, "label": "日K"},
]

# 扫描间隔（秒）。常驻模式每轮间隔，默认20分钟（对应用户需求"每隔20分钟"）
SCAN_INTERVAL_SEC = 1200
# 拉取每只票之间的间隔（秒），新浪限流宽松，1.5s 足够稳妥
SLEEP_SEC = 1.5
# 每个周期拉取的K线根数（KDJ(9,3,3) 需 ≥9 栯，取30根有余量）
KLINE_DATALen = 30
# 死叉位置过滤：K值低于此值（超卖区）不推送，避免空头陷阱骚扰
FILTER_K_BELOW = 20.0

# Bark 铃声（统一用一个声音；日后想按死叉位置分级，改 classify_cross 返回值即可）
# multiwayinvitation 为 Bark 内置声音（App 声音列表可见）
BARK_SOUND = "multiwayinvitation"

# 状态持久化文件（去重：记录每只票每个周期的 armed 标志）
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "signal_state.json")

# ===================== 数据获取 =====================

SINA_KLINE_URL = ("https://money.finance.sina.com.cn/quotes_service/api/"
                  "json_v2.php/CN_MarketData.getKLineData")
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120 Safari/537.36",
    "Referer": "https://finance.sina.com.cn",
}


def to_sina_symbol(code: str) -> str:
    """6位代码 → 新浪带前缀符号。6/9开头→sh，0/3开头→sz，其余提示不支持。"""
    c = str(code).strip()
    if c.startswith(("600", "601", "603", "605", "688", "689", "9")):
        return "sh" + c
    if c.startswith(("000", "001", "002", "003", "300", "301")):
        return "sz" + c
    raise ValueError(f"无法识别代码 {c} 的市场前缀（北交所8/4开头新浪K线不支持）")


def get_kline_sina(symbol: str, scale: int, datalen: int = 30, retries: int = 3):
    """新浪K线接口取数。返回 list[dict]：{day,open,high,low,close,volume}（值已转float）。

    scale: 60=60分钟K, 240=日K, 30/15=对应分钟K。
    新浪HTTPS偶发 SSL EOF 断连，加重试（递增等待）。
    """
    params = {"symbol": symbol, "scale": scale, "ma": "no", "datalen": datalen}
    text = None
    for attempt in range(retries):
        try:
            resp = requests.get(SINA_KLINE_URL, params=params, headers=SINA_HEADERS, timeout=10)
            resp.raise_for_status()
            text = resp.text.strip()
            break
        except Exception as e:
            if attempt < retries - 1:
                print(f"  [{symbol}] 取数失败(第{attempt+1}次): {type(e).__name__}，{attempt+1}s后重试")
                time.sleep(attempt + 1)
            else:
                print(f"  [{symbol}] 取数失败(已重试{retries}次): {type(e).__name__}: {str(e)[:120]}")
                return []
    if not text:
        return []
    try:
        rows = json.loads(text)
    except Exception:
        # 兜底：新浪偶尔返回 JS 字面量，安全 eval（仅字面量，不含函数调用）
        try:
            rows = eval(text, {"__builtins__": {}}, {})
        except Exception:
            print(f"  [{symbol}] K线解析失败: {text[:120]}")
            return []
    out = []
    for r in rows:
        try:
            out.append({
                "day": r["day"],
                "open": float(r["open"]), "high": float(r["high"]),
                "low": float(r["low"]), "close": float(r["close"]),
                "volume": float(r.get("volume", 0)),
            })
        except (KeyError, ValueError, TypeError):
            continue
    return out


def drop_unclosed_bar(bars):
    """剔除最后一根未收盘K线：其 day（收盘时刻）> 当前时间 → 未定型，去掉。"""
    if not bars:
        return bars
    try:
        last_day = datetime.strptime(bars[-1]["day"], "%Y-%m-%d %H:%M:%S")
    except (ValueError, KeyError):
        return bars[:-1]  # 解析不了就保守剔除最后一根（宁可漏推也不推假信号）
    if last_day > datetime.now():
        return bars[:-1]
    return bars


def get_cn_realtime_ohlc(code):
    """新浪实时行情取今天开/高/低/收（hq.sinajs.cn，GBK编码）。
    15:00收盘后 current(data[3]) 即今日收盘价。返回 {open,high,low,close} 或 None。
    """
    try:
        sym = to_sina_symbol(code)
    except ValueError:
        return None
    url = f"https://hq.sinajs.cn/list={sym}"
    try:
        resp = requests.get(url, headers=SINA_HEADERS, timeout=8)
        resp.encoding = "gbk"
        parts = resp.text.split('"')
        if len(parts) < 2:
            return None
        data = parts[1].split(",")
        if len(data) < 6:
            return None
        return {"open": float(data[1]), "high": float(data[4]),
                "low": float(data[5]), "close": float(data[3])}
    except Exception as e:
        print(f"  [{code}] 实时行情取数失败: {e}")
        return None


def maybe_append_today_daily(bars, code):
    """日K补丁：新浪日K(scale=240)当天不更新，15:00收盘后用实时价拼今天日K到序列末尾。
    盘中(<15:00)不拼（避免未定型价引入假信号）；最后一根已是今天则不重复拼。
    拼接的今天K线 day="今天 15:00:00"，drop_unclosed_bar 不会误删（now>15:00已收盘）。
    """
    if not bars:
        return bars
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    if bars[-1]["day"].startswith(today_str):
        return bars  # 新浪已更新今天日K，无需拼
    if now.hour < 15:
        return bars  # 盘中/盘前，今天日K未定型，不拼
    rt = get_cn_realtime_ohlc(code)
    if not rt:
        return bars
    bars.append({
        "day": f"{today_str} 15:00:00",
        "open": rt["open"], "high": rt["high"],
        "low": rt["low"], "close": rt["close"],
        "volume": 0.0,
    })
    return bars


# ===================== KDJ(9,3,3) — 通达信口径，纯list实现 =====================

def calc_kdj(highs, lows, closes, n=9, m1=3, m2=3):
    """KDJ(9,3,3)。返回 (k_list, d_list, j_list)，长度同输入。

    RSV=(C-LLV(L,n))/(HHV(H,n)-LLV(L,n))*100
    K=SMA(RSV,m1,1)=((m1-1)*K_prev+RSV)/m1    （Wilder平滑，等价 ewm alpha=1/m1）
    D=SMA(K,m2,1)=((m2-1)*D_prev+K)/m2
    J=3K-2D
    K/D 初值取 50（同 stock-analysis-system/modules/analysis.py:_kdj）。
    """
    k_prev = 50.0
    d_prev = 50.0
    k_list, d_list, j_list = [], [], []
    m = len(closes)
    for i in range(m):
        if i < n - 1:
            k_list.append(k_prev)
            d_list.append(d_prev)
            j_list.append(3 * k_prev - 2 * d_prev)
            continue
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        if hh > ll:
            rsv = (closes[i] - ll) / (hh - ll) * 100.0
        else:
            rsv = 50.0  # 区间无波幅（一字板等），RSV 取中值
        k_prev = (m1 - 1) / m1 * k_prev + 1.0 / m1 * rsv
        d_prev = (m2 - 1) / m2 * d_prev + 1.0 / m2 * k_prev
        j = 3 * k_prev - 2 * d_prev
        k_list.append(k_prev)
        d_list.append(d_prev)
        j_list.append(j)
    return k_list, d_list, j_list


def is_death_cross(k, d):
    """K下穿D（死叉）：上一根 K>=D 且当前根 K<D。针对最后两根已收盘K线。"""
    return len(k) >= 2 and k[-2] >= d[-2] and k[-1] < d[-1]


def is_golden_cross(k, d):
    """K上穿D（金叉）：上一根 K<=D 且当前根 K>D。"""
    return len(k) >= 2 and k[-2] <= d[-2] and k[-1] > d[-1]


# ===================== 死叉位置分级 =====================

def classify_cross(k_val):
    """按死叉时K值所处区间分级。返回 (级别文案, Bark铃声)。

    >80 高位（强信号，顶部反转概率高）
    50-80 中位（趋势中继）
    20-50 低位（弱信号）
    <20 超卖区 → 调用方应已过滤，不推

    铃声目前统一用 BARK_SOUND；如需分级（如高位换急促铃声），在此改返回值即可。
    """
    if k_val > 80:
        return ("高位", BARK_SOUND)
    if k_val >= 50:
        return ("中位", BARK_SOUND)
    return ("低位", BARK_SOUND)


# ===================== 去重状态持久化 =====================

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"状态文件读取失败（将重建）: {e}")
    return {}


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"状态文件写入失败: {e}")


# ===================== Bark 推送（GET风格，对齐 stock_watch.py）=====================

def send_bark(title, body, sound=BARK_SOUND, level="timeSensitive", group="炒股提醒", ttl=86400):
    """Bark GET 推送。title/body 做 URL 编码（比直接拼中文更稳）。

    level=timeSensitive 使专注模式下也能弹出（重要提醒）；ttl=86400 服务端保留24小时。
    """
    if not BARK_KEY:
        print(f"[DRY RUN] {title} | {body}")
        return
    t = urllib.parse.quote(title, safe="")
    b = urllib.parse.quote(body, safe="")
    g = urllib.parse.quote(group, safe="")
    url = (f"https://api.day.app/{BARK_KEY}/{t}/{b}"
           f"?group={g}&sound={sound}&level={level}&ttl={ttl}")
    try:
        resp = requests.get(url, timeout=10)
        print(f"[BARK SENT] {title} | {body} | 返回:{resp.text[:80]}")
    except Exception as e:
        print(f"Bark推送异常: {e}")


# ===================== 交易时段判断（A股）=====================

def is_run_time(now: datetime) -> bool:
    """是否在A股交易时段内。周末跳过；工作日 9:25~11:30 / 13:00~15:10
    （午休11:30-13:00不跑；15:00收盘后留10分钟检测日K死叉）。"""
    if now.weekday() >= 5:  # 5=周六, 6=周日
        return False
    t = now.hour * 60 + now.minute
    return (9 * 60 + 25 <= t <= 11 * 60 + 30) or (13 * 60 <= t <= 15 * 60 + 10)


# ===================== 单只票检查 =====================

def check_stock(stock, state):
    """检查一只票的所有周期。扫描自上次检查以来新增的已收盘K线，逐根判断死叉/金叉，
    避免漏检中间发生的死叉（如10:30死叉、脚本11:30后才跑导致最后一根已不满足死叉条件）。
    首次运行(last_day=None)只看最后一根，不回溯历史死叉；之后每次扫描 last_day 之后所有新增K线。
    armed 去重：死叉推送后 armed=False，直到金叉才复位，同一波下跌只推一次。
    """
    code = stock["code"]
    name = stock["name"]
    try:
        sym = to_sina_symbol(code)
    except ValueError as e:
        print(f"  {name} 跳过: {e}")
        return []

    alerts = []
    cross_flags = {}  # period_key -> (k_val, day_str)（用于共振判断）

    for p in PERIODS:
        bars = get_kline_sina(sym, scale=p["scale"], datalen=KLINE_DATALen)
        if p["scale"] == 240:  # 日K补丁：新浪日K当天不更新，15:00后用实时价拼今天
            bars = maybe_append_today_daily(bars, code)
        if len(bars) < 10:
            print(f"  {name} {p['label']}K线不足({len(bars)}根)，跳过")
            continue
        bars = drop_unclosed_bar(bars)
        if len(bars) < 10:
            print(f"  {name} {p['label']}已收盘K线不足，跳过")
            continue

        highs = [b["high"] for b in bars]
        lows = [b["low"] for b in bars]
        closes = [b["close"] for b in bars]
        k, d, j = calc_kdj(highs, lows, closes)

        st = state.setdefault(sym, {}).setdefault(p["key"], {"armed": True, "last_day": None})
        last_day = st.get("last_day")

        # 确定扫描起始索引：last_day 之后第一根（至少从1开始，需前一根做对比）
        if last_day is None:
            start = max(1, len(bars) - 1)   # 首次只看最后一根，不回溯历史死叉
        else:
            start = 1
            for i, b in enumerate(bars):
                if b["day"] > last_day:
                    start = i
                    break
            else:
                start = len(bars)           # 无新K线
            start = max(1, start)

        # 扫描新增K线，逐根更新 armed，找死叉（取最近一次 armed 时的死叉）
        found_death = None
        for i in range(start, len(bars)):
            ki_prev, di_prev, ki, di = k[i - 1], d[i - 1], k[i], d[i]
            day_i = bars[i]["day"]
            if ki_prev <= di_prev and ki > di:           # 金叉（K上穿D）→ 重新武装
                if not st["armed"]:
                    print(f"  {name} {p['label']} 金叉 @ {day_i}，重新武装")
                st["armed"] = True
            elif ki_prev >= di_prev and ki < di:         # 死叉（K下穿D）
                if st["armed"]:
                    if ki >= FILTER_K_BELOW:
                        found_death = (ki, day_i)
                    else:
                        print(f"  {name} {p['label']} 死叉@{day_i} K={ki:.1f}<{FILTER_K_BELOW}（超卖区，过滤）")
                st["armed"] = False  # 死叉发生即解除武装（无论推送/过滤/首次）

        st["last_day"] = bars[-1]["day"]

        # 打印最新一根KDJ状态
        k_cur, d_cur, j_cur = k[-1], d[-1], j[-1]
        k_prev, d_prev = k[-2], d[-2]
        latest = ("死叉" if (k_prev >= d_prev and k_cur < d_cur) else
                  "金叉" if (k_prev <= d_prev and k_cur > d_cur) else "—")
        print(f"  {name} {p['label']}: K={k_cur:.1f} D={d_cur:.1f} J={j_cur:.1f} "
              f"(昨K={k_prev:.1f} D={d_prev:.1f}) → {latest}"
              + ("" if st["armed"] else " [已推送待金叉复位]"))

        if found_death:
            cross_flags[p["key"]] = found_death

    # 触发推送：每个周期独立推一条；两周期都死叉且日期相差≤2天才算共振（加⚠️）
    def _day_of(s):
        try:
            return datetime.strptime(s.split()[0], "%Y-%m-%d")
        except Exception:
            return None
    days = {pk: _day_of(v[1]) for pk, v in cross_flags.items()}
    resonance = (len(cross_flags) >= 2 and all(days.values())
                 and (max(days.values()) - min(days.values())).days <= 2)

    for p in PERIODS:
        if p["key"] not in cross_flags:
            continue
        k_val, day = cross_flags[p["key"]]
        pos, sound = classify_cross(k_val)
        if resonance:
            title = f"⚠️{name} 多周期KDJ死叉"
            body = (f"{name} 60分钟与日K KDJ双周期死叉（共振，卖出信号强）\n"
                    f"{p['label']}级 @ {day} K={k_val:.1f}（{pos}）\n注意止损")
            sound = BARK_SOUND
        else:
            title = f"📉{name} {p['label']}KDJ死叉"
            body = (f"{name} 出现{p['label']}级别KDJ死叉（{pos} K:{k_val:.1f}）@ {day}\n注意止损")
        send_bark(title, body, sound=sound)
        # armed 已在扫描时置 False，无需重复
        alerts.append({"period": p["key"], "k": k_val, "day": day, "pos": pos})
    return alerts


# ===================== 主流程 =====================

def main(force=False):
    """单轮扫描。force=True 时跳过交易时段判断。"""
    now = datetime.now()
    print(f"\n======== KDJ监控 {now.strftime('%Y-%m-%d %H:%M:%S')} "
          f"{'[DRY RUN]' if not BARK_KEY else ''}{' [FORCE]' if force else ''} ========")
    if not BARK_KEY:
        print("未设置 BARK_KEY，本轮仅打印不推送。")
    if not force and not is_run_time(now):
        print(f"非运行时段（周末或盘外），跳过。")
        return

    state = load_state()
    for stock in STOCK_LIST:
        try:
            check_stock(stock, state)
        except Exception as e:
            print(f"  {stock.get('name', stock.get('code'))} 检查异常: {e}")
            traceback.print_exc()
        time.sleep(SLEEP_SEC)
    save_state(state)
    print(f"======== 本轮完成 ========")


def run_loop():
    """常驻循环：每 SCAN_INTERVAL_SEC 秒跑一轮，单轮异常不中断。"""
    print(f"KDJ监控常驻启动，每 {SCAN_INTERVAL_SEC} 秒扫描一轮。Ctrl+C 停止。")
    while True:
        try:
            main()
        except KeyboardInterrupt:
            print("\n收到退出信号，停止。")
            break
        except Exception as e:
            print(f"本轮未捕获异常（不中断循环）: {e}")
            traceback.print_exc()
        time.sleep(SCAN_INTERVAL_SEC)


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--test" in args:
        # 测试推送：发一条带当前 BARK_SOUND 的通知，绕开死叉判断，用于验证铃声是否生效
        send_bark("🔔 Bark铃声测试",
                  f"当前铃声 = {BARK_SOUND}\n收到此条说明推送链路正常，请确认响的是不是 multiwayinvitation。")
    elif "--force" in args:
        main(force=True)          # 强制跑一轮（盘外验证），跑完退出
    elif "--once" in args:
        main(force=False)         # 跑一轮（受时段限制），跑完退出（cron模式）
    else:
        run_loop()                # 常驻循环（默认，同 stock_watch.py 风格）
