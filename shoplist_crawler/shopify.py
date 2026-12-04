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
from .info import FetchResult, SAMPLE_HEADERS, squash_japanese_spaces

DOMAIN = "myshopify.com"
PATTERN = "*.myshopify.com"
LEGAL_PATH = "/policies/legal-notice"
CONTACT_PATH = "/policies/contact-information"
DEFAULT_DELAY_FETCH = 3.0

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopify\.com$")
RESERVED = frozenset({"www", "admin", "apps", "help", "partners", "accounts", "checkout", "shop", "cdn", "api", "support", "community"})
_BULLETS = colorme._BULLETS
_MARKERS = ("shopify-policy__body", "shopify-policy__container", 'class="rte"', "class='rte'")
MAX_REGION = 12000
PARSER_VERSION = 2  # パーサーを改良したら上げる。古い版で読み取った店舗は、取り直しの対象にできる(fetch --reparse-below)  # 本文の終わりを見つけられなかったページ(フッターまで読んでしまう)を見分ける目安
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


def policy_lines(html: str, limit: int | None = MAX_REGION) -> list[str]:
    """本文を、1行1項目の文字列にする(<br>・段落・表の行・セルの区切りを、行の区切りとして扱う)。"""
    t = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", "", policy_region(html)[:limit], flags=re.S)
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


_LABELS = {
    "businessKind": ("販売業者", "販売事業者", "販売会社", "事業者", "事業者名", "事業者の名称", "会社名", "運営会社", "運営者", "屋号", "社名", "法人名",
                     "店舗運営会社", "店舗運営者", "販売元", "運営元", "Seller", "Business name", "Company", "Company name", "Legal name", "Trading name"),
    "contactPerson": ("運営統括責任者", "運営統括責任者名", "運営責任者", "運営責任者名", "責任者", "代表者", "代表者名", "代表取締役", "代表"),
    "companyAddress": ("所在地", "事業者の所在地", "会社所在地", "店舗所在地", "販売業者の所在地", "住所", "Address", "Registered address", "Business address", "Registered office"),
    "companyPost": ("郵便番号",),
    "contactTel": ("電話番号", "電話", "TEL", "Tel", "Phone", "Telephone"),
    "contactMail": ("メールアドレス", "メール", "E-mail", "Email", "Mail"),
}
# 値を読む範囲の区切りになる、ほかの項目名
_OTHER = ("販売価格", "商品代金以外", "追加手数料", "支払方法", "お支払い", "支払時期", "支払期限", "代金の支払", "引き渡し", "引渡し", "お届け", "配送", "送料",
          "返品", "返金", "交換", "不良品", "営業時間", "定休日", "販売数量", "申込", "お問い合わせ", "お問合せ", "お問合わせ", "連絡先", "特定商取引法", "注文方法", "FAX", "ファックス")
_KEY = {lab: key for key, labs in _LABELS.items() for lab in labs}
_ALL = sorted(set(_KEY) | set(_OTHER), key=len, reverse=True)
_SEP = " \t\u3000:：|｜】]）)・●■◆□○▼▽※-"
_POSTAL = re.compile(r"〒?\s*(\d{3})\s*[-‐ー−]?\s*(\d{4})")


def _label_of(line: str) -> tuple[str, str] | None:
    """行の先頭が項目名なら (項目名, 同じ行にある値) を返す。"""
    t = line.lstrip("【[（(" + colorme._BULLETS)
    for lab in _ALL:
        if t.startswith(lab):
            rest = t[len(lab):]
            if rest == "" or rest[0] in _SEP:
                return lab, rest.lstrip(_SEP).strip()
    return None


def _closed(html: str) -> bool:
    """準備中(パスワード付き)の店舗は、どのパスでも同じパスワード入力のページが返る。"""
    return bool(re.search(r"storefront_password|action=[\"']/password", html))


