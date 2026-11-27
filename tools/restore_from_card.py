#!/usr/bin/env python3
"""Restore damaged/missing library tracks from a trusted source tree, keeping the source's format.

For every library track listed as damaged: find the same track on the source (same artist,
album folder prefix, disc.track; else same title), verify the source copy decodes cleanly,
back up the damaged file, put the source file in the library under the library naming
(`DD.TT - Title.<source ext>`), and remove the damaged file.  Then fill tracks that exist on
the source for those albums but not in the library.  The source is only read.

  restore_from_card.py plan|apply --lib LIB --src SRC --damaged CSV --backup DIR
"""
import argparse
import csv
import hashlib
import os
import re
import shutil
import subprocess
import sys
import unicodedata

AUDIO = (".flac", ".mp3", ".m4a")


def norm(s):
    s = unicodedata.normalize("NFKD", s).casefold()
    return re.sub(r"[^\w]+", " ", s).strip()


def flac_audio_intact(path):
    """Decode tolerantly and compare with the PCM MD5 stored in STREAMINFO."""
    with open(path, "rb") as f:
        f.seek(4)
        while True:
            hdr = f.read(4)
            size = int.from_bytes(hdr[1:4], "big")
            if hdr[0] & 0x7F == 0:
                stored = f.read(size)[18:34].hex()
                break
            f.seek(size, 1)
            if hdr[0] & 0x80:
                return False
    if stored == "0" * 32:
        return False
    pr = subprocess.run(["flac", "-d", "-F", "-s", "--force-raw-format", "--endian=little",
                         "--sign=signed", "-o", "-", path], capture_output=True)
    return hashlib.md5(pr.stdout).hexdigest() == stored


