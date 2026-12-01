# S3 へのアップロード(GitHub Actions → AWS、OIDC)

取得が終わったモールの CSV を、S3 にアップロードする仕組みの説明です。
長期のアクセスキーは使わず、**GitHub Actions の OIDC** で、AWS の IAM ロールを一時的に引き受けます。

- 対象: au PAY マーケット(`aupay.yml`)、ANA Mall(`anamall.yml`)。Yahoo は、発見が終わってから同じ形で追加する予定。
- 設定が空のときは、何もしません(アップロードのステップが、スキップされるだけ)。

## 全体の流れ

```
GitHub Actions のジョブ ──(1) OIDCトークンを発行(GitHubが署名)──▶
                         ──(2) sts:AssumeRoleWithWebIdentity ──▶ AWS IAM ロール(信頼ポリシーで検証)
                         ◀──(3) 一時的な認証情報 ──
                         ──(4) aws s3 cp(SSE-S3)──▶ s3://<バケット>/<プレフィックス>/<モール>/…csv
```

## 1. AWS 側の準備(1回だけ)

### 1-1. OIDC プロバイダー

IAM → ID プロバイダ → プロバイダを追加

| 項目 | 値 |
|---|---|
| プロバイダのタイプ | OpenID Connect |
| プロバイダの URL | `https://token.actions.githubusercontent.com` |
| 対象者(Audience) | `sts.amazonaws.com` |

すでに別のリポジトリ用に作ってあれば、再利用できます(アカウントに1つで足ります)。

