# وضعیت واقعی دامنه — با شواهد

سه تست مستقل، همین حالا اجرا شد. نتیجه یکسان است.

---

## سه تست

| تست | نتیجه |
|---|---|
| DNS از Cloudflare (NS, SOA, A) | **هیچ پاسخی نیست** |
| DNS از Google (NS, A) | **هیچ پاسخی نیست** |
| RDAP رجیستری `.studio` | **404 — در رجیستری ثبت نشده** |

```
thehumancode.studio  NS   ✗ nothing
thehumancode.studio  SOA  ✗ nothing
thehumancode.studio  A    ✗ nothing
```

## این یعنی چه

هر دامنهٔ واقعی که ثبت شده باشد، حتی قبل از تنظیم سایت، **SOA** و **NS**
دارد — این‌ها از رجیستری TLD می‌آیند، نه از هاست. اگر آن‌ها نیستند، دامنه
در رجیستری وجود ندارد.

پس یکی از این دو:

1. **ثبت کامل نشده** — سفارش در جریان است، پرداخت تأیید نشده، یا فقط رزرو شده
   (در بعضی ثبت‌کننده‌ها «در سبد» است ولی هنوز ثبت نشده).
2. **در جای اشتباهی ساخته شد** — مثلاً یک «فضای کاری» در پنل، نه ثبت دامنه.
   یا دامنه‌ای دیگر (`thehumancode.studio` در برابر `thehumancode.com`).

## Resend چه می‌گوید

دامنه در Resend **هست** (`pending`) — ولی Resend اصلاً بررسی نمی‌کند که
دامنه ثبت شده باشد. هر نامی را قبول می‌کند و منتظر می‌ماند.

```json
{
  "name": "thehumancode.studio",
  "status": "pending",
  "region": "eu-west-1",
  "id": "0318b2d1-816a-44a4-beea-6c10b434b09e",
  "capabilities": { "sending": "enabled", "receiving": "enabled" }
}
```

## رکوردهای واقعی (آماده — به‌محض اینکه DNS بیاید)

### ۱. DKIM
```
TXT    resend._domainkey
p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCwoEPzKA/g7Pv6wWH8GK5Altt4kHg9PdxEfIK0RYi571YelgMXsiQSav/mIqpt0QXlOsclTw6/+m6F7eVfR8Qc/8hwmgtiqqS8RaOKS8wV6Xg/+pPAWpbGBgSEd2r87wLCekSdoYP02XNAx1Lyi+RqpxZbLHfkkzQYSjGp2aiXNQIDAQAB
```

### ۲. SPF — فرستادن
```
CNAME  send   →  send.forge.rmta.net
```

### ۳. SPF — برگشت
```
CNAME  rsend  →  rsend-euw1.forge.rmta.net
```

### ۴. دریافت ایمیل (اختیاری)
```
MX     @      →  receive-euw1.forge.rmta.net   (priority 10)
```

**هشدار Cloudflare:** ابر **خاکستری** (DNS only). با ابر نارنجی DKIM هیچ‌وقت
تأیید نمی‌شود و فقط وقت تلف می‌شود.

---

## چه کار کنی — به ترتیب

**۱. اول مطمئن شو دامنه واقعاً ثبت شده.**

در پنل ثبت‌کننده برو به بخش «Domains / My Domains» (نه «Websites» یا «Workspace»).
باید وضعیت **Active** ببینی و یک تاریخ انقضا. اگر «Reserved» یا «Pending» است،
ثبت تمام نشده.

تست سریع از هر جای دیگری:
- [whois.nic.studio](https://whois.nic.studio)
- یا `whois thehumancode.studio` در ترمینال

اگر آنجا هم پیدا نشد، ثبت انجام نشده.

**۲. اگر ثبت شده ولی NS ندارد:** ثبت‌کننده باید nameserver بدهد. در پنل
«Nameservers» یا «DNS» را پیدا کن. اگر Cloudflare داری، در Cloudflare دامنه را
Add site کن و دو NS که می‌دهد را در ثبت‌کننده بزن.

**۳. DNS که آمد:** چهار رکورد بالا را بزن، بعد:

```bash
THC_RESEND_KEY=<key> python3 resend_domain.py watch thehumancode.studio
```

منتظر `✓ verified` می‌ماند.

**۴. بعدش:**
```bash
THC_RESEND_KEY=<key> python3 resend_domain.py test آدرس-دیگری@مثال.com
```

---

## تا آن موقع چه کار می‌کند

| | |
|---|---|
| ثبت‌نام برای **خودت** | ✅ کار می‌کند (تست شد، کد ۸ رقمی رسید) |
| ثبت‌نام برای **بقیه** | ❌ `503` با پیام دقیق |
| سایت روی `localhost:8080` | ✅ |
| سایت روی دامنه | ❌ تا DNS نیاید |

کد و کل جریان آماده است. تنها چیزی که مانده یک تیک DNS است — که از این‌جا
قابل زدن نیست.
