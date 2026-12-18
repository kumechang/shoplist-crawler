"""特定商取引法ガイド(https://www.no-trouble.caa.go.jp/search/)の「執行事例」(行政処分)の一覧を集め、集めた店舗の会社名と照合する。

- 一覧は検索フォームへの POST で取る(1ページ20件)。ページごとに token が変わるので、前のページの token を使う
- 載っているのは、原則として処分日の翌年度から5年間の処分
- 処分を受けた個人(業務禁止命令など)も載っている。会社名との照合には使わない
"""
from __future__ import annotations

import csv
import html as htmlmod
import math
import re
import time
import unicodedata
from urllib.parse import urlsplit

BASE = "https://www.no-trouble.caa.go.jp"
SEARCH_URL = BASE + "/search/"
PAGE_SIZE = 20
DEFAULT_DELAY = 3.0
FIELDS = ("事業者名", "処分内容", "取引類型", "取扱商品・役務", "違反行為", "適用条項", "処分日", "処分行政庁", "詳細URL")
_FORM = {k: "" for k in ("person", "atext", "type", "item", "action", "disposal_admin", "provision",
                         "disposal_start_y", "disposal_start_m", "disposal_start_d", "disposal_end_y", "disposal_end_m", "disposal_end_d")}
_CLASSES = {"p-search-jigyousya": "事業者名", "p-search-syobun": "処分内容", "p-search-torihiki": "取引類型", "p-search-toriatsu": "取扱商品・役務",
            "p-search-syoribi": "処分日", "p-search-syobung": "処分行政庁"}


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def parse_token(page: str) -> str:
    m = re.search(r'name="token" value="([0-9a-f]+)"', page)
    if not m:
        raise RuntimeError("token が見つかりません(サイトの作りが変わった可能性)")
    return m.group(1)


def parse_total(page: str) -> int:
    m = re.search(r"(\d+)\s*件\s*中", _text(page))
    if not m:
        raise RuntimeError("検索結果の件数が読み取れません(サイトの作りが変わった可能性)")
    return int(m.group(1))


def parse_rows(page: str) -> list[dict]:
    """検索結果の表から、1処分=1行で取り出す。"""
    out = []
    for tr in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        if "p-search-jigyousya" not in tr:
            continue
        row = {k: "" for k in FIELDS}
        cells = re.findall(r'<td class="([^"]*)">(.*?)</td>', tr, re.S)
        ihan = []
        for cls, body in cells:
            if cls in _CLASSES:
                row[_CLASSES[cls]] = _text(body)
            elif cls == "p-search-ihankoui":
                ihan.append(_text(body))
        if cls_link := re.search(r'<a [^>]*href="([^"]+)"', tr):
            row["詳細URL"] = cls_link.group(1)
        row["違反行為"] = ihan[0] if ihan else ""
        row["適用条項"] = ihan[1] if len(ihan) > 1 else ""
        out.append(row)
    return out


def fetch_all(session, delay: float = DEFAULT_DELAY, sleep=time.sleep, log=print) -> list[dict]:
    """全ページを取得する。"""
    r = session.get(SEARCH_URL, timeout=30)
    r.raise_for_status()
    token = parse_token(r.text)
    sleep(delay)
    r = session.post(BASE + "/search/result.html", data={**_FORM, "token": token, "search": "1"}, timeout=30)
    r.raise_for_status()
    total = parse_total(r.text)
    pages = max(1, math.ceil(total / PAGE_SIZE))
    rows = parse_rows(r.text)
    log(f"検索結果 {total} 件 / {pages} ページ")
    for p in range(2, pages + 1):
        token = parse_token(r.text)
        sleep(delay)
        r = session.post(BASE + f"/search/result{p}.html", data={**_FORM, "token": token, "search": ""}, timeout=30)
        r.raise_for_status()
        rows.extend(parse_rows(r.text))
    if len(rows) != total:
        raise RuntimeError(f"件数が合いません: 表示 {total} 件 / 取得 {len(rows)} 件")
    return rows


