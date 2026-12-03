# eset-mirror

A self-hosted **ESET / NOD32 antivirus update mirror** for Linux: a small
stdlib-only Python script that pulls an ESET `dll` repository from an upstream
mirror and keeps a local copy in sync, served to ESET clients over plain HTTP
(nginx). Scheduled with systemd.

No third-party Python dependencies — runs on stock Python 3.6+ (Rocky/RHEL 8,
Debian 10, etc.).

```
 upstream mirror ──► sync.py ──► /home/eset-mirror/www ──► nginx ──► ESET clients
                        │              (dll/ + per-module subdirs)   (http)
                        └─ (every 6h via systemd timer)
```

## What it does

- Downloads the upstream `update.ver` manifest and every module file (`.nup`)
  it lists, **skipping files already present and byte-size-correct**.
- Handles **both** file reference forms an ESET manifest can use:
  - absolute — `file=/businesslatest-rel-sta/mod_041_.../em041_64_l0.dll.nup`
  - relative — `file=nod00942D0D.dll.nup`
- Writes a **cleaned** `update.ver` into the served tree (strips
  `[SERVERS]` / `[LINKS]` / `[HOSTS]` sections that point at official ESET
  servers, so clients can't reach around your mirror), and optionally rewrites
  the `[STATS_SERVER]` port to your own.
- Prunes files that disappeared from the manifest (configurable grace period).
- Generates a small `index.html` status page.
- Fails safe: module files are immutable by name, so a partial run never
  corrupts an existing file; pruning and manifest replacement happen **only**
  after every download succeeded, so an upstream outage leaves the mirror at
  its last good state.

## Repository layout

```
sync.py                  # the sync script (stdlib only)
regen_index.py           # rebuild status page after an external (relay) push
eset-mirror.conf.example # configuration template — copy to eset-mirror.conf
nginx/eset-mirror.conf   # nginx server block
systemd/eset-mirror.service
systemd/eset-mirror.timer
```

## Requirements

- Linux with Python 3.6+
- nginx (to serve the files)
- systemd (for the scheduled sync; you can also run `sync.py` from cron)

## Deploy

### 1. Install the files

```sh
sudo mkdir -p /home/eset-mirror
sudo cp sync.py regen_index.py /home/eset-mirror/
sudo cp eset-mirror.conf.example /home/eset-mirror/eset-mirror.conf
```

### 2. Configure

```sh
sudo vi /home/eset-mirror/eset-mirror.conf
```

The only mandatory setting is `[SOURCE] url` — the upstream mirror you pull
from. Set:

- `[SOURCE] url` — upstream mirror base URL, e.g. `http://upstream.example.com`
  (may include basic-auth userinfo: `http://user:pass@host`).
- `[SOURCE] user_agent` — **your own ESET client's exact User-Agent** (see
  below). The upstream may route `update.ver` by UA.
- `[SERVER] listen` — `address:port` your mirror is reachable at (must match
  the nginx `listen`; used only to rewrite `[STATS_SERVER]`).

### 3. Install the systemd units (schedule)

```sh
sudo cp systemd/eset-mirror.service systemd/eset-mirror.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now eset-mirror.timer
```

The timer runs every 6 hours with a small randomized delay. Run once
immediately to bootstrap:

```sh
sudo systemctl start eset-mirror.service
```

Check progress / result:

```sh
journalctl -u eset-mirror.service -e
tail -f /home/eset-mirror/log/sync.log
```

### 4. Serve with nginx

```sh
sudo cp nginx/eset-mirror.conf /etc/nginx/conf.d/
# edit server_name, then:
sudo nginx -t && sudo systemctl reload nginx
```

Point your ESET client's update server at `http://your-domain/` (the mirror
serves `dll/update.ver` and the module paths the manifest names).

## Getting your client's User-Agent

The upstream often distinguishes channels by User-Agent, and a hand-written UA
can land on a different channel than a real client's. Use the client's **exact**
UA:

- ESET Endpoint logs its update request UA (look for `EEA Update (...)` /
  `EES Update (...)` lines in its logs / mirror stats), or
- the client's own mirror-cache stats files.

Copy it verbatim into `[SOURCE] user_agent`. The identifying fields
(`PLID`, `SEAT`, `HWF`, `PCODE`, `TDB`, `UBR`) are redacted in the example —
replace them with your client's real values.

## nod vs em format

Two generations of the same database are in the wild and a mirror serves
exactly one of them:

| | `nod` (newer) | `em` + `businesslatest` (older) |
|---|---|---|
| `file=` value | `nod00942D0D.dll.nup` (bare name) | `/businesslatest-rel-sta/.../em041_64_l0.dll.nup` (absolute path) |
| layout | flat under `dll/` | per-module subdirs |
| download URL | `<mirror>/dll/<file>` | `<mirror><file>` (path used as-is) |

`sync.py` handles both. Mirror a source faithfully in its own format — do not
try to rename `em` files to `nod` names (the `nod` name is not derived from the
file content; it is assigned inside ESET).

## Configuration reference

| Section / key | Default | Meaning |
|---|---|---|
| `[SERVER] listen` | — | `address:port` clients reach the mirror at (for `[STATS_SERVER]` rewrite) |
| `[SERVER] root` | `/home/eset-mirror/www` | served directory |
| `[SERVER] auth_user` / `auth_pass` | empty | reserved (auth is enforced in nginx, not the script) |
| `[SOURCE] url` | — | upstream mirror base URL (required) |
| `[SOURCE] user_agent` | — | UA to present to the upstream |
| `[SOURCE] auth` | empty | upstream basic auth `user:pass` (overrides URL userinfo) |
| `[SYNC] update_ver_path` | `dll/update.ver` | manifest path on source and locally |
| `[SYNC] file_dir` | `dll` | dir for relative `file=` names |
| `[SYNC] workers` | `2` | parallel download threads |
| `[SYNC] delay` | `1` | seconds between download starts (throttle) |
| `[SYNC] retries` | `3` | attempts per file |
| `[SYNC] timeout` | `30` | request timeout, seconds |
| `[SYNC] keep_obsolete_days` | `0` | grace before pruning vanished files |
| `[SYNC] rewrite_stats_server` | `1` | rewrite `[STATS_SERVER]` port |
| `[LOG] file` | — | sync log path |
| `[LOG] generate_html` | `1` | write `index.html` status page |

## Security

- This repository contains **no credentials, IPs or upstream URLs**. The real
  deployment values live only in your `eset-mirror.conf` (git-ignored).
- Protect the mirror with nginx `auth_basic` (the example config has the
  lines ready to uncomment) — ESET clients support HTTP Basic auth via an
  `http://user:pass@host/` update-server URL or dedicated username/password
  fields.
- The served `update.ver` has its `[SERVERS]` / `[LINKS]` / `[HOSTS]` sections
  stripped so clients cannot be redirected to the upstream.

## License

MIT
