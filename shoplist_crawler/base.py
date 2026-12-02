"""BASE(https://<名前>.<ドメイン>/)の店舗一覧。

カラーミーショップと同じく、店舗ごとのサブドメインなので、Common Crawl(公開のWebクロールデータ)の索引から、
各ドメインのホスト名を集める(BASE自体には、1リクエストもアクセスしない)。仕組みは colorme.py と共通。
見つかるのは Common Crawl が巡回したことのある店舗だけで、独自ドメインの店舗は含まれない。

BASEは、ショップURLのドメインを選べる。Common Crawl の索引に、どのドメインも店舗のホストがあることを確認済み
(2026-12 時点。cc-pages コマンド)。
- 先頭の10件は、2016年のBASEのプレスリリース(常時SSL化)に載っていたドメイン。
- base.shop は、別の解説記事(出典未確認)に出ていたドメイン。店舗のホストがあることは、索引で確認した。
"""
from __future__ import annotations

import html as htmlmod
import re
from urllib.parse import urlsplit

from . import colorme
from .info import FetchResult, SAMPLE_HEADERS, squash_japanese_spaces

# 先頭は thebase.in(進捗のキーを、これまでと同じにするため)
DOMAINS = ("thebase.in", "base.shop", "supersale.jp", "kawaiishop.jp", "official.ec", "shopselect.net",
           "base.ec", "theshop.jp", "handcrafted.jp", "fashionstore.jp", "buyshop.jp")
PATTERNS = tuple(f"*.{d}" for d in DOMAINS)
PATTERN = PATTERNS[0]

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:" + "|".join(re.escape(d) for d in DOMAINS) + r")$")
# 店舗ではなさそうなサブドメイン(サービス側が使うもの)。実際に店舗かどうかは、情報取得の段階で確かめる
RESERVED = frozenset({"www", "admin", "api", "help", "support", "blog", "pay", "apps", "app", "cdn", "static", "img", "image", "images",
                      "assets", "mail", "secure", "ssl", "docs", "developers", "shop", "mag", "magazine"})


def host_of(url: str) -> str | None:
    """URL から、BASEの店舗らしいホスト名(小文字)を取り出す。該当しなければ None。"""
    try:
        host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not _HOST.match(host) or host.split(".")[0] in RESERVED:
        return None
    return host


# ---- 店舗ごとの情報(「特定商取引法に基づく表記」: https://<ホスト>/law) ----
LAW_PATH = "/law"
DEFAULT_DELAY_FETCH = 3.0  # robots.txt の * に Crawl-delay は無い(/cart/ や /shops/ などだけが禁止。/law は許可)。大きなサービスなので、少しゆっくり

_LABELS = ("会社名", "事業者の名称", "事業者の所在地", "事業者の連絡先", "営業時間・ショップ情報など", "販売価格", "代金の支払方法・時期",
           "商品のお届け時期", "返品について", "特定商取引法に基づく表記")
_PHONE = re.compile(r"0\d{1,3}-\d{2,4}-\d{3,4}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CFEMAIL = re.compile(r'<(a|span)\b[^>]*data-cfemail="([0-9a-fA-F]+)"[^>]*>.*?</\1>', re.S | re.I)
_POSTAL = re.compile(r"^〒?\s*(\d{3}-?\d{4})$")
_MAX_VALUE_LINES = 6


def info_url(host: str) -> str:
    return f"https://{host}{LAW_PATH}"


def _decode_cfemail(html: str) -> str:
    """Cloudflare のメール保護(data-cfemail)を、ブラウザと同じように、元のメールアドレスに戻す。"""
    def repl(m):
        try:
            raw = bytes.fromhex(m.group(2))
            return "".join(chr(b ^ raw[0]) for b in raw[1:])
        except (ValueError, IndexError):
            return m.group(0)
    return _CFEMAIL.sub(repl, html)


def parse_law(html: str) -> dict | None:
    """BASEの「特定商取引法に基づく表記」から、会社情報を取り出す。読み取れなければ None。"""
    lines = colorme._text(_decode_cfemail(html))
    start = next((i for i, ln in enumerate(lines) if ln == "事業者の名称"), None)
    if start is None:
        return None
    sections: dict[str, list[str]] = {}
    label, i = None, start
    # 会社名(任意)は、事業者の名称より前にあることがあるので、少し手前から見る
    for j in range(max(0, start - 3), start):
        if lines[j] == "会社名":
            i = j
            break
    while i < len(lines):
        ln = lines[i]
        if ln in _LABELS:
            if ln == "特定商取引法に基づく表記" and label is not None:
                break  # ページ後半の、別のブロック
            label = ln
            sections.setdefault(label, [])
        elif label is not None and len(sections[label]) < _MAX_VALUE_LINES:
            sections[label].append(ln)
        i += 1
    name = " ".join(sections.get("事業者の名称", [])[:1]).strip()
    if not name:
        return None
    seller: dict = {}
    company = " ".join(sections.get("会社名", [])[:1]).strip()
    if company:
        seller["businessKind"] = company
        seller["contactPerson"] = name  # 会社名があるとき、事業者の名称は、運営している個人
    else:
        seller["businessKind"] = name
    addr = sections.get("事業者の所在地", [])
    if addr:
        m = _POSTAL.match(addr[0])
        if m:
            seller["companyPost"] = m.group(1) if "-" in m.group(1) else f"{m.group(1)[:3]}-{m.group(1)[3:]}"
            if len(addr) > 1:
                seller["companyAddress"] = addr[1]
        else:
            seller["companyAddress"] = addr[0]
    contact_text = " ".join(sections.get("事業者の連絡先", []) + sections.get("営業時間・ショップ情報など", []))
    phone, mail = _PHONE.search(contact_text), _EMAIL.search(contact_text)
    if phone:
        seller["contactTel"] = phone.group(0)
    if mail:
        seller["contactMail"] = mail.group(0)
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if title:
        t = htmlmod.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip()
        if "|" in t:
            shop = t.rsplit("|", 1)[1].strip()
            if shop:
                seller["name"] = shop
    return seller


def fetch_info(session, host: str) -> FetchResult:
    return colorme.fetch_page_info(session, host, info_url(host), parse_law)


def to_sample_row(host: str, seller: dict) -> dict:
    """Yahoo と同じ11列(カテゴリー以外)。BASEには、フリガナ・カテゴリー・「代表者」の項目が無い。"""
    post = seller.get("companyPost") or ""
    row = {h: "" for h in SAMPLE_HEADERS}
    row.update({
        "URL": info_url(host),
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
