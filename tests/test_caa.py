from shoplist_crawler import caa

ROW = """<tr>
<td class="p-search-jigyousya"><p class="c-table-textbox u-w150px"><a target="_blank" href="https://www.caa.go.jp/notice/entry/000001/">{name}</a></p></td>
<td class="p-search-syobun">{action}</td>
<td class="p-search-torihiki">訪問販売</td>
<td class="p-search-toriatsu"><p class="c-table-textbox u-w150px">屋根修繕工事等</p></td>
<td class="p-search-ihankoui"><p class="c-table-textbox u-w150px">勧誘目的等不明示</p></td>
<td class="p-search-ihankoui"><p class="c-table-textbox u-w150px">法3条</p></td>
<td class="p-search-syoribi">2026年10月19日</td>
<td class="p-search-syobung">埼玉県（都道府県）</td>
</tr>"""


def page(*rows, total=2):
    body = "".join(ROW.format(name=n, action=a) for n, a in rows)
    return f'<form><input type="hidden" name="token" value="abc123"></form><p>検索結果 {total}件 中 1件 から 20件 を表示</p><table><tbody>{body}</tbody></table>'


def test_parse_rows_and_total():
    html = page(("株式会社一条建設", "業務停止命令（3か月）"), ("(株)テスト商事", "指示"))
    assert caa.parse_token(html) == "abc123"
    assert caa.parse_total(html) == 2
    rows = caa.parse_rows(html)
    assert len(rows) == 2
    assert rows[0]["事業者名"] == "株式会社一条建設"
    assert rows[0]["処分内容"] == "業務停止命令（3か月）"
    assert rows[0]["違反行為"] == "勧誘目的等不明示" and rows[0]["適用条項"] == "法3条"
    assert rows[0]["処分日"] == "2026年10月19日" and rows[0]["詳細URL"].endswith("/000001/")


def test_normalize_name_ignores_legal_form_position_width_and_symbols():
    assert caa.normalize_name("株式会社　Ｒ－ｇｒｏｕｐ") == caa.normalize_name("R-group (株)") == "rgroup"
    assert caa.normalize_name("㈱中央日建サービス") == caa.normalize_name("中央日建サービス株式会社")


def test_name_keys_for_individual_trade_names():
    keys = dict(caa.name_keys("エザキ塗装こと江﨑保之"))
    assert "エザキ塗装" in keys and "江﨑保之" in keys
    assert caa.name_keys("あい") == []  # 短すぎる名前は照合しない


def test_match_shops_skips_individual_bans_and_dedupes_by_url():
    actions = caa.parse_rows(page(("株式会社一条建設", "業務停止命令（3か月）"), ("山田 太郎", "業務禁止命令（3か月）"), ("山田 太郎", "指示")))
    index = caa.build_index(actions)
    shops = [
        {"URL": "https://a/", "会社名（商号）": "(株)一条建設", "住所": "埼玉県", "ストア名": "A", "カテゴリー": "x"},
        {"URL": "https://a/", "会社名（商号）": "(株)一条建設", "住所": "埼玉県", "ストア名": "A", "カテゴリー": "y"},  # 同じ店舗(別カテゴリー)
        {"URL": "https://b/", "会社名（商号）": "山田太郎", "住所": "", "ストア名": "B"},   # 業務禁止命令だけでなく指示もあるので、一致する
        {"URL": "https://c/", "会社名（商号）": "別の会社", "住所": "", "ストア名": "C"},
    ]
    out = caa.match_shops("yahoo", shops, index)
    assert [r["URL"] for r in out] == ["https://a/", "https://b/"]
    assert out[0]["処分を受けた事業者名"] == "株式会社一条建設" and out[0]["処分内容"].startswith("業務停止")
    only_ban = caa.build_index(caa.parse_rows(page(("山田 太郎", "業務禁止命令（3か月）"))))
    assert caa.match_shops("yahoo", shops, only_ban) == []


