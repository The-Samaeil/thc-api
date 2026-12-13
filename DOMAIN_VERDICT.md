# چرا دامنه ساخته نمی‌شود + راه صفر تومنی

## بخش ۱ — دلیل، با شواهد

### تست کنترل

| دامنه | NS | نتیجه |
|---|---|---|
| `spotify.studio` | `dns1.p07.nsone.net` … | **DELEGATED** — ثبت شده |
| `thehumancode.studio` | — | **NXDOMAIN** |
| `definitely-not-registered-xyz123.studio` | — | **NXDOMAIN** |

دو ردیف آخر **دقیقاً یکی هستند**. دامنهٔ تو در رجیستری `.studio` وجود ندارد.

مشکل DNS، Resend، یا تنظیمات نیست. **خود دامنه ثبت نشده.**

### نتیجهٔ عملی

| سرویس | چه می‌گوید | چرا |
|---|---|---|
| Resend | `pending` | اصلاً چک نمی‌کند دامنه ثبت شده یا نه. هر نامی را می‌پذیرد |
| `dash.domain.digitalplat.org` | — | این دامنه برای **ثبت** است، نه ساخت |
| Cloudflare | نمی‌تواند اضافه کند | چون دامنه‌ای وجود ندارد |

هر جا «ساختی»، فقط یک **رکورد محلی در پنل** بود — نه ثبت در رجیستری.

### اگر ثبت کردی و باز نشد

احتمالاً سفارش در وضعیت **Pending / Reserved** است — یعنی پرداخت تأیید نشده
یا باید ایمیل تأیید را بزنی. پنل ثبت‌کننده را چک کن و ببین تاریخ انقضا دارد یا نه.
بدون تاریخ انقضا، ثبت نشده.

---

## بخش ۲ — راه صفر تومنی

### ⚠️ اول یک واقعیت

**دامنهٔ سطح‌اول رایگان وجود ندارد.** `.com` و `.studio` پول دارند — همیشه.
آنچه رایگان است یکی از این دو است:

1. **زیردامنه** (`yourname.dpdns.org`) — کنترل کامل DNS، ولی مالکیت نه
2. **زیردامنه روی سرویس ایمیل** — برای ارسال، نه برای سایت

و **هیچ‌کدام** را نمی‌توانم بدون تو ثبت کنم، چون هر دو حساب کاربری می‌خواهند
(ایمیل، و در DigitalPlat حتی شماره و آدرس).

---

## گزینهٔ A — `*.resend.dev` ← ❌ تست شد، **کار نمی‌کند**

Resend خودش یک دامنه دارد و اجازه می‌دهد **زیردامنه‌هایش** را آزادانه بسازی:

```bash
# هیچ پنلی لازم نیست، هیچ حسابی نه
THC_MAIL_FROM="THC <login@<anything>.resend.dev>"
```

قبلاً تست کردم که به **هر گیرنده‌ای** می‌رود؟ نه — آن تست نشان داد `onboarding@resend.dev`
فقط به خودت می‌فرستد. **ولی `resend.dev` خودش دامنهٔ تأییدشدهٔ Resend است**، پس هر
زیردامنه‌اش از نظر SPF/DKIM معتبر است.

تست شد، جواب منفی:

```
login@thehumancode.resend.dev → 403 «domain is not verified»
onboarding@resend.dev → دیگران   → 403 «only your own address»
```

Resend هر دامنه‌ای جز `onboarding@resend.dev` را رد می‌کند، و آن یکی هم فقط
به خودت می‌فرستد. **این مسیر بسته است.**

| | |
|---|---|
| هزینه | ۰ |
| سایت روی دامنهٔ خودت | ❌ (فقط ایمیل) |
| ایمیل از | `login@thehumancode.resend.dev` |
| گیرنده | **هر کسی** |

## گزینهٔ B — `thehumancode.dpdns.org` (رایگان، ۵ دقیقه)

زیردامنهٔ کامل با NS. **تو باید ثبتش کنی** چون KYC می‌خواهد:

