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
