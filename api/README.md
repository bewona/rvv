# rvv-api: personal links for the Claude widgets

`app.py` (Python standard library + SQLite) serves `/w/<key>` (personal instruction page), `/api/<key>/today`
(live widget data), and `/admin` (issue, extend, reopen, revoke links). The static site stays on nginx; Caddy sends
only `/w/*`, `/api/*` and `/admin*` here. See the docstring at the top of `app.py` for the rules.

Data: `data/words.json` and `data/signs.json`, built from `../index.html` with `node tools/build-widget.mjs`.

## Server (149.56.13.250)

`/opt/rvv/docker-compose.yml` service:

```yaml
  rvv-api:
    build: ./site/api
    restart: unless-stopped
    env_file: ./api.env          # ADMIN_PASSWORD=..., set by the owner, chmod 600
    volumes:
      - ./data:/data             # rvv.sqlite
    networks:
      proxy:
        aliases: [rvv-api]
```

Caddy (`/opt/dhm/Caddyfile`, block `rvv.snapko.nl`): `@api path /w/* /api/* /admin*` and `reverse_proxy @api rvv-api:8080`
before the static `reverse_proxy rvv-web:80`.

Update: `cd /opt/rvv/site && git pull --ff-only && cd .. && docker compose up -d --build rvv-api`.

Backup: `/opt/rvv/data/rvv.sqlite`.
