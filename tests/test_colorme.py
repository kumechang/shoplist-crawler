import json

import pytest

from shoplist_crawler import cli, colorme, db
from conftest import FakeResponse


def test_host_of_keeps_shop_hosts_only():
    assert colorme.host_of("https://Sample-Shop.shop-pro.jp/?pid=123") == "sample-shop.shop-pro.jp"
    assert colorme.host_of("http://abc.shop-pro.jp") == "abc.shop-pro.jp"
    assert colorme.host_of("https://www.shop-pro.jp/") is None  # サービス側
    assert colorme.host_of("https://shop-pro.jp/") is None
    assert colorme.host_of("https://a.b.shop-pro.jp/") is None  # 二段のサブドメインは店舗ではない
    assert colorme.host_of("https://abc.shop-pro.jp.example.com/") is None
    assert colorme.host_of("https://example.com/shop-pro.jp") is None
    assert colorme.host_of("not a url") is None


def test_parse_urls_skips_garbage_lines():
    body = "\n".join([json.dumps({"url": "https://a.shop-pro.jp/"}), "", "<html>", '{"message": "x"}', json.dumps({"url": "https://b.shop-pro.jp/?pid=1"})])
    assert colorme.parse_urls(body) == ["https://a.shop-pro.jp/", "https://b.shop-pro.jp/?pid=1"]


class FakeIndex:
    """collinfo と、2つのクロールの索引(1つは3ページ、1つは該当なし=404)のふり。"""

    def __init__(self, fail_on_page=None):
        self.calls = []
        self.fail_on_page = fail_on_page
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if url == colorme.COLLINFO_URL:
            return FakeResponse(json_data=[
                {"id": "CC-MAIN-2026-33", "cdx-api": "https://idx/CC-MAIN-2026-33-index"},
                {"id": "CC-MAIN-2026-26", "cdx-api": "https://idx/CC-MAIN-2026-26-index"},
            ])
        if "CC-MAIN-2026-26" in url:
            return FakeResponse(status_code=404, text="No Captures found")
        p = params or {}
        if p.get("showNumPages"):
            return FakeResponse(json_data={"pages": 3, "pageSize": 5, "blocks": 12})
        page = int(p["page"])
        if self.fail_on_page == page:
            return FakeResponse(status_code=503, text="Slow Down")
        rows = [{"url": f"https://shop{page}a.shop-pro.jp/"}, {"url": f"https://shop{page}b.shop-pro.jp/?pid=1"},
                {"url": "https://www.shop-pro.jp/"}, {"url": "https://shop0a.shop-pro.jp/?pid=9"}]
        return FakeResponse(text="\n".join(json.dumps(r) for r in rows))


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    import shoplist_crawler.http as http
    monkeypatch.setattr(http.time, "sleep", lambda s: None)


def run(monkeypatch, tmp_path, fake, *extra):
    monkeypatch.setattr(cli, "new_session", lambda: fake)
    path = str(tmp_path / "c.db")
    rc = cli.main(["--db", path, "colorme-discover", "--delay", "0", *extra])
    return rc, db.connect(path)


def test_discover_collects_unique_hosts_across_crawls(monkeypatch, tmp_path, fast, capsys):
    rc, conn = run(monkeypatch, tmp_path, FakeIndex(), "--crawls", "2")
    assert rc == 0
    ids = sorted(r[0] for r in conn.execute("SELECT seller_id FROM sellers"))
    assert ids == ["shop0a.shop-pro.jp", "shop0b.shop-pro.jp", "shop1a.shop-pro.jp", "shop1b.shop-pro.jp", "shop2a.shop-pro.jp", "shop2b.shop-pro.jp"]
    assert "完了しました" in capsys.readouterr().out


def test_discover_resumes_from_saved_pages(monkeypatch, tmp_path, fast):
    first = FakeIndex(fail_on_page=1)
    rc, conn = run(monkeypatch, tmp_path, first, "--crawls", "1")
    assert rc == 3  # 503 はアクセス制限の可能性 → 正常終了にしない
    assert db.unit_state(conn, colorme.unit("CC-MAIN-2026-33", 0)) == "done"
    assert db.unit_state(conn, colorme.unit("CC-MAIN-2026-33", 1)) is None
    conn.close()
    second = FakeIndex()
    rc, conn = run(monkeypatch, tmp_path, second, "--crawls", "1")
    assert rc == 0
    fetched_pages = [c[1].get("page") for c in second.calls if c[1].get("page")]
    assert fetched_pages == ["1", "2"]  # ページ0は、取得済みなのでやり直さない
    assert not any(c[1].get("showNumPages") for c in second.calls)
    assert conn.execute("SELECT COUNT(*) FROM sellers").fetchone()[0] == 6


