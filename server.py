#!/usr/bin/env python3
"""Carte d'accessibilité en transports publics - prototype (horaires officiels GTFS).

Lancer :  python3 server.py   puis ouvrir http://localhost:8000
Prérequis : le fichier horaires.bin (créé par gtfs_prep.py) dans le même dossier.
Bibliothèque standard uniquement.

Modules de ce fichier :
  Timetable   charge horaires.bin, index spatial des arrêts
  scan()      Connection Scan : arrivée la plus tôt à chaque arrêt + trajet détaillé
  zones       zones à pied (Valhalla, suivant les routes) ou disques de repli
  compute()   moteur : départs -> balayage -> tri -> contours par bande -> zones, vert d'abord
  Handler     API /api/start et /api/status (flux progressif)
"""
import bisect
import itertools
import json
import math
import os
import pickle
import queue
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zurich")
except Exception:  # noqa: BLE001
    TZ = None

VALHALLA = "https://valhalla1.openstreetmap.de"
HERE = Path(__file__).parent
PORT = 8000
TT_PATH = Path(os.environ.get("HORAIRES", HERE / "horaires.bin"))
# Les horaires sont téléchargés automatiquement depuis la release GitHub (mise à jour chaque lundi)
RELEASE_URL = os.environ.get("HORAIRES_URL",
                             "https://github.com/humbp/mobisochrone/releases/download/horaires/horaires.bin")
MAX_AGE_DAYS = 7        # au-delà, on retélécharge en arrière-plan (l'ancien fichier reste utilisable)

# --- Échelles (minutes) par mode : à ajuster librement -------------------
MODES = {
    "regional":      {"min": 0,  "max": 90},
    "interregional": {"min": 0,  "max": 180},
    "national":      {"min": 0,  "max": 360},
    "international": {"min": 90, "max": 720},
}
# Dernier kilomètre : vitesse (km/h), coût Valhalla, durée max d'un contour (min)
LASTMILE = {
    "walk":      {"speed": 4,  "costing": "pedestrian", "cap": 60},
    "publibike": {"speed": 14, "costing": "bicycle",    "cap": 120},
    "mobility":  {"speed": 30, "costing": "auto",       "cap": 120},
}
DETOUR = 1.3            # distance réelle / distance à vol d'oiseau
XFER = 120              # correspondance minimale après un trajet (s)
FOOT_BUF = 60           # marge après une correspondance à pied (s)
ROUTED_BANDS = 6        # isochrones jusqu'à 30 min : zones suivant les routes ; au-delà : disques
GROUP_SIZE = 15         # arrêts regroupés dans une même requête Valhalla
DOM_RADIUS_M = 200      # un arrêt à moins de 200 m d'un arrêt atteint plus tôt est ignoré
INF = 1 << 60



_SSL = {"ctx": None}


def ssl_ctx():
    """Contexte HTTPS : certificats certifi si disponibles, sinon ceux du système (utile sur Android)."""
    if _SSL["ctx"] is None:
        import ssl
        ctx = None
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:  # noqa: BLE001
            ctx = ssl.create_default_context()
        for d in ("/system/etc/security/cacerts", "/apex/com.android.conscrypt/cacerts"):
            if os.path.isdir(d):
                try:
                    ctx.load_verify_locations(capath=d)
                except Exception:  # noqa: BLE001
                    pass
        _SSL["ctx"] = ctx
    return _SSL["ctx"]


def now_local():
    return datetime.now(TZ) if TZ else datetime.now()


def hhmm(sec):
    m = int(sec) // 60 % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def dist_km(la1, lo1, la2, lo2):
    dy = (la2 - la1) * 110.57
    dx = (lo2 - lo1) * 111.32 * math.cos(math.radians((la1 + la2) / 2))
    return math.hypot(dx, dy)


# =============================================================================
# Valhalla (zones à pied / vélo / voiture en suivant les routes)
# =============================================================================
_cache = {}


