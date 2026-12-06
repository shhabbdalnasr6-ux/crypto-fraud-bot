import telebot
from telebot import types
import requests
import joblib
import pandas as pd
import sqlite3
import threading
import os
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

TELEGRAM_TOKEN = "9128223901:AAGeFa1KWlI-wrsLl0q56SzV1txKTiKryVc".strip()
ETHERSCAN_API_KEY = "8S5EXY72QCD8XPS6IT15WZY7DNJSNZA6CI".strip()
MY_USDT_WALLET = "TPr2e4FvrVhwp7jvPdNXUqEcDvmQRmsfdC".strip()

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running 24/7!")

port = int(os.environ.get("PORT", 8080))
threading.Thread(target=lambda: HTTPServer(('0.0.0.0', port), HealthCheckHandler).serve_forever(), daemon=True).start()

# المنبّه الذي يزور البوت كل 10 دقائق ليمنعه من النوم
threading.Thread(target=lambda: [time.sleep(600) or requests.get("https://onrender.com") for _ in iter(int, 1)], daemon=True).start()

bot = telebot.TeleBot(TELEGRAM_TOKEN)
model = joblib.load("fraud_model.pkl")

conn = sqlite3.connect("users.db", check_same_thread=False)
cursor = conn.cursor()
cursor.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, checks INTEGER DEFAULT 0, is_vip INTEGER DEFAULT 0)")
conn.commit()

def get_user(user_id):
    cursor.execute("SELECT checks, is_vip FROM users WHERE user_id=?", (user_id,))
    row = cursor.fetchone()
    if not row:
        cursor.execute("INSERT INTO users (user_id, checks, is_vip) VALUES (?, 0, 0)", (user_id,))
        conn.commit()
        return 0, 0
    return row

@bot.message_handler(commands=['start'])
def welcome(message):
    get_user(message.from_user.id)
    bot.reply_to(message, "أهلاً بك في كاشف الاحتيال الذكي! 🛡️\nلديك **3 فحوصات مجانية**.\nأرسل لي أي عنوان محفظة Ethereum (يبدأ بـ 0x) وسأفحصها لك فوراً.", parse_mode="Markdown")

@bot.message_handler(commands=['vip'])
def make_vip(message):
    try:
        target_id = int(message.text.split()[1])
        cursor.execute("UPDATE users SET is_vip=1 WHERE user_id=?", (target_id,))
        conn.commit()
        bot.reply_to(message, f"✅ تم تفعيل باقة المحترفين للعميل {target_id} بنجاح!")
        bot.send_message(target_id, "🎉 تهانينا! تم تفعيل اشتراكك غير المحدود في البوت.")
    except:
        bot.reply_to(message, "❌ الصيغة الصحيحة: /vip 123456789")

@bot.message_handler(func=lambda message: True)
def check_wallet(message):
    user_id = message.from_user.id
    checks, is_vip = get_user(user_id)

    if is_vip == 0 and checks >= 3:
        markup = types.InlineKeyboardMarkup()
        btn = types.InlineKeyboardButton("💳 طريقة الاشتراك (15 USDT)", callback_data="subscribe")
        markup.add(btn)
        bot.reply_to(message, "⚠️ **انتهت محاولاتك المجانية الـ 3!**\nللاستمرار في فحص المحافظ وحماية أموالك، اشترك في الباقة الشهرية غير المحدودة.", reply_markup=markup, parse_mode="Markdown")
        return

    address = message.text.strip()
    if not address.startswith("0x") or len(address) != 42:
        bot.reply_to(message, "❌ الرجاء إرسال عنوان محفظة Ethereum صحيح يبدأ بـ 0x.")
        return

    bot.reply_to(message, "⏳ جاري سحب معاملات المحفظة وتحليلها بالذكاء الاصطناعي...")

    try:
        url = "https://etherscan.io"
        params = {
            "chainid": "1",
            "module": "account",
            "action": "txlist",
            "address": address,
            "page": "1",
            "offset": "100",
            "sort": "desc",
            "apikey": ETHERSCAN_API_KEY
        }
        headers = {"User-Agent": "Mozilla/5.0"}
        res = requests.get(url, params=params, headers=headers, timeout=15)

        if not res.text.strip().startswith("{"):
            # مصدر احتياطي مجاني ومفتوح (Blockscout) إذا حظر Etherscan الطلب
            backup_url = f"https://blockscout.com{address}&page=1&offset=100&sort=desc"
            res = requests.get(backup_url, headers=headers, timeout=15)

        response = res.json()

        if response.get("status") != "1" or not isinstance(response.get("result"), list):
            msg_err = response.get("result", "لم يتم العثور على معاملات")
            bot.reply_to(message, f"⚠️ تعذر جلب البيانات: {msg_err}")
            return

        txs = response["result"]
        sent_txs = [tx for tx in txs if tx.get("from", "").lower() == address.lower()]
        received_txs = [tx for tx in txs if tx.get("to", "").lower() == address.lower()]

        features = pd.DataFrame(0, index=[0], columns=model.feature_names_in_)
        if 'Sent tnx' in features.columns: features['Sent tnx'] = len(sent_txs)
        if 'Received Tnx' in features.columns: features['Received Tnx'] = len(received_txs)
        if 'Total transactions (including tnx to create contract' in features.columns:
            features['Total transactions (including tnx to create contract'] = len(txs)

        prob = model.predict_proba(features)[0][1] * 100

        if is_vip == 0:
            checks += 1
            cursor.execute("UPDATE users SET checks=? WHERE user_id=?", (checks, user_id))
            conn.commit()
            rem_text = f"\nℹ️ المحاولات المجانية المتبقية لك: **{3 - checks}**"
        else:
            rem_text = "\n⭐ عضوية VIP غير محدودة"

        if prob > 50:
            result = f"🔴 **تحذير: محفظة عالية الخطورة!**\n📊 نسبة الاحتيال المتوقعة: **{prob:.1f}%**\n🔄 المعاملات المفحوصة: آخر {len(txs)} معاملة{rem_text}"
        else:
            result = f"🟢 **المحفظة تبدو آمنة**\n📊 نسبة الخطورة: **{prob:.1f}%**\n🔄 المعاملات المفحوصة: آخر {len(txs)} معاملة{rem_text}"

        bot.reply_to(message, result, parse_mode="Markdown")

    except Exception as e:
        bot.reply_to(message, f"⚠️ حدث خطأ أثناء الفحص، حاول مرة أخرى: {str(e)}")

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
