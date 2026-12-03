from shoplist_crawler import shopify


def page(body, extra=""):
    return f"""<html><head><title>特定商取引法に基づく表記 – テスト堂</title>
<meta property="og:site_name" content="テスト堂"></head><body><nav><a>メニュー</a></nav>
<div class="shopify-policy__container"><h1>特定商取引法に基づく表記</h1><div class="shopify-policy__body"><div class="rte">{body}</div></div></div>
<footer>お問い合わせ: footer@example.com</footer>{extra}</body></html>"""


def test_host_of():
    assert shopify.host_of("https://abc-shop.myshopify.com/products/x") == "abc-shop.myshopify.com"
    assert shopify.host_of("https://www.myshopify.com/") is None
    assert shopify.host_of("https://abc.example.com/") is None
    assert shopify.host_of("https://a.b.myshopify.com/") is None


def test_inline_labels_with_br():
    html = page("<p>販売業者: 株式会社テスト<br>運営統括責任者: 山田 太郎<br>所在地: 〒123-4567 東京都千代田区1-1-1<br>電話番号: 03-1234-5678<br>メールアドレス: info@test.example</p>")
    s = shopify.parse_legal(html)
    assert s["businessKind"] == "株式会社テスト"
    assert s["contactPerson"] == "山田 太郎"
    assert s["companyPost"] == "123-4567"
    assert s["companyAddress"] == "東京都千代田区1-1-1"
    assert s["contactTel"] == "03-1234-5678"
    assert s["contactMail"] == "info@test.example"
    assert s["name"] == "テスト堂"


def test_label_alone_then_value_lines():
    html = page("<p>販売業者</p><p>テスト商店</p><p>所在地</p><p>〒100-0001</p><p>東京都千代田区丸の内1-1</p><p>電話</p><p>090-1234-5678</p><p>メールアドレス</p><p>a@b.example</p>")
    s = shopify.parse_legal(html)
    assert s["businessKind"] == "テスト商店"
    assert s["companyPost"] == "100-0001"
    assert s["companyAddress"] == "東京都千代田区丸の内1-1"
    assert s["contactTel"] == "090-1234-5678"
    assert s["contactMail"] == "a@b.example"


def test_space_separated_and_representative():
    html = page("<p>会社名 株式会社テスト<br>代表取締役 山田太郎<br>住所 〒1000001 東京都港区1-2-3<br>TEL 03-0000-0000</p>")
    s = shopify.parse_legal(html)
    assert s["businessKind"] == "株式会社テスト"
    assert s["contactPerson"] == "山田太郎"
    assert s["companyPost"] == "100-0001"
    assert s["contactTel"] == "03-0000-0000"


def test_does_not_read_footer_or_other_sections():
    html = page("<p>販売業者: テスト商店</p><p>返品について: 返品は不可です</p>")
    s = shopify.parse_legal(html)
    assert s["businessKind"] == "テスト商店"
    assert "companyAddress" not in s
    assert "contactMail" not in s  # フッターのメールは本文の外


def test_unreadable_returns_none():
    assert shopify.parse_legal(page("<p>準備中です</p>")) is None


def test_password_page_is_closed():
    assert shopify._closed('<form action="/password" method="post"><input name="form_type" value="storefront_password"></form>')
    assert not shopify._closed(page("<p>販売業者: x</p>"))


def test_row_uses_final_host():
    row = shopify.to_sample_row("a.myshopify.com", {"businessKind": "X", "companyPost": "100-0001", "finalHost": "shop.example.jp"})
    assert row["URL"] == "https://shop.example.jp/policies/legal-notice"
    assert row["郵便番号"] == "〒100-0001"
    assert "カテゴリー" not in row


def test_unbounded_page_does_not_pick_unlabeled_email():
    filler = "<p>x</p>" * 3000
    html = page("<p>販売業者: テスト商店</p>" + filler + "<p>info@elsewhere.example</p>")
    s = shopify.parse_legal(html)
    assert s["businessKind"] == "テスト商店"
    assert "contactMail" not in s


def test_english_labels():
    html = page("<p>Company name: Test Ltd<br>Registered address: 1 High Street, London<br>Email: hello@test.example</p>")
    s = shopify.parse_legal(html)
    assert s["businessKind"] == "Test Ltd"
    assert s["companyAddress"] == "1 High Street, London"
    assert s["contactMail"] == "hello@test.example"


def _page(body: str) -> str:
    return f'<html><head><meta property="og:site_name" content="テスト店"></head><body><div class="shopify-policy__body">{body}</div></body></html>'


def test_parse_legal_label_only_multiline_values():
    html = _page("<p>販売業者</p><p>株式会社テスト</p><p>所在地</p><p>〒150-0001</p><p>東京都渋谷区神宮前1-2-3</p>"
                 "<p>電話番号</p><p>03-1234-5678</p><p>メールアドレス</p><p>info@example.com</p>")
    r = shopify.parse_legal(html)
    assert r["businessKind"] == "株式会社テスト"
    assert r["companyPost"] == "150-0001"
    assert r["companyAddress"] == "東京都渋谷区神宮前1-2-3"
    assert r["contactTel"] == "03-1234-5678"
    assert r["contactMail"] == "info@example.com"


def test_parse_legal_address_and_tel_on_one_line():
    html = _page("<p>販売業者：株式会社テスト</p><p>所在地：〒150-0001 東京都渋谷区神宮前1-2-3 TEL 03-1234-5678</p>")
    r = shopify.parse_legal(html)
    assert r["companyPost"] == "150-0001"
    assert r["companyAddress"] == "東京都渋谷区神宮前1-2-3"
    assert r["contactTel"] == "03-1234-5678"


def test_parse_legal_representative_block():
    html = _page("<p>運営統括責任者</p><p>代表取締役 山田 太郎</p><p>販売業者：株式会社テスト</p>")
    r = shopify.parse_legal(html)
    assert "山田" in r["contactPerson"]


def test_parse_legal_unlabeled_company_and_address():
    html = _page("<p>株式会社テスト</p><p>〒150-0001 東京都渋谷区神宮前1-2-3</p><p>03-1234-5678</p><p>info@example.com</p>")
    r = shopify.parse_legal(html)
    assert r["businessKind"] == "株式会社テスト"
    assert r["companyPost"] == "150-0001"
    assert r["contactTel"] == "03-1234-5678"