def valhalla(path, body):
    key = path + json.dumps(body, sort_keys=True)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    req = urllib.request.Request(
        VALHALLA + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "carte-accessibilite-proto"})
    with urllib.request.urlopen(req, timeout=15, context=ssl_ctx()) as r:
        data = json.load(r)
    _cache[key] = (time.time(), data)
    return data


def access_minutes(lat, lon, slat, slon, lm):
    """Temps du point de départ jusqu'à la gare, en suivant les routes (repli : distance × détour)."""
    cfg = LASTMILE[lm]
    try:
        r = valhalla("/route", {"locations": [{"lat": lat, "lon": lon}, {"lat": slat, "lon": slon}],
                                "costing": cfg["costing"]})
        return r["trip"]["summary"]["time"] / 60.0
    except Exception:  # noqa: BLE001
        return dist_km(lat, lon, slat, slon) * DETOUR / cfg["speed"] * 60


def zones_routed(locs, cmap, lm):
    """Surfaces atteignables depuis les points `locs`, un contour par durée de `cmap` ({minutes: bande})."""
    cfg = LASTMILE[lm]
    body = {"locations": [{"lat": a, "lon": b} for a, b in locs], "costing": cfg["costing"],
            "contours": [],
            "polygons": True, "denoise": 0.7, "generalize": 300}
    if cfg["costing"] == "pedestrian":
        body["costing_options"] = {"pedestrian": {"walking_speed": cfg["speed"]}}
    feats = []
    ws = sorted(cmap)
    for i in range(0, len(ws), 4):   # le serveur Valhalla public accepte au plus 4 contours par requête
        body["contours"] = [{"time": w} for w in ws[i:i + 4]]
        feats += valhalla("/isochrone", body).get("features", [])
    out = []
    for f in feats:
        try:
            w = int(round(float((f.get("properties") or {})["contour"])))
        except (KeyError, TypeError, ValueError):
            continue
        band, geom = cmap.get(w), f.get("geometry")
        if band is not None and geom:
            out.append((band, geom))
    if not out:
        raise RuntimeError("réponse Valhalla vide")
    return out


def circles_for(locs, cmap, lm):
    spd = LASTMILE[lm]["speed"]
    return [[la, lo, round(w / 60 * spd / DETOUR * 1000), band] for la, lo in locs for w, band in cmap.items()]


