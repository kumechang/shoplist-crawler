"""楽天市場 (https://www.rakuten.co.jp/) の店舗情報。

- 店舗の発見: ジャンルページ `/category/<ジャンルID>/` に載っている店舗ID(`item.rakuten.co.jp/<店舗ID>/` など)を集める。
  入口の(シード)ジャンルのページに出てくる下位ジャンルのリンクは、検索語として足す(下位のページからはさらに広げない)。
- 店舗ごとの情報: `/<店舗ID>/info.html` (会社概要。EUC-JP)。会社名・住所・電話・代表者・運営責任者・メールを取る。

robots.txt で禁止されているのは `/com/`、`/shops/` など。上記の `/category/`、`/<店舗ID>/info.html` は禁止されていない。
ブロック(403)されたら、その回は止める(プロキシなどで回避しない)。取得した項目は Yahoo と同じキー名に対応づけて保存する。
"""
from __future__ import annotations

import html as htmlmod
import re

import requests

from .http import get_with_retry
from .info import FetchResult, SAMPLE_HEADERS, squash_japanese_spaces

BASE = "https://www.rakuten.co.jp"
GENRE_URL = BASE + "/category/{genre}/"
INFO_URL = BASE + "/{shop_id}/info.html"
DEFAULT_DELAY = 3.0  # 2.5秒以上。fetch は最大50%ランダムに上乗せする
SITE = "rakuten"
FORM_COLUMN = "お問い合わせフォームURL"
FORM_URL = "https://ask.step.rakuten.co.jp/inquiry-form/?ms=500&shop_id={num}"
_FORM_LINK = re.compile(r"ask\.step\.rakuten\.co\.jp/inquiry-form/\?[^\"'\s<>]*?\bshop_id=(\d+)")

# 入口のジャンル(美容・コスメ)
SEED_GENRES = ["100939", "100944", "100940", "204233", "564517", "100878", "100960", "111787"]

# 店舗ではないパス
RESERVED = {
    "category", "com", "event", "gold", "shops", "shop", "search", "ranking", "images", "backup", "item", "www", "hb",
    "myrakuten", "user", "special", "campaign", "review", "api", "help", "info", "doc", "inforanking",
}

_SHOP_LINK = re.compile(r"https?://(?:item|www)\.rakuten\.co\.jp/([A-Za-z0-9][A-Za-z0-9_-]*)/")
_GENRE_LINK = re.compile(r"rakuten\.co\.jp/category/(\d+)/")
_TITLE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_POST = re.compile(r"〒\s*(\d{3})-?(\d{4})\s*(.*)")
_PREF = re.compile("北海道|青森県|岩手県|宮城県|秋田県|山形県|福島県|茨城県|栃木県|群馬県|埼玉県|千葉県|東京都|神奈川県|新潟県|富山県|石川県|福井県|山梨県|長野県|岐阜県|静岡県|愛知県|三重県|滋賀県|京都府|大阪府|兵庫県|奈良県|和歌山県|鳥取県|島根県|岡山県|広島県|山口県|徳島県|香川県|愛媛県|高知県|福岡県|佐賀県|長崎県|熊本県|大分県|宮崎県|鹿児島県|沖縄県")
_JA = re.compile("[\u3040-\u30ff\u4e00-\u9fff]")
_TEL = re.compile(r"^(?:TEL|電話番号|電話)\s*[:：]\s*(.*)$")
_FAX = re.compile(r"(?:FAX|ファックス)\s*[:：]?\s*([\d\-－ー()（）]+)", re.I)
_PHONE_BODY = re.compile(r"[\d\-－ー()（）]{9,}")
_PERSON = re.compile(r"^代表者\s*[:：]\s*(.+)$")
_MANAGER = re.compile(r"^店舗運営責任者\s*[:：]\s*(.+)$")
_OWN_MAIL = re.compile(r"@(?:[\w-]+\.)*(?:rakuten\.co\.jp|rakuten\.com|mail\.rakuten\.co\.jp)$", re.I)


class DiscoverError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def decode(resp) -> str:
    """会社概要は EUC-JP、ジャンルページは UTF-8。meta の charset を見て決める(読めなければ UTF-8)。"""
    raw = resp.content
    head = raw[:2000].decode("ascii", errors="ignore").lower()
    if "charset=euc-jp" in head or "charset=euc_jp" in head:
        return raw.decode("euc_jp", errors="replace")
    if "charset=shift_jis" in head or "charset=x-sjis" in head:
        return raw.decode("cp932", errors="replace")
    return raw.decode("utf-8", errors="replace")


def parse_genre(html: str) -> tuple[list[str], list[str]]:
    """ジャンルページから (店舗IDの一覧, 下位ジャンルIDの一覧) を、現れた順・重複なしで返す。"""
    shops: list[str] = []
    for sid in _SHOP_LINK.findall(html):
        if sid.lower() not in RESERVED and sid not in shops:
            shops.append(sid)
    genres: list[str] = []
    for g in _GENRE_LINK.findall(html):
        if g not in genres:
            genres.append(g)
    return shops, genres


