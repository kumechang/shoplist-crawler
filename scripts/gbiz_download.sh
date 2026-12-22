#!/usr/bin/env bash
# gBizINFO の「データダウンロード」から、情報種別ごとの全件CSV(ZIP)を <種別>.zip に保存する。
#   scripts/gbiz_download.sh Kihonjoho Zaimujoho ...      env: GBIZINFO_API_TOKEN(アクセストークン)
# 種別: Kihonjoho(基本) Jigyousyojoho(事業所) TodokedeNinteijoho(届出・認定) Hyoshojoho(表彰) Hojokinjoho(補助金) Chotatsujoho(調達)
#       Tokkyojoho(特許) Zaimujoho(財務) Shokubajoho(職場)
set -u
[ -n "${GBIZINFO_API_TOKEN:-}" ] || { echo "::error::GBIZINFO_API_TOKEN が未設定です"; exit 1; }
echo "::add-mask::$GBIZINFO_API_TOKEN"
UA="shoplist-crawler/0.1 (personal use)"
for kind in "$@"; do
  rm -f jar.txt
  curl -s -A "$UA" -c jar.txt -o /dev/null https://info.gbiz.go.jp/hojin/DownloadTop
  code=$(curl -s -A "$UA" -b jar.txt -c jar.txt -o "$kind.zip" -w "%{http_code}" -X POST https://info.gbiz.go.jp/hojin/Download \
    --data-urlencode "downfile=$kind" --data-urlencode "meta=" --data-urlencode "downenc=UTF-8" \
    --data-urlencode "downtype=zip" --data-urlencode "isZip=on" --data-urlencode "apiToken=$GBIZINFO_API_TOKEN")
  echo "$kind: HTTP $code / $(stat -c %s "$kind.zip") bytes"
  unzip -tq "$kind.zip" >/dev/null 2>&1 || { echo "::error::$kind のZIPを取得できませんでした(トークン・メンテナンス・仕様変更の可能性)"; exit 1; }
  sleep 5
done
rm -f jar.txt