# =============================================================================
# Horaires
# =============================================================================
class Timetable:
    def __init__(self, path):
        with open(path, "rb") as f:
            d = pickle.load(f)
        self.day = d["day"]
        self.names, self.lat, self.lon, self.rail = d["names"], d["lat"], d["lon"], d["rail"]
        self.routes, self.heads = d["routes"], d["heads"]
        self.trip_route, self.trip_head = d["trip_route"], d["trip_head"]
        c = d["conn"]
        self.dep, self.arr, self.frm, self.to, self.trip, self.flags = (
            c["dep"], c["arr"], c["frm"], c["to"], c["trip"], c["flags"])
        self.foot_start, self.foot_to, self.foot_sec = d["foot_start"], d["foot_to"], d["foot_sec"]
        self.n = len(self.names)
        self.grid = {}
        for v in range(self.n):
            self.grid.setdefault((math.floor(self.lat[v] / 0.01), math.floor(self.lon[v] / 0.01)), []).append(v)

    def nearby(self, lat, lon, r_km, rail_only=False):
        """Arrêts à moins de r_km, du plus proche au plus lointain : [(nœud, distance km)]."""
        cl = max(math.cos(math.radians(lat)), 0.2)
        ny, nx = int(r_km / 1.1057) + 1, int(r_km / (1.1132 * cl)) + 1
        ci, cj = math.floor(lat / 0.01), math.floor(lon / 0.01)
        out = []
        for i in range(ci - ny, ci + ny + 1):
            for j in range(cj - nx, cj + nx + 1):
                for v in self.grid.get((i, j), ()):
                    if rail_only and not self.rail[v]:
                        continue
                    d = dist_km(lat, lon, self.lat[v], self.lon[v])
                    if d <= r_km:
                        out.append((d, v))
        out.sort()
        return [(v, d) for d, v in out]

    def scan(self, seeds, t0, tmax):
        """Connection Scan : arrivée la plus tôt à chaque nœud. seeds = {nœud: secondes d'accès}."""
        n, end = self.n, t0 + tmax
        arrive, ready, pred = [INF] * n, [INF] * n, [None] * n
        fs, ft, fsec = self.foot_start, self.foot_to, self.foot_sec

        def relax_foot(v):
            a = arrive[v]
            for k in range(fs[v], fs[v + 1]):
                w, a2 = ft[k], a + fsec[k]
                if a2 < arrive[w] and a2 <= end:
                    arrive[w], ready[w], pred[w] = a2, a2 + FOOT_BUF, -v - 1

        seed_sec = {}
        for v, sec in seeds.items():
            a = t0 + int(sec)
            if a < arrive[v] and a <= end:
                arrive[v], ready[v], pred[v] = a, a, None
                seed_sec[v] = int(sec)
        for v in list(seed_sec):
            relax_foot(v)

        dep, arr, frm, to, trip, flags = self.dep, self.arr, self.frm, self.to, self.trip, self.flags
        board = {}
        i, total = bisect.bisect_left(dep, t0), len(dep)
        while i < total:
            d = dep[i]
            if d > end:
                break
            tp = trip[i]
            if tp not in board:
                if flags[i] & 1 and ready[frm[i]] <= d:
                    board[tp] = i
                else:
                    i += 1
                    continue
            if flags[i] & 2:
                a, v = arr[i], to[i]
                if a < arrive[v] and a <= end:
                    arrive[v], ready[v], pred[v] = a, a + XFER, i
                    relax_foot(v)
            i += 1
        return ScanResult(self, arrive, pred, board, seed_sec)


class ScanResult:
    def __init__(self, tt, arrive, pred, board, seed_sec):
        self.tt, self.arrive, self.pred, self.board, self.seed = tt, arrive, pred, board, seed_sec

    def walk_only(self, v):
        """Vrai si v est atteint uniquement à pied depuis le départ (sans prendre un seul véhicule)."""
        for _ in range(25):
            p = self.pred[v]
            if p is None:
                return True
            if p >= 0:
                return False
            v = -p - 1
        return False

    def path(self, v):
        """Trajet détaillé jusqu'au nœud v : liste de tronçons (marche / ligne)."""
        tt, legs = self.tt, []
        for _ in range(25):
            p = self.pred[v]
            if p is None:
                legs.append({"type": "walk", "from": "Départ", "to": tt.names[v],
                             "min": round(self.seed.get(v, 0) / 60, 1)})
                break
            if p >= 0:
                tp = tt.trip[p]
                b = self.board[tp]
                u = tt.frm[b]
                label, kind = tt.routes[tt.trip_route[tp]]
                legs.append({"type": "ride", "kind": kind, "line": label, "dir": tt.heads[tt.trip_head[tp]],
                             "from": tt.names[u], "to": tt.names[v],
                             "dep": hhmm(tt.dep[b]), "arr": hhmm(tt.arr[p])})
                v = u
            else:
                u = -p - 1
                legs.append({"type": "walk", "from": tt.names[u], "to": tt.names[v],
                             "min": round((self.arrive[v] - self.arrive[u]) / 60, 1)})
                v = u
        legs.reverse()
        return legs


DL = {"state": "idle", "done": 0, "total": 0, "error": None}


