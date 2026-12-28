#!/usr/bin/env python3
"""Find a guide for channels that joined the playlist since the last run.

Usage: discover.py --ids-out ids.json [--cache DIR]      (needs GIST_ID in the environment)

Reads the playlists, and for every tvg-id that is not in guide_map.json yet, looks for a channel with
the same name in the guides already in use for its part of the world. The result goes into
auto_map.json, always with a "no schedule" label for the times without listings. Channels without a
guide are looked up again every month. The ids now in the playlists go to --ids-out, so that
build_guide.py can leave out channels that were removed.
"""
import argparse, gzip, json, os, re, subprocess, sys, tempfile, unicodedata
import urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

import build_guide as bg

HERE = Path(__file__).resolve().parent
LISTS = ["Maghreb-French-Arabic.m3u", "Maghreb-French-Arabic-Short.m3u"]
RETRY = timedelta(days=30)
MIN_HOURS = 6  # listings needed in the next 24 hours
IPTV_ORG = "https://iptv-org.github.io/api/"

GULF = ["shahid", "es_AE1", "oe_uae", "oe_saudiarabia"]
AFRICA = ["oe_senegal", "xmltvfr_all"]
SOURCES = {"EG": GULF + ["oe_egypt"], "FR": ["xmltvfr_all", "oe_france"], "BE": ["oe_belgium", "xmltvfr_all"],
           "CH": ["oe_switzerland", "xmltvfr_all"], "CA": ["oe_canada"], "LU": ["oe_luxembourg", "xmltvfr_all"],
           "MC": ["xmltvfr_all", "oe_france"]}
SOURCES |= dict.fromkeys("SA AE QA OM BH KW YE LB SY JO PS IQ SD".split(), GULF)
SOURCES |= dict.fromkeys("MA DZ TN LY MR EH".split(), GULF[1:] + AFRICA)  # Shahid has no Maghreb channels
SOURCES |= dict.fromkeys("SN ML BF NE CI BJ TG GN CM GA CG CD CF TD BI RW DJ KM MG".split(), AFRICA)
SOURCES |= dict.fromkeys("GP MQ GF RE YT MF BL NC PF PM WF".split(), ["xmltvfr_all"])
# The guides below list channels from the whole region, so a name that several countries use is only
# trusted for these countries.
HOME = {"shahid": "SA AE", "es_AE1": "AE", "oe_uae": "AE", "oe_saudiarabia": "SA", "oe_egypt": "EG", "oe_senegal": "SN",
        "xmltvfr_all": "FR", "oe_france": "FR", "oe_belgium": "BE", "oe_switzerland": "CH", "oe_canada": "CA",
        "oe_luxembourg": "LU"}
PROVIDER = {"plu": ["mjh_PlutoTV_all"], "plex": ["mjh_Plex_all"], "sam": ["mjh_SamsungTVPlus_all"]}

COUNTRY = {"CD": "DR Congo", "CI": "Côte d'Ivoire", "VA": "Vatican", "EH": "Western Sahara", "PS": "Palestine"}
KIND = {"news": "News", "business": "Business news", "movies": "Movies", "series": "Series", "kids": "Kids",
        "animation": "Animation", "music": "Music", "sports": "Sports", "documentary": "Documentaries",
        "culture": "Culture", "education": "Education", "cooking": "Cooking", "lifestyle": "Lifestyle",
        "entertainment": "Entertainment", "comedy": "Comedy", "legislative": "Parliament", "travel": "Travel",
        "outdoor": "Outdoors", "auto": "Motoring", "science": "Science", "religious": "Religious TV"}
GROUP = {"Radio": "Radio", "Christian": "Christian TV", "Islamic": "Islamic TV", "Music": "Music", "Kids": "Kids",
         "Sports": "Sports", "World News": "News", "News": "News"}


def get(url):
    r = subprocess.run(["curl", "-qgsSfL", "--compressed", "-m", "60", "--retry", "2", "--proto", "=https", "--url", url],
                       capture_output=True)
    if r.returncode:
        raise OSError(f"download failed (curl {r.returncode})")  # without the address, which may be private
    return r.stdout.decode("utf-8")


