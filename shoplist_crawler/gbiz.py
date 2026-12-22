"""gBizINFO (経済産業省の法人情報API, https://info.gbiz.go.jp/) で、集めた店舗の会社名から法人番号・従業員数などを足す。

- 認証: APIトークンをリポジトリの Secret `GBIZINFO_API_TOKEN`(環境変数 GBIZINFO_API_TOKEN)で渡す。HTTPヘッダ `X-hojinInfo-api-token`
- 会社名で検索 → 「正規化した社名が一致し、都道府県も一致する法人が、ちょうど1件」のときだけ採用(同名の別会社を混ぜない)
- 採用した法人は、法人番号で詳細を引いて 従業員数・ホームページ・業種 を取る(空欄のこともある)
- 結果は DB の gbiz_cache に保存(同じ会社を引き直さない)。個人情報ではなく法人の公開情報
"""
from __future__ import annotations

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
COLUMNS = ("法人番号", "従業員数", "企業ホームページ", "業種")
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


def save(conn, key: str, res: dict, name: str = "", addr: str = "", sites: str = "") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO gbiz_cache(key, name, addr, sites, status, corporate_number, employee_number, company_url, industry, fetched_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (key, name, addr, sites, res["status"], res.get("corporate_number", ""), res.get("employee_number", ""), res.get("company_url", ""),
         res.get("industry", ""), datetime.now(timezone.utc).isoformat(timespec="seconds")))
    conn.commit()


def enrich_rows(rows, conn):
    """CSVの行に 法人番号・従業員数・企業ホームページ・業種 を足す(DBのキャッシュにあるものだけ)。"""
    cache = {r[0]: r[1:] for r in conn.execute(
        "SELECT key, corporate_number, employee_number, company_url, industry FROM gbiz_cache WHERE status='ok'")}
    for row in rows:
        vals = cache.get(cache_key(row.get("会社名（商号）", ""), row.get("住所", ""))) or ("", "", "", "")
        yield {**row, **dict(zip(COLUMNS, vals))}


COMPANY_FIELDS = ("会社名（商号）", "住所", "載っているモール") + COLUMNS


def company_rows(conn):
    """照会して法人が見つかった会社を、1社1行で返す(会社名・住所は店舗ページに書かれたもの)。"""
    for name, addr, sites, num, emp, url, ind in conn.execute(
            "SELECT name, addr, sites, corporate_number, employee_number, company_url, industry FROM gbiz_cache "
            "WHERE status='ok' ORDER BY corporate_number"):
        yield dict(zip(COMPANY_FIELDS, (name, addr, sites, num, emp, url, ind)))