class FakeSession:
    def __init__(self, pages):
        self.pages, self.posted = pages, []

    def get(self, url, **kw):
        return FakeResp(page(("x", "指示"), total=0))

    def post(self, url, data=None, **kw):
        self.posted.append(url)
        return FakeResp(self.pages[len(self.posted) - 1])


class FakeResp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def test_fetch_all_walks_pages_and_checks_total():
    p1 = page(*[(f"店{i}", "指示") for i in range(20)], total=21)
    p2 = page(("店20", "指示"), total=21)
    s = FakeSession([p1, p2])
    rows = caa.fetch_all(s, delay=0, sleep=lambda x: None, log=lambda m: None)
    assert len(rows) == 21
    assert s.posted[-1].endswith("/search/result2.html")


def test_flag_rows_adds_column():
    actions = [{"事業者名": "株式会社テストショップ", "処分内容": "業務停止命令", "取引類型": "", "取扱商品・役務": "", "違反行為": "", "処分日": "", "処分行政庁": "", "詳細URL": ""}]
    index = caa.build_index(actions)
    rows = [{"URL": "a", "会社名（商号）": "テストショップ(株)"}, {"URL": "b", "会社名（商号）": "別の会社"}, {"URL": "c", "会社名（商号）": ""}]
    out = list(caa.flag_rows(rows, index))
    assert [r[caa.FLAG_COLUMN] for r in out] == ["あり", "", ""]
    assert [r[caa.FLAG_SOURCE_COLUMN] for r in out] == ["特定商取引法", "", ""]


def test_gov_classify_and_flag_multiple_laws():
    from shoplist_crawler import gov
    item = {"date": "2026-01-05", "category": "表示", "href": "/notice/entry/1/", "title": "株式会社テストショップに対する景品表示法に基づく措置命令について"}
    rows = gov.classify_title(item)
    assert [(r["事業者名"], r["根拠法令"], r["処分内容"]) for r in rows] == [("株式会社テストショップ", "景品表示法", "措置命令")]
    multi = gov.classify_title({**item, "title": "訪問販売業者【A株式会社、B有限会社】に対する行政処分について"})
    assert [r["事業者名"] for r in multi] == ["A株式会社", "B有限会社"] and multi[0]["根拠法令"] == "特定商取引法"
    assert [r["事業者名"] for r in gov.classify_title({**item, "title": "石油製品の販売事業者2社に対する景品表示法に基づく措置命令について"})] == [""]
    assert gov.classify_title({**item, "title": "株式会社Xに関する注意喚起"}) == []
    actions = [{"事業者名": "株式会社テストショップ", "処分内容": "業務停止命令", "根拠法令": "特定商取引法"}, *rows]
    index = caa.build_index(actions)
    out = list(caa.flag_rows([{"会社名（商号）": "テストショップ(株)"}], index))
    assert out[0][caa.FLAG_SOURCE_COLUMN] == "景品表示法・特定商取引法"


def test_address_required_when_action_has_location():
    fsa = {"事業者名": "株式会社クローバー", "処分内容": "警告書の発出", "根拠法令": "金融商品取引法", "所在地": "東京都港区六本木6-10-1"}
    unknown = {"事業者名": "株式会社ナゾ", "処分内容": "警告書の発出", "根拠法令": "金融商品取引法", "所在地": "不明"}
    index = caa.build_index([fsa, unknown])
    shops = [
        {"URL": "a", "会社名（商号）": "株式会社クローバー", "住所": "〒106-0032 東京都港区六本木1-2-3"},
        {"URL": "b", "会社名（商号）": "株式会社クローバー", "住所": "大阪府大阪市北区1-1"},
        {"URL": "c", "会社名（商号）": "株式会社クローバー", "住所": ""},
        {"URL": "d", "会社名（商号）": "株式会社ナゾ", "住所": "東京都港区1-1"},
    ]
    found = caa.match_shops("yahoo", shops, index)
    assert [r["URL"] for r in found] == ["a"]
    assert [r[caa.FLAG_COLUMN] for r in caa.flag_rows(shops, index)] == ["あり", "", "", ""]


