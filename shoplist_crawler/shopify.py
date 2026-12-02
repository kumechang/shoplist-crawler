"""Shopify の店舗(https://<名前>.myshopify.com/)の一覧と、運営者情報の取得。

カラーミーショップ・BASE と同じく店舗ごとのサブドメインなので、Common Crawl の索引からホスト名を集める
(Shopify自体には、一覧の収集で1リクエストもアクセスしない)。見つかるのは Common Crawl が巡回したことのある店舗だけ。
独自ドメインで公開している店舗も、myshopify.com のホスト名は残っていることが多く、取得時に独自ドメインへ移動する。

運営者情報は、店舗の管理画面で設定する「ポリシー」ページにある(robots.txt は /policies/ を禁止していない。2026-12 確認)。
- /policies/legal-notice … 特定商取引法に基づく表記(日本の店舗)。事業者が自由に書く文章
- /policies/contact-information … 連絡先情報(事業者名・住所・電話・メール。Shopify標準の項目)
準備中でパスワードが掛かっている店舗は、どのパスでも同じ「パスワード入力」のページが返るので、対象外とする。
"""
from __future__ import annotations

import html as htmlmod
import re
from urllib.parse import urlsplit

from . import colorme

DOMAIN = "myshopify.com"
PATTERN = "*.myshopify.com"
LEGAL_PATH = "/policies/legal-notice"
CONTACT_PATH = "/policies/contact-information"
DEFAULT_DELAY_FETCH = 3.0

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopify\.com$")
RESERVED = frozenset({"www", "admin", "apps", "help", "partners", "accounts", "checkout", "shop", "cdn", "api", "support", "community"})
_BULLETS = colorme._BULLETS
_MARKERS = ("shopify-policy__body", "shopify-policy__container", 'class="rte"', "class='rte'")
_END = re.compile(r"</main>|<footer\b|<!--\s*END\s+content_for_layout|id=\"shopify-section-footer", re.I)


def host_of(url: str) -> str | None:
    try:
        host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not _HOST.match(host) or host.split(".")[0] in RESERVED:
        return None
    return host


def hosts_of(urls) -> set[str]:
    return {h for h in map(host_of, urls) if h}


def info_url(host: str) -> str:
    return f"https://{host}{LEGAL_PATH}"


def policy_region(html: str) -> str:
    """ポリシーページの本文(メニュー・フッターを除いた部分)。目印が無ければ、ページ全体。"""
    starts = [i for i in (html.find(m) for m in _MARKERS) if i >= 0]
    if not starts:
        return html
    body = html[min(starts):]
    m = _END.search(body)
    return body[: m.start()] if m else body


def policy_lines(html: str) -> list[str]:
    """本文を、1行1項目の文字列にする(<br>・段落・表の行・セルの区切りを、行の区切りとして扱う)。"""
    t = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", "", policy_region(html), flags=re.S)
    t = re.sub(r"<br\s*/?>|</?(?:p|tr|li|h\d|div|dd|dt|th|td|dl|table|ul|ol|section|article|blockquote)\b[^>]*>", "\n", t, flags=re.I)
    t = htmlmod.unescape(re.sub(r"<[^>]+>", "", t))
    out = []
    for line in t.split("\n"):
        line = re.sub(r"[ \t　\xa0]+", " ", line).strip()
        if line:
            out.append(line)
    return out


_KNOWN = ("販売業者", "販売事業者", "事業者", "事業者名", "会社名", "運営会社", "屋号", "運営統括責任者", "運営責任者", "責任者", "代表者", "代表取締役",
          "所在地", "住所", "電話番号", "電話", "TEL", "メールアドレス", "メール", "E-mail", "Email", "お問い合わせ", "お問合せ", "連絡先")


def body_shapes(html: str, count: int = 40) -> list[str]:
    """診断用: 本文の各行の「形」だけ(既知の項目名はそのまま、あとは種類と文字数。値は出さない)。"""
    region = policy_region(html)
    out = [f"  [本文の目印] policy__body {region != html and 'shopify-policy__body' in html}/ rte {len(re.findall(r'class=.rte.', html))}か所 / 本文 {len(region)}文字 / "
           f"<br> {len(re.findall(r'<br', region, re.I))} <p> {len(re.findall(r'<p[ >]', region, re.I))} <table> {len(re.findall(r'<table', region, re.I))} <li> {len(re.findall(r'<li', region, re.I))}"]
    for k, ln in enumerate(policy_lines(html)[:count]):
        m = re.match(r"^([^：:\s]{1,12})\s*[：:]?\s*(.*)$", ln)
        label = m.group(1) if m and m.group(1).lstrip(_BULLETS) in _KNOWN else None
        rest = m.group(2) if label else ln
        flags = [name for name, rx in (("〒", r"〒|\d{3}-\d{4}"), ("電話", r"0\d{1,3}-?\d{2,4}-?\d{3,4}"), ("メール", r"[\w.+-]+@[\w-]+\.[\w.]+|\[email"),
                                       ("都道府県", r"[都道府県]")) if re.search(rx, rest)]
        shape = f"<{len(rest)}文字{'+' + '+'.join(flags) if flags else ''}>"
        out.append(f"  +{k}: " + (f"[{label}]" + shape if label else shape))
    return out