def norm(s):
    s = "".join(c for c in unicodedata.normalize("NFKD", s.lower().replace("+", " plus ")) if not unicodedata.combining(c))
    s = re.sub(r"\([^)]*\)|\[[^]]*\]", " ", s)
    s = re.sub(r"[^\w]+", " ", s)
    s = re.sub(r"\b(f?u?hd|sd|4k|channel|chaine|tv|the|al|el)\b", " ", s)
    s = "".join(re.sub(r"\b([a-z])\b", r"<\1>", s).split())  # so that "ON E" isn't "One"
    return "" if len(s) < 3 or re.fullmatch(r"(tv|canal|channel)?\d+", s) else s  # too vague to match on


def playlist():
    """{tvg-id: {"name", "group", "url"}}"""
    out = {}
    for n in LISTS:
        text = get(f"https://gist.githubusercontent.com/mabossert/{os.environ['GIST_ID']}/raw/{n}")
        info = None
        for line in text.splitlines():
            if line.startswith("#EXTINF"):
                info = line
            elif line.strip() and not line.startswith("#") and info:
                a = dict(re.findall(r'([\w-]+)="([^"]*)"', info))
                name = re.sub(r'"[^"]*"', "", info).partition(",")[2].strip()
                if a.get("tvg-id"):
                    out.setdefault(a["tvg-id"], {"name": name, "group": a.get("group-title", ""), "url": line.strip()})
                info = None
    return out


def shahid_index(url, now):
    """{name: channel id} for the channels on Shahid that have a schedule right now."""
    names = {}
    for page in range(10):
        f = json.dumps({"pageNumber": page, "pageSize": 30, "productType": "LIVESTREAM",
                        "productSubType": "LIVE_CHANNEL"}, separators=(",", ":"))
        try:
            d = json.loads(get("https://api2.shahid.net/proxy/v2.1/product/filter?filter=" + urllib.parse.quote(f)
                               + "&country=SA&language=en&Accept-Language=en"))
        except OSError:
            break  # past the last page
        found = (d.get("productList") or {}).get("products") or []
        names |= {str(x["id"]): x["title"] for x in found}
        if len(found) < 30:
            break
    hours, ids = defaultdict(float), list(names)
    for i in range(0, len(ids), 20):
        for ch, a, b, *_ in bg.parse_shahid(get(bg.fill_url(url, ids[i:i + 20], now))):
            hours[ch] += overlap(a, b, now)
    return {norm(t): i for i, t in names.items() if norm(t) and hours[i] >= MIN_HOURS}


def overlap(a, b, now):
    return max(0.0, (min(b, now + timedelta(hours=24)) - max(a, now)).total_seconds() / 3600)


def xmltv_index(path, now):
    """({normal name: [channel ids]}, {channel id: hours listed in the next 24 h})"""
    names, hours = defaultdict(list), defaultdict(float)
    with open(path, "rb") as f:
        opener = gzip.open if f.read(2) == b"\x1f\x8b" else open
    with opener(path, "rb") as f:
        it = ET.iterparse(f, events=("start", "end"))
        _, root = next(it)
        for ev, e in it:
            if ev != "end" or e.tag not in ("programme", "channel"):
                continue
            if e.tag == "channel":
                cid = e.get("id")
                for n in {x.text or "" for x in e.iter("display-name")} | {re.sub(r"\.[a-z]{2,3}\d?$", "", cid).replace(".", " ")}:
                    if norm(n) and cid not in names[norm(n)]:
                        names[norm(n)].append(cid)
            elif e.get("start") and e.get("stop"):
                try:
                    hours[e.get("channel")] += overlap(bg.parse_time(e.get("start")), bg.parse_time(e.get("stop")), now)
                except ValueError:
                    pass
            root.clear()
    return names, hours


