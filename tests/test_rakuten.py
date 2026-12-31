import csv
import json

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

    monkeypatch.setattr(rakuten, "genre_page_full", lambda session, genre: (*genre_page(session, genre), ""))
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

    monkeypatch.setattr(rakuten, "genre_page_full", lambda session, genre: (*genre_page(session, genre), ""))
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
    monkeypatch.setattr(rakuten, "genre_index_full", lambda session: (["700001", "700002", "100939"], {}))
    pages = {"700001": (["a"], ["800001", "800002"])}
    calls = []

    def genre_page(session, genre):
        calls.append(genre)
        return pages.get(genre, ([], []))

    monkeypatch.setattr(rakuten, "genre_page_full", lambda session, genre: (*genre_page(session, genre), ""))
    args = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--max-genres", "12"]
    assert cli.main(args) == 0
    assert {"700001", "700002", "800001", "800002"} <= set(calls) and calls.count("100939") == 1
    calls.clear()
    assert cli.main(args) == 0 and calls == []  # 終わったものはやり直さない
    assert cli.main(args + ["--reexpand"]) == 0  # 入口だけ見直す(下位ジャンルは終わったまま)
    assert "800001" not in calls and "700001" in calls


def fake_genres(monkeypatch, calls, subs=40, rich=6):
    """入口 700000 に下位ジャンル subs 個。最初の rich 個だけ新規店舗が5件、あとは0件。"""
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(rakuten, "genre_index_full", lambda session: (["700000"], {}))

    def genre_page(session, genre):
        calls.append(genre)
        if genre == "700000":
            return (["root"], [str(900000 + i) for i in range(subs)])
        if not genre.startswith("9"):
            return ([], [])
        i = int(genre) - 900000
        return ([f"s{i}-{k}" for k in range(5 if i < rich else 0)], [])

    monkeypatch.setattr(rakuten, "genre_page_full", lambda session, genre: (*genre_page(session, genre), ""))


def subs_seen(calls):
    return [g for g in calls if g.startswith("9")]


def test_discover_stops_when_new_shops_per_genre_drops(tmp_path, monkeypatch):
    dbp, done, calls = str(tmp_path / "t.db"), tmp_path / "rakuten.done", []
    fake_genres(monkeypatch, calls)
    args = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--stop-window", "10", "--done-file", str(done)]
    assert cli.main(args) == 0
    conn = db.connect(dbp)
    assert db.get_meta(conn, "rakuten_discover_stopped").endswith("|10|2") and done.exists()
    n = len(subs_seen(calls))
    assert 10 <= n < 40  # 全部を見る前に止まる(入口ジャンルは数えない)
    calls.clear()
    done.unlink()
    assert cli.main(args) == 0 and calls == [] and done.exists()  # 止めた直後は、ジャンルのページを取りに行かない
    # 判定のジャンル数を広げると、続きから確認を再開する
    wide = args[:]
    wide[wide.index("10")] = "20"
    assert cli.main(wide) == 0
    assert len(subs_seen(calls)) == 20 and not set(subs_seen(calls)) & {str(900000 + i) for i in range(n)}


def test_discover_stop_window_carries_over_runs(tmp_path, monkeypatch):
    dbp, calls = str(tmp_path / "t.db"), []
    fake_genres(monkeypatch, calls, rich=0)
    conn = db.connect(dbp)
    db.set_meta(conn, "rakuten_recent_new", ",".join(["0"] * 9))  # 前の実行の分
    assert cli.main(["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--stop-window", "10"]) == 0
    assert len(subs_seen(calls)) == 1


def test_discover_old_stop_record_resumes_and_raised_cap_reexpands(tmp_path, monkeypatch):
    dbp, calls = str(tmp_path / "t.db"), []
    fake_genres(monkeypatch, calls, subs=4000, rich=0)
    base = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--min-new", "0", "--max-minutes", "0"]
    args = base + ["--max-genres", "3000"]
    conn = db.connect(dbp)
    db.add_queries(conn, rakuten.SITE, ["700000"], seed=True)
    db.save_query(conn, rakuten.SITE, "700000", 1, 1, True)
    db.add_queries(conn, rakuten.SITE, [str(800000 + i) for i in range(2999)])  # 前の上限(3000)に達している
    conn.execute("UPDATE search_queries SET done_at=?, pages_done=1 WHERE query LIKE '8%'", (db.now_iso(),))
    conn.commit()
    db.set_meta(conn, "rakuten_discover_stopped", db.now_iso())  # 以前の形式(日時だけ=50)
    assert cli.main(["--db", dbp, "rakuten-discover", "--delay", "0"]) == 0  # 200に広がったので再開(上限は200=3000以下なので見直さない)
    assert "700000" not in calls and db.get_meta(conn, "rakuten_discover_stopped") is None
    calls.clear()
    assert cli.main(base + ["--max-genres", "20000"]) == 0
    assert "700000" in calls and len(subs_seen(calls)) == 4000  # 入口を見直して、入りきらなかった分を足す
    calls.clear()
    assert cli.main(base + ["--max-genres", "20000"]) == 0 and calls == []  # 見直しは1回だけ


