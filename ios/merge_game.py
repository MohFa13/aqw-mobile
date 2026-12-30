#!/usr/bin/env python3
"""
Builds a mobile game.swf from the newest official AQW client.

The author's mobile patches are not public, but they are contained in the
game.swf inside each Android release. This does a three-way merge:

    base   = the official SWF that release was built from
    mobile = the patched game.swf from the release
    latest = the official SWF Artix serves right now

Usage: merge_game.py <release game.swf> <release date, ISO 8601> <out.swf> [work dir]

Writes the result to <out.swf> and prints key=value lines describing it.
Exits non-zero (and writes nothing) if the merge is not clean.
Needs git, abcexport, rabcdasm, rabcasm and abcreplace on PATH.
"""
import datetime
import difflib
import email.utils
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SITE = "https://game.aq.com/game/"
UA = {"User-Agent": "Mozilla/5.0"}


def fetch(url, method="GET"):
    """The game server now and then refuses a request; try three times, then give up."""
    req = urllib.request.Request(url, headers=UA, method=method)
    for wait in (20, 60, None):
        try:
            return urllib.request.urlopen(req, timeout=90)
        except urllib.error.HTTPError as e:
            if e.code == 404 or wait is None:
                raise
            time.sleep(wait)


def latest_name():
    name = json.load(fetch(SITE + "api/data/gameversion"))["sFile"]
    if not re.fullmatch(r"Game\d+(r\d+)?\.swf", name):
        sys.exit(f"Unexpected game file name: {name!r}")
    return name


def find_base(latest, released):
    """Newest official revision that already existed when the release was made."""
    major, rev = re.fullmatch(r"Game(\d+)(?:r(\d+))?\.swf", latest).groups()
    for r in range(int(rev or 0), -1, -1):
        name = f"Game{major}r{r}.swf" if r else f"Game{major}.swf"
        try:
            with fetch(SITE + "gamefiles/" + name, "HEAD") as resp:
                when = email.utils.parsedate_to_datetime(resp.headers["Last-Modified"])
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            continue
        if when <= released:
            return name
    sys.exit(f"No official revision of Game{major} predates the release")


def run(*args, cwd=None):
    subprocess.run([str(a) for a in args], cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def disassemble(swf, folder, name):
    """Disassemble, reassemble and disassemble again, so that files that never
    went through RABCDAsm are written the same way as the release's file."""
    folder.mkdir(parents=True)
    shutil.copy(swf, folder / f"{name}.swf")
    run("abcexport", f"{name}.swf", cwd=folder)
    run("rabcdasm", f"{name}-0.abc", cwd=folder)
    run("rabcasm", f"{name}-0/{name}-0.main.asasm", cwd=folder)
    shutil.copy(folder / f"{name}-0/{name}-0.main.abc", folder / "x.abc")
    run("rabcdasm", "x.abc", cwd=folder)
    return folder / "x"


BODY = re.compile(r"^ *body\n.*?^ *end ; body\n", re.M | re.S)
REFID = re.compile(r'^ *refid (".*")$', re.M)
LABEL = re.compile(r"\bL\d+\b")
USES_LABEL = re.compile(r"L\d+:|\s*(jump|if\w+|lookupswitch|try)\b")


def bodies(text):
    """Yield (key, start, end) for each method body; key is stable across versions."""
    refs = [(m.start(), m.group(1)) for m in REFID.finditer(text)]
    seen, i = {}, 0
    for m in BODY.finditer(text):
        while i + 1 < len(refs) and refs[i + 1][0] < m.start():
            i += 1
        ref = refs[i][1] if refs and refs[i][0] < m.start() else ""
        seen[ref] = seen.get(ref, 0) + 1
        yield (ref, seen[ref]), m.start(), m.end()


def split_labels(body):
    """Return the lines without label definitions, and {label: line index}."""
    lines, labels = [], {}
    for line in body.splitlines():
        if re.fullmatch(r"L\d+:", line):
            labels[line[:-1]] = len(lines)
        elif line.strip():
            lines.append(line)
    return lines, labels


def relabel(base, side, tag):
    """rabcdasm numbers labels by position, so one added instruction renames all
    later ones. Give labels in `side` the name they have in `base` again."""
    base_bodies = {k: base[s:e] for k, s, e in bodies(base)}
    out, pos = [], 0
    for key, start, end in bodies(side):
        body, old = side[start:end], base_bodies.get(key)
        if old is None or old == body:
            continue
        bl, blab = split_labels(old)
        sl, slab = split_labels(body)
        mask = lambda ls: [LABEL.sub("L", x) if USES_LABEL.match(x) else x for x in ls]
        at = {}
        for i, j, n in difflib.SequenceMatcher(None, mask(sl), mask(bl), autojunk=False).get_matching_blocks():
            at.update((i + d, j + d) for d in range(n))
        base_at = {i: name for name, i in blab.items()}
        names = {name: base_at.get(at.get(i), f"L{tag}{name[1:]}") for name, i in slab.items()}
        new = [LABEL.sub(lambda m: names.get(m[0], m[0]), x) if USES_LABEL.match(x) else x for x in body.splitlines()]
        out += [side[pos:start], "\n".join(new) + "\n"]
        pos = end
    return "".join(out) + side[pos:]


def merge_text(base, mobile, latest, tmp):
    """Three-way merge of one class. Returns (text, clean)."""
    paths = []
    for name, text in (("mobile", relabel(base, mobile, 900000)), ("base", base), ("latest", relabel(base, latest, 800000))):
        paths.append(tmp / f"merge-{name}")
        paths[-1].write_text(text, encoding="utf-8", newline="")
    p = subprocess.run(["git", "merge-file", "-p", "--diff3", *map(str, paths)], capture_output=True)
    return p.stdout.decode("utf-8"), p.returncode == 0


def files(root):
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}


