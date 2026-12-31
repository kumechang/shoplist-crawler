from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time

import requests
from urllib.parse import urlsplit

from . import caa, gbiz, gov, rakuten, shopify, wix, anamall, api, aupay, base, categories, colorme, db, info, partition, probe
from .http import new_session


def _read_lines(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]


def cmd_collect(args) -> int:
    appid = args.appid or os.environ.get("YAHOO_APP_ID")
    if not appid:
        print("エラー: Yahoo!デベロッパーネットワークのClient ID(appid)を --appid か環境変数 YAHOO_APP_ID で渡してください", file=sys.stderr)
        return 2
    queries = list(args.query or [])
    if args.queries_file:
        queries += _read_lines(args.queries_file)
    if not queries:
        print("エラー: -q か --queries-file でキーワードを指定してください", file=sys.stderr)
        return 2
    sorts = api.SORTS if args.all_sorts else (args.sort,)

    conn = db.connect(args.db)
    session = new_session()
    failures = 0
    for q in queries:
        for sort in sorts:
            found: list[tuple[str, str]] = []
            try:
                for item in api.iter_sellers(session, appid, q, sort=sort, delay=args.delay):
                    found.append(item)
            except api.ApiError as e:
                # ここまでに集めた分は捨てずに保存する
                new = db.add_ids(conn, found)
                print(f"[{q} {sort}] APIエラー: {e} (それまでの新規 {new} 件は保存)", file=sys.stderr)
                failures += 1
                if e.status == 429:
                    print("回数制限(429)に達したため中断します。集めた分は保存済みです。時間を置いて再実行してください", file=sys.stderr)
                    print(db.counts(conn))
                    return 3
                if e.status in (401, 403) or failures >= 3:
                    print("認証エラー、または連続失敗のため中断します", file=sys.stderr)
                    return 1
                continue
            failures = 0
            new = db.add_ids(conn, found)
            print(f"[{q} {sort}] 店舗 {len(set(s for s, _ in found))} 件中 新規 {new} 件", flush=True)
            time.sleep(args.delay)
    print(db.counts(conn))
    return 0


def cmd_collect_categories(args) -> int:
    appid = args.appid or os.environ.get("YAHOO_APP_ID")
    if not appid:
        print("エラー: Client ID(appid)を --appid か環境変数 YAHOO_APP_ID で渡してください", file=sys.stderr)
        return 2
    conn = db.connect(args.db)
    session = new_session()
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None
    if args.done_file and os.path.exists(args.done_file):
        os.remove(args.done_file)  # 今回の実行で最後まで終わったときだけ、あとで作り直す

    try:
        targets = categories.resolve_targets(
            conn, session, appid, args.root_id, depth=args.depth, delay=args.delay, log=lambda m: print(m, flush=True)
        )
    except api.ApiError as e:
        print(f"カテゴリ一覧の取得に失敗: {e}", file=sys.stderr)
        return 3 if e.status == 429 else 1
    print(f"対象カテゴリ {len(targets)} 件 (root={args.root_id}, {args.depth}階層目まで)", flush=True)
    if args.shard:  # 並列に動かすとき: 「番号/全体の数」(例: 1/3)で、カテゴリーを分担する(順番に割り振る)
        try:
            idx, total_shards = (int(x) for x in args.shard.split("/"))
            assert 0 <= idx < total_shards
        except (ValueError, AssertionError):
            print(f"エラー: --shard は「番号/全体の数」(例: 0/3。番号は0から)で指定してください: {args.shard}", file=sys.stderr)
            return 2
        targets = targets[idx::total_shards]
        print(f"このシャード({args.shard})の担当: {len(targets)} 件", flush=True)
    if args.list_only:
        for t in targets:
            print(f"{t.category_id}\t{t.depth}\t{t.name}")
        return 0
    if args.estimate:
        return _estimate(session, appid, targets, args)

    crawler = partition.Crawler(
        conn, session, appid, sort=args.sort, page_size=args.page_size, delay=args.delay,
        deadline=deadline, recrawl_days=args.recrawl_days or None, log=lambda m: print(m, flush=True),
        split_items=args.split_items, split_sorts=tuple(x for x in re.split(r"[,\s]+", args.split_sorts) if x in api.SORTS),
    )
    try:
        levels = partition.PASS_LEVELS[: args.max_pass] if args.max_pass else partition.PASS_LEVELS
        for n, level in enumerate(levels, 1):
            crawler.max_level, crawler.deferred = level, 0
            crawler.split_active = n >= args.split_from_pass  # 並び順の追加・件数の増加は、このパス以降だけ
            scope = "無制限(最後まで)" if level is None else f"{level}段階目まで"
            print(f"=== パス {n}/{len(partition.PASS_LEVELS)}: 価格帯の分割は{scope} ===", flush=True)
            for i, t in enumerate(targets, 1):
                crawler.crawl(t)
            if crawler.deferred == 0:
                break  # 見送った価格帯がなければ、これで全部終わり
    except partition.Deadline:
        print(f"時間切れのため中断します(進捗は保存済み。次回は続きから再開します)。今回の新規店舗 {crawler.new_sellers} 件")
        print(db.counts(conn))
        return 0
    except api.ApiError as e:
        print(f"APIエラー: {e} (ここまでの分は保存済み。再実行すると続きから再開します)", file=sys.stderr)
        print(db.counts(conn))
        if e.status == 429:
            print("回数制限(429)に達したため中断します。時間を置いて再実行してください", file=sys.stderr)
            return 3
        return 1
    if args.done_file:
        with open(args.done_file, "w", encoding="utf-8") as f:
            f.write("done\n")
    if crawler.split_sorts:
        print(f"並び順の追加({','.join(crawler.split_sorts)})で増えた店舗: {crawler.split_bonus} 件 / 今回の新規店舗 {crawler.new_sellers} 件")
    if len(levels) < len(partition.PASS_LEVELS) and crawler.deferred:
        print(f"パス{len(levels)}までの検索が完了しました(--max-pass {args.max_pass})。細かい価格帯 {crawler.deferred} 件は見送り。"
              f"今回の新規店舗 {crawler.new_sellers} 件。細かく取るときは --max-pass を増やす(0=最後まで)")
    else:
        print(f"全カテゴリの検索が完了しました。今回の新規店舗 {crawler.new_sellers} 件 (同価格の商品が多く並び順で補った価格帯: {crawler.saturated})")
    print(db.counts(conn))
    return 0


