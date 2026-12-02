"""BASE(https://<名前>.thebase.in/)の店舗一覧。

カラーミーショップと同じく、店舗ごとのサブドメインなので、Common Crawl(公開のWebクロールデータ)の索引から、
`*.thebase.in` のホスト名を集める(BASE自体には、1リクエストもアクセスしない)。仕組みは colorme.py と共通。
見つかるのは Common Crawl が巡回したことのある店舗だけで、独自ドメインの店舗は含まれない。
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

DOMAIN = "thebase.in"
PATTERN = "*.thebase.in"

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.thebase\.in$")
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
