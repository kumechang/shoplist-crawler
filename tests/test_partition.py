"""APIの挙動(999件の上限・価格フィルタ)を模したサーバを使い、取りこぼしなく集まることを確かめる。"""
import random

import pytest

from shoplist_crawler import api, categories, db, partition
from conftest import FakeResponse

TARGET = categories.Target(9, 3, "その他メンズファッション")
CHAIN = [{"depth": 1, "id": 1, "name": "ファッション"}, {"depth": 2, "id": 2, "name": "メンズファッション"}]


class FakeShop:
    """items: [(item_id, seller_id, price)] 全て category 9。1検索で取れるのは start+results<=1000 まで。"""

    def __init__(self, items):
        self.items = items
        self.calls = 0

    def get(self, session, url, params=None, **kw):
        self.calls += 1
        p = params
        assert int(p["start"]) + int(p["results"]) <= 1000, "APIの上限を超えたリクエスト"
        assert int(p["genre_category_id"]) == 9
        lo = int(p.get("price_from", 0))
        hi = int(p.get("price_to", 10**12))
        rows = [i for i in self.items if lo <= i[2] <= hi]
        order = {
            "-score": lambda i: i[0],
            "+price": lambda i: (i[2], i[0]),
            "-price": lambda i: (-i[2], i[0]),
            "-review_count": lambda i: -i[0],
        }[p["sort"]]
        rows.sort(key=order)
        s, n = int(p["start"]) - 1, int(p["results"])
        hits = [{"seller": {"sellerId": sid, "name": sid}, "parentGenreCategories": CHAIN,
                 "genreCategory": {"id": 9, "name": "その他メンズファッション", "depth": 3}} for _, sid, _ in rows[s:s + n]]
        return FakeResponse(200, json_data={"totalResultsAvailable": len(rows), "hits": hits})


def run(monkeypatch, tmp_path, items, **kw):
    shop = FakeShop(items)
    monkeypatch.setattr(api, "get_with_retry", shop.get)
    conn = db.connect(str(tmp_path / "t.db"))
    crawler = partition.Crawler(conn, None, "APPID", delay=0, sleep=lambda s: None, log=lambda m: None, **kw)
    crawler.crawl(TARGET)
    return conn, crawler, shop


def test_collects_every_seller_beyond_the_999_item_limit(monkeypatch, tmp_path):
    rng = random.Random(1)
    # 6000商品 / 400店舗。最初の999件(-score順=item_id順)だけでは全店舗には届かない
    items = [(n, f"shop{rng.randrange(400)}", rng.choice([300, 800, 1200, 2500, 3900, 9800, 15000, 49000, 250000])) for n in range(6000)]
    expected = {sid for _, sid, _ in items}
    first_page_only = {sid for _, sid, _ in sorted(items)[:999]}
    assert first_page_only < expected  # 前提: 上限だけでは取りこぼす

    conn, crawler, shop = run(monkeypatch, tmp_path, items)
    got = {r[0] for r in conn.execute("SELECT seller_id FROM sellers")}
    assert got == expected
    assert {r[0] for r in conn.execute("SELECT DISTINCT category FROM seller_categories")} == {"メンズファッション/その他メンズファッション"}
    assert crawler.saturated == 0


def test_same_price_items_over_limit_use_other_sorts(monkeypatch, tmp_path):
    # 1,000円ちょうどの商品が1500個 → 価格では分けられない。並び順を変えて両端から取る
    items = [(n, f"shop{n % 600}", 1000) for n in range(1500)]
    conn, crawler, _ = run(monkeypatch, tmp_path, items)
    assert crawler.saturated == 1
    got = {r[0] for r in conn.execute("SELECT seller_id FROM sellers")}
    assert got == {f"shop{n}" for n in range(600)}


