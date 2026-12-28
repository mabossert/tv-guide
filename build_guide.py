#!/usr/bin/env python3
"""Build one XMLTV guide for the playlist from the free guides listed in guide_map.json.

Usage: build_guide.py [-o guide.xml] [--cache DIR]

guide_map.json maps each playlist tvg-id to a channel in a source guide. The output uses the
playlist's own tvg-ids, so the player can match them without changing the playlist entries.

A source is an XMLTV address, or {"url", "format"} for the other formats in PARSERS. Channels in
"placeholders" get a labelled "no schedule" entry wherever there is no real listing. auto_map.json
holds the same two lists for channels that discover.py found.
"""
import argparse, gzip, json, os, re, subprocess, sys, tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
KEEP_PAST, KEEP_AHEAD = timedelta(hours=4), timedelta(hours=72)
MAX_DESC = 300
MIN_GAP = timedelta(minutes=30)  # shorter gaps between listings are left alone
MIN_COVERAGE = 0.7  # refuse to write a guide if fewer mapped channels than this have listings


def parse_time(s):
    stamp, _, off = s.strip().partition(" ")
    t = datetime.strptime(stamp[:14].ljust(14, "0"), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    if off:
        d = timedelta(hours=int(off[1:3]), minutes=int(off[3:5]))
        t += d if off[0] == "-" else -d
    return t


def fill_url(url, channels, today):
    """Put the dates and the wanted channels into a source's address."""
    url = re.sub(r"\{day\+(\d+):([^}]+)\}", lambda m: (today + timedelta(days=int(m[1]))).strftime(m[2]), url)
    return url.replace("{channels}", ",".join(sorted(channels)))


def download(item):
    """Fetch a source; on failure fall back to the last good copy, if there is one."""
    name, url, cache = item
    dest, tmp = cache / f"{name}.gz", cache / f"{name}.part"
    r = subprocess.run(["curl", "-qgsSfL", "--compressed", "-m", "120", "--retry", "2", "--proto", "=https",
                        "-o", str(tmp), "--url", url], capture_output=True, text=True)
    if r.returncode == 0:
        os.replace(tmp, dest)
    else:
        tmp.unlink(missing_ok=True)
        print(f"warning: {name}: {r.stderr.strip()}"
              + (" (using the previous copy)" if dest.exists() else ""), file=sys.stderr)
    return name, dest


def iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def parse_ics(text):
    """An iCalendar file, for a source with one channel: yields (channel, start, stop, title, desc)."""
    text = re.sub(r"\r?\n[ \t]", "", text)
    for block in text.split("BEGIN:VEVENT")[1:]:
        f = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        if f.get("DTSTART", "").endswith("Z") and f.get("DTEND", "").endswith("Z"):
            title = re.sub(r"\\(.)", r"\1", f.get("SUMMARY", ""))
            yield "main", parse_time(f["DTSTART"].replace("T", "")), parse_time(f["DTEND"].replace("T", "")), title, ""


def parse_daily(text):
    """{"jours": {"2026-12-28": [{"h": "08:30", "t": title}]}}, in GMT."""
    d = json.loads(text)
    if d.get("fuseau") != "GMT":
        raise ValueError("unexpected time zone")
    for day, rows in d["jours"].items():
        for r in rows:
            yield "main", iso(f"{day}T{r['h']}:00+00:00"), None, r["t"], ""


def parse_blue(text):
    for n in json.loads(text)["Nodes"]["Items"]:
        for i in (n["Content"].get("Nodes") or {}).get("Items", []):
            if i["Kind"] == "Broadcast":
                a, d = i["Availabilities"][0], i["Content"]["Description"]
                start, stop = iso(a["AvailabilityStart"]), iso(a["AvailabilityEnd"])
                if stop - start <= timedelta(hours=5):  # longer ones are overnight filler
                    yield n["Identifier"], start, stop, d["Title"], d.get("Summary") or ""


def parse_shahid(text):
    for c in json.loads(text)["items"]:
        for i in c["items"]:
            if i["title"] and "غير متاح" not in i["title"]:  # "schedule not available"
                yield c["channelId"], iso(i["actualFrom"]), iso(i["actualTo"]), i["title"], i.get("description") or ""


PARSERS = {"ics": parse_ics, "daily": parse_daily, "blue": parse_blue, "shahid": parse_shahid}


def shorten(desc):
    desc = " ".join(desc.split())
    return desc if len(desc) <= MAX_DESC else desc[:MAX_DESC].rsplit(" ", 1)[0] + "…"


def extract(args):
    """Return {source channel: [(start, stop, title, subtitle, desc, lang)]} for wanted channels."""
    name, path, fmt, wanted, lo, hi = args
    out = {c: [] for c in wanted}
    if not path.exists():
        return name, out
    if fmt:
        try:
            for ch, start, stop, title, desc in PARSERS[fmt](path.read_text(encoding="utf-8")):
                if ch in out and title.strip() and start < hi and (stop is None or stop > lo):
                    out[ch].append((start, stop, title.strip(), "", shorten(desc), None))
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as x:
            print(f"warning: {name}: unexpected data ({x!r})", file=sys.stderr)
        return name, out
    with open(path, "rb") as f:
        opener = gzip.open if f.read(2) == b"\x1f\x8b" else open
    try:
        with opener(path, "rb") as f:
            it = ET.iterparse(f, events=("start", "end"))
            _, root = next(it)
            for ev, e in it:
                if ev != "end" or e.tag not in ("programme", "channel"):
                    continue
                if e.tag == "programme" and e.get("channel") in out:
                    t = e.find("title")
                    title = (t.text or "").strip() if t is not None else ""
                    try:
                        start = parse_time(e.get("start"))
                        stop = parse_time(e.get("stop")) if e.get("stop") else None
                    except (ValueError, AttributeError):
                        title = ""
                    if title and start < hi and (stop is None or stop > lo):
                        desc = shorten(e.findtext("desc") or "")
                        out[e.get("channel")].append(
                            (start, stop, title, (e.findtext("sub-title") or "").strip(), desc, t.get("lang")))
                root.clear()
    except (ET.ParseError, EOFError, OSError) as x:
        print(f"warning: {name}: {x}", file=sys.stderr)
    return name, out


def tidy(progs, lo):
    """Sort, drop duplicates and overlaps, and fill in missing end times."""
    out = []
    for p in sorted(progs, key=lambda p: p[0]):
        if out and p[0] == out[-1][0]:
            continue
        if out and (out[-1][1] is None or out[-1][1] > p[0]):
            out[-1] = (out[-1][0], p[0], *out[-1][2:])
        out.append(p)
    if out and out[-1][1] is None:
        out[-1] = (out[-1][0], out[-1][0] + timedelta(hours=1), *out[-1][2:])
    return [p for p in out if p[1] > lo and p[1] > p[0]]


def fill(rows, lo, hi, label):
    """Put "no schedule" entries, up to 4 hours long, wherever there is no listing."""
    title = f"{label['about']} (no schedule)"
    desc = f"{label['name']}: {label['about']}. No programme schedule is available for this time."
    out, at = [], lo
    for p in [*rows, None]:
        end = p[0] if p else hi
        if end - at >= MIN_GAP:
            while at < end:
                # break at 00, 04, 08… UTC
                nxt = at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=4 - at.hour % 4)
                out.append((at, min(nxt, end), title, "", desc, "en"))
                at = nxt
        if p:
            out.append(p)
            at = p[1]
    return out