### 1-2. IAM ロールの「信頼ポリシー」(誰がロールを引き受けられるか)

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<アカウントID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": [
            "repo:<オーナー名>@<オーナーID>/<リポジトリ名>@<リポジトリID>:ref:refs/heads/main",
            "repo:<オーナー名>@<オーナーID>/<リポジトリ名>@<リポジトリID>:ref:refs/heads/<開発ブランチ名>"
          ]
        }
      }
    }
  ]
}
```

**`sub` の書式に注意(今回いちばんはまった点)**

- このリポジトリのトークンは、`sub` が **オーナーIDとリポジトリIDつき** で発行されます。
  - 実際の値の形: `repo:kumechang@<オーナーID>/shoplist-crawler@<リポジトリID>:ref:refs/heads/<ブランチ名>`
  - 普通の形(`repo:kumechang/shoplist-crawler:ref:…`)で書くと、一致せず、次のエラーになります。
    `Could not assume role with OIDC: Not authorized to perform sts:AssumeRoleWithWebIdentity`
- 自分のリポジトリの `sub` を確かめるには、ジョブの中で、トークンの `iss` / `aud` / `sub` だけを表示します(トークン本体は出さない)。

  ```yaml
  - name: Show the OIDC token claims (sub/aud only)
    run: |
      python3 - <<'PY'
      import base64, json, os, urllib.request
      req = urllib.request.Request(
          os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=sts.amazonaws.com",
          headers={"Authorization": "bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
      body = json.load(urllib.request.urlopen(req))["value"].split(".")[1]
      claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
      for k in ("iss", "aud", "sub"):
          print(k, "=", claims.get(k))
      PY
  ```

  (`permissions: id-token: write` が要ります。確認が終わったら、このステップは消してください。)
- ブランチごとに許可する(`…:ref:refs/heads/main` など)のが安全です。
  `…:*` のようにワイルドカードで広げるときは、`StringLike` に変えてください。
- 同じロールを、別のリポジトリでも使うときは、`sub` の配列に、そのリポジトリの値も足します。

### 1-3. IAM ロールの「権限ポリシー」(何ができるか)

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject"],
      "Resource": "arn:aws:s3:::<バケット名>/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::<バケット名>"
    }
  ]
}
```

- アップロードだけなら、`s3:PutObject` が要ります。上のポリシーで足ります。
- KMS のキーで暗号化する設定にした場合は、`kms:GenerateDataKey` などが別に要ります(今は、SSE-S3 なので不要)。

### 1-4. バケット

- **パブリックアクセスをすべてブロック**にしてください。CSV には、代表者名・電話・メールなどの個人情報が含まれます。
- 暗号化は、アップロード時に `--sse AES256`(SSE-S3)を指定します。

## 2. GitHub 側の準備

リポジトリの **Settings → Secrets and variables → Actions → Variables タブ**(Repository variables)に登録します。
**Secrets タブではありません**(ワークフローは `vars.` から読みます)。

| 名前 | 値の例 | 説明 |
|---|---|---|
| `AWS_ROLE_ARN` | `arn:aws:iam::<アカウントID>:role/<ロール名>` | 引き受けるロールの ARN |
| `AWS_REGION` | `ap-northeast-1` | リージョン |
| `S3_BUCKET` | `<バケット名>` | アップロード先のバケット |
| `S3_PREFIX` | `shops/`(任意) | バケット内のフォルダ。空なら `shops/` |

登録場所を間違えると、ワークフローの環境変数が空になり、「S3の設定が未設定なので、アップロードしません」と出て、スキップされます。

注意: リポジトリが public なので、Actions のログは誰でも読めます。変数(`vars.`)の値は、マスクされずにログに出ます。ロール ARN のアカウント ID が気になるなら、ARN を Secret にしてください(`secrets.AWS_ROLE_ARN`)。

## 3. ワークフロー側の仕組み

`aupay.yml` と `anamall.yml` に、同じ3つのステップがあります。

1. **Check whether to upload the CSV to S3** — 変数が揃っていて、アップロードしてよい状態か判定します。
   - au PAY: 「未取得が0」かつ「発見が完了」。
   - ANA Mall: 「未取得が0」。
   - 手動実行で `force_s3_upload` にチェックを入れると、条件を無視して、アップロードします(動作確認用)。
2. **Configure AWS credentials (OIDC)** — `aws-actions/configure-aws-credentials@v4` で、ロールを引き受けます。
3. **Upload CSV to S3** — `aws s3 cp` で、次の2つをアップロードします。

| ファイル | 意味 |
|---|---|
| `s3://<S3_BUCKET>/<S3_PREFIX>/<モール>/<モール>_YYYYMMDD.csv` | 日付つき(履歴として残る) |
| `s3://<S3_BUCKET>/<S3_PREFIX>/<モール>/<モール>_latest.csv` | いつも最新 |

`<モール>` は、`aupay` または `anamall` です。

ジョブには、`permissions: id-token: write` が要ります(OIDC トークンの発行に必要)。

## 4. 動作確認のしかた

1. Actions → 対象のワークフロー(`aupay` / `anamall`)→ **Run workflow**。
2. `force_s3_upload` にチェックを入れて実行します(`anamall` は、再取得を避けるため `refresh_days` を `365` にすると速い)。
3. 実行ログの「Upload CSV to S3」が成功し、`S3にアップロードしました: …` と出れば OK です。
4. S3 のコンソールで、ファイルが入っているか確認します。

## 5. つまずきやすい点(今回、実際に出たもの)

| 症状 | 原因 | 対処 |
|---|---|---|
| 「S3の設定…が未設定なので、アップロードしません」 | 変数を、Variables タブ以外(Secrets など)に登録した/名前が違う | Repository variables に、正しい名前で登録する |
| `Could not assume role with OIDC: Not authorized to perform sts:AssumeRoleWithWebIdentity` | 信頼ポリシーの `sub` が、実際のトークンの `sub` と違う(IDつきの書式) | 1-2 の手順で、実際の `sub` を確認し、信頼ポリシーに合わせる |
| 同じエラー | ブランチを許可していない | `sub` に、そのブランチ(`ref:refs/heads/<ブランチ名>`)を足す |
| アップロードで `AccessDenied` | 権限ポリシーが、バケット/プレフィックスに足りない | 1-3 のポリシーを確認する |

## 6. 個人情報の扱い

- CSV には、代表者名・電話・メールが含まれます。バケットは非公開にし、アクセスできる人を絞ってください。
- 公開リポジトリの Actions ログ・Artifact は、誰でも見られます。ログに値(氏名・会社名など)を出さないでください。DB と CSV の Artifact は、暗号化してから上げています(`scripts/crypt.sh`)。
