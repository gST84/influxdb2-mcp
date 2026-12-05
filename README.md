# influxdb2-mcp

[![Docker image](https://github.com/gST84/influxdb2-mcp/actions/workflows/docker.yml/badge.svg)](https://github.com/gST84/influxdb2-mcp/actions/workflows/docker.yml)

An [MCP](https://modelcontextprotocol.io) server for **InfluxDB 2.x**, packaged as a Docker app with a
web page for its settings. Connect Claude (or any MCP client) to your InfluxDB and let it explore
buckets, measurements and tags, and run Flux queries.

- Streamable HTTP transport (`/mcp`), protected with a bearer API key
- Web settings page (`/`) behind a login: InfluxDB URL, org, token, default bucket, row limit, write access
- "Test connection" button and copy-paste client config on the page
- Read-only by default; a write tool can be turned on
- Single Python file, standard library only — no dependencies

## Quick start

With Docker Compose (uses the prebuilt image for amd64, arm64 and armv7):

```bash
curl -O https://raw.githubusercontent.com/gST84/influxdb2-mcp/main/docker-compose.yml
docker compose up -d
docker logs influxdb2-mcp      # shows the generated admin password on first start
```

Or with plain Docker:

```bash
docker run -d --name influxdb2-mcp --restart unless-stopped \
  -p 8787:8787 -v influxdb2-mcp-data:/data \
  ghcr.io/gst84/influxdb2-mcp:latest
```

To build from source instead: clone the repo, uncomment `build: .` in `docker-compose.yml`
(and comment out `image:`), then run `docker compose up -d --build`.

Open `http://<host>:8787/`, log in as **admin**, and fill in:

| Setting | Example |
|---|---|
| InfluxDB URL | `http://192.168.1.10:8086` |
| Organization | `my-org` |
| Default bucket (optional) | `my-bucket` |
| API token | an InfluxDB API token — a **read-only** token is enough |

Click **Test with the saved settings** to check the connection.

## Connect a client

The settings page shows the exact command and API key. For Claude Code:

```bash
claude mcp add --transport http influxdb2 http://<host>:8787/mcp \
  --header "Authorization: Bearer <api-key>"
```

JSON config for clients that use one:

```json
{
  "mcpServers": {
    "influxdb2": {
      "type": "http",
      "url": "http://<host>:8787/mcp",
      "headers": { "Authorization": "Bearer <api-key>" }
    }
  }
}
```

## Tools

| Tool | What it does |
|---|---|
| `health` | Checks whether InfluxDB is reachable |
| `list_buckets` | Buckets and their retention |
| `list_measurements` | Measurements in a bucket |
| `list_fields` | Field keys of a measurement |
| `list_tag_keys` | Tag keys (optionally per measurement) |
| `list_tag_values` | Values of a tag, with an optional substring filter |
| `query_flux` | Runs any Flux query, returns CSV (row limit applies) |
| `field_history` | History of one field, with tag filters and optional `aggregateWindow` |
| `write_line_protocol` | Writes line protocol — only when enabled on the settings page |

## Configuration

Settings live in `/data/config.json` inside the container (a Docker volume, file mode `600`).
Environment variables:

| Variable | Purpose |
|---|---|
| `PORT` | HTTP port (default `8787`) |
| `ADMIN_PASSWORD` | Settings page password. Always overrides the stored one — use it to reset a forgotten password. |
| `MCP_API_KEY` | Bearer key for `/mcp`. Always overrides the stored one. Generated if unset. |
| `INFLUX_URL`, `INFLUX_ORG`, `INFLUX_TOKEN`, `INFLUX_BUCKET`, `INFLUX_ALLOW_WRITE`, `INFLUX_MAX_ROWS` | Only seed the settings on the very first start. |

## Running without Docker

```bash
CONFIG_PATH=./config.json python3 server.py           # HTTP server + settings page on :8787
```

Or as a local stdio MCP server:

```bash
INFLUX_URL=http://localhost:8086 INFLUX_ORG=my-org INFLUX_TOKEN_FILE=~/.influx-token \
  python3 server.py --stdio
```

## Updating

```bash
docker compose pull && docker compose up -d
```

Images are tagged `latest` (main branch), `X.Y.Z` and `X.Y` (releases) and `sha-<commit>`.

## Security notes

- Traffic is plain HTTP. Outside a trusted network, put a reverse proxy with HTTPS in front;
  `X-Forwarded-Proto` and `X-Forwarded-Host` are honoured for the URLs shown on the page.
- Use a read-only InfluxDB token unless you need the write tool.
- Anyone with the API key can query everything the InfluxDB token can read. Rotate the key on the settings page if it leaks.

## License

[MIT](LICENSE)