def key(title):
    return "".join(c for c in title.lower() if c.isalnum())[:12]


def measure_offset(progs, reference, default):
    """How far a source's clock is off, from programmes it shares with a trusted source."""
    votes = Counter()
    for p in progs:
        for q in reference:
            minutes = (q[0] - p[0]).total_seconds() / 60
            if len(key(p[2])) > 3 and key(p[2]) == key(q[2]) and abs(minutes) <= 240:
                votes[round(minutes / 30) * 30] += 1
    best = votes.most_common(1)
    if best and best[0][1] >= 4 and best[0][1] >= 0.5 * votes.total():
        return best[0][0] / 60
    return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--output", default=str(HERE / "guide.xml"))
    ap.add_argument("--map", default=str(HERE / "guide_map.json"))
    ap.add_argument("--only", help="JSON list of the tvg-ids now in the playlist; the others are left out")
    ap.add_argument("--cache", default=str(Path(tempfile.gettempdir()) / "iptv-guide-cache"))
    a = ap.parse_args()
    cfg = json.loads(Path(a.map).read_text(encoding="utf-8"))
    auto = Path(a.map).with_name("auto_map.json")
    if auto.exists():
        extra = json.loads(auto.read_text(encoding="utf-8"))
        for part in ("channels", "placeholders"):
            cfg[part] = {**extra[part], **cfg.get(part, {})}
    if a.only and Path(a.only).exists():
        only = set(json.loads(Path(a.only).read_text(encoding="utf-8")))
        for part in ("channels", "placeholders"):
            cfg[part] = {k: v for k, v in cfg.get(part, {}).items() if k in only}
    cache = Path(a.cache)
    cache.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    lo, hi = now - KEEP_PAST, now + KEEP_AHEAD
    wanted = {}
    for m in cfg["channels"].values():
        wanted.setdefault(m["source"], set()).add(m["channel"])
    for src, c in cfg.get("clock_checks", {}).items():
        wanted.setdefault(src, set()).add(c["channel"])
        wanted.setdefault(c["against"][0], set()).add(c["against"][1])
    with ThreadPoolExecutor(6) as ex:
        files = dict(ex.map(download, [(s, fill_url(u["url"] if isinstance(u, dict) else u, wanted[s], now), cache)
                                    for s, u in cfg["sources"].items() if s in wanted]))
    formats = {s: u["format"] for s, u in cfg["sources"].items() if isinstance(u, dict)}
    # spare hours on each side, for time-shifted channels and sources
    pad = timedelta(hours=4)
    with ProcessPoolExecutor(4) as ex:
        data = dict(ex.map(extract, [(s, files[s], formats.get(s), w, lo - pad, hi + pad) for s, w in wanted.items()]))

    clock = {}
    for src, c in cfg.get("clock_checks", {}).items():
        ref_src, ref_ch = c["against"]
        clock[src] = measure_offset(data[src][c["channel"]], data[ref_src][ref_ch], c["default_hours"])
        print(f"{src}: clock corrected by {clock[src]:+g} h")

    tv = ET.Element("tv", {"generator-info-name": "iptv-playlist build_guide.py"})
    progs, empty = [], []
    labels = cfg.get("placeholders", {})

    def add(tid, rows):
        name = labels[tid]["name"] if tid in labels else tid.split("@")[0]
        ET.SubElement(ET.SubElement(tv, "channel", id=tid), "display-name").text = name
        progs.append((tid, fill(rows, lo, hi, labels[tid]) if tid in labels else rows))

    for tid, m in cfg["channels"].items():
        shift = timedelta(hours=m.get("shift_hours", 0) + clock.get(m["source"], 0))
        rows = tidy([(p[0] + shift, p[1] and p[1] + shift, *p[2:]) for p in data[m["source"]][m["channel"]]
                     if p[0] + shift < hi], lo)
        if not any(p[1] > now for p in rows):
            empty.append(tid)
            continue
        add(tid, rows)
    total = len(cfg["channels"])
    real = len(progs)
    if real < MIN_COVERAGE * total:
        sys.exit(f"error: only {real} of {total} channels have listings; {a.output} left unchanged")
    have = {tid for tid, _ in progs}
    for tid in labels:
        if tid not in have:
            add(tid, [])
    fmt = "%Y%m%d%H%M%S +0000"
    for tid, rows in progs:
        for start, stop, title, sub, desc, lang in rows:
            e = ET.SubElement(tv, "programme", start=start.strftime(fmt), stop=stop.strftime(fmt), channel=tid)
            ET.SubElement(e, "title", {"lang": lang} if lang else {}).text = title
            if sub and sub != title:
                ET.SubElement(e, "sub-title").text = sub
            if desc:
                ET.SubElement(e, "desc").text = desc
    tmp = a.output + ".part"
    ET.ElementTree(tv).write(tmp, encoding="utf-8", xml_declaration=True)
    os.replace(tmp, a.output)
    print(f"{real} of {total} channels with listings, {len(progs) - real} with placeholders only, {sum(len(r) for _, r in progs)} programmes, "
          f"{os.path.getsize(a.output) / 1e6:.1f} MB")
    if empty:
        print("no current listings: " + ", ".join(empty))


if __name__ == "__main__":
    main()
