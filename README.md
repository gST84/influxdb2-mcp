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
| `ADMIN_PASSWORD` / `ADMIN_PASSWORD_FILE` | Settings page password. Always overrides the stored one — use it to reset a forgotten password. |
| `MCP_API_KEY` / `MCP_API_KEY_FILE` | Bearer key for `/mcp`. Always overrides the stored one. Generated if unset. |
| `INFLUX_TOKEN_FILE` | Read the InfluxDB token from a file (e.g. a Docker secret) instead of storing it. Read on every request, so you can rotate it without a restart. |
| `INFLUX_URL`, `INFLUX_ORG`, `INFLUX_TOKEN`, `INFLUX_BUCKET`, `INFLUX_ALLOW_WRITE`, `INFLUX_MAX_ROWS` | Only seed the settings on the very first start. |

### How secrets are stored

| Secret | Stored as |
|---|---|
| Admin password | PBKDF2-SHA256 hash (600,000 iterations, random salt) — never in plain text |
| InfluxDB token | Plain text in `config.json` (mode `600`, container user only), **or** not stored at all when `INFLUX_TOKEN_FILE` is used |
| MCP API key | Plain text in `config.json` — it has to be shown on the settings page |

The token is never sent back to the browser; the page only shows its last 4 characters.
Upgrading from 1.0.x converts a stored plain-text admin password to a hash on first start.

### Docker secrets

Keep the InfluxDB token out of the settings file (and out of `docker-compose.yml`) by giving it
to the container as a Docker secret. Run these steps on the Docker host, in the folder that holds
your `docker-compose.yml`.

**1. Create a folder for secrets**

```bash
mkdir -p secrets && chmod 700 secrets
```

**2. Write the token to a file**

Paste the token at the prompt (it is not shown) and press Enter. This keeps it out of your shell history:

```bash
read -rs -p "InfluxDB token: " T && printf '%s' "$T" > secrets/influx_token.txt && unset T && echo
```

**3. Let the container read it**

The container runs as uid `10001`. With plain Docker Compose, secrets are bind-mounted with the
host file's owner and permissions:

```bash
sudo chown 10001 secrets/influx_token.txt && sudo chmod 400 secrets/influx_token.txt
```

**4. Reference it in `docker-compose.yml`**

```yaml
services:
  influxdb2-mcp:
    image: ghcr.io/gst84/influxdb2-mcp:latest
    container_name: influxdb2-mcp
    restart: unless-stopped
    ports:
      - "8787:8787"
    volumes:
      - influxdb2-mcp-data:/data
    environment:
      INFLUX_TOKEN_FILE: /run/secrets/influx_token   # path inside the container
    secrets:
      - influx_token

secrets:
  influx_token:
    file: ./secrets/influx_token.txt                 # the file from step 2

volumes:
  influxdb2-mcp-data:
```

**5. Restart and check**

```bash
docker compose up -d
docker logs influxdb2-mcp
```

- If a token was stored on the settings page before, the log says
  *"INFLUX_TOKEN_FILE is set: removed the token stored in the settings file."*
- On the settings page the token field is disabled and shows "read from secret file /run/secrets/influx_token".
- **Test with the saved settings** should report "Token OK — … bucket(s) visible".

**Changing the token later:** overwrite the file with step 2 (prefix with `sudo`, as the file now
belongs to uid 10001). No restart needed: the file is read on every request.

**Admin password and API key as secrets:** the same way, with `ADMIN_PASSWORD_FILE` and
`MCP_API_KEY_FILE` pointing to `/run/secrets/<name>` and an extra entry under `secrets:`.

**Troubleshooting**

| Symptom | Cause |
|---|---|
| `Cannot read INFLUX_TOKEN_FILE … Permission denied` | Owner or mode from step 3 is wrong |
| `Cannot read INFLUX_TOKEN_FILE … No such file or directory` | Path under `secrets:` or `INFLUX_TOKEN_FILE` doesn't match |
| `InfluxDB HTTP 401: unauthorized access` | Wrong token in the file, e.g. a missing character or trailing space. An InfluxDB token is usually 88 characters: `sudo wc -c secrets/influx_token.txt` |

Never commit the `secrets/` folder; it is already listed in this repo's `.gitignore`.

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
- Prefer `INFLUX_TOKEN_FILE` (Docker secrets) so the token is not stored in the settings volume.
- Anyone with the API key can query everything the InfluxDB token can read. Rotate the key on the settings page if it leaks.

## License

[MIT](LICENSE)
