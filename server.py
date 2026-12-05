#!/usr/bin/env python3
"""Carte d'accessibilité en transports publics - prototype.

Lancer :  python3 server.py   puis ouvrir http://localhost:8000
Aucune dépendance (bibliothèque standard uniquement).

Principe (par étapes, affichage en direct, du plus proche au plus lointain) :
  1. zone à pied autour du point de départ
  2. gare de départ (temps d'accès déduit) puis trains : arrêts atteints avec leur heure d'arrivée
  3. bus depuis les arrêts verts (dont la gare de départ), puis jaunes, orange, rouges
  4. zones à pied autour de chaque arrêt atteint (dernier kilomètre)
  En cas de doublon, le temps le plus court est toujours conservé.

Données :
  - horaires : https://transport.opendata.ch  (tableaux de départs avec liste des arrêts desservis)
  - zones à pied / vélo / voiture en suivant les routes : serveur public Valhalla (OpenStreetMap),
    avec repli sur de simples disques si Valhalla ne répond pas.
"""
import itertools
import json
import math
import queue
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zurich")
except Exception:  # noqa: BLE001
    TZ = None

API = "https://transport.opendata.ch/v1"
VALHALLA = "https://valhalla1.openstreetmap.de"
HERE = Path(__file__).parent
PORT = 8000

# --- Échelles (minutes) par mode : à ajuster librement -------------------
MODES = {
    "regional":      {"min": 0,  "max": 90},
    "interregional": {"min": 0,  "max": 180},
    "national":      {"min": 0,  "max": 360},
    "international": {"min": 90, "max": 720},
}
# Étendue du calcul par mode (nombre d'arrêts développés = nombre d'appels réseau)
PLAN = {
    "regional":      {"train_waves": 2, "train_cap": 15, "bus": True,  "bus_cap": 30},
    "interregional": {"train_waves": 3, "train_cap": 20, "bus": True,  "bus_cap": 20},
    "national":      {"train_waves": 3, "train_cap": 25, "bus": False, "bus_cap": 0},
    "international": {"train_waves": 3, "train_cap": 25, "bus": False, "bus_cap": 0},
}
# Dernier kilomètre : vitesse (km/h) pour le repli, coût Valhalla, durée max d'un contour (min)
LASTMILE = {
    "walk":      {"speed": 4,  "costing": "pedestrian", "cap": 60},
    "publibike": {"speed": 14, "costing": "bicycle",    "cap": 120},
    "mobility":  {"speed": 30, "costing": "auto",       "cap": 120},
}
ROUTED_BANDS = 2                 # bandes 0-1 (vert, jaune) : zones suivant les routes ; au-delà : disques simples
TRANSFER_MIN = 3                 # correspondance minimale
GROUP_SIZE = 10                  # arrêts regroupés dans une même requête Valhalla
BUS_CATS = {"B", "BUS", "NB", "NFB", "T", "NFT", "TRAM", "FUN", "GB", "SL"}
BAND_NAMES = ["verts", "jaunes", "orange", "rouges"]

_cache = {}


def _cached(key, fn, retries=2):
    if key in _cache and time.time() - _cache[key][0] < 1800:
        return _cache[key][1]
    last = None
    for i in range(retries + 1):
        try:
            data = fn()
            _cache[key] = (time.time(), data)
            return data
        except Exception as e:  # noqa: BLE001
            last = e
            # limite de débit du service (HTTP 429) : on attend plus longtemps avant de réessayer
            time.sleep((2.5 if "429" in str(e) else 0.5) * (i + 1))
    raise last


def http_json(path, params):
    url = f"{API}/{path}?{urllib.parse.urlencode(params, doseq=True)}"

    def go():
        with urllib.request.urlopen(url, timeout=20) as r:
            return json.load(r)
    return _cached(url, go)