def test_domain_match_and_ccj_parse():
    from shoplist_crawler import gov
    text = ("取得日：2025/3/27\nBass専門ショップ https:// bass.globent.live 玩具、他 商品未着 2026/6/17\n"
            "取得日：2025/1/14\nKAWARA HONTEN https:// rbmc.senorawooly.c\nom/ 日用品、衣類、時計 商品未着\nいます。\n2025/3/26\n")
    rows = gov.parse_ccj(text)
    assert [r["ドメイン"] for r in rows] == ["bass.globent.live", "rbmc.senorawooly.com"]
    index = caa.build_index(rows)
    shops = [{"URL": "https://bass.globent.live/", "会社名（商号）": ""}, {"URL": "https://shop.rbmc.senorawooly.com/x", "会社名（商号）": ""},
             {"URL": "https://example.com/", "会社名（商号）": ""}]
    assert [r["URL"] for r in caa.match_shops("shopify", shops, index)] == ["https://bass.globent.live/", "https://shop.rbmc.senorawooly.com/x"]
    assert [r[caa.FLAG_SOURCE_COLUMN] for r in caa.flag_rows(shops, index)] == ["悪質通販サイト情報", "悪質通販サイト情報", ""]


def test_parse_mlit_page():
    from shoplist_crawler import gov
    page = ('<h3>検索結果：2件</h3><table class="result"><thead><tr><th class="date">処分等年月日</th><th>処分等を行った者</th><th>事業者名</th><th>本社住所</th><th>処分等の種類</th><th>処分内容</th></tr></thead><tbody>'
            '<tr><td class="date">2026年12月1日</td><td>愛知県</td><td class="name">株式会社八咲不動産<span>（180001152407）</span></td><td>愛知県名古屋市</td><td>業務停止</td>'
            '<td><a class="overview" href="search.cgi?jigyoubunya=takuti&amp;EID=search&amp;no=266">概要</a></td></tr></tbody></table>')
    total, rows = gov.parse_mlit(page, "takuti", "宅地建物取引業者")
    assert total == 2 and len(rows) == 1
    r = rows[0]
    assert (r["事業者名"], r["所在地"], r["処分内容"], r["処分日"], r["処分行政庁"]) == ("株式会社八咲不動産", "愛知県名古屋市", "業務停止", "2026-12-01", "愛知県")
    assert "法人番号 180001152407" in r["違反行為"] and r["詳細URL"].endswith("no=266")


def test_parse_jidosha_corporations_only():
    from shoplist_crawler import gov
    page = ('<table><tbody>'
            '<tr><td class="textCenter"><a href="details.cgi?row=5">詳細</a></td><td>令和3年11月1日</td><td>株式会社玄海タクシー（法人番号７３００００１００７６５１）代表者楠田愁一郎</td><td>佐賀県東松浦郡玄海町</td><td class="textRight">0</td><td class="textRight">3 </td></tr>'
            '<tr><td class="textCenter"><a href="details.cgi?row=36">詳細</a></td><td>令和3年11月9日</td><td>太田耕一</td><td>東京都足立区</td><td class="textRight">5</td><td class="textRight">5 </td></tr>'
            '</tbody></table>')
    rows = gov.parse_jidosha(page, "タクシー")
    assert [(r["事業者名"], r["所在地"], r["処分日"]) for r in rows] == [("株式会社玄海タクシー", "佐賀県東松浦郡玄海町", "2021-11-01")]
    assert "7300001007651" in rows[0]["違反行為"] and "代表者" not in rows[0]["違反行為"]
    assert gov._wareki("R8.7.8") == "2026-07-08" and gov._excel_date("46209") == "2026-07-06"
