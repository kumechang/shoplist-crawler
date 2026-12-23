import csv

import pytest

from shoplist_crawler import cli, db, rakuten


class Resp:
    def __init__(self, status=200, body=b""):
        self.status_code, self.content = status, body
        self.headers = {}


def info_page(lines, title="アルマード公式ショップ楽天市場店"):
    body = "".join(f"<p>{ln}</p>" for ln in lines)
    html = (f'<html><head><meta http-equiv="Content-Type" content="text/html; charset=euc-jp">'
            f"<title> 【楽天市場】{title} [会社概要] </title></head><body><p>注意書き</p>{body}</body></html>")
    return html.encode("euc_jp")


JP = ["株式会社アルマード", "〒1030022 東京都中央区日本橋室町4-6-2菱華ビルディング7階", "TEL:0343341122  FAX:0343341133",
      "代表者:保科 史朗", "店舗運営責任者:國重 賢二(営業部直販課)", "店舗セキュリティ責任者:國重 賢二",
      "お問い合わせ: info@example.co.jp / privacy@example.co.jp / support@rakuten.co.jp"]


def test_parse_info_extracts_company_fields():
    s = rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))
    assert s["businessKind"] == "株式会社アルマード"
    assert s["companyPost"] == "103-0022"
    assert s["companyAddress"].startswith("東京都中央区日本橋室町")
    assert s["contactTel"] == "0343341122" and s["contactFax"] == "0343341133"
    assert s["companyPerson"] == "保科 史朗" and s["contactPerson"] == "國重 賢二"
    assert s["contactMail"] == "info@example.co.jp"  # 楽天のドメインは除き、privacy@ は後回し
    assert s["name"] == "アルマード公式ショップ楽天市場店"
    assert "excluded" not in s
    row = rakuten.to_sample_row("almado01", s)
    assert row["URL"] == "https://www.rakuten.co.jp/almado01/info.html"
    assert row["郵便番号"] == "〒103-0022" and row["代表者"] == "保科史朗" and "カテゴリー" not in row


def test_parse_info_handles_zip_only_line_and_missing_phone_block():
    lines = ["有限会社テスト", "〒150-0001", "東京都渋谷区神宮前1-1", "TEL:03-1111-2222", "代表者:山田 太郎"]
    s = rakuten.parse_info(rakuten.decode(Resp(body=info_page(lines))))
    assert s["businessKind"] == "有限会社テスト" and s["companyAddress"] == "東京都渋谷区神宮前1-1"
    assert s["contactTel"] == "03-1111-2222"
    assert rakuten.parse_info(rakuten.decode(Resp(body=info_page(["ただの文章"])))) is None


def test_excludes_overseas_and_rakuten_proxy():
    overseas = rakuten.parse_info(rakuten.decode(Resp(body=info_page(
        ["Example Trading Ltd.", "Room 1, 1 Nathan Road, Kowloon, Hong Kong", "TEL:+852-1234-5678", "代表者:Li"]))))
    assert overseas["excluded"] == "overseas" and rakuten.to_sample_row("x", overseas) is None
    proxy = rakuten.parse_info(rakuten.decode(Resp(body=info_page(
        ["楽天グループ株式会社", "〒158-0094 東京都世田谷区玉川1-14-1", "TEL:050-0000-0000"]))))
    assert proxy["excluded"] == "rakuten-proxy"


def test_parse_genre_collects_shops_and_subgenres():
    html = ('<a href="https://item.rakuten.co.jp/almado01/a1/">x</a><a href="https://www.rakuten.co.jp/almado01/">y</a>'
            '<a href="https://www.rakuten.co.jp/category/100944/">c</a><a href="https://www.rakuten.co.jp/gold/x/">g</a>'
            '<a href="https://item.rakuten.co.jp/shop-b/z/">z</a><a href="https://www.rakuten.co.jp/category/567442/">c</a>')
    shops, genres = rakuten.parse_genre(html)
    assert shops == ["almado01", "shop-b"] and genres == ["100944", "567442"]


def fetch_with(monkeypatch, resp):
    monkeypatch.setattr(rakuten, "get_with_retry", lambda s, url, **k: resp)
    return rakuten.fetch_info(None, "s")


def test_fetch_info_statuses(monkeypatch):
    assert fetch_with(monkeypatch, Resp(404)).status == "not_found"
    r = fetch_with(monkeypatch, Resp(403))
    assert r.status == "error" and r.fatal
    assert fetch_with(monkeypatch, Resp(429)).fatal
    r = fetch_with(monkeypatch, Resp(503))
    assert r.status == "error" and not r.fatal
    r = fetch_with(monkeypatch, Resp(200, info_page(["ただの文章"])))
    assert r.status == "error" and r.layout
    assert fetch_with(monkeypatch, Resp(200, info_page(JP))).status == "ok"


