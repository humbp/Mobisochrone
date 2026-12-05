#!/usr/bin/env python3
"""Prétraitement des horaires GTFS -> fichier compact « horaires.bin » lu par server.py.

À lancer UNE fois (sur un ordinateur ou via GitHub Actions, pas sur le téléphone : c'est lourd) :

    python3 gtfs_prep.py 2026-12-09 horaires.bin gtfs_suisse.zip [autre_pays.zip ...]

  - 2026-12-09 : jour de référence (choisissez un jour de semaine ordinaire)
  - plusieurs fichiers GTFS peuvent être fusionnés (Suisse + Allemagne + France...) : les arrêts de
    pays différents proches de moins de 250 m sont reliés par une correspondance à pied.

Sortie : connexions triées par heure de départ, arrêts regroupés par gare (parent_station),
correspondances à pied (transfers.txt + proximité). Bibliothèque standard uniquement.
"""
import array
import csv
import datetime
import io
import math
import pickle
import sys
import time
import zipfile
from collections import defaultdict

FOOT_RADIUS_M = 250          # arrêts plus proches que ça : correspondance à pied automatique
FOOT_SPEED_MS = 4 / 3.6
DETOUR = 1.3
MIN_FOOT_S = 60
MAX_FOOT_NEIGH = 12
OFFSETS = (-1, 0, 1)         # veille (trajets de nuit > 24h), jour, lendemain
DAY = 86400
WINDOW_S = 36 * 3600         # on garde les départs jusqu'à 36 h après minuit du jour de référence
WD = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def kind_of(rt):
    try:
        rt = int(rt)
    except (TypeError, ValueError):
        return "bus"
    if rt == 2 or 100 <= rt < 200 or 400 <= rt < 500:
        return "train"
    if rt in (0, 1) or 900 <= rt < 1000:
        return "tram"
    if rt == 4 or 1000 <= rt < 1100 or 1200 <= rt < 1300:
        return "boat"
    if rt in (5, 6, 7) or 1300 <= rt < 1500:
        return "cable"
    return "bus"


def rows(z, name):
    try:
        f = z.open(name)
    except KeyError:
        return
    with io.TextIOWrapper(f, encoding="utf-8-sig", newline="") as t:
        yield from csv.DictReader(t)


def hms(s):
    if not s:
        return None
    p = s.strip().split(":")
    if len(p) != 3:
        return None
    try:
        return int(p[0]) * 3600 + int(p[1]) * 60 + int(p[2])
    except ValueError:
        return None


class Builder:
    def __init__(self):
        self.node_ix = {}
        self.names, self.lat, self.lon = [], array.array("d"), array.array("d")
        self.rail = bytearray()
        self.routes, self.heads, self.head_ix = [], [], {}
        self.dep, self.arr = array.array("i"), array.array("i")
        self.frm, self.to, self.trp = array.array("i"), array.array("i"), array.array("i")
        self.flg = array.array("B")
        self.trip_route, self.trip_head = array.array("i"), array.array("i")
        self.foot = {}

    def node(self, key, name, la, lo):
        ix = self.node_ix.get(key)
        if ix is None:
            ix = len(self.names)
            self.node_ix[key] = ix
            self.names.append(name)
            self.lat.append(la)
            self.lon.append(lo)
            self.rail.append(0)
        return ix

    def head(self, s):
        ix = self.head_ix.get(s)
        if ix is None:
            ix = len(self.heads)
            self.head_ix[s] = ix
            self.heads.append(s)
        return ix