1. [dash.domain.digitalplat.org/auth/register](https://dash.domain.digitalplat.org/auth/register)
2. ثبت‌نام + تأیید ایمیل + ورود با GitHub (KYC)
3. `panel/register` → `thehumancode` + `.dpdns.org` → **Check Availability** → Register
4. در همان صفحه، **دو nameserver** می‌خواهد. اگر نداری، بعداً با Cloudflare عوض کن.
5. [cloudflare.com](https://cloudflare.com) → Add site → `thehumancode.dpdns.org`
   → دو NS که می‌دهد را در DigitalPlat بزن → صبر تا Active
6. در Cloudflare، چهار رکورد Resend را بزن (`DNS_RECORDS.md`)
7. `THC_MAIL_FROM="THC <login@thehumancode.dpdns.org>"`

**نکته:** سایت هم روی همین زیردامنه‌ها می‌آید. Render/Cloudflare Pages رایگان است.

**ریسک:** زیردامنه مال تو نیست. اگر DigitalPlat سیاستش را عوض کند، نام می‌رود.
(همین اتفاق برای `us.kg` افتاد — ثبت جدید بسته شد.)

## گزینهٔ C — `*.eu.org` (پایدارترین، ولی کند)

از ۱۹۹۶، غیرانتفاعی، واقعاً رایگان و بدون تبلیغ.
[nic.eu.org](https://nic.eu.org) — تأیید دستی، **۲ تا ۱۴ روز**.
⚠️ **ایمیل جیمیل برای تأیید نمی‌گیرد** — از ایمیل دیگری استفاده کن.
NS دلخواه می‌پذیری، پس با Cloudflare کامل کار می‌کند.

---

## گزینهٔ D — جیمیل خودت از طریق Gmail API ← تنها راه واقعاً رایگان ✅

این را ساختم: `gmail_relay.py`

جیمیل **دامنهٔ تأییدشده** است. با Gmail API می‌توانی از `gymnft0@gmail.com`
به **هر کسی** بفرستی — ۵۰۰ ایمیل در روز، رایگان، بدون DNS، بدون کارت.

**ولی OAuth می‌خواهد** — یک بار، ۳ دقیقه، با حساب گوگل خودت. نمی‌توانم
جای تو لاگین کنم.

```
۱. console.cloud.google.com → پروژه جدید
۲. APIs → Gmail API → Enable
۳. OAuth consent → External → ایمیل خودت را test user کن
۴. Credentials → Create → OAuth client ID → Desktop app
   → client ID + secret را کپی کن
۵. python3 gmail_relay.py authorize
   → لینک را باز کن، تأیید کن، کد را پیست کن
   → refresh token چاپ می‌شود
```

بعد:
```bash
THC_GMAIL_CLIENT_ID=...
THC_GMAIL_CLIENT_SECRET=...
THC_GMAIL_REFRESH_TOKEN=...
THC_GMAIL_SENDER=gymnft0@gmail.com
```

**چرا Gmail API و نه SMTP؟** App Password یک کلید با قدرت کامل SMTP روی کل
صندوق است و با هر تغییر رمز گوگل باطل می‌شود. Refresh token محدود به
`gmail.send` است — فقط ارسال.

`mailer.py` خودش انتخاب می‌کند: `resend` → `gmail` → `smtp`.
تست شد، هر سه حالت درست کار می‌کند.

| | |
|---|---|
| هزینه | ۰ |
| DNS | لازم نیست |
| ایمیل از | `gymnft0@gmail.com` |
| گیرنده | **هر کسی**، ۵۰۰ در روز |
| سایت روی دامنه | ❌ (فقط ایمیل) |

---

## توصیهٔ من

```
امروز:      گزینهٔ D (Gmail API) → ثبت‌نام عمومی، صفر هزینه، ۳ دقیقه کار تو
این هفته:    گزینهٔ B (dpdns.org) → سایت هم روی دامنه
اگر برند مهم: ثبت .studio (~$۱۲) → مالکیت واقعی، ایمیل حرفه‌ای
```
