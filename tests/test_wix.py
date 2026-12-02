from shoplist_crawler import wix


def test_site_of():
    assert wix.site_of("https://abc.wixsite.com/My-Shop/products/x") == "abc.wixsite.com/my-shop"
    assert wix.site_of("https://abc.wixsite.com/") is None
    assert wix.site_of("https://abc.wixsite.com/_api/x") is None
    assert wix.site_of("https://abc.wixsite.com/favicon.ico") is None
    assert wix.site_of("https://www.wixsite.com/shop") is None
    assert wix.site_of("https://a.wixstudio.io/site") == "a.wixstudio.io/site"
    assert wix.site_of("https://abc.example.com/shop") is None


def test_law_link_same_host_only():
    html = ('<a href="/shop/about">About</a><a href="https://other.example/tokushoho">外部</a>'
            '<a href="/shop/%E7%89%B9%E5%AE%9A%E5%95%86%E5%8F%96%E5%BC%95">特定商取引法に基づく表記</a>')
    assert wix.law_link(html, "https://a.wixsite.com/shop") == "https://a.wixsite.com/shop/%E7%89%B9%E5%AE%9A%E5%95%86%E5%8F%96%E5%BC%95"
    assert wix.law_link('<a href="/shop/about">About</a>', "https://a.wixsite.com/shop") is None


def test_parse_whole_page_labels():
    html = "<html><head><title>テスト店</title></head><body><nav><a>ホーム</a></nav><p>販売業者: テスト商店</p><p>所在地: 東京都港区1-1</p><p>電話番号: 03-1111-2222</p></body></html>"
    s = wix.parse_law_page(html)
    assert s["businessKind"] == "テスト商店"
    assert s["contactTel"] == "03-1111-2222"
    assert "contactMail" not in s
