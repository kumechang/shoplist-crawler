"""カラーミーショップ(https://<名前>.shop-pro.jp/)の店舗一覧。

カラーミーショップはモール形式ではなく、店舗ごとのサブドメインなので、まずホスト名の一覧を集める。
集め方: Common Crawl(公開のWebクロールデータ)の索引(CDX API)に、`*.shop-pro.jp` の URL を問い合わせ、
URL からホスト名だけを取り出して重複を除く。カラーミーショップ自体には、1リクエストもアクセスしない。

- 索引: https://index.commoncrawl.org/<クロールID>-index?url=*.shop-pro.jp&output=json&fl=url&page=<n>
- クロール(月に1回程度)の一覧: https://index.commoncrawl.org/collinfo.json
- 見つかるのは、Common Crawl が巡回したことのある店舗だけ。独自ドメインの店舗は含まれない。
- 進捗(クロール × ページ)を crawl_units に保存するので、時間切れで止まっても、続きから再開できる。
"""
from __future__ import annotations

import html as htmlmod
import json
import re
import time
from urllib.parse import urlsplit

import requests

from .http import get_with_retry
from .info import FetchResult, SAMPLE_HEADERS, squash_japanese_spaces

COLLINFO_URL = "https://index.commoncrawl.org/collinfo.json"
PATTERN = "*.shop-pro.jp"
DOMAIN = "shop-pro.jp"
DEFAULT_DELAY = 2.0  # Common Crawl の索引は共有の無料サービス。ゆっくりアクセスする
TIMEOUT = 120.0  # 大きなページは応答が遅いことがある

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.shop-pro\.jp$")
# 店舗ではなさそうなサブドメイン(サービス側が使うもの)。取り込まない。実際に店舗かどうかは、情報取得の段階で確かめる
RESERVED = frozenset({"www", "admin", "api", "help", "support", "cdn", "static", "img", "image", "images", "assets", "mail", "ftp", "secure", "ssl"})


