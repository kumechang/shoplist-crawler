"""ANA Mall (https://anamall.ana.co.jp/) の店舗情報。

- 店舗一覧: /feature/shops.aspx (約250店舗。店舗コードは4桁)
- 店舗ごとの会社情報: /shop/shop/guide.aspx?shop=<4桁コード>
  (**書式は店舗ごとに違う**。「販売事業者名 : …」「●販売事業者名：…」「【販売事業者名】」+次の行、「販売業者」「事業責任者」など。
  項目ではなく文章で書かれた店舗は読めず、error として記録する)

robots.txt が AI クローラー向けに Crawl-delay: 10 を求めているので、既定のアクセス間隔は10秒。
取得した項目は、Yahoo と同じキー名(name, businessKind, companyPost ...)に対応づけて保存するので、
更新チェック(refresh)や変更履歴など、既存の仕組みをそのまま使える。
"""
from __future__ import annotations

import html as htmlmod
import re

import requests

from .http import get_with_retry
from .info import FetchResult, SAMPLE_HEADERS, squash_japanese_spaces

BASE = "https://anamall.ana.co.jp"
LIST_URL = BASE + "/feature/shops.aspx"
GUIDE_URL = BASE + "/shop/shop/guide.aspx?shop={code}"
DEFAULT_DELAY = 10.0  # robots.txt の Crawl-delay に合わせる

_SHOP_BLOCK = re.compile(r'<li data-kana="[^"]*">(.*?)</li>', re.S)
_SHOP_LINK = re.compile(r'/shop/top/(\d{4})-\d{4}/')
_SHOP_NAME = re.compile(r'class="shop-text"[^>]*>\s*<p>(.*?)</p>', re.S)
# 「ANAグループ」の店舗だけ、属性 data-cate に値が入る(表示用の文字は全店舗にあるが、値が空の店舗では隠れている)
_ICON = re.compile(r'<span class="block-top-shop--item--icon--ana"[^>]*data-cate="([^"]*)"')

_BULLETS = "●■◆□○▼▽・※ \t"
# 店舗ガイドは店舗ごとに書式が違う(「販売事業者名 : …」「●販売事業者名：…」「【販売事業者名】」+次の行 など)。
# 見つかった言い方を、キーに対応づける。
_SYNONYMS = {
    "businessKind": ("販売事業者名", "販売業者名", "販売業者", "販売事業者", "事業者名"),
    "name": ("ショップ名", "店舗名", "ストア名"),
    "_address": ("所在地", "住所"),
    "companyPerson": ("代表者", "代表者名"),
    "contactPerson": ("店舗運営責任者", "運営責任者", "事業責任者", "販売責任者"),
    "securityPerson": ("店舗セキュリティ責任者",),
    "_tel": ("TEL", "ＴＥＬ", "電話番号", "電話"),
    "_fax": ("FAX", "ＦＡＸ", "FAX番号", "ファックス番号"),
    "_mail": ("E-mail", "Email", "メールアドレス", "メール", "Mail"),
}
_LABEL_TO_KEY = {lab: key for key, labs in _SYNONYMS.items() for lab in labs}
_POST = re.compile(r"^〒?\s*(\d{3}-?\d{4})\s*(.*)")
_BRACKET = re.compile(r"^【([^】]{1,14})】\s*(.*)$")
_COLON = re.compile(r"^([^\s:：【】]{1,14})\s*[:：]\s*(.*)$")
_CONTACT_HEAD = re.compile(r"^(お問い合わせ先|お問合せ先|お問い合わせ窓口|お問合せ窓口|窓口)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\d{2,4}[-－ー]\d{2,4}[-－ー]\d{3,4}")
_COMPANY_LINES = 20  # 会社概要の項目は、開始行から数行〜十数行以内に並ぶ。広げると配送の説明などの電話番号を拾ってしまう
_CONTACT_LINES = 14  # 「お問い合わせ先」の見出しの直後に、窓口・TEL・FAX・メールが並ぶ
_CONTACT_HEADS = ("お問い合わせ先", "お問合せ先", "お問い合わせ窓口", "お問合せ窓口")


def parse_shop_list(html: str) -> list[tuple[str, str, str]]:
    """一覧ページから (店舗コード, 店舗名, カテゴリー) を返す。カテゴリーは「ANAグループ」の印がある店舗だけ。"""
    out, seen = [], set()
    for block in _SHOP_BLOCK.findall(html):
        m = _SHOP_LINK.search(block)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        n = _SHOP_NAME.search(block)
        name = htmlmod.unescape(re.sub(r"<[^>]+>", "", n.group(1))).strip() if n else ""
        icon = _ICON.search(block)
        out.append((m.group(1), name, htmlmod.unescape(icon.group(1)).strip() if icon else ""))
    return out


