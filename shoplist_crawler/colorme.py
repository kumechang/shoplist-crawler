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

import json
import re
import time
from urllib.parse import urlsplit

import requests

from .http import get_with_retry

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


def num_pages(session: requests.Session, cdx_api: str, pattern: str = PATTERN) -> int:
    """このクロールの索引で、パターンに合う結果が何ページあるか(無ければ 0)。"""
    resp = _get(session, cdx_api, {"url": pattern, "showNumPages": "true", "output": "json"}, allow_404=True)
    if resp is None:
        return 0
    try:
        return int(resp.json().get("pages", 0))
    except (ValueError, AttributeError, TypeError) as e:
        raise IndexError_("ページ数を読めません") from e


def fetch_page(session: requests.Session, cdx_api: str, page: int, pattern: str = PATTERN) -> list[str]:
    """索引の1ページぶんの URL。"""
    resp = _get(session, cdx_api, {"url": pattern, "output": "json", "fl": "url", "page": str(page)}, allow_404=True)
    return parse_urls(resp.text) if resp is not None else []


def _sleep(seconds: float) -> None:
    time.sleep(seconds)  # 呼び出し時に time.sleep を引く(テストで差し替えられるように)


def _get(session, url, params=None, allow_404=False):
    try:
        resp = get_with_retry(session, url, params=params, retries=4, backoff=5.0, max_wait=120.0, timeout=TIMEOUT, sleep=_sleep)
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


def unit(crawl_id: str, page: int | str) -> str:
    return f"cc|{crawl_id}|{page}"


def hosts_of(urls) -> set[str]:
    return {h for h in map(host_of, urls) if h}

