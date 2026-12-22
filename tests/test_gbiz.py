import csv

import pytest

from shoplist_crawler import cli, db, gbiz, rakuten
from tests.test_rakuten import JP, Resp, info_page


class FakeResp:
    def __init__(self, status=200, data=None):
        self.status_code, self._d = status, data
        self.headers = {}

    def json(self):
        return self._d


def fake_api(monkeypatch, listing, detail=None, status=200):
    calls = []

    def get(session, url, params=None, **k):
        calls.append(url)
        if status != 200:
            return FakeResp(status)
        if url == gbiz.BASE:
            return FakeResp(200, {"hojin-infos": listing})
        return FakeResp(200, {"hojin-infos": [detail or {}]})

    monkeypatch.setattr(gbiz, "get_with_retry", get)
    return calls


ITEM = {"corporate_number": "1010001000000", "name": "株式会社アルマード", "location": "東京都中央区日本橋室町4-6-2"}


def test_pick_requires_unique_name_and_prefecture():
    other = {**ITEM, "corporate_number": "2", "location": "大阪府大阪市北区1-1"}
    assert gbiz.pick([ITEM, other], "(株)アルマード", "東京都中央区日本橋") is ITEM  # 表記ゆれ・別の都道府県は区別
    assert gbiz.pick([ITEM, {**ITEM, "corporate_number": "3"}], "株式会社アルマード", "東京都中央区") is None  # 同名同県が2件は曖昧
    assert gbiz.pick([ITEM], "株式会社アルマード", "大阪府大阪市") is None
    assert gbiz.pick([ITEM], "株式会社アルマード", "") is None


def test_lookup_reads_detail(monkeypatch):
    calls = fake_api(monkeypatch, [ITEM], {"employee_number": 120, "company_url": "https://example.co.jp", "business_items": ["化粧品", "通信販売"]})
    r = gbiz.lookup(None, "株式会社アルマード", "東京都中央区日本橋")
    assert r == {"status": "ok", "corporate_number": "1010001000000", "employee_number": "120", "company_url": "https://example.co.jp", "industry": "化粧品・通信販売"}
    assert calls == [gbiz.BASE, f"{gbiz.BASE}/1010001000000"]
    fake_api(monkeypatch, [])
    assert gbiz.lookup(None, "株式会社アルマード", "東京都中央区日本橋") == {"status": "none"}


def test_auth_error_raises(monkeypatch):
    fake_api(monkeypatch, [], status=401)
    with pytest.raises(gbiz.GbizError) as e:
        gbiz.lookup(None, "株式会社アルマード", "東京都中央区")
    assert e.value.status == 401


def test_enrich_command_and_export(tmp_path, monkeypatch):
    dbp, out = str(tmp_path / "t.db"), str(tmp_path / "o.csv")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    conn = db.connect(dbp)
    db.add_ids(conn, [("jp", ""), ("jp2", "")])
    seller = rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))
    for sid in ("jp", "jp2"):  # 同じ会社の2店舗 → 1回しか引かない
        db.save_result(conn, sid, "ok", seller, "")
    monkeypatch.delenv(gbiz.TOKEN_ENV, raising=False)
    assert cli.main(["--db", dbp, "gbiz-enrich", "--site", "rakuten"]) == 2  # トークン未設定
    monkeypatch.setenv(gbiz.TOKEN_ENV, "dummy")
    calls = fake_api(monkeypatch, [ITEM], {"employee_number": 120, "company_url": "https://example.co.jp"})
    assert cli.main(["--db", dbp, "gbiz-enrich", "--site", "rakuten", "--delay", "0"]) == 0
    assert len(calls) == 2
    assert cli.main(["--db", dbp, "gbiz-enrich", "--site", "rakuten", "--delay", "0"]) == 0
    assert len(calls) == 2  # 照会済みは引き直さない
    assert cli.main(["--db", dbp, "export", "--site", "rakuten", "--gbiz", "--out", out]) == 0
    rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
    assert len(rows) == 2 and {r["法人番号"] for r in rows} == {"1010001000000"} and rows[0]["従業員数"] == "120"