def write_csv(rows: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def read_csv(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# --- 会社名の照合 ---
_LEGAL = ("株式会社", "(株)", "有限会社", "(有)", "合同会社", "(合)", "合資会社", "合名会社", "一般社団法人", "一般財団法人", "公益社団法人", "公益財団法人",
          "特定非営利活動法人", "医療法人", "社会福祉法人", "学校法人", "協同組合", "有限責任事業組合")
MIN_KEY = 3  # 正規化後の文字数がこれ未満の名前は、別の会社と間違えやすいので照合しない


def normalize_name(name: str) -> str:
    """表記ゆれを揃える: 全角・半角、(株)・株式会社の位置、空白・記号、英字の大文字小文字。"""
    t = unicodedata.normalize("NFKC", name or "").casefold()
    for lg in _LEGAL:
        t = t.replace(lg.casefold(), "")
    t = re.sub(r"[^\w\u30fc]", "", t)  # 記号・空白を除く(長音「ー」は残す)
    return t.replace("_", "")


def name_keys(business: str) -> list[tuple[str, str]]:
    """処分を受けた事業者名から、照合用のキー [(キー, 種類)] を作る。「屋号こと個人名」は、屋号と個人名の両方。"""
    keys: list[tuple[str, str]] = []
    if "こと" in business:
        for part in business.split("こと", 1):
            k = normalize_name(part)
            if len(k) >= MIN_KEY:
                keys.append((k, "屋号・個人名"))
    k = normalize_name(business)
    if len(k) >= MIN_KEY and not keys:
        keys.append((k, "事業者名"))
    return keys


_ADDR = re.compile(r"^(.{2,3}?[都道府県])(.+?[市区町村郡])")


def addr_key(addr: str) -> str:
    """住所から「都道府県+市区町村」を取り出す(照合用)。取れなければ空。"""
    t = re.sub(r"[\s〒]|\d{3}-?\d{4}", "", unicodedata.normalize("NFKC", addr or ""))
    m = _ADDR.match(t)
    return m.group(1) + m.group(2) if m else ""


def addr_ok(action: dict, shop_addr: str) -> bool:
    """処分の一覧に所在地がある場合(金融庁の無登録業者など)は、店舗の住所の「都道府県+市区町村」も一致したときだけ一致とする。
    同名の別会社を拾わないため。所在地が「不明」などで確かめられないものは、一致にしない。所在地の無い一覧は、名前だけで判断する。"""
    loc = (action.get("所在地") or "").strip()
    if not loc:
        return True
    k = addr_key(loc)
    return bool(k) and k == addr_key(shop_addr)


def build_index(actions: list[dict]) -> dict[str, list[tuple[dict, str]]]:
    """正規化した名前 → [(処分, 種類)]。個人に出される「業務禁止命令」は、会社名との照合には使わない。"""
    idx: dict[str, list[tuple[dict, str]]] = {}
    for a in actions:
        if (a.get("処分内容") or "").startswith("業務禁止"):
            continue
        for key, kind in name_keys(a.get("事業者名") or ""):
            idx.setdefault(key, []).append((a, kind))
        if (a.get("ドメイン") or "").strip():  # 悪質通販サイトなど、ドメインで照合するもの
            idx.setdefault("domain:" + a["ドメイン"].strip().lower(), []).append((a, "ドメイン"))
    return idx


CAA_SOURCE, CAA_LAW = "消費者庁 特定商取引法ガイド(執行事例)", "特定商取引法"
MATCH_FIELDS = ("モール", "URL", "会社名（商号）", "住所", "ストア名", "処分を受けた事業者名", "照合", "情報源", "根拠法令", "処分内容", "取引類型", "取扱商品・役務", "違反行為", "処分日", "処分行政庁", "詳細URL")


def read_actions(paths: list[str]) -> list[dict]:
    """処分の一覧CSV(caa-fetch / gov-fetch が作ったもの)を、まとめて読む。情報源・根拠法令の列が無いもの(caa-fetch)は、特定商取引法ガイドのものとして扱う。"""
    out: list[dict] = []
    for p in paths:
        for a in read_csv(p):
            a.setdefault("情報源", CAA_SOURCE)
            a.setdefault("根拠法令", CAA_LAW)
            out.append(a)
    return out


def host_keys(url: str) -> list[str]:
    """店舗のURLのホスト名から、ドメイン照合用のキー(ホスト名と、その親ドメイン。2階層まで)を作る。"""
    host = (urlsplit(url or "").hostname or "").lower()
    labels = host[4:].split(".") if host.startswith("www.") else host.split(".")
    return ["domain:" + ".".join(labels[i:]) for i in range(max(len(labels) - 1, 0))]


def find_hits(index: dict, name: str, addr: str, url: str) -> list[tuple[dict, str]]:
    """店舗の会社名・住所・URLに当たる処分を [(処分, 照合の種類)] で返す。"""
    hits: list[tuple[dict, str]] = []
    key = normalize_name(name)
    if len(key) >= MIN_KEY:
        hits += [(a, k) for a, k in index.get(key, ()) if addr_ok(a, addr)]
    for hk in host_keys(url):
        hits += index.get(hk, [])
    return hits


def match_shops(site: str, shops, index: dict) -> list[dict]:
    """shops: 店舗の行(sample形式の dict)のイテラブル。会社名が処分を受けた事業者名と一致した店舗を、処分ごとに1行で返す。"""
    out, seen = [], set()
    for s in shops:
        url = s.get("URL") or ""
        if (site, url) in seen:
            continue
        seen.add((site, url))
        hits = find_hits(index, s.get("会社名（商号）") or "", s.get("住所") or "", url)
        if not hits:
            continue
        for a, kind in hits:
            out.append({
                "モール": site, "URL": url, "会社名（商号）": s.get("会社名（商号）") or "", "住所": s.get("住所") or "", "ストア名": s.get("ストア名") or "",
                "処分を受けた事業者名": a.get("事業者名") or a.get("ドメイン", ""), "照合": kind, "情報源": a.get("情報源", CAA_SOURCE), "根拠法令": a.get("根拠法令", CAA_LAW),
                "処分内容": a.get("処分内容", ""), "取引類型": a.get("取引類型", ""), "取扱商品・役務": a.get("取扱商品・役務", ""),
                "違反行為": a.get("違反行為", ""), "処分日": a.get("処分日", ""), "処分行政庁": a.get("処分行政庁", ""), "詳細URL": a.get("詳細URL", ""),
            })
    return out


FLAG_COLUMN, FLAG_SOURCE_COLUMN = "処分歴", "処分歴の根拠法令"


def flag_rows(rows, index: dict):
    """店舗の行に「処分歴」列と「処分歴の根拠法令」列を足して返す: 会社名が処分を受けた事業者名と一致すれば「あり」と根拠法令(複数なら「・」でつなぐ)、そうでなければ空欄。"""
    cache: dict[tuple[str, str, str], tuple[str, str]] = {}
    for r in rows:
        ck = (r.get("会社名（商号）") or "", r.get("住所") or "", r.get("URL") or "")
        if ck not in cache:
            hits = find_hits(index, *ck)
            laws = sorted({a.get("根拠法令") or CAA_LAW for a, _ in hits})
            cache[ck] = ("あり", "・".join(laws)) if hits else ("", "")
        yield {**r, FLAG_COLUMN: cache[ck][0], FLAG_SOURCE_COLUMN: cache[ck][1]}


def write_matches(rows: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=MATCH_FIELDS)
        w.writeheader()
        w.writerows(rows)