def load_feed(b, fi, path, day):
    t0 = time.time()
    before = len(b.dep)
    z = zipfile.ZipFile(path)
    print(f"[{fi}] {path}", file=sys.stderr)

    # --- arrêts : un « nœud » par gare (parent_station), sinon par arrêt
    stops = {r["stop_id"]: r for r in rows(z, "stops.txt")}
    info = {}
    for sid, r in stops.items():
        p = r.get("parent_station") or ""
        src = stops[p] if p and p in stops else r
        try:
            la, lo = float(src["stop_lat"]), float(src["stop_lon"])
        except (ValueError, KeyError, TypeError):
            try:
                la, lo = float(r["stop_lat"]), float(r["stop_lon"])
            except (ValueError, KeyError, TypeError):
                continue
        info[sid] = ((fi, p if p and p in stops else sid), src.get("stop_name") or sid, la, lo)

    def node_of(sid):
        i = info.get(sid)
        return None if i is None else b.node(*i)

    # --- lignes
    route_ix = {}
    for r in rows(z, "routes.txt"):
        label = (r.get("route_short_name") or "").strip() or (r.get("route_long_name") or "").strip()
        route_ix[r["route_id"]] = len(b.routes)
        b.routes.append((label, kind_of(r.get("route_type"))))

    # --- services actifs le jour de référence (et la veille / le lendemain)
    dates = [day + datetime.timedelta(days=o) for o in OFFSETS]
    dstr = [d.strftime("%Y%m%d") for d in dates]
    act = {o: set() for o in OFFSETS}
    for r in rows(z, "calendar.txt"):
        for o, d, ds in zip(OFFSETS, dates, dstr):
            if r["start_date"] <= ds <= r["end_date"] and r.get(WD[d.weekday()]) == "1":
                act[o].add(r["service_id"])
    for r in rows(z, "calendar_dates.txt"):
        for o, ds in zip(OFFSETS, dstr):
            if r["date"] == ds:
                if r["exception_type"] == "1":
                    act[o].add(r["service_id"])
                elif r["exception_type"] == "2":
                    act[o].discard(r["service_id"])
    svc = defaultdict(list)
    for o in OFFSETS:
        for s in act[o]:
            svc[s].append(o)

    trips = {}
    for r in rows(z, "trips.txt"):
        offs = svc.get(r["service_id"])
        rx = route_ix.get(r["route_id"])
        if offs and rx is not None:
            trips[r["trip_id"]] = (rx, b.head(r.get("trip_headsign") or ""), offs)
    print(f"    {len(stops)} arrêts, {len(trips)} voyages actifs", file=sys.stderr)

    # --- horaires (fichier énorme : lecture ligne par ligne, voyage par voyage)
    def flush(it, buf):
        if it is None or len(buf) < 2:
            return
        if any(buf[i][0] > buf[i + 1][0] for i in range(len(buf) - 1)):
            buf.sort(key=lambda x: x[0])
        rx, hx, offs = it
        is_train = b.routes[rx][1] == "train"
        inst = {}
        for k in range(len(buf) - 1):
            s1, s2 = buf[k], buf[k + 1]
            d = s1[2] if s1[2] is not None else s1[1]
            a = s2[1] if s2[1] is not None else s2[2]
            if d is None or a is None or a < d:
                continue
            n1, n2 = node_of(s1[3]), node_of(s2[3])
            if n1 is None or n2 is None or n1 == n2:
                continue
            fl = (0 if s1[4] == "1" else 1) | (0 if s2[5] == "1" else 2)
            for off in offs:
                dd, aa = d + off * DAY, a + off * DAY
                if aa < 0 or dd >= WINDOW_S:
                    continue
                ti = inst.get(off)
                if ti is None:
                    ti = len(b.trip_route)
                    inst[off] = ti
                    b.trip_route.append(rx)
                    b.trip_head.append(hx)
                b.dep.append(dd)
                b.arr.append(aa)
                b.frm.append(n1)
                b.to.append(n2)
                b.trp.append(ti)
                b.flg.append(fl)
            if is_train:
                b.rail[n1] = 1
                b.rail[n2] = 1

    with z.open("stop_times.txt") as f:
        rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))
        hdr = next(rd)
        ix = {n: i for i, n in enumerate(hdr)}
        i_t, i_a, i_d, i_s, i_q = ix["trip_id"], ix["arrival_time"], ix["departure_time"], ix["stop_id"], ix["stop_sequence"]
        i_p, i_o = ix.get("pickup_type"), ix.get("drop_off_type")
        cur, cur_info, buf, n = None, None, [], 0
        for row in rd:
            n += 1
            tid = row[i_t]
            if tid != cur:
                flush(cur_info, buf)
                cur, cur_info, buf = tid, trips.get(tid), []
            if cur_info is None:
                continue
            buf.append((int(row[i_q]), hms(row[i_a]), hms(row[i_d]), row[i_s],
                        row[i_p] if i_p is not None else "", row[i_o] if i_o is not None else ""))
            if n % 2000000 == 0:
                print(f"    {n // 1000000} M lignes, {len(b.dep)} connexions", file=sys.stderr)
        flush(cur_info, buf)

    # --- correspondances officielles
    for r in rows(z, "transfers.txt"):
        if r.get("transfer_type") == "3":
            continue
        a, c = node_of(r.get("from_stop_id")), node_of(r.get("to_stop_id"))
        if a is None or c is None or a == c:
            continue
        mt = (r.get("min_transfer_time") or "").strip()
        sec = max(int(mt) if mt.isdigit() else 120, MIN_FOOT_S)
        b.foot[(a, c)] = min(b.foot.get((a, c), 10 ** 9), sec)
    print(f"    terminé en {time.time() - t0:.0f} s, {len(b.dep)} connexions au total", file=sys.stderr)
    if len(b.dep) == before:
        sys.exit(f"ERREUR : aucun voyage actif le {day} dans {path} (jour hors de la période de validité du flux ?)")


