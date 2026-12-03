#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESET update mirror — sync script (stdlib only, Python 3.6+).

Pulls an ESET "dll" repository from an upstream mirror and keeps the local
copy in sync:

  * downloads new / changed module files (.nup), skips ones already in place;
  * writes the cleaned update.ver into the served directory;
  * prunes files that disappeared from the manifest (dead weight);
  * writes a small status page (index.html).

The upstream manifest may reference files two ways and both are handled:

  * absolute  -> file=/businesslatest-rel-sta/.../em041_64_l0.dll.nup
                 URL = <source> + <path>, stored under <root>/<path> (no /)
  * relative  -> file=nod00942D0D.dll.nup
                 URL = <source>/<file_dir>/<name>, stored under <root>/<file_dir>/

Safety properties:
  * module files are immutable by name, so a partial run never corrupts
    existing files — new files are written atomically (.part -> os.replace);
  * pruning happens ONLY after every download succeeded AND the manifest
    parsed to a non-empty file list, so an upstream outage leaves the mirror
    intact at its last good state;
  * on failure the old update.ver stays in place (clients keep working).

Usage:
    python3 sync.py [path/to/eset-mirror.conf]
"""

import os
import re
import sys
import time
import base64
import shutil
import urllib.request
import urllib.error
import urllib.parse
import configparser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONF = os.path.join(SCRIPT_DIR, "eset-mirror.conf")

# Remove these sections from the served update.ver: they reference official
# ESET servers and would let clients reach around the mirror.
STRIP_SECTIONS = re.compile(rb"\[(?:SERVERS|LINKS|HOSTS)\][^\[]*", re.I)

FILE_RE = re.compile(r"^file=(\S+)\s*$", re.M | re.I)
SIZE_RE = re.compile(r"^size=(\d+)\s*$", re.M | re.I)
VERSION_RE = re.compile(r"^version=(\S+)", re.M | re.I)

_log_handle = None


def log(msg):
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    if _log_handle is not None:
        _log_handle.write(line + "\n")
        _log_handle.flush()


def cfg_get(cfg, section, key, default=None):
    try:
        return cfg.get(section, key)
    except (configparser.NoSectionError, configparser.NoOptionError):
        return default


def strip_userinfo(url):
    """Split http://user:pass@host/ -> (http://host/, 'user:pass').

    urllib.request chokes on userinfo in the URL (getaddrinfo failure), so we
    extract it and turn it into Basic auth ourselves.
    """
    p = urllib.parse.urlsplit(url)
    if "@" not in p.netloc:
        return url, None
    userinfo, hostport = p.netloc.rsplit("@", 1)
    return urllib.parse.urlunsplit((p.scheme, hostport, p.path, p.query, p.fragment)), userinfo


def fetch(url, ua, auth, dest, timeout, retries):
    """Download *url* to *dest* atomically. Returns (ok, http_status, errmsg)."""
    last_err = "unknown"
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode("utf-8")).decode("ascii"))
        tmp = dest + ".part"
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                with open(tmp, "wb") as fh:
                    shutil.copyfileobj(resp, fh, 256 * 1024)
            os.replace(tmp, dest)
            return True, status, None
        except urllib.error.HTTPError as e:
            last_err = "HTTP %s" % e.code
            if e.code in (400, 401, 404, 410):
                return False, e.code, last_err
        except Exception as e:
            last_err = str(e)
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        if attempt < retries - 1:
            time.sleep(2 * (attempt + 1))
    return False, 0, last_err


def parse_update_ver(text):
    """Return {file_path: size} for every file= entry in the manifest."""
    out = {}
    for block in re.split(r"(?m)^\[[^\]]+\]\s*$", text)[1:]:
        mf = FILE_RE.search(block)
        ms = SIZE_RE.search(block)
        if mf:
            name = mf.group(1).strip()
            size = int(ms.group(1)) if ms else -1
            out[name] = size
    return out


def parse_base_version(text):
    """'Base version' = max numeric version= across sections (like pynod)."""
    best = 0.0
    for m in VERSION_RE.finditer(text):
        tok = m.group(1).split()[0]
        try:
            best = max(best, float(tok))
        except ValueError:
            pass
    return best


def rewrite_stats_server(raw, port):
    """Point the [STATS_SERVER] line at our own serve port."""
    return re.sub(rb"(?m)^(server=http;main;)\d+(;.*)$",
                  rb"\g<1>%d\g<2>" % port, raw)


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%d B" % n if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0


class Progress(object):
    """Count-based progress indicator.

    Interactive run (stdout is a TTY): draws a live [####----] bar with \\r.
    Background run (systemd / log): writes a summary line every ~5% so the
    log file shows progress without being spammed.
    """

    def __init__(self, total, label="Download"):
        self.total = max(1, total)
        self.done = 0
        self.done_bytes = 0
        self.label = label
        self.tty = sys.stdout.isatty()
        self._last_report = 0

    def tick(self, n=1, nbytes=0):
        self.done += n
        self.done_bytes += nbytes
        self._render()

    def _render(self):
        pct = 100.0 * self.done / self.total
        if self.tty:
            bar_len = 40
            filled = int(bar_len * self.done / self.total)
            bar = "#" * filled + "-" * (bar_len - filled)
            sys.stdout.write("\r%s [%s] %d/%d (%.1f%%) %s" %
                             (self.label, bar, self.done, self.total, pct, human(self.done_bytes)))
            sys.stdout.flush()
        else:
            step = max(1, self.total // 20)   # report ~20 times per run
            if self.done - self._last_report >= step or self.done == self.total:
                log("Progress: %d/%d files (%.1f%%), %s downloaded" %
                    (self.done, self.total, pct, human(self.done_bytes)))
                self._last_report = self.done

    def finish(self):
        if self.tty:
            sys.stdout.write("\n")
            sys.stdout.flush()


# Fallback used if the index.html template is missing next to the script.
_FALLBACK_INDEX = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>ESET update mirror</title>
<style>
 body{{font-family:Arial,Helvetica,sans-serif;background:#111;color:#e6e6e6;margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh}}
 table{{border-collapse:collapse;background:#1c1c19;border:3px solid #565759}}
 td,th{{padding:6px 10px;border:1px solid #3a3a3a;text-align:left}}
 th{{color:#cfe2ff}}
</style></head><body><table>
<tr><th colspan="2">ESET update mirror</th></tr>
<tr><td>Source</td><td>__SOURCE__</td></tr>
<tr><td>Base version</td><td>__BASE_VERSION__</td></tr>
<tr><td>Files in base</td><td>__FILES__</td></tr>
<tr><td>Base size</td><td>__SIZE__</td></tr>
<tr><td>Last sync</td><td>__LAST_SYNC__</td></tr>
<tr><td>This run</td><td>__THIS_RUN__</td></tr>
</table></body></html>"""


def write_index_html(path, base_version, nfiles, total_size, source, run):
    """Write the status page, filling index.html next to the script.

    Placeholders __SOURCE__, __BASE_VERSION__, __FILES__, __SIZE__,
    __LAST_SYNC__, __THIS_RUN__ are substituted. Falls back to a built-in
    template if index.html is missing.
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tpl_path = os.path.join(SCRIPT_DIR, "index.html")
    try:
        tpl = open(tpl_path, "r", encoding="utf-8").read()
    except OSError:
        tpl = _FALLBACK_INDEX
    html = (tpl
            .replace("__SOURCE__", source)
            .replace("__BASE_VERSION__", ("%.1f" % base_version) if base_version else "n/a")
            .replace("__FILES__", str(nfiles))
            .replace("__SIZE__", human(total_size))
            .replace("__LAST_SYNC__", now)
            .replace("__THIS_RUN__", run))
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(html)
    os.replace(tmp, path)


def main():
    conf_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CONF
    cfg = configparser.ConfigParser(inline_comment_prefixes=("#",))
    cfg.read(conf_path, encoding="utf-8")

    root = cfg_get(cfg, "SERVER", "root", "/home/eset-mirror/www")
    listen = cfg_get(cfg, "SERVER", "listen", "")
    source = (cfg_get(cfg, "SOURCE", "url", "") or "").strip().rstrip("/")
    ua = cfg_get(cfg, "SOURCE", "user_agent", "") or ""
    src_auth = cfg_get(cfg, "SOURCE", "auth", "") or None

    # support http://user:pass@host/ form — urllib chokes on userinfo in the
    # URL, so pull it out and use it as Basic auth ([SOURCE] auth wins if set)
    source, url_auth = strip_userinfo(source)
    if url_auth and not src_auth:
        src_auth = url_auth

    upd_path = (cfg_get(cfg, "SYNC", "update_ver_path", "dll/update.ver") or "").strip("/")
    file_dir = (cfg_get(cfg, "SYNC", "file_dir", "dll") or "").strip("/")
    workers = int(cfg_get(cfg, "SYNC", "workers", "4"))
    retries = int(cfg_get(cfg, "SYNC", "retries", "3"))
    timeout = int(cfg_get(cfg, "SYNC", "timeout", "30"))
    delay = float(cfg_get(cfg, "SYNC", "delay", "0"))
    keep_days = int(cfg_get(cfg, "SYNC", "keep_obsolete_days", "0"))
    rewrite_stats = cfg_get(cfg, "SYNC", "rewrite_stats_server", "1") == "1"

    log_file = cfg_get(cfg, "LOG", "file", "") or ""
    gen_html = cfg_get(cfg, "LOG", "generate_html", "1") == "1"

    global _log_handle
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            _log_handle = open(log_file, "a", encoding="utf-8")
        except OSError as e:
            print("WARN: cannot open log file %s: %s" % (log_file, e))

    if not source:
        log("FATAL: [SOURCE] url is empty - set it in %s" % conf_path)
        sys.exit(1)

    os.makedirs(root, exist_ok=True)

    tmpdir = os.path.join(os.path.dirname(os.path.abspath(root)), "tmp")
    os.makedirs(tmpdir, exist_ok=True)

    upd_local = os.path.join(root, *upd_path.split("/"))
    os.makedirs(os.path.dirname(upd_local), exist_ok=True)

    upd_url = "%s/%s" % (source, upd_path)
    tmp_upd = os.path.join(tmpdir, "update.ver")

    # ---- clean stale .part leftovers ----
    for dirpath, _dn, filenames in os.walk(root):
        for fn in filenames:
            if fn.endswith(".part"):
                try:
                    os.remove(os.path.join(dirpath, fn))
                except OSError:
                    pass

    # ---- 1. fetch manifest ----
    ok, _st, err = fetch(upd_url, ua, src_auth, tmp_upd, timeout, retries)
    if not ok:
        log("ERROR: cannot fetch update.ver from %s (%s). Mirror left intact." % (upd_url, err))
        sys.exit(2)

    raw = open(tmp_upd, "rb").read()
    text = raw.decode("latin-1")
    files = parse_update_ver(text)
    if not files:
        log("ERROR: update.ver parsed to 0 files (upstream may have returned an HTML/error page). Aborting.")
        sys.exit(2)

    base_version = parse_base_version(text)
    log("Manifest OK: %d files, base version %.1f (source %s)" % (len(files), base_version, upd_url))

    # ---- 2. build download plan (absolute vs relative file paths) ----
    authoritative = {upd_path}          # local paths relative to root, / as sep
    tasks = []
    for fp, size in files.items():
        if fp.startswith("/"):
            url_path = fp
            local_rel = fp.lstrip("/")
        else:
            url_path = "/%s/%s" % (file_dir, fp)
            local_rel = "%s/%s" % (file_dir, fp)
        authoritative.add(local_rel)
        url = source + url_path
        dest = os.path.join(root, *local_rel.split("/"))
        if os.path.exists(dest) and (size < 0 or os.path.getsize(dest) == size):
            continue
        tasks.append((fp, size, url, dest))

    log("Downloading %d of %d files" % (len(tasks), len(files)))

    failed = []
    if tasks:
        def dl(task):
            fp, size, url, dest = task
            if delay:
                time.sleep(delay)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            ok, st, e = fetch(url, ua, src_auth, dest, timeout, retries)
            if ok and os.path.exists(dest) and (size < 0 or os.path.getsize(dest) == size):
                return fp, True, None, os.path.getsize(dest)
            return fp, False, e, 0

        progress = Progress(len(tasks), "Sync")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(dl, t) for t in tasks]
            for fut in as_completed(futs):
                fp, ok, e, got = fut.result()
                if ok:
                    progress.tick(1, got)
                else:
                    failed.append((fp, e))
        progress.finish()

    if failed:
        log("ERROR: %d file(s) failed (e.g. %s: %s). NOT writing manifest, NOT pruning." %
            (len(failed), failed[0][0], failed[0][1]))
        sys.exit(3)

    # ---- 3. write cleaned manifest into the served dir ----
    cleaned = STRIP_SECTIONS.sub(b"", raw)
    if rewrite_stats and listen:
        m = re.search(r":(\d+)$", listen)
        if m:
            cleaned = rewrite_stats_server(cleaned, int(m.group(1)))

    tmp_final = upd_local + ".part"
    with open(tmp_final, "wb") as fh:
        fh.write(cleaned)
    os.replace(tmp_final, upd_local)
    log("Manifest written: %s" % upd_local)

    # ---- 4. prune obsolete files ----
    deleted = 0
    kept = 0
    for dirpath, _dn, filenames in os.walk(root):
        for fn in filenames:
            if not fn.endswith(".nup"):
                continue
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if rel in authoritative:
                continue
            if keep_days > 0 and (time.time() - os.path.getmtime(p)) < keep_days * 86400:
                kept += 1
                continue
            os.remove(p)
            deleted += 1
    # remove now-empty directories (bottom-up)
    for dirpath, _dn, _fn in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    log("Pruned obsolete files: %d (kept %d within grace)" % (deleted, kept))

    # ---- 5. status page ----
    total_size = sum(files.values())
    if gen_html:
        run = "downloaded %d / %d files" % (len(tasks), len(files))
        write_index_html(os.path.join(root, "index.html"), base_version,
                         len(files), total_size, source, run)
        log("Status page: %s" % os.path.join(root, "index.html"))

    log("Done. %d files, %s total." % (len(files), human(total_size)))


if __name__ == "__main__":
    main()
