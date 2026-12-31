"""SQLiteへの保存。店舗ID(発見済み)と取得結果を1テーブルで管理する。"""
from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator

from .info import EXPORT_FIELDS, SAMPLE_HEADERS, diff_sellers, to_row, to_sample_row

SCHEMA = """
CREATE TABLE IF NOT EXISTS sellers (
    seller_id     TEXT PRIMARY KEY,
    api_name      TEXT,
    discovered_at TEXT NOT NULL,
    fetched_at    TEXT,
    status        TEXT,          -- NULL=未取得 / ok / closed(取得できていた店舗が404に) / not_found / error
    error         TEXT,
    raw_json      TEXT,          -- info.html の seller をそのまま保存(閉店後も最後の内容を残す)
    closed_at       TEXT,        -- 閉店(404)を検出した時刻
    last_changed_at TEXT         -- 更新チェックで内容の変化を検出した最後の時刻
);
CREATE INDEX IF NOT EXISTS idx_sellers_status ON sellers(status);

-- 更新チェックで検出した変更の履歴(個人情報を含むので、公開しないこと)
CREATE TABLE IF NOT EXISTS seller_changes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id  TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    field      TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT
);
CREATE INDEX IF NOT EXISTS idx_changes_at ON seller_changes(changed_at);

-- 店舗名検索で店舗を探すサイト(au PAY マーケット)の検索語と進捗。
-- 検索語は1文字から始め、見つかった店舗名に出てくる文字を足していく。freq はその文字を含む店舗名の数
CREATE TABLE IF NOT EXISTS search_queries (
    site       TEXT NOT NULL,
    query      TEXT NOT NULL,
    seed       INTEGER NOT NULL DEFAULT 0,
    freq       INTEGER NOT NULL DEFAULT 0,
    total      INTEGER,
    pages_done INTEGER NOT NULL DEFAULT 0,
    done_at    TEXT,
    PRIMARY KEY (site, query)
);

-- 小さな設定・状態(例: 楽天のジャンル確認を、新規店舗が少なくなって止めた日時)
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- gBizINFO で会社名から引いた法人情報(同じ会社を引き直さない)。key = 正規化した社名|都道府県。status: ok / none(一致なし・曖昧)
CREATE TABLE IF NOT EXISTS gbiz_cache (
    key              TEXT PRIMARY KEY,
    name             TEXT,          -- 照会した会社名・住所(最初に見つけたもの)と、載っていたモール
    addr             TEXT,
    sites            TEXT,
    status           TEXT NOT NULL,
    corporate_number TEXT,
    employee_number  TEXT,
    company_url      TEXT,
    industry         TEXT,
    capital          TEXT,
    founded          TEXT,
    representative   TEXT,
    extra            TEXT,          -- 他の情報種別(財務・職場・事業所・補助金など)をまとめたJSON
    fetched_at       TEXT NOT NULL
);

-- カテゴリー一覧(カテゴリID取得API)の結果のキャッシュ。毎回の実行で、数百回のAPI呼び出しをやり直さないため。
-- root_id=1 は「トップ階層のカテゴリーの一覧」(depth=1)。それ以外は、そのトップカテゴリーの配下の検索対象
CREATE TABLE IF NOT EXISTS category_targets (
    root_id     INTEGER NOT NULL,
    category_id INTEGER NOT NULL,
    depth       INTEGER NOT NULL,
    name        TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (root_id, category_id)
);

-- 店舗がどのカテゴリー(例: メンズファッション/その他メンズファッション)の商品検索で見つかったか
CREATE TABLE IF NOT EXISTS seller_categories (
    seller_id TEXT NOT NULL,
    category  TEXT NOT NULL,
    PRIMARY KEY (seller_id, category)
);

-- 楽天のジャンルID → ジャンルの名前(「第1階層/第2階層」。第3階層以下は、見つけた親のジャンルと同じ名前)
CREATE TABLE IF NOT EXISTS genre_labels (
    genre_id TEXT PRIMARY KEY,
    label    TEXT NOT NULL
);

-- カテゴリー検索の進捗。1ユニット = カテゴリー×価格帯(例 "2495:all", "2495:500-999")。
-- state: done=全件取得済み / split=件数が多いので価格帯に分割済み(子の進捗を見る)
CREATE TABLE IF NOT EXISTS crawl_units (
    unit    TEXT PRIMARY KEY,
    state   TEXT NOT NULL,
    total   INTEGER,
    done_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def set_genre_labels(conn: sqlite3.Connection, labels: dict[str, str], overwrite: bool = False) -> None:
    """ジャンルIDの名前を保存する。overwrite=False なら、すでにあるものは変えない。"""
    verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
    conn.executemany(f"{verb} INTO genre_labels(genre_id, label) VALUES (?,?)", list(labels.items()))
    conn.commit()


def get_genre_label(conn: sqlite3.Connection, genre_id: str) -> str | None:
    row = conn.execute("SELECT label FROM genre_labels WHERE genre_id=?", (genre_id,)).fetchone()
    return row[0] if row else None


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
    else:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, value))
    conn.commit()


def _cutoff(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    # 古いバージョンで作ったDB(Artifactから復元したもの)に、後から増えた列を足す
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sellers)")}
    for col in ("closed_at", "last_changed_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE sellers ADD COLUMN {col} TEXT")
    gcols = {r[1] for r in conn.execute("PRAGMA table_info(gbiz_cache)")}
    for col in ("capital", "founded", "representative", "extra"):
        if col not in gcols:
            conn.execute(f"ALTER TABLE gbiz_cache ADD COLUMN {col} TEXT")
    conn.commit()
    return conn


def add_ids(conn: sqlite3.Connection, items: Iterable[tuple[str, str]]) -> int:
    """(seller_id, name) を追加し、新規に追加できた件数を返す。"""
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO sellers(seller_id, api_name, discovered_at) VALUES (?,?,?)",
        [(sid, name, _now()) for sid, name in items],
    )
    conn.commit()
    return conn.total_changes - before


def add_seller_categories(conn: sqlite3.Connection, pairs: Iterable[tuple[str, str]]) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO seller_categories(seller_id, category) VALUES (?,?)",
        [(sid, cat) for sid, cat in pairs if cat],
    )
    conn.commit()


def unit_state(conn: sqlite3.Connection, unit: str, max_age_days: float | None = None) -> str | None:
    """検索ユニットの進捗。max_age_days より古い記録は「未実施」として扱う(新店舗を見つけ直すため)。"""
    row = conn.execute("SELECT state, done_at FROM crawl_units WHERE unit=?", (unit,)).fetchone()
    if not row:
        return None
    if max_age_days and row[1] < _cutoff(max_age_days):
        return None
    return row[0]


def set_unit(conn: sqlite3.Connection, unit: str, state: str, total: int | None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO crawl_units(unit, state, total, done_at) VALUES (?,?,?,?)",
        (unit, state, total, _now()),
    )
    conn.commit()


def get_targets(conn: sqlite3.Connection, root_id: int, max_age_days: float) -> list[tuple[int, int, str]] | None:
    """キャッシュ済みの (カテゴリID, 階層, 名前)。無い・古い(max_age_days日より前)ときは None。"""
    rows = conn.execute(
        "SELECT category_id, depth, name, fetched_at FROM category_targets WHERE root_id=? ORDER BY rowid", (root_id,)
    ).fetchall()
    if not rows or min(r[3] for r in rows) < _cutoff(max_age_days):
        return None
    return [(r[0], r[1], r[2]) for r in rows]


def save_targets(conn: sqlite3.Connection, root_id: int, targets: Iterable[tuple[int, int, str]]) -> None:
    conn.execute("DELETE FROM category_targets WHERE root_id=?", (root_id,))
    now = _now()
    conn.executemany(
        "INSERT OR REPLACE INTO category_targets(root_id, category_id, depth, name, fetched_at) VALUES (?,?,?,?,?)",
        [(root_id, cid, depth, name, now) for cid, depth, name in targets],
    )
    conn.commit()


def add_queries(conn: sqlite3.Connection, site: str, queries: Iterable[str], seed: bool = False) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO search_queries(site, query, seed) VALUES (?,?,?)", [(site, q, int(seed)) for q in queries]
    )
    conn.commit()


def bump_queries(conn: sqlite3.Connection, site: str, counts: dict[str, int]) -> None:
    """検索語の出現数(freq)を足す。まだ無い検索語は、新しく追加する。"""
    conn.executemany("INSERT OR IGNORE INTO search_queries(site, query) VALUES (?,?)", [(site, q) for q in counts])
    conn.executemany(
        "UPDATE search_queries SET freq = freq + ? WHERE site=? AND query=?", [(n, site, q) for q, n in counts.items()]
    )
    conn.commit()


def next_query(conn: sqlite3.Connection, site: str, recrawl_days: float | None = None) -> tuple[str, int | None, int] | None:
    """次に検索する (検索語, 総件数, 済んだページ数)。途中のものを先に。終わってから recrawl_days が経ったものはやり直す。"""
    cutoff = _cutoff(recrawl_days) if recrawl_days else None
    row = conn.execute(
        "SELECT query, total, pages_done, done_at FROM search_queries WHERE site=? "
        "AND (done_at IS NULL OR (? IS NOT NULL AND done_at < ?)) "
        "ORDER BY (pages_done > 0 AND done_at IS NULL) DESC, seed DESC, freq DESC, query LIMIT 1",
        (site, cutoff, cutoff),
    ).fetchone()
    if not row:
        return None
    query, total, pages_done, done_at = row
    if done_at is not None:  # やり直し
        conn.execute("UPDATE search_queries SET pages_done=0, total=NULL, done_at=NULL WHERE site=? AND query=?", (site, query))
        conn.commit()
        return query, None, 0
    return query, total, pages_done


def save_query(conn: sqlite3.Connection, site: str, query: str, total: int, pages_done: int, done: bool) -> None:
    conn.execute(
        "UPDATE search_queries SET total=?, pages_done=?, done_at=? WHERE site=? AND query=?",
        (total, pages_done, _now() if done else None, site, query),
    )
    conn.commit()


def query_progress(conn: sqlite3.Connection, site: str) -> tuple[int, int]:
    """(検索語の数, 完了した数)"""
    return conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(done_at IS NOT NULL), 0) FROM search_queries WHERE site=?", (site,)
    ).fetchone()


def _shard_sql(shard: tuple[int, int] | None) -> str:
    """並列に動かすとき、店舗を「番号/全体の数」で分担する条件(行番号の余り。店舗が増えても、既存の店舗の担当は変わらない)。"""
    return f" AND (rowid % {int(shard[1])}) = {int(shard[0])}" if shard else ""


def pending_ids(conn: sqlite3.Connection, *, retry_errors: bool = False, limit: int | None = None,
                shard: tuple[int, int] | None = None, reparse_below: int | None = None) -> list[str]:
    extra = ""
    if reparse_below:
        # パーサーを改良したあと: 古い版(pv が reparse_below 未満)で読み取った店舗のうち、会社名か住所が空のものを取り直す
        extra = (f" OR (status = 'ok' AND COALESCE(json_extract(raw_json, '$.pv'), 0) < {int(reparse_below)}"
                 " AND (COALESCE(json_extract(raw_json, '$.businessKind'), '') = ''"
                 " OR COALESCE(json_extract(raw_json, '$.companyAddress'), '') = ''))")
    where = "(status IS NULL" + (" OR status = 'error'" if retry_errors else "") + extra + ")" + _shard_sql(shard)
    sql = f"SELECT seller_id FROM sellers WHERE {where} ORDER BY discovered_at, seller_id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [r[0] for r in conn.execute(sql)]


def backfill_ids(conn: sqlite3.Connection, key: str, *, limit: int | None = None) -> list[str]:
    """取得済み(ok)で、項目 key をまだ持たない店舗(項目を後から増やしたときの取り直し対象)。取得が古い順。"""
    sql = "SELECT seller_id FROM sellers WHERE status='ok' AND json_type(raw_json, ?) IS NULL ORDER BY fetched_at, seller_id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [r[0] for r in conn.execute(sql, (f"$.{key}",))]


def mark_backfilled(conn: sqlite3.Connection, seller_id: str, key: str) -> None:
    """取り直しに失敗した店舗にも空の項目を入れて、毎回くり返さないようにする(更新チェックで再取得される)。"""
    conn.execute("UPDATE sellers SET raw_json = json_insert(raw_json, ?, '') WHERE seller_id=? AND raw_json IS NOT NULL",
                 (f"$.{key}", seller_id))
    conn.commit()


def save_result(conn: sqlite3.Connection, seller_id: str, status: str, seller: dict | None, error: str) -> None:
    conn.execute(
        "UPDATE sellers SET fetched_at=?, status=?, error=?, raw_json=? WHERE seller_id=?",
        (_now(), status, error or None, json.dumps(seller, ensure_ascii=False) if seller else None, seller_id),
    )
    conn.commit()


def refresh_ids(conn: sqlite3.Connection, older_than_days: float, *, limit: int | None = None,
                shard: tuple[int, int] | None = None) -> list[str]:
    """更新チェックの対象。取得が古い順。営業中(ok)は older_than_days 日、閉店・不明は4倍の間隔で再確認する。"""
    sql = (
        "SELECT seller_id FROM sellers WHERE "
        "((status='ok' AND fetched_at < ?) OR (status IN ('closed','not_found') AND fetched_at < ?))" + _shard_sql(shard) +
        " ORDER BY fetched_at, seller_id"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [r[0] for r in conn.execute(sql, (_cutoff(older_than_days), _cutoff(older_than_days * 4)))]


def save_refresh(conn: sqlite3.Connection, seller_id: str, status: str, seller: dict | None, error: str) -> str:
    """更新チェックの結果を保存し、変更を履歴に残す。ログ用の短い結果文字列を返す。"""
    old_status, old_raw = conn.execute(
        "SELECT status, raw_json FROM sellers WHERE seller_id=?", (seller_id,)
    ).fetchone()
    now = _now()
    changes: list[tuple[str, str, str]] = []
    if status == "ok":
        if old_raw:
            changes = diff_sellers(json.loads(old_raw), seller)
        if old_status in ("closed", "not_found"):
            changes.append(("状態", old_status, "ok"))
        conn.execute(
            "UPDATE sellers SET status='ok', raw_json=?, fetched_at=?, error=NULL, closed_at=NULL, "
            "last_changed_at=CASE WHEN ? THEN ? ELSE last_changed_at END WHERE seller_id=?",
            (json.dumps(seller, ensure_ascii=False), now, bool(changes), now, seller_id),
        )
        label = f"ok(変更 {len(changes)} 項目)" if changes else "ok(変更なし)"
    elif status == "not_found":
        if old_status == "ok":  # 取得できていた店舗が消えた = 閉店。最後の内容は残す
            changes.append(("状態", "ok", "closed"))
            conn.execute(
                "UPDATE sellers SET status='closed', closed_at=?, fetched_at=?, last_changed_at=? WHERE seller_id=?",
                (now, now, now, seller_id),
            )
            label = "closed(閉店・削除を検出)"
        else:
            conn.execute("UPDATE sellers SET fetched_at=? WHERE seller_id=?", (now, seller_id))
            label = old_status or "not_found"
    else:  # error: 前回のデータと取得時刻はそのまま(次回また対象になる)
        conn.execute("UPDATE sellers SET error=? WHERE seller_id=?", (error, seller_id))
        label = "error"
    conn.executemany(
        "INSERT INTO seller_changes(seller_id, changed_at, field, old_value, new_value) VALUES (?,?,?,?,?)",
        [(seller_id, now, f, o, n) for f, o, n in changes],
    )
    conn.commit()
    return label


def iter_changes(conn: sqlite3.Connection, since_days: float) -> Iterator[dict]:
    for at, sid, field, old, new in conn.execute(
        "SELECT changed_at, seller_id, field, old_value, new_value FROM seller_changes "
        "WHERE changed_at >= ? ORDER BY changed_at DESC, id DESC", (_cutoff(since_days),)
    ):
        yield {"変更日時": at, "URL": f"https://store.shopping.yahoo.co.jp/{sid}/info.html",
               "項目": field, "変更前": old, "変更後": new}


CHANGE_HEADERS = ["変更日時", "URL", "項目", "変更前", "変更後"]


def export_changes(conn: sqlite3.Connection, path: str, since_days: float) -> int:
    n = 0
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CHANGE_HEADERS)
        w.writeheader()
        for row in iter_changes(conn, since_days):
            w.writerow(row)
            n += 1
    return n


def recent_activity(conn: sqlite3.Connection, days: float) -> dict[str, int]:
    """直近days日の動き: 新規発見した店舗数・変更を検出した店舗数・閉店を検出した店舗数。"""
    c = _cutoff(days)
    one = lambda sql: conn.execute(sql, (c,)).fetchone()[0]  # noqa: E731
    return {
        "新規発見": one("SELECT COUNT(*) FROM sellers WHERE discovered_at >= ?"),
        "変更あり": one("SELECT COUNT(DISTINCT seller_id) FROM seller_changes WHERE changed_at >= ? AND field != '状態'"),
        "閉店検出": one("SELECT COUNT(*) FROM sellers WHERE closed_at >= ?"),
    }


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {"total": 0, "pending": 0, "ok": 0, "closed": 0, "not_found": 0, "error": 0}
    for status, n in conn.execute("SELECT status, COUNT(*) FROM sellers GROUP BY status"):
        out["pending" if status is None else status] = n
        out["total"] += n
    return out


def _statuses(include_closed: bool) -> str:
    return "('ok','closed')" if include_closed else "('ok')"


FULL_EXTRA = ["status", "discovered_at", "fetched_at", "last_changed_at"]


def iter_rows(conn: sqlite3.Connection, include_closed: bool = False) -> Iterator[dict]:
    for sid, raw, status, disc, fetched, changed in conn.execute(
        "SELECT seller_id, raw_json, status, discovered_at, fetched_at, last_changed_at FROM sellers "
        f"WHERE status IN {_statuses(include_closed)} ORDER BY seller_id"
    ):
        row = {"seller_id": sid, "url": f"https://store.shopping.yahoo.co.jp/{sid}/", "status": status,
               "discovered_at": disc, "fetched_at": fetched, "last_changed_at": changed or ""}
        row.update(to_row(json.loads(raw)))
        yield row


def iter_sample_rows(conn: sqlite3.Connection, include_closed: bool = False, row_builder=None,
                     join_categories: bool = False) -> Iterator[dict]:
    """サンプルCSVと同じ列。店舗×カテゴリーごとに1行(カテゴリー不明の店舗は空欄で1行)。
    join_categories=True なら、店舗ごとに1行で、カテゴリーを「 | 」でつなぐ。"""
    cats: dict[str, list[str]] = {}
    for sid, cat in conn.execute("SELECT seller_id, category FROM seller_categories ORDER BY seller_id, category"):
        cats.setdefault(sid, []).append(cat)
    for sid, raw in conn.execute(
        f"SELECT seller_id, raw_json FROM sellers WHERE status IN {_statuses(include_closed)} ORDER BY seller_id"
    ):
        base = (row_builder or to_sample_row)(sid, json.loads(raw))
        if base is None:  # 除外対象(例: 楽天の海外事業者)
            continue
        if join_categories:
            yield {**base, "カテゴリー": " | ".join(cats.get(sid) or [])}
            continue
        for cat in cats.get(sid) or [""]:
            yield {**base, "カテゴリー": cat}


def export_csv(conn: sqlite3.Connection, path: str, fmt: str = "sample", include_closed: bool = False, row_builder=None,
               decorate=None, extra_fields=(), join_categories: bool = False) -> int:
    """decorate: sample形式の行のイテラブルを受け取って列を足した行を返す関数 / extra_fields: 足した列名(末尾に追加)。"""
    if fmt == "sample":
        fields, rows = list(SAMPLE_HEADERS) + list(extra_fields), iter_sample_rows(conn, include_closed, row_builder, join_categories)
        if decorate:
            rows = decorate(rows)
    else:
        fields = ["seller_id", "url"] + FULL_EXTRA + [c for c, _ in EXPORT_FIELDS]
        rows = iter_rows(conn, include_closed)
    n = 0
    # utf-8-sig: Excelで開いても文字化けしない
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow(row)
            n += 1
    return n


def sample_rows(conn: sqlite3.Connection, n: int = 5) -> list[dict]:
    """取得済みの店舗からランダムにn件を返す。"""
    rows = conn.execute(
        "SELECT seller_id, raw_json FROM sellers WHERE status='ok' ORDER BY RANDOM() LIMIT ?", (n,)
    ).fetchall()
    out = []
    for sid, raw in rows:
        row = {"seller_id": sid, "url": f"https://store.shopping.yahoo.co.jp/{sid}/"}
        row.update(to_row(json.loads(raw)))
        out.append(row)
    return out


def merge_from(conn: sqlite3.Connection, other_path: str) -> dict[str, int]:
    """別のDB(並列に動かしたシャードの結果)を、このDBに統合する。

    - sellers: このDBに無い店舗を追加する。あるものは、相手のほうが新しく取得していれば、取得結果を取り込む
    - seller_changes: 更新チェックの変更履歴のうち、まだ無いものを追加
    - seller_categories: 無いものを追加
    - crawl_units: 無い、または相手のほうが新しい進捗だけ取り込む(シャードごとに担当カテゴリーが別なので、衝突しない)
    - category_targets: 無いものを追加(カテゴリー一覧のキャッシュ)
    """
    conn.execute("ATTACH DATABASE ? AS other", (other_path,))
    try:
        before = conn.execute("SELECT COUNT(*) FROM sellers").fetchone()[0]
        other_cols = {r[1] for r in conn.execute("PRAGMA other.table_info(sellers)")}
        cols = [c for c in ("seller_id", "api_name", "discovered_at", "fetched_at", "status", "error", "raw_json", "closed_at", "last_changed_at") if c in other_cols]
        col_list = ", ".join(cols)
        conn.execute(f"INSERT OR IGNORE INTO sellers({col_list}) SELECT {col_list} FROM other.sellers")
        # 取得結果: 相手のほうが新しく取得した店舗は、取得結果を取り込む
        conn.execute(
            "UPDATE sellers SET "
            "status=(SELECT o.status FROM other.sellers o WHERE o.seller_id=sellers.seller_id), "
            "error=(SELECT o.error FROM other.sellers o WHERE o.seller_id=sellers.seller_id), "
            "raw_json=(SELECT o.raw_json FROM other.sellers o WHERE o.seller_id=sellers.seller_id), "
            "closed_at=(SELECT o.closed_at FROM other.sellers o WHERE o.seller_id=sellers.seller_id), "
            "last_changed_at=(SELECT o.last_changed_at FROM other.sellers o WHERE o.seller_id=sellers.seller_id), "
            "fetched_at=(SELECT o.fetched_at FROM other.sellers o WHERE o.seller_id=sellers.seller_id) "
            "WHERE EXISTS (SELECT 1 FROM other.sellers o WHERE o.seller_id=sellers.seller_id AND o.fetched_at IS NOT NULL "
            "AND (sellers.fetched_at IS NULL OR o.fetched_at > sellers.fetched_at))"
        )
        conn.execute(
            "INSERT INTO seller_changes(seller_id, changed_at, field, old_value, new_value) "
            "SELECT o.seller_id, o.changed_at, o.field, o.old_value, o.new_value FROM other.seller_changes o "
            "WHERE NOT EXISTS (SELECT 1 FROM main.seller_changes m WHERE m.seller_id=o.seller_id AND m.changed_at=o.changed_at AND m.field=o.field)"
        )
        conn.execute("INSERT OR IGNORE INTO seller_categories(seller_id, category) SELECT seller_id, category FROM other.seller_categories")
        conn.execute(
            "INSERT OR REPLACE INTO crawl_units(unit, state, total, done_at) "
            "SELECT o.unit, o.state, o.total, o.done_at FROM other.crawl_units o "
            "LEFT JOIN main.crawl_units m ON m.unit=o.unit WHERE m.unit IS NULL OR o.done_at > m.done_at"
        )
        conn.execute(
            "INSERT OR IGNORE INTO category_targets(root_id, category_id, depth, name, fetched_at) "
            "SELECT root_id, category_id, depth, name, fetched_at FROM other.category_targets"
        )
        conn.commit()
        added = conn.execute("SELECT COUNT(*) FROM sellers").fetchone()[0] - before
    finally:
        conn.execute("DETACH DATABASE other")
    return {"added_sellers": added}
