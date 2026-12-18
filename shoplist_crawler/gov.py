"""各省庁・機関が公表している行政処分・警告の一覧を集めて、caa.py と同じ形式(事業者名、処分内容、処分日…)のCSVにする。

情報源ごとに関数を分けてある(fetch_xxx)。どれも「公表されている一覧ページ・ファイルを、間隔をあけて取る」だけ。
  caa-enforcement … 消費者庁「執行状況」(景品表示法の措置命令・課徴金納付命令、特定商取引法の処分、ほか)
  ppc             … 個人情報保護委員会「報道発表」のうち、個人情報保護法に基づく行政上の対応(指導・勧告・命令)
  ccj             … 国民生活センター「悪質通販サイト情報」(PDF。偽・悪質通販サイトのドメイン。会社名ではなくドメインで店舗と照合する)
  fsa             … 金融庁「無登録で金融商品取引業を行う者の名称等」(警告書を出した無登録業者。Excel)
"""
from __future__ import annotations

import csv
import html as htmlmod
import io
import re
import time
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
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"])))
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


SOURCES = {"caa-enforcement": fetch_caa_enforcement, "fsa": fetch_fsa, "ppc": fetch_ppc, "ccj": fetch_ccj}