FORM = '<a href="https://ask.step.rakuten.co.jp/inquiry-form/?page=simple-inquiry-top&amp;act=login&amp;ms=500&amp;shop_id=383198">問い合わせ</a>'


def test_inquiry_form_url():
    body = info_page(JP).decode("euc_jp").replace("</body>", FORM + "</body>").encode("euc_jp")
    s = rakuten.parse_info(rakuten.decode(Resp(body=body)))
    assert s["inquiryUrl"] == "https://ask.step.rakuten.co.jp/inquiry-form/?ms=500&shop_id=383198"
    assert rakuten.to_sample_row("x", s)["お問い合わせフォームURL"] == s["inquiryUrl"]
    assert rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))["inquiryUrl"] == ""


def test_backfill_after_new_shops(tmp_path, monkeypatch, capsys):
    dbp, out = str(tmp_path / "t.db"), str(tmp_path / "o.csv")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    conn = db.connect(dbp)
    db.add_ids(conn, [("old", ""), ("broken", ""), ("new", "")])
    for sid in ("old", "broken"):  # 項目を足す前に取得した店舗
        db.save_result(conn, sid, "ok", {"businessKind": "A", "companyAddress": "東京都千代田区1"}, "")
    calls = []

    def fetch(session, sid):
        calls.append(sid)
        if sid == "broken":
            return rakuten.FetchResult("error", error="HTTP 500")
        return rakuten.FetchResult("ok", seller={"businessKind": "A", "companyAddress": "東京都千代田区1", "inquiryUrl": "u-" + sid})

    monkeypatch.setattr(rakuten, "fetch_info", fetch)
    args = ["--db", dbp, "pending-count", "--backfill", "inquiryUrl"]
    assert cli.main(args) == 0 and capsys.readouterr().out.strip() == "3"
    assert cli.main(["--db", dbp, "fetch", "--site", "rakuten", "--delay", "0", "--backfill", "inquiryUrl"]) == 0
    assert calls[0] == "new" and set(calls) == {"new", "old", "broken"}
    capsys.readouterr()
    assert cli.main(args) == 0 and capsys.readouterr().out.strip() == "0"  # 失敗した店舗もくり返さない
    assert cli.main(["--db", dbp, "export", "--site", "rakuten", "--out", out]) == 0
    rows = {r["URL"].split("/")[-2]: r for r in csv.DictReader(open(out, encoding="utf-8-sig"))}
    assert rows["old"]["お問い合わせフォームURL"] == "u-old" and rows["broken"]["お問い合わせフォームURL"] == ""
    assert rows["broken"]["会社名（商号）"] == "A"  # 失敗しても前の内容は残る


def test_discover_lower_threshold_resumes(tmp_path, monkeypatch):
    dbp, calls = str(tmp_path / "t.db"), []
    fake_genres(monkeypatch, calls, rich=0)
    conn = db.connect(dbp)
    args = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--stop-window", "10"]
    db.set_meta(conn, "rakuten_discover_stopped", db.now_iso() + "|10")  # 以前の形式(基準は3件)
    assert cli.main(args + ["--min-new", "3"]) == 0 and calls == []
    assert cli.main(args + ["--min-new", "2"]) == 0 and len(subs_seen(calls)) == 10  # 基準を下げると再開
    assert db.get_meta(conn, "rakuten_discover_stopped").endswith("|10|2")
    calls.clear()
    assert cli.main(args + ["--min-new", "2"]) == 0 and calls == []


def test_contact_stats_counts_only(tmp_path, capsys):
    dbp = str(tmp_path / "t.db")
    conn = db.connect(dbp)
    rows = {"a": {"contactMail": "x@example.jp", "inquiryUrl": "u"}, "b": {"inquiryUrl": "u"}, "c": {"inquiryUrl": ""},
            "d": {"contactMail": "y@example.jp"}, "e": {"excluded": "overseas", "inquiryUrl": "u"}}
    db.add_ids(conn, [(k, "") for k in rows])
    for k, v in rows.items():
        db.save_result(conn, k, "ok", v, "")
    assert cli.main(["--db", dbp, "contact-stats"]) == 0
    out = capsys.readouterr().out
    assert "CSVの対象 4 店舗 / メールあり 2 件 (50.0%)" in out
    assert "フォームあり 2 件 (66.7%)" in out and "どちらもなし 1 件" in out and "example" not in out


