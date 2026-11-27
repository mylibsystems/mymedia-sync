#!/usr/bin/env python3
"""Replace damaged library FLACs with good copies found on a source tree.

The source tree is only ever read.  A damaged library file is matched to a
source file by the PCM MD5 stored in STREAMINFO (falling back to
album/disc/track/title tags + sample count when the MD5 is unset), the source
file must pass `flac -t`, and the damaged file is backed up locally before
being replaced atomically.

  repair_flac.py plan  --lib LIB --src SRC --damaged LIST --report CSV --cache DIR
  repair_flac.py apply --lib LIB --src SRC --damaged LIST --report CSV --cache DIR --backup DIR
"""
import argparse
import csv
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from collections import defaultdict

ZERO_MD5 = "0" * 32
SRC_ROOT = ""


def with_source_retry(fn, *args):
    """Run a read from the source; if the (flaky) reader drops, wait for it to return."""
    deadline = time.time() + 3600
    while True:
        try:
            return fn(*args)
        except OSError as e:
            if time.time() > deadline:
                raise
            print(f"source read failed ({e.__class__.__name__}); waiting for {SRC_ROOT} ...", flush=True)
            while not os.path.isdir(os.path.join(SRC_ROOT, "")) or not os.access(SRC_ROOT, os.R_OK | os.X_OK):
                time.sleep(5)
                if time.time() > deadline:
                    raise
            time.sleep(3)


def read_flac_meta(path):
    """Return (md5hex, total_samples, tags dict) from the metadata blocks."""
    with open(path, "rb") as f:
        if f.read(4) != b"fLaC":
            raise ValueError("not flac")
        md5 = ZERO_MD5
        total = 0
        tags = {}
        while True:
            hdr = f.read(4)
            if len(hdr) < 4:
                break
            last = hdr[0] & 0x80
            btype = hdr[0] & 0x7F
            size = int.from_bytes(hdr[1:4], "big")
            if btype == 0:
                data = f.read(size)
                total = int.from_bytes(data[10:18], "big") & ((1 << 36) - 1)
                md5 = data[18:34].hex()
            elif btype == 4:
                data = f.read(size)
                vlen = struct.unpack("<I", data[:4])[0]
                pos = 4 + vlen
                n = struct.unpack("<I", data[pos:pos + 4])[0]
                pos += 4
                for _ in range(n):
                    ln = struct.unpack("<I", data[pos:pos + 4])[0]
                    pos += 4
                    kv = data[pos:pos + ln].decode("utf-8", "replace")
                    pos += ln
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        tags.setdefault(k.upper(), v)
            else:
                f.seek(size, 1)
            if last:
                break
    return md5, total, tags


def tag_key(tags, total):
    def n(v):
        return (v or "").strip().casefold()

    def num(v):
        try:
            return int((v or "0").split("/")[0])
        except ValueError:
            return 0
    return (n(tags.get("ALBUM")), num(tags.get("DISCNUMBER")) or 1,
            num(tags.get("TRACKNUMBER")), n(tags.get("TITLE")), total)