def merge(base, mobile, latest, out):
    b, m, l = files(base), files(mobile), files(latest)
    stats = {"patched": 0, "updated": 0, "both": 0}
    conflicts = []
    for rel in sorted(set(b) | set(m) | set(l)):
        bb, mm, ll = (d[rel].read_bytes() if rel in d else None for d in (b, m, l))
        stats["patched"] += mm != bb
        stats["updated"] += ll != bb
        if mm == bb:
            result = ll
        elif ll == bb or mm == ll:
            result = mm
        else:
            stats["both"] += 1
            if None in (bb, mm, ll):
                conflicts.append((rel, "added or removed on one side"))
                continue
            text, clean = merge_text(bb.decode("utf-8"), mm.decode("utf-8"), ll.decode("utf-8"), out.parent)
            if not clean:
                conflicts.append((rel, text))
                continue
            result = text.encode("utf-8")
        if result is not None:
            target = out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(result)
    return stats, conflicts


def main():
    release_swf, released, out_swf = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    work = Path(sys.argv[4] if len(sys.argv) > 4 else "merge-work").resolve()
    released = datetime.datetime.fromisoformat(released.replace("Z", "+00:00"))
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    latest = latest_name()
    base = find_base(latest, released)
    print(f"latest={latest}\nbase={base}", flush=True)
    if base == latest:
        shutil.copy(release_swf, out_swf)
        print("merged=no")
        return

    for name in (base, latest):
        (work / name).write_bytes(fetch(SITE + "gamefiles/" + name).read())
    trees = [disassemble(src, work / d, "game") for d, src in
             (("base", work / base), ("mobile", release_swf), ("latest", work / latest))]
    stats, conflicts = merge(*trees, work / "merged")
    print(" ".join(f"{k}={v}" for k, v in stats.items()), f"conflicts={len(conflicts)}", flush=True)
    if conflicts:
        for rel, text in conflicts:
            print(f"--- CONFLICT {rel}", file=sys.stderr)
            i = text.find("<<<<<<<")
            print(text[max(0, i - 300):i + 2500], file=sys.stderr)
        sys.exit(3)

    run("rabcasm", work / "merged/x.main.asasm")
    result = work / "result.swf"
    shutil.copy(work / latest, result)
    run("abcreplace", result, "0", work / "merged/x.main.abc")
    shutil.copy(result, out_swf)
    print("merged=yes")


if __name__ == "__main__":
    main()
