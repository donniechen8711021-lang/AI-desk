#!/usr/bin/env python3
"""更新 data/data.json(我的股票工作台)。只用標準函式庫。

資料:
  - 持股日K(Yahoo chart,上市 .TW、上櫃 .TWO 自動判斷)
  - 三大法人買賣超(證交所 T86 / 櫃買中心),單位:張,只補缺的日期
  - 河流圖原料:每月最後一個交易日的本益比、股價淨值比、殖利率(證交所 BWIBBU_d / 櫃買),只補缺的月份
  - 個股新聞、全球新聞(Google News RSS),全球新聞附關鍵字規則的影響評估
  - 美股指數與總經指標(Yahoo chart)
原則:任何來源失敗就保留舊資料並寫進 errors,絕不填入推估或虛構數字。

用法:
  python update_data.py            # 正常更新
  python update_data.py --check    # 只測試各資料來源是否可連線與欄位是否符合,不寫檔
"""
import json, os, sys, time, re, html
import datetime as dt
import urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data", "data.json")
UA = {"User-Agent": "Mozilla/5.0 (stock-desk-updater)", "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"}
TZ = dt.timezone(dt.timedelta(hours=8))
KEEP_DAYS = 760          # 約 3 年日K
KEEP_INST = 120
RIVER_MONTHS = 60
MAX_RIVER_FETCH = 70     # 每次執行最多補幾個月份(避免被限流)
MARKET = [
    ("SPX", "^GSPC", "標普 500"), ("DJI", "^DJI", "道瓊工業"), ("IXIC", "^IXIC", "那斯達克"),
    ("SOX", "^SOX", "費城半導體"), ("VIX", "^VIX", "VIX 恐慌指數"), ("TNX", "^TNX", "美國 10 年期殖利率"),
    ("TWD", "TWD=X", "美元兌台幣"), ("TWII", "^TWII", "台股加權指數"),
]
errors = []


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP
def http_text(url, tries=3, wait=3, timeout=30):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa
            last = e
            time.sleep(wait * (i + 1))
    raise RuntimeError("%s -> %s" % (url, last))


def http_json(url, **k):
    return json.loads(http_text(url, **k))


def num(s):
    s = str(s).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "-", "X", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pick_col(fields, prefs):
    f = [re.sub(r"[\s\n]", "", x) for x in fields]
    for p in prefs:               # 先找完全相符
        if p in f:
            return f.index(p)
    for p in prefs:               # 再找包含
        for i, x in enumerate(f):
            if p in x:
                return i
    return None


# ---------------------------------------------------------------- K 線
def yahoo_bars(symbol, rng):
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=1d" % (
        urllib.parse.quote(symbol), rng)
    j = http_json(url)
    res = (j.get("chart") or {}).get("result")
    if not res:
        raise RuntimeError("Yahoo 無資料 %s: %s" % (symbol, (j.get("chart") or {}).get("error")))
    r = res[0]
    off = (r.get("meta") or {}).get("gmtoffset", 0)
    q = r["indicators"]["quote"][0]
    ded = {}
    for i, ts in enumerate(r.get("timestamp") or []):
        c = q["close"][i]
        if c is None:
            continue
        d = (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=ts + off)).date().isoformat()
        o = q["open"][i] if q["open"][i] is not None else c
        h = q["high"][i] if q["high"][i] is not None else c
        l = q["low"][i] if q["low"][i] is not None else c
        ded[d] = [d, round(o, 4), round(h, 4), round(l, 4), round(c, 4), q["volume"][i] or 0]
    return [ded[k] for k in sorted(ded)]


def tw_bars(code):
    last = "資料不足 60 筆"
    for suf, mk in ((".TW", "TWSE"), (".TWO", "TPEX")):
        try:
            b = yahoo_bars(code + suf, "5y")
            if len(b) >= 60:
                return b, mk
        except Exception as e:  # noqa
            last = e
    raise RuntimeError("找不到 %s 的 K 線:%s" % (code, last))


