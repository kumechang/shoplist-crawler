# shoplist-crawler

Yahoo!ショッピングの各店舗の「会社概要」ページ
(`https://store.shopping.yahoo.co.jp/<店舗ID>/info.html`) の情報を集める個人用ツールです。

クローラーは次の3種類です。

| | 役割 | コマンド | 動く条件 |
|---|---|---|---|
| ① 新店舗の発見 | カテゴリー×価格帯で商品検索し、店舗IDを集める(粗い価格帯を全カテゴリーで一巡 → 細かい価格帯へ) | `collect-categories` | 初回に全体を検索。以後は `--recrawl-days`(既定30日)より古い検索をやり直す |
| ② 新店舗の情報取得 | まだ会社概要を取得していない店舗を取得する | `fetch` | 未取得の店舗がある間 |
| ③ 既存店舗の情報更新 | 取得から日数が経った店舗を取り直し、変更・閉店を記録する | `refresh` | 取得から `--older-than-days`(既定30日)が経った店舗 |

①で見つけた店舗が②で取得され、③が定期的に取り直します。出力は `export`(CSV)、`changes`(変更履歴)です。

`info.html` には `__NEXT_DATA__` というJSONが埋め込まれているので、HTMLの見た目ではなくそのJSONを読みます。
取得できる主な項目: ストア名/フリガナ/紹介文、評価、会社名、代表者、住所、運営責任者、電話/FAX/メール、営業時間、関連ストアURL。

## セットアップ

```bash
pip install -e '.[dev]'
```

Yahoo!デベロッパーネットワークでアプリケーションを登録し、Client ID(appid)を取得してください(無料)。

```bash
export YAHOO_APP_ID=取得したClientID
```

## 使い方

```bash
# 1. カテゴリーごとに店舗IDを集める(推奨)。デフォルトは すべてのトップカテゴリーの2階層目/3階層目
shoplist collect-categories --list-only      # まず対象カテゴリーの一覧だけ確認
shoplist collect-categories --estimate       # 各カテゴリーの商品件数を調べ、必要な時間を見積もる
shoplist collect-categories --max-minutes 60 # 実行。中断しても、再実行すると続きから再開
shoplist collect-categories --root-id 13457,2498   # トップカテゴリーを指定(カンマ区切り。13457=ファッション、2498=食品)

# キーワードで集めることもできる / 既にIDを知っている場合は手動で追加
shoplist collect --queries-file queries.example.txt --all-sorts   # 1検索あたり先頭999件まで
shoplist add-ids lafitte

# ② 新店舗の情報取得(Ctrl-Cで止めても、再実行で続きから)
shoplist fetch
shoplist fetch --limit 100          # 試しに100件だけ
shoplist fetch --retry-errors       # 前回エラーだった店舗をやり直す

# ③ 既存店舗の情報更新(取得から30日以上が経った店舗を、古い順に取り直す)
shoplist refresh --limit 500
shoplist refresh --older-than-days 10
shoplist changes --since-days 30    # 検出した変更の履歴(新しい順)。--out changes.csv でCSVに全件出力

# 出力 / 進捗確認 / 数件を表示
shoplist export --out shops.csv     # 下記の11列。店舗×カテゴリーごとに1行
shoplist export --format full --include-closed   # 全項目(1店舗1行)。状態・取得日時つき、閉店した店舗も含む
shoplist status                     # 件数の内訳と、直近30日の新規発見・変更・閉店
shoplist sample -n 5
```

#### ①②③の動き

- **① 新店舗の発見**: 検索の進捗は「カテゴリー×価格帯」ごとにDBに保存され、中断しても続きから再開します。
  `--recrawl-days`(既定30日)より古い進捗は検索し直すので、あとからできた店舗が見つかります(商品検索APIに新着順がないため、全体を見直す形で、時間がかかります)。`--recrawl-days 0` で無効にできます。
  `--max-pass N` で、価格帯の分割を N パス(1〜7。0=最後まで)で打ち切れます。ワークフローの既定は 2 で、1周目は粗い価格帯までで「発見完了」とし、メジャーな店舗を先に取り切ります。細かく取るときは、リポジトリの変数 `YAHOO_MAX_PASS`(0=最後まで)か、手動実行の `max_pass` を増やします(進捗は保存済みなので、続きから進みます)。
  1,000件を超えて分割する範囲では、人気順に加えて `--split-sorts`(既定は `+price,-price,-review_count`)の並び順でも、`--split-items`(ワークフローの既定は200)件ずつ取り(`--split-from-pass`、ワークフローの既定は3: 1周目のパス1〜2は粗く取るため、パス3以降だけ)、人気順の外にいる店舗も拾います(1範囲あたり約16リクエスト)。ログの「並び順追加で新規 N」で効果を確認でき、リポジトリ変数 `YAHOO_SPLIT_SORTS`(`none` で無効)/ `YAHOO_SPLIT_ITEMS` で変えられます。
