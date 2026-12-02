from shoplist_crawler import base, cli, db
from conftest import FakeResponse


def law(company=None, email_html="", name="山田 太郎"):
    head = "<h3>会社名</h3><p>" + company + "</p>" if company else ""
    return f"""<html><head><title>特定商取引法に基づく表記 | サンプル堂</title></head><body>
<ul><li><a href="/law">・特定商取引法に基づく表記</a></li></ul>
<h2>特定商取引法に基づく表記</h2>
{head}<h3>事業者の名称</h3><p>{name}</p>
<h3>事業者の所在地</h3><p>〒100-0001</p><p>東京都千代田区千代田1-1</p>
<h3>事業者の連絡先</h3><p>電話 03-1111-2222 / お問い合わせはフォームから</p>
<h3>営業時間・ショップ情報など</h3><p>平日10-17時 {email_html}</p>
<h3>販売価格</h3><p>各商品ページに表示</p><h3>返品について</h3><p>未開封のみ</p></body></html>"""


def test_parse_law_with_company_name():
    s = base.parse_law(law(company="株式会社サンプル商事"))
    assert s["businessKind"] == "株式会社サンプル商事" and s["contactPerson"] == "山田 太郎"
    assert s["companyPost"] == "100-0001" and s["companyAddress"] == "東京都千代田区千代田1-1"
    assert s["contactTel"] == "03-1111-2222" and s["name"] == "サンプル堂"


def test_parse_law_without_company_name_uses_operator_name_as_business():
    s = base.parse_law(law())
    assert s["businessKind"] == "山田 太郎" and "contactPerson" not in s


def cf(email: str, key: int = 0x4A) -> str:
    return f'<a class="__cf_email__" data-cfemail="{key:02x}' + "".join(f"{ord(c) ^ key:02x}" for c in email) + '">[email&#160;protected]</a>'


def test_parse_law_decodes_cloudflare_protected_email():
    s = base.parse_law(law(email_html=cf("info@example.com")))
    assert s["contactMail"] == "info@example.com"


def test_parse_law_unreadable_page():
    assert base.parse_law("<html><body><h1>このショップは存在しません</h1></body></html>") is None


def test_to_sample_row_and_cli_fetch_export(monkeypatch, tmp_path):
    class One:
        headers = {}

        def get(self, url, params=None, timeout=None):
            r = FakeResponse(text=law(company="株式会社サンプル商事"))
            r.url = url
            return r

    path = str(tmp_path / "b.db")
    conn = db.connect(path)
    db.add_ids(conn, [("sample.thebase.in", "")])
    conn.close()
    monkeypatch.setattr(cli, "new_session", lambda: One())
    assert cli.main(["--db", path, "fetch", "--site", "base", "--delay", "0"]) == 0
    out = tmp_path / "b.csv"
    assert cli.main(["--db", path, "export", "--site", "base", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8-sig")
    assert "https://sample.thebase.in/law" in text and "株式会社サンプル商事" in text and "〒100-0001" in text