def label(entry, channel, countries):
    name = re.sub(r" \(part-time\)", "", entry["name"])
    topic = entry["group"].split(" · ")[-1]
    kind = GROUP.get(topic) or next((KIND[c] for c in channel.get("categories", []) if c in KIND), "General TV")
    code = channel.get("country", "")
    country = COUNTRY.get(code) or countries.get(code)
    return {"name": name, "about": f"{kind} · {country}" if country else kind}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids-out", required=True)
    ap.add_argument("--cache", default=str(Path(tempfile.gettempdir()) / "iptv-guide-cache"))
    a = ap.parse_args()
    cfg = json.loads((HERE / "guide_map.json").read_text(encoding="utf-8"))
    auto_file = HERE / "auto_map.json"
    auto = json.loads(auto_file.read_text(encoding="utf-8")) if auto_file.exists() else {}
    auto = {"channels": {}, "placeholders": {}, "searched": {}, **auto}
    now = datetime.now(timezone.utc)
    entries = playlist()
    if len(entries) < 50:
        sys.exit("error: the playlist looks incomplete")
    Path(a.ids_out).write_text(json.dumps(sorted(entries)), encoding="utf-8")

    known = set(cfg["placeholders"]) | set(cfg["channels"])
    todo = {}
    for tid, e in entries.items():
        last = auto["searched"].get(tid)
        if tid not in known and tid not in auto["channels"] and (
                not last or now - datetime.fromisoformat(last + "T00:00:00+00:00") >= RETRY):
            todo[tid] = e
    if not todo:
        print("no new channels")
        return
    info = {c["id"]: c for c in json.loads(get(IPTV_ORG + "channels.json"))}
    countries = {c["code"]: c["name"] for c in json.loads(get(IPTV_ORG + "countries.json"))}
    used_by = defaultdict(set)
    for c in info.values():
        if c["country"] in SOURCES and not c["closed"]:
            used_by[norm(c["name"])].add(c["country"])
    cache, index = Path(a.cache), {}
    cache.mkdir(parents=True, exist_ok=True)

    def lookup(src, name):
        if src not in index:
            try:
                if src == "shahid":
                    index[src] = shahid_index(cfg["sources"]["shahid"]["url"], now)
                else:
                    index[src] = xmltv_index(bg.download((src, cfg["sources"][src], cache))[1], now)
            except (OSError, ValueError, KeyError, TypeError, ET.ParseError, EOFError) as x:
                print(f"warning: {src}: {type(x).__name__}", file=sys.stderr)
                index[src] = {} if src == "shahid" else ({}, {})
        if src == "shahid":
            return index[src].get(name)
        names, hours = index[src]
        best = max(names.get(name, []), key=lambda c: hours.get(c, 0), default=None)
        return best if best and hours.get(best, 0) >= MIN_HOURS else None

    for tid, e in todo.items():
        c = info.get(tid.split("@")[0], {})
        hit = None
        p = re.search(r"jmp2\.uk/(\w+)-([^./]+)", e["url"])
        if p and p[1] in PROVIDER:
            src = PROVIDER[p[1]][0]
            lookup(src, "")
            if index[src][1].get(p[2], 0) >= MIN_HOURS:
                hit = (src, p[2])
        elif not p:
            names = dict.fromkeys(norm(n) for n in [e["name"], c.get("name", "")])
            hit = next(((s, ch) for s in SOURCES.get(c.get("country"), []) for n in names
                        if n and (len(used_by[n] | {c["country"]}) == 1 or c["country"] in HOME[s].split())
                        and (ch := lookup(s, n))), None)
        auto["placeholders"][tid] = label(e, c, countries)
        auto["searched"][tid] = f"{now:%Y-%m-%d}"
        if hit:
            auto["channels"][tid] = {"source": hit[0], "channel": hit[1]}
        print(f"{e['name']}: " + (f"guide from {hit[0]} ({hit[1]})" if hit else f"no guide found, labelled \"{auto['placeholders'][tid]['about']}\""))
    auto_file.write_text(json.dumps(auto, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
