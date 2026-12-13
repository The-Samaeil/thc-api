# دامنه را به Resend وصل کن — ۱۵ دقیقه

دامنه ساخته شد، ولی هنوز **دو کار** مانده. بدون این‌ها هنوز فقط به ایمیل خودت می‌رود.

---

## الان در چه وضعیتی هستیم (تست واقعی، همین حالا)

```
thehumancode.studio → DNS ندارد (اصلاً resolve نمی‌شود)
ارسال از login@thehumancode.studio → 403
  "The thehumancode.studio domain is not verified"
ارسال به gymnft0+other@gmail.com   → 403
  "You can only send testing emails to your own email address"
```

یعنی هر دو مانع سر جایشان هستند.

---

## قدم ۱ — دامنه را در Resend اضافه کن

1. [resend.com/domains](https://resend.com/domains) → **Add Domain**
2. بنویس: `thehumancode.studio`
3. **Region**: نزدیک‌ترین به کاربرانت. برای ایران/اروپا `eu-west-1` (ایرلند).
4. **Add** بزن.

Resend سه رکورد نشانت می‌دهد. شکلشان **همیشه** شبیه این است (مقادیر یکتا هستند —
از داشبورد کپی کن، از این فایل نه):

| Type | Name | Value | چیست |
|---|---|---|---|
| `MX` | `send.thehumancode.studio` | `feedback-smtp.eu-west-1.amazonses.com` (اولویت ۱۰) | برگشت ایمیل (bounce) |
| `TXT` | `send.thehumancode.studio` | `v=spf1 include:amazonses.com ~all` | SPF — مجاز بودن Resend |
| `TXT` | `resend._domainkey.thehumancode.studio` | `p=MIGfMA0GCS...` (کلید بلند) | DKIM — امضای پیام |

> اگر داشبورد `CNAME` نشان داد به‌جای TXT دوم، همان را بزن — Resend بعد از
> آگوست ۲۰۲۶ برای دامنه‌های جدید CNAME هم می‌دهد. **آنچه داشبورد می‌گوید، نه این جدول.**

## قدم ۲ — رکوردها را در DNS بزن

در پنل جایی که دامنه را خریدی (Namecheap / Cloudflare / GoDaddy / …).

**اگر Cloudflare است:** حتماً **ابر نارنجی را خاکستری** کن (DNS only).
رکوردهای ایمیل نباید پروکسی شوند — Resend صریحاً هشدار می‌دهد.

**نکتهٔ مهم:** نام‌ها را با `send.` و `resend._domainkey.` بزن — نه روی ریشه.
اگر پنل خودش دامنه را اضافه می‌کند، `send` را در فیلد Name بنویس نه دامنهٔ کامل.

## قدم ۳ — تأیید

در Resend دکمهٔ **Verify DNS Records** را بزن. معمولاً **۱۵ دقیقه**، بدترین حالت **۷۲ ساعت**.

وقتی سبز شد، از اینجا تست کن:

```bash
cd space
THC_RESEND_KEY=... python3 mailer.py خودت@gmail.com
```

باید بگوید `sent via resend:...`

## قدم ۴ — یک خط عوض کن

```bash
THC_MAIL_FROM="THE HUMAN CODE <login@thehumancode.studio>"
```

سرور را ری‌استارت کن. تمام — حالا **هر کسی** با هر ایمیلی می‌تواند ثبت‌نام کند.

---

## چطور بفهمی DNS درست شده (بدون انتظار)

```bash
# باید رکوردها را ببینی
nslookup -type=TXT send.thehumancode.studio
nslookup -type=MX send.thehumancode.studio
nslookup -type=TXT resend._domainkey.thehumancode.studio
```

یا از هر جای دنیا: [dnschecker.org](https://dnschecker.org)

**اگر دامنهٔ اصلی هم A record ندارد** (الان ندارد!)، اضافه‌اش کن — وگرنه سایت
خودت هم باز نمی‌شود. یک `A` روی `@` به IP هاستت.

---

## اگر دامنه هنوز propagete نشده

DNS تازه ساخته‌شده ممکن است تا چند ساعت طول بکشد. تا آن موقع:

- **کد برای خودت کار می‌کند** — که همهٔ تست‌ها را با آن انجام دادیم.
- **هر کس دیگری** پیام `503` می‌گیرد: «سرویس ایمیل هنوز دامنه را تأیید نکرده».
  این پیام دقیق است، نه گنگ — کسی سردرگم نمی‌شود.

---

## تنها چیزی که من نمی‌توانم ببینم

کلیدی که دادی **فقط ارسال** است (`restricted_api_key`). پس نمی‌توانم:
- دامنه را به حساب اضافه کنم
- وضعیت تأیید را چک کنم
- رکوردهای یکتا را برایت بخوانم

این کارها را باید در داشبورد بکنی. اگر یک کلید **Full access** بدهی،
می‌توانم دامنه را بسازم و رکوردهای واقعی را همین‌جا چاپ کنم تا کپی کنی.