- **② 新店舗の情報取得**: `fetch` が未取得の店舗を取得します。エラーが20回続くと、アクセス制限などの可能性があるので止まります。
- **③ 既存店舗の情報更新**: `refresh` が取り直して、内容を前回と比べます。電話番号・住所・代表者などが変わっていれば `changes` に記録します
  (評価の点数・件数は頻繁に変わるので、変更とは見なしません)。
  - 取得できていた店舗が404になったら **`closed`(閉店・削除)** にします。最後に取れた内容は消さずに残し、`export --include-closed` で出せます。
  - 閉店した店舗が再びページを持ったら、`ok` に戻して「状態の変更」を記録します。
  - 取得に失敗した店舗は前回のデータを残し、次回また対象になります。
  - 閉店・不明の店舗の再確認は、営業中の店舗の4倍の間隔(既定120日)です。

### 出力するCSVの列

`URL, 会社名（商号）, 郵便番号, 住所, 代表者, ストア名, ストア名（フリガナ）, 運営責任者, お問い合わせ電話番号, お問い合わせメールアドレス, カテゴリー`

- `カテゴリー` は `メンズファッション/その他メンズファッション` のように「2階層目/3階層目」(トップの「ファッション」は省略)。
  1つの店舗が複数カテゴリーで見つかった場合は、カテゴリーごとに行を分けます。カテゴリーが不明な店舗(キーワード検索や手動追加)は空欄の1行です。
- `住所` はページの「お問い合わせ情報」の住所(建物名まで)です。`代表者` は日本語の姓名の間の空白を除いています(例: `伊藤憲博`)。
- 既定では、営業中(`ok`)の店舗だけ出力します。閉店を検出した店舗を含めるには `--include-closed` を付けてください。
- **取りこぼしを減らす仕組み**: 商品検索APIは1つの検索につき先頭999件までしか返しません。商品数が多いカテゴリーは、**価格帯で分割**して検索します
  (カテゴリー全体 → 0〜499円, 500〜999円, … → それでも999件を超える価格帯は半分ずつ)。各検索が999件に収まるまで割るので、
  カテゴリー内の全商品、つまり全店舗に届きます。同じ価格の商品が999件を超える場合だけ、並び順を変えて取れるだけ取ります。
  代わりにリクエスト数が増えます。`--estimate` で見積もってから実行してください。
- 進捗(どのカテゴリー×価格帯まで終わったか)はDBに保存され、中断しても続きから再開します。

データは `shops.db`(SQLite)に保存されます(`--db` で変更可)。`raw_json` に店舗情報の生データを保存しているので、
後から別の項目が欲しくなってもページを再取得する必要はありません。

## GitHub Actionsで動かす

`.github/workflows/crawl.yml` が、6時間おき(12:17 / 18:17 / 0:17 / 6:17 JST)と手動実行(Actions タブ → crawl → Run workflow)で動きます。

**初回設定**: リポジトリの Settings → Secrets and variables → Actions に2つ登録してください。

| Secret | 内容 |
|---|---|
| `YAHOO_APP_ID` | Yahoo!デベロッパーネットワークのClient ID |
| `DB_PASSPHRASE` | データ暗号化用のパスフレーズ(長いランダム文字列。控えを必ず保管) |

**流れ**: 前回のArtifactから `shops.db` を復元 → ② `fetch`(最大3時間) → ③ `refresh`(最大90分) → ① `collect-categories`(**残り時間をすべて使う**) → CSV・変更履歴を出力 → **暗号化して**Artifactに保存。
- ②と③は、やることがある分だけ動きます(未取得・更新対象の店舗がなくなれば、すぐ終わります)。
- ①は、ジョブの330分目まで使います。②③が空いた分の時間が、いちばん時間のかかる発見に回ります(②③が忙しい回は、最短で約100分)。
- GitHubホステッドランナーは1回のジョブが最長6時間なので、1回を伸ばすのではなく、実行回数(6時間おき=1日4回)で稼働時間を増やしています。
- 発見は、**まず全カテゴリーを粗い価格帯で一巡**し、そのあとで細かい価格帯へ進みます(1つのカテゴリーを掘り尽くしてから次へ行く方式より、新しい店舗が早く多く見つかります)。
- どのステップも進捗を保存して打ち切り、次回は続きから再開します。