# ---------------------------------------------------------------- 三大法人(張)
def to_lot(row, i):
    if i is None or i >= len(row):
        return None
    v = num(row[i])
    return None if v is None else int(round(v / 1000))


def twse_inst(date):
    j = http_json("https://www.twse.com.tw/rwd/zh/fund/T86?date=%s&selectType=ALL&response=json"
                  % date.replace("-", ""))
    if j.get("stat") != "OK" or not j.get("data"):
        return {}
    f = j["fields"]
    ci = pick_col(f, ["證券代號"])
    fi = pick_col(f, ["外陸資買賣超股數(不含外資自營商)", "外資買賣超股數", "外陸資買賣超股數"])
    ti = pick_col(f, ["投信買賣超股數"])
    di = pick_col(f, ["自營商買賣超股數"])
    if ci is None or fi is None:
        raise RuntimeError("T86 欄位改版:%s" % f)
    return {str(r[ci]).strip(): [to_lot(r, fi), to_lot(r, ti), to_lot(r, di)] for r in j["data"]}


def tpex_inst(date):
    y, m, d = date.split("-")
    roc = "%d/%s/%s" % (int(y) - 1911, m, d)
    j = http_json("https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php"
                  "?l=zh-tw&se=EW&t=D&d=%s&o=json" % urllib.parse.quote(roc))
    rows, fields = None, []
    if j.get("tables"):
        rows, fields = j["tables"][0].get("data"), j["tables"][0].get("fields", [])
    else:
        rows = j.get("aaData")
    fi = pick_col(fields, ["外資及陸資(不含外資自營商)買賣超股數", "外資及陸資買賣超股數"]) if fields else 4
    ti = pick_col(fields, ["投信買賣超股數"]) if fields else 13
    di = pick_col(fields, ["自營商買賣超股數"]) if fields else None
    if fi is None:
        fi = 4
    return {str(r[0]).strip(): [to_lot(r, fi), to_lot(r, ti), to_lot(r, di)] for r in (rows or [])}


# ---------------------------------------------------------------- 本益比 / 股價淨值比 / 殖利率(單日、全市場)
def twse_val(date):
    j = http_json("https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=%s&selectType=ALL&response=json"
                  % date.replace("-", ""))
    if j.get("stat") != "OK" or not j.get("data"):
        return {}
    f = j["fields"]
    ci, pi, bi, yi = (pick_col(f, ["證券代號"]), pick_col(f, ["本益比"]),
                      pick_col(f, ["股價淨值比"]), pick_col(f, ["殖利率(%)", "殖利率"]))
    if None in (ci, pi, bi, yi):
        raise RuntimeError("BWIBBU_d 欄位改版:%s" % f)
    return {str(r[ci]).strip(): [num(r[pi]), num(r[bi]), num(r[yi])] for r in j["data"]}


def tpex_val(date):
    y, m, d = date.split("-")
    roc = "%d/%s/%s" % (int(y) - 1911, m, d)
    j = http_json("https://www.tpex.org.tw/web/stock/aftertrading/peratio_analysis/pera_result.php"
                  "?l=zh-tw&d=%s&o=json" % urllib.parse.quote(roc))
    rows, fields = None, []
    if j.get("tables"):
        rows, fields = j["tables"][0].get("data"), j["tables"][0].get("fields", [])
    else:
        rows = j.get("aaData")
    pi = pick_col(fields, ["本益比"]) if fields else 2
    yi = pick_col(fields, ["殖利率(%)", "殖利率"]) if fields else 5
    bi = pick_col(fields, ["股價淨值比"]) if fields else 6
    return {str(r[0]).strip(): [num(r[pi]), num(r[bi]), num(r[yi])] for r in (rows or [])}


# ---------------------------------------------------------------- 新聞
def google_news(query, n=8, days=7):
    url = "https://news.google.com/rss/search?q=%s&hl=zh-TW&gl=TW&ceid=TW:zh-Hant" % urllib.parse.quote(
        query + " when:%dd" % days)
    root = ET.fromstring(http_text(url))
    out = []
    for it in root.iter("item"):
        title = html.unescape(it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = it.find("source")
        source = (src.text if src is not None else "") or ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3]
        try:
            d = parsedate_to_datetime(it.findtext("pubDate")).astimezone(TZ).strftime("%Y-%m-%d %H:%M")
        except Exception:  # noqa
            d = ""
        if title and link:
            out.append({"t": title, "u": link, "s": source, "d": d})
    out.sort(key=lambda x: x["d"], reverse=True)
    return out[:n]


