"""Daily camera checker for Cam Alert.

Reads each city's official speed camera list, compares it with cameras.json and:
  * updates status / speed limit of known cameras,
  * adds new cameras it can place on the map (midpoint of the street segment, via OpenStreetMap),
  * writes problems (unplaceable cameras, removed cameras, unreadable sources, changed
    pages without a list) to report.md, which the workflow turns into a GitHub issue.

Run:  python tools/check_cameras.py            (edits cameras.json in place)
      python tools/check_cameras.py --dry-run  (prints what would change)
"""
import hashlib, html, io, json, math, re, sys, time, urllib.parse, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAMS = ROOT / "cameras.json"
STATE = ROOT / "tools" / "state.json"
REPORT = ROOT / "report.md"
UA = {"User-Agent": "Mozilla/5.0 (CamAlert camera checker; +https://github.com/cfpeter/cam-alert)"}
DRY = "--dry-run" in sys.argv

BBOX = {  # search area for each city (south, west, north, east)
    "Los Angeles": "33.70,-118.70,34.35,-118.15",
    "Glendale": "34.10,-118.32,34.24,-118.18",
    "Long Beach": "33.73,-118.25,33.89,-118.06",
    "Malibu": "34.00,-118.95,34.10,-118.56",
}
problems, changes = [], []


# ---------- fetching ----------
def get(url, binary=False):
    req = urllib.request.Request(url, headers=UA)
    data = urllib.request.urlopen(req, timeout=60).read()
    return data if binary else data.decode("utf-8", "ignore")


def cells(table_html):
    rows = []
    for r in re.findall(r"(?s)<tr.*?</tr>", table_html):
        rows.append([html.unescape(re.sub(r"<[^>]+>|\s+", " ", c)).strip()
                     for c in re.findall(r"(?s)<t[hd][^>]*>(.*?)</t[hd]>", r)])
    return rows


def page_text(h):
    h = re.sub(r"(?s)<script.*?</script>|<style.*?</style>", "", h)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


# ---------- name normalising ----------
ABBR = {"blvd": "boulevard", "bl": "boulevard", "ave": "avenue", "av": "avenue", "st": "street",
        "dr": "drive", "rd": "road", "ter": "terrace", "hwy": "highway", "pl": "place", "fwy": "freeway",
        "ln": "lane", "cir": "circle", "pkwy": "parkway", "ct": "court"}
DIRS = {"n": "north", "s": "south", "e": "east", "w": "west"}


def norm(name):
    name = re.sub(r"\(.*?\)", "", name.lower()).replace(".", " ")
    toks = [ABBR.get(t, DIRS.get(t, t)) for t in name.split()]
    if toks and toks[0] in DIRS.values():
        toks = toks[1:]
    if toks and toks[-1] in ABBR.values():
        toks = toks[:-1]
    if toks == ["pch"]:
        toks = ["pacific", "coast"]
    return " ".join(toks)


def squash(text):
    """Street words only, no directions or St/Ave/Blvd, no spaces: for loose matching."""
    toks = [ABBR.get(t, DIRS.get(t, t)) for t in re.sub(r"\(.*?\)|[^a-z0-9 ]", " ", text.lower()).split()]
    return "".join(t for t in toks if t not in ABBR.values() and t not in DIRS.values())


def key(city, street, a, b):
    return (city, norm(street), frozenset((norm(a), norm(b))))


# ---------- sources ----------
LA_STATUS = {"construction": "Being built", "warning live": "Warnings only",
             "citation live": "Issuing tickets", "enforcement live": "Issuing tickets", "live": "Issuing tickets"}


def la():
    from pypdf import PdfReader
    page = get("https://ladot.lacity.gov/speed-safety-system")
    pdfs = sorted(set(re.findall(r'href="([^"]*/CD\d+\.pdf)"', page)))
    if len(pdfs) < 10:
        raise RuntimeError(f"found only {len(pdfs)} council district PDFs on the LADOT page")
    out = []
    status_rx = re.compile(r"\s(\d{2})\s+(Construction|Warning Live|Citation Live|Enforcement Live|Live)\b")
    for u in pdfs:
        url = urllib.parse.urljoin("https://ladot.lacity.gov/", u)
        district = int(re.search(r"CD(\d+)", u).group(1))
        text = " ".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(get(url, True))).pages)
        text = re.sub(r"\s+", " ", text)
        # each row starts with its ID, e.g. "12-3", followed by a camera number "LASF048"
        for chunk in re.split(rf"(?<![\w-]){district}-\d+ (?=LASF)", text)[1:]:
            m = status_rx.search(chunk)
            if not m:
                continue
            raw = strip_address(chunk[:m.start()])
            segs = split_segment(raw) or [None, None, None]
            out.append(dict(city="Los Angeles", district=district, street=segs[0], frm=segs[1], to=segs[2],
                            raw=raw, limit=int(m.group(1)), status=LA_STATUS[m.group(2).lower()]))
    if len(out) < 50:
        raise RuntimeError(f"read only {len(out)} LA cameras from the PDFs (expected 100+)")
    return out