class IndexError_(RuntimeError):
    """索引に問い合わせられなかった(status は HTTP ステータス。通信エラーなら 0)。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def host_of(url: str) -> str | None:
    """URL から、カラーミーショップの店舗らしいホスト名(小文字)を取り出す。該当しなければ None。"""
    try:
        host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not _HOST.match(host) or host.split(".")[0] in RESERVED:
        return None
    return host


def parse_urls(body: str) -> list[str]:
    """CDX の応答(1行に1つのJSON。fl=url なら {"url": "..."})から URL を取り出す。"""
    urls = []
    for line in body.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("url"), str):
            urls.append(data["url"])
    return urls


def list_crawls(session: requests.Session) -> list[tuple[str, str]]:
    """(クロールID, 索引のURL) を、新しい順に返す。"""
    resp = _get(session, COLLINFO_URL)
    try:
        info = resp.json()
    except ValueError as e:
        raise IndexError_("collinfo.json を読めません") from e
    crawls = [(c["id"], c["cdx-api"]) for c in info if isinstance(c, dict) and c.get("id") and c.get("cdx-api")]
    return sorted(crawls, key=lambda c: c[0], reverse=True)  # CC-MAIN-2026-33 のように、IDの文字順が新しい順


def num_pages(session: requests.Session, cdx_api: str, pattern: str = PATTERN, extra: dict | None = None) -> int:
    """このクロールの索引で、パターンに合う結果が何ページあるか(無ければ 0)。extra は、索引への追加の条件(例: filter)。"""
    resp = _get(session, cdx_api, {"url": pattern, "showNumPages": "true", "output": "json", **(extra or {})}, allow_404=True)
    if resp is None:
        return 0
    try:
        return int(resp.json().get("pages", 0))
    except (ValueError, AttributeError, TypeError) as e:
        raise IndexError_("ページ数を読めません") from e


def fetch_page(session: requests.Session, cdx_api: str, page: int, pattern: str = PATTERN, extra: dict | None = None) -> list[str]:
    """索引の1ページぶんの URL。"""
    resp = _get(session, cdx_api, {"url": pattern, "output": "json", "fl": "url", "page": str(page), **(extra or {})}, allow_404=True)
    return parse_urls(resp.text) if resp is not None else []


def _sleep(seconds: float) -> None:
    time.sleep(seconds)  # 呼び出し時に time.sleep を引く(テストで差し替えられるように)


def _get(session, url, params=None, allow_404=False):
    try:
        resp = get_with_retry(session, url, params=params, retries=5, backoff=5.0, max_wait=120.0, timeout=TIMEOUT, sleep=_sleep)
    except requests.RequestException as e:
        raise IndexError_(f"通信エラー: {type(e).__name__}") from e
    if resp.status_code == 404 and allow_404:
        return None  # このクロールには、該当なし
    if resp.status_code != 200:
        raise IndexError_(f"HTTP {resp.status_code}", resp.status_code)
    return resp


SK_PATH = "/?mode=sk"  # 「特定商取引法に基づく表記」のページ
ROBOTS_PATH = "/robots.txt"


def info_url(host: str) -> str:
    return f"https://{host}{SK_PATH}"


def unit(crawl_id: str, page: int | str, pattern: str | None = None) -> str:
    """進捗のキー。パターンを指定しないときは、これまでと同じ形(進捗を引き継ぐため)。"""
    return f"cc|{crawl_id}|{page}" if pattern is None else f"cc|{crawl_id}|{pattern}|{page}"


def hosts_of(urls) -> set[str]:
    return {h for h in map(host_of, urls) if h}



# ---- 店舗ごとの情報(「特定商取引法に基づく表記」のページ) ----
DEFAULT_DELAY_FETCH = 2.0  # robots.txt に Crawl-delay は無い(/cart/ だけが禁止)。Yahoo と同じ2秒
_BULLETS = "・●■◆□○▼▽※ \t\u3000"

# ページの項目名。表(th/td)・定義リスト(dt/dd)・見出し(h3)+本文のどの書式でも、項目名は1行になり、値は次の行から始まる。
_FIELDS = {
    "businessKind": ("販売業者",),
    "contactPerson": ("運営統括責任者名", "運営統括責任者", "運営責任者名"),
    "companyPost": ("郵便番号",),
    "companyAddress": ("住所", "所在地"),
    "name": ("屋号またはサービス名", "サービス名", "屋号"),
    "contactTel": ("電話番号",),
    "contactMail": ("公開メールアドレス", "メールアドレス"),
    "homepage": ("ホームページアドレス",),
}
# 値の終わりを知るために、同じページに並ぶ、ほかの項目名も知っておく
_OTHER_LABELS = ("商品代金以外の料金の説明", "申込有効期限", "不良品", "販売数量", "引渡し時期", "お支払い方法", "お支払い期限",
                 "返品期限", "返品送料", "返品・交換について", "FAX番号", "ＦＡＸ番号", "古物商許可番号")
_LABEL_TO_KEY = {lab: key for key, labs in _FIELDS.items() for lab in labs}
_ALL_LABELS = set(_LABEL_TO_KEY) | set(_OTHER_LABELS)
_PHONE = re.compile(r"\d{2,4}[-－ー]\d{2,4}[-－ー]\d{3,4}|0\d{9,10}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_MAX_VALUE_LINES = 5


def _text(html: str) -> list[str]:
    t = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", "", html, flags=re.S)
    t = re.sub(r"<br\s*/?>", " ", t, flags=re.I)  # 住所などの途中の改行は、1行にまとめる
    t = re.sub(r"</?(?:p|tr|li|h\d|div|dd|dt|th|td|dl|table|ul|section|article)\b[^>]*>", "\n", t, flags=re.I)
    t = htmlmod.unescape(re.sub(r"<[^>]+>", "", t))
    out = []
    for line in t.split("\n"):
        line = re.sub(r"[ \t\u3000]+", " ", line).strip()
        if line:
            out.append(line)
    return out


def parse_sk(html: str) -> dict | None:
    """「特定商取引法に基づく表記」から、会社情報を取り出す。読み取れなければ None。"""
    lines = _text(html)
    start = next((i for i, ln in enumerate(lines) if ln.lstrip(_BULLETS) == "販売業者"), None)
    if start is None:
        return None
    seller: dict = {}
    i = start
    while i < len(lines):
        label = lines[i].lstrip(_BULLETS)
        key = _LABEL_TO_KEY.get(label)
        if label in _ALL_LABELS:
            j, value_lines = i + 1, []
            while j < len(lines) and len(value_lines) < _MAX_VALUE_LINES and lines[j].lstrip(_BULLETS) not in _ALL_LABELS:
                value_lines.append(lines[j])
                j += 1
            if key and key not in seller:
                seller[key] = " ".join(value_lines).strip()
            i = j if value_lines else i + 1
        else:
            i += 1
    if not seller.get("businessKind"):
        return None
    out = {k: v for k, v in seller.items() if v}
    if "companyPost" in out:
        m = re.search(r"\d{3}-?\d{4}", out["companyPost"])
        out["companyPost"] = m.group(0) if m else ""
    if "contactTel" in out:
        m = _PHONE.search(out["contactTel"])
        out["contactTel"] = m.group(0) if m else ""
    if "contactMail" in out:
        m = _EMAIL.search(out["contactMail"])
        out["contactMail"] = m.group(0) if m else ""
    return {k: v for k, v in out.items() if v}


def fetch_page_info(session: requests.Session, host: str, url: str, parse, closed=None) -> FetchResult:
    """店舗の「特定商取引法」ページを1回取得して parse(html) にかける。カラーミーショップ・BASE で共通。"""
    try:
        resp = get_with_retry(session, url, timeout=30.0, sleep=_sleep)
    except requests.RequestException as e:
        # 独自ドメインに移動した店舗の、証明書の不一致・ドメイン失効(名前が引けない)は、その店舗だけの問題。連続エラー(ブロックの疑い)に数えない
        shop_only = isinstance(e, requests.exceptions.SSLError) or "NameResolutionError" in str(e) or "Failed to resolve" in str(e)
        return FetchResult("error", error=f"{type(e).__name__}", layout=shop_only)
    if resp.status_code in (404, 410):
        return FetchResult("not_found")
    if resp.status_code != 200:
        return FetchResult("error", error=f"HTTP {resp.status_code}")
    if closed is not None and closed(resp.text):
        return FetchResult("not_found")  # 準備中(パスワード付き)など、公開されていない店舗
    try:
        seller = parse(resp.text)
    except Exception as e:  # 1ページの変わった書式で、全体を止めない
        return FetchResult("error", error=f"解析に失敗: {type(e).__name__}", layout=True)
    if seller is None:
        return FetchResult("error", error="特定商取引法のページを読み取れません(独自の書式、または店舗が閉鎖された可能性)", layout=True)
    final_host = (urlsplit(resp.url).hostname or "").lower() if getattr(resp, "url", None) else ""
    if final_host and final_host != host:
        seller["finalHost"] = final_host  # 独自ドメインに移動している店舗
    return FetchResult("ok", seller=seller)


def fetch_info(session: requests.Session, host: str) -> FetchResult:
    return fetch_page_info(session, host, info_url(host), parse_sk)


def to_sample_row(host: str, seller: dict) -> dict:
    """Yahoo と同じ11列(カテゴリー以外)。カラーミーショップには、フリガナ・カテゴリー・「代表者」の項目が無い。"""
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


def value_shapes(html: str, labels: list[str]) -> list[str]:
    """診断用: 指定した項目名ごとに、値の行が「どんな種類か」だけを返す(住所・電話・メールの有無と文字数。値は出さない)。"""
    lines = _text(html)
    label_set = set(labels)
    out = [f"  [形] mailto: {len(re.findall(r'mailto:', html))}か所 / cfemail(メール保護): {len(re.findall(r'cfemail|email-protection', html))}か所"]
    for i, ln in enumerate(lines):
        if ln.lstrip(_BULLETS) not in label_set:
            continue
        kinds = []
        for v in lines[i + 1:i + 7]:
            if v.lstrip(_BULLETS) in label_set:
                break
            flags = [name for name, rx in (("〒", r"〒|\d{3}-\d{4}"), ("電話", r"0\d{1,3}-?\d{2,4}-?\d{3,4}"), ("メール", r"[\w.+-]+@[\w-]+\.[\w.]+"),
                                           ("開示", r"開示|請求"), ("都道府県", r"[都道府県]")) if re.search(rx, v)]
            kinds.append(f"<{len(v)}文字{'+' + '+'.join(flags) if flags else ''}>")
        out.append(f"  [{ln.lstrip(_BULLETS)}] " + (" ".join(kinds) if kinds else "(値なし)"))
    return out


def section_shapes(html: str, start_label: str = "特定商取引法に基づく表記", count: int = 34) -> list[str]:
    """診断用: start_label の行から count 行を、順に「形」で返す(既知の項目名はそのまま、それ以外は種類と文字数だけ。値は出さない)。
    あわせて、ストア名の取り方の手がかり(title / og:site_name の形)も返す。"""
    lines = _text(html)
    known = {"会社名", "事業者の名称", "事業者の所在地", "事業者の連絡先", "営業時間・ショップ情報など", "販売価格", "代金の支払方法・時期", "商品のお届け時期", "返品について", start_label}
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    og = re.search(r'<meta[^>]+property="og:site_name"[^>]+content="([^"]*)"', html, re.I) or re.search(r'<meta[^>]+content="([^"]*)"[^>]+property="og:site_name"', html, re.I)
    t = htmlmod.unescape(title.group(1)).strip() if title else ""
    out = [f"  [ストア名の手がかり] title: {len(t)}文字 / 区切り「|」{t.count('|')}か所「-」{t.count(' - ')}か所 / og:site_name: {'あり' + str(len(og.group(1))) + '文字' if og else 'なし'}"]
    start = next((i for i, ln in enumerate(lines) if ln.lstrip(_BULLETS) == start_label), None)
    if start is None:
        return out + ["  (見出しがありません)"]
    for k, ln in enumerate(lines[start:start + count]):
        key = ln.lstrip(_BULLETS)
        if key in known:
            out.append(f"  +{k}: [{key}]")
            continue
        flags = [name for name, rx in (("〒", r"〒|^\d{3}-\d{4}$"), ("電話", r"0\d{1,3}-\d{2,4}-\d{3,4}"), ("メール", r"[\w.+-]+@[\w-]+\.[\w.]+|\[email"),
                                       ("都道府県", r"[都道府県]"), ("開示", r"開示|請求")) if re.search(rx, ln)]
        out.append(f"  +{k}: <{len(ln)}文字{'+' + '+'.join(flags) if flags else ''}>")
    return out
