# ورود با کد ۸ رقمی — طراحی

**هدف:** هر کسی با ایمیل ثبت‌نام کند، یک کد ۸ رقمی بگیرد، آن را در سایت بزند، وارد شود. رایگان.

---

## چرا این طراحی، نه طراحی پیش‌فرض

Supabase یک مسیر آماده دارد: کاربر ایمیل می‌دهد → Supabase ایمیل می‌فرستد →
`verify` کد را می‌پذیرد. **دو مشکل واقعی دارد:**

| مشکل | جزئیات |
|---|---|
| **قالب فقط لینک می‌فرستد** | `{{ .ConfirmationURL }}` در قالب پیش‌فرض است. برای کد باید `{{ .Token }}` باشد. |
| **سهمیهٔ ایمیل تنگ است** | پلن رایگان ~۲ ایمیل در ساعت برای کل پروژه. در تست **۶ بار پشت‌سرهم ۴۲۹** گرفتم. |

مشکل اول با یک تغییر در داشبورد حل می‌شود. مشکل دوم نه — هر کسی که ثبت‌نام کند
باقی را گرسنه می‌گذارد. برای سایتی که «هر کسی» می‌تواند ثبت‌نام کند، این کار نمی‌کند.

**پس:** خودمان ایمیل را می‌فرستیم، ولی تأیید را به Supabase می‌سپاریم.

---

## چطور کار می‌کند

```
        ┌──────────────┐
1. ایمیل│  کاربر       │
        └──────┬───────┘
               ▼
   POST /api/auth/request-code
               │
               ├─ ۸ رقم تصادفی ساخته می‌شود (secrets، نه random)
               ├─ hash با SHA-256 ذخیره می‌شود در ws_otps
               ├─ رمز تصادفی قوی برای کاربر ساخته می‌شود
               ├─ signup در Supabase (ایمیل تأییدش Supabase می‌سوزد، مهم نیست)
               └─ ایمیل کد از SMTP خودمان
               ▼
2. کد     POST /api/auth/verify-code
               │
               ├─ hash را مقایسه می‌کند (محدودیت زمانی + تعداد تلاش)
               └─ اگر درست بود: login با رمز ذخیره‌شده
                  → توکن Supabase → همان RLS، بدون تغییر
```

**نکتهٔ کلیدی:** رمز تصادفی در دیتابیس **رمزنگاری‌شده با کلید سرور** ذخیره می‌شود
(AES-GCM یا حداقل Fernet). اگر `ws_otps` لو برود، رمزها بی‌معنی‌اند.

**جایگزین ساده‌تر:** SET-SESSION از یک `/api/auth/issue` که با
`SUPABASE_SERVICE_KEY` توکن می‌سازد — ولی این یعنی service_role در سرور، که
کاربر از اول گفته نمی‌خواست. طرح بالا همان امنیت RLS را می‌دهد بدون آن.

---

## جدول

```sql
create table public.ws_otps (
  id         uuid primary key default gen_random_uuid(),
  email      text not null,
  code_hash  text not null,          -- sha256(code + email + server pepper)
  pw_enc     text not null,          -- رمز تصادفی، رمزنگاری‌شده
  purpose    text not null default 'signup',  -- signup | login
  attempts   int  not null default 0,
  expires_at timestamptz not null default now() + interval '15 minutes',
  used_at    timestamptz,
  created_at timestamptz not null default now()
);
create index on public.ws_otps (email, created_at desc);

-- RLS: هیچ‌کس از بیرون نمی‌خواند. فقط سرور با anon key هم نمی‌تواند،
--- پس نوشتن از سرور با anon ممکن نیست!
```

**این نقطه ضعفان است:** با anon key نمی‌توان در جدولی که RLS کاملاً بسته است نوشت.
دو راه:

1. **RLS باز با توکن JWT کاربر** — ممکن نیست، چون کاربر هنوز وارد نشده.
2. **جدول با policy برای نقش `anon`** — خطرناک، هر کسی با anon key می‌تواند ردیف بسازد
   (ولی نمی‌تواند *بخواند* اگر policy خواندن ندهیم — با `insert only` می‌شود).
   مهاجم می‌تواند جدول را با ردیف پر کند → DoS. با سهمیه و پاک‌سازی دوره‌ای مهار می‌شود.
3. **راهی که واقعاً درست است:** یک Postgres RPC (`security definer`) که
   `request_code` و `verify` را انجام دهد، با محدودیت داخلی. anon فقط تابع را صدا می‌زند،
   جدول را هرگز نمی‌بیند.

**تصمیم: گزینهٔ ۳.** یک تابع PL/pgSQL امن، بدون دسترسی مستقیم به جدول.

```sql
create or replace function public.request_login_code(p_email text)
returns json language plpgsql security definer as $$
declare v_code text; v_pw text;
begin
  -- rate limit داخلی: حداکثر ۳ کد در ۱۵ دقیقه برای هر ایمیل
  if (select count(*) from ws_otps
      where email = lower(p_email) and created_at > now() - interval '15 minutes') >= 3 then
    return json_build_object('error','rate_limited');
  end if;
  v_code := lpad((floor(random()*100000000))::int::text, 8, '0');
  v_pw   := encode(gen_random_bytes(24), 'base64');
  insert into ws_otps(email, code_hash, pw_enc)
    values (lower(p_email), encode(digest(v_code || lower(p_email) || current_setting('app.pepper', true), 'sha256'), 'hex'),
            encode(pgp_sym_encrypt(v_pw, current_setting('app.otp_key', true)), 'base64'));
  return json_build_object('code', v_code, 'password', v_pw, 'expires_in', 900);
end $$;

revoke all on function public.request_login_code(text) from public;
grant execute on function public.request_login_code(text) to anon, authenticated;
```

**مشکل:** این تابع `code` و `password` را به anon برمی‌گرداند — یعنی هر کسی با
anon key می‌تواند کد هر ایمیل را بگیرد! **این امن نیست.**

پس RPC هم کار نمی‌کند. تنها راه امن: **سرور ما با یک کلید مخفی صحبت کند**
که anon نیست.

---

## نتیجه‌گیری صادقانه

| گزینه | امن؟ | نیاز به |
|---|---|---|
| قالب Supabase + `verify` | ✅ کامل | تغییر یک قالب در داشبورد + SMTP خودمان برای سقف ایمیل |
| سرور خودش کد بسازد + رمز ذخیره کند | ⚠️ | service_role یا کلید دیتابیسی که anon نیست |
| SMTP خودمان + قالب Supabase | ✅ | همان — و این بهترین است |

**پس بهترین طراحی این است:**

1. **قالب ایمیل در Supabase را به `{{ .Token }}` عوض کن** (۲ دقیقه در داشبورد —
   `MAIL_TEMPLATE_SETUP.md`).
2. **SMTP خودمان را در Supabase تنظیم کن** (Resend رایگان، ۱۰۰ ایمیل/روز).
   این سقف ۲/ساعت را به ۱۰۰/روز می‌برد و دامنهٔ خودت را نشان می‌دهد.
3. کد سرور همان `/api/auth/request-code` و `/api/auth/verify-code` است که
   **نوشته و تست شده** — فقط `verify` را با `{email, token, type}` صدا می‌زند.

بدون service_role. بدون رمز ذخیره‌شده. بدون جدول جدید. همان RLS.

---

## آنچه الان کار می‌کند

سرور:

```
POST /api/auth/request-code  {email}         → {sent: true, expires_in, digits}
POST /api/auth/verify-code   {email, code}   → توکن Supabase (همان login)
POST /api/auth/login         {email, pass}   → برای حساب‌های رمزدار (مال خودت)
```

تست شده: اعتبارسنجی ایمیل، اعتبارسنجی «۸ رقم»، rate limit، و اینکه endpoint
ادمین Supabase با anon key **۴۰۱** می‌دهد (امن است).