def _text(html: str) -> str:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", html, flags=re.S)
    t = re.sub(r"<(br|/p|/tr|/li|/h\d|/div|/dd|/dt|/th|/td)[^>]*>", "\n", t)
    t = htmlmod.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"[ \t\u3000]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t)


def _label_value(lines: list[str], i: int) -> tuple[str, str, int] | None:
    """lines[i] が「ラベル: 値」「ラベル：値」「【ラベル】値」「【ラベル】」(値は次の行) のとき (ラベル, 値, 使った行数) を返す。"""
    ln = lines[i].strip().lstrip(_BULLETS)
    m = _BRACKET.match(ln)
    if m:
        label, value = m.group(1).strip(), m.group(2).strip()
        if not value and i + 1 < len(lines):  # 値が次の行にある書式
            return label, lines[i + 1].strip().lstrip(_BULLETS), 2
        return label, value, 1
    m = _COLON.match(ln)
    return (m.group(1), m.group(2).strip(), 1) if m else None


def parse_guide(html: str) -> dict | None:
    """店舗ガイドから会社情報を取り出す。読み取れなければ None(独自の書式、またはページの作りが変わった)。

    書式の違い(「●」などの記号、【 】の見出し+次の行、TELの位置)は吸収する。
    「1.事業者の名称・住所・代表者氏名」の下に文章を書くだけ、のような書式は読み取れない。
    """
    lines = _text(html).split("\n")
    start = None
    for i in range(len(lines)):
        lv = _label_value(lines, i)
        if lv and _LABEL_TO_KEY.get(lv[0]) in ("businessKind", "name") and lv[1]:
            start = i
            break
    if start is None:
        return _parse_relaxed(lines)
    seller: dict = {}
    i, end = start, min(len(lines), start + _COMPANY_LINES)
    while i < end:  # 1) 会社概要の周辺: 事業者名・ショップ名・所在地・代表者・責任者・(会社の)電話
        lv = _label_value(lines, i)
        if lv:
            label, value, used = lv
            key = _LABEL_TO_KEY.get(label)
            if key and value:
                if key == "_tel":
                    pm = _PHONE.search(value)
                    if pm:
                        seller.setdefault("companyTel", pm.group(0))
                elif key not in ("_fax", "_mail"):
                    seller.setdefault(key, value)
            i += used
        else:
            i += 1
    _fill_contact(lines, start, seller)
    if "businessKind" not in seller and "name" not in seller:
        return _parse_relaxed(lines)
    return _finish(seller)


def _finish(seller: dict) -> dict:
    addr = seller.pop("_address", "")
    pm = _POST.match(addr)
    if pm:
        seller["companyPost"], seller["companyAddress"] = pm.group(1), pm.group(2).strip()
    elif addr:
        seller["companyAddress"] = addr
    # お問い合わせ先の電話は、無ければ会社の電話で代用する
    if "contactTel" not in seller and "companyTel" in seller:
        seller["contactTel"] = seller["companyTel"]
    seller.pop("companyTel", None)
    return seller


def _is_contact_head(line: str) -> bool:
    ln = line.strip().lstrip(_BULLETS)
    return ln in _CONTACT_HEADS or any(ln.startswith(h) and ln[len(h):len(h) + 1] in (" ", "\u3000", ":", "：") for h in _CONTACT_HEADS)


def _fill_contact(lines: list[str], start: int, seller: dict) -> None:
    """2) 「お問い合わせ先」の見出し(その言葉だけの行、または見出し+値)の直後: 電話・FAX・メール。
    見出しはページに何か所もあるので、すべて見る(先に見つかった値を優先)。本文中の言及や、規約の中の記述は見ない。"""
    for head in (j for j in range(start + 1, len(lines)) if _is_contact_head(lines[j])):
        j, stop = head, min(len(lines), head + 1 + _CONTACT_LINES)
        while j < stop:
            hit = _relaxed_label(lines, j)
            used = 1
            if hit:
                key, value, used = hit
                if key == "_tel":
                    pm = _PHONE.search(value)
                    if pm:
                        seller.setdefault("contactTel", pm.group(0))
                elif key == "_fax":
                    pm = _PHONE.search(value)
                    if pm:
                        seller.setdefault("contactFax", pm.group(0))
                elif key == "_mail":
                    em = _EMAIL.search(value)
                    if em:
                        seller.setdefault("contactMail", em.group(0))
            elif j == head:  # 「お問い合わせ先 03-1234-5678」のように、見出しと同じ行に値がある
                pm, em = _PHONE.search(lines[j]), _EMAIL.search(lines[j])
                if pm:
                    seller.setdefault("contactTel", pm.group(0))
                if em:
                    seller.setdefault("contactMail", em.group(0))
            j += used


