# MS365 Endpoint Collector

[日本語](README.ja.md)

Microsoft 365 FQDNs and IP prefixes, in a form your firewall can read.

Microsoft publishes the addresses used by Microsoft 365 through a
[web service](https://learn.microsoft.com/microsoft-365/enterprise/microsoft-365-ip-web-service).
This tool downloads that list, checks for a new version every hour, and serves it
as JSON and as plain-text lists (EDL). Use it for local breakout, firewall, or
SD-WAN rules.

It is a single Python file and keeps only the latest list, in memory.

## Install

Requires Python 3.10+ and HTTPS access to `endpoints.office.com`.

```bash
git clone https://github.com/y-kzm/ms365-endpoint-collector.git
cd ms365-endpoint-collector
python3 -m venv .venv
.venv/bin/pip install .
```

## Usage

```bash
.venv/bin/ms365-endpoint-collector
curl http://localhost:8000/edl/ipv4
```

| Option | Environment variable | Default | Description |
|---|---|---|---|
| `--instance` | `M365_INSTANCE` | `Worldwide` | Default instance: `Worldwide`, `China`, `USGovDoD`, `USGovGCCHigh`, `Germany` or `France` |
| `--interval` | | `3600` | Seconds between update checks (min 60) |
| `--client-request-id` | `CLIENT_REQUEST_ID` | random | GUID sent to Microsoft |
| `--host` | `HOST` | `127.0.0.1` | Address to listen on |
| `--port` | `PORT` | `8000` | Port to listen on |
| `--log-level` | | `info` | `debug`, `info`, `warning` or `error` |

> [!WARNING]
> The API has no authentication. If you listen on another address so that a
> firewall can fetch the lists, limit who can reach the port. Anyone who can may
> trigger updates and DNS lookups from this host.

## API

| Endpoint | Returns |
|---|---|
| `GET /edl/{type}` | Plain text, one value per line |
| `GET /endpoints?type={type}` | The same list as JSON. Page with `limit` and `offset` |
| `GET /endpoints/map?fqdn=` | IP prefixes published together with an FQDN |
| `GET /services` | Service names |
| `GET /services/{service}/endpoints` | FQDNs and prefixes of one service. Narrow with `?type=` |
| `GET /dns/resolve?fqdn=` | Current A/AAAA records, from this host's resolver |
| `POST /refresh` | Checks for a new version now |
| `GET /health` | List version, last successful check, and the current update error, if any |

`{type}` is `fqdn`, `ipv4` or `ipv6`. Interactive docs are at `/docs`.

Add `?instance=China` to read another instance. Load it first with
`POST /refresh?instance=China`; it is then kept up to date until a restart.

### Looking up a host name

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

The query can be a wildcard pattern such as `*.office.com`. Published names that
match the query are used first. Published wildcards that cover it are used only if
there are none. Microsoft publishes no IP prefixes for some FQDNs, such as those
behind a CDN; the prefix lists are then empty.

### When Microsoft cannot be reached

The API keeps serving the previous list and retries every minute. Check
`last_error` in `/health` to detect this. After a restart there is no previous
list, so list requests return 503 until the first download succeeds. Make sure your
firewall keeps its last good list in that case.

## Run with systemd

```bash
sudo python3 -m venv /opt/ms365-endpoint-collector
sudo /opt/ms365-endpoint-collector/bin/pip install .
sudo cp ms365-endpoint-collector.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ms365-endpoint-collector
```

To change settings, run `sudo systemctl edit ms365-endpoint-collector`:

```ini
[Service]
Environment=HOST=192.0.2.10 PORT=8000
```

Then restart it:

```bash
sudo systemctl restart ms365-endpoint-collector
```

## Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest
```

## License

[MIT](LICENSE). This project is not affiliated with Microsoft.
