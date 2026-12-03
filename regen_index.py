#!/usr/bin/env python3
# Regenerate the mirror status page (index.html) from the current update.ver.
# Called after the relay push drops new files into the served tree.
import sys
import os

sys.path.insert(0, "/home/eset-mirror")
import sync

root = "/home/eset-mirror/www"
upd = os.path.join(root, "dll", "update.ver")
if not os.path.exists(upd):
    print("no update.ver, skip")
    sys.exit(0)

raw = open(upd, "rb").read()
text = raw.decode("latin-1")
files = sync.parse_update_ver(text)
bv = sync.parse_base_version(text)
sync.write_index_html(os.path.join(root, "index.html"), bv,
                      len(files), sum(files.values()),
                      "relay (client mirror)", "push")
print("index.html: base %.1f, %d files" % (bv, len(files)))
