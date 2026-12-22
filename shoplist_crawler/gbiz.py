"""gBizINFO (経済産業省の法人情報API, https://info.gbiz.go.jp/) で、集めた店舗の会社名から法人番号・従業員数などを足す。

- 認証: APIトークンをリポジトリの Secret `GBIZINFO_API_TOKEN`(環境変数 GBIZINFO_API_TOKEN)で渡す。HTTPヘッダ `X-hojinInfo-api-token`
- 会社名で検索 → 「正規化した社名が一致し、都道府県も一致する法人が、ちょうど1件」のときだけ採用(同名の別会社を混ぜない)
- 採用した法人は、法人番号で詳細を引いて 従業員数・ホームページ・業種 を取る(空欄のこともある)
- 結果は DB の gbiz_cache に保存(同じ会社を引き直さない)。個人情報ではなく法人の公開情報
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from datetime import datetime, timezone

import requests

from .caa import normalize_name
from .http import get_with_retry

BASE = "https://api.info.gbiz.go.jp/hojin/v2/hojin"
TOKEN_ENV = "GBIZINFO_API_TOKEN"
DEFAULT_DELAY = 1.0
BASE_COLUMNS = ("法人番号", "従業員数", "企業ホームページ", "業種", "資本金", "設立年月日", "代表者（登記）")
# 基本情報のほかの情報種別(法人番号で結び付けて、会社ごとにまとめる)
EXTRA_COLUMNS = ("財務_事業年度", "売上高", "経常利益", "当期純利益", "純資産額", "総資産額", "従業員数（財務情報）",
                 "平均年齢", "月平均所定外労働時間", "女性労働者の割合", "平均継続勤務年数",
                 "社会保険被保険者数", "事業所数", "届出・認定", "表彰", "補助金件数", "補助金合計額", "調達件数", "調達合計額",
                 "特許件数", "意匠件数", "商標件数")
COLUMNS = BASE_COLUMNS + EXTRA_COLUMNS
_PREF = re.compile(r"^(北海道|京都府|大阪府|東京都|.{2,3}県)")


class GbizError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def new_session(token: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"X-hojinInfo-api-token": token, "Accept": "application/json", "User-Agent": "shoplist-crawler/0.1 (personal use)"})
    return s


def pref_of(addr: str) -> str:
    m = _PREF.match(re.sub(r"[\s〒]|\d{3}-?\d{4}", "", unicodedata.normalize("NFKC", addr or "")))
    return m.group(1) if m else ""


def cache_key(name: str, addr: str) -> str:
    return f"{normalize_name(name)}|{pref_of(addr)}"


def _get(session: requests.Session, url: str, params: dict | None = None) -> list[dict]:
    resp = get_with_retry(session, url, params=params)
    if resp.status_code in (401, 403, 429):  # トークン違い・上限など。続けない
        raise GbizError(f"HTTP {resp.status_code}", resp.status_code)
    if resp.status_code == 404:
        return []
    if resp.status_code != 200:
        raise GbizError(f"HTTP {resp.status_code}", resp.status_code)
    try:
        return list(resp.json().get("hojin-infos") or [])
    except ValueError as e:
        raise GbizError("JSONを読めません") from e


def pick(items: list[dict], name: str, addr: str) -> dict | None:
    """社名(正規化)と都道府県が一致する法人が、ちょうど1件のときだけ返す。"""
    want, pref = normalize_name(name), pref_of(addr)
    if not want or not pref:
        return None
    hits = [i for i in items if normalize_name(i.get("name") or "") == want and pref_of(i.get("location") or "") == pref]
    return hits[0] if len(hits) == 1 else None


def _industry(info: dict) -> str:
    v = info.get("business_items") or info.get("business_summary") or ""
    return "・".join(str(x) for x in v) if isinstance(v, list) else str(v)


def lookup(session: requests.Session, name: str, addr: str) -> dict:
    """{status: ok/ambiguous/none, corporate_number, employee_number, company_url, industry}。通信・認証の失敗は GbizError。"""
    hit = pick(_get(session, BASE, {"name": name}), name, addr)
    if hit is None:
        return {"status": "none"}
    number = str(hit.get("corporate_number") or "")
    detail = (_get(session, f"{BASE}/{number}") or [hit])[0] if number else hit
    emp = detail.get("employee_number", hit.get("employee_number"))
    return {"status": "ok", "corporate_number": number, "employee_number": "" if emp in (None, "") else str(emp),
            "company_url": str(detail.get("company_url") or hit.get("company_url") or ""), "industry": _industry(detail) or _industry(hit)}


_DB_COLS = "corporate_number, employee_number, company_url, industry, capital, founded, representative"
_RES_KEYS = ("corporate_number", "employee_number", "company_url", "industry", "capital", "founded", "representative")


def save(conn, key: str, res: dict, name: str = "", addr: str = "", sites: str = "") -> None:
    extra = json.dumps(res.get("extra") or {}, ensure_ascii=False)
    conn.execute(
        f"INSERT OR REPLACE INTO gbiz_cache(key, name, addr, sites, status, {_DB_COLS}, extra, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (key, name, addr, sites, res["status"], *(res.get(k, "") for k in _RES_KEYS), extra,
         datetime.now(timezone.utc).isoformat(timespec="seconds")))
    conn.commit()


def _values(base: tuple, extra_json: str | None) -> tuple:
    ex = json.loads(extra_json) if extra_json else {}
    return tuple(base) + tuple(str(ex.get(c, "")) for c in EXTRA_COLUMNS)


def enrich_rows(rows, conn):
    """CSVの行に gBizINFO の列(COLUMNS)を足す(DBのキャッシュにあるものだけ)。"""
    cache = {r[0]: _values(r[1:-1], r[-1]) for r in conn.execute(f"SELECT key, {_DB_COLS}, extra FROM gbiz_cache WHERE status='ok'")}
    yield from _enrich(rows, cache)


def _enrich(rows, cache: dict):
    for row in rows:
        vals = cache.get(cache_key(row.get("会社名（商号）", ""), row.get("住所", ""))) or ("",) * len(COLUMNS)
        yield {**row, **dict(zip(COLUMNS, vals))}


def enrich_rows_from_csv(rows, path: str):
    """CSVの行に gBizINFO の列を足す。gbiz-export で作った1社1行のCSV(S3の gbiz/gbiz_companies_latest.csv)から引く。"""
    import csv
    cache = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            cache[cache_key(r.get("会社名（商号）", ""), r.get("住所", ""))] = tuple(r.get(c, "") for c in COLUMNS)
    yield from _enrich(rows, cache)


COMPANY_FIELDS = ("会社名（商号）", "住所", "載っているモール") + COLUMNS


def company_rows(conn):
    """照会して法人が見つかった会社を、1社1行で返す(会社名・住所は店舗ページに書かれたもの)。"""
    for name, addr, sites, *vals, extra in conn.execute(
            f"SELECT name, addr, sites, {_DB_COLS}, extra FROM gbiz_cache WHERE status='ok' ORDER BY corporate_number"):
        yield dict(zip(COMPANY_FIELDS, (name, addr, sites, *_values(tuple(vals), extra))))


# ---- 一括ダウンロード(基本情報の全件CSV)をローカルで照合する ----

def read_bulk(path: str):
    """基本情報CSV(またはそのZIP)を1行ずつ読む。列名は「法人番号」「商号または名称」「都道府県」など。"""
    import csv
    import io
    import zipfile
    csv.field_size_limit(10**8)
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            with z.open(name) as f:
                yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))
    else:
        with open(path, encoding="utf-8-sig", newline="") as f:
            yield from csv.DictReader(f)


def bulk_addr(row: dict) -> str:
    return (row.get("都道府県") or "") + (row.get("市区町村（郡）") or "") + (row.get("番地以下") or "")


def bulk_result(row: dict) -> dict:
    return {"status": "ok", "corporate_number": row.get("法人番号", ""), "employee_number": (row.get("従業員数") or "").strip(),
            "company_url": (row.get("WebサイトURL") or "").strip(), "industry": (row.get("事業種目") or "").strip(),
            "capital": (row.get("資本金") or "").strip(), "founded": (row.get("設立年月日") or "").strip(),
            "representative": (row.get("代表者名称") or "").strip()}


def collect_candidates(rows, wanted: set[str]) -> dict[str, list[dict]]:
    """全件の中から、照合したい会社(キー=正規化した社名|都道府県)と同じものだけを集める。閉鎖した法人は除く。"""
    out: dict[str, list[dict]] = {}
    for row in rows:
        if (row.get("登記記録の閉鎖等年月日") or "").strip():
            continue
        key = f"{normalize_name(row.get('商号または名称') or '')}|{(row.get('都道府県') or '').strip()}"
        if key in wanted:
            out.setdefault(key, []).append(row)
    return out


def resolve(cands: list[dict], addr: str) -> dict | None:
    """候補が1件ならそれ。複数なら、店舗の住所の市区町村まで一致するものがちょうど1件のときだけ。"""
    if len(cands) == 1:
        return cands[0]
    from .caa import addr_key
    want = addr_key(addr)
    hits = [c for c in cands if want and addr_key(bulk_addr(c)) == want]
    return hits[0] if len(hits) == 1 else None


# ---- 他の情報種別(法人番号で結び付ける) ----

def _int(text) -> int | None:
    t = re.sub(r"[,\s円]", "", str(text or ""))
    return int(t) if re.fullmatch(r"-?\d+", t) else None


def _val_unit(row: dict, col: str) -> str:
    """「売上高」+「売上高（単位)」のように、値と単位が別の列に入っているものを「値 単位」にまとめる。"""
    v = (row.get(col) or "").strip()
    if not v:
        return ""
    unit = next(((row.get(col + u) or "").strip() for u in ("（単位）", "(単位)", "（単位)", "（単位)") if row.get(col + u)), "")
    return f"{v}{unit}"


def _first(row: dict, cols) -> str:
    return next((v for v in (_val_unit(row, c) for c in cols) if v), "")


def collect_extra(kind: str, rows, numbers: set[str]) -> dict[str, dict]:
    """情報種別(Zaimujoho など)の全件から、numbers(法人番号)の会社ぶんだけを、会社ごとの項目にまとめる。"""
    out: dict[str, dict] = {}
    best: dict[str, str] = {}
    names: dict[str, list[str]] = {}
    for r in rows:
        n = (r.get("法人番号") or "").strip()
        if n not in numbers:
            continue
        d = out.setdefault(n, {})
        if kind == "Zaimujoho":  # 事業年度が最新の1行
            year = r.get("事業年度") or ""
            if n in best and year < best[n]:
                continue
            best[n] = year
            d.update({"財務_事業年度": year, "売上高": _first(r, ("売上高", "営業収益", "営業収入", "営業総収入", "経常収益")),
                      "経常利益": _val_unit(r, "経常利益又は経常損失（△）"), "当期純利益": _val_unit(r, "当期純利益又は当期純損失（△）"),
                      "純資産額": _val_unit(r, "純資産額"), "総資産額": _val_unit(r, "総資産額"),
                      "従業員数（財務情報）": (r.get("従業員数") or "").strip()})
        elif kind == "Shokubajoho":
            d.update({"平均年齢": (r.get("従業員の平均年齢") or "").strip(), "月平均所定外労働時間": (r.get("月平均所定外労働時間") or "").strip(),
                      "女性労働者の割合": (r.get("労働者に占める女性労働者の割合") or "").strip(),
                      "平均継続勤務年数": (r.get("正社員の平均継続勤務年数") or "").strip()})
        elif kind == "Jigyousyojoho":  # 全喪(事業所を閉じた)ものは除く。被保険者数(社会保険)の合計を、従業員数の目安にする
            if (r.get("全喪年月日") or "").strip():
                continue
            d["事業所数"] = d.get("事業所数", 0) + 1
            d["社会保険被保険者数"] = d.get("社会保険被保険者数", 0) + (_int(r.get("被保険者数")) or 0)
        elif kind in ("TodokedeNinteijoho", "Hyoshojoho"):
            lst = names.setdefault(n + kind, [])
            nm = (r.get("名称") or "").strip()
            if nm and nm not in lst:
                lst.append(nm)
            d["届出・認定" if kind == "TodokedeNinteijoho" else "表彰"] = "・".join(lst[:5]) + (f"(ほか{len(lst) - 5}件)" if len(lst) > 5 else "")
        elif kind == "Hojokinjoho":
            d["補助金件数"] = d.get("補助金件数", 0) + 1
            d["補助金合計額"] = d.get("補助金合計額", 0) + (_int(r.get("金額")) or 0)
        elif kind == "Chotatsujoho":
            d["調達件数"] = d.get("調達件数", 0) + 1
            d["調達合計額"] = d.get("調達合計額", 0) + (_int(r.get("落札価格")) or 0)
        elif kind == "Tokkyojoho":
            col = {"特許": "特許件数", "意匠": "意匠件数", "商標": "商標件数"}.get((r.get("特許/意匠/商標") or "").strip())
            if col:
                d[col] = d.get(col, 0) + 1
    return out