def flac_ok(path):
    return subprocess.run(["flac", "-t", "-s", path], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def index_source(src, cache_file):
    """Single-threaded header scan (the card reader fails under parallel load); resumable."""
    known = {}
    if os.path.exists(cache_file):
        known = json.load(open(cache_file))
    paths = []
    for root, _dirs, files in with_source_retry(lambda: list(os.walk(src))):
        for name in files:
            if name.lower().endswith(".flac") and not name.startswith("._"):
                paths.append(os.path.join(root, name))
    todo = 0
    for p in paths:
        if p not in known:
            try:
                md5, total, tags = with_source_retry(read_flac_meta, p)
                known[p] = [md5, total, tags]
            except ValueError:
                known[p] = None
            todo += 1
            if todo % 500 == 0:
                json.dump(known, open(cache_file, "w"))
                print(f"indexed {todo} new / {len(paths)} total", flush=True)
    json.dump(known, open(cache_file, "w"))
    by_md5 = defaultdict(list)
    by_tag = defaultdict(list)
    for p in paths:
        meta = known.get(p)
        if not meta:
            continue
        md5, total, tags = meta
        if md5 != ZERO_MD5:
            by_md5[md5].append(p)
        by_tag[tag_key(tags, total)].append(p)
    print(f"indexed {len(paths)} source flac files", flush=True)
    if not paths:
        sys.exit("no source flac files found; is the source mounted?")
    return by_md5, by_tag


def cached_source(path, cache_dir):
    """Copy a source file to local cache (read once from the card) and return its path."""
    dst = os.path.join(cache_dir, hashlib.sha1(path.encode()).hexdigest() + ".flac")
    if not os.path.exists(dst):
        tmp = dst + ".part"
        with_source_retry(shutil.copyfile, path, tmp)
        os.replace(tmp, dst)
    return dst


def match(lib_path, by_md5, by_tag):
    try:
        md5, total, tags = read_flac_meta(lib_path)
    except Exception as e:
        return None, f"library header unreadable: {e}"
    if md5 != ZERO_MD5 and by_md5.get(md5):
        return by_md5[md5], "md5"
    cands = by_tag.get(tag_key(tags, total), [])
    if cands:
        return cands, "tags+samples"
    return None, "no source match"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["plan", "apply"])
    ap.add_argument("--lib", required=True)
    ap.add_argument("--src", required=True)
    ap.add_argument("--damaged", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--backup")
    ap.add_argument("--cache", required=True, help="local dir for index + copied source files")
    a = ap.parse_args()
    if a.mode == "apply" and not a.backup:
        sys.exit("--backup is required for apply")

    damaged = [l.rstrip("\n") for l in open(a.damaged, encoding="utf-8") if l.strip()]
    global SRC_ROOT
    SRC_ROOT = a.src
    os.makedirs(a.cache, exist_ok=True)
    by_md5, by_tag = index_source(a.src, os.path.join(a.cache, "index.json"))
    src_ok = {}
    local = {}

    rows = []
    done = 0
    for rel in damaged:
        rel = rel[2:] if rel.startswith("./") else rel
        lib_path = os.path.join(a.lib, rel)
        cands, how = match(lib_path, by_md5, by_tag)
        status, chosen = how, ""
        if cands:
            good = None
            for c in cands:
                if c not in src_ok:
                    local[c] = cached_source(c, a.cache)
                    src_ok[c] = flac_ok(local[c])
                if src_ok[c]:
                    good = c
                    break
            if good:
                chosen, status = good, f"replaceable ({how})"
            else:
                status = "source copy is also damaged"
        if a.mode == "apply" and chosen:
            try:
                bpath = os.path.join(a.backup, rel)
                os.makedirs(os.path.dirname(bpath), exist_ok=True)
                if not os.path.exists(bpath):
                    shutil.copy2(lib_path, bpath)
                if sha256(bpath) != sha256(lib_path):
                    raise RuntimeError("backup mismatch")
                tmp = lib_path + ".repair-tmp"
                shutil.copyfile(local[chosen], tmp)
                if sha256(tmp) != sha256(local[chosen]) or not flac_ok(tmp):
                    os.remove(tmp)
                    raise RuntimeError("new copy failed verification")
                os.replace(tmp, lib_path)
                if not flac_ok(lib_path):
                    raise RuntimeError("replaced file fails flac -t")
                status = "REPLACED"
            except Exception as e:
                status = f"FAILED: {e}"
        rows.append((rel, status, chosen))
        done += 1
        if done % 50 == 0:
            print(f"{done}/{len(damaged)}", flush=True)

    with open(a.report, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["library_file", "status", "source_file"])
        w.writerows(rows)
    counts = defaultdict(int)
    for _r, s, _c in rows:
        counts[s] += 1
    for s, n in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"{n:5d}  {s}")


if __name__ == "__main__":
    main()
