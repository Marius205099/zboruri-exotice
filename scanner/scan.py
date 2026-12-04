"""Scaner de zboruri dus-întors.

Caută pe Google Flights (biletele cu o singură rezervare) toate combinațiile:
  plecare din TSR / CLJ / BUD / BEG / VIE
  către Maldive, Bali, Thailanda (Phuket), Mauritius
  plecare de azi până pe 10 ian 2028, retur până pe 18 ian 2028, 7 nopți de cazare
  2 adulți + 2 copii (3 și 5 ani)
și păstrează doar biletele cu zbor dus și retur de maxim 20 de ore, cu cel mult o escală.

Cele 7 nopți se numără de la aterizare: plecare 10 ian, aterizare 11 ian, retur 18 ian.
De aceea căutăm returul la 7, 8 și 9 zile de la plecare și păstrăm doar zborurile
care aterizează exact cu 7 nopți înainte de retur.

Pentru căutările fără rezultat prin cererea directă, pagina se citește într-un browser real (browser.py).

Google arată zboruri cu cel mult 330 de zile înainte, deci datele mai îndepărtate
intră automat în scanare pe măsură ce se apropie.

Perioada e lungă, așa că scanarea se împarte pe joburi paralele:
  python scanner/scan.py 0 20     # partea 0 din 20, scrisă în parts/
  python scanner/scan.py merge    # unește părțile în docs/data/results.json și history.json
"""

import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import gf

ORIGINS = {
    "TSR": "Timișoara",
    "CLJ": "Cluj-Napoca",
    "BUD": "Budapesta",
    "BEG": "Belgrad",
    "VIE": "Viena",
}

DESTINATIONS = {
    "MLE": {"city": "Malé", "country": "Maldive"},
    "DPS": {"city": "Denpasar", "country": "Bali"},
    "HKT": {"city": "Phuket", "country": "Thailanda"},
    "MRU": {"city": "Port Louis", "country": "Mauritius"},
}

LAST_DEPARTURE = date(2028, 1, 10)
LAST_RETURN = date(2028, 1, 18)
BOOKING_HORIZON_DAYS = 330
STAY_NIGHTS = 7
# zile între plecare și retur: aterizare în aceeași zi, a doua zi sau a treia zi
TRIP_DAYS = (STAY_NIGHTS, STAY_NIGHTS + 1, STAY_NIGHTS + 2)
MAX_DURATION_MIN = 20 * 60
MAX_STOPS = 1
CURRENCY = gf.CURRENCY

KEEP_OPTIONS = 3
TIME_BUDGET_SEC = 5 * 3600  # jobul e oprit de GitHub la 5,5 ore; salvăm ce avem înainte de asta
RETRY_PAUSE_SEC = 60  # pauză înainte de a relua căutările refuzate de Google
# Google nu răspunde la fel la fiecare scanare: un zbor găsit acum poate lipsi la scanarea următoare.
# Păstrăm oferta găsită recent, cu data ultimei verificări, cât timp plecarea e încă în perioadă.
KEEP_SEEN_DAYS = 2

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "docs" / "data"
PARTS_DIR = ROOT / "parts"


def search(origin, dest, dep, trip_days):
    ret = dep + timedelta(days=trip_days)
    r = gf.query([(origin, dest, dep), (dest, origin, ret)], "round-trip", MAX_DURATION_MIN, stay_nights=STAY_NIGHTS, max_stops=MAX_STOPS, return_max_duration_min=MAX_DURATION_MIN, keep=KEEP_OPTIONS)
    return {
        "origin": origin,
        "dest": dest,
        "country": DESTINATIONS[dest]["country"],
        "depart": dep.isoformat(),
        "return": ret.isoformat(),
        "nights": STAY_NIGHTS,
        **r,
    }


def last_bookable():
    """Ultima zi în care un zbor se poate căuta acum."""
    return min(LAST_RETURN, date.today() + timedelta(days=BOOKING_HORIZON_DAYS))


def all_combos():
    d, last = date.today(), last_bookable()
    while d <= LAST_DEPARTURE:
        for origin in ORIGINS:
            for dest in DESTINATIONS:
                for days in TRIP_DAYS:
                    if d + timedelta(days=days) <= last:
                        yield origin, dest, d, days
        d += timedelta(days=1)


