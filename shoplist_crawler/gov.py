"""各省庁・機関が公表している行政処分・警告の一覧を集めて、caa.py と同じ形式(事業者名、処分内容、処分日…)のCSVにする。

情報源ごとに関数を分けてある(fetch_xxx)。どれも「公表されている一覧ページ・ファイルを、間隔をあけて取る」だけ。
  caa-enforcement … 消費者庁「執行状況」(景品表示法の措置命令・課徴金納付命令、特定商取引法の処分、ほか)
  ppc             … 個人情報保護委員会「報道発表」のうち、個人情報保護法に基づく行政上の対応(指導・勧告・命令)
  ccj             … 国民生活センター「悪質通販サイト情報」(PDF。偽・悪質通販サイトのドメイン。会社名ではなくドメインで店舗と照合する)
  mlit            … 国土交通省「ネガティブ情報等検索サイト」(建設業・宅建業・鉄道・船舶・航空・自動車整備ほか、事業者の分野18)、バス・タクシー・トラックの行政処分、観光庁の旅行業者等の行政処分。個人は対象外
  fsa             … 金融庁「無登録で金融商品取引業を行う者の名称等」(警告書を出した無登録業者。Excel)
"""
from __future__ import annotations

import csv
import html as htmlmod
import io
import re
import time
import unicodedata
import zipfile
import xml.etree.ElementTree as ET