def parse_legal(html: str, whole: bool = False) -> dict | None:
    """特定商取引法のポリシーページから、事業者の情報を取り出す。読み取れなければ None。"""
    lines = policy_lines(html, None if whole else MAX_REGION)
    bounded = not whole and len(policy_region(html)) <= MAX_REGION  # 本文の終わりを見つけられたときだけ、ラベル無しのメールも拾う
    values: dict[str, list[str]] = {}
    i = 0
    while i < len(lines):
        found = _label_of(lines[i])
        if not found:
            i += 1
            continue
        lab, inline = found
        key = _KEY.get(lab)
        vals = [inline] if inline else []
        j = i + 1
        # 値が次の行にある書式(項目名だけの行)。住所は、郵便番号だけの行のあとに本体が続く書式もあるので、2行まで。次の項目名が出たら止める
        need = {"companyAddress": 3, "contactTel": 2, "contactMail": 2}.get(key, 1)
        if inline:
            need = 0
            if key == "companyAddress" and not re.search(r"[都道府県市区町村郡]", inline):
                need = 3  # 郵便番号だけ・建物名だけ、の書式
        # 「運営統括責任者」だけの行のあとに「代表取締役 〇〇」と続く書式: 次の行が役職名の項目なら、その値を使う
        if key == "contactPerson" and not inline and j < len(lines):
            nxt = _label_of(lines[j])
            if nxt and _KEY.get(nxt[0]) == "contactPerson" and nxt[1]:
                vals.append(nxt[1])
                j += 1
        while j < len(lines) and len(vals) < max(need, 0) and not _label_of(lines[j]):
            vals.append(lines[j])
            j += 1
            if key == "companyAddress" and re.search(r"[都道府県市区町村郡]", " ".join(vals)) and len(vals) >= 2:
                break
        if key and key not in values and vals:
            values[key] = vals
        i = max(j, i + 1)
    seller: dict = {"pv": PARSER_VERSION}
    if values.get("businessKind"):
        seller["businessKind"] = values["businessKind"][0]
    elif bounded:
        for ln in lines:
            if len(ln) <= 40 and re.search(r"株式会社|有限会社|合同会社|合資会社|一般社団法人", ln) and not _label_of(ln):
                seller["businessKind"] = ln
                break
    if values.get("contactPerson"):
        seller["contactPerson"] = values["contactPerson"][0]
    addr_text = " ".join(values.get("companyAddress", []))
    if not addr_text and bounded:
        # 項目名のない書式: 〒や都道府県を含む、短めの行を住所とみなす
        for ln in lines:
            if len(ln) <= 120 and (("〒" in ln and _POSTAL.search(ln)) or re.search(r"(?:北海道|東京都|(?:京都|大阪)府|[^\s]{2,3}県)[^\s]{1,6}[市区町村郡]", ln)):
                addr_text = ln
                break
    if values.get("companyPost"):
        addr_text = values["companyPost"][0] + " " + addr_text
    m = _POSTAL.search(addr_text)
    if m:
        seller["companyPost"] = f"{m.group(1)}-{m.group(2)}"
        addr_text = (addr_text[:m.start()] + " " + addr_text[m.end():]).strip()
    addr_text = re.sub(r"\s+", " ", addr_text).strip(" ,、")
    # 住所の行に電話が続いている書式(「〒… 住所 TEL …」)は、住所から電話の部分を外す
    tel_src = " ".join(values.get("contactTel", []))
    if not colorme._PHONE.search(tel_src) and bounded:
        # 電話の項目名が無い/空のとき: 住所の行や、FAX以外の行から探す
        for ln in [addr_text] + [x for x in lines if not re.match(r"\s*(?:FAX|ファックス|Fax)", x)]:
            if colorme._PHONE.search(ln):
                tel_src = ln
                break
    tel = colorme._PHONE.search(tel_src)
    if tel and tel.group(0) in addr_text:
        addr_text = re.sub(r"\s*(?:TEL|Tel|電話(?:番号)?)?\s*[:：]?\s*" + re.escape(tel.group(0)) + r".*$", "", addr_text).strip()
    if tel:
        seller["contactTel"] = tel.group(0)
    if addr_text:
        seller["companyAddress"] = addr_text.strip(" ,、")
    mail = colorme._EMAIL.search(" ".join(values.get("contactMail", []))) or (colorme._EMAIL.search(" ".join(lines)) if bounded else None)
    if mail:
        seller["contactMail"] = mail.group(0)
    if not any(seller.get(k) for k in ("businessKind", "companyAddress", "contactTel", "contactMail")):
        return None
    og = re.search(r'<meta[^>]+property="og:site_name"[^>]+content="([^"]*)"', html, re.I) or re.search(r'<meta[^>]+content="([^"]*)"[^>]+property="og:site_name"', html, re.I)
    name = htmlmod.unescape(og.group(1)).strip() if og else ""
    if not name:
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        if title:
            t = htmlmod.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip()
            parts = re.split(r"\s[–—|-]\s", t)
            name = parts[-1].strip() if len(parts) > 1 else ""
    if name:
        seller["name"] = name
    return seller


def fetch_info(session, host: str) -> FetchResult:
    return colorme.fetch_page_info(session, host, info_url(host), parse_legal, closed=_closed)


def to_sample_row(host: str, seller: dict) -> dict:
    """Yahoo と同じ11列(カテゴリー以外)。フリガナ・カテゴリーは無く、「代表者」は運営責任者と同じ欄に入れる。"""
    post = seller.get("companyPost") or ""
    row = {h: "" for h in SAMPLE_HEADERS}
    row.update({
        "URL": seller.get("finalHost") and f"https://{seller['finalHost']}{LEGAL_PATH}" or info_url(host),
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
