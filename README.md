# M365 Endpoints Service DB (FastAPI)

Microsoft 365 が公開している [endpoints.office.com](https://endpoints.office.com) の情報を取り込み、  
**FQDN / IP プレフィックス** をシンプルな API として提供するサービスです。  

ローカルブレークアウト(LBO) や FW/SD-WAN の制御リストとして利用できます。

---

## 機能

- Microsoft 公開フィードから最新データを自動取得（`/refresh`）
- FQDN / IP プレフィックスの一覧を JSON / EDL(text/plain) 形式で提供
- FQDN → 同じエンドポイントセットの IP プレフィックスへのマッピング
- ライブ DNS 解決 (A/AAAA)

---

## セットアップ

```bash
# リポジトリ取得
git clone <your-repo-url>
cd service-db

# 必要ライブラリ
pip install -r requirements.txt

# 起動
python3 main.py
```

> 既定では `0.0.0.0:8000` で起動します。  
> Microsoft API は **ClientRequestId (GUID)** が必須です。起動時に自動生成されますが、  
> 固定したい場合は環境変数で指定してください。  
> 
> ```bash
> export CLIENT_REQUEST_ID="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
> ```

---

## API 一覧

### 1. ヘルスチェック
```
GET /health
```

### 2. データ更新（最新バージョン取得）
```
POST /refresh?instance=Worldwide
```

### 3. 一覧取得
```
GET /endpoints?type=fqdn
GET /endpoints?type=ipv4
GET /endpoints?type=ipv6
```

例:
```bash
curl -s "http://127.0.0.1:8000/endpoints?type=fqdn" | python3 -m json.tool
```

### 4. EDL (機器連携用プレーンテキスト)
```
GET /edl/fqdn
GET /edl/ipv4
```

### 5. FQDN → IP プレフィックス マッピング
```
GET /endpoints/map?fqdn=*.teams.microsoft.com
```

返り値例:
```json
{
  "fqdn_query": "*.teams.microsoft.com",
  "instance": "Worldwide",
  "version": "2025073100",
  "matched_fqdns": [
    "teams.microsoft.com",
    "login.teams.microsoft.com"
  ],
  "ipv4_prefixes": [
    "13.107.64.0/18",
    "52.112.0.0/14"
  ],
  "ipv6_prefixes": [
    "2603:1026::/48"
  ]
}
```

### 6. DNS 名前解決 (ライブ)
```
GET /dns/resolve?fqdn=outlook.office.com
```

返り値例:
```json
{
  "fqdn": "outlook.office.com",
  "ipv4": ["40.101.74.2"],
  "ipv6": ["2603:1036:402:400::2"]
}
```

---

## 注意点

- FQDN の中には **対応する IP プレフィックスが公開されていないもの** もあります  
  （例: CDN 経由サービス）。その場合 `ipv4_prefixes` は空になります。
- DB を作り直す場合は `m365_endpoints.db` を削除してから `/refresh` してください。

---

## ライセンス

MIT License