# ---------------------------------------------------------------- 全球新聞影響評估(關鍵字規則,非預測)
HOLD_NOTE = {   # 主題 -> 一般性的傳導說明;個別持股說明見 stocks.json 的 exposure
}
TOPICS = [
    ("關稅/貿易", ["關稅", "tariff", "貿易戰", "trade war", "貿易協議", "trade deal", "加徵", "232"]),
    ("半導體/出口管制", ["晶片", "半導體", "semiconductor", "chip", "出口管制", "export control", "輝達", "nvidia", "台積電", "tsmc"]),
    ("利率/Fed", ["fed", "聯準會", "降息", "升息", "rate cut", "rate hike", "鮑爾", "powell", "利率", "殖利率"]),
    ("匯率/美元", ["美元", "dollar", "匯率", "新台幣", "台幣"]),
    ("地緣政治", ["台海", "制裁", "sanction", "戰爭", "war", "中東", "烏克蘭", "俄羅斯", "習近平", "xi jinping", "中國", "china"]),
    ("通膨/能源", ["通膨", "inflation", "cpi", "油價", "oil"]),
    ("景氣/財報", ["衰退", "recession", "財報", "earnings", "gdp", "就業", "非農", "jobs"]),
]
NEG = ["加徵", "提高關稅", "新關稅", "威脅", "制裁", "禁令", "禁止", "升息", "暴跌", "重挫", "衝突", "緊張", "升高", "惡化",
       "下修", "衰退", "threat", "impose", "ban", "hike", "plunge", "selloff", "sell-off", "escalat", "crackdown",
       "restrict", "recession", "slump", "tumble", "warn"]
POS = ["豁免", "暫緩", "延後", "休戰", "協議", "達成", "降息", "利多", "緩和", "撤銷", "取消關稅", "降溫", "上修", "創高",
       "exemption", "pause", "delay", "deal", "truce", "rate cut", "cuts rates", "ease", "rebound", "rally", "surge",
       "record high", "de-escalat", "relief"]
TRUMP = ["川普", "特朗普", "trump"]


def kw_in(kw, text):
    """英文關鍵字用字邊界比對,避免 ban 命中 bank、war 命中 warrant;中文直接比對。"""
    if kw.isascii():
        pat = r"\b" + re.escape(kw) + (r"\b" if len(kw) <= 4 else "")
        return re.search(pat, text) is not None
    return kw in text


NEG_PHRASE = ["暫不降息", "不降息", "延後降息", "降息預期降溫", "縮減降息", "降息落空"]
UNSURE = ["待觀察", "仍待", "不確定", "未定", "尚未決定"]


def classify(item, holdings):
    t = item["t"].lower()
    topics = [name for name, kws in TOPICS if any(kw_in(k, t) for k in kws)]
    neg = [k for k in NEG if kw_in(k, t)] + [p for p in NEG_PHRASE if p in t]
    pos = [k for k in POS if kw_in(k, t)]
    if any(p in t for p in NEG_PHRASE):
        pos = [k for k in pos if k != "降息"]
    score = len(pos) - len(neg)
    if score > 0 and any(u in t for u in UNSURE):
        score = 0                       # 「仍待觀察」之類不確定語氣,不判多空
    item = dict(item)
    item["topics"] = topics
    item["trump"] = any(k in t for k in TRUMP)
    item["dir"] = "偏多" if score > 0 else "偏空" if score < 0 else "中性"
    item["score"] = score
    item["hits"] = (["+" + k for k in pos] + ["-" + k for k in neg])[:6]
    aff = []
    for h in holdings:
        ex = h.get("exposure", {})
        for tp in topics:
            if tp in ex:
                aff.append({"code": h["code"], "topic": tp, "note": ex[tp]})
    item["affects"] = aff
    return item