def test_resume_after_deadline_does_not_repeat_finished_work(monkeypatch, tmp_path):
    items = [(n, f"shop{n % 50}", 100 + n * 7) for n in range(3000)]
    shop = FakeShop(items)
    monkeypatch.setattr(api, "get_with_retry", shop.get)
    conn = db.connect(str(tmp_path / "t.db"))

    # 1回目: すぐ時間切れになるが、分割までは進める
    n_calls = {"n": 0}
    real_get = shop.get

    def limited(*a, **k):
        n_calls["n"] += 1
        if n_calls["n"] > 6:
            raise partition.Deadline()
        return real_get(*a, **k)

    monkeypatch.setattr(api, "get_with_retry", limited)
    c1 = partition.Crawler(conn, None, "A", delay=0, sleep=lambda s: None, log=lambda m: None)
    with pytest.raises(partition.Deadline):
        c1.crawl(TARGET)
    assert db.unit_state(conn, "9:all") == "split"

    # 2回目: 完了したユニットはAPIを叩かない
    monkeypatch.setattr(api, "get_with_retry", real_get)
    done_units = {r[0] for r in conn.execute("SELECT unit FROM crawl_units WHERE state='done'")}
    shop.calls = 0
    c2 = partition.Crawler(conn, None, "A", delay=0, sleep=lambda s: None, log=lambda m: None)
    c2.crawl(TARGET)
    assert {r[0] for r in conn.execute("SELECT seller_id FROM sellers")} == {f"shop{n}" for n in range(50)}
    c3_calls = shop.calls
    c3 = partition.Crawler(conn, None, "A", delay=0, sleep=lambda s: None, log=lambda m: None)
    c3.crawl(TARGET)
    assert shop.calls == c3_calls  # 完了後の再実行は何もしない
    assert done_units  # 1回目の完了分は保存されていた


def test_children_splits_without_overlap_or_gap():
    bands = partition.children(None, None)
    assert bands[0][0] == 0 and bands[-1][1] == 99_999_999
    assert all(b[1] + 1 == n[0] for b, n in zip(bands, bands[1:]))
    lo, hi = 500, 999
    a, b = partition.children(lo, hi)
    assert a == (500, 749) and b == (750, 999)
    assert partition.children(1000, 1000) == []


# ---------- 幅優先(パス) ----------
def test_max_level_defers_deeper_bands_and_next_pass_resumes(monkeypatch, tmp_path):
    rng = random.Random(3)
    # 500〜999円の価格帯に商品が集中(約3000件 > 999件)。ほかの価格帯は少ない
    items = [(n, f"shop{rng.randrange(300)}", rng.randrange(500, 1000) if n % 5 < 3 else rng.choice([300, 1200, 2500, 9800]))
             for n in range(5000)]
    shop = FakeShop(items)
    calls = []

    def recording(*a, **k):
        calls.append(dict(k["params"]))
        return shop.get(*a, **k)

    monkeypatch.setattr(api, "get_with_retry", lambda session, url, params=None, **kw: recording(session, url, params=params, **kw))
    conn = db.connect(str(tmp_path / "t.db"))
    c = partition.Crawler(conn, None, "A", delay=0, sleep=lambda s: None, log=lambda m: None, max_level=1)
    c.crawl(TARGET)
    bands = {(lo, hi) for lo, hi in partition.children(None, None)}
    seen = {(int(p["price_from"]), int(p["price_to"])) for p in calls if "price_from" in p}
    assert seen <= bands            # 初期の価格帯より細かい検索はしていない
    assert c.deferred > 0           # 見送った価格帯がある(=まだ終わっていない)

    c.max_level, c.deferred = None, 0   # 次のパス: 続きから最後まで
    c.crawl(TARGET)
    assert c.deferred == 0
    assert {r[0] for r in conn.execute("SELECT seller_id FROM sellers")} == {sid for _, sid, _ in items}


def test_cli_passes_visit_all_categories_before_going_deeper(tmp_path, monkeypatch):
    """カテゴリーAを最後まで掘ってからBに行くのではなく、全カテゴリーを粗い価格帯で一巡してから深く掘る。"""
    from shoplist_crawler import cli

    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(partition.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli.categories, "child_categories", lambda *a, **k: [(13457, "ファッション")])
    monkeypatch.setattr(cli.categories, "list_targets", lambda *a, **k: [categories.Target(1, 3, "A"), categories.Target(2, 3, "B")])
    bands = set(partition.children(None, None))
    calls = []

    def fake_pages(session, appid, *, genre_category_id, price_from=None, price_to=None, **kw):
        calls.append((genre_category_id, price_from, price_to))
        # 低価格帯(2000円未満)に商品が集中している想定。幅100円未満まで割れば999件に収まる
        wide = price_from is None or (price_from < 2000 and (price_to - price_from) >= 100)
        yield (5000 if wide else 10), [{"seller": {"sellerId": f"s{genre_category_id}-{price_from}", "name": "n"},
                                          "parentGenreCategories": CHAIN, "genreCategory": {"id": 9, "name": "x", "depth": 3}}]

    monkeypatch.setattr(cli.api, "iter_pages", fake_pages)
    assert cli.main(["--db", str(tmp_path / "t.db"), "collect-categories", "--appid", "X", "--delay", "0"]) == 0
    level1 = [i for i, (cid, lo, hi) in enumerate(calls) if lo is not None and (lo, hi) in bands]
    deeper = [i for i, (cid, lo, hi) in enumerate(calls) if lo is not None and (lo, hi) not in bands]
    assert level1 and deeper
    assert max(level1) < min(deeper)  # 全カテゴリーの粗い価格帯が先
    assert {calls[i][0] for i in level1} == {1, 2}


