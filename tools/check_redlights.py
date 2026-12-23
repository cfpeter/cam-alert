"""Daily red light camera checker for Cam Alert (runs after check_cameras.py).

  * Culver City publishes its full list: new intersections are placed and added, missing ones reported.
  * Los Alamitos publishes a page without a list: reported when its red light text changes.
  * IIHS (road safety group) lists every city with cameras: reported when a California city is
    added or removed, for red light and for speed cameras.

Run:  python tools/check_redlights.py [--dry-run]
"""
import hashlib, html, json, re
from check_cameras import DRY, REPORT, ROOT, crossing, get, norm, page_text

REDS = ROOT / "redlights.json"
STATE = ROOT / "tools" / "state_red.json"
CULVER = "https://www.culvercitypd.gov/Bureau-Information/Patrol-Bureau/Photo-Enforcement"
ALAMITOS = "https://cityoflosalamitos.org/349/Red-Light-Photo-Enforcement"
IIHS = {"red light": "https://www.iihs.org/research-areas/red-light-running/red-light-camera-communities",
        "speed": "https://www.iihs.org/research-areas/speed/speed-camera-communities"}
CULVER_BOX = "33.96,-118.45,34.05,-118.35"
problems, changes = [], []


def pair(a, b):
    place = lambda s: bool(re.search(r"\bpl(ace)?\.?$", s.strip(), re.I))  # Washington Pl is not Washington Blvd
    return frozenset(((norm(a), place(a)), (norm(b), place(b))))


def culver(reds):
    rows = re.findall(r"<li[^>]*>\s*([^<]*?approach[^<]*)</li>", get(CULVER))
    found = [m.groups() for r in rows if (m := re.match(r"(.+?)\s*/\s*(.+?)\s*\(", html.unescape(r)))]
    if len(found) < 8:
        raise RuntimeError(f"read only {len(found)} intersections")
    mine = {pair(c["street"], c["from"]): c for c in reds if c["city"] == "Culver City"}
    seen = set()
    for a, b in found:
        a, b = a.replace(".", ""), b.replace(".", "")
        seen.add(pair(a, b))
        if pair(a, b) in mine:
            continue
        pts = crossing(a, b, CULVER_BOX)
        if not pts:
            problems.append(f"**New red light camera in Culver City needs a map position:** {a} / {b}. It was not added.")
            continue
        reds.append(dict(id=max(c["id"] for c in reds) + 1, kind="redlight", city="Culver City", street=a,
                         **{"from": b}, limit=0, status="Red light camera",
                         lat=round(sum(p[0] for p in pts) / len(pts), 5),
                         lon=round(sum(p[1] for p in pts) / len(pts), 5), crossToo=True))
        changes.append(f"Culver City: added red light camera at {a} / {b}")
    for k, c in mine.items():
        if k not in seen:
            problems.append(f"**Culver City:** the red light camera at {c['street']} / {c['from']} is no longer on "
                            "the police list. It was kept in the app; check whether it was removed.")


def california(url):
    items = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
             for x in re.findall(r"(?s)>([^<>]+)<", get(url).split("Number of individual communities", 1)[1])]
    items = [i for i in items if i]
    start = items.index("California") + 1
    out = items[start:items.index("Colorado")]
    if not 3 <= len(out) <= 150:
        raise RuntimeError(f"read {len(out)} California cities")
    return sorted(set(out))


def main():
    reds = json.loads(REDS.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {}

    def attempt(name, fn):
        try:
            fn()
        except Exception as ex:
            problems.append(f"**{name}:** couldn't read the page ({type(ex).__name__}: {ex}). Nothing was changed.")

    attempt("Culver City red light list", lambda: culver(reds))

    def alamitos():
        parts = [s for s in re.split(r"(?<=[.!?])\s+", page_text(get(ALAMITOS)))
                 if re.search(r"system was|intersection|Katella|discontinu|terminat", s, re.I)]
        if not parts:
            raise RuntimeError("no red light text found")
        digest = hashlib.sha256(" ".join(parts).encode()).hexdigest()
        if state.get("alamitos", digest) != digest:
            problems.append(f"**Los Alamitos:** the red light camera page changed: {ALAMITOS}")
        state["alamitos"] = digest
    attempt("Los Alamitos red light page", alamitos)

    def iihs(kind, url):
        now = california(url)
        old = state.get("iihs " + kind, now)
        for c in sorted(set(now) - set(old)):
            problems.append(f"**{c}** was added to the national list of California {kind} camera cities: {url}")
        for c in sorted(set(old) - set(now)):
            problems.append(f"**{c}** was removed from the national list of California {kind} camera cities: {url}")
        state["iihs " + kind] = now
    for kind, url in IIHS.items():
        attempt(f"National {kind} camera list", lambda: iihs(kind, url))

    for line in changes:
        print("CHANGE", line)
    for line in problems:
        print("PROBLEM", line)
    print(f"Checked {len(reds)} red light cameras.")
    if DRY:
        return
    if changes:
        REDS.write_text(json.dumps(reds, indent=1, ensure_ascii=False) + "\n")
    digest = hashlib.sha256("\n".join(sorted(problems)).encode()).hexdigest() if problems else ""
    is_new = digest != state.get("last_report", "")
    state["last_report"] = digest
    STATE.write_text(json.dumps(state, indent=1) + "\n")
    if problems and is_new:
        with REPORT.open("a") as f:
            f.write("The daily red light camera check found something that needs a person:\n\n"
                    + "\n".join(f"- {p}" for p in problems) + "\n")


if __name__ == "__main__":
    main()