def decodes(path):
    if path.lower().endswith(".flac"):
        if subprocess.run(["flac", "-t", "-s", path], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            return True
        return flac_audio_intact(path)  # e.g. trailing ID3 junk after a complete stream
    else:
        cmd = ["ffmpeg", "-v", "error", "-xerror", "-i", path, "-map", "0:a:0", "-f", "null", "-"]
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def direct_sha(p):
    pr = subprocess.Popen(["dd", "if=" + p, "iflag=direct", "bs=1M"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL)
    h = hashlib.sha256()
    for b in iter(lambda: pr.stdout.read(1 << 20), b""):
        h.update(b)
    pr.wait()
    return h.hexdigest()


def parse(name):
    m = re.match(r"0?(\d+)\.(\d+) - (.*)\.(flac|mp3|m4a)$", name, re.I)
    return (int(m[1]), int(m[2]), m[3], "." + m[4].lower()) if m else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["plan", "apply"])
    ap.add_argument("--lib", required=True)
    ap.add_argument("--src", required=True)
    ap.add_argument("--damaged", required=True)
    ap.add_argument("--backup", required=True)
    a = ap.parse_args()

    src_dirs = {}
    by_title = {}
    for artist in os.listdir(a.src):
        ap_ = os.path.join(a.src, artist)
        if not os.path.isdir(ap_):
            continue
        for album in os.listdir(ap_):
            dp = os.path.join(ap_, album)
            if not os.path.isdir(dp):
                continue
            src_dirs.setdefault((norm(artist), ), []).append((album, dp))
            for f in os.listdir(dp):
                p = parse(f)
                if p and not f.startswith("._"):
                    by_title.setdefault(norm(p[2]), []).append((artist, album, os.path.join(dp, f)))

    def find_dir(artist, libalbum):
        cands = src_dirs.get((norm(artist),), [])
        for album, dp in cands:
            if norm(libalbum).startswith(norm(album)) or norm(album).startswith(norm(libalbum)[:18]):
                return dp
        # same year and mostly the same words in the album name
        want = set(norm(libalbum[5:]).split())
        best, score = None, 0.0
        for album, dp in cands:
            if album[:4] != libalbum[:4]:
                continue
            got = set(norm(album[5:]).split())
            j = len(want & got) / max(1, len(want | got))
            if j > score:
                best, score = dp, j
        return best if score >= 0.5 else None

    def find_track(artist, libalbum, disc, tr, title):
        dp = find_dir(artist, libalbum)
        if dp:
            for f in sorted(os.listdir(dp)):
                p = parse(f)
                if p and not f.startswith("._") and p[0] == disc and p[1] == tr:
                    return os.path.join(dp, f), dp
        # title fallback: only an exact title on the same artist, or an album folder with a matching name
        hits = [h for h in by_title.get(norm(title), [])
                if norm(h[0]) == norm(artist) or norm(libalbum).startswith(norm(h[1])[:15])]
        if len(hits) == 1:
            return hits[0][2], os.path.dirname(hits[0][2])
        return None, dp

    work = []          # (rel_lib_file, src_file, dst_rel)
    unresolved = []
    albums = {}
    for r in csv.DictReader(open(a.damaged)):
        rel = r["library_file"]
        artist, album, fn = rel.split("/")
        p = parse(fn)
        disc, tr, title, _ext = p
        src, dp = find_track(artist, album, disc, tr, title)
        albums[(artist, album)] = dp
        if not src:
            unresolved.append((rel, "not on the card"))
            continue
        if not decodes(src):
            unresolved.append((rel, "card copy fails decoding: " + src))
            continue
        ext = os.path.splitext(src)[1].lower()
        work.append((rel, src, os.path.splitext(rel)[0] + ext))

    # tracks present on the card but missing from the library, for the affected albums
    added = []
    for (artist, album), dp in albums.items():
        if not dp:
            continue
        have = set()
        libdir = os.path.join(a.lib, artist, album)
        for f in os.listdir(libdir):
            q = parse(f)
            if q and ".repair" not in f:
                have.add((q[0], q[1]))
        for f in sorted(os.listdir(dp)):
            q = parse(f)
            if q and not f.startswith("._") and (q[0], q[1]) not in have:
                src = os.path.join(dp, f)
                if decodes(src):
                    added.append((None, src, f"{artist}/{album}/{q[0]:02d}.{q[1]:02d} - {q[2]}{q[3]}"))
                else:
                    unresolved.append((f"{artist}/{album}/{f}", "missing in library; card copy fails decoding"))

    print(f"restore: {len(work)} damaged tracks, add: {len(added)} missing tracks, unresolved: {len(unresolved)}")
    for rel, why in unresolved:
        print("  UNRESOLVED", rel, "--", why)
    if a.mode == "plan":
        for rel, src, dst in added:
            print("  ADD", dst)
        return

    ok = bad = 0
    for rel, src, dst_rel in work + added:
        try:
            dst = os.path.join(a.lib, dst_rel)
            if rel:
                old = os.path.join(a.lib, rel)
                bp = os.path.join(a.backup, rel)
                os.makedirs(os.path.dirname(bp), exist_ok=True)
                if not os.path.exists(bp):
                    shutil.copy2(old, bp)
                if sha256(bp) != sha256(old):
                    raise RuntimeError("backup mismatch")
            elif os.path.exists(dst):
                raise RuntimeError("destination exists; not overwriting")
            tmp = dst + ".restore-tmp"
            shutil.copyfile(src, tmp)
            if direct_sha(tmp) != sha256(src):
                os.remove(tmp)
                raise RuntimeError("copy failed verification")
            os.replace(tmp, dst)
            if direct_sha(dst) != sha256(src):
                raise RuntimeError("final copy differs from source")
            if rel and os.path.join(a.lib, rel) != dst and os.path.exists(os.path.join(a.lib, rel)):
                os.remove(os.path.join(a.lib, rel))
            ok += 1
            print("OK  ", dst_rel, flush=True)
        except Exception as e:
            bad += 1
            print("FAIL", dst_rel, "--", e, flush=True)
    print(f"done: {ok} ok, {bad} failed")


if __name__ == "__main__":
    main()
