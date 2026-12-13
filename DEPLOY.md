# استقرار — THE HUMAN CODE (V22)

> **وضعیت: زنده روی Railway.**
> **https://thc-workspace-production.up.railway.app**
> `GET /health` → `{"status":"ok","version":"2.2","mode":"cloud"}`

---

## ۱) لینک زنده

| چیز | مقدار |
|---|---|
| دامنه | `https://thc-workspace-production.up.railway.app` |
| پروژه | `thc-workspace` (workspace: My Workspace) |
| سرویس | `thc-workspace` · محیط `production` |
| ریپو سورس روی Railway | آپلود مستقیم CLI (بدون گیت‌هاب) |
| ورود ادمین | `samaeil@thehumancode.studio` / `Mehran@1385` |
| Supabase Site URL | روی همان دامنه ست شده ✅ |

## ۲) چرا Railway و نه Render

Render حتی برای پلن رایگان هم **کارت بانکی** می‌خواهد:

```json
{"message":"Payment information is required to complete this request.
            To add a card, visit https://dashboard.render.com/billing"}
```

این هم برای `web_service` و هم برای `static_site` رخ می‌دهد. پس تا وقتی
کارت به حساب Render اضافه نشود، کد نمی‌تواند آنجا سرویس بسازد.
کد و `deploy_render.py` آماده‌اند؛ به‌محض افزودن کارت:

```bash
RENDER_API_KEY=rnd_... SUPABASE_URL=... SUPABASE_ANON_KEY=... python3 deploy_render.py
```

## ۳) معماری فعلی

```
مرورگر ──HTTPS──> Railway (Dockerfile, python:3.12-slim)
                    │
                    ├── static/index.html   (پوستهٔ ۲۱۱ کیلوبایتی)
                    └── server.py           (stdlib، بدون وابستگی)
                          │ Bearer <user JWT>
                          ▼
                    Supabase (yikweilofdiijnwcipdy)
                      ├── Postgres + RLS   (owner = auth.uid())
                      └── Storage bucket خصوصی `attachments` (signed URL)
```

- دیسک کانتینر موقتی است؛ همهٔ داده و پیوست‌ها در Supabase هستند.
- سرور هیچ کلید service_role ندارد؛ همهٔ فراخوانی‌ها با JWT خودِ کاربر.

## ۴) متغیرهای محیطی سرویس (روی Railway ست شده)

| کلید | توضیح |
|---|---|
| `SUPABASE_URL` | `https://yikweilofdiijnwcipdy.supabase.co` |
| `SUPABASE_ANON_KEY` | کلید anon — سکرت نیست، ولی در ریپو هم نیست |
| `THC_URL_SECRET` | امضای HMAC برای `?k=` لینک فایل‌های محلی |
| `THC_MAX_ITEMS` | `2000` |

## ۵) تست‌های انجام‌شده روی نسخهٔ زنده

| تست | نتیجه |
|---|---|
| `GET /health` | 200 · `mode: cloud` |
| `GET /` | 200 · ۲۱۱٬۰۶۹ بایت · عنوان «فضای کاری · THE HUMAN CODE» |
| ورود ادمین از طریق API | 200 · uid `9e021a00-…` · توکن ۹۵۰ کاراکتری |
| ورود ادمین در مرورگر واقعی | ✅ داشبورد با دادهٔ واقعی (۳ یادداشت، ۲ سند، ۵ کار) |
| رمز غلط | 400 (نه ۵۰۰، نه ۵۰۲) |
| چرخهٔ نوشتن | create → read-back → soft-delete ✅ |
| `GET /api/state` | شمارش‌های زنده از Supabase ✅ |

## ۶) نکات عملیاتی

- **خوابیدن:** پلن Free رِیل‌وی سرویس را بعد از ۵–۱۰ دقیقه بی‌ترافیک
  می‌خوابانَد؛ اولین بازدید بعدی ۵–۱۵ ثانیه بیدار شدن دارد.
- **ریت‌لیمیت ورود:** ۵ تلاش در ۳۰۰ ثانیه. برای تست پشت‌سرهم، ۵ دقیقه صبر
  یا ری‌استارت سرویس.
- **دیپلوی بعدی:** از پوشهٔ ریپو (که Dockerfile دارد):
  ```bash
  RAILWAY_TOKEN=<project-token> railway up --ci -s thc-workspace -e production
  ```
- **توکن‌ها:** توکن گیت‌هاب (`ghp_…`) و Render (`rnd_…`) و Railway را بعد از
  کار Revoke کن؛ هیچ‌کدام در ریپو یا فایل‌ها نیستند.

## ۷) دامنهٔ اختصاصی (اختیاری)

اگر خواستی `app.thehumancode.studio` روی همین سرویس بنشیند:
Railway → سرویس → Settings → Networking → Custom Domain → CNAME نشان‌داده‌شده
را در DNS اضافه کن، بعد `Site URL` در Supabase را به همان تغییر بده.