# ---------------------------------------------------------------- 主流程
def month_end_dates(bars, months):
    last = {}
    for b in bars:
        last[b[0][:7]] = b[0]
    keys = sorted(last)[-months:]
    return [(k, last[k]) for k in keys]


def load_old():
    if os.path.exists(DATA):
        try:
            return json.load(open(DATA, encoding="utf-8"))
        except Exception:  # noqa
            return {}
    return {}


def check_mode():
    today = dt.datetime.now(TZ).date()
    d = today
    while d.weekday() > 4:
        d -= dt.timedelta(1)
    tests = [
        ("Yahoo 台股 K 線 2330.TW", lambda: len(yahoo_bars("2330.TW", "1mo"))),
        ("Yahoo 美股 ^GSPC", lambda: len(yahoo_bars("^GSPC", "1mo"))),
    ]
    for k in range(1, 8):          # 找最近一個有資料的交易日
        dd = (today - dt.timedelta(k)).isoformat()
        if (today - dt.timedelta(k)).weekday() < 5:
            tests += [("證交所 T86 %s" % dd, lambda dd=dd: len(twse_inst(dd))),
                      ("證交所 BWIBBU_d %s" % dd, lambda dd=dd: len(twse_val(dd))),
                      ("櫃買 三大法人 %s" % dd, lambda dd=dd: len(tpex_inst(dd))),
                      ("櫃買 本益比 %s" % dd, lambda dd=dd: len(tpex_val(dd)))]
            break
    tests.append(("Google News RSS", lambda: len(google_news("台積電", 5))))
    bad = 0
    for name, fn in tests:
        try:
            log("OK   %-28s %s 筆" % (name, fn()))
        except Exception as e:  # noqa
            bad += 1
            log("FAIL %-28s %s" % (name, e))
    sys.exit(1 if bad else 0)