def test_colorme_hosts_writes_one_host_per_line(monkeypatch, tmp_path, fast):
    rc, conn = run(monkeypatch, tmp_path, FakeIndex(), "--crawls", "1")
    out = tmp_path / "hosts.txt"
    assert cli.main(["--db", str(tmp_path / "c.db"), "colorme-hosts", "--out", str(out)]) == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines == sorted(lines) and "shop0a.shop-pro.jp" in lines and len(lines) == 6


TABLE = """<html><body><h1>サンプル商店</h1><table>
<tr><th>・ 販売業者</th><td>株式会社サンプル商事</td></tr>
<tr><th>・ 運営統括責任者名</th><td>山田 太郎</td></tr>
<tr><th>・ 郵便番号</th><td>100-0001</td></tr>
<tr><th>・ 住所</th><td>東京都千代田区千代田1-1<br>サンプルビル3F</td></tr>
<tr><th>・ 商品代金以外の料金の説明</th><td>送料は700円です</td></tr>
<tr><th>・ 屋号またはサービス名</th><td>サンプル堂</td></tr>
<tr><th>・ 電話番号</th><td>03-1111-2222</td></tr>
<tr><th>・ 公開メールアドレス</th><td>info@example.com</td></tr>
<tr><th>・ ホームページアドレス</th><td>https://example.com/</td></tr>
</table></body></html>"""

DL = """<html><body><h2>配送・送料について</h2><dl><dt>ヤマト運輸</dt><dd>全国一律800円</dd></dl>
<h2>特定商取引法に基づく表記</h2><dl>
<dt>販売業者</dt><dd>株式会社サンプル商事</dd><dt>運営統括責任者名</dt><dd>山田 太郎</dd>
<dt>郵便番号</dt><dd>100-0001</dd><dt>住所</dt><dd>東京都千代田区千代田1-1</dd>
<dt>サービス名</dt><dd>サンプル堂</dd><dt>電話番号</dt><dd>03-1111-2222</dd>
<dt>公開メールアドレス</dt><dd></dd><dt>ホームページアドレス</dd><dd>https://example.com/</dd></dl></body></html>"""

H3 = """<html><body><h2>特定商取引法に基づく表記</h2>
<h3>販売業者</h3><div>株式会社サンプル商事</div><h3>運営統括責任者名</h3><div>山田 太郎</div>
<h3>郵便番号</h3><div>〒100-0001</div><h3>住所</h3><div>東京都千代田区千代田1-1</div>
<h3>サービス名</h3><div>サンプル堂</div><h3>電話番号</h3><div>03-1111-2222 (平日10-17時)</div>
<h3>公開メールアドレス</h3><div>info@example.com</div></body></html>"""


@pytest.mark.parametrize("html", [TABLE, DL, H3])
def test_parse_sk_reads_all_three_layouts(html):
    s = colorme.parse_sk(html)
    assert s["businessKind"] == "株式会社サンプル商事"
    assert s["contactPerson"] == "山田 太郎"
    assert s["companyPost"] == "100-0001"
    assert s["companyAddress"].startswith("東京都千代田区千代田1-1")
    assert s["name"] == "サンプル堂"
    assert s["contactTel"] == "03-1111-2222"


def test_parse_sk_values_and_missing_fields():
    s = colorme.parse_sk(TABLE)
    assert s["companyAddress"] == "東京都千代田区千代田1-1 サンプルビル3F"  # <br> は空白にまとめる
    assert s["contactMail"] == "info@example.com"
    dl = colorme.parse_sk(DL)
    assert "contactMail" not in dl  # 空の項目は入れない(隣の項目名を値にしない)
    assert colorme.parse_sk("<html><body><p>ショップは存在しません</p></body></html>") is None


def test_to_sample_row_maps_columns():
    row = colorme.to_sample_row("sample.shop-pro.jp", colorme.parse_sk(TABLE))
    assert row["URL"] == "https://sample.shop-pro.jp/?mode=sk"
    assert row["会社名（商号）"] == "株式会社サンプル商事" and row["郵便番号"] == "〒100-0001"
    assert row["運営責任者"] == "山田太郎" and row["ストア名"] == "サンプル堂"
    assert row["お問い合わせ電話番号"] == "03-1111-2222" and row["お問い合わせメールアドレス"] == "info@example.com"
    assert row["代表者"] == "" and "カテゴリー" not in row


class OneShot:
    def __init__(self, status=200, text="", url=None):
        self.resp = FakeResponse(status_code=status, text=text)
        self.resp.url = url
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.resp.url = self.resp.url or url
        return self.resp


