import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import joblib
import pandas as pd
import requests
import telebot
from telebot import types

TELEGRAM_TOKEN = "9128223901:AAGeFa1KWlI-wrsLl0q56SzV1txKTiKryVc".strip()
ETHERSCAN_API_KEY = "8S5EXY72QCD8XPS6IT15WZY7DNJSNZA6CI".strip()
MY_USDT_WALLET = "TPr2e4FvrVhwp7jvPdNXUqEcDvmQRmsfdC".strip()
SERVICE_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://crypto-fraud-bot.onrender.com").rstrip("/")

# صلاحية غير محدودة دائمة للأدمن
ADMIN_IDS = {8786822700}

COIN_ID_MAP = {
    "BTC": ("bitcoin", "BTCUSDT"),
    "BITCOIN": ("bitcoin", "BTCUSDT"),
    "ETH": ("ethereum", "ETHUSDT"),
    "ETHEREUM": ("ethereum", "ETHUSDT"),
    "SOL": ("solana", "SOLUSDT"),
    "SOLANA": ("solana", "SOLUSDT"),
    "BNB": ("binancecoin", "BNBUSDT"),
    "XRP": ("ripple", "XRPUSDT"),
    "ADA": ("cardano", "ADAUSDT"),
    "DOGE": ("dogecoin", "DOGEUSDT"),
    "AVAX": ("avalanche-2", "AVAXUSDT"),
    "LINK": ("chainlink", "LINKUSDT"),
    "MATIC": ("polygon-ecosystem-token", "POLUSDT"),
    "POL": ("polygon-ecosystem-token", "POLUSDT"),
    "TRX": ("tron", "TRXUSDT"),
}


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running 24/7!")


port = int(os.environ.get("PORT", 8080))
threading.Thread(
    target=lambda: HTTPServer(("0.0.0.0", port), HealthCheckHandler).serve_forever(),
    daemon=True,
).start()


def keep_awake():
    while True:
        time.sleep(600)
        try:
            requests.get(SERVICE_URL, timeout=15)
        except Exception:
            pass


threading.Thread(target=keep_awake, daemon=True).start()

bot = telebot.TeleBot(TELEGRAM_TOKEN)
model = joblib.load("fraud_model.pkl")

conn = sqlite3.connect("users.db", check_same_thread=False)
cursor = conn.cursor()
cursor.execute(
    "CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, checks INTEGER DEFAULT 0, is_vip INTEGER DEFAULT 0)"
)
conn.commit()


def is_admin(user_id: int) -> bool:
    return int(user_id) in ADMIN_IDS


def get_user(user_id: int):
    if is_admin(user_id):
        cursor.execute("INSERT OR IGNORE INTO users (user_id, checks, is_vip) VALUES (?, 0, 1)", (user_id,))
        cursor.execute("UPDATE users SET is_vip=1 WHERE user_id=?", (user_id,))
        conn.commit()
        return 0, 1

    cursor.execute("SELECT checks, is_vip FROM users WHERE user_id=?", (user_id,))
    row = cursor.fetchone()
    if not row:
        cursor.execute("INSERT INTO users (user_id, checks, is_vip) VALUES (?, 0, 0)", (user_id,))
        conn.commit()
        return 0, 0
    return row


def fmt_price(val: float) -> str:
    if val is None:
        return "غير متاح"
    if abs(val) < 0.01:
        return f"{val:.6f}"
    if abs(val) < 1:
        return f"{val:.4f}"
    return f"{val:,.2f}"


def fmt_diff(curr: float, prev: float) -> str:
    if prev is None or prev == 0:
        return "غير متاح"
    diff_val = curr - prev
    diff_pct = (diff_val / prev) * 100.0
    sign = "+" if diff_val >= 0 else ""
    return f"{sign}{fmt_price(diff_val)} ({sign}{diff_pct:.2f}%)"


def ema(series, period):
    if not series:
        return []
    k = 2 / (period + 1)
    out = [series[0]]
    for price in series[1:]:
        out.append(price * k + out[-1] * (1 - k))
    return out


