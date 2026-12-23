# MS365 Endpoint Collector

[English](README.md)

Microsoft 365 の FQDN と IP プレフィックスを、ファイアウォールが読める形で配信するツールです。

Microsoft は、Microsoft 365 が使うアドレスを [Web サービス](https://learn.microsoft.com/microsoft-365/enterprise/microsoft-365-ip-web-service)で公開しています。
このツールはそのリストを取得し、1時間ごとに新しい版を確認して、JSON とプレーンテキスト (EDL) で返します。
ローカルブレークアウト、ファイアウォール、SD-WAN のルールに利用できます。

Python ファイル1つで動き、最新のリストだけをメモリ上に持ちます。

## インストール

Python 3.10 以上と、`endpoints.office.com` への HTTPS 接続が必要です。

```bash
git clone https://github.com/y-kzm/ms365-endpoint-collector.git
cd ms365-endpoint-collector
python3 -m venv .venv
.venv/bin/pip install .
```

## 使い方

```bash
.venv/bin/ms365-endpoint-collector
curl http://localhost:8000/edl/ipv4
```

| オプション | 環境変数 | 既定値 | 説明 |
|---|---|---|---|
| `--instance` | `M365_INSTANCE` | `Worldwide` | 既定のインスタンス。`Worldwide`、`China`、`USGovDoD`、`USGovGCCHigh`、`Germany`、`France` のいずれか |
| `--interval` | | `3600` | 新しい版を確認する間隔 (秒、最小 60) |
| `--client-request-id` | `CLIENT_REQUEST_ID` | ランダム | Microsoft に送る GUID |
| `--host` | `HOST` | `127.0.0.1` | 待ち受けアドレス |
| `--port` | `PORT` | `8000` | 待ち受けポート |
| `--log-level` | | `info` | `debug`、`info`、`warning`、`error` のいずれか |

> [!WARNING]
> API に認証はありません。ファイアウォールから取得できるように待ち受けアドレスを変える場合は、ポートに到達できる範囲を制限してください。到達できる人は誰でも、リストの更新と、このホストからの DNS 問い合わせを実行できます。

## API

| エンドポイント | 内容 |
|---|---|
| `GET /edl/{type}` | 1行に1件のプレーンテキスト |
| `GET /endpoints?type={type}` | 同じリストの JSON 形式。`limit` と `offset` で分割取得できる |
| `GET /endpoints/map?fqdn=` | FQDN と一緒に公開されている IP プレフィックス |
| `GET /services` | サービス名の一覧 |
| `GET /services/{service}/endpoints` | 1つのサービスの FQDN とプレフィックス。`?type=` で絞り込み可能 |
| `GET /dns/resolve?fqdn=` | このホストのリゾルバで引いた現在の A/AAAA レコード |
| `POST /refresh` | 新しい版をすぐに確認 |
| `GET /health` | リストの版、最後に確認に成功した時刻、発生中の更新エラー |

`{type}` は `fqdn`、`ipv4`、`ipv6` のいずれかです。対話的なドキュメントは `/docs` で確認できます。

他のインスタンスを読むには `?instance=China` のように指定します。
事前に `POST /refresh?instance=China` で読み込んでください。その後は、再起動するまで自動で更新されます。

### ホスト名から調べる

```console
$ curl 'http://localhost:8000/endpoints/map?fqdn=contoso.sharepoint.com'
{
  "fqdn_query": "contoso.sharepoint.com",
  "instance": "Worldwide",
  "version": "2026113000",
  "matched_fqdns": ["*.sharepoint.com"],
  "ipv4_prefixes": ["104.146.128.0/17", "..."],
  "ipv6_prefixes": ["2603:1061:1300::/40", "..."]
}
```

`*.office.com` のようなワイルドカードでも検索できます。
まず、検索語に一致する公開済みの名前を探します。1つもない場合だけ、検索語を含む公開済みのワイルドカードを使います。
CDN 経由のサービスなど、IP プレフィックスが公開されていない FQDN では、プレフィックスの一覧が空になります。

### Microsoft に接続できないとき

前回のリストを返しながら、1分ごとに再試行します。
失敗しているかどうかは `/health` の `last_error` で確認できます。
再起動の直後は前回のリストがないため、最初の取得に成功するまで、リストの取得には 503 を返します。
その間も、ファイアウォール側が最後に取得したリストを使い続けるように設定してください。

## systemd で動かす

```bash
sudo python3 -m venv /opt/ms365-endpoint-collector
sudo /opt/ms365-endpoint-collector/bin/pip install .
sudo cp ms365-endpoint-collector.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ms365-endpoint-collector
```

設定を変えるには、`sudo systemctl edit ms365-endpoint-collector` で環境変数を指定します。

```ini
[Service]
Environment=HOST=192.0.2.10 PORT=8000
```

その後、再起動して反映します。

```bash
sudo systemctl restart ms365-endpoint-collector
```

## 開発

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest
```

## ライセンス

[MIT](LICENSE)。このプロジェクトは Microsoft とは関係ありません。
