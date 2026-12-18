#!/usr/bin/env python3
"""公開されている行政のページの形(状態コード・題名・リンク・表の有無)を調べる。使い方: gov_probe.py URL... (キーワードは環境変数 KEYWORDS=正規表現)"""
import os, re, sys, html
import requests

kw = re.compile(os.environ.get("KEYWORDS", r"処分|命令|勧告|警告|公表|一覧|違反|措置|停止|取消|検索|csv|xlsx|pdf"), re.I)
s = requests.Session()
s.headers["User-Agent"] = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
for url in sys.argv[1:]:
    print("=" * 70, flush=True)
    try:
        r = s.get(url, timeout=40)
    except Exception as e:
        print(f"{url}\n  失敗: {type(e).__name__}: {str(e)[:150]}")
        continue
    ct = r.headers.get("content-type", "")
    raw = r.content
    m = re.search(rb"charset=([\w-]+)", raw[:3000], re.I)
    enc = (m.group(1).decode() if m else "utf-8")
    try:
        text = raw.decode(enc, "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    title = re.search(r"<title>(.*?)</title>", text, re.S)
    print(f"{url}\n  {r.status_code} {ct[:40]} {len(raw)}B enc={enc} title={html.unescape(title.group(1)).strip()[:60] if title else None}")
    if r.status_code != 200 or "html" not in ct.lower():
        continue
    print(f"  tables={len(re.findall('<table', text))} forms={len(re.findall('<form', text))}")
    seen = set()
    for h, t in re.findall(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', text, re.S):
        t = html.unescape(re.sub(r"<[^>]+>", "", t)).strip()
        if kw.search(t + h) and h not in seen and len(t) > 1:
            seen.add(h)
            if len(seen) <= int(os.environ.get("MAXLINKS", "25")):
                print(f"   {h[:90]} | {t[:50]}")