def _estimate(session, appid, targets, args) -> int:
    """各カテゴリーの商品件数を1リクエストずつ調べて、必要なリクエスト数・時間を見積もる。"""
    total_items = 0
    for i, t in enumerate(targets, 1):
        try:
            total = next(api.iter_pages(session, appid, genre_category_id=t.category_id, page_size=1, delay=args.delay))[0]
        except api.ApiError as e:
            print(f"APIエラー: {e}", file=sys.stderr)
            return 3 if e.status == 429 else 1
        total_items += total
        print(f"[{i}/{len(targets)}] {t.name}: {total:,} 件", flush=True)
        time.sleep(args.delay)
    pages = -(-total_items // args.page_size)
    requests_n = int(pages * 1.1)  # 価格帯の分割に使う調査リクエスト分を1割と見込む
    hours = requests_n * (args.delay + 0.3) / 3600  # 0.3秒は通信時間の目安
    print(f"\n商品 合計 約{total_items:,} 件 → 必要なリクエスト 約{requests_n:,} 回 → 約{hours:,.1f} 時間 (間隔 {args.delay} 秒)")
    print("(1日に動かせる時間で割ると、必要な日数の目安になります)")
    return 0


def cmd_add_ids(args) -> int:
    ids = list(args.ids or [])
    if args.file:
        ids += _read_lines(args.file)
    conn = db.connect(args.db)
    new = db.add_ids(conn, [(i, "") for i in ids])
    print(f"新規 {new} 件を追加")
    return 0


MAX_CONSECUTIVE_ERRORS_INDEX = 8  # Common Crawl の索引が、続けて失敗したら止める
MAX_CONSECUTIVE_ERRORS = 20


def _run_fetch_loop(conn, targets: list[str], save, delay: float, fetch=None) -> int:
    """店舗ごとに会社概要ページを取得して save(...) で保存する。fetch / refresh の共通処理。

    Ctrl-C(や timeout -s INT)で止めても取得済み分は保存済み。エラーが続く場合(ブロックやページ構造の変更)は、
    叩き続けないよう途中で止める。
    """
    session = new_session()
    errors = 0
    try:
        for i, sid in enumerate(targets, 1):
            r = (fetch or info.fetch_info)(session, sid)
            label = save(conn, sid, r)
            detail = f" {r.error}" if r.error else ""
            print(f"[{i}/{len(targets)}] {sid}: {label}{detail}", flush=True)
            if r.fatal:
                print("アクセス制限を検出したため、この回の取得を止めます(回避はしません。時間をおいて再実行してください)", file=sys.stderr)
                return 3
            if r.status == "error" and not r.layout:
                errors += 1  # 通信・アクセス制限などのエラー
            elif not r.layout:
                errors = 0  # (店舗ごとの書式の違いで読めなかった場合は、連続エラーに数えない)
            if errors >= MAX_CONSECUTIVE_ERRORS:
                print(f"エラーが{errors}回続いたため中断します(アクセス制限やページ構造の変更の可能性)", file=sys.stderr)
                return 1
            time.sleep(delay + random.random() * delay * 0.5)
    except KeyboardInterrupt:
        print("\n中断しました(取得済み分は保存済み。再度実行すると続きから再開します)")
    return 0


def _save_new(conn, sid, r) -> str:
    db.save_result(conn, sid, r.status, r.seller, r.error)
    return r.status


def _save_refresh(conn, sid, r) -> str:
    return db.save_refresh(conn, sid, r.status, r.seller, r.error)


def _site(args):
    """--site に応じた (取得関数, 既定のアクセス間隔, CSVの行を作る関数) を返す。"""
    site = getattr(args, "site", "yahoo")
    if site == "anamall":
        return anamall.fetch_guide, anamall.DEFAULT_DELAY, anamall.to_sample_row
    if site == "aupay":
        return aupay.fetch_kmem, aupay.DEFAULT_DELAY, aupay.to_sample_row
    if site == "rakuten":
        return rakuten.fetch_info, rakuten.DEFAULT_DELAY, rakuten.to_sample_row
    if site == "colorme":
        return colorme.fetch_info, colorme.DEFAULT_DELAY_FETCH, colorme.to_sample_row
    if site == "base":
        return base.fetch_info, base.DEFAULT_DELAY_FETCH, base.to_sample_row
    if site == "wix":
        return wix.fetch_info, wix.DEFAULT_DELAY_FETCH, wix.to_sample_row
    if site == "shopify":
        return shopify.fetch_info, shopify.DEFAULT_DELAY_FETCH, shopify.to_sample_row
    return None, 2.0, None


def cmd_anamall_discover(args) -> int:
    """ANA Mall のショップ一覧(1ページ)から店舗コードを集める。"""
    conn = db.connect(args.db)
    try:
        shops = anamall.fetch_shop_list(new_session())
    except RuntimeError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    new = db.add_ids(conn, [(code, name) for code, name, _ in shops])
    db.add_seller_categories(conn, [(code, cat) for code, _, cat in shops if cat])
    print(f"ショップ一覧 {len(shops)} 店舗 / 新規 {new} 店舗")
    print(db.counts(conn))
    return 0


def cmd_aupay_discover(args) -> int:
    """au PAY マーケットの店舗を、店舗名検索で集める。1文字の検索語から始め、見つかった店舗名の文字を足していく。"""
    conn = db.connect(args.db)
    session = new_session()
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None
    if args.done_file and os.path.exists(args.done_file):
        os.remove(args.done_file)
    seeds = [q for q in (aupay.usable_query(c) for c in aupay.SEEDS) if q]
    db.add_queries(conn, aupay.SITE, seeds, seed=True)
    new_total, pages = 0, 0
    while True:
        if deadline and time.monotonic() > deadline:
            print(f"時間切れのため中断します(進捗は保存済み)。今回の新規店舗 {new_total} 件 / 検索 {pages} ページ")
            q_total, q_done = db.query_progress(conn, aupay.SITE)
            print(f"検索語 {q_done}/{q_total} 完了 / {db.counts(conn)}")
            return 0
        nxt = db.next_query(conn, aupay.SITE, args.recrawl_days or None)
        if nxt is None:
            break
        query, total, pages_done = nxt
        page = pages_done + 1
        try:
            total, shops = aupay.search_page(session, query, page)
        except aupay.SearchError as e:
            print(f"検索「{query}」{page}ページ目でエラー: {e}", file=sys.stderr)
            return 3 if e.status in (403, 429, 503) else 1
        except Exception as e:  # 通信エラーなど
            print(f"検索「{query}」{page}ページ目で通信エラー: {type(e).__name__}", file=sys.stderr)
            return 1
        pages += 1
        new = db.add_ids(conn, shops)
        new_total += new
        db.bump_queries(conn, aupay.SITE, aupay.query_chars(n for _, n in shops))
        done = not shops or page * aupay.PAGE_SIZE >= total  # 最後のページ(または結果が空)なら、この検索語は完了
        db.save_query(conn, aupay.SITE, query, total, page, done)
        if page == 1 or done:
            print(f"「{query}」{page}ページ目 全{total}件 新規{new}{' 完了' if done else ''}", flush=True)
        time.sleep(args.delay)
    if args.done_file:
        with open(args.done_file, "w", encoding="utf-8") as f:
            f.write("done\n")
    q_total, q_done = db.query_progress(conn, aupay.SITE)
    print(f"全検索語({q_total})の検索が完了しました。今回の新規店舗 {new_total} 件")
    print(db.counts(conn))
    return 0


def cmd_rakuten_discover(args) -> int:
    """楽天市場のジャンルページ(/category/<ID>/)から店舗IDを集める。入口ジャンルのページに出る下位ジャンルも、検索語に足す。"""
    conn = db.connect(args.db)
    session = new_session()
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None
    if args.done_file and os.path.exists(args.done_file):
        os.remove(args.done_file)
    seeds = list(rakuten.SEED_GENRES) + list(args.genre or [])
    if args.genre_index:  # 楽天全体のジャンルを入口にする(ジャンル一覧ページ1枚)
        try:
            index_ids, index_labels = rakuten.genre_index_full(session)
            seeds += index_ids
            db.set_genre_labels(conn, index_labels, overwrite=True)
            print(f"ジャンル一覧: {len(index_ids)} ジャンル / 名前を読めたもの {len(index_labels)}")
        except rakuten.DiscoverError as e:
            print(f"ジャンル一覧でエラー: {e}", file=sys.stderr)
            return 3 if e.status in (403, 429, 503) else 1
        except Exception as e:
            print(f"ジャンル一覧で通信エラー: {type(e).__name__}", file=sys.stderr)
            return 1
        time.sleep(args.delay)
    seeds = list(dict.fromkeys(seeds))
    db.add_queries(conn, rakuten.SITE, seeds, seed=True)
    # ジャンルの付け直し(--relabel): すべてのジャンルのページを見直して、店舗にジャンル(カテゴリー)を付ける。
    # 状態は meta の rakuten_relabel(running / done)。running の間は、次の実行(--relabel なし)でも続きから進める
    relabel = db.get_meta(conn, "rakuten_relabel")
    if args.relabel and relabel != "running":
        conn.execute("UPDATE search_queries SET done_at=NULL, pages_done=0 WHERE site=?", (rakuten.SITE,))
        conn.commit()
        db.set_meta(conn, "rakuten_relabel", "running")
        db.set_meta(conn, "rakuten_discover_stopped", None)
        relabel = "running"
        print("ジャンルの付け直しを始めます(すべてのジャンルのページをもう一度見ます)")
    relabeling = relabel == "running"
    # 前に「新規店舗が少なくなった」ので止めていて、まだ recrawl 日数が経っていなければ、ジャンルの確認は飛ばす
    stopped = db.get_meta(conn, "rakuten_discover_stopped")
    if stopped and not relabeling:
        # 値は「日時|そのときの判定ジャンル数|基準の件数」(以前の記録は、日時だけ=50・3件)
        when, window, threshold = (stopped.split("|") + ["", ""])[:3]
        if (args.min_new and args.recrawl_days and when >= db._cutoff(args.recrawl_days) and not args.reexpand
                and int(window or 50) >= args.stop_window and float(threshold or 3) <= args.min_new):
            print(f"ジャンルの確認は、{when[:10]} に新規店舗が少なくなって止めています({args.recrawl_days:g}日後に、また確認します)")
            if args.done_file:
                with open(args.done_file, "w", encoding="utf-8") as f:
                    f.write("done\n")
            return 0
        db.set_meta(conn, "rakuten_discover_stopped", None)
        db.set_meta(conn, "rakuten_recent_new", None)
    # ジャンル数の上限を上げたとき、前の上限で下位ジャンルが入りきらなかったなら、入口ジャンルを1回だけ見直す
    previous_cap = int(db.get_meta(conn, "rakuten_max_genres") or 3000)
    if args.max_genres > previous_cap:
        if db.query_progress(conn, rakuten.SITE)[0] >= previous_cap:
            print(f"ジャンル数の上限を {previous_cap} から {args.max_genres} に上げたので、入りきらなかった下位ジャンルを足し直します")
            args.reexpand = True
        db.set_meta(conn, "rakuten_max_genres", str(args.max_genres))
    if args.reexpand:  # 入口ジャンルをもう一度見て、下位ジャンルを(上限まで)足し直す
        conn.execute("UPDATE search_queries SET done_at=NULL, pages_done=0 WHERE site=? AND seed=1", (rakuten.SITE,))
        conn.commit()
    seed_set = set(seeds)
    new_total, pages = 0, 0
    # 直近の下位ジャンルごとの新規店舗数(止める判断用。実行をまたいで引き継ぐ。入口ジャンルは数えない)
    recent = [int(n) for n in (db.get_meta(conn, "rakuten_recent_new") or "").split(",") if n][-args.stop_window:]
    while True:
        if deadline and time.monotonic() > deadline:
            print(f"時間切れのため中断します(進捗は保存済み)。今回の新規店舗 {new_total} 件 / {pages} ジャンル")
            return 0
        if args.min_new and not relabeling and len(recent) >= args.stop_window:
            avg = sum(recent[-args.stop_window:]) / args.stop_window
            if avg < args.min_new:
                db.set_meta(conn, "rakuten_discover_stopped", f"{db.now_iso()}|{args.stop_window}|{args.min_new:g}")
                print(f"直近{args.stop_window}ジャンルの新規店舗が平均 {avg:.1f} 件(基準 {args.min_new:g} 件未満)になったので、ジャンルの確認を止めます。今回の新規店舗 {new_total} 件 / {pages} ジャンル")
                if args.done_file:
                    with open(args.done_file, "w", encoding="utf-8") as f:
                        f.write("done\n")
                print(db.counts(conn))
                return 0
        nxt = db.next_query(conn, rakuten.SITE, args.recrawl_days or None)
        if nxt is None:
            break
        genre = nxt[0]
        try:
            shops, genres, page_label = rakuten.genre_page_full(session, genre)
        except rakuten.DiscoverError as e:
            print(f"ジャンル {genre} でエラー: {e}", file=sys.stderr)
            return 3 if e.status in (403, 429, 503) else 1
        except Exception as e:  # 通信エラーなど
            print(f"ジャンル {genre} で通信エラー: {type(e).__name__}", file=sys.stderr)
            return 1
        pages += 1
        new = db.add_ids(conn, [(s, "") for s in shops])
        new_total += new
        # 店舗にジャンル(カテゴリー)を付ける。名前は一覧ページから。一覧に無いジャンルは、ページのタイトルか、見つけた親のジャンルの名前
        label = db.get_genre_label(conn, genre)
        if not label and page_label:
            label = page_label
            db.set_genre_labels(conn, {genre: label})
        if label and shops:
            db.add_seller_categories(conn, [(sid, label) for sid in shops])
        if label and genre in seed_set:  # 入口の下位のジャンル(一覧に無いもの)は、親と同じ名前にする
            db.set_genre_labels(conn, {g: label for g in genres if g not in seed_set})
        if genre not in seed_set:
            recent = (recent + [new])[-args.stop_window:]
            db.set_meta(conn, "rakuten_recent_new", ",".join(map(str, recent)))
        added = 0
        if genre in seed_set:  # 入口ジャンルの下位だけ足す(さらに下へは広げない)
            total_genres, _ = db.query_progress(conn, rakuten.SITE)
            room = max(args.max_genres - total_genres, 0)
            fresh = [g for g in genres if g not in seed_set][:room]
            db.add_queries(conn, rakuten.SITE, fresh)
            added = len(fresh)
        db.save_query(conn, rakuten.SITE, genre, len(shops), 1, True)
        print(f"ジャンル {genre}: 店舗 {len(shops)} / 新規 {new} / 下位ジャンル追加 {added}", flush=True)
        time.sleep(args.delay + random.random() * args.delay * 0.5)
    if relabeling:
        db.set_meta(conn, "rakuten_relabel", "done")
        print("ジャンルの付け直しが完了しました")
    if args.done_file:
        with open(args.done_file, "w", encoding="utf-8") as f:
            f.write("done\n")
    q_total, q_done = db.query_progress(conn, rakuten.SITE)
    print(f"全ジャンル({q_total})の確認が完了しました。今回の新規店舗 {new_total} 件")
    print(db.counts(conn))
    return 0


def cmd_colorme_discover(args) -> int:
    """カラーミーショップの店舗(<名前>.shop-pro.jp)の一覧を、Common Crawl の索引から集める。"""
    return _cc_discover(args, [colorme.PATTERN], colorme.host_of)


def cmd_base_discover(args) -> int:
    """BASEの店舗(<名前>.thebase.in)の一覧を、Common Crawl の索引から集める。"""
    return _cc_discover(args, list(base.PATTERNS), base.host_of)


def cmd_shopify_discover(args) -> int:
    """Shopifyの店舗(<名前>.myshopify.com)の一覧を、Common Crawl の索引から集める(言語は絞らない)。"""
    return _cc_discover(args, [shopify.PATTERN], shopify.host_of)


def cmd_wix_discover(args) -> int:
    """Wixの無料ドメインのサイト(ホスト名/サイト名)の一覧を、Common Crawl の索引から集める。既定では、日本語のページがあるものだけ。"""
    return _cc_discover(args, list(wix.PATTERNS), wix.site_of)


def _cc_discover(args, patterns: list[str], host_fn) -> int:
    """Common Crawl の索引に パターン(例: *.shop-pro.jp。複数なら、クロールごとに順に)を問い合わせ、ホスト名を集めて sellers に追加する。"""
    conn = db.connect(args.db)
    session = new_session()
    extra = {"filter": args.filter} if getattr(args, "filter", "") else None  # 索引への追加の条件(例: 日本語のページだけ)
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None
    if args.done_file and os.path.exists(args.done_file):
        os.remove(args.done_file)
    try:
        crawls = colorme.list_crawls(session)
    except colorme.IndexError_ as e:
        print(f"エラー: クロールの一覧を取得できません: {e}", file=sys.stderr)
        return 3 if e.status in (403, 429, 503) else 1
    crawls = crawls[: args.crawls]
    print(f"対象のクロール {len(crawls)} 件: " + ", ".join(c for c, _ in crawls))
    new_total, requests_made, failed_pages, consecutive_failures = 0, 0, 0, 0
    for crawl_id, cdx_api in crawls:
        for idx, pattern in enumerate(patterns):
            tag = crawl_id if idx == 0 else f"{crawl_id} {pattern}"
            key_pattern = None if idx == 0 else pattern  # 最初のパターンのキーは、これまでと同じ(進捗を引き継ぐ)
            try:
                pages_key = colorme.unit(crawl_id, "pages", key_pattern)
                if db.unit_state(conn, pages_key) is None:
                    n_pages = colorme.num_pages(session, cdx_api, pattern, extra)
                    requests_made += 1
                    db.set_unit(conn, pages_key, "done", n_pages)
                    time.sleep(args.delay)
                else:
                    n_pages = conn.execute("SELECT total FROM crawl_units WHERE unit=?", (pages_key,)).fetchone()[0] or 0
                crawl_new = 0
                for page in range(n_pages):
                    if db.unit_state(conn, colorme.unit(crawl_id, page, key_pattern)) == "done":
                        continue
                    if deadline and time.monotonic() > deadline:
                        print(f"時間切れのため中断します(進捗は保存済み)。今回の新規ホスト {new_total} 件 / 索引へのアクセス {requests_made} 回")
                        print(db.counts(conn))
                        return 0
                    try:
                        hosts = {h for h in map(host_fn, colorme.fetch_page(session, cdx_api, page, pattern, extra)) if h}
                    except colorme.IndexError_ as e:
                        if e.status in (403, 429, 503):  # アクセス制限の可能性 → 叩き続けずに止める
                            raise
                        # 500/502/504 や通信エラー: そのページだけ飛ばす(完了にしない=次の実行でやり直す)。続くようなら止める
                        failed_pages += 1
                        consecutive_failures += 1
                        print(f"{tag}: {page + 1}ページ目を取得できませんでした({e})。飛ばします(次の実行でやり直し)", file=sys.stderr, flush=True)
                        if consecutive_failures >= MAX_CONSECUTIVE_ERRORS_INDEX:
                            print(f"索引のエラーが{consecutive_failures}ページ続いたため中断します(進捗は保存済み)", file=sys.stderr)
                            return 1
                        time.sleep(args.delay)
                        continue
                    consecutive_failures = 0
                    requests_made += 1
                    new = db.add_ids(conn, [(h, "") for h in sorted(hosts)])
                    db.set_unit(conn, colorme.unit(crawl_id, page, key_pattern), "done", len(hosts))
                    crawl_new += new
                    new_total += new
                    if page % 10 == 0 or page == n_pages - 1:
                        print(f"{tag}: {page + 1}/{n_pages} ページ / このクロールの新規 {crawl_new}", flush=True)
                    time.sleep(args.delay)
                print(f"{tag}: 完了(全{n_pages}ページ / 新規 {crawl_new})", flush=True)
            except colorme.IndexError_ as e:
                if e.status in (403, 429, 503):  # アクセス制限の可能性 → 叩き続けずに止める
                    print(f"{tag}: エラー: {e}(進捗は保存済み。後で再実行すると続きから)", file=sys.stderr)
                    return 3
                # ページ数の確認の失敗など(HTTP 400/500/504、通信エラー): このパターンは飛ばして、次へ。完了にしないので、次の実行でやり直す
                failed_pages += 1
                consecutive_failures += 1
                print(f"{tag}: 取得できませんでした({e})。飛ばします(次の実行でやり直し)", file=sys.stderr, flush=True)
                if consecutive_failures >= MAX_CONSECUTIVE_ERRORS_INDEX:
                    print(f"索引のエラーが{consecutive_failures}回続いたため中断します(進捗は保存済み)", file=sys.stderr)
                    return 1
    if failed_pages:
        print(f"{failed_pages} ページを取得できませんでした(次の実行でやり直します)。今回の新規ホスト {new_total} 件")
        print(db.counts(conn))
        return 0
    if args.done_file:
        with open(args.done_file, "w", encoding="utf-8") as f:
            f.write("done\n")
    print(f"全クロールの確認が完了しました。今回の新規ホスト {new_total} 件")
    print(db.counts(conn))
    return 0


def cmd_cc_pages(args) -> int:
    """Common Crawl の最新のクロールで、各パターン(例: *.thebase.in)に合うURLが、索引に何ページあるかを調べる(各1リクエスト)。"""
    session = new_session()
    try:
        crawl_id, cdx_api = colorme.list_crawls(session)[0]
    except (colorme.IndexError_, IndexError) as e:
        print(f"エラー: クロールの一覧を取得できません: {e}", file=sys.stderr)
        return 1
    print(f"クロール: {crawl_id}" + (f" / 追加の条件: {args.filter}" if args.filter else ""))
    extra = {"filter": args.filter} if args.filter else None
    for pat in [p for p in re.split(r"[\s,]+", args.patterns) if p]:
        time.sleep(args.delay)
        try:
            pages = colorme.num_pages(session, cdx_api, pat, extra)
            hosts = set()
            if pages:  # 1ページだけ見て、ホスト名の例を出す(ホスト名は、公開されている店舗のURLの一部)
                hosts = {urlsplit(u).hostname or "" for u in colorme.fetch_page(session, cdx_api, args.page, pat, extra)}
        except colorme.IndexError_ as e:
            print(f"{pat}: エラー {e}")
            continue
        sample = sorted(h for h in hosts if h)[: args.examples]
        print(f"{pat}: {pages}ページ({args.page}ページ目のホスト数 {len(hosts)} / 例 {', '.join(sample)})")
    return 0


def cmd_site_diagnose(args) -> int:
    """店舗サイトの「特定商取引法」ページの場所と書式を、数店だけ調べる(診断用。値は出さず、項目名とリンク先だけ)。"""
    hosts = [h for h in re.split(r"[\s,]+", args.hosts) if h]
    paths = [x for x in re.split(r"[\s,]+", args.paths) if x]
    session = new_session()

    def get(url):
        time.sleep(args.delay * (1 + random.random() * 0.5))
        try:
            return session.get(url, timeout=30, allow_redirects=True)
        except requests.RequestException as e:
            print(f"  通信エラー {type(e).__name__}")
            return None

    for n, host in enumerate(hosts, 1):
        print(f"=== ホスト{n}: {host.split('.', 1)[1]} 系 ===")
        if n == 1:
            r = get(f"https://{host}/robots.txt")
            if r is not None:
                print(f"robots.txt: HTTP {r.status_code}")
                if r.status_code == 200:
                    rules = [ln for ln in r.text.splitlines() if re.match(r"\s*(user-agent|disallow|crawl-delay|sitemap)", ln, re.I)]
                    print("\n".join("  " + ln for ln in rules[:80]))
        top = get(f"https://{host}/")
        if top is not None:
            print(f"トップ: HTTP {top.status_code} {len(top.text)}文字 / 最終ホスト {'同じ' if top.url.split('/')[2] == host else '別(移動)'}")
            seen = set()
            for m in re.finditer(r'<a\b[^>]*href="([^"#]*)"[^>]*>(.*?)</a>', top.text, re.S | re.I):
                text = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", m.group(2)))
                if re.search(r"特定商取引|特商法|tokushoho|specified", text + m.group(1), re.I):
                    href = re.sub(r"^https?://[^/]+", "", m.group(1)).split("?")[0] or "/"
                    if href not in seen:
                        seen.add(href)
                        print(f"  リンク「{text[:20]}」→ {href}")
        for path in paths:
            r = get(f"https://{host}{path}")
            if r is None:
                continue
            print(f"{path}: HTTP {r.status_code} {len(r.text)}文字{'(別ホストに移動)' if r.url.split('/')[2] != host else ''}")
            if r.status_code == 200:
                print("  " + probe.structure(r.text).replace("\n", "\n  "))
                if path.startswith("/policies/"):
                    print("\n".join(shopify.body_shapes(r.text)))
                elif args.shape_labels:
                    print("\n".join(colorme.value_shapes(r.text, [x for x in re.split(r"[,\s]+", args.shape_labels) if x])))
                    print("\n".join(colorme.section_shapes(r.text)))
    return 0


def cmd_colorme_diagnose(args) -> int:
    """カラーミーショップの店舗情報ページの書式を、数店だけ調べる(診断用。値は出さず、項目名だけ)。"""
    conn = db.connect(args.db)
    hosts = [r[0] for r in conn.execute("SELECT seller_id FROM sellers ORDER BY seller_id")]
    if not hosts:
        print("ホストがありません")
        return 1
    step = max(1, len(hosts) // args.limit)
    sample = hosts[::step][: args.limit]
    session = new_session()
    try:  # robots.txt を、先に1回だけ確認する(内容は、公開のルールなので、そのまま表示する)
        r = session.get(f"https://{sample[0]}{colorme.ROBOTS_PATH}", timeout=30)
        print(f"robots.txt: HTTP {r.status_code}")
        if r.status_code == 200:
            print("\n".join("  " + ln for ln in r.text.splitlines()[:40]))
    except requests.RequestException as e:
        print(f"robots.txt: 通信エラー {type(e).__name__}")
    for n, host in enumerate(sample, 1):
        time.sleep(args.delay * (1 + random.random() * 0.5))
        try:
            resp = session.get(colorme.info_url(host), timeout=30, allow_redirects=True)
        except requests.RequestException as e:
            print(f"[{n}/{len(sample)}] ホスト{n}: 通信エラー {type(e).__name__}")
            continue
        moved = "(別のホストに移動)" if resp.url.split("/")[2] != host else ""
        print(f"[{n}/{len(sample)}] ホスト{n}: HTTP {resp.status_code} {len(resp.text)}文字{moved}")
        if resp.status_code == 200:
            print("  " + probe.structure(resp.text).replace("\n", "\n  "))
    return 0


def cmd_shopify_requeue(args) -> int:
    """パーサーを改良したあとに、読み取れた項目が少ない店舗(会社名か住所が無い)を、取り直しの対象(未取得)に戻す。"""
    conn = db.connect(args.db)
    n = 0
    for sid, raw in conn.execute("SELECT seller_id, raw_json FROM sellers WHERE status='ok'").fetchall():
        try:
            seller = json.loads(raw or "{}")
        except ValueError:
            seller = {}
        if not seller.get("businessKind") or not seller.get("companyAddress"):
            conn.execute("UPDATE sellers SET status=NULL WHERE seller_id=?", (sid,))
            n += 1
    conn.commit()
    print(f"会社名か住所が無い店舗 {n} 件を、取り直しの対象に戻しました")
    return 0


def cmd_crawl_probe(args) -> int:
    """試験用(Yahoo): 商品の多いカテゴリーの、商品の多い価格帯だけを、深い位置まで一気に調べて、段階ごとの新規店舗の出方を見る。
    使い捨てのDBのコピーで動かす想定(本番のDBには保存しない)。"""
    appid = args.appid or os.environ.get("YAHOO_APP_ID")
    if not appid:
        print("エラー: Client ID(appid)を --appid か環境変数 YAHOO_APP_ID で渡してください", file=sys.stderr)
        return 2
    conn = db.connect(args.db)
    rows = conn.execute("SELECT DISTINCT category_id, depth, name FROM category_targets WHERE root_id != 1").fetchall()
    name_of = {r[0]: (r[1], r[2]) for r in rows}
    # 商品が多い(2段階目以降で分割済みのユニットが多い)カテゴリーを上から並べ、上位の中から等間隔に選ぶ
    counts = {cid: n for cid, n in conn.execute(
        "SELECT CAST(substr(unit, 1, instr(unit, ':') - 1) AS INTEGER), COUNT(*) FROM crawl_units WHERE state='split' AND unit NOT LIKE '%:all' GROUP BY 1")}
    ranked = sorted((cid for cid in name_of), key=lambda c: -counts.get(c, 0))[: args.pool]
    step = max(1, len(ranked) // args.categories)
    chosen = ranked[::step][: args.categories]
    targets = [categories.Target(cid, name_of[cid][0], name_of[cid][1]) for cid in chosen]
    print(f"対象カテゴリー {len(targets)} 件(商品の多い上位 {len(ranked)} 件から等間隔)", flush=True)
    session = new_session()
    crawler = partition.Crawler(
        conn, session, appid, delay=args.delay, deadline=time.monotonic() + args.max_minutes * 60, recrawl_days=None,
        log=lambda m: None, split_items=args.split_items,
        split_sorts=tuple(x for x in re.split(r"[,\s]+", args.split_sorts) if x in api.SORTS),
    )
    crawler.bands = {int(x) for x in args.bands.split(",") if x}
    crawler.max_level = None
    overall = time.monotonic() + args.max_minutes * 60
    try:
        for t in targets:
            if time.monotonic() > overall:
                break
            # カテゴリーごとに時間を区切る(1つのカテゴリーに全部の時間を使わないため)
            crawler.deadline = min(overall, time.monotonic() + args.max_minutes * 60 / max(len(targets), 1))
            try:
                crawler.crawl(t)
                print(f"[{t.name}] 最後まで完了 累計の新規店舗 {crawler.new_sellers}", flush=True)
            except partition.Deadline:
                print(f"[{t.name}] 時間で打ち切り 累計の新規店舗 {crawler.new_sellers}", flush=True)
    except api.ApiError as e:
        print(f"APIエラー: {e}", file=sys.stderr)
    print(f"新規店舗(いまのDBに無かった店舗) 合計 {crawler.new_sellers} 件")
    for lv in sorted(crawler.level_stats):
        units, new = crawler.level_stats[lv]
        print(f"  {lv}段階目で取得完了した価格帯 {units} 件: 新規店舗 {new} 件 (100件あたり {100 * new / max(units, 1):.1f})")
    return 0


def cmd_crawl_progress(args) -> int:
    """診断用(Yahoo): 価格帯の分割が、max_level 段階目までで、あと何ユニット残っているか(見つかっている分の下限)を数える。"""
    from . import partition
    conn = db.connect(args.db)
    cat_ids = [r[0] for r in conn.execute("SELECT DISTINCT category_id FROM category_targets WHERE root_id != 1")]
    remaining = done = split = 0
    per_level_remaining: dict[int, int] = {}
    band_remaining: dict[int, int] = {}  # 初期の価格帯(下限)ごとの、未実施の数
    band_split: dict[int, int] = {}      # 同じく、2段階目以降で「分割済み」(=まだ商品が多い)の数
    level_state: dict[int, list[int]] = {}  # 段階ごとの [完了(999件以下), 分割済み(1000件以上)]

    def walk(cid, lo, hi, level, band=None):
        nonlocal remaining, done, split
        if level == 1:
            band = lo
        state = db.unit_state(conn, partition.unit_key(cid, lo, hi), args.recrawl_days or None)
        if state is None:
            if level <= args.max_level:
                remaining += 1
                per_level_remaining[level] = per_level_remaining.get(level, 0) + 1
                if band is not None:
                    band_remaining[band] = band_remaining.get(band, 0) + 1
            return
        if state == "done":
            done += 1
            level_state.setdefault(level, [0, 0])[0] += 1
            return
        split += 1
        level_state.setdefault(level, [0, 0])[1] += 1
        if band is not None and level >= 2:
            band_split[band] = band_split.get(band, 0) + 1
        for k_lo, k_hi in partition.children(lo, hi):
            walk(cid, k_lo, k_hi, level + 1, band)

    for cid in cat_ids:
        walk(cid, None, None, 0)
    print("段階ごとの結果: 999件以下で取得完了 / 1000件以上で分割")
    for lv in sorted(level_state):
        d, sp = level_state[lv]
        print(f"  {lv}段階目: 完了 {d} / 分割 {sp} (分割の割合 {100 * sp // max(d + sp, 1)}%)")
    print("初期の価格帯ごと(下限円): 未実施 / 2段階目以降で分割済み")
    for b in sorted(set(band_remaining) | set(band_split)):
        print(f"  {b:>9}円〜: 未実施 {band_remaining.get(b, 0)} / 分割済み {band_split.get(b, 0)}")
    print(f"検索対象カテゴリー {len(cat_ids)} 件 / 段階 {args.max_level} まで: 完了 {done} / 分割済み {split} / 未実施(見つかっている分) {remaining}")
    print("未実施の段階別: " + " / ".join(f"{k}段階目 {v}" for k, v in sorted(per_level_remaining.items())))
    return 0


def cmd_db_stats(args) -> int:
    """診断用: 件数・エラーの内訳・項目の埋まり率を出す(値は出さない)。"""
    import collections
    conn = db.connect(args.db)
    print(db.counts(conn))
    errs = collections.Counter(r[0] or "" for r in conn.execute("SELECT substr(error,1,40) FROM sellers WHERE status='error'"))
    print("エラーの内訳(先頭40字): " + " / ".join(f"{k}: {n}" for k, n in errs.most_common(12)))
    rows = [json.loads(r[0] or "{}") for r in conn.execute("SELECT raw_json FROM sellers WHERE status='ok'")]
    n = len(rows) or 1
    print(f"埋まり率 ok {len(rows)}件: " + " / ".join(f"{name} {sum(1 for x in rows if x.get(k))}件({100 * sum(1 for x in rows if x.get(k)) // n}%)" for k, name in (("businessKind", "会社名"), ("companyAddress", "住所"), ("companyPost", "郵便番号"), ("contactTel", "電話"), ("contactPerson", "運営責任者"), ("contactMail", "メール"))))
    fetched = collections.Counter(r[0] for r in conn.execute("SELECT substr(fetched_at,1,10) FROM sellers WHERE fetched_at IS NOT NULL"))
    print("取得日の分布(上位): " + " / ".join(f"{k}: {v}" for k, v in sorted(fetched.items(), reverse=True)[:8]))
    return 0


def cmd_colorme_errors(args) -> int:
    """診断用: カラーミーで「読み取れません」のエラーになった店舗を取得し直して、ページの種類を数える(値は出さない)。"""
    import collections
    conn = db.connect(args.db)
    ids = [r[0] for r in conn.execute("SELECT seller_id FROM sellers WHERE status='error' AND error LIKE '特定商取引法のページを読み取れません%' ORDER BY seller_id")]
    step = max(1, len(ids) // args.limit)
    ids = ids[::step][: args.limit]
    session = new_session()
    kinds = collections.Counter()
    vocab = collections.Counter()
    examples = 0
    pages_tc = 0
    for sid in ids:
        time.sleep(args.delay * (1 + random.random() * 0.5))
        try:
            r = session.get(colorme.info_url(sid), timeout=30)
        except requests.RequestException as e:
            kinds[f"接続できない({type(e).__name__})"] += 1
            continue
        if r.status_code != 200:
            kinds[f"HTTP {r.status_code}"] += 1
            continue
        final = (urlsplit(r.url).hostname or "").lower()
        text = r.text
        lines = colorme._text(text)
        joined = " ".join(lines)
        tags = []
        if final and final != sid:
            tags.append("別ドメインに移動")
        tags.append("「特定商取引」あり" if "特定商取引" in joined else "「特定商取引」なし")
        tags.append("「販売業者」あり" if any(ln.lstrip(colorme._BULLETS) == "販売業者" for ln in lines) else "「販売業者」なし")
        if re.search(r"閉店|休業|終了|準備中|メンテナンス|Not Found|ページが見つかりません", joined):
            tags.append("閉店/準備中/見つからない系の文言あり")
        if r.status_code == 200 and not re.search(r"[ぁ-んァ-ヶ一-龥]", joined):
            tags.append("日本語なし")
        kinds[" / ".join(tags)] += 1
        if "「特定商取引」あり" in tags and "「販売業者」なし" in tags:
            pages_tc += 1
            idx = next((i for i, ln in enumerate(lines) if "特定商取引" in ln), 0)
            for t in {ln for ln in lines[idx:idx + 80] if len(ln) <= 16}:
                vocab[t] += 1
        if examples < args.examples and "「特定商取引」あり" in tags and "「販売業者」なし" in tags:
            examples += 1
            print(f"--- 例{examples}: 本文 {len(lines)} 行")
            print("\n".join(colorme.section_shapes(text, "特定商取引法に基づく表記", count=args.lines)))
    print(f"調べた店舗 {len(ids)} 件")
    for k, n in kinds.most_common():
        print(f"  {n:4d} 件: {k}")
    print(f"「特定商取引」ありで「販売業者」なしのページ {pages_tc} 件で、見出しのあとに出てくる短い行(3店舗以上・数字/住所らしい行は除く):")
    shown = 0
    for t, n in vocab.most_common():
        if n < 3 or shown >= 80:
            break
        if re.search(r"\d|@|〒", t):
            continue
        print(f"  {n:4d} 店舗: {t}")
        shown += 1
    return 0


def cmd_shopify_diagnose(args) -> int:
    """診断用: Shopify で、会社名・住所が読み取れていない日本語のページの形を調べる(値は出さず、種類と文字数だけ)。"""
    import collections
    conn = db.connect(args.db)
    errs = collections.Counter(r[0] or "" for r in conn.execute("SELECT substr(error,1,40) FROM sellers WHERE status='error'"))
    print("エラーの内訳(先頭40字): " + " / ".join(f"{k}: {n}" for k, n in errs.most_common(8)))
    ok_rows = [json.loads(r[0] or "{}") for r in conn.execute("SELECT raw_json FROM sellers WHERE status='ok'")]
    for label, rows in (("全体", ok_rows), ("新しい版(pv>=2)", [x for x in ok_rows if x.get("pv", 0) >= 2]), ("古い版", [x for x in ok_rows if x.get("pv", 0) < 2])):
        n = len(rows) or 1
        print(f"埋まり率 {label} {len(rows)}件: " + " / ".join(f"{name} {sum(1 for x in rows if x.get(k))}件({100 * sum(1 for x in rows if x.get(k)) // n}%)" for k, name in (("businessKind", "会社名"), ("companyAddress", "住所"), ("companyPost", "郵便番号"), ("contactTel", "電話"), ("contactPerson", "運営責任者"), ("contactMail", "メール"))))
    if args.vocab:
        return _shopify_vocab(conn, args)
    rows = conn.execute("SELECT seller_id, status, raw_json FROM sellers WHERE status IN ('ok','error') ORDER BY seller_id").fetchall()
    cands = []
    for sid, status, raw in rows:
        if status == "error":
            cands.append((sid, "error"))
        elif raw:
            seller = json.loads(raw)
            if not (seller.get("businessKind") and seller.get("companyAddress")):
                cands.append((sid, "ok(会社名か住所なし)"))
    step = max(1, len(cands) // (args.limit * 4))
    cands = cands[::step]
    session = new_session()
    shown = scanned = 0
    for sid, kind in cands:
        if shown >= args.limit or scanned >= args.limit * 6:
            break
        scanned += 1
        time.sleep(args.delay * (1 + random.random() * 0.5))
        try:
            r = session.get(shopify.info_url(sid), timeout=30)
        except requests.RequestException as e:
            continue
        if r.status_code != 200 or shopify._closed(r.text):
            continue
        lines = shopify.policy_lines(r.text)
        if not re.search(r"[ぁ-んァ-ヶ一-龥]", " ".join(lines)):
            continue  # 日本語でないページは対象外
        shown += 1
        print(f"--- 店舗{shown}({kind}) 本文の行数 {len(lines)}")
        print("\n".join(shopify.body_shapes(r.text, count=args.lines)))
    print(f"調べた店舗 {scanned} 件 / 日本語のページ {shown} 件")
    return 0


def _shopify_vocab(conn, args) -> int:
    """診断用: 取得済みの日本語ページで、短い行(項目名らしいもの)が何店舗で出てくるかを数える。
    個人の名前などを出さないよう、6店舗以上に出てくる行だけを、数字・住所・メールを含まないものに限って表示する。"""
    import collections
    ids = [r[0] for r in conn.execute("SELECT seller_id FROM sellers WHERE status='ok' ORDER BY seller_id")]
    step = max(1, len(ids) // args.vocab)
    ids = ids[::step][: args.vocab]
    session = new_session()
    seen = collections.Counter()
    pages = 0
    for sid in ids:
        time.sleep(args.delay * (1 + random.random() * 0.5))
        try:
            r = session.get(shopify.info_url(sid), timeout=30)
        except requests.RequestException:
            continue
        if r.status_code != 200 or shopify._closed(r.text):
            continue
        lines = shopify.policy_lines(r.text)
        if not re.search(r"[ぁ-んァ-ヶ一-龥]", " ".join(lines)):
            continue
        pages += 1
        for t in {ln for ln in lines if len(ln) <= 16}:
            seen[t] += 1
    print(f"日本語のページ {pages} 件で集計")
    shown = 0
    for t, n in seen.most_common():
        if n < 6 or shown >= 120:
            break
        if re.search(r"\d|@|〒|[都道府県市区町村]$", t):
            continue
        print(f"  {n:4d} 店舗: {t}")
        shown += 1
    return 0


def cmd_colorme_hosts(args) -> int:
    """集めたホスト名を、1行1ホストのテキストに書き出す。"""
    conn = db.connect(args.db)
    hosts = [r[0] for r in conn.execute("SELECT seller_id FROM sellers ORDER BY seller_id")]
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("".join(h + "\n" for h in hosts))
    print(f"{len(hosts)} ホストを {args.out} に出力しました")
    return 0


def _parse_shard(text: str) -> tuple[int, int] | None:
    """「番号/全体の数」(例: 1/3。番号は0から)。空なら分担しない。不正なら ValueError。"""
    if not text:
        return None
    idx, total = (int(x) for x in text.split("/"))
    if not 0 <= idx < total:
        raise ValueError(text)
    return idx, total


def cmd_fetch(args) -> int:
    """② 新店舗の情報取得: まだ取得していない店舗の会社概要ページを取得する。"""
    conn = db.connect(args.db)
    fetch, default_delay, _ = _site(args)
    try:
        shard = _parse_shard(args.shard)
    except ValueError:
        print(f"エラー: --shard は「番号/全体の数」(例: 0/3)で指定してください: {args.shard}", file=sys.stderr)
        return 2
    targets = db.pending_ids(conn, retry_errors=args.retry_errors, limit=args.limit, shard=shard, reparse_below=args.reparse_below)
    print(f"取得対象 {len(targets)} 件" + (f" (シャード {args.shard})" if shard else ""))
    save = _save_new
    if args.backfill and (not args.limit or len(targets) < args.limit):  # 新しい店舗が先。余った枠で取り直す
        old = db.backfill_ids(conn, args.backfill, limit=args.limit - len(targets) if args.limit else None)
        print(f"項目「{args.backfill}」の取り直し {len(old)} 件")
        targets, again = targets + old, set(old)

        def save(conn, sid, r):
            if sid not in again:
                return _save_new(conn, sid, r)
            label = _save_refresh(conn, sid, r)
            if r.status == "error" and not r.fatal:
                db.mark_backfilled(conn, sid, args.backfill)
            return label

    rc = _run_fetch_loop(conn, targets, save, args.delay if args.delay is not None else default_delay, fetch)
    print(db.counts(conn))
    return rc


def cmd_refresh(args) -> int:
    """③ 既存店舗の情報更新: 取得から日数が経った店舗を取り直し、変更・閉店を記録する。"""
    conn = db.connect(args.db)
    fetch, default_delay, _ = _site(args)
    try:
        shard = _parse_shard(args.shard)
    except ValueError:
        print(f"エラー: --shard は「番号/全体の数」(例: 0/3)で指定してください: {args.shard}", file=sys.stderr)
        return 2
    targets = db.refresh_ids(conn, args.older_than_days, limit=args.limit, shard=shard)
    print(f"更新チェック対象 {len(targets)} 件 ({args.older_than_days:g}日より古い営業中の店舗 / 閉店・不明は4倍の間隔)")
    rc = _run_fetch_loop(conn, targets, _save_refresh, args.delay if args.delay is not None else default_delay, fetch)
    print(db.counts(conn))
    print("直近30日:", db.recent_activity(conn, 30))
    return rc


def cmd_changes(args) -> int:
    conn = db.connect(args.db)
    if args.out:
        n = db.export_changes(conn, args.out, args.since_days)
        print(f"直近{args.since_days:g}日の変更 {n} 件を {args.out} に出力しました")
        return 0
    rows = list(db.iter_changes(conn, args.since_days))
    if not rows:
        print(f"直近{args.since_days:g}日の変更はありません")
    for r in rows[: args.n]:
        print(f"{r['変更日時']}  {r['URL']}  {r['項目']}: {r['変更前']!r} → {r['変更後']!r}")
    if len(rows) > args.n:
        print(f"... 他 {len(rows) - args.n} 件 (--out で全件をCSVに出力できます)")
    return 0


def cmd_caa_fetch(args) -> int:
    """消費者庁の執行事例(特定商取引法の行政処分)の一覧を、全ページ取得してCSVにする。"""
    try:
        rows = caa.fetch_all(new_session(), delay=args.delay, log=lambda m: print(m, flush=True))
    except (RuntimeError, requests.RequestException) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    caa.write_csv(rows, args.out)
    print(f"{len(rows)} 件を {args.out} に出力しました")
    return 0


def cmd_gov_fetch(args) -> int:
    """各省庁・機関が公表している処分の一覧を集める。1つの情報源が失敗しても、ほかは続ける(失敗した情報源があれば終了コード1)。"""
    session = new_session()
    rows: list[dict] = []
    failed = 0
    for name in args.source or gov.DEFAULT_SOURCES:
        try:
            got = gov.SOURCES[name](session, delay=args.delay, log=lambda m: print(m, flush=True))
        except Exception as e:  # 1つの情報源の失敗(形式の変更、読み取りの失敗など)で、ほかの情報源を止めない
            print(f"エラー: {name}: {type(e).__name__}: {e}", file=sys.stderr)
            failed += 1
            continue
        print(f"{name}: {len(got)} 行")
        rows.extend(got)
    gov.write_csv(rows, args.out)
    print(f"{len(rows)} 行を {args.out} に出力しました")
    return 1 if failed else 0


def cmd_caa_match(args) -> int:
    """集めた店舗の会社名を、執行事例の事業者名と照合して、一致した店舗の一覧(処分ごとに1行)をCSVにする。"""
    actions = caa.read_actions(args.actions or ["caa_actions.csv"])
    index = caa.build_index(actions)
    out: list[dict] = []
    for spec in args.source:
        site, _, path = spec.partition("=")
        if not path or not os.path.exists(path):
            print(f"{site}: DB({path})が無いので飛ばします", file=sys.stderr)
            continue
        conn = db.connect(path)
        shops = db.iter_sample_rows(conn, False, _site(argparse.Namespace(site=site))[2])
        found = caa.match_shops(site, shops, index)
        print(f"{site}: 一致 {len({r['URL'] for r in found})} 店舗 / {len(found)} 処分")
        # 内訳(誤一致の確認用。出すのは処分を受けた事業者名=公表情報と件数だけで、店舗の情報は出さない)
        by_law: dict[str, set] = {}
        by_name: dict[str, set] = {}
        for r in found:
            by_law.setdefault(r["根拠法令"], set()).add(r["URL"])
            by_name.setdefault(r["処分を受けた事業者名"], set()).add(r["URL"])
        print("  根拠法令別: " + " / ".join(f"{k} {len(v)}店舗" for k, v in sorted(by_law.items())))
        print("  1つの名前に多くの店舗が一致: " + ", ".join(f"{k}({len(v)})" for k, v in sorted(by_name.items(), key=lambda x: -len(x[1]))[:8] if len(v) > 2))
        out.extend(found)
    caa.write_matches(out, args.out)
    print(f"{len(out)} 行を {args.out} に出力しました(執行事例 {len(actions)} 件、照合に使う名前 {len(index)} 件)")
    return 0


def _company_rows(conn, site: str):
    """取得済みの店舗から (会社名, 住所) を返す。会社名のない店舗は除く。"""
    build = _site(argparse.Namespace(site=site))[2] or info.to_sample_row
    for sid, raw in conn.execute("SELECT seller_id, raw_json FROM sellers WHERE status='ok' ORDER BY seller_id"):
        row = build(sid, json.loads(raw))
        if row and row.get("会社名（商号）"):
            yield row["会社名（商号）"], row["住所"]


def _gbiz_sources(args, conn):
    """--from DB:サイト の各DBから、会社(キー → [会社名, 住所, モールの集合])を集める。"""
    sources = []
    for spec in args.source or []:
        path, _, site = spec.rpartition(":")
        if not path or not os.path.exists(path):
            print(f"注意: {spec} のDBが無いので飛ばします", file=sys.stderr)
            continue
        sources.append((db.connect(path), site))
    if not args.source:
        sources = [(conn, args.site)]
    companies: dict[str, list] = {}
    for c, site in sources:
        for name, addr in _company_rows(c, site):
            key = gbiz.cache_key(name, addr)
            if not key.endswith("|"):
                companies.setdefault(key, [name, addr, set()])[2].add(site)
    return companies


def cmd_gbiz_match(args) -> int:
    """gBizINFO の一括ダウンロード(基本情報の全件CSV)を読み、取得済みの店舗の会社名と照合して --db に保存する(APIは使わない)。
    社名(正規化)と都道府県が一致する現存の法人が1件(複数なら市区町村まで一致して1件)のときだけ採用する。
    --extra 種別=ファイル で、財務・職場・事業所などの全件も読み、法人番号で結び付けて会社ごとにまとめる。"""
    conn = db.connect(args.db)
    companies = _gbiz_sources(args, conn)
    print(f"照合する会社 {len(companies)} 社")
    t0 = time.monotonic()
    cands = gbiz.collect_candidates(gbiz.read_bulk(args.bulk), set(companies))
    print(f"全件を読みました({time.monotonic() - t0:.0f}秒)。名前と都道府県が一致する法人がある会社 {len(cands)} 社")
    matched: dict[str, dict] = {}
    counts = {"ok": 0, "none": 0, "ambiguous": 0}
    for key, (name, addr, sites) in companies.items():
        hits = cands.get(key) or []
        hit = gbiz.resolve(hits, addr) if hits else None
        counts["ok" if hit else ("ambiguous" if hits else "none")] += 1
        matched[key] = gbiz.bulk_result(hit) if hit else {"status": "none"}
    numbers = {r["corporate_number"] for r in matched.values() if r["status"] == "ok"}
    extras: dict[str, dict] = {}
    for spec in args.extra or []:
        kind, _, path = spec.partition("=")
        t0 = time.monotonic()
        got = gbiz.collect_extra(kind, gbiz.read_bulk(path), numbers)
        for n, d in got.items():
            extras.setdefault(n, {}).update(d)
        print(f"{kind}: {sum(1 for d in got.values() if d)} 社に項目あり({time.monotonic() - t0:.0f}秒)", flush=True)
    for key, (name, addr, sites) in companies.items():
        res = matched[key]
        if res["status"] == "ok":
            res["extra"] = extras.get(res["corporate_number"], {})
        gbiz.save(conn, key, res, name, addr, "・".join(sorted(sites)))
    print(f"一致 {counts['ok']} / 一致なし {counts['none']} / 同名が複数で決められない {counts['ambiguous']}")
    return 0


def cmd_gbiz_enrich(args) -> int:
    """取得済みの店舗の会社名を gBizINFO で引き、法人番号・従業員数・ホームページ・業種を --db に保存する(トークンは環境変数 GBIZINFO_API_TOKEN)。
    --from DB:サイト を付けると、そのDB(別のモールのDB)から会社を読み、結果は --db(法人情報だけのDB)に保存する。"""
    token = os.environ.get(gbiz.TOKEN_ENV, "").strip()
    if not token and not args.count_only:
        print(f"エラー: 環境変数 {gbiz.TOKEN_ENV} が未設定です(GitHub の Secret に登録してください)", file=sys.stderr)
        return 2
    conn = db.connect(args.db)
    sources = []
    for spec in args.source or []:
        path, _, site = spec.rpartition(":")
        if not path or not os.path.exists(path):
            print(f"注意: {spec} のDBが無いので飛ばします", file=sys.stderr)
            continue
        sources.append((db.connect(path), site))
    if not args.source:
        sources = [(conn, args.site)]
    todo: dict[str, list] = {}
    done = {r[0] for r in conn.execute("SELECT key FROM gbiz_cache")}
    for c, site in sources:
        for name, addr in _company_rows(c, site):
            key = gbiz.cache_key(name, addr)
            if key in done or key.endswith("|"):
                continue
            todo.setdefault(key, [name, addr, set()])[2].add(site)
    if args.count_only:  # 連続実行の判断用: 未照会の会社数だけを表示する
        print(len(todo))
        return 0
    targets = list(todo.items())[: args.limit or None]
    print(f"gBizINFO で引く会社 {len(targets)} 件(未照会 {len(todo)} 件 / 照会済み {len(done)} 件)")
    session, counts = gbiz.new_session(token), {"ok": 0, "none": 0}
    try:
        for i, (key, (name, addr, sites)) in enumerate(targets, 1):
            try:
                res = gbiz.lookup(session, name, addr)
            except gbiz.GbizError as e:
                print(f"gBizINFO でエラー: {e}(処理を止めます。ここまでの結果は保存済み)", file=sys.stderr)
                return 3 if e.status in (401, 403, 429) else 1
            except requests.RequestException as e:
                print(f"通信エラー: {type(e).__name__}", file=sys.stderr)
                return 1
            gbiz.save(conn, key, res, name, addr, "・".join(sorted(sites)))
            counts[res["status"]] += 1
            if i % 100 == 0:
                print(f"[{i}/{len(targets)}] 一致 {counts['ok']} / 一致なし {counts['none']}", flush=True)
            time.sleep(args.delay)
    except KeyboardInterrupt:
        print("\n中断しました(照会済み分は保存済み)")
    print(f"一致 {counts['ok']} / 一致なし(または曖昧) {counts['none']}")
    return 0


def cmd_gbiz_export(args) -> int:
    """gBizINFO で見つかった会社を、1社1行のCSVにする。"""
    conn = db.connect(args.db)
    n = 0
    with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(gbiz.COMPANY_FIELDS))
        w.writeheader()
        filled = {c: 0 for c in gbiz.COLUMNS}
        for row in gbiz.company_rows(conn):
            w.writerow(row)
            n += 1
            for c in filled:
                filled[c] += bool(row[c])
    print("埋まっている項目(社数): " + " / ".join(f"{c} {v}" for c, v in filled.items()))
    total = conn.execute("SELECT COUNT(*) FROM gbiz_cache").fetchone()[0]
    print(f"{n} 社を {args.out} に出力しました(照会 {total} 社中)")
    return 0


def cmd_contact_stats(args) -> int:
    """楽天: メールと問い合わせフォームがある店舗の割合を表示する(件数だけ。値は出さない)。
    フォームは、項目を足したあとに取得した(確認した)店舗だけを母数にする。"""
    conn = db.connect(args.db)
    total = checked = mail = form = mail_c = both = only_mail = only_form = neither = 0
    for (raw,) in conn.execute("SELECT raw_json FROM sellers WHERE status='ok'"):
        s = json.loads(raw)
        if s.get("excluded"):
            continue
        total += 1
        m = bool(s.get("contactMail"))
        mail += m
        if "inquiryUrl" not in s:
            continue
        f = bool(s.get("inquiryUrl"))
        checked += 1
        mail_c += m
        form += f
        both += m and f
        only_mail += m and not f
        only_form += f and not m
        neither += not m and not f

    def pct(n, d):
        return f"{n} 件 ({n / d * 100:.1f}%)" if d else f"{n} 件"

    print(f"CSVの対象 {total} 店舗 / メールあり {pct(mail, total)}")
    print(f"フォームURLの確認が済んだ {checked} 店舗の内訳:")
    print(f"  メールあり {pct(mail_c, checked)} / フォームあり {pct(form, checked)}")
    print(f"  両方 {pct(both, checked)} / メールだけ {pct(only_mail, checked)} / フォームだけ {pct(only_form, checked)} / どちらもなし {pct(neither, checked)}")
    return 0


def cmd_export(args) -> int:
    conn = db.connect(args.db)
    decorate, extra = None, ()
    if args.site == "rakuten" and args.format == "sample":
        extra = (rakuten.FORM_COLUMN,)
    if args.gbiz_csv or args.gbiz:
        if args.format != "sample":
            print("エラー: --gbiz は --format sample のときだけ使えます", file=sys.stderr)
            return 1
        if args.gbiz_csv:
            decorate = lambda rows: gbiz.enrich_rows_from_csv(rows, args.gbiz_csv)
        else:
            decorate = lambda rows: gbiz.enrich_rows(rows, conn)
        extra = tuple(extra) + tuple(gbiz.COLUMNS)
    if args.caa:
        if args.format != "sample":
            print("エラー: --caa は --format sample のときだけ使えます", file=sys.stderr)
            return 1
        index = caa.build_index(caa.read_actions(args.caa))
        prev = decorate
        decorate = (lambda rows: caa.flag_rows(prev(rows) if prev else rows, index))
        extra = tuple(extra) + (caa.FLAG_COLUMN, caa.FLAG_SOURCE_COLUMN)
    n = db.export_csv(conn, args.out, args.format, args.include_closed, _site(args)[2], decorate, extra, args.join_categories)
    print(f"{n} 件を {args.out} に出力しました")
    return 0


def cmd_fill_rate(args) -> int:
    """CSVの列ごとに、埋まっている店舗の数を表示する(値は出さない)。虫食い・変な値の把握用。"""
    conn = db.connect(args.db)
    rows = list(db.iter_sample_rows(conn, False, _site(args)[2]))
    # 店舗ごとに1行にそろえる(カテゴリーで行が増えるため)
    shops = {r["URL"]: r for r in rows}
    n = len(shops)
    if not n:
        print("取得済みの店舗がありません")
        return 0
    cols = [h for h in info.SAMPLE_HEADERS if h not in ("URL", "カテゴリー")]
    print(f"店舗数 {n}")
    for h in cols:
        filled = sum(1 for r in shops.values() if r.get(h))
        print(f"  {h}: {filled}/{n} ({filled * 100 // n}%)")
    # 変な値(値そのものは出さず、件数だけ)
    phone = re.compile(r"\d{2,4}[-－ー]\d{2,4}[-－ー]\d{3,4}")
    checks = {
        "会社名が長すぎる(>40字)": lambda r: len(r["会社名（商号）"]) > 40,
        "会社名に「〒」や数字の並びがある": lambda r: bool(re.search(r"〒|\d{3}-\d{4}", r["会社名（商号）"])),
        "住所が短すぎる(<8字)": lambda r: bool(r["住所"]) and len(r["住所"]) < 8,
        "住所に都道府県が無い": lambda r: bool(r["住所"]) and not re.search(r"[都道府県]", r["住所"]),
        "代表者が長すぎる(>20字)": lambda r: len(r["代表者"]) > 20,
        "代表者に「責任者」「株式会社」を含む": lambda r: bool(re.search(r"責任者|株式会社|有限会社", r["代表者"])),
        "電話が電話番号の形でない": lambda r: bool(r["お問い合わせ電話番号"]) and not phone.fullmatch(r["お問い合わせ電話番号"]),
        "メールが@を含まない": lambda r: bool(r["お問い合わせメールアドレス"]) and "@" not in r["お問い合わせメールアドレス"],
    }
    print("気になる値(件数):")
    for label, fn in checks.items():
        print(f"  {label}: {sum(1 for r in shops.values() if fn(r))}")
    for col in (args.missing or []):  # 空欄の店舗のコード(コードは値ではない)
        codes = sorted(u.rsplit("=", 1)[-1].rsplit("/", 1)[-1] for u, r in shops.items() if not r.get(col))
        print(f"空欄「{col}」の店舗コード({len(codes)}件): " + " ".join(codes))
    # 空欄の数ごとの店舗数
    from collections import Counter
    hist = Counter(sum(1 for h in cols if not r.get(h)) for r in shops.values())
    print("空欄の列の数 → 店舗数: " + ", ".join(f"{k}列:{v}" for k, v in sorted(hist.items())))
    return 0


def cmd_sample(args) -> int:
    rows = db.sample_rows(db.connect(args.db), args.n)
    if not rows:
        print("取得済みの店舗がありません")
        return 0
    for i, row in enumerate(rows, 1):
        print(f"--- {i}/{len(rows)} ---")
        for k, v in row.items():
            if v not in ("", None):
                print(f"{k}: {v}")
    return 0


def cmd_pending_count(args) -> int:
    """未取得(まだ会社概要を取得していない)の店舗数だけを表示する。連続実行の判断用。"""
    conn = db.connect(args.db)
    n = db.counts(conn)["pending"]
    if args.backfill:
        n += len(db.backfill_ids(conn, args.backfill))
    print(n)
    return 0


def cmd_probe(args) -> int:
    """取得できなかったサイトに、この環境からアクセスして、どう返るかを確認する(診断用)。"""
    if not os.path.exists(args.file):
        print(f"エラー: {args.file} がありません", file=sys.stderr)
        return 2
    targets = probe.parse_targets(open(args.file, encoding="utf-8").read())
    if not targets:
        print("エラー: 確認するURLがありません", file=sys.stderr)
        return 2
    results = probe.run(targets, delay=args.delay, timeout=args.timeout)
    probe.write_summary(results)
    return 0


def cmd_anamall_diagnose(args) -> int:
    """読み取れなかった ANA Mall の店舗ガイドの書式を調べる(診断用。値は出さず、項目名と長さだけ)。"""
    codes = [c for c in re.split(r"[\s,]+", args.codes) if c]
    if not codes:
        print("エラー: 店舗コードがありません", file=sys.stderr)
        return 2
    session = new_session()
    for n, code in enumerate(codes, 1):
        if n > 1:
            time.sleep(args.delay * (1 + random.random() * 0.5))
        try:
            resp = anamall.get_with_retry(session, anamall.GUIDE_URL.format(code=code))
        except requests.RequestException as e:
            print(f"[{n}/{len(codes)}] {code}: 接続できない({type(e).__name__})")
            continue
        print(f"[{n}/{len(codes)}] {code}: HTTP {resp.status_code}")
        if resp.status_code != 200:
            continue
        print(f"  解析結果: {'読み取れた' if anamall.parse_guide(resp.text) else '読み取れない'}")
        print("\n".join(anamall.diagnose_guide(resp.text)))
    return 0


def cmd_merge_db(args) -> int:
    """並列に動かしたシャードのDBを、--db に統合する。"""
    conn = db.connect(args.db)
    for path in args.source:
        if not os.path.exists(path):
            print(f"{path}: ファイルがないので飛ばします", file=sys.stderr)
            continue
        r = db.merge_from(conn, path)
        print(f"{path}: 新規店舗 {r['added_sellers']} 件を統合しました")
    print(db.counts(conn))
    return 0


def cmd_status(args) -> int:
    conn = db.connect(args.db)
    print(db.counts(conn))
    print("直近30日:", db.recent_activity(conn, 30))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shoplist", description="Yahoo!ショッピング 店舗情報収集(個人用)")
    p.add_argument("--db", default="shops.db", help="SQLiteファイル (default: shops.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="商品検索APIから店舗IDを集める")
    c.add_argument("-q", "--query", action="append", help="検索キーワード(複数指定可)")
    c.add_argument("--queries-file", help="キーワードを1行1つで書いたファイル")
    c.add_argument("--appid", help="Yahoo!のClient ID (または環境変数 YAHOO_APP_ID)")
    c.add_argument("--sort", default="-score", choices=api.SORTS)
    c.add_argument("--all-sorts", action="store_true", help="全ての並び順で検索して取りこぼしを減らす")
    c.add_argument("--delay", type=float, default=2.0, help="APIリクエスト間隔(秒)")
    c.set_defaults(func=cmd_collect)

    cc = sub.add_parser("collect-categories", help="カテゴリーごとに商品検索して、店舗IDとカテゴリーを集める")
    cc.add_argument("--root-id", default="all",
                    help='トップ階層のジャンルカテゴリID。"all"=すべてのトップカテゴリー、または13457,2498 のようにカンマ区切り (default: all)')
    cc.add_argument("--depth", type=int, default=3, help="何階層目のカテゴリーまで分けて検索するか (default: 3)")
    cc.add_argument("--appid", help="Yahoo!のClient ID (または環境変数 YAHOO_APP_ID)")
    cc.add_argument("--sort", default="-score", choices=api.SORTS)
    cc.add_argument("--page-size", type=int, default=api.PAGE_SIZE, help="1リクエストの商品数(default: 50)")
    cc.add_argument("--delay", type=float, default=2.0, help="APIリクエスト間隔(秒)")
    cc.add_argument("--estimate", action="store_true", help="各カテゴリーの商品件数を調べて、必要な時間を見積もるだけ")
    cc.add_argument("--recrawl-days", type=float, default=30,
                    help="この日数より古い検索の進捗は検索し直して、新しい店舗を見つける (default: 30, 0=やり直さない)")
    cc.add_argument("--split-sorts", default="", help="件数が多くて分割する範囲で、先頭1ページだけ追加で取る並び順(カンマ区切り。例: '+price,-price,-review_count')。空=追加しない")
    cc.add_argument("--shard", default="", help="並列に動かすときの分担「番号/全体の数」(例: 0/3)。カテゴリーを順番に割り振る (default: 分担しない)")
    cc.add_argument("--split-from-pass", type=int, default=1, help="--split-sorts / --split-items を使い始めるパス(1=最初から。例: 3=パス3以降だけ) (default: 1)")
    cc.add_argument("--split-items", type=int, default=0, help="件数が多くて分割する範囲で、並び順ごとに取る商品数(0=先頭1ページだけ。例: 200)")
    cc.add_argument("--max-pass", type=int, default=0,
                    help=f"価格帯の分割を何パスまで進めるか(1〜{len(partition.PASS_LEVELS)})。0=最後まで。粗く取り切ったら発見完了とする (default: 0)")
    cc.add_argument("--max-minutes", type=float, help="この時間を過ぎたら次のカテゴリー前で中断(再実行で続きから)")
    cc.add_argument("--done-file", help="全カテゴリの検索が最後まで終わったときだけ、このファイルを作る(連続実行の判断用)")
    cc.add_argument("--list-only", action="store_true", help="対象カテゴリーを表示するだけ(商品検索はしない)")
    cc.set_defaults(func=cmd_collect_categories)

    md = sub.add_parser("merge-db", help="並列に動かしたシャードのDBを、--db に統合する")
    md.add_argument("source", nargs="+", help="統合するDBファイル")
    md.set_defaults(func=cmd_merge_db)

    au = sub.add_parser("aupay-discover", help="au PAY マーケットの店舗を、店舗名検索(1文字ずつ)で集める")
    au.add_argument("--delay", type=float, default=aupay.DEFAULT_DELAY, help="リクエスト間隔(秒)")
    au.add_argument("--max-minutes", type=float, help="この時間で中断(再実行で続きから)")
    au.add_argument("--recrawl-days", type=float, default=30, help="終わってからこの日数が経った検索語は、やり直す (default: 30, 0=やり直さない)")
    au.add_argument("--done-file", help="すべての検索語が終わったときだけ、このファイルを作る")
    au.set_defaults(func=cmd_aupay_discover)

    rk = sub.add_parser("rakuten-discover", help="楽天市場のジャンルページから店舗IDを集める")
    rk.add_argument("--delay", type=float, default=rakuten.DEFAULT_DELAY, help="リクエスト間隔(秒。最大50%%上乗せ)")
    rk.add_argument("--max-minutes", type=float, help="この時間で中断(再実行で続きから)")
    rk.add_argument("--min-new", type=float, default=2.0, help="直近のジャンルの、1ジャンルあたりの新規店舗が平均でこの件数を下回ったら、ジャンルの確認を止める (default: 2, 0=止めない)")
    rk.add_argument("--stop-window", type=int, default=200, help="止める判断に使う、直近の下位ジャンル数 (default: 200)")
    rk.add_argument("--max-genres", type=int, default=200, help="確認するジャンル数の安全上限(入口ジャンルを含む)。ふつうは --min-new で止まる (default: 200)")
    rk.add_argument("--genre", action="append", help="入口ジャンルIDを足す(複数指定可)")
    rk.add_argument("--genre-index", action="store_true", help="ジャンル一覧ページ(/category/)の全ジャンルを入口にする(大規模に集めるとき)")
    rk.add_argument("--relabel", action="store_true", help="すべてのジャンルのページを見直して、店舗にジャンル(カテゴリー)を付ける。始めたあとは --relabel なしの実行でも続きから進み、止める基準(--min-new)は使わない")
    rk.add_argument("--reexpand", action="store_true", help="入口ジャンルを見直して、下位ジャンルを足し直す(--max-genres を増やしたあとに1回)")
    rk.add_argument("--recrawl-days", type=float, default=30, help="確認してからこの日数が経ったジャンルは、やり直す (default: 30, 0=やり直さない)")
    rk.add_argument("--done-file", help="すべてのジャンルの確認が終わったときだけ、このファイルを作る")
    rk.set_defaults(func=cmd_rakuten_discover)

    gm = sub.add_parser("gbiz-match", help="gBizINFO の一括ダウンロード(基本情報の全件CSV)と、取得済みの会社名を照合して保存する")
    gm.add_argument("--bulk", required=True, help="一括ダウンロードの基本情報(Kihonjoho_UTF-8.csv またはそのZIP)")
    gm.add_argument("--site", choices=("yahoo", "anamall", "aupay", "rakuten", "colorme", "base", "shopify", "wix"), default="rakuten")
    gm.add_argument("--from", dest="source", action="append", metavar="DB:サイト", help="別のモールのDBから会社を読む(例: shops.db:yahoo)。複数指定できる。結果は --db に保存")
    gm.add_argument("--extra", action="append", metavar="種別=ファイル", help="ほかの情報種別の全件(例: Zaimujoho=Zaimujoho.zip)。法人番号で結び付ける。複数指定できる")
    gm.set_defaults(func=cmd_gbiz_match)

    ge = sub.add_parser("gbiz-enrich", help="会社名から gBizINFO で法人番号・従業員数などを引いて、DBに保存する(要 GBIZINFO_API_TOKEN)")
    ge.add_argument("--site", choices=("yahoo", "anamall", "aupay", "rakuten", "colorme", "base", "shopify", "wix"), default="rakuten", help="対象のモール (default: rakuten)")
    ge.add_argument("--from", dest="source", action="append", metavar="DB:サイト", help="別のモールのDBから会社を読む(例: shops.db:yahoo)。複数指定できる。結果は --db に保存")
    ge.add_argument("--count-only", action="store_true", help="未照会の会社数だけを表示する(APIは呼ばない)")
    ge.add_argument("--limit", type=int, default=0, help="今回引く会社数の上限 (0=すべて)")
    ge.add_argument("--delay", type=float, default=gbiz.DEFAULT_DELAY, help="リクエスト間隔(秒) (default: 1)")
    ge.set_defaults(func=cmd_gbiz_enrich)

    gx = sub.add_parser("gbiz-export", help="gBizINFO で見つかった会社を、1社1行のCSVにする")
    gx.add_argument("--out", required=True)
    gx.set_defaults(func=cmd_gbiz_export)

    ad = sub.add_parser("anamall-discover", help="ANA Mall のショップ一覧から店舗コードを集める(1リクエスト)")
    ad.set_defaults(func=cmd_anamall_discover)

    fr = sub.add_parser("fill-rate", help="CSVの列ごとに、埋まっている店舗の数を表示する(値は出さない)")
    fr.add_argument("--site", choices=("yahoo", "anamall", "aupay", "rakuten", "colorme", "base", "shopify", "wix"), default="yahoo", help="対象のモール (default: yahoo)")
    fr.add_argument("--missing", action="append", help="この列が空の店舗のコードも表示する(複数指定可)")
    fr.set_defaults(func=cmd_fill_rate)

    cd = sub.add_parser("colorme-discover", help="カラーミーショップの店舗(<名前>.shop-pro.jp)の一覧を、Common Crawl の索引から集める")
    cd.add_argument("--crawls", type=int, default=6, help="何件の(新しい順の)クロールを見るか。1クロールは約1か月ぶん (default: 6)")
    cd.add_argument("--delay", type=float, default=colorme.DEFAULT_DELAY, help="索引へのリクエスト間隔(秒) (default: 2)")
    cd.add_argument("--max-minutes", type=float, default=0, help="この時間(分)で中断する。進捗は保存され、再実行で続きから (0=無制限)")
    cd.add_argument("--done-file", help="全クロールの確認が終わったときに作るファイル(連続実行の判断用)")
    cd.set_defaults(func=cmd_colorme_discover)

    bd = sub.add_parser("base-discover", help="BASEの店舗(<名前>.thebase.in)の一覧を、Common Crawl の索引から集める")
    bd.add_argument("--crawls", type=int, default=6, help="何件の(新しい順の)クロールを見るか (default: 6)")
    bd.add_argument("--delay", type=float, default=colorme.DEFAULT_DELAY, help="索引へのリクエスト間隔(秒) (default: 2)")
    bd.add_argument("--max-minutes", type=float, default=0, help="この時間(分)で中断する。進捗は保存され、再実行で続きから (0=無制限)")
    bd.add_argument("--done-file", help="全クロールの確認が終わったときに作るファイル")
    bd.set_defaults(func=cmd_base_discover)

    sd = sub.add_parser("shopify-discover", help="Shopifyの店舗(<名前>.myshopify.com)の一覧を、Common Crawl の索引から集める")
    sd.add_argument("--crawls", type=int, default=6, help="何件の(新しい順の)クロールを見るか (default: 6)")
    sd.add_argument("--delay", type=float, default=colorme.DEFAULT_DELAY, help="索引へのリクエスト間隔(秒) (default: 2)")
    sd.add_argument("--max-minutes", type=float, default=0, help="この時間(分)で中断する。進捗は保存され、再実行で続きから (0=無制限)")
    sd.add_argument("--done-file", help="全クロールの確認が終わったときに作るファイル")
    sd.set_defaults(func=cmd_shopify_discover)

    wd = sub.add_parser("wix-discover", help="Wixの無料ドメインのサイト(ホスト名/サイト名)の一覧を、Common Crawl の索引から集める")
    wd.add_argument("--crawls", type=int, default=6, help="何件の(新しい順の)クロールを見るか (default: 6)")
    wd.add_argument("--delay", type=float, default=colorme.DEFAULT_DELAY, help="索引へのリクエスト間隔(秒) (default: 2)")
    wd.add_argument("--max-minutes", type=float, default=0, help="この時間(分)で中断する。進捗は保存され、再実行で続きから (0=無制限)")
    wd.add_argument("--filter", default="~languages:jpn", help="索引への追加の条件 (default: 日本語のページだけ。空文字で、すべて)")
    wd.add_argument("--done-file", help="全クロールの確認が終わったときに作るファイル")
    wd.set_defaults(func=cmd_wix_discover)

    cpr = sub.add_parser("crawl-probe", help="Yahoo: 商品の多い価格帯を深く調べて、新規店舗の出方を見る(試験用。使い捨てのDBで)")
    cpr.add_argument("--appid", default=None)
    cpr.add_argument("--categories", type=int, default=8, help="調べるカテゴリー数")
    cpr.add_argument("--pool", type=int, default=120, help="商品の多い上位何件のカテゴリーから選ぶか")
    cpr.add_argument("--bands", default="1000,1500,2000,3000,4000,5000", help="調べる初期の価格帯(下限円、カンマ区切り)")
    cpr.add_argument("--max-minutes", type=float, default=60.0)
    cpr.add_argument("--delay", type=float, default=2.0)
    cpr.add_argument("--split-items", type=int, default=200)
    cpr.add_argument("--split-sorts", default="+price,-price,-review_count")
    cpr.set_defaults(func=cmd_crawl_probe)
    cpg = sub.add_parser("crawl-progress", help="Yahoo の価格帯分割の進み具合(診断用)")
    cpg.add_argument("--max-level", type=int, default=3, help="パスの段階(パス3=3)")
    cpg.add_argument("--recrawl-days", type=float, default=30)
    cpg.set_defaults(func=cmd_crawl_progress)
    dst = sub.add_parser("db-stats", help="件数・エラーの内訳・項目の埋まり率を出す(診断用。値は出さない)")
    dst.set_defaults(func=cmd_db_stats)
    cdg = sub.add_parser("colorme-errors", help="カラーミーで読み取れなかったページの種類を数える(診断用)")
    cdg.add_argument("--limit", type=int, default=150, help="調べる店舗数")
    cdg.add_argument("--delay", type=float, default=2.0)
    cdg.add_argument("--examples", type=int, default=6, help="形を表示する例の数")
    cdg.add_argument("--lines", type=int, default=30)
    cdg.set_defaults(func=cmd_colorme_errors)
    srq = sub.add_parser("shopify-requeue", help="Shopify で、会社名か住所が無い店舗を取り直しの対象に戻す(パーサー改良後)")
    srq.set_defaults(func=cmd_shopify_requeue)
    sdg2 = sub.add_parser("shopify-diagnose", help="Shopify で、会社名・住所が読み取れていない日本語のページの形を調べる(診断用)")
    sdg2.add_argument("--limit", type=int, default=15, help="表示する店舗数")
    sdg2.add_argument("--lines", type=int, default=30, help="1店舗あたり、表示する行数")
    sdg2.add_argument("--delay", type=float, default=3.0)
    sdg2.add_argument("--vocab", type=int, default=0, help="N店舗を取得して、短い行(項目名らしいもの)の出現数を数える(0なら、ページの形を表示)")
    sdg2.set_defaults(func=cmd_shopify_diagnose)

    ccp = sub.add_parser("cc-pages", help="Common Crawl の最新クロールで、各パターンに合うURLが索引に何ページあるかを調べる")
    ccp.add_argument("--patterns", required=True, help="パターン(空白かカンマ区切り。例: '*.thebase.in *.base.shop')")
    ccp.add_argument("--filter", default="", help="索引への追加の条件(例: '~languages:jpn')")
    ccp.add_argument("--page", type=int, default=0, help="ホスト名の例を取るページ番号")
    ccp.add_argument("--examples", type=int, default=3, help="ホスト名の例の数")
    ccp.add_argument("--delay", type=float, default=colorme.DEFAULT_DELAY)
    ccp.set_defaults(func=cmd_cc_pages)

    sdg = sub.add_parser("site-diagnose", help="店舗サイトの特定商取引法ページの場所と書式を、数店だけ調べる(診断用。項目名とリンク先だけ表示)")
    sdg.add_argument("--hosts", required=True, help="調べるホスト(空白かカンマ区切り)")
    sdg.add_argument("--paths", default="/", help="確認するパス(空白かカンマ区切り。例: '/tokushoho /about')")
    sdg.add_argument("--delay", type=float, default=3.0, help="リクエスト間隔(秒) (default: 3)")
    sdg.add_argument("--shape-labels", default="", help="これらの項目名(カンマ区切り)の値が、どんな種類か(住所・電話・メール・文字数)を表示する。値は出さない")
    sdg.set_defaults(func=cmd_site_diagnose)

    cdg = sub.add_parser("colorme-diagnose", help="カラーミーショップの店舗情報ページの書式を、数店だけ調べる(診断用。項目名だけ表示)")
    cdg.add_argument("--limit", type=int, default=10, help="調べる店舗数 (default: 10)")
    cdg.add_argument("--delay", type=float, default=3.0, help="リクエスト間隔(秒) (default: 3)")
    cdg.set_defaults(func=cmd_colorme_diagnose)

    ch = sub.add_parser("colorme-hosts", aliases=["hosts"], help="集めたホスト名を、1行1ホストのテキストに書き出す(どのモールのDBでも使える)")
    ch.add_argument("--out", default="colorme_hosts.txt")
    ch.set_defaults(func=cmd_colorme_hosts)

    adg = sub.add_parser("anamall-diagnose", help="読み取れなかった ANA Mall の店舗ガイドの書式を調べる(診断用。値は出さない)")
    adg.add_argument("--codes", required=True, help="店舗コード(空白かカンマ区切り)")
    adg.add_argument("--delay", type=float, default=anamall.DEFAULT_DELAY, help="リクエスト間隔(秒)")
    adg.set_defaults(func=cmd_anamall_diagnose)

    a = sub.add_parser("add-ids", help="店舗IDを手動で追加する")
    a.add_argument("ids", nargs="*")
    a.add_argument("--file", help="店舗IDを1行1つで書いたファイル")
    a.set_defaults(func=cmd_add_ids)

    f = sub.add_parser("fetch", help="未取得の店舗の会社概要ページを取得する")
    f.add_argument("--site", choices=("yahoo", "anamall", "aupay", "rakuten", "colorme", "base", "shopify", "wix"), default="yahoo", help="取得先のモール (default: yahoo)")
    f.add_argument("--delay", type=float, default=None, help="リクエスト間隔(秒)。ランダムに最大50%%上乗せ (既定: yahoo=2秒 / anamall=10秒 / aupay=3秒 / rakuten=3秒 / colorme=2秒 / base=3秒 / shopify=3秒 / wix=3秒)")
    f.add_argument("--shard", default="", help="並列に動かすときの分担「番号/全体の数」(例: 0/3) (default: 分担しない)")
    f.add_argument("--limit", type=int, help="今回取得する最大件数")
    f.add_argument("--retry-errors", action="store_true", help="前回エラーだった店舗も再取得")
    f.add_argument("--reparse-below", type=int, default=0, help="パーサーの版(pv)がこの数より古く、会社名か住所が空の店舗も取り直す(Shopify用)")
    f.add_argument("--backfill", metavar="項目", help="未取得の店舗のあと、この項目をまだ持たない取得済みの店舗を取り直す(例: inquiryUrl)")
    f.set_defaults(func=cmd_fetch)

    r = sub.add_parser("refresh", help="取得から日数が経った店舗を取り直して、変更・閉店を記録する")
    r.add_argument("--older-than-days", type=float, default=30, help="取得からこの日数が経った店舗が対象 (default: 30)")
    r.add_argument("--site", choices=("yahoo", "anamall", "aupay", "rakuten", "colorme", "base", "shopify", "wix"), default="yahoo", help="取得先のモール (default: yahoo)")
    r.add_argument("--delay", type=float, default=None, help="リクエスト間隔(秒)。ランダムに最大50%%上乗せ (既定: yahoo=2秒 / anamall=10秒 / aupay=3秒 / rakuten=3秒 / colorme=2秒 / base=3秒 / shopify=3秒 / wix=3秒)")
    r.add_argument("--shard", default="", help="並列に動かすときの分担「番号/全体の数」(例: 0/3) (default: 分担しない)")
    r.add_argument("--limit", type=int, help="今回チェックする最大件数")
    r.set_defaults(func=cmd_refresh)

    ch = sub.add_parser("changes", help="更新チェックで見つかった変更の履歴を表示/CSV出力する")
    ch.add_argument("--since-days", type=float, default=30)
    ch.add_argument("-n", type=int, default=30, help="画面に表示する最大件数")
    ch.add_argument("--out", help="全件をこのCSVに出力する")
    ch.set_defaults(func=cmd_changes)

    cf = sub.add_parser("caa-fetch", help="消費者庁の執行事例(特定商取引法の行政処分)の一覧をCSVにする")
    cf.add_argument("--out", default="caa_actions.csv")
    cf.add_argument("--delay", type=float, default=caa.DEFAULT_DELAY)
    cf.set_defaults(func=cmd_caa_fetch)
    cm = sub.add_parser("caa-match", help="集めた店舗の会社名を、執行事例の事業者名と照合する")
    cm.add_argument("--actions", action="append", default=None, help="処分の一覧CSV(caa-fetch / gov-fetch の出力)。複数指定できる (default: caa_actions.csv)")
    cm.add_argument("--source", action="append", default=[], help="モール=DBのパス(例: yahoo=shops.db)。複数指定できる")
    cm.add_argument("--out", default="caa_matches.csv")
    cm.set_defaults(func=cmd_caa_match)

    gf = sub.add_parser("gov-fetch", help="各省庁・機関の行政処分・警告の一覧を集めてCSVにする(消費者庁の執行状況、金融庁の無登録業者 など)")
    gf.add_argument("--source", action="append", choices=sorted(gov.SOURCES), help="集める情報源(複数指定できる。省略すると mlit 以外の全部。mlit は時間がかかるので、指定したときだけ)")
    gf.add_argument("--out", default="gov_actions.csv")
    gf.add_argument("--delay", type=float, default=2.0, help="ページ取得の間隔(秒)")
    gf.set_defaults(func=cmd_gov_fetch)

    e = sub.add_parser("export", help="取得済みの店舗情報をCSVに出力する")
    e.add_argument("--out", default="shops.csv")
    e.add_argument("--format", choices=("sample", "full"), default="sample",
                   help="sample=指定の列(店舗×カテゴリーごとに1行) / full=全項目(1店舗1行)")
    e.add_argument("--site", choices=("yahoo", "anamall", "aupay", "rakuten", "colorme", "base", "shopify", "wix"), default="yahoo", help="CSVを作るモール (default: yahoo)")
    e.add_argument("--include-closed", action="store_true", help="閉店・削除を検出した店舗(最後に取れた内容)も出力に含める")
    e.add_argument("--join-categories", action="store_true", help="店舗ごとに1行にして、カテゴリーを「 | 」でつなぐ(sample 形式のとき。既定はカテゴリーごとに1行)")
    e.add_argument("--gbiz-csv", metavar="CSV", help="gbiz-export で作った1社1行のCSV(S3の gbiz/gbiz_companies_latest.csv)から、法人情報の列を足す")
    e.add_argument("--gbiz", action="store_true", help="gbiz-enrich で DB に保存した法人情報(法人番号・従業員数・企業ホームページ・業種)の列を足す")
    e.add_argument("--caa", metavar="CSV", action="append", help="caa-fetch / gov-fetch で作った処分の一覧CSV(複数指定できる)。指定すると、会社名が一致した店舗に「処分歴」「処分歴の根拠法令」列を足す")
    e.set_defaults(func=cmd_export)

    m = sub.add_parser("sample", help="取得済みの店舗をランダムに数件表示する")
    m.add_argument("-n", type=int, default=5)
    m.set_defaults(func=cmd_sample)

    pr = sub.add_parser("probe", help="取得できなかったサイトに、この環境からアクセスして、どう返るかを確認する")
    pr.add_argument("file", nargs="?", default="probe_targets.txt")
    pr.add_argument("--delay", type=float, default=3.0, help="URLごとの間隔(秒)")
    pr.add_argument("--timeout", type=float, default=30.0)
    pr.set_defaults(func=cmd_probe)

    cs = sub.add_parser("contact-stats", help="楽天: メール・問い合わせフォームがある店舗の割合(件数だけ)")
    cs.set_defaults(func=cmd_contact_stats)

    pc = sub.add_parser("pending-count", help="未取得の店舗数だけを表示する")
    pc.add_argument("--backfill", metavar="項目", help="この項目をまだ持たない取得済みの店舗も数える")
    pc.set_defaults(func=cmd_pending_count)

    s = sub.add_parser("status", help="進捗を表示する")
    s.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