def test_enrich_stops_on_auth_error(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    conn = db.connect(dbp)
    db.add_ids(conn, [("jp", "")])
    db.save_result(conn, "jp", "ok", rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP)))), "")
    monkeypatch.setenv(gbiz.TOKEN_ENV, "dummy")
    fake_api(monkeypatch, [], status=403)
    assert cli.main(["--db", dbp, "gbiz-enrich", "--site", "rakuten", "--delay", "0"]) == 3
    assert conn.execute("SELECT COUNT(*) FROM gbiz_cache").fetchone()[0] == 0  # 失敗は保存しない(次回やり直す)


def test_enrich_from_other_dbs_and_company_csv(tmp_path, monkeypatch):
    gdb, out = str(tmp_path / "gbiz.db"), str(tmp_path / "c.csv")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    seller = rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))
    paths = []
    for name in ("a.db", "b.db"):  # 別のモールのDB(同じ会社が両方にいる)。aupay も businessKind/companyAddress を使う
        p = str(tmp_path / name)
        c = db.connect(p)
        db.add_ids(c, [("x", "")])
        db.save_result(c, "x", "ok", seller, "")
        paths.append(p)
    monkeypatch.setenv(gbiz.TOKEN_ENV, "dummy")
    calls = fake_api(monkeypatch, [ITEM], {"employee_number": 7})
    args = ["--db", gdb, "gbiz-enrich", "--delay", "0", "--from", paths[0] + ":rakuten", "--from", paths[1] + ":aupay",
            "--from", str(tmp_path / "none.db") + ":yahoo"]  # DBが無いものは飛ばす
    assert cli.main(args) == 0 and len(calls) == 2  # 会社は1社だけ引く(検索+詳細)
    assert cli.main(["--db", gdb, "gbiz-export", "--out", out]) == 0
    rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
    assert len(rows) == 1 and rows[0]["載っているモール"] == "aupay・rakuten" and rows[0]["従業員数"] == "7"
    assert rows[0]["法人番号"] == "1010001000000"


BULK_HEAD = ["法人番号", "商号または名称", "登記記録の閉鎖等年月日", "都道府県", "市区町村（郡）", "番地以下", "代表者名称", "資本金", "従業員数", "WebサイトURL", "事業種目", "設立年月日"]


def write_bulk(path, rows):
    import zipfile, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(BULK_HEAD)
    w.writerows(rows)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Kihonjoho_UTF-8.csv", "\ufeff" + buf.getvalue())


def test_bulk_match_unique_closed_and_ambiguous(tmp_path, monkeypatch):
    gdb, zp = str(tmp_path / "g.db"), str(tmp_path / "k.zip")
    seller = rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))  # 株式会社アルマード 東京都中央区
    other = rakuten.parse_info(rakuten.decode(Resp(body=info_page(
        ["有限会社テスト", "〒150-0001 東京都渋谷区神宮前1-1", "TEL:03-1111-2222"]))))
    p = str(tmp_path / "s.db")
    c = db.connect(p)
    db.add_ids(c, [("a", ""), ("b", "")])
    db.save_result(c, "a", "ok", seller, "")
    db.save_result(c, "b", "ok", other, "")
    write_bulk(zp, [
        ["1010001000000", "株式会社アルマード", "", "東京都", "中央区", "日本橋室町4-6-2", "保科 史朗", "10000000", "120", "https://example.co.jp", "化粧品", "1990-01-01"],
        ["9999999999999", "株式会社アルマード", "2020-01-01", "東京都", "中央区", "日本橋1-1", "", "", "", "", "", ""],  # 閉鎖済みは除く
        ["2020001000000", "有限会社テスト", "", "東京都", "渋谷区", "神宮前1-1", "", "", "", "", "", ""],
        ["2020001000001", "有限会社テスト", "", "東京都", "新宿区", "西新宿1-1", "", "", "", "", "", ""],  # 同名が別の区にもある → 区で絞る
    ])
    assert cli.main(["--db", gdb, "gbiz-match", "--bulk", zp, "--from", p + ":rakuten"]) == 0
    conn = db.connect(gdb)
    got = {r[0]: r[1:] for r in conn.execute("SELECT name, corporate_number, employee_number, company_url, representative FROM gbiz_cache WHERE status='ok'")}
    assert got["株式会社アルマード"] == ("1010001000000", "120", "https://example.co.jp", "保科 史朗")
    assert got["有限会社テスト"][0] == "2020001000000"  # 渋谷区の1社に決まる
    # 市区町村でも決められない場合は採用しない
    write_bulk(zp, [["1", "株式会社アルマード", "", "東京都", "港区", "", "", "", "", "", "", ""], ["2", "株式会社アルマード", "", "東京都", "千代田区", "", "", "", "", "", "", ""]])
    assert cli.main(["--db", gdb, "gbiz-match", "--bulk", zp, "--from", p + ":rakuten"]) == 0
    assert conn.execute("SELECT status FROM gbiz_cache WHERE name='株式会社アルマード'").fetchone()[0] == "none"