**対象カテゴリー**: 既定では、**すべてのトップカテゴリー**(ファッション、食品、日用品など)の、2階層目・3階層目を、検索の単位にします。カテゴリーの一覧は、DBに30日間キャッシュします
(取得に約10分かかるため)。ファッションは、すでに進んだ進捗が残っているので、新しいカテゴリーから先に、粗い価格帯で一巡します。
手動実行の入力: `chain`(連続実行するか。既定 false)、`collect_minutes`(①に使う最大時間。実際は残り時間の範囲内。動作確認では5などに)、`root_id`(トップ階層のカテゴリID。既定 `all`=すべてのトップカテゴリー。13457,2498 のようにカンマ区切りも可)、`limit`(②の最大件数)、`refresh_limit` / `refresh_days`(③の最大件数 / 何日経った店舗を対象にするか)、`recrawl_days`(①のやり直し間隔)、`max_pass`(①で価格帯の分割を何パスまで進めるか)。
収集に何日かかるかは、`shoplist collect-categories --estimate` の見積もりで確認してください。
1回の実行で取れる店舗数の目安(1店舗あたり約2.9秒): ② 約2,500店舗 / ③ 約1,900店舗。1日4回なら、③は30日で約23万店舗分あります。

**連続実行(自動で次の実行を起動)**: GitHub の cron は、遅れたり飛ばされたりします(実測で、1日4回の予定が1日1〜2回程度でした)。
そこで、定期実行(schedule)の最後に「やることが残っていれば、次の実行を自分で起動する」工程を入れています。次の実行は、同時実行の制限で、前の実行が終わるまで待機します。cron は予備として残しています。
- 次を起動するのは、**未取得の店舗がある**、または**発見が最後まで終わっていない**ときだけです。どちらも終わっていれば止まります。
- 次のときは起動しません: ②の取得が失敗した(アクセス制限など) / ①の発見が失敗した(429など。叩き続けないため) / アップロードに失敗した / 実行をキャンセルした。
- 手動実行は、入力の `chain` を `true` にしたときだけ連続実行します(動作確認の実行が、勝手に続かないように、既定は `false`)。
- **止めたいとき**: Actions の `crawl` で `Disable workflow` を押す。または、リポジトリの Settings → Secrets and variables → Actions → Variables に `CRAWL_CHAIN` = `false` を作る(実行中の分が終わったあと、連続実行だけが止まります)。
- 発見が終わって未取得もなくなれば、連続実行は自然に止まり、あとは cron(6時間おき)の定期実行だけになります。

**重要: このリポジトリはpublicです。** Artifactは誰でもダウンロードできるため、代表者名・メール・電話番号を含むDBとCSVは
`DB_PASSPHRASE` で暗号化したものだけを保存します。平文のデータはコミットもアップロードもしないでください。
`DB_PASSPHRASE` を失う、または変えると、過去のデータは復号できなくなります。

結果の取り出し(Actionsの実行ページ → Artifacts → `shops-data` をダウンロードして展開):

```bash
export DB_PASSPHRASE='設定したパスフレーズ'
scripts/crypt.sh dec shops.csv.enc shops.csv              # 指定の11列(営業中のみ)
scripts/crypt.sh dec shops_full.csv.enc shops_full.csv    # 全項目(状態・取得日時つき、閉店した店舗も含む)
scripts/crypt.sh dec changes.csv.enc changes.csv          # ③で検出した変更の履歴
```

DBを復号すれば、ランダムに数件を表示して中身を確認できます。

```bash
scripts/crypt.sh dec shops.db.enc shops.db
shoplist sample -n 5
```

注意:
- Artifactの保存期間は最大90日です。毎日の実行で毎回更新されるので消えませんが、90日以上実行が止まるとデータが失われます。
- publicリポジトリでは、60日間リポジトリへの活動がないとスケジュール実行が自動で無効になります。止まったらActionsタブから再有効化してください。
- GitHubのサーバーのIPからだと、Yahoo側にアクセスを弾かれる可能性があります。まず手動実行で、`limit` を小さく(例: 20)して試してください。