GOV_FIELDS = ("情報源", "根拠法令", "事業者名", "ドメイン", "所在地", "処分内容", "違反行為", "処分日", "処分行政庁", "詳細URL")
CAA_BASE = "https://www.caa.go.jp"
FSA_BASE = "https://www.fsa.go.jp"


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def write_csv(rows: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=GOV_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def row(**kw) -> dict:
    return {k: kw.get(k, "") for k in GOV_FIELDS}


# --- 消費者庁「執行状況」 -------------------------------------------------
_ITEM = re.compile(
    r'<li>\s*<time datetime="(\d{4}-\d{2}-\d{2})">[^<]*</time>\s*<span><span class="category_[a-z]+">([^<]*)</span></span>\s*'
    r'<p class="link_arrow01"><a href="(/notice/entry/\d+/?)"[^>]*>(.*?)</a>', re.S)
_KINDS = ("措置命令", "課徴金納付命令", "行政処分", "業務停止命令", "指示", "勧告")
_SKIP = ("確約", "注意喚起", "運用状況", "執行状況について")


def parse_enforcement(page: str) -> list[dict]:
    """執行状況の年度ページから、記事の一覧 [{date, category, href, title}] を返す。"""
    return [{"date": d, "category": _text(c), "href": h, "title": _text(t)} for d, c, h, t in _ITEM.findall(page)]


def split_names(text: str) -> list[str]:
    """「A、B及びC」のような並びを、事業者名ごとに分ける。"""
    parts = re.split(r"[、,，]|及び|並びに|\n", text)
    return [p.strip(" 　") for p in parts if p.strip(" 　")]


def classify_title(item: dict) -> list[dict]:
    """執行状況の記事のタイトルから、処分を受けた事業者名ごとの行を作る。処分に関係ない記事(注意喚起など)は空。"""
    title = item["title"]
    if any(s in title for s in _SKIP) or "に対する" not in title:
        return []
    kind = next((k for k in _KINDS if k in title), "")
    if not kind:
        return []
    law = "景品表示法" if "景品表示法" in title else None
    if law is None:
        m = re.search(r"([^\s「」【】に対する]{2,20}法)(?:第\d+条.*?)?に基づく", title)
        law = m.group(1) if m else ("特定商取引法" if "行政処分" in title else "")
    head = title.split("に対する", 1)[0]
    m = re.search(r"【(.+?)】", head)
    if m:
        head = m.group(1)
    head = re.sub(r"[（(].*?[）)]", "", head).strip()
    names = [] if re.search(r"\d+社|事業者", head) else split_names(head)
    date = item["date"]
    base = dict(情報源="消費者庁 執行状況", 根拠法令=law, 処分内容=kind, 違反行為=title, 処分日=date, 処分行政庁="消費者庁", 詳細URL=CAA_BASE + item["href"])
    return [row(**{**base, "事業者名": n}) for n in names] or [row(**{**base, "事業者名": ""})]


def fetch_caa_enforcement(session, first_year: int = 2021, delay: float = 2.0, sleep=time.sleep, log=print) -> list[dict]:
    """執行状況(年度ごとのページ)を、first_year から、ページが無くなるまで取る。"""
    out: list[dict] = []
    year = first_year
    while True:
        r = session.get(f"{CAA_BASE}/notice/enforcement/{year}/", timeout=30)
        if r.status_code in (403, 404):
            break
        r.raise_for_status()
        items = parse_enforcement(r.content.decode("utf-8", "replace"))  # 文字コードの指定が無いページなので、UTF-8で読む
        got = [x for it in items for x in classify_title(it)]
        log(f"執行状況 {year}年度: 記事 {len(items)} 件 → 処分 {len(got)} 行")
        out.extend(got)
        year += 1
        sleep(delay)
    return out


# --- 金融庁「無登録業者」(Excel) ---------------------------------------------
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def read_xlsx_rows(data: bytes) -> list[list[str]]:
    """最初のシートの行を、文字列のリストで返す(標準ライブラリだけで読む)。"""
    z = zipfile.ZipFile(io.BytesIO(data))
    shared: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
            # ふりがな(rPh)は除く。直下の t と、書式つきの r の中の t だけを読む
            parts = [t.text or "" for t in si.findall("m:t", _NS)] + [t.text or "" for r in si.findall("m:r", _NS) for t in r.findall("m:t", _NS)]
            shared.append("".join(parts))
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    rows = []
    for r in ET.fromstring(z.read(sheet)).iter("{%s}row" % _NS["m"]):
        cells: dict[int, str] = {}
        for c in r.findall("m:c", _NS):
            col = 0
            for ch in re.match(r"[A-Z]+", c.get("r")).group(0):
                col = col * 26 + ord(ch) - 64
            v = c.find("m:v", _NS)
            if c.get("t") == "inlineStr":
                val = "".join(t.text or "" for t in c.iter("{%s}t" % _NS["m"]))
            elif v is None or v.text is None:
                val = ""
            else:
                val = shared[int(v.text)] if c.get("t") == "s" else v.text
            cells[col] = val
        rows.append([cells.get(i, "") for i in range(1, (max(cells) if cells else 0) + 1)])
    return rows


_FSA_FILES = (("01", "無登録業者"), ("02", "適格機関投資家等特例業務届出者"), ("03", "無登録の海外所在業者"))


def parse_fsa(rows: list[list[str]], label: str, url: str) -> list[dict]:
    out = []
    started = False
    for r in rows:
        r = r + [""] * (5 - len(r))
        if not started:
            started = r[0].startswith("商号、名称又は氏名等")
            continue
        if not r[0].strip():
            continue
        # 名称は複数(「A、B」)のことがある。サービス名ではなく商号を集めたいが、一覧にある名称を全部使う
        names = split_names(re.sub(r"[ 　]+", " ", r[0]))
        for n in names or [r[0].strip()]:
            out.append(row(情報源="金融庁 無登録業者の警告", 根拠法令="金融商品取引法", 事業者名=n, 所在地=r[1].replace("\n", " ").strip(),
                           処分内容=f"警告書の発出({label})", 違反行為=" ".join(r[2].split()), 処分日=r[4].strip(),
                           処分行政庁="金融庁・財務局", 詳細URL=url))
    return out


def fetch_fsa(session, delay: float = 2.0, sleep=time.sleep, log=print) -> list[dict]:
    out: list[dict] = []
    for no, label in _FSA_FILES:
        url = f"{FSA_BASE}/ordinary/chuui/mutouroku/{no}.xlsx"
        r = session.get(url, timeout=60)
        r.raise_for_status()
        got = parse_fsa(read_xlsx_rows(r.content), label, f"{FSA_BASE}/ordinary/chuui/mutouroku.html")
        log(f"金融庁 {label}: {len(got)} 行")
        out.extend(got)
        sleep(delay)
    return out


# --- 個人情報保護委員会 ------------------------------------------------------
PPC_BASE = "https://www.ppc.go.jp"
_PPC_ITEM = re.compile(r'<time datetime="\s*(\d{4}-\d{2}-\d{2})\s*"[^>]*>[^<]*</time><div class="news-text"><a href="(/news/press/[^"]+)"[^>]*>(.*?)</a>', re.S)


def parse_ppc(page: str) -> list[dict]:
    """個人情報保護委員会の報道発表(年度ページ)から、処分に当たる記事の行を作る。「X に対する…行政上の対応」「X への勧告」など。"""
    out = []
    for d, href, title in _PPC_ITEM.findall(page):
        title = _text(title)
        if not re.search(r"行政上の対応|勧告|命令|指導", title) or re.search(r"改善状況|運用|四半期|年次", title):
            continue
        head = re.split(r"に対する|への|に係る", title, 1)[0]
        head = re.sub(r"[（(].*?[）)]", "", head).strip()
        names = [] if re.search(r"\d+社|事業者|会社及び|保険", head) and not re.search(r"株式会社|有限会社|合同会社", head) else split_names(head)
        kind = "命令" if "命令" in title else ("勧告" if "勧告" in title else "行政上の対応(指導等)")
        base = dict(情報源="個人情報保護委員会 報道発表", 根拠法令="個人情報保護法", 処分内容=kind, 違反行為=title, 処分日=d, 処分行政庁="個人情報保護委員会", 詳細URL=PPC_BASE + href)
        out.extend(row(**{**base, "事業者名": n}) for n in (names or [""]))
    return out


def fetch_ppc(session, first_year: int = 2022, delay: float = 2.0, sleep=time.sleep, log=print) -> list[dict]:
    out: list[dict] = []
    year = first_year
    while True:
        r = session.get(f"{PPC_BASE}/news/press/{year}/", timeout=30)
        if r.status_code in (403, 404):
            break
        r.raise_for_status()
        got = parse_ppc(r.content.decode("utf-8", "replace"))
        log(f"個人情報保護委員会 {year}年度: 処分 {len(got)} 行")
        out.extend(got)
        year += 1
        sleep(delay)
    return out


# --- 国民生活センター「悪質通販サイト情報」(PDF) ----------------------------
CCJ_PDF = "https://www.kokusen.go.jp/soudan_now/pdf/online-shopping-scams.pdf"
_CCJ_URL = re.compile(r"https?://(?:www\.)?\s*(?P<dom>[A-Za-z0-9][A-Za-z0-9.\-]*)(?P<slash>/?)(?P<tail>[^\n]*)\n(?P<next>[^\n]*)")


def parse_ccj(text: str) -> list[dict]:
    """悪質通販サイト情報のPDFの文字列から、サイトごとの行を作る。
    1件は「取得日：…」の行から始まり、サイト名、URL(「https://」と「ドメイン」の欄が分かれ、ドメインが行末で折り返されることがある)、商品、区分、備考、掲載日が続く。
    折り返し: URLの行がドメインの途中で終わり(「/」も後ろの文字も無い)、次の行の先頭がドメインの残り。"""
    out = []
    for blk in text.split("取得日：")[1:]:
        m = _CCJ_URL.search(blk)
        kind = re.search(r"商品未着|商品違い|模倣品販売", blk)
        dates = re.findall(r"\d{4}/\d{1,2}/\d{1,2}", blk)
        if not (m and kind and len(dates) >= 2):
            continue
        dom = m.group("dom")
        if not m.group("slash") and not m.group("tail").strip():
            rest = re.match(r"\s*([A-Za-z0-9.\-]+)", m.group("next"))
            if rest:
                dom += rest.group(1)
        name = re.split(r"https?://", blk, 1)[0].split("\n", 1)[-1].replace("\n", "").strip()
        note = "閉鎖" if "サイト閉鎖" in blk else ""
        out.append(row(情報源="国民生活センター 悪質通販サイト情報", 根拠法令="悪質通販サイト情報", ドメイン=dom.lower().strip("."), 処分内容=kind.group(0),
                       違反行為=f"サイト名「{name}」" + (f" ({note})" if note else ""), 処分日=dates[-1],
                       処分行政庁="国民生活センター 越境消費者センター", 詳細URL=CCJ_PDF))
    return out


def fetch_ccj(session, delay: float = 2.0, sleep=time.sleep, log=print) -> list[dict]:
    import pypdf  # PDFの文字を取り出す(標準では入っていない)
    r = session.get(CCJ_PDF, timeout=90)
    r.raise_for_status()
    text = "\n".join((p.extract_text() or "") for p in pypdf.PdfReader(io.BytesIO(r.content)).pages)
    rows = parse_ccj(text)
    nums = len(re.findall(r"取得日：", text))
    log(f"国民生活センター 悪質通販サイト: {len(rows)} 件(PDF内の取得日の記載 {nums} 件)")
    if not rows:
        raise RuntimeError("悪質通販サイトを1件も読み取れませんでした(PDFの形式が変わった可能性)")
    return rows


# --- 国土交通省 ネガティブ情報等検索サイト ---------------------------------------
MLIT_URL = "https://www.mlit.go.jp/nega-inf/cgi-bin/search.cgi"
# 事業者の分野。一級建築士・建築基準適合判定資格者・構造計算適合判定資格者・不動産鑑定士・建築物調査員(個人の資格者)は、個人の処分なので集めない。
# バス・タクシー・トラックは別のシステム(fetch_mlit_jidosha)、旅行業者は観光庁のページ(fetch_mlit_travel)。fetch_mlit_all がまとめて集める。
MLIT_SECTORS = {
    "siteikakunin": "指定確認検査機関", "tourokujuutaku": "登録住宅性能評価機関", "siteikouzou": "指定構造計算適合性判定機関",
    "kensetugyousya": "建設業者", "sokuryou": "測量業者", "kensetukonsaru": "建設コンサルタント", "tisitu": "地質調査業者", "hosyou": "補償コンサルタント",
    "shimeiteishi": "指名停止", "takuti": "宅地建物取引業者", "hudousangyousya": "不動産鑑定業者", "mansyon": "マンション管理業者",
    "tintai": "賃貸住宅管理業者等", "juutaku": "住宅宿泊管理業者", "tetudou": "鉄道事業者", "senpaku": "船舶運航事業者", "koukuu": "航空運送事業者",
    "jidousyaseibi": "自動車整備事業者",
}
_MLIT_PARAMS = {"EID": "search", "start_year": "", "start_month": "", "end_year": "", "end_month": "", "agency": "", "jigyousya": "", "pref": "", "shobun": ""}
_MLIT_COLS = {"処分等年月日": "処分日", "処分年月日": "処分日", "事業者名": "事業者名", "商号又は名称": "事業者名", "被処分者名": "事業者名",
              "本社住所": "所在地", "主たる営業所の所在地": "所在地", "処分等を行った者": "処分行政庁", "処分を行った者": "処分行政庁",
              "処分等の種類": "処分内容", "処分の内容": "処分内容"}


def _jp_date(t: str) -> str:
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日", t.strip())
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else t.strip()


def parse_mlit(page: str, code: str, label: str) -> tuple[int, list[dict]]:
    """検索結果のページから (総件数, 行) を返す。表の見出しは分野ごとに違うので、見出しの文字から列を決める。"""
    m = re.search(r"検索結果：\s*(\d+)件", page)
    total = int(m.group(1)) if m else 0
    t = re.search(r'<table class="result">.*?</table>', page, re.S)
    if not t:
        return total, []
    heads = [_text(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", t.group(0), re.S)]
    out = []
    for tr in re.findall(r"<tr>\s*<td.*?</tr>", t.group(0), re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(cells) != len(heads):
            continue
        d = {"処分内容": "", "所在地": "", "処分行政庁": "", "事業者名": "", "処分日": ""}
        corp = ""
        for h, c in zip(heads, cells):
            key = _MLIT_COLS.get(h)
            if key == "事業者名":
                nm = re.search(r"<span>[（(](\d+)[）)]</span>", c)
                corp = nm.group(1) if nm else ""
                d[key] = _text(re.sub(r"<span>.*?</span>", "", c))
            elif key:
                d[key] = _text(c)
        link = re.search(r'href="(search\.cgi\?[^"]+)"', tr)
        url = MLIT_URL.rsplit("/", 1)[0] + "/" + htmlmod.unescape(link.group(1)) if link else MLIT_URL + f"?jigyoubunya={code}"
        out.append(row(情報源=f"国土交通省 ネガティブ情報等検索サイト({label})", 根拠法令=f"国土交通省所管法令({label})", 事業者名=d["事業者名"], 所在地=d["所在地"],
                       処分内容=d["処分内容"], 違反行為=(f"法人番号 {corp}" if corp else ""), 処分日=_jp_date(d["処分日"]),
                       処分行政庁=d["処分行政庁"] or "国土交通省", 詳細URL=url))
    return total, out


def fetch_mlit(session, delay: float = 1.5, sleep=time.sleep, log=print) -> list[dict]:
    """分野ごとに、全件(10件ずつのページ)を取る。件数が合わない分野があればエラー。"""
    out: list[dict] = []
    for code, label in MLIT_SECTORS.items():
        r = session.post(MLIT_URL, data={"jigyoubunya": code, **_MLIT_PARAMS}, timeout=90)
        r.raise_for_status()
        total, rows = parse_mlit(r.content.decode("utf-8", "replace"), code, label)
        page = 1
        while len(rows) < total:
            page += 1
            sleep(delay)
            r = session.get(MLIT_URL, params={"jigyoubunya": code, **_MLIT_PARAMS, "page": page}, timeout=90)
            r.raise_for_status()
            _, more = parse_mlit(r.content.decode("utf-8", "replace"), code, label)
            if not more:
                break
            rows.extend(more)
        if len(rows) != total:
            raise RuntimeError(f"国土交通省 {label}: 件数が合いません(表示 {total} 件 / 取得 {len(rows)} 件)")
        log(f"国土交通省 {label}: {total} 件")
        out.extend(rows)
        sleep(delay)
    return out


# --- 国土交通省: バス・タクシー・トラック(自動車運送事業者の行政処分。別システム。EUC-JP) ---------
MLIT_JIDOSHA = "https://www.mlit.go.jp/jidosha/anzen/03punishment/cgi-bin/"
_JIDOSHA_MODES = {"1": "一般貨物", "5": "軽貨物", "2": "タクシー", "3": "乗合バス", "4": "貸切バス"}


def _wareki(t: str) -> str:
    """「令和3年11月1日」「R8.7.8」のような日付を、2021-11-01 の形にする。"""
    t = unicodedata.normalize("NFKC", t or "").strip()
    m = re.match(r"(令和|平成|[RH])\.?\s*(\d+)[年.]\s*(\d+)[月.]\s*(\d+)", t)
    if not m:
        return t
    base = 2018 if m.group(1) in ("令和", "R") else 1988
    return f"{base + int(m.group(2))}-{int(m.group(3)):02d}-{int(m.group(4)):02d}"


def parse_jidosha(page: str, label: str) -> list[dict]:
    """自動車運送事業者の処分一覧。事業者名の欄は「会社名(法人番号…)代表者○○」。法人番号の無い行は個人(個人タクシー・軽貨物の個人事業主など)なので集めない。代表者の名前も集めない。"""
    out = []
    for tr in re.findall(r"<tr><td class=\"textCenter\">.*?</tr>", page, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(cells) < 6:
            continue
        name_cell = unicodedata.normalize("NFKC", _text(cells[2]))
        m = re.match(r"(.+?)\s*[（(]法人番号\s*(\d+)\s*[）)]", name_cell)
        if not m:
            continue
        link = re.search(r'href="(details\.cgi\?[^"]+)"', cells[0])
        out.append(row(情報源=f"国土交通省 自動車運送事業者の行政処分({label})", 根拠法令=f"国土交通省所管法令({label})", 事業者名=m.group(1).strip(), 所在地=_text(cells[3]),
                       処分内容="行政処分", 違反行為=f"法人番号 {m.group(2)} 違反点数 事業者{_text(cells[4])}/営業所{_text(cells[5])}", 処分日=_wareki(_text(cells[1])),
                       処分行政庁="国土交通省(運輸局等)", 詳細URL=MLIT_JIDOSHA + (htmlmod.unescape(link.group(1)) if link else "search.cgi")))
    return out


def fetch_mlit_jidosha(session, delay: float = 1.5, sleep=time.sleep, log=print) -> list[dict]:
    out: list[dict] = []
    for mode, label in _JIDOSHA_MODES.items():
        r = session.post(MLIT_JIDOSHA + "list.cgi", data={"mode": mode, "year": "0", "month": "0", "day": "0", "ken": "0", "rui": "0", "tensu": "0", "gyosya": "", "Submit": "検索"}, timeout=120)
        r.raise_for_status()
        page = r.content.decode("euc-jp", "replace")
        total = re.search(r'class="total">(\d+)</strong>', page)
        got = parse_jidosha(page, label)
        if not total:
            raise RuntimeError(f"国土交通省 {label}: 結果の表を読み取れません(ページの形式が変わった可能性)")
        log(f"国土交通省 {label}: 表示 {total.group(1)} 件のうち法人 {len(got)} 件")
        out.extend(got)
        sleep(delay)
    return out


# --- 観光庁: 旅行業者等に対する行政処分情報(Excel) -----------------------------
KANKO_PAGE = "https://www.mlit.go.jp/kankocho/page06_000172.html"


def _excel_date(v: str) -> str:
    """Excelの日付(1900年からの日数)を 2026-07-08 の形にする。日付でなければそのまま。"""
    import datetime
    try:
        return (datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(v)))).isoformat()
    except (ValueError, OverflowError):
        return _wareki(v)


def parse_travel(rows: list[list[str]], url: str) -> list[dict]:
    out = []
    head = None
    for r in rows:
        if head is None:
            if "事業者名" in r and "処分日" in r:
                head = {h.strip(): i for i, h in enumerate(r)}
            continue
        g = lambda k: (r[head[k]].strip() if k in head and head[k] < len(r) else "")
        if not g("事業者名"):
            continue
        addr = re.sub(r"\s+", "", g("営業所住所"))
        agency = g("行政庁")
        if not re.match(r".{2,3}?[都道府県]", addr) and re.search(r"[都道府県]$", agency):  # 「大阪市中央区…」のように県名が無いものは、処分した行政庁(府県)を補う
            addr = agency + addr
        period = " ".join(g("期間").split())
        period = _excel_date(period) if period.isdigit() else period
        what = " ".join(g("違反行為の概要").split())
        out.append(row(情報源="観光庁 旅行業者等に対する行政処分情報", 根拠法令="旅行業法", 事業者名=" ".join(g("事業者名").split()), 所在地=addr,
                       処分内容=" ".join(g("処分内容").split()), 違反行為=(f"期間 {period} / " if period and period != "-" else "") + what,
                       処分日=_excel_date(g("処分日")), 処分行政庁=agency, 詳細URL=url))
    return out


def fetch_mlit_travel(session, delay: float = 1.5, sleep=time.sleep, log=print) -> list[dict]:
    r = session.get(KANKO_PAGE, timeout=60)
    r.raise_for_status()
    page = r.content.decode("utf-8", "replace")
    m = re.search(r'href="([^"]+\.xlsx)"[^>]*>(?:\s*<[^>]+>)*\s*旅行業者等に対する行政処分情報', page)
    if not m:
        raise RuntimeError("観光庁: 行政処分情報のExcelへのリンクが見つかりません(ページの形式が変わった可能性)")
    url = "https://www.mlit.go.jp" + m.group(1) if m.group(1).startswith("/") else m.group(1)
    sleep(delay)
    r = session.get(url, timeout=60)
    r.raise_for_status()
    got = parse_travel(read_xlsx_rows(r.content), url)
    log(f"観光庁 旅行業者等: {len(got)} 件")
    return got


def fetch_mlit_all(session, delay: float = 1.5, sleep=time.sleep, log=print) -> list[dict]:
    """国土交通省・観光庁の処分情報をまとめて集める(ネガティブ情報等検索サイトの18分野 + バス・タクシー・トラック + 旅行業者)。"""
    return fetch_mlit(session, delay, sleep, log) + fetch_mlit_jidosha(session, delay, sleep, log) + fetch_mlit_travel(session, delay, sleep, log)


SOURCES = {"caa-enforcement": fetch_caa_enforcement, "fsa": fetch_fsa, "ppc": fetch_ppc, "ccj": fetch_ccj, "mlit": fetch_mlit_all}
# gov-fetch で情報源を指定しないとき(毎週)に集めるもの。mlit は件数が多く(約4,000件・数百ページ)時間がかかるので、月1回の mlit.yml で別に集める
DEFAULT_SOURCES = ("caa-enforcement", "fsa", "ppc", "ccj")