def strip_address(s):
    """Drop the row ID, camera number and UPPERCASE address in front of the mixed-case street segment."""
    toks = s.split()
    i = 0
    while i < len(toks) and (toks[i] == toks[i].upper()):
        i += 1
    if 0 < i < len(toks) and toks[i - 1] in ("N", "S", "E", "W"):
        i -= 1  # keep a direction that belongs to the segment, e.g. "S La Cienega Blvd"
    return " ".join(toks[i:])


SUFFIX = r"(?:St|Ave|Av|Blvd|Bl|Dr|Rd|Way|Fwy|Pl|Ter|Hwy|Ln|Cir|Pkwy|Ct|Broadway)"


def split_segment(s):
    """'Nordhoff St Petit Ave Gothic Ave' -> ['Nordhoff St', 'Petit Ave', 'Gothic Ave']"""
    parts = re.findall(rf"(.+?\b{SUFFIX}\b\.?(?: \([^)]*\))?)\s*", s.strip() + " ")
    parts = [p.strip() for p in parts if p.strip()]
    return parts if len(parts) == 3 else None


def glendale():
    h = get("https://engagekh.mysocialpinpoint.com/GlendaleSpeedSafety")
    out = []
    for t in re.findall(r"(?s)<table.*?</table>", h):
        for r in cells(t):
            if len(r) >= 2 and " between " in r[1]:
                street, rest = r[1].split(" between ", 1)
                a, b = rest.split(" and ", 1)
                out.append(dict(city="Glendale", district=0, street=street.strip(), frm=a.strip(), to=b.strip(),
                                limit=None, status=None))
    if len(out) < 5:
        raise RuntimeError(f"read only {len(out)} Glendale cameras")
    return out


def long_beach():
    h = get("https://longbeach.gov/pw/projects/automated-speed-enforcement-system")
    seen, out = set(), []
    today = time.strftime("%Y-%m-%d")
    for t in re.findall(r"(?s)<table.*?</table>", h):
        for r in cells(t):
            m = re.match(r"(.+?)\s*\(.*?\):\s*(.+?) to (.+)$", r[0]) if len(r) >= 3 else None
            if not m:
                continue
            street, a, b = (x.strip().replace("PCH", "Pacific Coast Hwy") for x in m.groups())
            k = key("Long Beach", street, a, b)
            if k in seen:
                continue
            seen.add(k)
            status = "Issuing tickets" if iso(r[2]) and iso(r[2]) <= today else \
                     "Warnings only" if iso(r[1]) and iso(r[1]) <= today else "Being built"
            out.append(dict(city="Long Beach", district=0, street=street, frm=a, to=b, limit=None, status=status))
    if len(out) < 10:
        raise RuntimeError(f"read only {len(out)} Long Beach cameras")
    return out


def iso(d):
    try:
        return time.strftime("%Y-%m-%d", time.strptime(d.strip(), "%B %d, %Y"))
    except ValueError:
        return None


WATCH = {  # pages without a usable list: report when their text changes
    "Malibu": "https://www.malibucity.org/PCHsafetycameras",
}


# ---------- map placement (OpenStreetMap) ----------
def overpass(q):
    servers = ["https://maps.mail.ru/osm/tools/overpass/api/interpreter", "https://overpass-api.de/api/interpreter",
               "https://overpass.kumi.systems/api/interpreter"]
    for attempt in range(3):  # public servers are often busy: try each, then back off and retry
        for ep in servers:
            try:
                req = urllib.request.Request(ep, data=urllib.parse.urlencode({"data": q}).encode(), headers=UA)
                return json.load(urllib.request.urlopen(req, timeout=90))["elements"]
            except Exception:
                time.sleep(2)
        time.sleep(30 * (attempt + 1))
    raise RuntimeError("OpenStreetMap servers are busy")


def rx(name):
    return "^((North|South|East|West) )?" + re.escape(" ".join(
        w.capitalize() for w in norm(name).split())) + "( [A-Za-z]+)?$"


def crossing(a, b, bbox):
    q = (f'[out:json][timeout:90];way["highway"]["name"~"{rx(a)}",i]({bbox})->.a;'
         f'way["highway"]["name"~"{rx(b)}",i]({bbox})->.b;node(w.a)->.na;node(w.b)->.nb;node.na.nb;out;')
    time.sleep(1)
    return [(e["lat"], e["lon"]) for e in overpass(q)]


def place(c):
    bbox = BBOX[c["city"]]
    a, b = crossing(c["street"], c["frm"], bbox), crossing(c["street"], c["to"], bbox)
    if not (a and b):
        return None
    p, q = min(((p, q) for p in a for q in b), key=lambda pq: dist(pq[0], pq[1]))
    if dist(p, q) > 4000:  # intersections too far apart: probably the wrong streets
        return None
    return round((p[0] + q[0]) / 2, 5), round((p[1] + q[1]) / 2, 5)