# 別の書式(「会社概要」の見出しの下に並ぶ):
#   ・項目名だけの行 + 次の行に値   例) 「所在地」 / (次の行)住所
#   ・項目名 + 空白 + 値           例) 「販売業者 ○○」
#   ・会社名だけの行(項目名なし) + 「TEL:」「代表者:」などのコロン形式
_RELAXED_EXTRA = {"businessKind": ("会社名", "運営会社", "店舗運営会社"), "name": ("販売店屋号", "屋号", "店名"), "contactPerson": ("責任者",)}
_RELAXED_LABELS = {lab: key for key, labs in {**{k: tuple(v) for k, v in _SYNONYMS.items()}, **_RELAXED_EXTRA}.items() for lab in labs}
_RELAXED_LABELS.update(_LABEL_TO_KEY)
_LABELS_BY_LEN = sorted(_RELAXED_LABELS, key=len, reverse=True)
_COMPANY_WORDS = re.compile(r"株式会社|有限会社|合同会社|合資会社|\(株\)|（株）|㈱|Inc|Co\.|LTD", re.I)
_RELAXED_LINES = 30


def _relaxed_label(lines: list[str], i: int) -> tuple[str, str, int] | None:
    """lines[i] を (キー, 値, 使った行数) にする。コロン・【 】・空白区切り・項目名だけの行(値は次の行)に対応。"""
    lv = _label_value(lines, i)
    if lv and lv[0] in _RELAXED_LABELS:
        label, value, used = lv
        if value or used == 1:
            return _RELAXED_LABELS[label], value, used
    ln = lines[i].strip().lstrip(_BULLETS)
    for lab in _LABELS_BY_LEN:
        if not ln.startswith(lab):
            continue
        rest = ln[len(lab):]
        if not rest.strip():  # 項目名だけの行 → 値は次の行(次の行も項目名のときは値なし)
            nxt = lines[i + 1].strip().lstrip(_BULLETS) if i + 1 < len(lines) else ""
            if nxt and not any(nxt == x or nxt.startswith(x + " ") or nxt.startswith(x + "\u3000") for x in _RELAXED_LABELS):
                return _RELAXED_LABELS[lab], nxt, 2
            return None
        if rest[0] in (" ", "\u3000") or (_RELAXED_LABELS[lab] in ("_tel", "_fax") and rest[0] in "0123456789０１２３４５６７８９(（"):
            return _RELAXED_LABELS[lab], rest.strip(), 1
    return None


def _parse_relaxed(lines: list[str]) -> dict | None:
    heads = [i for i, ln in enumerate(lines) if ln.strip() == "会社概要"]
    if not heads:
        return None
    start = heads[-1]  # 見出しは、ナビゲーションとページ本文の2か所に出る。本文のほう
    end = min(len(lines), start + 1 + _RELAXED_LINES)
    seller: dict = {}
    first_label, unlabeled = None, []
    i = start + 1
    while i < end:
        if lines[i].strip().lstrip(_BULLETS) in _CONTACT_HEADS:
            break
        hit = _relaxed_label(lines, i)
        if hit:
            key, value, used = hit
            if first_label is None:
                first_label = i
            if key == "_address" and re.fullmatch(r"〒?\s*\d{3}-?\d{4}", value.strip()) and i + used < end:
                value, used = value.strip() + " " + lines[i + used].strip(), used + 1  # 郵便番号だけの行 + 次の行に住所
            if value:
                if key == "_tel":
                    pm = _PHONE.search(value)
                    if pm:
                        seller.setdefault("companyTel", pm.group(0))
                elif key not in ("_fax", "_mail"):
                    seller.setdefault(key, value)
            i += used
        else:
            if first_label is None and lines[i].strip():
                unlabeled.append(lines[i].strip())
            i += 1
    if "businessKind" not in seller:
        # 項目名のない会社名の行: 最初の項目名より前の行から、会社名らしいものを選ぶ(郵便番号つきの行は住所)
        cands = [x for x in unlabeled if not x.lstrip(_BULLETS).startswith("〒")]
        pick = next((x for x in cands if _COMPANY_WORDS.search(x)), None) or (cands[-1] if cands else None)
        if pick and first_label is not None:
            seller["businessKind"] = pick
        if "_address" not in seller:
            addr = next((x for x in unlabeled if x.lstrip(_BULLETS).startswith("〒")), None)
            if addr:
                seller["_address"] = addr.lstrip(_BULLETS)
    if "businessKind" not in seller and "name" not in seller:
        return None
    _fill_contact(lines, start, seller)
    return _finish(seller)