INDEX_HTML = """
<div class="gtc-genreUnit"><a href="https://www.rakuten.co.jp/category/100371/" class="gtc-genreUnit__link">
<div class="gtc-genreUnit__thumbnail"><img alt="レディースファッション"></div>
<div class="gtc-genreUnit__title">レディースファッション</div></a>
<ul><li><a href="https://www.rakuten.co.jp/category/555086/" class="gtc-genreUnit__itemLink">トップス</a></li>
<li><a href="https://www.rakuten.co.jp/category/101801/" class="gtc-genreUnit__itemLink">その他</a></li></ul></div>
<div class="gtc-genreUnit"><a href="https://www.rakuten.co.jp/category/551177/" class="gtc-genreUnit__link">
<div class="gtc-genreUnit__title">メンズ&amp;ファッション</div></a>
<ul><li><a href="https://www.rakuten.co.jp/category/110765/" class="gtc-genreUnit__itemLink">トップス</a></li></ul></div>
"""


def test_parse_genre_tree_and_page_title():
    assert rakuten.parse_genre_tree(INDEX_HTML) == {
        "100371": "レディースファッション", "555086": "レディースファッション/トップス", "101801": "レディースファッション/その他",
        "551177": "メンズ&ファッション", "110765": "メンズ&ファッション/トップス",
    }
    assert rakuten.parse_page_title("<title>【楽天市場】スキンケア（美容・コスメ・香水）の通販</title>") == "スキンケア（美容・コスメ・香水）"
    assert rakuten.parse_page_title("<title>ほかのページ</title>") == ""


def test_discover_labels_shops_with_genre_and_relabel_ignores_stop_rule(tmp_path, monkeypatch):
    dbp = str(tmp_path / "r.db")
    pages = {"100371": (["shopa", "shopb"], ["900001"]), "555086": (["shopa"], []), "900001": (["shopc"], [])}
    monkeypatch.setattr(rakuten, "genre_index_full", lambda session: (["100371", "555086"], {"100371": "レディース", "555086": "レディース/トップス"}))
    monkeypatch.setattr(rakuten, "genre_page_full", lambda session, genre: (*pages.get(genre, ([], [])), ""))
    args = ["--db", dbp, "rakuten-discover", "--delay", "0", "--genre-index", "--min-new", "0"]
    assert cli.main(args) == 0
    conn = db.connect(dbp)
    cats = {}
    for sid, cat in conn.execute("SELECT seller_id, category FROM seller_categories"):
        cats.setdefault(sid, set()).add(cat)
    assert cats == {"shopa": {"レディース", "レディース/トップス"}, "shopb": {"レディース"}, "shopc": {"レディース"}}
    assert db.get_genre_label(conn, "900001") == "レディース"  # 一覧に無い下位ジャンルは、親と同じ名前
    # 付け直し: 前に「止めた」記録があっても、すべてのジャンルをもう一度見て、終われば done になる
    db.set_meta(conn, "rakuten_discover_stopped", f"{db.now_iso()}|200|2")
    conn.execute("DELETE FROM seller_categories")
    conn.commit()
    assert cli.main(args + ["--relabel"]) == 0
    assert db.get_meta(conn, "rakuten_relabel") == "done"
    assert conn.execute("SELECT COUNT(*) FROM seller_categories").fetchone()[0] == 4


def test_export_join_categories_keeps_one_row_per_shop(tmp_path):
    conn = db.connect(str(tmp_path / "e.db"))
    sid = "shopa"
    raw = {"businessKind": "株式会社テスト", "companyAddress": "東京都千代田区1-1", "companyPost": "100-0001", "name": "テスト店"}
    conn.execute("INSERT INTO sellers(seller_id, discovered_at, status, raw_json) VALUES (?,?,?,?)", (sid, db.now_iso(), "ok", json.dumps(raw)))
    db.add_seller_categories(conn, [(sid, "A/B"), (sid, "C")])
    conn.commit()
    plain = list(db.iter_sample_rows(conn, False, rakuten.to_sample_row))
    joined = list(db.iter_sample_rows(conn, False, rakuten.to_sample_row, join_categories=True))
    assert len(plain) == 2 and len(joined) == 1 and joined[0]["カテゴリー"] == "A/B | C"
