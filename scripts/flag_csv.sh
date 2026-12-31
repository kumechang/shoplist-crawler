#!/usr/bin/env bash
# 店舗CSVに「処分歴」列と、gBizINFO の法人情報の列を足して作り直す(S3アップロードの直前に使う)。
#   scripts/flag_csv.sh <site> <db> <out.csv> [export に足すオプション(例: --join-categories)]
# S3の caa/caa_actions_latest.csv, gov/gov_actions_latest.csv, mlit/mlit_actions_latest.csv(caa.yml・mlit.yml が更新)を取り寄せて、会社名が一致した店舗に「あり」を付ける。
# S3の gbiz/gbiz_companies_latest.csv(gbiz.yml が毎月更新)があれば、会社名と都道府県で結び付けて 法人番号・従業員数・売上高などの列を足す。
# どれも無い・取り寄せに失敗したときは、何もしない(今のCSVのまま)。env: S3_BUCKET, S3_PREFIX(AWSの認証は済んでいること)
set -u
site="$1"; db="$2"; out="$3"; extra="${4:-}"
prefix="${S3_PREFIX:-shops}"; prefix="${prefix%/}"
args=""; notes=""
if aws s3 cp "s3://${S3_BUCKET}/${prefix}/caa/caa_actions_latest.csv" caa_actions.csv --only-show-errors 2>/dev/null; then
  args="--caa caa_actions.csv"; notes="「処分歴」"
  # ほかの省庁・機関の一覧(gov-fetch。あれば使う)
  if aws s3 cp "s3://${S3_BUCKET}/${prefix}/gov/gov_actions_latest.csv" gov_actions.csv --only-show-errors 2>/dev/null; then args="$args --caa gov_actions.csv"; fi
  if aws s3 cp "s3://${S3_BUCKET}/${prefix}/mlit/mlit_actions_latest.csv" mlit_actions.csv --only-show-errors 2>/dev/null; then args="$args --caa mlit_actions.csv"; fi
else
  echo "執行事例のCSVが S3 に無いので、「処分歴」列は付けません($out)"
fi
if aws s3 cp "s3://${S3_BUCKET}/${prefix}/gbiz/gbiz_companies_latest.csv" gbiz_companies.csv --only-show-errors 2>/dev/null; then
  args="$args --gbiz-csv gbiz_companies.csv"; notes="${notes}法人情報"
fi
[ -n "$args" ] || exit 0
if shoplist --db "$db" export --site "$site" $extra $args --out "$out.flagged" >/dev/null; then
  mv "$out.flagged" "$out"; echo "列を付けました(${notes}): $out"
else
  rm -f "$out.flagged"; echo "::warning::処分歴・法人情報の列を付けられませんでした($out は付けないまま)"
fi
