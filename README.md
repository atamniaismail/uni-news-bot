# University Internal News Telegram Notifier

بوت مستقل يفحص صفحة الإعلانات الداخلية لجامعة سوق أهراس، وعند ظهور إعلان جديد يرسل رسالة إلى Telegram.

الفكرة المهمة: الصفحة تحتاج تسجيل دخول وبها تحقق Cloudflare، لذلك السكريبت لا يحاول تجاوز التحقق. في أول مرة تفتح المتصفح وتسجل الدخول يدوياً، ثم يحفظ جلسة الدخول في ملف `storage_state.json` ويستخدمها لاحقاً للفحص.

## 1. إنشاء بوت Telegram

1. افتح Telegram وتحدث مع `@BotFather`.
2. أنشئ بوتاً جديداً وخذ `TELEGRAM_BOT_TOKEN`.
3. احصل على رقم حسابك `TELEGRAM_CHAT_ID` من `@userinfobot` أو أي بوت مشابه.

## 2. التثبيت

من داخل هذا المجلد:

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env
```

ثم افتح ملف `.env` وضع:

```env
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

## 3. تسجيل الدخول أول مرة

```bash
python uni_news_bot.py init-login
```

سيفتح المتصفح. أدخل البريد وكلمة المرور وأكمل تحقق Cloudflare إن ظهر، ثم انتظر حتى تصل إلى صفحة الإعلانات. بعد ذلك ارجع للنافذة السوداء واضغط Enter لحفظ الجلسة.

## 4. اختبار فحص واحد

```bash
python uni_news_bot.py check
```

في أول تشغيل سيحفظ الإعلانات الموجودة بدون إرسالها، حتى لا يزعجك برسائل قديمة. في المرات التالية سيرسل الجديد فقط.

لإجبار إرسال كل ما يراه حالياً:

```bash
python uni_news_bot.py check --notify-existing
```

## 5. تشغيل مستمر

```bash
python uni_news_bot.py run
```

سيفحص كل `CHECK_INTERVAL_SECONDS` ثانية، والقيمة الافتراضية 300 ثانية.

## ملاحظة عن اختيار الإعلانات

السكريبت يستعمل كاشفاً عاماً للإعلانات من الروابط والعناصر النصية. إذا وجدت أنه يلتقط أشياء كثيرة أو قليلة، ضع CSS selector في `.env`:

```env
NEWS_ITEM_SELECTOR=.news-item
```

