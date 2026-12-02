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