## ANA Mall(約250店舗)

Yahoo とは別のDB・別のワークフロー(`.github/workflows/anamall.yml`)で動かします。同時に動いても衝突しません。

```bash
shoplist --db anamall.db anamall-discover                 # ショップ一覧(1ページ)から店舗コードを集める
shoplist --db anamall.db fetch --site anamall --limit 5  # 店舗ガイドから会社情報を取得(10秒おき)
shoplist --db anamall.db refresh --site anamall --older-than-days 6   # 取り直して変更・閉店を記録
shoplist --db anamall.db export --site anamall --out anamall.csv       # Yahoo と同じ11列
```

- 取得元: ショップ一覧 `https://anamall.ana.co.jp/feature/shops.aspx` と、店舗ごとの `.../shop/shop/guide.aspx?shop=<4桁コード>`。
- 取れる項目: 販売事業者名、ショップ名、所在地(〒付き)、代表者、店舗運営責任者、電話・FAX・メール(「お問い合わせ先」欄に店舗が書いている場合)。
- **店舗ガイドの書式は、店舗ごとに違います**(「販売事業者名 : …」「●販売事業者名：…」「【販売事業者名】」の次の行に値、「販売業者」「事業責任者」など)。違いは吸収していますが、項目ではなく**文章で書かれた店舗は読めません**。読めなかった店舗は `error` として記録し、実行は止めません(`shoplist --db anamall.db status` で件数、`fetch --site anamall --retry-errors` で再試行)。店舗によって、代表者や郵便番号など、一部の項目が空になることもあります。
- フリガナはありません(空欄)。カテゴリーは、一覧ページに印がある「ANAグループ」の店舗だけ入ります(ほかは空欄)。
- **アクセス間隔は10秒**です。ANA Mall の `robots.txt` が、AI のクローラー向けに `Crawl-delay: 10` を求めているためです(私のクローラーの名乗りはその一覧にはありませんが、サイトの意図に合わせています)。
- ワークフローは、毎週土曜 18:37 UTC(日曜 3:37 JST)と手動実行で動きます。約250店舗で約45分です。結果は暗号化して、Artifact `anamall-data` に保存します(Yahoo と同じ `DB_PASSPHRASE`)。

## 楽天市場(美容・コスメ)

別のDB・別のワークフロー(`.github/workflows/rakuten.yml`)で動かします。

```bash
shoplist --db rakuten.db rakuten-discover --max-minutes 10       # ジャンルページから店舗IDを集める(中断しても続きから)
shoplist --db rakuten.db fetch --site rakuten --limit 20         # 会社概要(/<店舗ID>/info.html)を取得(3秒おき)
shoplist --db rakuten.db export --site rakuten --out rakuten.csv # Yahoo と同じ11列
```

- **発見**: `https://www.rakuten.co.jp/category/<ジャンルID>/` に載っている店舗を集めます。入口は美容・コスメの8ジャンルで、そのページに出る下位ジャンル(安全上限 `--max-genres`)も見ます。直近200の下位ジャンルの新規店舗が平均2件未満になったら、ジャンルの確認を止めます(`--stop-window` / `--min-new`)。各ジャンルの1ページ目だけなので、店舗数は人気・大手に偏ります。ほかのジャンルを足すときは `--genre <ID>`。
- **取得**: 会社名・郵便番号・住所・電話・代表者・運営責任者(店舗運営責任者)・メールを取ります。フリガナ・カテゴリーの項目はなく、空欄です。楽天のドメインのメールは除き、`privacy@` などの窓口は後回しにします。
- **お問い合わせフォームURL**: 楽天のCSVは、11列のあとに店舗のお問い合わせフォームのURLを付けます。項目を足す前に取得した店舗は、新しい店舗の取得が終わったあとで取り直します(`fetch --backfill inquiryUrl`)。
- **CSVに出さないもの**: 海外事業者(日本の住所でないもの)と、楽天の代理運営の店舗。
- **アクセス**: 3秒おき(最大50%上乗せ)・1本ずつ。403/429を受けたらその回を止め、次の実行も起動しません(プロキシなどでの回避はしません)。`robots.txt` で `/category/` と `/<店舗ID>/info.html` は禁止されていません。利用規約は、自動購入と過度な負荷を禁じています。
- **GitHub Actions**: `rakuten` を `chain` にチェックを入れて実行します。止めるときは Disable workflow か、リポジトリ変数 `RAKUTEN_CHAIN` を `false` に。結果は暗号化して Artifact `rakuten-data` に保存し、S3 の `<S3_PREFIX>/rakuten/rakuten_latest.csv` にも上がります(処分歴の列つき)。
- **ジャンル(カテゴリー)**: 店舗を見つけたジャンルページの名前を、店舗のカテゴリーとして記録します(`ジャンル一覧/第2階層` の形。第3階層以下は、見つけた親のジャンルと同じ名前)。CSVの「カテゴリー」列には、1店舗1行のまま、複数あれば ` | ` でつなぎます(`export --join-categories`)。ジャンルを付ける前に集めた店舗には、`rakuten` ワークフローを `relabel` にチェックを入れて実行すると、全ジャンルのページを見直して付けます(始めたあとは、連続実行の間、自動で続きから。止める基準は使いません)。
- gBizINFO との突き合わせ(従業員数など)と、同じ会社の店舗のまとめは、まだ入れていません。

