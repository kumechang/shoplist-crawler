"""Wix の無料ドメインのサイト(https://<ユーザー>.wixsite.com/<サイト名> など)の一覧と、運営者情報の取得(お試し)。

Wix のサイトは、ホスト名ではなく「ホスト名 + 最初のパス」で分かれる。独自ドメインのサイトは、URLから Wix と判別できないため集められない。
一覧は Common Crawl の索引から集める(Wix自体には、一覧の収集ではアクセスしない)。ストアの運営者情報は、標準の場所が無いので、
サイトのトップページから「特定商取引」のリンクをたどり、そのページを Shopify と同じ項目名の読み取りにかける。
"""
from __future__ import annotations

import html as htmlmod
import re
from urllib.parse import unquote, urljoin, urlsplit

import requests

from . import colorme, shopify
from .http import get_with_retry
from .info import FetchResult, SAMPLE_HEADERS, squash_japanese_spaces

DOMAINS = ("wixsite.com", "wixstudio.io", "editorx.io", "wixstudio.com")
PATTERNS = tuple(f"*.{d}" for d in DOMAINS)
DEFAULT_DELAY_FETCH = 3.0
_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:" + "|".join(re.escape(d) for d in DOMAINS) + r")$")
_LAW_LINK = re.compile(r"特定商取引|特商法|tokushoho|tokutei|commercial[-_ ]?transaction", re.I)


def site_of(url: str) -> str | None:
    """URL から「ホスト名/最初のパス」(小文字)を取り出す。Wixのサイトらしくなければ None。"""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not _HOST.match(host) or host.split(".")[0] in ("www", "support", "manage", "editor"):
        return None
    seg = parts.path.lstrip("/").split("/", 1)[0].lower()
    if not seg or seg.startswith("_") or "." in seg or len(seg) > 100:
        return None
    return f"{host}/{seg}"


def info_url(site: str) -> str:
    return f"https://{site}"


def law_link(html: str, base_url: str) -> str | None:
    """トップページから、特定商取引のページへのリンク(同じホストのもの)を探す。"""
    host = urlsplit(base_url).hostname
    for m in re.finditer(r'<a\b[^>]*href="([^"#]*)"[^>]*>(.*?)</a>', html, re.S | re.I):
        text = re.sub(r"<[^>]+>", "", m.group(2))
        href = htmlmod.unescape(m.group(1)).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        if _LAW_LINK.search(text) or _LAW_LINK.search(unquote(href)):
            url = urljoin(base_url, href).split("#")[0]
            if urlsplit(url).hostname == host:
                return url
    return None


def parse_law_page(html: str) -> dict | None:
    return shopify.parse_legal(html, whole=True)


def fetch_info(session: requests.Session, site: str) -> FetchResult:
    url = info_url(site)
    try:
        top = get_with_retry(session, url, timeout=30.0, sleep=colorme._sleep)
    except requests.RequestException as e:
        return FetchResult("error", error=type(e).__name__)
    if top.status_code in (404, 410):
        return FetchResult("not_found")
    if top.status_code != 200:
        return FetchResult("error", error=f"HTTP {top.status_code}")
    link = law_link(top.text, top.url)
    if not link:
        return FetchResult("not_found")  # 特定商取引のページへのリンクが無い(ストアではない、など)
    colorme._sleep(2.0)
    try:
        page = get_with_retry(session, link, timeout=30.0, sleep=colorme._sleep)
    except requests.RequestException as e:
        return FetchResult("error", error=type(e).__name__)
    if page.status_code != 200:
        return FetchResult("error", error=f"HTTP {page.status_code}", layout=True)
    seller = parse_law_page(page.text)
    if seller is None:
        return FetchResult("error", error="特定商取引法のページを読み取れません", layout=True)
    seller["lawUrl"] = page.url
    return FetchResult("ok", seller=seller)


def to_sample_row(site: str, seller: dict) -> dict:
    post = seller.get("companyPost") or ""
    row = {h: "" for h in SAMPLE_HEADERS}
    row.update({
        "URL": seller.get("lawUrl") or info_url(site),
        "会社名（商号）": seller.get("businessKind") or "",
        "郵便番号": f"〒{post}" if post else "",
        "住所": seller.get("companyAddress") or "",
        "ストア名": seller.get("name") or "",
        "運営責任者": squash_japanese_spaces(seller.get("contactPerson") or ""),
        "お問い合わせ電話番号": seller.get("contactTel") or "",
        "お問い合わせメールアドレス": seller.get("contactMail") or "",
    })
    del row["カテゴリー"]
    return row