def download_timetable():
    """Télécharge horaires.bin depuis la release GitHub (fichier temporaire puis remplacement)."""
    tmp = TT_PATH.with_name(TT_PATH.name + ".part")
    DL.update(state="running", done=0, total=0, error=None)
    try:
        req = urllib.request.Request(RELEASE_URL, headers={"User-Agent": "carte-accessibilite"})
        with urllib.request.urlopen(req, timeout=60, context=ssl_ctx()) as r, open(tmp, "wb") as f:
            DL["total"] = int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                DL["done"] += len(chunk)
        if DL["total"] and DL["done"] != DL["total"]:
            raise OSError("téléchargement incomplet")
        os.replace(tmp, TT_PATH)
        DL["state"] = "done"
        print("horaires téléchargés :", TT_PATH)
    except Exception as e:  # noqa: BLE001
        DL.update(state="error", error=f"{type(e).__name__}: {e}")
        print("téléchargement des horaires impossible :", DL["error"])
        try:
            tmp.unlink()
        except OSError:
            pass


def ensure_timetable():
    """Lance le téléchargement en arrière-plan si le fichier manque ou a plus de MAX_AGE_DAYS jours."""
    stale = (not TT_PATH.is_file()) or (time.time() - TT_PATH.stat().st_mtime > MAX_AGE_DAYS * 86400)
    if stale and DL["state"] != "running":
        DL["state"] = "running"
        threading.Thread(target=download_timetable, daemon=True).start()


_tt = {"obj": None, "mtime": None}
_tt_lock = threading.Lock()


def get_timetable():
    with _tt_lock:
        if not TT_PATH.is_file():
            if DL["state"] == "running":
                pct = f" ({100 * DL['done'] // DL['total']} %)" if DL["total"] else ""
                raise RuntimeError(f"Téléchargement des horaires en cours{pct}. Réessayez dans un instant.")
            if DL["state"] == "error":
                raise RuntimeError(f"Téléchargement des horaires impossible : {DL['error']}. "
                                   f"Placez horaires.bin à côté de server.py ({RELEASE_URL}).")
            raise RuntimeError(f"Fichier d'horaires introuvable ({TT_PATH.name}). "
                               "Créez-le avec gtfs_prep.py et placez-le à côté de server.py.")
        m = TT_PATH.stat().st_mtime
        if _tt["obj"] is None or _tt["mtime"] != m:
            _tt["obj"], _tt["mtime"] = Timetable(TT_PATH), m
        return _tt["obj"]