## au PAY マーケット

Yahoo・ANA Mall とは別のDB・別のワークフロー(`.github/workflows/aupay.yml`)で動かします。

```bash
shoplist --db aupay.db aupay-discover --max-minutes 30        # 店舗名検索で店舗を集める(中断しても続きから)
shoplist --db aupay.db fetch --site aupay --limit 20          # 店舗情報ページを取得(3秒おき)
shoplist --db aupay.db refresh --site aupay --older-than-days 30
shoplist --db aupay.db export --site aupay --out aupay.csv    # Yahoo と同じ11列
```

- **発見**: 店舗の一覧がどこにもないので、店舗名検索(`/bep/m/klists1?sn=…`、30件ずつ。最後のページまで取れる)を、
  1文字ずつ(ひらがな・カタカナ・英数字)かけます。見つかった店舗名に出てくる文字(漢字など)を、新しい検索語に足していきます。
  検索語は Shift_JIS でエンコードして送ります(UTF-8だと「該当なし」になります)。進捗は検索語・ページごとに保存され、中断しても続きから再開します。
- **取得**: 店舗ごとの `/bep/m/kmem?user=<店舗ID>`。項目は、お店の名前、販売事業者名、通信販売業務責任者、個人情報保護責任者、住所、電話番号、FAX番号、メールアドレス(店舗によって、担当部署名・備考もあり)。
- **CSVの空欄**: au PAY には、代表者・ストア名のフリガナ・カテゴリーの項目がないので空欄です。「運営責任者」には「通信販売業務責任者」を入れます。
- **robots.txt**: `/bep/m/kshop?user=*`、`/user/*/list`、価格帯つきの検索などは禁止されています。使うのは、禁止されていない上記の2つだけです。
- **連続実行**: 店舗数が多いので、やることが残っていれば、終わったあとに次の実行を自分で起動します(Yahoo と同じ仕組み)。
  最初の起動は、Actions で `aupay` を、`chain` にチェックを入れて実行します。止めたいときは、`aupay` を Disable workflow にするか、リポジトリ変数 `AUPAY_CHAIN` を `false` にします。
  結果は暗号化して、Artifact `aupay-data` に保存します(同じ `DB_PASSPHRASE`)。

## S3へのアップロード(取得が終わったモールのCSV)

取得が終わったモールは、CSV(Yahoo と同じ11列)を、S3にアップロードできます。(接続のしかたの詳細は [docs/s3-upload.md](docs/s3-upload.md))認証は **GitHub Actions の OIDC**(長期のアクセスキーは使いません)。
いまは au PAY(`aupay.yml`)に入れてあります。リポジトリ変数が未設定なら、何もしません。

**設定(Settings → Secrets and variables → Actions → Variables)**

| 変数 | 内容 | 例 |
|---|---|---|
| `AWS_ROLE_ARN` | OIDCで引き受けるIAMロールのARN | `arn:aws:iam::123456789012:role/…` |
| `AWS_REGION` | バケットのリージョン | `ap-northeast-1` |
| `S3_BUCKET` | バケット名 | |
| `S3_PREFIX` | (任意)保存先のフォルダ。既定 `shops` | `shops` |