def test_collect_extra_per_kind():
    nums = {"1"}
    z = gbiz.collect_extra("Zaimujoho", [
        {"法人番号": "1", "事業年度": "2022-03-31", "売上高": "100", "売上高（単位)": "百万円", "従業員数": "50"},
        {"法人番号": "1", "事業年度": "2023-03-31", "売上高": "200", "売上高（単位)": "百万円", "当期純利益又は当期純損失（△）": "5",
         "当期純利益又は当期純損失（△）(単位)": "百万円", "従業員数": "60"},
        {"法人番号": "9", "事業年度": "2023-03-31", "売上高": "999"}], nums)
    assert z == {"1": {"財務_事業年度": "2023-03-31", "売上高": "200百万円", "経常利益": "", "当期純利益": "5百万円", "純資産額": "", "総資産額": "", "従業員数（財務情報）": "60"}}
    j = gbiz.collect_extra("Jigyousyojoho", [
        {"法人番号": "1", "被保険者数": "30", "全喪年月日": ""}, {"法人番号": "1", "被保険者数": "12", "全喪年月日": ""},
        {"法人番号": "1", "被保険者数": "99", "全喪年月日": "2020-01-01"}], nums)  # 全喪の事業所は除く
    assert j["1"] == {"事業所数": 2, "社会保険被保険者数": 42}
    h = gbiz.collect_extra("Hojokinjoho", [{"法人番号": "1", "金額": "1,000"}, {"法人番号": "1", "金額": "500円"}], nums)
    assert h["1"] == {"補助金件数": 2, "補助金合計額": 1500}
    t = gbiz.collect_extra("Tokkyojoho", [{"法人番号": "1", "特許/意匠/商標": "特許"}, {"法人番号": "1", "特許/意匠/商標": "商標"}, {"法人番号": "1", "特許/意匠/商標": "特許"}], nums)
    assert t["1"] == {"特許件数": 2, "商標件数": 1}
    n = gbiz.collect_extra("TodokedeNinteijoho", [{"法人番号": "1", "名称": "えるぼし"}, {"法人番号": "1", "名称": "えるぼし"}, {"法人番号": "1", "名称": "くるみん"}], nums)
    assert n["1"] == {"届出・認定": "えるぼし・くるみん"}


def test_match_with_extras_then_export_from_company_csv(tmp_path, monkeypatch):
    import zipfile
    gdb, zp, cc, out = (str(tmp_path / x) for x in ("g.db", "k.zip", "c.csv", "o.csv"))
    seller = rakuten.parse_info(rakuten.decode(Resp(body=info_page(JP))))
    p = str(tmp_path / "s.db")
    c = db.connect(p)
    db.add_ids(c, [("a", "")])
    db.save_result(c, "a", "ok", seller, "")
    write_bulk(zp, [["1010001000000", "株式会社アルマード", "", "東京都", "中央区", "日本橋室町4-6-2", "", "", "", "", "", ""]])
    jz = str(tmp_path / "j.zip")
    with zipfile.ZipFile(jz, "w") as z:
        z.writestr("Jigyousyojoho_UTF-8.csv", "\ufeff法人番号,被保険者数,全喪年月日\n1010001000000,40,\n")
    assert cli.main(["--db", gdb, "gbiz-match", "--bulk", zp, "--from", p + ":rakuten", "--extra", f"Jigyousyojoho={jz}"]) == 0
    assert cli.main(["--db", gdb, "gbiz-export", "--out", cc]) == 0
    assert cli.main(["--db", p, "export", "--site", "rakuten", "--gbiz-csv", cc, "--out", out]) == 0
    rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
    assert rows[0]["法人番号"] == "1010001000000" and rows[0]["社会保険被保険者数"] == "40" and rows[0]["特許件数"] == ""