def osm_limit(street, lat, lon):
    els = overpass(f'[out:json][timeout:60];way(around:40,{lat},{lon})["highway"]["name"~"{rx(street)}",i]["maxspeed"];out tags;')
    for e in els:
        m = re.match(r"(\d+)", e["tags"]["maxspeed"])
        if m:
            return int(m.group(1))
    return None


def dist(p, q):
    dy = (p[0] - q[0]) * 111_000
    dx = (p[1] - q[1]) * 111_000 * math.cos(math.radians(p[0]))
    return math.hypot(dx, dy)


# ---------- main ----------
def main():
    cams = json.loads(CAMS.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    by_key = {key(c.get("city", "Los Angeles"), c["street"], c["from"], c["to"]): c for c in cams}

    for name, fn in [("Los Angeles", la), ("Glendale", glendale), ("Long Beach", long_beach)]:
        try:
            found = fn()
        except Exception as ex:
            problems.append(f"**{name}:** couldn't read the official list ({ex}). The page may have changed; "
                            "cameras for this city were left as they are.")
            continue
        seen = set()
        for f in found:
            k = key(f["city"], f["street"], f["frm"], f["to"]) if f["street"] else None
            c = by_key.get(k)
            if not c and f.get("raw"):  # LA rows whose columns couldn't be split: match on the whole text
                r = squash(f["raw"])
                for kk, cc in by_key.items():
                    if kk[0] == name and r in (squash(cc["street"] + " " + cc["from"] + " " + cc["to"]),
                                               squash(cc["street"] + " " + cc["to"] + " " + cc["from"])):
                        c, k = cc, kk
                        break
            if not c and not f["street"]:
                problems.append(f"**New camera in {name}?** Couldn't split this line of the official list "
                                f"into street / from / to: `{f['raw']}`. It was not added.")
                continue
            seen.add(k)
            if c:
                for field in ("status", "limit"):
                    if f[field] is not None and c[field] != f[field]:
                        changes.append(f"{name}: {c['street']} ({c['from']} → {c['to']}) {field} "
                                       f"{c[field]} → {f[field]}")
                        c[field] = f[field]
                continue
            pos = place(f)
            near = [c for c in cams if pos and c.get("city", "Los Angeles") == f["city"]
                    and norm(c["street"]) == norm(f["street"]) and dist(pos, (c["lat"], c["lon"])) < 300]
            if near:  # same camera, spelled differently on the city's list
                seen.add(key(f["city"], near[0]["street"], near[0]["from"], near[0]["to"]))
                continue
            if not pos:
                problems.append(f"**New camera in {name} needs a map position:** {f['street']} between "
                                f"{f['frm']} and {f['to']}. It was not added.")
                continue
            limit = f["limit"] or osm_limit(f["street"], *pos) or 35
            new = dict(id=max(c["id"] for c in cams) + 1, district=f["district"], city=f["city"],
                       street=f["street"], **{"from": f["frm"], "to": f["to"]}, limit=limit,
                       status=f["status"] or "Being built", lat=pos[0], lon=pos[1], approximate=False)
            cams.append(new)
            by_key[k] = new
            seen.add(k)
            changes.append(f"{name}: added {new['street']} ({new['from']} → {new['to']}), limit {limit}")
        for k, c in by_key.items():
            if k[0] == name and k not in seen:
                problems.append(f"**{name}:** {c['street']} ({c['from']} → {c['to']}) is no longer on the "
                                "official list. It was kept in the app; check whether it was removed.")

    for name, url in WATCH.items():
        try:
            digest = hashlib.sha256(page_text(get(url)).encode()).hexdigest()
        except Exception as ex:
            problems.append(f"**{name}:** couldn't open {url} ({ex}).")
            continue
        if state.get(url) and state[url] != digest:
            problems.append(f"**{name}:** the city's speed camera page changed: {url} . "
                            "Check it for new or moved cameras.")
        state[url] = digest

    for line in changes:
        print("CHANGE", line)
    for line in problems:
        print("PROBLEM", line)
    if DRY:
        return
    if changes:
        # The app needs every field on every camera, or it ignores the whole list.
        for c in cams:
            c.setdefault("district", 0)
            c.setdefault("approximate", False)
        CAMS.write_text(json.dumps(cams, indent=1, ensure_ascii=False) + "\n")
    # only report problems that weren't already reported, so a daily run doesn't repeat itself
    digest = hashlib.sha256("\n".join(sorted(problems)).encode()).hexdigest() if problems else ""
    is_new = digest != state.get("last_report", "")
    state["last_report"] = digest
    STATE.write_text(json.dumps(state, indent=1) + "\n")
    if problems and is_new:
        REPORT.write_text("The daily camera check found something that needs a person:\n\n"
                          + "\n".join(f"- {p}" for p in problems)
                          + ("\n\nChanges it made automatically:\n" + "\n".join(f"- {c}" for c in changes)
                             if changes else "") + "\n")


if __name__ == "__main__":
    main()
