import os
import time
import sqlite3
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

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


def fetch_stock_series(ticker: str, range_val="3mo", interval_val="1d"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
    params = {"range": range_val, "interval": interval_val}
    headers = {"User-Agent": "Mozilla/5.0"}

    res = requests.get(url, params=params, headers=headers, timeout=20)
    if res.status_code != 200:
        return False, f"تعذر الوصول لبيانات السهم `{ticker}` (رمز الحالة {res.status_code})."

    data = res.json()
    chart = data.get("chart", {})
    results = chart.get("result")
    if not results:
        err_desc = (chart.get("error") or {}).get("description", "رمز السهم غير موجود أو غير مدعوم.")
        return False, f"لم يتم العثور على بيانات للسهم `{ticker}`: {err_desc}"

    item = results[0]
    meta = item.get("meta", {})
    quotes = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [float(c) for c in (quotes.get("close") or []) if c is not None]
    highs = [float(h) for h in (quotes.get("high") or []) if h is not None]
    lows = [float(l) for l in (quotes.get("low") or []) if l is not None]

    if not closes:
        return False, f"لا توجد بيانات سعرية كافية للسهم `{ticker}`."

    current_price = float(meta.get("regularMarketPrice") or closes[-1])
    prev_close = float(meta.get("chartPreviousClose") or (closes[-2] if len(closes) > 1 else current_price))
    change_pct = ((current_price - prev_close) / prev_close * 100) if prev_close else 0.0

    return True, {
        "ticker": ticker,
        "currency": meta.get("currency", "USD"),
        "current_price": current_price,
        "change_pct": change_pct,
        "high": max(highs) if highs else max(closes),
        "low": min(lows) if lows else min(closes),
        "closes": closes,
    }


def build_stock_report(symbol: str, info: dict):
    closes = info["closes"]
    ma20 = sum(closes[-20:]) / min(len(closes), 20)
    ma50 = sum(closes[-50:]) / min(len(closes), 50)
    rsi14 = calc_rsi(closes, 14)
    macd_val, signal_val, _ = calc_macd(closes)

    price = info["current_price"]
    fmt = ".4f" if price < 1 else ".2f"

    if price > ma20 and ma20 >= ma50:
        trend = "اتجاه صاعد إيجابي على المدى القصير والمتوسط"
    elif price < ma20 and ma20 <= ma50:
        trend = "اتجاه هابط أو ضغط بيعي على المدى القصير والمتوسط"
    else:
        trend = "حركة عرضية / تذبذب وانتظار تأكيد الاتجاه"

    if rsi14 is None:
        rsi_text = "غير متوفر"
    elif rsi14 >= 70:
        rsi_text = f"**{rsi14:.1f}** (تشبع شرائي محتمل)"
    elif rsi14 <= 30:
        rsi_text = f"**{rsi14:.1f}** (تشبع بيعي محتمل)"
    else:
        rsi_text = f"**{rsi14:.1f}** (منطقة متوازنة)"

    if macd_val is not None and signal_val is not None:
        macd_pos = "إيجابي (فوق خط الإشارة)" if macd_val >= signal_val else "سلبي (تحت خط الإشارة)"
        macd_text = f"MACD: **{macd_val:.4f}** | Signal: **{signal_val:.4f}** ({macd_pos})"
    else:
        macd_text = "غير متوفر لعدم كفاية الشموع"

    return (
        f"📈 **دراسة سهم: `{symbol}`** ({info['currency']})\n"
        f"• السعر الحالي: **{price:{fmt}}** ({info['change_pct']:+.2f}%)\n"
        f"• متوسط 20 (MA20): **{ma20:{fmt}}** | متوسط 50 (MA50): **{ma50:{fmt}}**\n"
        f"• مدى 3 أشهر: أعلى **{info['high']:{fmt}}** — أدنى **{info['low']:{fmt}}**\n"
        f"• مؤشر RSI (14): {rsi_text}\n"
        f"• مؤشر MACD: {macd_text}\n"
        f"• القراءة الفنية: **{trend}**\n\n"
        f"💡 *ملاحظة: قراءة فنية مبسطة من بيانات السوق وليست توصية استثمارية.*"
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
        "price_change_percentage": "24h",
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
    high_24h = float(info.get("high_24h") or price_today)
    low_24h = float(info.get("low_24h") or price_today)
    volume_24h = float(info.get("total_volume") or 0.0)
    market_cap = float(info.get("market_cap") or 0.0)

    denom = 1.0 + (change_24h / 100.0)
    price_yesterday = (price_today / denom) if denom != 0 else price_today

    buy_share_pct = None
    sell_share_pct = None
    trades_count_24h = None

    try:
        kl_url = "https://api.binance.com/api/v3/klines"
        kl_params = {"symbol": bn_pair, "interval": "1h", "limit": 24}
        kl_res = requests.get(kl_url, params=kl_params, headers=headers, timeout=15)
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

    volatility_pct = ((high_24h - low_24h) / low_24h * 100.0) if low_24h > 0 else 0.0
    fmt = ".4f" if price_today < 1 else ".2f"

    if buy_share_pct is not None and sell_share_pct is not None:
        flow_section = (
            f"• **ضغط الشراء (متغير):** **{buy_share_pct:.1f}%** مقابل ضغط بيع **{sell_share_pct:.1f}%** (حسب حجم التنفيذ الفوري 24 ساعة)\n"
            f"• **عدد الصفقات المنفذة (24 ساعة):** **{trades_count_24h:,}** صفقة *(يمثل عدد الصفقات المنفذة، وليس عدداً حصرياً لأشخاص منفردين)*\n"
        )
    else:
        flow_section = "• **بيانات ضغط الشراء/البيع:** غير متاحة لحظياً من المصدر الثانوي، يُعتمد على سعر السوق وحجم التداول.\n"

    report = (
        f"🪙 **تحليل العملة: `{sym}`**\n\n"
        f"💵 **الأسعار:**\n"
        f"• سعر اليوم (الحالي): **{price_today:{fmt}} USD**\n"
        f"• سعر أمس (تقديري من تغير 24h): **{price_yesterday:{fmt}} USD**\n"
        f"• التغير خلال 24 ساعة: **{change_24h:+.2f}%**\n"
        f"• مدى 24 ساعة: أعلى **{high_24h:{fmt}}** — أدنى **{low_24h:{fmt}}** (تذبذب متغير: **{volatility_pct:.2f}%**)\n\n"
        f"📊 **السيولة والنشاط:**\n"
        f"• حجم التداول (24 ساعة): **${volume_24h:,.0f}**\n"
        f"• القيمة السوقية: **${market_cap:,.0f}**\n"
        f"{flow_section}\n"
        f"📌 *تنويه: الأسعار وحجوم التداول من واجهات سوق عامة؛ لا توجد جهة عامة تمنح إحصاءً دقيقاً 100% لعدد الأشخاص المشترين والبائعين في كل المنصات معاً، وهذه القراءة تحليلية وليست توصية استثمارية.*"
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


def compute_combined_risk(model_prob: float, info: dict, is_contract: bool) -> float:
    total = max(info["total_txs"], 1)
    fail_ratio = info["failed_count"] / total
    diversity_ratio = info["counterparties_count"] / total

    adjustment = 0.0
    if fail_ratio > 0.15:
        adjustment += 6.0
    if diversity_ratio < 0.05 and total >= 20:
        adjustment += 5.0
    if is_contract:
        adjustment -= 8.0

    return max(1.0, min(99.0, model_prob + adjustment))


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
    info["prob"] = compute_combined_risk(model_prob, info, is_contract)
    return info


@bot.message_handler(commands=["start"])
def welcome(message):
    get_user(message.from_user.id)
    bot.reply_to(
        message,
        "أهلاً بك في كاشف الاحتيال ومحلل الأسواق! 🛡️📈\n\n"
        "• **فحص محفظة Ethereum:** أرسل عنوان المحفظة (يبدأ بـ `0x`) حتى 500 معاملة + تتبع التوكنات و`USDT`.\n"
        "• **فحص عقد ذكي:** `/contract 0x...`\n"
        "• **دراسة سهم (مع RSI و MACD):** `/stock AAPL`\n"
        "• **تحليل عملة رقمية:** `/crypto BTC` أو `/crypto SOL`\n"
        "• لديك **3 فحوصات مجانية** للمحافظ (وللمشرف صلاحية غير محدودة).",
        parse_mode="Markdown",
    )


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
    bot.reply_to(message, f"📊 جاري تحليل السهم `{symbol}` (السعر، المتوسطات، RSI، MACD)...", parse_mode="Markdown")
    try:
        ok, res_data = fetch_stock_series(symbol, range_val="3mo", interval_val="1d")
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
    bot.reply_to(message, f"🪙 جاري جلب بيانات `{sym}` المحدثة...", parse_mode="Markdown")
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

        msg = (
            f"📜 **تقرير فحص العقد الذكي**\n"
            f"• العنوان: `{c_addr}`\n"
            f"• اسم العقد: **{info['contract_name']}**\n"
            f"• حالة الكود: {ver_status}\n"
            f"• حجم الكود البرمجي: **{info['code_bytes']:,} بايت**\n"
            f"• عقد وكيل (Proxy): **{proxy_status}**\n"
            f"• إصدار المترجم: `{info['compiler']}`\n\n"
            f"⚠️ *توثيق الكود لا يضمن خلوه من الثغرات أو المخاطر المالية؛ راجع الأذونات بعناية.*"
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
        btn = types.InlineKeyboardButton("💳 طريقة الاشتراك (15 USDT)", callback_data="subscribe")
        markup.add(btn)
        bot.reply_to(
            message,
            "⚠️ **انتهت محاولاتك المجانية الـ 3!**\nللاستمرار في فحص المحافظ وحماية أموالك، اشترك في الباقة الشهرية غير المحدودة.",
            reply_markup=markup,
            parse_mode="Markdown",
        )
        return

    address = message.text.strip()
    if not address.startswith("0x") or len(address) != 42:
        bot.reply_to(
            message,
            "❌ أرسل عنوان محفظة Ethereum صحيح يبدأ بـ `0x`، أو استخدم `/stock` أو `/crypto` أو `/contract`.",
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
    header = "🔴 **تحذير: محفظة عالية الخطورة!**" if prob > 50 else "🟢 **المحفظة تبدو منخفضة الخطورة نسبياً**"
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
        f"⚠️ *مؤشر إرشادي مبني على عينة المعاملات وليس حكماً قطعياً.*"
    )

    bot.reply_to(message, result, parse_mode="Markdown")


@bot.callback_query_handler(func=lambda call: call.data == "subscribe")
def show_payment(call):
    msg = (
        f"💎 **الاشتراك الشهري غير المحدود (15 USDT)**\n\n"
        f"1️⃣ حوّل مبلغ **15 USDT** عبر شبكة **Tron (TRC20)** إلى العنوان التالي:\n`{MY_USDT_WALLET}`\n\n"
        f"2️⃣ أرسل لقطة شاشة للتحويل مع رقم حسابك (ID): `{call.from_user.id}` إلى حساب الدعم الخاص بنا لتفعيل اشتراكك فوراً."
    )
    bot.send_message(call.message.chat.id, msg, parse_mode="Markdown")


print("✅ البوت يعمل الآن 24/7...")
bot.infinity_polling()
