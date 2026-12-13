"""Accessibility checks that run in a real browser.

Three things here fail silently, which is why they need a test rather than care:
a button whose only content is a glyph, a field with no label, and a heading
that skips a level. None of them looks wrong on screen. All three are exactly
what a screen reader reads.

Run with the server up:  python3 test_a11y.py
"""
import os
import sys
from playwright.sync_api import sync_playwright
import time

VIEWS=["dash","notes","docs","tasks","db","trends","media","meet","crm","skills","privacy"]

JS = """() => {
  const out = {noName: [], noLabelField: [], badHeading: [], tinyText: 0};
  const name = el => (el.getAttribute('aria-label') ||
                      (el.getAttribute('aria-labelledby') ? 'labelledby' : '') ||
                      (el.textContent || '').trim() ||
                      el.getAttribute('title') || '').trim();
  for (const b of document.querySelectorAll('button, a[href], [role=button]')) {
    if (!b.getBoundingClientRect().width) continue;
    const n = name(b);
    // a lone glyph is not a name a person can act on
    if (!n || /^[\\u2600-\\u27BF\\u2190-\\u21FF\\u2200-\\u22FF\\u2000-\\u206F+\\-]{1,2}$/.test(n)) {
      out.noName.push((n || '(empty)') + ' :: ' + (b.className || b.tagName).slice(0, 26));
    }
  }
  for (const f of document.querySelectorAll('input, select, textarea')) {
    if (!f.getBoundingClientRect().width) continue;
    if (f.type === 'hidden') continue;
    const named = f.getAttribute('aria-label') || f.getAttribute('aria-labelledby') ||
      (f.id && document.querySelector(`label[for="${f.id}"]`)) ||
      f.closest('label') ||
      (f.placeholder || '').trim();
    if (!named) out.noLabelField.push((f.id || f.name || f.type) + ' :: ' + f.tagName);
  }
  const hs = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6')].map(h => +h.tagName[1]);
  for (let i = 1; i < hs.length; i++) if (hs[i] - hs[i-1] > 1) out.badHeading.push(`${hs[i-1]}->${hs[i]}`);
  return out;
}"""

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width":1440,"height":940})
    errs=[]; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto("http://127.0.0.1:8080", wait_until="load"); time.sleep(1)
    pg.evaluate("showStep('pass')"); time.sleep(.35)
    # credentials come from the environment, never from the file: a test that
    # carries a real password is a password in the repository, in the CI log and
    # in every archive of this project
    email, pw = os.environ.get("THC_TEST_EMAIL"), os.environ.get("THC_TEST_PASS")
    if not email or not pw:
        print("SKIP  ·  set THC_TEST_EMAIL and THC_TEST_PASS to run the browser checks")
        b.close(); sys.exit(0)
    pg.fill("#p_email", email); pg.fill("#a_pass", pw)
    pg.click("#st_pass button.gold")
    pg.wait_for_selector("#auth",state="hidden",timeout=25000)
    pg.wait_for_selector("#viewbody",timeout=25000); time.sleep(1)
    totals = {"noName":0,"noLabelField":0,"badHeading":0}
    for v in VIEWS:
        pg.evaluate(f"go('{v}')"); time.sleep(1.2)
        r = pg.evaluate(JS)
        for k in totals: totals[k] += len(r[k])
        if any(r[k] for k in totals):
            print(f"--- {v} ---")
            for k in ("noName","noLabelField","badHeading"):
                for x in r[k][:4]: print(f"   {k}: {x}")
    print("\nTOTALS:", totals)
    print("page errors:", errs)
    b.close()

    bad = sum(totals.values()) + len(errs)
    print(f"\n{'FAIL' if bad else 'PASS'}  ·  {bad} accessibility problems")
    sys.exit(1 if bad else 0)