GENRE_INDEX_URL = BASE + "/category/"

# ジャンル一覧ページ(/category/)の構造: 第1階層は <a class="gtc-genreUnit__link">…<div class="gtc-genreUnit__title">名前</div></a>、
# その下の第2階層は <a class="gtc-genreUnit__itemLink">名前</a>(直前の第1階層の子)
_TREE = re.compile(
    r'<a[^>]*href="[^"]*?/category/(\d+)/?"[^>]*class="gtc-genreUnit__link"[^>]*>(.*?)</a>'
    r'|<a[^>]*href="[^"]*?/category/(\d+)/?"[^>]*class="gtc-genreUnit__itemLink"[^>]*>(.*?)</a>',
    re.S,
)
_TITLE_DIV = re.compile(r'<div[^>]*class="gtc-genreUnit__title"[^>]*>(.*?)</div>', re.S)
_TAGS = re.compile(r"<[^>]+>")
_PAGE_TITLE = re.compile(r"<title>\s*【楽天市場】\s*(.*?)\s*の通販", re.S)


def _text(frag: str) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(_TAGS.sub("", frag))).strip()


def parse_genre_tree(html: str) -> dict[str, str]:
    """ジャンル一覧ページから ジャンルID → 名前 を返す。第1階層は「名前」、第2階層は「第1階層の名前/名前」。"""
    labels: dict[str, str] = {}
    top = ""
    for m in _TREE.finditer(html):
        if m.group(1):  # 第1階層
            t = _TITLE_DIV.search(m.group(2))
            name = _text(t.group(1)) if t else _text(m.group(2))
            if name:
                top = name
                labels.setdefault(m.group(1), name)
        elif top:
            name = _text(m.group(4))
            if name:
                labels.setdefault(m.group(3), f"{top}/{name}")
    return labels


def parse_page_title(html: str) -> str:
    """ジャンルページのタイトル(【楽天市場】○○の通販)から ○○ を返す。読めなければ空。"""
    m = _PAGE_TITLE.search(html)
    return _text(m.group(1)) if m else ""


def genre_index_full(session: requests.Session) -> tuple[list[str], dict[str, str]]:
    """ジャンル一覧ページの (ジャンルIDの一覧, ジャンルID → 名前)。"""
    resp = get_with_retry(session, GENRE_INDEX_URL)
    if resp.status_code != 200:
        raise DiscoverError(f"HTTP {resp.status_code}", resp.status_code)
    html = decode(resp)
    return parse_genre(html)[1], parse_genre_tree(html)


def genre_page_full(session: requests.Session, genre: str) -> tuple[list[str], list[str], str]:
    """(店舗IDの一覧, 下位ジャンルIDの一覧, ページのタイトルのジャンル名)。"""
    resp = get_with_retry(session, GENRE_URL.format(genre=genre))
    if resp.status_code != 200:
        raise DiscoverError(f"HTTP {resp.status_code}", resp.status_code)
    html = decode(resp)
    shops, genres = parse_genre(html)
    return shops, genres, parse_page_title(html)


def genre_index(session: requests.Session) -> list[str]:
    """ジャンル一覧ページ(/category/)に載っている、楽天全体のジャンルIDを返す。"""
    resp = get_with_retry(session, GENRE_INDEX_URL)
    if resp.status_code != 200:
        raise DiscoverError(f"HTTP {resp.status_code}", resp.status_code)
    return parse_genre(decode(resp))[1]


def genre_page(session: requests.Session, genre: str) -> tuple[list[str], list[str]]:
    resp = get_with_retry(session, GENRE_URL.format(genre=genre))
    if resp.status_code != 200:
        raise DiscoverError(f"HTTP {resp.status_code}", resp.status_code)
    return parse_genre(decode(resp))


def _lines(html: str) -> list[str]:
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    t = re.sub(r"<br\s*/?>|</(p|div|tr|li|h\d|dd|dt|td|th)>", "\n", t, flags=re.I)
    t = htmlmod.unescape(re.sub(r"<[^>]+>", "", t)).replace("\u3000", " ")
    return [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.split("\n") if ln.strip()]


def _is_addr(line: str) -> bool:
    return line.startswith("〒") or bool(_PREF.search(line[:30]))


