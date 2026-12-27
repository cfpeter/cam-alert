"""Camera checker for Cam Alert (runs every 4 hours on GitHub).

Reads each city's official speed camera list, compares it with cameras.json and:
  * updates status / speed limit of known cameras,
  * adds new cameras it can place on the map (midpoint of the street segment, via OpenStreetMap),
  * writes problems (unplaceable cameras, removed cameras, unreadable sources, changed
    pages without a list) to report.md, which the workflow turns into a GitHub issue.

Run:  python tools/check_cameras.py            (edits cameras.json in place)
      python tools/check_cameras.py --dry-run  (prints what would change)
"""
import datetime, hashlib, html, json, math, os, re, sys, time, urllib.parse, urllib.request
from pathlib import Path

os.environ["TZ"] = "America/Los_Angeles"   # start dates change over at midnight here, not in London
time.tzset()

ROOT = Path(__file__).resolve().parent.parent
CAMS = ROOT / "cameras.json"
STATE = ROOT / "tools" / "state.json"
DATES = ROOT / "tools" / "dates.json"   # camera id -> day its tickets start, for Los Angeles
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
WARNING_DAYS = 60   # state law: 60 days of warnings before the first ticket
GIVE_UP_AFTER = 3    # runs in a row a page must fail before a person hears about it


# ---------- fetching ----------
def get(url):
    req = urllib.request.Request(url, headers=UA)
    for wait in (5, 20, None):   # a city site that's down for a moment gets two more tries
        try:
            return urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "ignore")
        except Exception:
            if wait is None:
                raise
            time.sleep(wait)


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


def key(city, street, a, b):
    return (city, norm(street), frozenset((norm(a), norm(b))))


# ---------- sources ----------
LA_STATUS = {"construction": "Being built", "warning live": "Warnings only",
             "citation live": "Issuing tickets", "enforcement live": "Issuing tickets", "live": "Issuing tickets"}


LA_MAP = "https://www.arcgis.com/sharing/rest/content/items/1782595f9631429696a3d269e4c9aea5/data?f=json"


def la():
    """The city's live map. (Its council district PDFs lag weeks behind, so they aren't used.)"""
    layers = json.loads(get(LA_MAP)).get("operationalLayers", [])
    url = next(l["url"] for l in layers if l.get("title", "").strip().lower() == "camera system")
    data = json.loads(get(url + "/query?where=1%3D1&outFields=*&outSR=4326&returnGeometry=true&f=json"))
    out = []
    for f in data["features"]:
        a, g = f["attributes"], f["geometry"]
        status = LA_STATUS.get((a["System"] or "").strip().lower())
        if not status:
            problems.append(f"**Los Angeles:** unknown status `{a['System']}` for {a['Street_Seg']} on the city's map.")
        street, frm, to = (a[k].strip() for k in ("Street_Seg", "From_", "To_"))
        out.append(dict(city="Los Angeles", district=int(a["ID"].split("-")[0]), street=street, frm=frm, to=to,
                        limit=int(a["Speed_Limi"]), status=status, pos=(round(g["y"], 5), round(g["x"], 5))))
    if len(out) < 100:
        raise RuntimeError(f"only {len(out)} cameras on the map")
    return out


def glendale():
    h = get("https://engagekh.mysocialpinpoint.com/GlendaleSpeedSafety")
    # No exact days yet, only a timeline whose steps the city marks "incomplete", "active" or "complete".
    step = dict(re.findall(r"Timeline item (\d+) - (\w+)", page_text(h)))
    if not {"4", "5"} <= step.keys():
        problems.append("**Glendale:** the project timeline on the city's page changed; check when warnings and tickets start.")
        status = None
    else:
        status = "Issuing tickets" if step["5"] != "incomplete" else \
                 "Warnings only" if step["4"] != "incomplete" else "Being built"
        for n, day, what in (("4", "2027-02-01", "warnings"), ("5", "2027-04-01", "tickets")):
            if step[n] == "incomplete" and time.strftime("%Y-%m-%d") >= day:
                problems.append(f"**Glendale:** {what} were planned to start around now, but the city's page doesn't "
                                "say they have. Check the news.")
    out = []
    for t in re.findall(r"(?s)<table.*?</table>", h):
        for r in cells(t):
            if len(r) >= 2 and " between " in r[1]:
                street, rest = r[1].split(" between ", 1)
                a, b = rest.split(" and ", 1)
                out.append(dict(city="Glendale", district=0, street=street.strip(), frm=a.strip(), to=b.strip(),
                                limit=None, status=status))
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


