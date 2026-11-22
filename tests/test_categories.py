import pytest

from shoplist_crawler import api, categories

# 公式ドキュメントのサンプルレスポンスと同じ構造(名前空間つき)
XML = """<?xml version="1.0" encoding="UTF-8"?>
<ResultSet xmlns="urn:yahoo:jp:categorySearch" totalResultsReturned="1"><Result><Categories>
 <Current><Id>1</Id><ParentId>0</ParentId><Title><Short>Shopping</Short></Title></Current>
 <Children>
  <Child sortOrder="0"><Id>13457</Id><Title><Short>ファッション</Short><Medium>ファッション</Medium></Title></Child>
  <Child sortOrder="60"><Id>2500</Id><Title><Short>ダイエット、健康</Short><Medium>ダイエット、健康グッズ</Medium></Title></Child>
 </Children></Categories></Result></ResultSet>""".encode()


def test_parse_children():
    assert categories.parse_children(XML) == [(13457, "ファッション"), (2500, "ダイエット、健康")]


def test_parse_children_without_children_and_bad_xml():
    assert categories.parse_children(b"<ResultSet><Result><Categories><Current><Id>5</Id></Current></Categories></Result></ResultSet>") == []
    with pytest.raises(api.ApiError):
        categories.parse_children(b"not xml")


def test_list_targets_walks_to_depth_and_keeps_shallow_leaves():
    tree = {13457: [(2494, "レディース"), (2495, "メンズ"), (999, "その他(子なし)")], 2494: [(1, "バッグ")], 2495: [(2, "靴"), (3, "時計")], 999: []}
    asked = []

    def fake_children(session, appid, cid):
        asked.append(cid)
        return tree[cid]

    t = categories.list_targets(None, "A", 13457, depth=3, sleep=lambda s: None, children=fake_children)
    assert [(x.category_id, x.depth) for x in t] == [(1, 3), (2, 3), (3, 3), (999, 2)]
    assert 1 not in asked  # depth3の子は辿らない
    assert categories.list_targets(None, "A", 13457, depth=2, sleep=lambda s: None, children=fake_children)[0].category_id == 2494


def test_list_targets_rejects_depth_1():
    with pytest.raises(ValueError):
        categories.list_targets(None, "A", 1, depth=1)


HIT = {
    "genreCategory": {"id": 23699, "name": "メンズスニーカー", "depth": 5},
    "parentGenreCategories": [
        {"depth": 1, "id": 13457, "name": "ファッション"},
        {"depth": 2, "id": 2495, "name": "メンズファッション"},
        {"depth": 3, "id": 1730, "name": "メンズシューズ"},
        {"depth": 4, "id": 1731, "name": "スニーカー"},
    ],
}


def test_category_path_truncates_to_target_depth_and_drops_root():
    assert categories.category_path(HIT, 3) == "メンズファッション/メンズシューズ"
    assert categories.category_path(HIT, 2) == "メンズファッション"


def test_category_path_fallback_when_hit_has_no_category():
    assert categories.category_path({}, 3, fallback="代替") == "代替"


# ---------- 複数のトップカテゴリー(resolve_targets) ----------
from shoplist_crawler import db  # noqa: E402


class Calls:
    def __init__(self, tree):
        self.tree, self.asked = tree, []

    def children(self, session, appid, cid):
        self.asked.append(cid)
        return self.tree[cid]


TREE = {
    1: [(13457, "ファッション"), (2498, "食品")],           # トップ階層
    13457: [(2494, "レディース"), (2495, "メンズ")],
    2494: [(11, "バッグ")], 2495: [(12, "靴"), (13, "時計")],
    2498: [(21, "肉")], 21: [(211, "牛肉")],
}


def test_resolve_all_collects_every_top_level_category_and_caches(tmp_path):
    conn = db.connect(str(tmp_path / "t.db"))
    c = Calls(TREE)
    kw = dict(depth=3, sleep=lambda s: None, children=c.children, log=lambda m: None)
    t = categories.resolve_targets(conn, None, "A", "all", **kw)
    assert [(x.category_id, x.depth) for x in t] == [(11, 3), (12, 3), (13, 3), (211, 3)]  # 食品も含む
    first_calls = len(c.asked)
    assert first_calls > 0
    again = categories.resolve_targets(conn, None, "A", "all", **kw)
    assert [x.category_id for x in again] == [11, 12, 13, 211]
    assert len(c.asked) == first_calls  # 2回目はキャッシュで、APIを呼ばない


def test_resolve_comma_separated_roots_and_dedup(tmp_path):
    conn = db.connect(str(tmp_path / "t.db"))
    c = Calls(TREE)
    kw = dict(depth=3, sleep=lambda s: None, children=c.children, log=lambda m: None)
    t = categories.resolve_targets(conn, None, "A", "2498, 13457,2498", **kw)
    assert [x.category_id for x in t] == [211, 11, 12, 13]  # 指定した順。重複する指定は1回だけ
    assert 1 not in c.asked  # トップ階層の一覧は、"all" のときだけ取る


def test_resolve_refetches_when_cache_is_stale(tmp_path):
    conn = db.connect(str(tmp_path / "t.db"))
    c = Calls(TREE)
    kw = dict(depth=3, sleep=lambda s: None, children=c.children, log=lambda m: None)
    categories.resolve_targets(conn, None, "A", "2498", **kw)
    n = len(c.asked)
    conn.execute("UPDATE category_targets SET fetched_at='2000-01-01T00:00:00+00:00'")
    conn.commit()
    categories.resolve_targets(conn, None, "A", "2498", **kw)
    assert len(c.asked) > n  # 30日を過ぎたので取り直す


def test_resolve_keeps_finished_roots_when_a_later_root_fails(tmp_path):
    from shoplist_crawler.api import ApiError

    conn = db.connect(str(tmp_path / "t.db"))
    c = Calls(TREE)

    def flaky(session, appid, cid):
        if cid == 2498:
            raise ApiError("HTTP 503", 503)
        return c.children(session, appid, cid)

    with pytest.raises(ApiError):
        categories.resolve_targets(conn, None, "A", "13457,2498", depth=3, sleep=lambda s: None, children=flaky, log=lambda m: None)
    assert db.get_targets(conn, 13457, 30) is not None  # 済んだ13457は保存されている(次回は2498から)
    assert db.get_targets(conn, 2498, 30) is None
