#!/usr/bin/env bash
# 店舗CSVに「処分歴」列を足して作り直す(S3アップロードの直前に使う)。
#   scripts/flag_csv.sh <site> <db> <out.csv>
# S3の caa/caa_actions_latest.csv と gov/gov_actions_latest.csv(caa.yml が毎週更新)を取り寄せて、会社名が一致した店舗に「あり」を付ける。
# 執行事例がまだ無い・取り寄せに失敗したときは、何もしない(今のCSVのまま)。env: S3_BUCKET, S3_PREFIX(AWSの認証は済んでいること)
set -u
site="$1"; db="$2"; out="$3"
prefix="${S3_PREFIX:-shops}"; prefix="${prefix%/}"
if aws s3 cp "s3://${S3_BUCKET}/${prefix}/caa/caa_actions_latest.csv" caa_actions.csv --only-show-errors 2>/dev/null; then
  args="--caa caa_actions.csv"
  [ "${WITH_GBIZ:-}" = 1 ] && args="$args --gbiz"  # gbiz-enrich の結果の列も付ける
  # ほかの省庁・機関の一覧(gov-fetch。あれば使う)
  if aws s3 cp "s3://${S3_BUCKET}/${prefix}/gov/gov_actions_latest.csv" gov_actions.csv --only-show-errors 2>/dev/null; then args="$args --caa gov_actions.csv"; fi
  if aws s3 cp "s3://${S3_BUCKET}/${prefix}/mlit/mlit_actions_latest.csv" mlit_actions.csv --only-show-errors 2>/dev/null; then args="$args --caa mlit_actions.csv"; fi
  if shoplist --db "$db" export --site "$site" $args --out "$out.flagged" >/dev/null; then
    mv "$out.flagged" "$out"; echo "「処分歴」列を付けました: $out"
  else
    rm -f "$out.flagged"; echo "::warning::処分歴の列を付けられませんでした($out は付けないまま)"
  fi
else
  echo "執行事例のCSVが S3 に無いので、「処分歴」列は付けません($out)"
fi
