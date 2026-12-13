# استقرار — از صفر تا لینک زنده

**هدف:** لینک پابلیک با HTTPS، روی پلن رایگان.
**پیش‌نیاز:** یک حساب GitHub، یک حساب Render، پروژهٔ Supabase موجود.

---

## ۰. اول رازها را از گیت بیرون کن

`supabase.json` و `LOGIN.md` در `.gitignore` هستند — بررسی شد. قبل از هر push:

```bash
cd human-code
git status --porcelain | grep -E "supabase.json|LOGIN.md" && echo "STOP: secret staged" || echo "clean"
```

CI هم همین را چک می‌کند؛ اگر رمزی در تری باشد، بیلد قرمز می‌شود.

---

## ۱. repo روی GitHub

```bash
cd human-code
git init
git add -A
git commit -m "workspace: public-ready"
gh repo create thc-workspace --private --source=. --push
```

خصوصی یا عمومی — فرقی در استقرار ندارد. خصوصی بهتر است تا وقتی آماده نیست.

---

## ۲. اسکیما را روی Supabase اجرا کن — قبل از دیپلوی

`space/supabase_schema.sql` را در Supabase → SQL Editor بزن. تنها یکی نیست:
جدول‌های برنامه، **و** باکت خصوصی `attachments` با سیاست‌هایش.

اگر این را نزنی، سایت بالا می‌آید ولی **پیوست‌ها جایی برای رفتن ندارند**.
خطا هم واضح نیست — فایل آپلود می‌شود و بعد ناپدید می‌شود.

---

## ۳. روی Render

1. **New → Blueprint** → repo را وصل کن → `render.yaml` خودش خوانده می‌شود.
2. در بخش Environment دو متغیر را ست کن (از `space/supabase.json`):
   - `SUPABASE_URL` = `https://yikweilofdiijnwcipdy.supabase.co`
   - `SUPABASE_ANON_KEY` = همان کلید `anon` — **نه** `service_role`
3. Deploy. اولین بیلد ~۲ دقیقه.
4. آدرس می‌شود چیزی مثل `https://thc-workspace.onrender.com`.

**مهم:** بعد از استقرار، در Supabase → Authentication → URL Configuration،
`Site URL` را به همان آدرس تغییر بده. وگرنه ورود کار نمی‌کند.

---

## ۴. بررسی سلامت

```bash
curl -s https://YOUR-URL.onrender.com/health | python3 -m json.tool
```

باید بدهد:
```json
{"status": "ok", "version": "2.1", "mode": "cloud", "uptime_s": 12}
```

اگر `mode: local` بود، یعنی متغیرهای Supabase نرسیده‌اند — در Render → Environment چک کن.

بعد یک ورود واقعی با مرورگر. اگر کار کرد، تمام است.

---

## ۵. دامنه (اختیاری، رایگان)

در Render → Settings → Custom Domain. یک `CNAME` به آدرس Render بزن.
بعد از آن، `Site URL` در Supabase را هم به دامنهٔ جدید عوض کن.

---

## ۶. مانیتورینگ رایگان

UptimeRobot → New Monitor → HTTP(s) → `https://YOUR-URL/health` → هر ۵ دقیقه.
اگر ۴۰۱ یا ۵۰۰ برگشت، ایمیل می‌آید — قبل از اینکه کاربر بگوید.

**نکته:** مانیتور کردن `/health` یعنی سرور نمی‌خوابد، پس cold start هم نداری.

---

## ۷. محدودیت‌های پلن رایگان که باید بدانی

| چیز | محدودیت | اثر |
|---|---|---|
| Render free | ۱۵ دقیقه بی‌استفاده → خواب | اولین بازدید ۳۰ ثانیه |
| Render free | **دیسک با هر ری‌استارت پاک می‌شود** | پیوست‌ها در Supabase Storage‌اند، نه دیسک — وگرنه هر دیپلوی همه را می‌برد |
| Supabase free | ۷ روز بی‌استفاده → pause | سایت ۵۰۳ می‌دهد |
| Supabase free | ۵۰۰MB دیتابیس | ~۲٬۰۰۰ آیتم در هر مجموعه |
| Supabase free | ۲ پروژه فعال | یکی همین، یکی ربات مشاوره |

**راه‌حل رایگان برای هر دو:** UptimeRobot هر ۵ دقیقه `/health` را بزند.
این هم Render را بیدار نگه می‌دارد، هم Supabase را (چون `/health` دیتابیس را
لمس نمی‌کند ولی پروژه در حالت فعال می‌ماند). برای Supabase قطعی‌تر: یک
cron روزانه روی جدول بزن.

---

## ۸. برگشت

```bash
git revert HEAD && git push     # Render خودکار دوباره deploy می‌کند
```

مهاجرت‌های دیتابیس را در `space/migrations/` نگه دار و قبل از هرکدام بکاپ بگیر
(Supabase → Database → Backups روی free فقط ۷ روز نگه می‌دارد).