def calc_rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_macd(closes):
    if len(closes) < 26:
        return None, None, None
    ema12 = ema(closes, 12)
    ema26 = ema(closes, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    signal_line = ema(macd_line, 9)
    hist = macd_line[-1] - signal_line[-1]
    return macd_line[-1], signal_line[-1], hist


def fetch_yahoo_history(ticker: str, range_val="3mo", interval_val="1d"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
    params = {"range": range_val, "interval": interval_val}
    headers = {"User-Agent": "Mozilla/5.0"}

    res = requests.get(url, params=params, headers=headers, timeout=20)
    if res.status_code != 200:
        return False, f"تعذر الوصول لبيانات `{ticker}` (رمز الحالة {res.status_code})."

    data = res.json()
    chart = data.get("chart", {})
    results = chart.get("result")
    if not results:
        err_desc = (chart.get("error") or {}).get("description", "الرمز غير موجود أو غير مدعوم.")
        return False, f"لم يتم العثور على بيانات لـ `{ticker}`: {err_desc}"

    item = results[0]
    meta = item.get("meta", {})
    quotes = ((item.get("indicators") or {}).get("quote") or [{}])[0]

    closes = [float(c) for c in (quotes.get("close") or []) if c is not None]
    highs = [float(h) for h in (quotes.get("high") or []) if h is not None]
    lows = [float(l) for l in (quotes.get("low") or []) if l is not None]
    volumes = [float(v) for v in (quotes.get("volume") or []) if v is not None]

    if not closes:
        return False, f"لا توجد بيانات إغلاق كافية لـ `{ticker}`."

    price_today = float(meta.get("regularMarketPrice") or closes[-1])
    price_yesterday = float(closes[-2]) if len(closes) >= 2 else float(meta.get("chartPreviousClose") or price_today)
    idx_month = max(0, len(closes) - 22)
    price_month_ago = float(closes[idx_month]) if len(closes) > 1 else price_today

    return True, {
        "ticker": ticker,
        "currency": meta.get("currency", "USD"),
        "price_today": price_today,
        "price_yesterday": price_yesterday,
        "price_month_ago": price_month_ago,
        "high_3m": max(highs) if highs else max(closes),
        "low_3m": min(lows) if lows else min(closes),
        "last_volume": volumes[-1] if volumes else None,
        "avg_volume_20": (sum(volumes[-20:]) / min(len(volumes), 20)) if volumes else None,
        "closes": closes,
    }


def build_stock_report(symbol: str, info: dict):
    closes = info["closes"]
    ma20 = sum(closes[-20:]) / min(len(closes), 20)
    ma50 = sum(closes[-50:]) / min(len(closes), 50)
    rsi14 = calc_rsi(closes, 14)
    macd_val, signal_val, _ = calc_macd(closes)

    recent_20 = closes[-20:] if len(closes) >= 20 else closes
    support_20 = min(recent_20)
    resistance_20 = max(recent_20)

    price = info["price_today"]
    curr = info["currency"]

    dist_to_high = ((info["high_3m"] - price) / info["high_3m"] * 100.0) if info["high_3m"] else 0.0
    above_low = ((price - info["low_3m"]) / info["low_3m"] * 100.0) if info["low_3m"] else 0.0

    if rsi14 is None:
        rsi_str = "غير متوفر"
    elif rsi14 >= 70:
        rsi_str = f"**{rsi14:.1f}** (تشبع شرائي)"
    elif rsi14 <= 30:
        rsi_str = f"**{rsi14:.1f}** (تشبع بيعي)"
    else:
        rsi_str = f"**{rsi14:.1f}** (منطقة متوازنة)"

    if macd_val is not None and signal_val is not None:
        macd_pos = "فوق خط الإشارة" if macd_val >= signal_val else "تحت خط الإشارة"
        macd_str = f"**{macd_val:.4f}** ({macd_pos})"
    else:
        macd_str = "غير متوفر"

    vol_lines = ""
    if info["last_volume"] is not None:
        vol_lines += f"• حجم تداول آخر جلسة: **{info['last_volume']:,.0f}**"
        if info["avg_volume_20"] and info["avg_volume_20"] > 0:
            vol_ratio = info["last_volume"] / info["avg_volume_20"]
            vol_lines += f" (**{vol_ratio:.2f}x** من متوسط 20 جلسة)"
        vol_lines += "\n"

    bull_pts = (1 if price > ma20 else 0) + (1 if ma20 >= ma50 else 0) + (1 if (rsi14 is not None and rsi14 >= 52) else 0)
    bear_pts = (1 if price < ma20 else 0) + (1 if ma20 < ma50 else 0) + (1 if (rsi14 is not None and rsi14 <= 48) else 0)

    if bull_pts > bear_pts:
        headline_bias = "ميل إيجابي — الزخم الأقرب يميل لصالح المشترين"
        watch_tip = (
            f"مراقبة الثبات أعلى الدعم **{fmt_price(support_20)}** لاستهداف المقاومة **{fmt_price(resistance_20)}**، "
            f"والحذر في حال كسر الدعم القريب."
        )
    elif bear_pts > bull_pts:
        headline_bias = "ميل هابط / حذر — الضغط البيعي أوضح في القراءة الحالية"
        watch_tip = (
            f"مراقبة المقاومة **{fmt_price(resistance_20)}** كحاجز اختبار أول، والدعم **{fmt_price(support_20)}** كمنطقة متابعة "
            f"مع عدم اعتبار أي مستوى ضماناً مطلقاً."
        )
    else:
        headline_bias = "حركة متوازنة / تذبذب — انتظار إشارة اختراق أو كسر واضحة"
        watch_tip = (
            f"السعر محصور بين الدعم **{fmt_price(support_20)}** والمقاومة **{fmt_price(resistance_20)}**؛ "
            f"الاختراق أو الكسر الواضح يحدد المسار التالي."
        )

    return (
        f"📈 **تقرير السهم: `{symbol}`** ({curr})\n\n"
        f"🗓 **سجل الأسعار الحقيقي:**\n"
        f"• سعر اليوم (الحالي): **{fmt_price(price)} {curr}** (الفرق عن أمس: **{fmt_diff(price, info['price_yesterday'])}**)\n"
        f"• سعر أمس: **{fmt_price(info['price_yesterday'])} {curr}**\n"
        f"• سعر قبل شهر تقريباً: **{fmt_price(info['price_month_ago'])} {curr}** (الفرق خلال شهر: **{fmt_diff(price, info['price_month_ago'])}**)\n"
        f"• مدى 3 أشهر: أعلى **{fmt_price(info['high_3m'])}** (أقل من القمة بـ **{dist_to_high:.1f}%**) — أدنى **{fmt_price(info['low_3m'])}** (أعلى من القاع بـ **{above_low:.1f}%**)\n"
        f"{vol_lines}\n"
        f"🧭 **المؤشرات الفنية:**\n"
        f"• متوسط 20 (MA20): **{fmt_price(ma20)}** | متوسط 50 (MA50): **{fmt_price(ma50)}**\n"
        f"• دعم قريب: **{fmt_price(support_20)}** | مقاومة قريبة: **{fmt_price(resistance_20)}**\n"
        f"• مؤشر RSI (14): {rsi_str} | مؤشر MACD: {macd_str}\n\n"
        f"⚡ **خلاصة القراءة والسيناريو الاسترشادي (غير مضمون):**\n"
        f"• الحالة: **{headline_bias}**\n"
        f"• ما يُراقب: {watch_tip}\n\n"
        f"⚖️ *تنويه شفافية: الأسعار والبيانات التاريخية حقيقية من السوق، لكن حركة السوق المستقبلية غير مضمونة 100% وهذه قراءة فنية وليست توصية استثمارية.*"
    )


def get_reliable_crypto_report(symbol: str):
    sym = symbol.strip().upper()
    if sym not in COIN_ID_MAP:
        supported = ", ".join(sorted({k for k, v in COIN_ID_MAP.items() if len(k) <= 5}))
        return False, f"⚠️ الرمز `{sym}` غير مضاف حالياً. الرموز المدعومة: `{supported}`."

    cg_id, bn_pair = COIN_ID_MAP[sym]
    headers = {"User-Agent": "Mozilla/5.0"}

    cg_url = "https://api.coingecko.com/api/v3/coins/markets"
    cg_params = {
        "vs_currency": "usd",
        "ids": cg_id,
        "price_change_percentage": "24h,30d",
    }
    cg_res = requests.get(cg_url, params=cg_params, headers=headers, timeout=20)
    if cg_res.status_code != 200 or not cg_res.text.strip():
        return False, f"⚠️ تعذر جلب بيانات السوق الحالية للعملة `{sym}`."

    cg_data = cg_res.json()
    if not isinstance(cg_data, list) or not cg_data:
        return False, f"⚠️ لم يتم العثور على بيانات للعملة `{sym}`."

    info = cg_data[0]
    price_today = float(info.get("current_price") or 0.0)
    change_24h = float(info.get("price_change_percentage_24h") or 0.0)
    change_30d_raw = info.get("price_change_percentage_30d_in_currency")
    high_24h = float(info.get("high_24h") or price_today)
    low_24h = float(info.get("low_24h") or price_today)
    volume_24h = float(info.get("total_volume") or 0.0)
    market_cap = float(info.get("market_cap") or 0.0)

    denom_24h = 1.0 + (change_24h / 100.0)
    price_yesterday = (price_today / denom_24h) if denom_24h != 0 else price_today

    closes_hist = []
    try:
        hist_url = f"https://api.coingecko.com/api/v3/coins/{cg_id}/market_chart"
        hist_res = requests.get(hist_url, params={"vs_currency": "usd", "days": "35"}, headers=headers, timeout=20)
        if hist_res.status_code == 200:
            prices_arr = (hist_res.json() or {}).get("prices") or []
            closes_hist = [float(p[1]) for p in prices_arr if len(p) >= 2 and p[1] is not None]
    except Exception:
        pass

    if len(closes_hist) >= 2:
        price_month_ago = closes_hist[0]
    elif change_30d_raw is not None:
        c30 = float(change_30d_raw)
        denom_30 = 1.0 + (c30 / 100.0)
        price_month_ago = (price_today / denom_30) if denom_30 != 0 else price_today
    else:
        price_month_ago = None

    buy_share_pct = None
    sell_share_pct = None
    trades_count_24h = None

    try:
        kl_url = "https://api.binance.com/api/v3/klines"
        kl_res = requests.get(kl_url, params={"symbol": bn_pair, "interval": "1h", "limit": 24}, headers=headers, timeout=15)
        if kl_res.status_code == 200:
            klines = kl_res.json()
            if isinstance(klines, list) and klines:
                total_quote_vol = sum(float(k[7]) for k in klines)
                taker_buy_quote_vol = sum(float(k[10]) for k in klines)
                trades_count_24h = sum(int(k[8]) for k in klines)
                if total_quote_vol > 0:
                    buy_share_pct = max(0.0, min(100.0, (taker_buy_quote_vol / total_quote_vol) * 100.0))
                    sell_share_pct = 100.0 - buy_share_pct
    except Exception:
        pass

    volatility_24h = ((high_24h - low_24h) / low_24h * 100.0) if low_24h > 0 else 0.0
    vol_mcap_ratio = (volume_24h / market_cap * 100.0) if market_cap > 0 else 0.0

    if price_month_ago is not None and price_month_ago > 0:
        month_line = f"• سعر قبل شهر تقريباً: **{fmt_price(price_month_ago)} USD** (الفرق خلال شهر: **{fmt_diff(price_today, price_month_ago)}**)\n"
    else:
        month_line = "• سعر قبل شهر: غير متاح لحظياً من مصدر التاريخ\n"

    if buy_share_pct is not None and sell_share_pct is not None:
        flow_lines = (
            f"• ضغط الشراء الفوري (24h): **{buy_share_pct:.1f}%** مقابل ضغط بيع **{sell_share_pct:.1f}%**\n"
            f"• عدد الصفقات المنفذة (24h): **{trades_count_24h:,}** صفقة *(يمثل عدد الصفقات المنفذة، وليس عدداً حصرياً لأشخاص منفردين)*\n"
        )
    else:
        flow_lines = "• بيانات ضغط الشراء/البيع الفوري: غير متاحة لحظياً، يُعتمد على حجم التداول.\n"

    if change_24h > 0 and (buy_share_pct is None or buy_share_pct >= 50):
        bias_title = "ميل شرائي نشط في المدى القريب"
        scenario_text = (
            f"الثبات أعلى **{fmt_price(price_yesterday)} USD** يدعم متابعة القمة اليومية عند **{fmt_price(high_24h)} USD**؛ "
            f"والتراجع دون **{fmt_price(low_24h)} USD** يضعف الزخم اللحظي."
        )
    elif change_24h < 0 and (buy_share_pct is None or buy_share_pct < 50):
        bias_title = "ضغط بيعي / تراجع قريب في المدى القصير"
        scenario_text = (
            f"البقاء دون **{fmt_price(high_24h)} USD** يبقي القاع اليومي **{fmt_price(low_24h)} USD** تحت المراقبة؛ "
            f"والعودة فوق **{fmt_price(price_yesterday)} USD** تخفف الضغط."
        )
    else:
        bias_title = "حركة متذبذبة / توازن بين العرض والطلب"
        scenario_text = (
            f"النطاق اليومي بين **{fmt_price(low_24h)} USD** و**{fmt_price(high_24h)} USD** هو الحد الفاصل القريب؛ "
            f"انتظر تأكيد الاختراق أو الكسر مع حجم تداول واضح."
        )

    report = (
        f"🪙 **تقرير العملة: `{sym}`**\n\n"
        f"🗓 **المسار السعري الحقيقي:**\n"
        f"• سعر اليوم (الحالي): **{fmt_price(price_today)} USD** (الفرق عن أمس: **{fmt_diff(price_today, price_yesterday)}**)\n"
        f"• سعر أمس: **{fmt_price(price_yesterday)} USD**\n"
        f"{month_line}"
        f"• مدى 24 ساعة: أعلى **{fmt_price(high_24h)} USD** — أدنى **{fmt_price(low_24h)} USD** (تذبذب **{volatility_24h:.2f}%**)\n\n"
        f"📊 **السيولة والنشاط:**\n"
        f"• حجم التداول (24h): **${volume_24h:,.0f}** (نسبة السيولة للقيمة السوقية: **{vol_mcap_ratio:.2f}%**)\n"
        f"• القيمة السوقية: **${market_cap:,.0f}**\n"
        f"{flow_lines}\n"
        f"⚡ **خلاصة القراءة والسيناريو الاسترشادي (غير مضمون):**\n"
        f"• الحالة: **{bias_title}**\n"
        f"• ما يُراقب: {scenario_text}\n\n"
        f"⚖️ *تنويه شفافية: الأسعار والبيانات التاريخية حقيقية من السوق، ولا توجد جهة تقدم توقعاً مضموناً 100% للسوق؛ هذا التقرير للمساعدة التحليلية وليس نصيحة مالية.*"
    )
    return True, report


def fetch_transactions(address: str, limit: int = 500):
    headers = {"User-Agent": "Mozilla/5.0"}

    etherscan_url = "https://api.etherscan.io/v2/api"
    etherscan_params = {
        "chainid": "1",
        "module": "account",
        "action": "txlist",
        "address": address,
        "page": "1",
        "offset": str(limit),
        "sort": "desc",
        "apikey": ETHERSCAN_API_KEY,
    }

    try:
        res = requests.get(etherscan_url, params=etherscan_params, headers=headers, timeout=25)
        raw_text = res.text.strip()
        if res.status_code == 200 and raw_text:
            data = res.json()
            if isinstance(data, dict) and data.get("status") == "1" and isinstance(data.get("result"), list):
                return True, data["result"]
    except Exception:
        pass

    blockscout_url = "https://eth.blockscout.com/api"
    blockscout_params = {
        "module": "account",
        "action": "txlist",
        "address": address,
        "page": "1",
        "offset": str(limit),
        "sort": "desc",
    }

    try:
        res_bk = requests.get(blockscout_url, params=blockscout_params, headers=headers, timeout=25)
        raw_bk = res_bk.text.strip()

        if res_bk.status_code != 200:
            return False, f"رمز الاستجابة {res_bk.status_code} من المصدر الاحتياطي"
        if not raw_bk:
            return False, "المصدر الاحتياطي أرجع رداً فارغاً"

        data_bk = res_bk.json()
        if isinstance(data_bk, dict) and isinstance(data_bk.get("result"), list):
            if data_bk.get("status") == "0" and len(data_bk["result"]) == 0:
                return False, data_bk.get("message", "لا توجد معاملات لهذا العنوان")
            return True, data_bk["result"]

        return False, "صيغة البيانات من المصدر غير متوقعة"
    except ValueError:
        return False, f"الرد ليس بصيغة JSON: {res_bk.text[:120]}"
    except Exception as e:
        return False, f"تعذر الاتصال بمصادر البيانات: {str(e)}"


def fetch_token_transfers(address: str, limit: int = 200):
    headers = {"User-Agent": "Mozilla/5.0"}
    url = "https://api.etherscan.io/v2/api"
    params = {
        "chainid": "1",
        "module": "account",
        "action": "tokentx",
        "address": address,
        "page": "1",
        "offset": str(limit),
        "sort": "desc",
        "apikey": ETHERSCAN_API_KEY,
    }
    try:
        res = requests.get(url, params=params, headers=headers, timeout=20)
        if res.status_code == 200 and res.text.strip():
            data = res.json()
            if isinstance(data, dict) and isinstance(data.get("result"), list):
                return data["result"]
    except Exception:
        pass

    try:
        bk_url = "https://eth.blockscout.com/api"
        bk_params = {
            "module": "account",
            "action": "tokentx",
            "address": address,
            "page": "1",
            "offset": str(limit),
            "sort": "desc",
        }
        res_bk = requests.get(bk_url, params=bk_params, headers=headers, timeout=20)
        if res_bk.status_code == 200 and res_bk.text.strip():
            data_bk = res_bk.json()
            if isinstance(data_bk, dict) and isinstance(data_bk.get("result"), list):
                return data_bk["result"]
    except Exception:
        pass

    return []


def inspect_smart_contract(contract_addr: str):
    headers = {"User-Agent": "Mozilla/5.0"}
    url = "https://api.etherscan.io/v2/api"

    code_params = {
        "chainid": "1",
        "module": "proxy",
        "action": "eth_getCode",
        "address": contract_addr,
        "tag": "latest",
        "apikey": ETHERSCAN_API_KEY,
    }
    res_code = requests.get(url, params=code_params, headers=headers, timeout=20).json()
    bytecode = str(res_code.get("result", "0x"))
    has_code = bytecode not in ("", "0x", "0x0", "None")
    code_bytes = max(0, (len(bytecode) - 2) // 2) if has_code else 0

    src_params = {
        "chainid": "1",
        "module": "contract",
        "action": "getsourcecode",
        "address": contract_addr,
        "apikey": ETHERSCAN_API_KEY,
    }
    res_src = requests.get(url, params=src_params, headers=headers, timeout=20).json()
    src_list = res_src.get("result") if isinstance(res_src, dict) else None
    src_info = src_list[0] if isinstance(src_list, list) and len(src_list) > 0 else {}

    contract_name = src_info.get("ContractName") or "غير موثّق / غير معروف"
    is_verified = bool(src_info.get("SourceCode") and str(src_info.get("SourceCode")).strip())
    compiler = src_info.get("CompilerVersion") or "غير متوفر"
    is_proxy = str(src_info.get("Proxy", "0")) == "1"

    return {
        "has_code": has_code,
        "code_bytes": code_bytes,
        "contract_name": contract_name,
        "is_verified": is_verified,
        "compiler": compiler,
        "is_proxy": is_proxy,
    }


def compute_combined_risk(model_prob: float, info: dict, is_contract: bool):
    total = max(info["total_txs"], 1)
    fail_ratio = info["failed_count"] / total
    diversity_ratio = info["counterparties_count"] / total
    sent_ratio = info["sent_count"] / total

    behavioral_score = 25.0
    behavioral_score += min(30.0, fail_ratio * 120.0)
    if diversity_ratio < 0.08 and total >= 20:
        behavioral_score += 20.0
    elif diversity_ratio > 0.40:
        behavioral_score -= 10.0
    if sent_ratio > 0.85 and total >= 15:
        behavioral_score += 12.0
    if info["usdt_in"] > 50000 or info["eth_volume"] > 50:
        behavioral_score -= 5.0

    behavioral_score = max(5.0, min(95.0, behavioral_score))

    if is_contract:
        final_score = round(behavioral_score * 0.7 + model_prob * 0.3, 1)
        label = "📜 **عقد ذكي / بروتوكول (تحليل نشاط العقد)**"
        return max(5.0, min(95.0, final_score)), label

    final_score = round(model_prob * 0.4 + behavioral_score * 0.6, 1)
    final_score = max(5.0, min(95.0, final_score))
    if final_score >= 65:
        label = "🔴 **تنبيه: نشاط يستدعي الحذر والفحص الإضافي**"
    elif final_score >= 35:
        label = "🟡 **مؤشر متوسط / نشاط مختلط**"
    else:
        label = "🟢 **نشاط منخفض الخطورة نسبياً في العينة**"
    return final_score, label


def analyze_wallet_details(address: str, txs: list, token_txs: list, is_contract: bool = False):
    addr_lower = address.lower()
    sent_txs = [tx for tx in txs if tx.get("from", "").lower() == addr_lower]
    received_txs = [tx for tx in txs if tx.get("to", "").lower() == addr_lower]
    failed_txs = [tx for tx in txs if str(tx.get("isError", "0")) == "1" or str(tx.get("txreceipt_status", "1")) == "0"]

    total_eth_volume = 0.0
    counterparties = set()

    for tx in txs:
        try:
            val_wei = float(tx.get("value", 0) or 0)
            total_eth_volume += val_wei / 1e18
        except Exception:
            pass

        frm = tx.get("from", "").lower()
        to = tx.get("to", "").lower()
        if frm and frm != addr_lower:
            counterparties.add(frm)
        if to and to != addr_lower:
            counterparties.add(to)

    usdt_in = 0.0
    usdt_out = 0.0
    tokens_seen = set()

    for ttx in token_txs:
        symbol = (ttx.get("tokenSymbol") or "").upper()
        if symbol:
            tokens_seen.add(symbol)
        if symbol == "USDT":
            try:
                decimals = int(ttx.get("tokenDecimal", 6) or 6)
                amt = float(ttx.get("value", 0) or 0) / (10 ** decimals)
                if ttx.get("to", "").lower() == addr_lower:
                    usdt_in += amt
                if ttx.get("from", "").lower() == addr_lower:
                    usdt_out += amt
            except Exception:
                pass

    features = pd.DataFrame(0, index=[0], columns=model.feature_names_in_)
    if "Sent tnx" in features.columns:
        features["Sent tnx"] = len(sent_txs)
    if "Received Tnx" in features.columns:
        features["Received Tnx"] = len(received_txs)
    if "Total transactions (including tnx to create contract" in features.columns:
        features["Total transactions (including tnx to create contract"] = len(txs)

    model_prob = float(model.predict_proba(features)[0][1]) * 100

    notes = []
    if is_contract:
        notes.append("العنوان منشور كعقد ذكي / بروتوكول وليس محفظة فردية عادية.")

    if len(sent_txs) > len(received_txs) * 2 and len(sent_txs) > 5:
        notes.append("غلبة واضحة للمعاملات الصادرة مقارنة بالواردة.")
    elif len(received_txs) > len(sent_txs) * 2 and len(received_txs) > 5:
        notes.append("غلبة واضحة للمعاملات الواردة (استقبال متكرر).")
    else:
        notes.append("توازن نسبي بين العمليات الصادرة والواردة ضمن العينة المفحوصة.")

    if len(counterparties) <= 3 and len(txs) >= 10:
        notes.append("تركّز التعاملات مع عدد قليل جداً من العناوين/العقود.")
    else:
        notes.append(f"تنوع التعامل مع {len(counterparties)} طرفاً/عقداً مختلفاً.")

    if len(failed_txs) > 0:
        notes.append(f"رصد {len(failed_txs)} معاملة فاشلة أو مرفوضة ضمن العينة.")

    if usdt_in > 0 or usdt_out > 0:
        notes.append(f"تدفق USDT في العينة: وارد {usdt_in:,.2f} | صادر {usdt_out:,.2f}.")

    info = {
        "model_prob": model_prob,
        "total_txs": len(txs),
        "sent_count": len(sent_txs),
        "received_count": len(received_txs),
        "failed_count": len(failed_txs),
        "eth_volume": total_eth_volume,
        "counterparties_count": len(counterparties),
        "token_tx_count": len(token_txs),
        "tokens_count": len(tokens_seen),
        "usdt_in": usdt_in,
        "usdt_out": usdt_out,
        "notes": notes,
    }
    prob, label = compute_combined_risk(model_prob, info, is_contract)
    info["prob"] = prob
    info["label"] = label
    return info


@bot.message_handler(commands=["start"])
def welcome(message):
    get_user(message.from_user.id)
    text = (
        "⚡ **أهلاً بك في كاشف الاحتيال ومحلل الأسواق الاحترافي!**\n\n"
        "أرقام حقيقية من السوق والبلوكتشين، مؤشرات فنية واضحة، وسيناريوهات استرشادية بلا كلام إنشائي:\n\n"
        "• **تحليل عملة رقمية:** `/crypto BTC` أو `/crypto SOL` (سعر اليوم، أمس، قبل شهر، الفروق، ضغط الشراء/البيع، وخلاصة استرشادية)\n"
        "• **دراسة سهم:** `/stock AAPL` (سعر اليوم، أمس، قبل شهر، المتوسطات، RSI، MACD، دعم ومقاومة، وخلاصة استرشادية)\n"
        "• **فحص عقد ذكي:** `/contract 0x...` (التوثيق، الـ Proxy، حجم الكود، وتنبيهات المخاطر)\n"
        "• **فحص محفظة Ethereum:** أرسل العنوان `0x...` مباشرة (حتى 500 معاملة + تدفق التوكنات و`USDT`)\n\n"
        "🎁 لديك **3 فحوصات مجانية** لتجربة البوت، ثم اشتراك شهري غير محدود بـ **15 USDT**."
    )
    bot.reply_to(message, text, parse_mode="Markdown")


@bot.message_handler(commands=["vip"])
def make_vip(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ هذا الأمر مخصص لإدارة البوت فقط.")
        return
    try:
        target_id = int(message.text.split()[1])
        cursor.execute("INSERT OR IGNORE INTO users (user_id, checks, is_vip) VALUES (?, 0, 1)", (target_id,))
        cursor.execute("UPDATE users SET is_vip=1 WHERE user_id=?", (target_id,))
        conn.commit()
        bot.reply_to(message, f"✅ تم تفعيل باقة المحترفين للعميل `{target_id}` بنجاح!", parse_mode="Markdown")
        try:
            bot.send_message(target_id, "🎉 تهانينا! تم تفعيل اشتراكك غير المحدود في البوت.")
        except Exception:
            pass
    except Exception:
        bot.reply_to(message, "❌ الصيغة الصحيحة: /vip 123456789")


@bot.message_handler(commands=["stock"])
def handle_stock(message):
    parts = message.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(message, "📌 اكتب رمز السهم بعد الأمر، مثال:\n`/stock AAPL`", parse_mode="Markdown")
        return

    symbol = parts[1].upper()
    bot.reply_to(message, f"📊 جاري تجهيز التقرير الفني للسهم `{symbol}`...", parse_mode="Markdown")
    try:
        ok, res_data = fetch_yahoo_history(symbol, range_val="3mo", interval_val="1d")
        if not ok:
            bot.reply_to(message, f"⚠️ {res_data}", parse_mode="Markdown")
            return
        report = build_stock_report(symbol, res_data)
        bot.reply_to(message, report, parse_mode="Markdown")
    except Exception as e:
        bot.reply_to(message, f"⚠️ تعذر تحليل السهم حالياً: {str(e)}")


@bot.message_handler(commands=["crypto"])
def handle_crypto(message):
    parts = message.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(message, "📌 اكتب رمز العملة بعد الأمر، مثال:\n`/crypto BTC` أو `/crypto SOL`", parse_mode="Markdown")
        return

    sym = parts[1].upper()
    bot.reply_to(message, f"🪙 جاري تجهيز التقرير الشامل للعملة `{sym}`...", parse_mode="Markdown")
    try:
        ok, output = get_reliable_crypto_report(sym)
        bot.reply_to(message, output, parse_mode="Markdown")
    except Exception as e:
        bot.reply_to(message, f"⚠️ تعذر تحليل العملة حالياً: {str(e)}")


@bot.message_handler(commands=["contract"])
def handle_contract(message):
    parts = message.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(
            message,
            "📌 أرسل عنوان العقد الذكي بعد الأمر، مثال:\n`/contract 0xdAC17F958D2ee523a2206206994597C13D831ec7`",
            parse_mode="Markdown",
        )
        return

    c_addr = parts[1].strip()
    if not c_addr.startswith("0x") or len(c_addr) != 42:
        bot.reply_to(message, "❌ عنوان العقد يجب أن يبدأ بـ `0x` وطوله 42 حرفاً.", parse_mode="Markdown")
        return

    bot.reply_to(message, f"🔎 جاري فحص العقد الذكي `{c_addr}`...", parse_mode="Markdown")
    try:
        info = inspect_smart_contract(c_addr)
        if not info["has_code"]:
            bot.reply_to(
                message,
                f"ℹ️ العنوان `{c_addr}` لا يحتوي على كود عقد ذكي منشور (غالباً محفظة مستخدم عادية EOA).",
                parse_mode="Markdown",
            )
            return

        ver_status = "✅ موثّق (Verified Source)" if info["is_verified"] else "⚠️ غير موثّق (Unverified Code)"
        proxy_status = "نعم (قابل للترقية/Proxy)" if info["is_proxy"] else "لا (عقد مباشر)"
        summary_note = (
            "الكود المصدري منشور وموثّق على المستكشف، ومع ذلك تبقى مراجعة الصلاحيات والـ Proxy ضرورية."
            if info["is_verified"]
            else "الكود غير موثّق على المستكشف؛ يُنصح بمضاعفة الحذر قبل التفاعل بأموال حقيقية."
        )

        msg = (
            f"📜 **تقرير فحص العقد الذكي**\n"
            f"• العنوان: `{c_addr}`\n"
            f"• اسم العقد: **{info['contract_name']}**\n"
            f"• حالة الكود: {ver_status}\n"
            f"• حجم الكود البرمجي: **{info['code_bytes']:,} بايت**\n"
            f"• عقد وكيل (Proxy): **{proxy_status}**\n"
            f"• إصدار المترجم: `{info['compiler']}`\n\n"
            f"⚡ **خلاصة الفحص:**\n"
            f"• {summary_note}\n\n"
            f"⚖️ *تنويه شفافية: توثيق الكود لا يضمن خلوه من الثغرات أو المخاطر المالية؛ راجع الأذونات بعناية.*"
        )
        bot.reply_to(message, msg, parse_mode="Markdown")
    except Exception as e:
        bot.reply_to(message, f"⚠️ تعذر فحص العقد حالياً: {str(e)}")


@bot.message_handler(func=lambda message: True)
def check_wallet(message):
    user_id = message.from_user.id
    checks, is_vip = get_user(user_id)
    unlimited = is_admin(user_id) or (is_vip == 1)

    if not unlimited and checks >= 3:
        markup = types.InlineKeyboardMarkup()
        btn = types.InlineKeyboardButton("💳 اشترك الآن — 15 USDT شهرياً", callback_data="subscribe")
        markup.add(btn)
        bot.reply_to(
            message,
            "🔒 **أنهيت فحوصاتك المجانية الـ 3!**\n\n"
            "إذا استفدت من دقة البيانات والتفاصيل في التحليل، فعّل اشتراكك الشهري غير المحدود واحصل على فحص مفتوح للمحافظ والعقود والأسواق.",
            reply_markup=markup,
            parse_mode="Markdown",
        )
        return

    address = message.text.strip()
    if not address.startswith("0x") or len(address) != 42:
        bot.reply_to(
            message,
            "❌ أرسل عنوان محفظة Ethereum صحيح يبدأ بـ `0x`، أو استخدم `/crypto` أو `/stock` أو `/contract`.",
            parse_mode="Markdown",
        )
        return

    bot.reply_to(message, "⏳ جاري سحب معاملات المحفظة (حتى 500) والتوكنات وتحليلها...")

    ok, payload = fetch_transactions(address, limit=500)
    if not ok:
        bot.reply_to(message, f"⚠️ تعذر جلب البيانات: {payload}")
        return

    is_contract = False
    try:
        c_info = inspect_smart_contract(address)
        is_contract = bool(c_info.get("has_code"))
    except Exception:
        pass

    token_txs = fetch_token_transfers(address, limit=200)

    try:
        info = analyze_wallet_details(address, payload, token_txs, is_contract=is_contract)
    except Exception as e:
        bot.reply_to(message, f"⚠️ حدث خطأ أثناء تحليل النموذج: {str(e)}")
        return

    if not unlimited:
        checks += 1
        cursor.execute("UPDATE users SET checks=? WHERE user_id=?", (checks, user_id))
        conn.commit()
        rem_text = f"\nℹ️ المحاولات المجانية المتبقية لك: **{max(0, 3 - checks)}**"
    else:
        rem_text = "\n♾️ صلاحية غير محدودة مفعّلة"

    prob = info["prob"]
    header = info["label"]
    notes_formatted = "\n".join([f"• {n}" for n in info["notes"]])

    result = (
        f"{header}\n"
        f"📊 مؤشر المخاطر التقديري: **{prob:.1f}%** *(النموذج الأساسي: {info['model_prob']:.1f}%)*\n\n"
        f"📋 **تفاصيل النشاط (حتى {info['total_txs']} معاملة):**\n"
        f"• الصادرة: **{info['sent_count']}** | الواردة: **{info['received_count']}** | الفاشلة: **{info['failed_count']}**\n"
        f"• حجم ETH في العينة: **{info['eth_volume']:.4f} ETH**\n"
        f"• أطراف/عقود متفاعلة: **{info['counterparties_count']}**\n"
        f"• تحويلات التوكنات: **{info['token_tx_count']}** عبر **{info['tokens_count']}** رمز\n"
        f"• تدفق USDT: وارد **{info['usdt_in']:,.2f}** | صادر **{info['usdt_out']:,.2f}**\n\n"
        f"🔍 **ملاحظات التحليل:**\n{notes_formatted}"
        f"{rem_text}\n"
        f"⚖️ *تنويه شفافية: البيانات مأخوذة من سجل المعاملات الحقيقي على الشبكة، والمؤشر إرشادي وليس حكماً قطعياً.*"
    )

    bot.reply_to(message, result, parse_mode="Markdown")


@bot.callback_query_handler(func=lambda call: call.data == "subscribe")
def show_payment(call):
    msg = (
        f"💎 **الاشتراك الشهري غير المحدود (15 USDT)**\n\n"
        f"1️⃣ حوّل مبلغ **15 USDT** عبر شبكة **Tron (TRC20)** إلى العنوان التالي:\n`{MY_USDT_WALLET}`\n\n"
        f"2️⃣ أرسل لقطة شاشة للتحويل مع رقم حسابك (ID): `{call.from_user.id}` إلى حساب الدعم لتفعيل اشتراكك فوراً."
    )
    bot.send_message(call.message.chat.id, msg, parse_mode="Markdown")


print("Bot is running 24/7...")
while True:
    try:
        bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=25)
    except Exception as e:
        print(f"Polling error: {e}")
        time.sleep(5)