def run_shard(shard, total):
    from browser import BrowserFetch  # doar aici: scan_stopover.py importă acest fișier fără browser

    combos = list(all_combos())[shard::total]
    started = datetime.now(timezone.utc)
    print(f"Partea {shard}/{total}: {len(combos)} combinații…", flush=True)

    # Cererea directă e doar primul pas, așa că nu mai așteptăm să o repetăm când pagina e goală.
    gf.NONE_RETRIES = 0
    fetch = gf.fetch = BrowserFetch()
    results = {}
    breaker = gf.Breaker()

    def out_of_time():
        return (datetime.now(timezone.utc) - started).total_seconds() > TIME_BUDGET_SEC

    try:
        for i, c in enumerate(combos, 1):
            r = results[c] = search(*c)
            best = r["options"][0]["price"] if r["options"] else "-"
            print(f"[{i}/{len(combos)}] {r['origin']}->{r['dest']} {r['depart']}–{r['return']}: {r['status']} {best} {r.get('error', '')}", flush=True)
            breaker.record(r)
            if out_of_time():
                raise gf.Blocked("timpul alocat s-a terminat")

        # Încă o încercare pentru căutările refuzate, după o pauză.
        failed = [c for c, r in results.items() if r["status"] == "error"]
        print(f"Reiau {len(failed)} căutări cu eroare…", flush=True)
        time.sleep(RETRY_PAUSE_SEC if failed else 0)
        for c in failed:
            if out_of_time():
                break
            r = results[c] = search(*c)
            print(f"[reluare] {r['origin']}->{r['dest']} {r['depart']}–{r['return']}: {r['status']} {r.get('error', '')}", flush=True)
    except gf.Blocked as e:
        print(f"::warning::Partea {shard} oprită, salvez ce am găsit: {e}", flush=True)
    fetch.close()

    results = list(results.values())
    errors = sum(1 for r in results if r["status"] == "error")
    PARTS_DIR.mkdir(exist_ok=True)
    (PARTS_DIR / f"direct-{shard}.json").write_text(json.dumps({
        "started": started.isoformat(timespec="seconds"),
        "duration_sec": int((datetime.now(timezone.utc) - started).total_seconds()),
        "planned": len(combos),
        "done": len(results),
        "errors": errors,
        "browser_pages": fetch.pages,
        "browser_refused": fetch.refused,
        "results": [{k: v for k, v in r.items() if k not in ("link", "status", "error")} for r in results if r["options"]],
    }, ensure_ascii=False))
    print(f"Gata: {len(results)} din {len(combos)}, {errors} erori, {fetch.pages} pagini în browser, {fetch.refused} refuzate")
    return 0


def kept_from_last_scan(fresh, scanned_at):
    """Ofertele din scanarea anterioară, verificate în ultimele KEEP_SEEN_DAYS zile, care lipsesc acum."""
    path = DATA_DIR / "results.json"
    if not path.exists():
        return []
    previous = json.loads(path.read_text())
    key = lambda r: (r["origin"], r["dest"], r["depart"], r["return"])  # noqa: E731
    found = {key(r) for r in fresh}
    searchable = {(o, d, dep.isoformat(), (dep + timedelta(days=n)).isoformat()) for o, d, dep, n in all_combos()}
    oldest = datetime.fromisoformat(scanned_at) - timedelta(days=KEEP_SEEN_DAYS)
    kept = []
    for r in previous.get("results", []):
        checked = datetime.fromisoformat(r.get("checked_at", previous["scanned_at"]))
        if key(r) not in found and key(r) in searchable and checked >= oldest:
            kept.append({**r, "checked_at": checked.isoformat()})
    return kept


def merge():
    parts = [json.loads(f.read_text()) for f in PARTS_DIR.glob("direct-*.json")]
    planned = len(list(all_combos()))
    done = sum(p["done"] for p in parts)
    errors = sum(p["errors"] for p in parts)

    # Dacă scanarea a eșuat în mare parte (ex. blocare temporară), păstrăm datele vechi.
    if done - errors < 0.5 * planned:
        print(f"::error::Doar {done - errors} căutări reușite din {planned}, păstrez rezultatele anterioare.")
        return 1

    scanned_at = min(p["started"] for p in parts)
    fresh = [{**r, "checked_at": scanned_at} for p in parts for r in p["results"]]
    results = fresh + kept_from_last_scan(fresh, scanned_at)
    results.sort(key=lambda r: r["options"][0]["price"])

    payload = {
        "scanned_at": scanned_at,
        "duration_sec": max(p["duration_sec"] for p in parts),
        "currency": CURRENCY,
        "passengers": "2 adulți + 2 copii (3 și 5 ani)",
        "max_duration_h": MAX_DURATION_MIN // 60,
        "stay_nights": STAY_NIGHTS,
        "max_stops": MAX_STOPS,
        "return_checked": True,
        "last_departure": LAST_DEPARTURE.isoformat(),
        "last_return": LAST_RETURN.isoformat(),
        "bookable_until": last_bookable().isoformat(),
        "origins": ORIGINS,
        "destinations": DESTINATIONS,
        "stats": {
            "total": planned,
            "searched": done,
            "with_price": len(results),
            "found_now": len(fresh),
            "errors": errors,
            "browser_pages": sum(p["browser_pages"] for p in parts),
            "browser_refused": sum(p["browser_refused"] for p in parts),
        },
        "results": results,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "results.json").write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    hist_path = DATA_DIR / "history.json"
    history = json.loads(hist_path.read_text()) if hist_path.exists() else []
    # Prețurile fără retur verificat nu se pot compara cu cele noi.
    history = [h for h in history if h.get("return_checked")]
    entry = {"t": payload["scanned_at"], "return_checked": True, "best": {}}
    for r in fresh:
        c = r["country"]
        for o in r["options"]:
            if o["bag_transfer"] == "auto" and (c not in entry["best"] or o["price"] < entry["best"][c]):
                entry["best"][c] = o["price"]
    history.append(entry)
    hist_path.write_text(json.dumps(history[-120:], ensure_ascii=False))

    print(f"Gata: {len(results)} cu preț ({len(fresh)} găsite acum), {errors} erori, {done} din {planned} căutări")
    return 0


if __name__ == "__main__":
    sys.exit(merge() if sys.argv[1] == "merge" else run_shard(int(sys.argv[1]), int(sys.argv[2])))