def fetch_guide(session: requests.Session, code: str) -> FetchResult:
    try:
        resp = get_with_retry(session, GUIDE_URL.format(code=code))
    except requests.RequestException as e:
        return FetchResult("error", error=f"{type(e).__name__}: {e}")
    if resp.status_code == 404:
        return FetchResult("not_found")
    if resp.status_code != 200:
        return FetchResult("error", error=f"HTTP {resp.status_code}")
    try:
        seller = parse_guide(resp.text)
    except Exception as e:  # 1ページの変わった書式で、全体を止めない
        return FetchResult("error", error=f"解析に失敗: {type(e).__name__}", layout=True)
    if seller is None:
        return FetchResult("error", error="会社概要を読み取れません(独自の書式の可能性)", layout=True)
    return FetchResult("ok", seller=seller)


def fetch_shop_list(session: requests.Session) -> list[tuple[str, str, str]]:
    resp = get_with_retry(session, LIST_URL)
    if resp.status_code != 200:
        raise RuntimeError(f"ショップ一覧の取得に失敗: HTTP {resp.status_code}")
    shops = parse_shop_list(resp.text)
    if not shops:
        raise RuntimeError("ショップ一覧から店舗を1件も読み取れません(ページの作りが変わった可能性)")
    return shops


def to_sample_row(code: str, seller: dict) -> dict:
    """Yahoo と同じ11列(カテゴリー以外)。ANA Mall にはフリガナがないので空欄。"""
    post = seller.get("companyPost") or ""
    row = {h: "" for h in SAMPLE_HEADERS}
    row.update({
        "URL": GUIDE_URL.format(code=code),
        "会社名（商号）": seller.get("businessKind") or "",
        "郵便番号": f"〒{post}" if post else "",
        "住所": seller.get("companyAddress") or "",
        "代表者": squash_japanese_spaces(seller.get("companyPerson") or ""),
        "ストア名": seller.get("name") or "",
        "運営責任者": seller.get("contactPerson") or "",
        "お問い合わせ電話番号": seller.get("contactTel") or "",
        "お問い合わせメールアドレス": seller.get("contactMail") or "",
    })
    del row["カテゴリー"]
    return row


_DIAG_LABELS = tuple(sorted(
    {lab for labs in _SYNONYMS.values() for lab in labs} | {"会社概要", "運営会社", "会社名", "販売店屋号", "お問い合わせ先", "責任者"},
    key=len, reverse=True))


def _shape(line: str) -> str:
    """1行を「形」だけで表す。既知の項目名はそのまま、それ以外(会社名・氏名・住所・電話・メールなどの値)は文字数だけにする。"""
    ln = line.strip().lstrip(_BULLETS)
    for lab in _DIAG_LABELS:
        m = re.match(rf"^【?{re.escape(lab)}】?\s*([:：]?)\s*(.*)$", ln)
        if m:
            sep = "コロン" if m.group(1) else ("空白" if ln[len(lab):len(lab) + 1] in (" ", "\u3000") else "")
            rest = len(m.group(2))
            return f"[{lab}]" + (f" {sep}+値{rest}文字" if rest else " (値なし→次の行?)")
    return f"<{len(ln)}文字>"


def diagnose_guide(html: str) -> list[str]:
    """読み取れない店舗ガイドの「書式」だけを説明する行を返す(診断用)。
    値(会社名・住所・氏名・電話・メール)は出さない。出すのは既知の項目名と、行の文字数だけ。"""
    lines = [x for x in _text(html).split("\n") if x.strip()]
    heads = [i for i, x in enumerate(lines) if x.strip() == "会社概要"]
    out = [f"  テキスト{len(lines)}行 / 「会社概要」の行: {len(heads)}か所"]
    if not heads:
        out.append("  「会社概要」の見出しが無い")
        return out
    start = heads[-1] if len(heads) > 1 else heads[0]
    for i in range(start, min(len(lines), start + 22)):
        out.append(f"  +{i - start}: {_shape(lines[i])}")
    contact = [i for i, x in enumerate(lines) if i > start and x.strip().lstrip(_BULLETS) in _CONTACT_HEADS]
    out.append(f"  「お問い合わせ先」の見出し: {len(contact)}か所(会社概要から +{[i - start for i in contact][:6]} 行目)")
    if contact:
        c = contact[-1]
        for i in range(c, min(len(lines), c + 14)):
            out.append(f"  c+{i - c}: {_shape(lines[i])}")
    return out