**アップロードされるもの**: `s3://<S3_BUCKET>/<S3_PREFIX>/aupay/aupay_YYYYMMDD.csv`(日付つき。履歴として残る)と、`aupay_latest.csv`(いつも最新)。サーバー側の暗号化(SSE-S3)つき。
**ANA Mall**: 同じ変数・同じロールで、`<S3_PREFIX>/anamall/anamall_YYYYMMDD.csv` と `anamall_latest.csv` に上がります(「未取得が0」のとき。毎週土曜の実行のたびに上書き)。
**タイミング(au PAY)**: 「未取得が0」かつ「発見が完了」したとき(週次の更新実行のたびに、更新されたCSVを上書きアップロード)。動作確認では、`aupay` を手動実行して、`force_s3_upload` にチェックを入れると、完了前でもアップロードします。

**IAMロール側の条件**
- 信頼ポリシー: OIDCプロバイダー `token.actions.githubusercontent.com`、`aud` は `sts.amazonaws.com`、`sub` は
  `repo:kumechang@<オーナーID>/shoplist-crawler@<リポジトリID>:ref:refs/heads/<ブランチ名>`
  (このリポジトリのトークンは、オーナーIDとリポジトリIDつきの形式で発行されます。普通の `repo:kumechang/shoplist-crawler:…` では一致せず、
  `Not authorized to perform sts:AssumeRoleWithWebIdentity` になります)。
- 権限: 保存先(`<S3_PREFIX>/*`)への `s3:PutObject`。
- CSVには、代表者名・電話・メールなどの個人情報が含まれます。バケットは**非公開**(パブリックアクセスをすべてブロック)にしてください。

## カラーミーショップ(サブドメインの一覧)

カラーミーショップ(`https://<名前>.shop-pro.jp/`)は、モール形式ではなく、店舗ごとのサブドメインなので、まずホスト名の一覧を集めます(ワークフロー `colorme`)。

- 集め方: **Common Crawl**(公開のWebクロールデータ)の索引(CDX API)に、`*.shop-pro.jp` のURLを問い合わせ、ホスト名だけを取り出して重複を除きます。カラーミーショップ自体には、アクセスしません。
- 見つかるのは、Common Crawl が巡回したことのある店舗だけです。独自ドメインの店舗は含まれません。
- コマンド: `shoplist colorme-discover --crawls 6`(新しい順に6クロール。進捗は保存され、中断しても続きから)、`shoplist colorme-hosts --out colorme_hosts.txt`。
- 出力: Artifact `colorme-hosts`(`colorme_hosts.txt`、1行1ホスト。暗号化なし)と、S3 の `<S3_PREFIX>/colorme/colorme_hosts_latest.txt`(S3の設定があるとき)。
- 初回は多めに(例: `crawls=24`)、毎月の更新は `3` 程度で足ります。毎月5日に自動実行します。

## マナー・注意

- `fetch` はデフォルトで約2〜3秒間隔でアクセスします。`--delay` を短くしすぎないでください。429/5xxは自動で間隔を空けて再試行します。
- 商品検索APIのリクエスト間隔は既定で2秒です。回数制限(429)になった場合は、待ってから再試行し、それでも解けなければ集めた分を保存して中断します(時間を置いて再実行してください。制限の条件は公開されていません)。
- 代表者名・メール・電話番号が含まれます。個人利用の範囲にとどめ、再配布や営業メールの一斉送信などには使わないでください。
- Yahoo!ショッピング/Yahoo!デベロッパーネットワークの利用規約は各自で確認してください。

## テスト

```bash
pytest
```


## 並列実行(シャード)

- **Yahoo(crawl)**: ①の発見を、Client ID の数(いまは3つ。Secret `YAHOO_APP_ID` / `YAHOO_APP_ID_2` / `YAHOO_APP_ID_3`)に分けて並列に動かします。カテゴリーを順番に3つへ割り振り(`collect-categories --shard 番号/全体の数`)、IDごとに別のジョブが動きます。APIの回数制限は、IDごとにかかるためです。②③(店舗のページの取得)は別のジョブ、最後に `merge-db` で1つのDBに統合します。試験は、手動実行の `dry_run`(本番のデータ・S3・連続実行に影響しません)。
- **Color Me Shop / BASE / Shopify**: ①(Common Crawl の索引。共有の無料サービスなので、並列にしない)のあと、②③(各店舗のページの取得)を3つのシャードに分けて並列に動かします(`fetch` / `refresh` の `--shard`)。アクセス先は店舗ごとに別のホストですが、同じサービスの基盤なので、取得の間隔は、シャードごとに従来と同じです(全体では3倍のペース)。
- シャード数を変えるときは、ワークフローの `SHARDS` と、`matrix.shard` の数を合わせます。