def main():
    if "--check" in sys.argv:
        check_mode()
    old = load_old()
    cfg = json.load(open(os.path.join(ROOT, "stocks.json"), encoding="utf-8"))
    new = {"updated": "", "errors": errors, "order": [], "stocks": {}, "market": {}, "world": [], "world_updated": ""}
    market_of = {}
    ok = 0

    # 1) 持股 K 線
    for h in cfg:
        code, name = h["code"], h["name"]
        st = dict(old.get("stocks", {}).get(code, {}))
        st.update({"name": name, "type": h.get("type", "")})
        try:
            bars, mk = tw_bars(code)
            prev = (st.get("bars") or [[None, 0, 0, 0, 0]])[-1][4]
            st["bars"] = [[b[0], b[1], b[2], b[3], b[4], int(round(b[5] / 1000))] for b in bars[-KEEP_DAYS:]]
            st["market"] = mk
            if prev and abs(st["bars"][-1][4] / prev - 1) > 0.3:
                errors.append("%s 最新收盤 %s 與舊資料 %s 相差超過 30%%,請確認是否除權息或分割" % (code, st["bars"][-1][4], prev))
            ok += 1
        except Exception as e:  # noqa
            errors.append("%s K線:%s" % (code, e))
        market_of[code] = st.get("market")
        new["stocks"][code] = st
        new["order"].append({"code": code, "name": name, "type": h.get("type", "")})
    if ok == 0:
        log("所有個股 K 線都失敗,不覆蓋舊檔:", errors)
        sys.exit(1)

    # 2) 三大法人(補缺的日期,最近 25 個交易日內)
    all_dates = sorted({b[0] for st in new["stocks"].values() for b in st.get("bars", [])})[-25:]
    for st in new["stocks"].values():
        st.setdefault("inst", [])
    have = {c: {r[0] for r in st["inst"]} for c, st in new["stocks"].items()}
    for date in all_dates:
        cache = {}
        for c, st in new["stocks"].items():
            mk = market_of.get(c)
            if not mk or date in have[c]:
                continue
            try:
                if mk not in cache:
                    time.sleep(3)
                    cache[mk] = twse_inst(date) if mk == "TWSE" else tpex_inst(date)
                if c in cache[mk]:
                    st["inst"].append([date] + cache[mk][c])
            except Exception as e:  # noqa
                errors.append("%s 法人 %s:%s" % (c, date, e))
                cache[mk] = {}
    for st in new["stocks"].values():
        st["inst"] = sorted({r[0]: r for r in st["inst"]}.values())[-KEEP_INST:]

    # 3) 河流圖原料:每月最後交易日的 PE / PB / 殖利率
    for mk, fn in (("TWSE", twse_val), ("TPEX", tpex_val)):
        codes = [c for c, m in market_of.items() if m == mk]
        if not codes:
            continue
        ref = new["stocks"][codes[0]]["bars"]
        fetched = 0
        for ym, date in month_end_dates(ref, RIVER_MONTHS):
            cur = ym == ref[-1][0][:7]
            need = [c for c in codes if cur or not any(p[0] == ym for p in new["stocks"][c].get("river", []))]
            if not need or fetched >= MAX_RIVER_FETCH:
                continue
            try:
                time.sleep(3)
                fetched += 1
                day = fn(ref[-1][0] if cur else date)
                for c in need:
                    st = new["stocks"][c]
                    close = next((b[4] for b in st["bars"] if b[0] == (ref[-1][0] if cur else date)), None)
                    if c in day and close:
                        pe, pb, yl = day[c]
                        st["river"] = [p for p in st.get("river", []) if p[0] != ym] + [[ym, close, pe, pb, yl]]
            except Exception as e:  # noqa
                errors.append("%s 本益比/淨值比 %s:%s" % (mk, date, e))
    for c, st in new["stocks"].items():
        st["river"] = sorted(st.get("river", []))[-RIVER_MONTHS:]
        if st["river"]:
            _, close, pe, pb, yl = st["river"][-1]
            st["val"] = {"pe": pe, "pb": pb, "yld": yl, "date": st["bars"][-1][0]}

    # 4) 美股與總經
    for key, sym, name in MARKET:
        try:
            new["market"][key] = {"name": name, "symbol": sym, "bars": [b[:5] for b in yahoo_bars(sym, "6mo")[-130:]]}
        except Exception as e:  # noqa
            errors.append("市場 %s:%s" % (key, e))
            if key in old.get("market", {}):
                new["market"][key] = old["market"][key]

    # 5) 個股新聞
    for h in cfg:
        c = h["code"]
        try:
            q = h.get("news") or h["name"].replace("-KY", "")
            new["stocks"][c]["news"] = google_news(q + " 股", 8)
        except Exception as e:  # noqa
            errors.append("%s 新聞:%s" % (c, e))

    # 6) 全球新聞 + 影響評估
    seen, items = set(), []
    queries = cfg_queries(cfg)
    failed = 0
    for q in queries:
        try:
            for it in google_news(q, 10, days=3):
                if it["u"] not in seen and it["t"] not in seen:
                    seen.add(it["u"]); seen.add(it["t"])
                    items.append(classify(it, cfg))
        except Exception as e:  # noqa
            failed += 1
            errors.append("全球新聞「%s」:%s" % (q, e))
    if items:
        items.sort(key=lambda x: x["d"], reverse=True)
        new["world"] = items[:60]
        new["world_updated"] = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    else:
        new["world"] = old.get("world", [])
        new["world_updated"] = old.get("world_updated", "")

    new["updated"] = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    tmp = DATA + ".tmp"
    json.dump(new, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, DATA)
    log("完成:個股 K 線成功 %d/%d,全球新聞 %d 則,警告 %d 項" % (ok, len(cfg), len(new["world"]), len(errors)))
    for e in errors:
        log(" -", e)


def cfg_queries(cfg):
    return ["川普 股市", "川普 關稅", "Trump tariffs stocks", "Trump semiconductor chips", "聯準會 降息",
            "Fed rate cut Powell", "美股 收盤", "半導體 出口管制", "台股 外資"]


if __name__ == "__main__":
    main()