def test_fetch_info_statuses_and_custom_domain(fast):
    ok = colorme.fetch_info(OneShot(text=TABLE, url="https://shop.example.com/?mode=sk"), "sample.shop-pro.jp")
    assert ok.status == "ok" and ok.seller["finalHost"] == "shop.example.com"
    assert colorme.fetch_info(OneShot(text=TABLE), "sample.shop-pro.jp").seller.get("finalHost") is None
    assert colorme.fetch_info(OneShot(status=404), "x.shop-pro.jp").status == "not_found"
    r = colorme.fetch_info(OneShot(text="<html>closed</html>"), "x.shop-pro.jp")
    assert r.status == "error" and r.layout


def test_fetch_and_export_with_site_colorme(monkeypatch, tmp_path, fast):
    path = str(tmp_path / "c.db")
    conn = db.connect(path)
    db.add_ids(conn, [("sample.shop-pro.jp", "")])
    conn.close()
    monkeypatch.setattr(cli, "new_session", lambda: OneShot(text=TABLE))
    assert cli.main(["--db", path, "fetch", "--site", "colorme", "--delay", "0"]) == 0
    out = tmp_path / "c.csv"
    assert cli.main(["--db", path, "export", "--site", "colorme", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8-sig")
    assert "株式会社サンプル商事" in text and "https://sample.shop-pro.jp/?mode=sk" in text


class FlakyIndex(FakeIndex):
    """ページ1が 504(時間切れ)になる索引。"""

    def get(self, url, params=None, timeout=None):
        p = params or {}
        if p.get("page") == "1":
            self.calls.append((url, dict(p)))
            return FakeResponse(status_code=504, text="Gateway Time-out")
        return super().get(url, params, timeout)


def test_discover_skips_a_failing_page_and_retries_it_next_time(monkeypatch, tmp_path, fast, capsys):
    rc, conn = run(monkeypatch, tmp_path, FlakyIndex(), "--crawls", "1", "--done-file", str(tmp_path / "done"))
    assert rc == 0
    ids = {r[0] for r in conn.execute("SELECT seller_id FROM sellers")}
    assert "shop0a.shop-pro.jp" in ids and "shop2a.shop-pro.jp" in ids and "shop1a.shop-pro.jp" not in ids  # ページ0・2は取れた
    assert db.unit_state(conn, colorme.unit("CC-MAIN-2026-33", 1)) is None  # 失敗したページは、完了にしない
    assert not (tmp_path / "done").exists()  # 取りこぼしがあるので「完了」にしない
    conn.close()
    rc, conn = run(monkeypatch, tmp_path, FakeIndex(), "--crawls", "1", "--done-file", str(tmp_path / "done"))
    assert rc == 0 and (tmp_path / "done").exists()
    assert "shop1a.shop-pro.jp" in {r[0] for r in conn.execute("SELECT seller_id FROM sellers")}


class Boom:
    headers = {}

    def __init__(self, exc):
        self.exc = exc

    def get(self, url, params=None, timeout=None):
        raise self.exc


def test_fetch_info_dead_custom_domain_is_not_counted_as_blocking(fast):
    import requests
    ssl = colorme.fetch_info(Boom(requests.exceptions.SSLError("certificate verify failed")), "x.shop-pro.jp")
    assert ssl.status == "error" and ssl.layout
    dns = colorme.fetch_info(Boom(requests.exceptions.ConnectionError("Failed to resolve 'x.example.com'")), "x.shop-pro.jp")
    assert dns.layout
    other = colorme.fetch_info(Boom(requests.exceptions.ConnectTimeout("timed out")), "x.shop-pro.jp")
    assert other.status == "error" and not other.layout


def test_base_host_of_keeps_shop_hosts_only():
    from shoplist_crawler import base
    assert base.host_of("https://Sample-Shop.thebase.in/items/123") == "sample-shop.thebase.in"
    assert base.host_of("https://thebase.in/") is None
    assert base.host_of("https://admin.thebase.in/") is None
    assert base.host_of("https://a.b.thebase.in/") is None
    assert base.host_of("https://abc.shop-pro.jp/") is None  # 別のサービス
    for d in base.DOMAINS:  # BASEの全ドメイン
        assert base.host_of(f"https://shop1.{d}/items/1") == f"shop1.{d}"
    assert base.host_of("https://base.shop/") is None


def test_base_discover_uses_its_own_pattern(monkeypatch, tmp_path, fast):
    from shoplist_crawler import base
    seen = []

    class BaseIndex(FakeIndex):
        def get(self, url, params=None, timeout=None):
            if params and params.get("url"):
                seen.append(params["url"])
            if params and params.get("page"):
                p = int(params["page"])
                rows = [{"url": f"https://base{p}.thebase.in/items/1"}, {"url": f"https://base{p}.shop-pro.jp/"}, {"url": "https://admin.thebase.in/"}]
                return FakeResponse(text="\n".join(json.dumps(r) for r in rows))
            return super().get(url, params, timeout)

    monkeypatch.setattr(cli, "new_session", lambda: BaseIndex())
    path = str(tmp_path / "b.db")
    assert cli.main(["--db", path, "base-discover", "--delay", "0", "--crawls", "1"]) == 0
    ids = sorted(r[0] for r in db.connect(path).execute("SELECT seller_id FROM sellers"))
    assert ids == ["base0.thebase.in", "base1.thebase.in", "base2.thebase.in"]
    assert set(seen) == set(base.PATTERNS)  # BASEの全ドメインに問い合わせる
    out = tmp_path / "h.txt"
    assert cli.main(["--db", path, "hosts", "--out", str(out)]) == 0 and len(out.read_text().splitlines()) == 3


def test_base_discover_collects_every_domain_and_keeps_old_progress_keys(monkeypatch, tmp_path, fast):
    from shoplist_crawler import base

    class PerDomain(FakeIndex):
        def get(self, url, params=None, timeout=None):
            p = params or {}
            if p.get("page") and p.get("url"):
                dom = p["url"][2:]
                return FakeResponse(text=json.dumps({"url": f"https://shop{p['page']}.{dom}/"}))
            if p.get("showNumPages"):
                return FakeResponse(json_data={"pages": 1})
            return super().get(url, params, timeout)

    monkeypatch.setattr(cli, "new_session", lambda: PerDomain())
    path = str(tmp_path / "b.db")
    assert cli.main(["--db", path, "base-discover", "--delay", "0", "--crawls", "1"]) == 0
    conn = db.connect(path)
    ids = sorted(r[0] for r in conn.execute("SELECT seller_id FROM sellers"))
    assert ids == sorted(f"shop0.{d}" for d in base.DOMAINS)
    assert db.unit_state(conn, colorme.unit("CC-MAIN-2026-33", 0)) == "done"  # 先頭(thebase.in)は、これまでと同じキー
    assert db.unit_state(conn, colorme.unit("CC-MAIN-2026-33", 0, "*.base.shop")) == "done"


def test_value_shapes_prints_kinds_not_values():
    html = ("<h3>事業者の名称</h3><p>山田 太郎</p><h3>事業者の所在地</h3><p>〒100-0001</p><p>東京都千代田区千代田1-1</p>"
            "<h3>事業者の連絡先</h3><p>メール: info@example.com 電話 03-1111-2222</p><h3>返品について</h3><p>x</p>")
    out = "\n".join(colorme.value_shapes(html, ["事業者の名称", "事業者の所在地", "事業者の連絡先", "返品について"]))
    assert "[事業者の所在地] <9文字+〒> <13文字+都道府県>" in out
    assert "電話" in out and "メール" in out
    for secret in ("山田", "千代田", "example", "1111"):
        assert secret not in out


def test_section_shapes_never_prints_values():
    html = ("<html><head><title>サンプル堂 | BASE</title></head><body><h2>特定商取引法に基づく表記</h2>"
            "<h3>事業者の名称</h3><p>山田 太郎</p><h3>事業者の所在地</h3><p>〒100-0001</p><p>東京都千代田区千代田1-1</p>"
            "<h3>事業者の連絡先</h3><p>03-1111-2222</p></body></html>")
    out = "\n".join(colorme.section_shapes(html))
    assert "[事業者の名称]" in out and "<9文字+〒>" in out
    assert "title: 12文字" in out and "「|」1か所" in out
    for secret in ("山田", "千代田", "サンプル", "1111"):
        assert secret not in out


def test_discover_skips_a_pattern_whose_page_count_fails(monkeypatch, tmp_path, fast, capsys):
    from shoplist_crawler import base

    class Bad400(FakeIndex):
        def get(self, url, params=None, timeout=None):
            p = params or {}
            if p.get("url") == "*.base.shop" and p.get("showNumPages"):
                return FakeResponse(status_code=400, text="bad request")
            if p.get("showNumPages"):
                return FakeResponse(json_data={"pages": 1})
            if p.get("page"):
                return FakeResponse(text=json.dumps({"url": f"https://s.{p['url'][2:]}/"}))
            return super().get(url, params, timeout)

    monkeypatch.setattr(cli, "new_session", lambda: Bad400())
    path = str(tmp_path / "b.db")
    done = tmp_path / "done"
    assert cli.main(["--db", path, "base-discover", "--delay", "0", "--crawls", "1", "--done-file", str(done)]) == 0
    ids = {r[0] for r in db.connect(path).execute("SELECT seller_id FROM sellers")}
    assert "s.kawaiishop.jp" in ids and "s.base.shop" not in ids  # 失敗したドメインだけ飛ばして、残りは集める
    assert not done.exists()  # 取りこぼしがあるので「完了」にしない
