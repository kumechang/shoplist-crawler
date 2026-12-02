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

import re
from urllib.parse import urlsplit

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