def test_fetch_loop_stops_immediately_on_block(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    calls = []

    def fetch(session, sid):
        calls.append(sid)
        return rakuten.FetchResult("error", error="HTTP 403", fatal=True)

    monkeypatch.setattr(rakuten, "fetch_info", fetch)
    db.add_ids(db.connect(dbp), [("a", ""), ("b", ""), ("c", "")])
    assert cli.main(["--db", dbp, "fetch", "--site", "rakuten", "--delay", "0"]) == 3
    assert calls == ["a"]


def test_discover_expands_only_from_seeds_and_resumes(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    calls = []

    def genre_page(session, genre):
        calls.append(genre)
        return {"100939": (["a", "b"], ["900001", "100944"]), "900001": (["c"], ["900002"])}.get(genre, (["z"], []))

    monkeypatch.setattr(rakuten, "genre_page", genre_page)
    done = tmp_path / "rakuten.done"
    assert cli.main(["--db", dbp, "rakuten-discover", "--delay", "0", "--done-file", str(done)]) == 0
    conn = db.connect(dbp)
    assert "900002" not in calls  # 下位ジャンルのページからは、さらに広げない
    assert "900001" in calls and done.exists()
    ids = {r[0] for r in conn.execute("SELECT seller_id FROM sellers")}
    assert {"a", "b", "c", "z"} <= ids
    calls.clear()
    assert cli.main(["--db", dbp, "rakuten-discover", "--delay", "0", "--recrawl-days", "0"]) == 0
    assert calls == []  # 終わったジャンルは、やり直さない


def test_discover_stops_on_block(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)

    def genre_page(session, genre):
        raise rakuten.DiscoverError("HTTP 403", 403)

    monkeypatch.setattr(rakuten, "genre_page", genre_page)
    assert cli.main(["--db", dbp, "rakuten-discover", "--delay", "0"]) == 3


def test_export_skips_excluded(tmp_path, monkeypatch):
    dbp, out = str(tmp_path / "t.db"), str(tmp_path / "o.csv")
    conn = db.connect(dbp)
    db.add_ids(conn, [("jp", ""), ("hk", "")])
    ok = rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))
    hk = rakuten.parse_info(rakuten.decode(Resp(body=info_page(["Ltd.", "1 Nathan Road, Hong Kong", "TEL:+852-1"]))))
    db.save_result(conn, "jp", "ok", ok, "")
    db.save_result(conn, "hk", "ok", hk, "")
    assert cli.main(["--db", dbp, "export", "--site", "rakuten", "--out", out]) == 0
    rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
    assert [r["URL"] for r in rows] == ["https://www.rakuten.co.jp/jp/info.html"]


def test_discover_genre_index_seeds_and_reexpand(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(rakuten, "genre_index", lambda session: ["700001", "700002", "100939"])
    pages = {"700001": (["a"], ["800001", "800002"])}
    calls = []

    def genre_page(session, genre):
        calls.append(genre)
        return pages.get(genre, ([], []))

    monkeypatch.setattr(rakuten, "genre_page", genre_page)
    args = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--max-genres", "12"]
    assert cli.main(args) == 0
    assert {"700001", "700002", "800001", "800002"} <= set(calls) and calls.count("100939") == 1
    calls.clear()
    assert cli.main(args) == 0 and calls == []  # 終わったものはやり直さない
    assert cli.main(args + ["--reexpand"]) == 0  # 入口だけ見直す(下位ジャンルは終わったまま)
    assert "800001" not in calls and "700001" in calls


def test_discover_stops_when_new_shops_per_genre_drops(tmp_path, monkeypatch):
    dbp, done = str(tmp_path / "t.db"), tmp_path / "rakuten.done"
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(rakuten, "genre_index", lambda session: [str(900000 + i) for i in range(30)])
    calls = []

    def genre_page(session, genre):
        calls.append(genre)
        i = int(genre) - 900000
        return ([f"s{i}-{k}" for k in range(5 if i < 6 else 0)], [])  # 最初の6ジャンルだけ新規店舗が多く、あとは0件

    monkeypatch.setattr(rakuten, "genre_page", genre_page)
    args = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--stop-window", "10", "--done-file", str(done)]
    assert cli.main(args) == 0
    conn = db.connect(dbp)
    assert db.get_meta(conn, "rakuten_discover_stopped") and done.exists()
    assert len(calls) < 38  # 全ジャンル(入口8+30)を見る前に止まる
    n = len(calls)
    done.unlink()
    assert cli.main(args) == 0 and len(calls) == n and done.exists()  # 止めた直後は、ジャンルのページを取りに行かない
    # 基準を0にすれば止めずに続きから見る
    assert cli.main(args + ["--min-new", "0"]) == 0 and len(calls) > n