def malibu(cams):
    """The page has no camera list, only the day warnings start. Tickets have no date yet."""
    m = re.search(r"60-day warning phase on ([A-Z][a-z]+ \d{1,2}, \d{4})", page_text(get(WATCH["Malibu"])))
    start = iso(m.group(1)) if m else None
    if not start:
        return
    today = time.strftime("%Y-%m-%d")
    for c in cams:
        if c.get("city") == "Malibu" and c["status"] != "Issuing tickets":
            new = "Warnings only" if start <= today else "Being built"
            if c["status"] != new:
                changes.append(f"Malibu: {c['street']} ({c['from']} → {c['to']}) status {c['status']} → {new}")
                c["status"] = new
    if plus(start, WARNING_DAYS) <= today and any(c.get("city") == "Malibu" and c["status"] == "Warnings only" for c in cams):
        problems.append("**Malibu:** the 60-day warning period is over. Check whether tickets have started.")


def plus(day, n):
    return str(datetime.date.fromisoformat(day) + datetime.timedelta(days=n))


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


def la_ticket_dates(cams, dates):
    """The city can be slow to say tickets started. Each Los Angeles camera gets a ticket day, 60 days
    after its warnings began, and changes on that day even if the city's list hasn't."""
    today = time.strftime("%Y-%m-%d")
    for c in cams:
        if c.get("city", "Los Angeles") != "Los Angeles":
            continue
        i = str(c["id"])
        if c["status"] == "Being built":
            dates.pop(i, None)      # not running (or paused): its 60 days start over
        elif c["status"] == "Warnings only":
            dates.setdefault(i, plus(today, WARNING_DAYS))
            if dates[i] <= today:
                c["status"] = "Issuing tickets"


fails = {}


def failed(name, text):
    """City sites hiccup now and then: only tell a person when a page keeps failing."""
    fails[name] = min(fails.get(name, 0) + 1, GIVE_UP_AFTER)
    print(f"NOTE {name}: {text}")
    if fails[name] >= GIVE_UP_AFTER:
        problems.append(f"**{name}:** {re.sub(r'0x[0-9a-f]+', '', text)}")


def good(name):
    fails.pop(name, None)


# ---------- main ----------
def main():
    cams = json.loads(CAMS.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    dates = json.loads(DATES.read_text()) if DATES.exists() else {}
    before = {c["id"]: c["status"] for c in cams}
    fails.update(state.get("fails", {}))
    by_key = {key(c.get("city", "Los Angeles"), c["street"], c["from"], c["to"]): c for c in cams}

    for name, fn in [("Los Angeles", la), ("Glendale", glendale), ("Long Beach", long_beach)]:
        try:
            found = fn()
        except Exception as ex:
            failed(name, f"couldn't read the official list ({ex}). The page may have changed; "
                         "cameras for this city were left as they are.")
            continue
        good(name)
        seen = set()
        for f in found:
            k = key(f["city"], f["street"], f["frm"], f["to"])
            c = by_key.get(k)
            if f.get("pos") and (not c or dist(f["pos"], (c["lat"], c["lon"])) > 1000):
                # The city's map sometimes labels a dot with another camera's details: trust where it is.
                here = [(kk, cc) for kk, cc in by_key.items() if kk[0] == name
                        and dist(f["pos"], (cc["lat"], cc["lon"])) < 150]
                if len(here) == 1:
                    k, c = here[0]
                    f = {**f, "limit": None}
            seen.add(k)
            if c:
                if f["limit"] is not None and c["limit"] != f["limit"]:
                    changes.append(f"{name}: {c['street']} ({c['from']} → {c['to']}) limit "
                                   f"{c['limit']} → {f['limit']}")
                    c["limit"] = f["limit"]
                if f["status"] is not None:
                    c["status"] = f["status"]
                continue
            pos = f.get("pos") or place(f)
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

    la_ticket_dates(cams, dates)
    for c in cams:
        if c["id"] in before and c["status"] != before[c["id"]]:
            changes.append(f"{c.get('city', 'Los Angeles')}: {c['street']} ({c['from']} → {c['to']}) status "
                           f"{before[c['id']]} → {c['status']}")
    try:
        malibu(cams)
    except Exception:
        pass   # reported just below if the page keeps failing

    for name, url in WATCH.items():
        try:
            digest = hashlib.sha256(page_text(get(url)).encode()).hexdigest()
        except Exception as ex:
            failed(name, f"couldn't open {url} ({ex}).")
            continue
        good(name)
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
    DATES.write_text(json.dumps(dates, indent=1, sort_keys=True) + "\n")
    state["fails"] = dict(fails)
    state["month"] = time.strftime("%Y-%m")   # GitHub turns the schedule off after 60 days without a commit
    # only report problems that weren't already reported, so the runs don't repeat themselves
    digest = hashlib.sha256("\n".join(sorted(problems)).encode()).hexdigest() if problems else ""
    is_new = digest != state.get("last_report", "")
    state["last_report"] = digest
    STATE.write_text(json.dumps(state, indent=1) + "\n")
    if problems and is_new:
        REPORT.write_text("The camera check found something that needs a person:\n\n"
                          + "\n".join(f"- {p}" for p in problems)
                          + ("\n\nChanges it made automatically:\n" + "\n".join(f"- {c}" for c in changes)
                             if changes else "") + "\n")


if __name__ == "__main__":
    main()