def parse_info(html: str) -> dict | None:
    """会社概要ページから会社情報を取り出す。見つからなければ None。

    `TEL:` の行を起点に、上へ5行以内の「〒 または 都道府県 を含む行」を住所、その1行上(郵便番号だけの行は飛ばす)を会社名とする。
    海外事業者・楽天の代理運営は seller["excluded"] に理由を入れる(CSVには出さない)。
    """
    lines = _lines(html)
    start = next((i for i, ln in enumerate(lines) if _TEL.match(ln)), None)
    if start is None:
        return None
    addr_i = next((j for j in range(start - 1, max(start - 6, -1), -1) if _is_addr(lines[j])), None)
    if addr_i is None:  # 日本の住所でないとき(海外事業者)は、TEL の1行上を住所とみなす
        if start < 2:
            return None
        addr_i = start - 1
    seller: dict = {}
    # 住所(「〒」だけの行なら、次の行に住所が続く)
    addr = lines[addr_i]
    pm = _POST.match(addr)
    if pm:
        seller["companyPost"] = f"{pm.group(1)}-{pm.group(2)}"
        addr = pm.group(3).strip()
        if not addr and addr_i + 1 < start:
            addr = lines[addr_i + 1]
    seller["companyAddress"] = addr
    # 会社名: 住所の1行上(郵便番号だけの行は飛ばす)
    k = addr_i - 1
    while k >= 0 and re.fullmatch(r"〒?\s*\d{3}-?\d{4}", lines[k]):
        k -= 1
    if k >= 0:
        seller["businessKind"] = lines[k]
    # 電話・FAX
    tel = _TEL.match(lines[start]).group(1)
    fm = _FAX.search(tel)
    if fm:
        seller["contactFax"] = fm.group(1).strip()
        tel = tel[: fm.start()]
    pm2 = _PHONE_BODY.search(tel)
    if pm2:
        seller["contactTel"] = pm2.group(0)
    # 代表者・運営責任者(起点のあと数行以内)
    for ln in lines[start + 1: start + 8]:
        if (m := _PERSON.match(ln)) and "companyPerson" not in seller:
            seller["companyPerson"] = m.group(1).strip()
        elif (m := _MANAGER.match(ln)) and "contactPerson" not in seller:
            seller["contactPerson"] = re.sub(r"\s*[（(].*[)）]\s*$", "", m.group(1)).strip()
    # メール: 楽天のドメインは除く。個人情報の窓口(privacy@ など)は後回し
    mails = [m for m in dict.fromkeys(_EMAIL.findall("\n".join(lines))) if not _OWN_MAIL.search(m)]
    mails.sort(key=lambda m: m.lower().startswith(("privacy", "personal", "kojin")))
    if mails:
        seller["contactMail"] = mails[0]
    # お問い合わせフォーム(ページ内のリンクから店舗番号を取る。無ければ空文字=「調べたが無かった」)
    fm2 = _FORM_LINK.search(htmlmod.unescape(html))
    seller["inquiryUrl"] = FORM_URL.format(num=fm2.group(1)) if fm2 else ""
    # ストア名(<title>の「【楽天市場】○○ [会社概要]」)
    tm = _TITLE.search(html)
    if tm:
        name = re.sub(r"\s*\[[^\]]*\]\s*$", "", re.sub(r"^\s*【楽天市場】", "", htmlmod.unescape(tm.group(1)).strip())).strip()
        if name:
            seller["name"] = name
    # 除外: 海外事業者 / 楽天の代理運営
    name = seller.get("businessKind", "")
    if not _PREF.search(seller["companyAddress"]) and "companyPost" not in seller and not _JA.search(seller["companyAddress"]):
        seller["excluded"] = "overseas"
    elif "楽天グループ" in name or any("代理で運営" in ln for ln in lines[max(start - 6, 0):start]):
        seller["excluded"] = "rakuten-proxy"
    return seller


def fetch_info(session: requests.Session, shop_id: str) -> FetchResult:
    try:
        resp = get_with_retry(session, INFO_URL.format(shop_id=shop_id))
    except requests.RequestException as e:
        return FetchResult("error", error=f"{type(e).__name__}: {e}")
    if resp.status_code == 404:
        return FetchResult("not_found")
    if resp.status_code in (403, 429):  # ブロックされた: 叩き続けず、その回を止める
        return FetchResult("error", error=f"HTTP {resp.status_code}(アクセス制限)", fatal=True)
    if resp.status_code != 200:
        return FetchResult("error", error=f"HTTP {resp.status_code}")
    try:
        seller = parse_info(decode(resp))
    except Exception as e:  # 1ページで全体を止めない
        return FetchResult("error", error=f"解析に失敗: {type(e).__name__}", layout=True)
    if seller is None:
        return FetchResult("error", error="会社概要を読み取れません(会社概要のない店舗、または作りが変わった可能性)", layout=True)
    return FetchResult("ok", seller=seller)


def to_sample_row(shop_id: str, seller: dict) -> dict | None:
    """Yahoo と同じ11列(カテゴリー以外)と、お問い合わせフォームURL。除外対象(海外事業者・楽天の代理運営)は None(CSVに出さない)。"""
    if seller.get("excluded"):
        return None
    post = seller.get("companyPost") or ""
    row = {h: "" for h in SAMPLE_HEADERS}
    row.update({
        "URL": INFO_URL.format(shop_id=shop_id),
        "会社名（商号）": seller.get("businessKind") or "",
        "郵便番号": f"〒{post}" if post else "",
        "住所": seller.get("companyAddress") or "",
        "代表者": squash_japanese_spaces(seller.get("companyPerson") or ""),
        "ストア名": seller.get("name") or "",
        "運営責任者": seller.get("contactPerson") or "",
        "お問い合わせ電話番号": seller.get("contactTel") or "",
        "お問い合わせメールアドレス": seller.get("contactMail") or "",
        FORM_COLUMN: seller.get("inquiryUrl") or "",
    })
    del row["カテゴリー"]
    return row