def valhalla(path, body):
    key = "V" + path + json.dumps(body, sort_keys=True)

    def go():
        req = urllib.request.Request(
            VALHALLA + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "carte-accessibilite-proto"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    return _cached(key, go, retries=0)


def haversine_km(a, b, c, d):
    p = math.pi / 180
    h = (math.sin((c - a) * p / 2) ** 2
         + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def safe(fn, *a):
    try:
        return fn(*a)
    except Exception:  # noqa: BLE001
        return None


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def now_local():
    return datetime.now(TZ) if TZ else datetime.now().astimezone()


def quantize(m, full=None):
    """Arrondit une durée de marche pour regrouper les requêtes (pas de 10 min).
    La limite choisie par l'utilisateur (`full`) est gardée telle quelle."""
    if full is not None and m >= full - 0.01:
        return max(1, int(full))
    m = int(m)
    if m >= 10:
        return m // 10 * 10
    return 5 if m >= 5 else max(1, m)


# --- Données horaires ------------------------------------------------------
def nearest_stations(lat, lon):
    data = http_json("locations", {"x": lat, "y": lon, "type": "station"})
    out = []
    for s in data.get("stations", []):
        c = s.get("coordinate") or {}
        if s.get("id") and c.get("x") is not None:
            out.append({"id": s["id"], "name": s["name"], "lat": c["x"], "lon": c["y"],
                        "icon": (s.get("icon") or "").lower()})
    return out


def is_train(s):
    """Gare ferroviaire ? (icône du service ; à défaut, nom sans virgule : « Bern » = gare, « Bern, Bahnhof » = bus)"""
    return s["icon"] == "train" or (not s["icon"] and "," not in s["name"])


def find_train_stations(lat, lon, near):
    found = {s["id"]: s for s in near if is_train(s)}
    if not found:
        # centre-ville dense : les 10 arrêts les plus proches sont tous des bus -> grille de recherche élargie (~4,5 km)
        dlat, dlon = 1.5 / 111.0, 1.5 / (111.0 * math.cos(math.radians(lat)))
        pts = [(lat + i * dlat, lon + j * dlon) for i in range(-3, 4) for j in range(-3, 4)
               if (i or j) and math.hypot(i, j) <= 3.2]
        with ThreadPoolExecutor(6) as ex:
            for res in ex.map(lambda p: safe(nearest_stations, *p), pts):
                for s in res or []:
                    if is_train(s):
                        found[s["id"]] = s
    return sorted(found.values(), key=lambda s: haversine_km(lat, lon, s["lat"], s["lon"]))


def board(stop_id, when, kind, limit):
    wl = when.astimezone(TZ) if TZ else when
    params = [("station", stop_id), ("limit", limit), ("datetime", wl.strftime("%Y-%m-%d %H:%M"))]
    for t in (("train",) if kind == "train" else ("bus", "tram")):
        params.append(("transportations[]", t))
    return http_json("stationboard", params).get("stationboard", [])


def board_window(stop_id, when, kind, window_min, limit, max_calls=3):
    """Départs sur au moins `window_min` minutes (sinon, à un arrêt très fréquenté, les lignes
    à faible cadence comme les S-Bahn à la demi-heure passent à côté)."""
    out, cur = [], when
    for _ in range(max_calls):
        data = board(stop_id, cur, kind, limit)
        out += data
        if len(data) < limit:
            break
        deps = [parse_dt((e.get("stop") or {}).get("departure")) for e in data]
        deps = [d for d in deps if d]
        if not deps or max(deps) >= when + timedelta(minutes=window_min):
            break
        cur = max(max(deps), cur + timedelta(minutes=1))
    return out


def reach_from(stop, t0, kind, max_min, limit):
    """Arrêts atteignables depuis `stop` par train ou bus (une requête = tous les arrêts desservis)."""
    extra = 0 if stop.get("seed") else TRANSFER_MIN
    when = t0 + timedelta(minutes=stop["t"] + extra)
    out = {}
    for e in board_window(stop["id"], when, kind, 45 if stop.get("seed") else 30, limit):
        cat = (e.get("category") or "").upper()
        if (kind == "bus") != (cat in BUS_CATS):
            continue
        dep_s = (e.get("stop") or {}).get("departure")
        dep = parse_dt(dep_s)
        pl = e.get("passList") or []
        if not dep or not pl:
            continue
        start = 0
        for i, p in enumerate(pl):
            if (p.get("station") or {}).get("id") == stop["id"]:
                start = i + 1
                break
        num = str(e.get("number") or "").strip()
        if kind == "bus":
            line = ("Tram " if cat in ("T", "NFT", "TRAM") else "Bus ") + num
        else:
            line = (cat + " " + num).strip()
        for p in pl[start:]:
            st = p.get("station") or {}
            arr = parse_dt(p.get("arrival"))
            c = st.get("coordinate") or {}
            if not arr or arr <= dep or st.get("id") is None or c.get("x") is None:
                continue
            mins = (arr - t0).total_seconds() / 60
            if mins > max_min:
                break
            sid = st["id"]
            if sid in out and out[sid]["t"] <= mins:
                continue
            out[sid] = {"id": sid, "name": st.get("name") or sid, "lat": c["x"], "lon": c["y"], "t": mins,
                        "leg": {"type": "ride", "kind": kind, "line": line.strip(), "dir": e.get("to"),
                                "from": stop["name"], "to": st.get("name") or sid,
                                "dep": dep_s[11:16], "arr": p["arrival"][11:16]}}
    return out


def relax(settled, out, parent_id, mode):
    """Garde pour chaque arrêt le trajet le plus court."""
    changed = []
    for sid, c in out.items():
        cur = settled.get(sid)
        if cur is None or c["t"] < cur["t"] - 0.5:
            settled[sid] = {"id": sid, "name": c["name"], "lat": c["lat"], "lon": c["lon"], "t": c["t"],
                            "mode": mode, "parent": parent_id, "leg": c["leg"]}
            changed.append(sid)
    return changed


def path_of(settled, sid):
    legs, seen = [], set()
    while sid and sid != "origin" and sid not in seen and len(legs) < 12:
        seen.add(sid)
        s = settled[sid]
        if s.get("leg"):
            legs.append(s["leg"])
        sid = s.get("parent")
    return legs[::-1]


# --- Zones à pied / vélo / voiture ----------------------------------------
def access_minutes(lat, lon, slat, slon, lm):
    """Temps du point de départ jusqu'à la gare de départ, en suivant les routes."""
    cfg = LASTMILE[lm]
    try:
        r = valhalla("/route", {"locations": [{"lat": lat, "lon": lon}, {"lat": slat, "lon": slon}],
                                "costing": cfg["costing"]})
        return r["trip"]["summary"]["time"] / 60.0
    except Exception:  # noqa: BLE001
        return haversine_km(lat, lon, slat, slon) * 1.3 / cfg["speed"] * 60


def circle_geom(lat, lon, r_km, steps=20):
    dlat = r_km / 111.0
    dlon = r_km / (111.0 * math.cos(math.radians(lat)))
    ring = [[lon + dlon * math.cos(2 * math.pi * i / steps), lat + dlat * math.sin(2 * math.pi * i / steps)]
            for i in range(steps)]
    ring.append(ring[0])
    return {"type": "Polygon", "coordinates": [ring]}


def reach_group(locs, minutes, lm):
    """Surface atteignable depuis le plus proche de plusieurs points, en `minutes` (une seule requête)."""
    cfg = LASTMILE[lm]
    body = {"locations": [{"lat": a, "lon": b} for a, b in locs], "costing": cfg["costing"],
            "contours": [{"time": minutes}], "polygons": True, "denoise": 0.7, "generalize": 300}
    if cfg["costing"] == "pedestrian":
        body["costing_options"] = {"pedestrian": {"walking_speed": cfg["speed"]}}
    try:
        r = valhalla("/isochrone", body)
        geoms = [f["geometry"] for f in r.get("features", []) if f.get("geometry")]
        if geoms:
            return geoms
    except Exception:  # noqa: BLE001
        pass
    return [circle_geom(a, b, minutes / 60 * cfg["speed"] / 1.3) for a, b in locs]


# --- Calcul progressif -------------------------------------------------------
def compute(lat, lon, mode, date, time_, lm, walk_limit, job):
    cfg, plan, lmc = MODES[mode], PLAN[mode], LASTMILE[lm]

    if date and time_:
        naive = datetime.strptime(f"{date} {time_}", "%Y-%m-%d %H:%M")
        t0 = naive.replace(tzinfo=TZ) if TZ else naive.astimezone()
    else:
        t0 = now_local()

    def band_of(t):
        return min(3, max(0, int((t - cfg["min"]) / (cfg["max"] - cfg["min"]) * 4)))

    job["stage"] = "Recherche des arrêts proches…"
    near = nearest_stations(lat, lon)
    if not near:
        raise RuntimeError("Aucun arrêt trouvé près de ce point.")
    job["stage"] = "Recherche de la gare la plus proche…"
    trains = find_train_stations(lat, lon, near)
    origin_st = trains[0] if trains else near[0]
    access = access_minutes(lat, lon, origin_st["lat"], origin_st["lon"], lm)
    job["meta"] = {"min": cfg["min"], "max": cfg["max"], "origin_station": origin_st["name"],
                   "access_min": round(access, 1), "t0": (t0.astimezone(TZ) if TZ else t0).strftime("%H:%M"),
                   "speed": lmc["speed"], "lm": lm}

    settled = {"origin": {"id": "origin", "name": "Départ", "lat": lat, "lon": lon, "t": 0.0,
                          "mode": "walk", "parent": None, "leg": None}}
    seeds = [(origin_st, access)]
    train_seed_ids = [origin_st["id"]]
    for s in trains[1:3]:   # autres gares proches (moins de 2,5 km)
        d = haversine_km(lat, lon, s["lat"], s["lon"])
        if d <= 2.5:
            seeds.append((s, d * 1.3 / lmc["speed"] * 60))
            train_seed_ids.append(s["id"])
    for s in near:   # + arrêts de bus tout proches du départ
        if all(s["id"] != x[0]["id"] for x in seeds) and not is_train(s) and len(seeds) < 6:
            seeds.append((s, haversine_km(lat, lon, s["lat"], s["lon"]) * 1.3 / lmc["speed"] * 60))
    for s, acc in seeds:
        settled[s["id"]] = {"id": s["id"], "name": s["name"], "lat": s["lat"], "lon": s["lon"], "t": acc,
                            "mode": "seed", "parent": "origin", "seed": True,
                            "leg": {"type": "walk", "from": "Départ", "to": s["name"], "min": round(acc, 1)}}

    emitted = {}
    tasks = queue.PriorityQueue()   # zones à calculer, le vert d'abord ; traitées en parallèle de la recherche d'horaires
    seq = itertools.count()

    def worker():
        while True:
            band, _, payload = tasks.get()
            try:
                if payload is None:
                    return
                locs, lim = payload
                if band < ROUTED_BANDS:
                    geoms = reach_group(locs, lim, lm)
                else:   # zones lointaines : simples disques (rapide, moins précis)
                    geoms = [circle_geom(a, b, lim / 60 * lmc["speed"] / 1.3) for a, b in locs]
                job["items"].append({"k": "area", "band": band, "geoms": geoms})
            except Exception:  # noqa: BLE001
                pass
            finally:
                tasks.task_done()

    workers = [threading.Thread(target=worker, daemon=True) for _ in range(3)]
    for w in workers:
        w.start()

    def emit(ids):
        """Publie les arrêts (détail du trajet) et met leurs zones en file d'attente."""
        stops = []
        full = min(lmc["cap"], walk_limit) if walk_limit > 0 else None
        for sid in ids:
            s = settled[sid]
            if not (cfg["min"] <= s["t"] <= cfg["max"]):
                continue
            if sid in emitted and emitted[sid] <= s["t"] + 0.5:
                continue
            left = cfg["max"] - s["t"]
            limit = left if walk_limit <= 0 else min(left, walk_limit)
            limit = min(limit, lmc["cap"])
            if limit < 1:
                continue
            emitted[sid] = s["t"]
            stops.append({"id": sid, "name": s["name"], "lat": s["lat"], "lon": s["lon"],
                          "total": round(s["t"], 1), "limit_min": quantize(limit, full), "mode": s["mode"],
                          "path": path_of(settled, sid), "band": band_of(s["t"])})
        if not stops:
            return
        job["items"].append({"k": "stops", "stops": [{k: v for k, v in s.items() if k != "band"} for s in stops]})
        groups = {}
        for s in stops:
            groups.setdefault((s["band"], s["limit_min"]), []).append(s)
        for (b, lim), arr in groups.items():
            for i in range(0, len(arr), GROUP_SIZE):
                tasks.put((b, next(seq), ([(x["lat"], x["lon"]) for x in arr[i:i + GROUP_SIZE]], lim)))

    # 1) zone à pied autour du point de départ
    job["stage"] = "Zone autour du départ…"
    emit(["origin"])
    # 2) gare de départ (temps d'accès déduit) et arrêts de bus tout proches
    job["stage"] = "Gare de départ…"
    emit([s["id"] for s, _ in seeds])

    # 2b) trains : de la gare de départ, puis correspondances train -> train
    frontier, done_ids = list(train_seed_ids), set()
    for wave in range(plan["train_waves"]):
        cands = sorted((settled[i] for i in frontier if i in settled and i not in done_ids),
                       key=lambda s: s["t"])[:plan["train_cap"]]
        if not cands:
            break
        done_ids.update(s["id"] for s in cands)
        job["stage"] = "Trains depuis la gare de départ…" if wave == 0 else f"Trains, correspondance {wave}…"
        with ThreadPoolExecutor(6) as ex:
            res = list(ex.map(lambda s: (s, safe(reach_from, s, t0, "train", cfg["max"], 40) or {}), cands))
        new = []
        for s, out in res:
            new += relax(settled, out, s["id"], "train")
        frontier = list(dict.fromkeys(new))
        emit(sorted((i for i, s in settled.items() if s["mode"] == "train"), key=lambda i: settled[i]["t"]))

    # 3) bus depuis les arrêts verts (dont la gare de départ), puis jaunes, orange, rouges
    if plan["bus"]:
        bus_done = set()
        for b in range(4):
            for _ in range(2 if b < 3 else 0):   # pas de bus depuis les arrêts rouges
                cands = sorted((s for s in settled.values()
                                if s["id"] != "origin" and s["id"] not in bus_done and s["t"] <= cfg["max"]
                                and band_of(s["t"]) == b), key=lambda s: s["t"])[:plan["bus_cap"]]
                if not cands:
                    break
                bus_done.update(s["id"] for s in cands)
                job["stage"] = f"Bus depuis les arrêts {BAND_NAMES[b]} ({len(cands)})…"
                with ThreadPoolExecutor(6) as ex:
                    res = list(ex.map(lambda s: (s, safe(reach_from, s, t0, "bus", cfg["max"], 40) or {}), cands))
                for s, out in res:
                    relax(settled, out, s["id"], "bus")
            # correspondance bus -> train : arrêts atteints en bus qui sont des gares (nom sans virgule)
            if b < 3:
                stations = sorted((s for s in settled.values() if s["mode"] == "bus" and "," not in s["name"]
                                   and s["id"] not in done_ids and s["t"] <= cfg["max"] and band_of(s["t"]) == b),
                                  key=lambda s: s["t"])[:10]
                if stations:
                    done_ids.update(s["id"] for s in stations)
                    job["stage"] = f"Trains depuis les gares atteintes en bus ({len(stations)})…"
                    with ThreadPoolExecutor(6) as ex:
                        res = list(ex.map(lambda s: (s, safe(reach_from, s, t0, "train", cfg["max"], 40) or {}),
                                          stations))
                    for s, out in res:
                        relax(settled, out, s["id"], "train")
            # 4) zones à pied autour des arrêts de cette bande (définitifs : seuls des arrêts plus rapides les atteignent)
            job["stage"] = f"Zones autour des arrêts {BAND_NAMES[b]}…"
            emit([i for i, s in settled.items() if band_of(s["t"]) == b])
    job["stage"] = "Finalisation des zones…"
    for _ in workers:
        tasks.put((99, next(seq), None))
    tasks.join()
    job["stage"] = "Terminé"


JOBS = {}


def run_job(job, args):
    try:
        compute(*args, job=job)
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
        elif u.path == "/api/start":
            # Le calcul dure 1-2 min : lancé en arrière-plan, le navigateur interroge l'avancement.
            try:
                lm = q.get("lastmile", "walk")
                if lm not in LASTMILE:
                    lm = "walk"
                mode = q.get("mode", "regional")
                if mode not in MODES:
                    mode = "regional"
                args = (float(q["lat"]), float(q["lon"]), mode, q.get("date"), q.get("time"),
                        lm, float(q.get("limit", 15)))
                jid = uuid.uuid4().hex
                job = {"state": "running", "stage": "Démarrage…", "items": [], "meta": None}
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
                                            "items": items[since:n], "next": n}))
        else:
            self._send(404, "{}")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"Serveur sur http://localhost:{PORT}  (Ctrl+C pour arrêter)")
    print("index.html :", find_index() or f"INTROUVABLE (à placer dans {HERE})")
    try:
        webbrowser.open(f"http://localhost:{PORT}")
    except Exception:  # noqa: BLE001
        pass
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