def finalize(b, out, day, sources):
    n = len(b.dep)
    print(f"Tri de {n} connexions…", file=sys.stderr)
    order = sorted(range(n), key=b.dep.__getitem__)
    dep = array.array("i", (b.dep[i] for i in order))
    arr = array.array("i", (b.arr[i] for i in order))
    frm0 = [b.frm[i] for i in order]
    to0 = [b.to[i] for i in order]
    trp = array.array("i", (b.trp[i] for i in order))
    flg = array.array("B", (b.flg[i] for i in order))

    used = sorted(set(frm0) | set(to0))
    remap = {old: new for new, old in enumerate(used)}
    names = [b.names[o] for o in used]
    lat = array.array("d", (b.lat[o] for o in used))
    lon = array.array("d", (b.lon[o] for o in used))
    rail = bytearray(b.rail[o] for o in used)
    frm = array.array("i", (remap[x] for x in frm0))
    to = array.array("i", (remap[x] for x in to0))
    N = len(used)

    adj = defaultdict(dict)
    for (a, c), s in b.foot.items():
        if a in remap and c in remap:
            adj[remap[a]][remap[c]] = s

    # correspondances à pied entre arrêts proches (y compris de pays / réseaux différents)
    cell = 0.004
    grid = defaultdict(list)
    for i in range(N):
        grid[(math.floor(lat[i] / cell), math.floor(lon[i] / cell))].append(i)
    for i in range(N):
        ci, cj = math.floor(lat[i] / cell), math.floor(lon[i] / cell)
        cl = math.cos(math.radians(lat[i]))
        cand = []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for j in grid.get((ci + di, cj + dj), ()):
                    if j == i:
                        continue
                    dy = (lat[j] - lat[i]) * 111320.0
                    dx = (lon[j] - lon[i]) * 111320.0 * cl
                    d = math.hypot(dx, dy)
                    if d <= FOOT_RADIUS_M:
                        cand.append((d, j))
        cand.sort()
        for d, j in cand[:MAX_FOOT_NEIGH]:
            s = max(MIN_FOOT_S, int(d * DETOUR / FOOT_SPEED_MS))
            if s < adj[i].get(j, 10 ** 9):
                adj[i][j] = s

    fstart, fto, fsec = array.array("i", [0]), array.array("i"), array.array("i")
    for i in range(N):
        for j, s in adj.get(i, {}).items():
            fto.append(j)
            fsec.append(s)
        fstart.append(len(fto))

    data = {"version": 1, "day": day.isoformat(), "sources": sources,
            "names": names, "lat": lat, "lon": lon, "rail": bytes(rail),
            "routes": b.routes, "heads": b.heads, "trip_route": b.trip_route, "trip_head": b.trip_head,
            "conn": {"dep": dep, "arr": arr, "frm": frm, "to": to, "trip": trp, "flags": flg},
            "foot_start": fstart, "foot_to": fto, "foot_sec": fsec}
    with open(out, "wb") as f:
        pickle.dump(data, f, protocol=4)
    print(f"OK : {N} arrêts, {n} connexions, {len(fto)} correspondances à pied -> {out}", file=sys.stderr)


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(1)
    day = datetime.date.fromisoformat(sys.argv[1])
    out = sys.argv[2]
    b = Builder()
    for fi, path in enumerate(sys.argv[3:]):
        load_feed(b, fi, path, day)
    finalize(b, out, day, sys.argv[3:])


if __name__ == "__main__":
    main()