# =============================================================================
# Moteur
# =============================================================================
def qfloor(w):
    """Arrondi vers le bas : pas de 5 min dès 10 min (regroupe les requêtes), minutes entières avant."""
    return int(w // 5 * 5) if w >= 10 else int(w)


def contour_map(tm, limit, cfg, edges):
    """Contours {minutes: bande} de la zone à pied autour d'un point atteint à tm min, marche max `limit` min.
    Un contour par bande de couleur franchie : la couleur d'un point est celle de (temps au point + marche)."""
    n = len(edges)
    b0 = next((k for k in range(n) if tm < edges[k]), n - 1)
    cmap = {}
    for k in range(b0, n):
        w = edges[k] - tm
        if w >= limit:
            q = qfloor(limit)
            if q >= 1:
                cmap.setdefault(q, k)
            break
        q = qfloor(w)
        if q >= 1:
            cmap.setdefault(q, k)
    return cmap


def stops_in_zone(tt, lat, lon, full, lm, job):
    """Arrêts dans la zone accessible depuis le point PRÉCIS en `full` min : {nœud: secondes de trajet}.
    Les temps suivent les routes (matrice Valhalla) ; repli : distance à vol d'oiseau × détour."""
    cfg = LASTMILE[lm]
    spd = cfg["speed"]
    cand = tt.nearby(lat, lon, full / 60 * spd)[:75]   # à vol d'oiseau : borne minimale du trajet
    if not cand:
        return {}
    chunks = [cand[i:i + 25] for i in range(0, len(cand), 25)]

    def one(chunk):
        body = {"sources": [{"lat": lat, "lon": lon}], "costing": cfg["costing"],
                "targets": [{"lat": tt.lat[v], "lon": tt.lon[v]} for v, _ in chunk]}
        if cfg["costing"] == "pedestrian":
            body["costing_options"] = {"pedestrian": {"walking_speed": spd}}
        try:
            row = valhalla("/sources_to_targets", body)["sources_to_targets"][0]
            return [(chunk[c["to_index"]][0], c.get("time")) for c in row]
        except Exception:  # noqa: BLE001
            job["failed"] += 1
            return [(v, d * DETOUR / spd * 3600) for v, d in chunk]

    out = {}
    with ThreadPoolExecutor(3) as ex:
        for part in ex.map(one, chunks):
            for v, sec in part:
                if sec is not None and sec <= full * 60:
                    out[v] = float(sec)
    return out


def compute(lat, lon, mode, date, time_, lm, walk_limit, job, custom=None):
    """Étapes (affichées en direct, couleur = temps total) :
       1/4 zone à pied depuis le point précis ;  2/4 trains depuis les arrêts de cette zone ;
       3/4 bus (depuis la zone, puis depuis les arrêts desservis) ;  4/4 dernier kilomètre à pied avec le temps restant.
       Le balayage des horaires (un seul passage) donne trains et bus ensemble : le trajet le plus court gagne."""
    tt = get_timetable()
    cfg, lmc = dict(MODES[mode]), LASTMILE[lm]
    if custom:   # domaines de couleur réglés à la main : minimum + 4 limites croissantes (min)
        cfg["min"], cfg["max"] = custom[0], custom[-1]
    spd = lmc["speed"]
    if time_:
        hh, mm = (int(x) for x in time_.split(":")[:2])
        t0 = hh * 3600 + mm * 60
    else:
        n = now_local()
        t0 = n.hour * 3600 + n.minute * 60
    full = lmc["cap"] if walk_limit <= 0 else min(walk_limit, lmc["cap"])
    span = cfg["max"] - cfg["min"]
    edges = list(custom[1:]) if custom else [cfg["min"] + span * k / 4 for k in (1, 2, 3, 4)]

    def band_of(tm):
        return next((k for k in range(len(edges)) if tm < edges[k]), len(edges) - 1)

    job["meta"] = {"min": cfg["min"], "max": cfg["max"], "edges": edges, "origin_station": "—", "access_min": 0,
                   "t0": hhmm(t0), "speed": spd, "lm": lm, "day": tt.day}

    # file de calcul des zones (3 fils) : le vert passe toujours en premier
    tasks = queue.PriorityQueue()
    seq = itertools.count()

    def worker():
        while True:
            band, _, payload = tasks.get()
            try:
                if payload is None:
                    return
                kind, locs, cmap = payload
                if kind == "route":
                    try:
                        for b, geom in zones_routed(locs, cmap, lm):
                            job["items"].append({"k": "area", "band": b, "geoms": [geom]})
                        continue
                    except Exception:  # noqa: BLE001
                        job["failed"] += 1   # zones simplifiées en disques : signalé dans la page
                job["items"].append({"k": "circles", "c": circles_for(locs, cmap, lm)})
            finally:
                tasks.task_done()

    workers = [threading.Thread(target=worker, daemon=True) for _ in range(3)]
    for w in workers:
        w.start()

    def finish():
        for _ in workers:
            tasks.put((99, next(seq), None))
        while tasks.unfinished_tasks > len(workers):
            job["stage"] = f"4/4 Dernier kilomètre à pied… ({tasks.unfinished_tasks - len(workers)} zones restantes)"
            time.sleep(0.5)
        for w in workers:
            w.join(timeout=60)
        job["stage"] = "Terminé"

    # 1/4 zone à pied depuis le point précis, selon les réglages
    job["stage"] = "1/4 Zone à pied depuis le départ…"
    if cfg["min"] == 0:
        cmap0 = contour_map(0.0, min(full, cfg["max"]), cfg, edges)
        if cmap0:
            tasks.put((0, next(seq), ("route", [(lat, lon)], cmap0)))
            job["items"].append({"k": "stops", "stops": [{
                "id": "origin", "name": "Départ", "lat": lat, "lon": lon, "total": 0.0, "limit_min": max(cmap0),
                "path": [], "phase": 1, "band": 0}]})

    # arrêts dans cette zone (temps de marche réels sur les routes)
    seeds = stops_in_zone(tt, lat, lon, full, lm, job)
    if not seeds:
        job["notice"] = ("Aucun arrêt de transport dans la zone à pied : augmentez la durée maximale "
                         "du dernier kilomètre pour inclure une gare ou un arrêt de bus.")
        finish()
        return
    rails = [(sec, v) for v, sec in seeds.items() if tt.rail[v]]
    first = min(rails)[1] if rails else min(seeds, key=seeds.get)
    job["meta"].update(origin_station=tt.names[first], access_min=round(seeds[first] / 60, 1))

    # 2/4 et 3/4 : parcours possibles depuis ces arrêts avec le temps restant (un seul balayage)
    job["stage"] = "2/4 Trains et 3/4 bus depuis les arrêts de la zone…"
    res = tt.scan(seeds, t0, cfg["max"] * 60)

    # arrêts atteints en véhicule, dans la plage du mode, du plus tôt au plus tard ; on écarte les arrêts dominés
    reached = []
    for v in range(tt.n):
        a = res.arrive[v]
        if a < INF:
            tm = (a - t0) / 60
            if cfg["min"] <= tm <= cfg["max"] and not res.walk_only(v):
                reached.append((tm, v, tt.lat[v], tt.lon[v]))
    reached.sort(key=lambda x: x[0])
    kept, kgrid = [], {}
    if cfg["min"] == 0:   # le point de départ lui-même domine les arrêts qui sont juste à côté
        kgrid[(math.floor(lat / 0.004), math.floor(lon / 0.004))] = [(0.0, lat, lon)]
    for tm, v, la, lo in reached:
        ci, cj = math.floor(la / 0.004), math.floor(lo / 0.004)
        dominated = False
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for ta, la2, lo2 in kgrid.get((ci + di, cj + dj), ()):
                    d = dist_km(la, lo, la2, lo2)
                    if d * 1000 <= DOM_RADIUS_M and ta + d * DETOUR / spd * 60 <= tm + 0.1:
                        dominated = True
                        break
                if dominated:
                    break
            if dominated:
                break
        if not dominated:
            kept.append((tm, v, la, lo))
            kgrid.setdefault((ci, cj), []).append((tm, la, lo))

    info = []
    for tm, v, la, lo in kept:
        cmap = contour_map(tm, min(full, cfg["max"] - tm), cfg, edges)
        if not cmap:
            continue
        legs = res.path(v)
        kinds = {l["kind"] for l in legs if l["type"] == "ride"}
        info.append({"phase": 2 if kinds <= {"train"} else 3, "tm": tm, "v": v, "lat": la, "lon": lo,
                     "cmap": cmap, "legs": legs})

    for phase, label in ((2, "2/4 Trains"), (3, "3/4 Bus")):
        items = [{"id": str(x["v"]), "name": tt.names[x["v"]], "lat": x["lat"], "lon": x["lon"],
                  "total": round(x["tm"], 1), "limit_min": max(x["cmap"]), "path": x["legs"],
                  "phase": phase, "band": band_of(x["tm"])} for x in info if x["phase"] == phase]
        job["stage"] = f"{label} : {len(items)} arrêts atteints"
        if items:
            job["items"].append({"k": "stops", "stops": items})

    # 4/4 dernier kilomètre : zone à pied autour de chaque arrêt, avec le temps restant (vert d'abord)
    job["stage"] = "4/4 Dernier kilomètre à pied…"
    groups = {}
    for x in info:
        groups.setdefault((band_of(x["tm"]), tuple(sorted(x["cmap"].items()))), []).append((x["lat"], x["lon"]))
    for (b0, key), locs in sorted(groups.items(), key=lambda g: g[0][0]):
        kind = "route" if b0 < ROUTED_BANDS else "circles"
        for i in range(0, len(locs), GROUP_SIZE):
            tasks.put((b0, next(seq), (kind, locs[i:i + GROUP_SIZE], dict(key))))
    finish()


JOBS = {}


def parse_custom(txt):
    """'min,e1,e2,e3,e4' (minutes) -> [min,e1,e2,e3,e4] si valide (croissant, max 24 h), sinon None."""
    try:
        v = [float(x) for x in (txt or "").split(",")]
    except ValueError:
        return None
    if len(v) < 2 or v[0] < 0 or any(b <= a for a, b in zip(v, v[1:])) or v[-1] > 1440:
        return None
    return v


def run_job(job, args):
    try:
        compute(*args[:7], job=job, custom=args[7] if len(args) > 7 else None)
        job["state"] = "done"
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        job["error"] = f"{type(e).__name__}: {e}"
        job["state"] = "error"


def find_index():
    for d in (HERE, Path.cwd()):
        p = d / "index.html"
        if p.is_file():
            return p
    return None


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):  # noqa: N802
        # Une exception non gérée ferme la connexion sans réponse (ERR_EMPTY_RESPONSE) :
        # on renvoie à la place un message lisible.
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                self._send(500, f"Erreur serveur : {e}", "text/plain")
            except Exception:  # noqa: BLE001
                pass

    def _route(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            page = find_index()
            if page is None:
                self._send(500, "index.html introuvable. Placez index.html dans le même dossier que server.py "
                                f"(dossier cherché : {HERE}).", "text/plain")
            else:
                self._send(200, page.read_bytes(), "text/html")
        elif u.path == "/api/version":
            try:
                v = (HERE / "version.txt").read_text().strip()
            except Exception:  # noqa: BLE001
                v = "dev"
            self._send(200, json.dumps({"version": v}))
        elif u.path == "/api/start":
            try:
                get_timetable()   # erreur claire tout de suite si le fichier d'horaires manque
                lm = q.get("lastmile", "walk")
                lm = lm if lm in LASTMILE else "walk"
                mode = q.get("mode", "regional")
                mode = mode if mode in MODES else "regional"
                args = (float(q["lat"]), float(q["lon"]), mode, q.get("date"), q.get("time"),
                        lm, float(q.get("limit", 15)), parse_custom(q.get("edges")))
                jid = uuid.uuid4().hex
                job = {"state": "running", "stage": "Démarrage…", "items": [], "meta": None, "failed": 0,
                       "notice": None}
                JOBS[jid] = job
                threading.Thread(target=run_job, args=(job, args), daemon=True).start()
                self._send(200, json.dumps({"id": jid}))
            except Exception as e:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(e)}))
        elif u.path == "/api/status":
            job = JOBS.get(q.get("id", ""))
            if not job:
                self._send(404, json.dumps({"state": "error", "error": "Calcul inconnu (serveur relancé ?)"}))
            else:
                since = int(q.get("since", 0) or 0)
                items = job["items"]
                n = len(items)
                self._send(200, json.dumps({"state": job["state"], "stage": job.get("stage"),
                                            "meta": job.get("meta"), "error": job.get("error"),
                                            "failed": job.get("failed", 0), "notice": job.get("notice"),
                                            "items": items[since:n], "next": n}))
        else:
            self._send(404, "{}")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"Serveur sur http://localhost:{PORT}  (Ctrl+C pour arrêter)")
    print("index.html :", find_index() or f"INTROUVABLE (à placer dans {HERE})")
    ensure_timetable()
    print("horaires   :", TT_PATH if TT_PATH.is_file() else f"en cours de téléchargement depuis {RELEASE_URL}")
    try:
        webbrowser.open(f"http://localhost:{PORT}")
    except Exception:  # noqa: BLE001
        pass
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