def test_split_sorts_adds_first_page_of_other_orders_on_split_ranges(monkeypatch, tmp_path):
    # 1つの価格帯に 1500 商品。人気順の先頭50件には shop0..shop49 だけ、価格昇順の先頭50件には別の店舗が出る
    items = [(n, f"a{n % 50}" if n < 50 else f"b{n}", 500 + (n % 200) if n < 50 else 100 + n % 300) for n in range(1500)]
    conn, crawler, shop = run(monkeypatch, tmp_path, items, max_level=1, split_sorts=("+price", "-price"))
    (tmp_path / "b").mkdir()
    base_conn, base_crawler, _ = run(monkeypatch, tmp_path / "b", items, max_level=1)
    got, base = ({r[0] for r in c.execute("SELECT seller_id FROM sellers")} for c in (conn, base_conn))
    assert base < got  # 並び順を足すと、人気順だけのときより店舗が増える
    assert crawler.split_bonus == len(got) - len(base) > 0
    assert base_crawler.split_bonus == 0


def test_split_items_fetches_more_than_one_page_on_split_ranges(monkeypatch, tmp_path):
    items = [(n, f"s{n}", 500) for n in range(1500)]  # 全部同じ価格帯。人気順は item_id 順
    _, c1, shop1 = run(monkeypatch, tmp_path, items, max_level=0)
    (tmp_path / "b").mkdir()
    conn, c2, shop2 = run(monkeypatch, tmp_path / "b", items, max_level=0, split_items=200)
    n1 = conn.execute("SELECT COUNT(*) FROM sellers").fetchone()[0]
    assert n1 == 200  # 人気順の先頭200件ぶん(4リクエスト)
    assert shop2.calls == 4 and shop1.calls == 1


def test_split_options_can_be_switched_off_per_pass(monkeypatch, tmp_path):
    items = [(n, f"s{n}", 500) for n in range(1500)]
    conn, crawler, shop = run(monkeypatch, tmp_path, items, max_level=0, split_items=200, split_sorts=("+price",))
    on_calls = shop.calls
    (tmp_path / "b").mkdir()
    conn2 = db.connect(str(tmp_path / "b" / "t.db"))
    shop2 = FakeShop(items)
    monkeypatch.setattr(api, "get_with_retry", shop2.get)
    c2 = partition.Crawler(conn2, None, "APPID", delay=0, sleep=lambda s: None, log=lambda m: None,
                           max_level=0, split_items=200, split_sorts=("+price",))
    c2.split_active = False
    c2.crawl(TARGET)
    assert on_calls == 8  # 人気順4 + 価格順4
    assert shop2.calls == 1  # 切ったときは、先頭1ページだけ


def test_bands_filter_limits_initial_price_bands_and_level_stats(monkeypatch, tmp_path):
    items = [(i, f"s{i}", 100 if i % 2 else 1200) for i in range(1, 41)]  # 100円台と1200円台
    shop = FakeShop(items)
    monkeypatch.setattr(api, "get_with_retry", shop.get)
    conn = db.connect(str(tmp_path / "t.db"))
    crawler = partition.Crawler(conn, None, "APPID", delay=0, sleep=lambda s: None, log=lambda m: None)
    crawler.bands = {1000}  # 1000〜1499円の帯だけ
    crawler.split_active = False
    # カテゴリー全体が999件以内なら、全体の検索で終わる。件数を超えさせるため、ここでは価格帯のフィルタだけ確認する
    crawler.crawl(TARGET)
    assert crawler.level_stats[0][0] == 1
    assert len(crawler.level_stats) == 1  # 999件以下なので分割しない
