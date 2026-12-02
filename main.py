
# app.py : BusSP, ônibus de São Paulo em tempo real (FastAPI + PWA embarquée)
# Render, commande de démarrage : uvicorn app:app --host 0.0.0.0 --port $PORT
# requirements.txt : fastapi, uvicorn, httpx
# Variables d'environnement :
#   APILIB_TOKEN ou SPTRANS_TOKEN : obligatoire pour les vrais bus (sinon mode démo)
#   ORS_API_KEY : facultatif, marche à pied réelle
#   OSRM_BASE : facultatif, serveur de routage des rues

import asyncio
import math
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response

APILIB_TOKEN = os.getenv("APILIB_TOKEN", "").strip()
SPTRANS_TOKEN = os.getenv("SPTRANS_TOKEN", "").strip()
ORS_KEY = os.getenv("ORS_API_KEY", "").strip()
OSRM = os.getenv("OSRM_BASE", "https://router.project-osrm.org").rstrip("/")
DEMO = not (APILIB_TOKEN or SPTRANS_TOKEN)

APILIB_BASE = "https://gateway.apilib.prefeitura.sp.gov.br/sptrans/olhovivo/v2.1"
LEGACY_BASE = "https://api.olhovivo.sptrans.com.br/v2.1"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
ORS_URL = "https://api.openrouteservice.org/v2/directions/foot-walking/geojson"

TZ = ZoneInfo("America/Sao_Paulo")
SP_CENTER = (-23.5505, -46.6333)
WALK_M_MIN = 70.0      # environ 4,2 km/h
BUS_M_MIN = 250.0      # environ 15 km/h
WAIT_MIN = 5           # attente moyenne sans prévision
PLAN_RADIUS = 900      # rayon de recherche des lignes pour le planificateur (m)
STOP_NEAR_M = 400      # distance maximale de marche jusqu'à une parada (m)
TRANSFER_M = 250       # distance maximale de marche pour une baldeação (m)

app = FastAPI(title="BusSP")

_http = None
_legacy_logged = False
_cache = {}
_shape_cache = {}
_shape_tasks = {}
_walk_cache = {}
_geo_cache = {}
_osrm_sem = asyncio.Semaphore(3)
_nominatim_lock = asyncio.Lock()
_nominatim_last = 0.0


# ---------------------------------------------------------------------------
# Client HTTP et appels SPTrans
# ---------------------------------------------------------------------------

def http():
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=12, follow_redirects=True)
    return _http


async def _legacy_login():
    global _legacy_logged
    try:
        r = await http().post(f"{LEGACY_BASE}/Login/Autenticar", params={"token": SPTRANS_TOKEN})
        _legacy_logged = r.status_code == 200 and r.text.strip().lower() == "true"
    except httpx.HTTPError:
        _legacy_logged = False
    return _legacy_logged


async def _call(path, params):
    global _legacy_logged
    order = ["apilib", "legacy"] if APILIB_TOKEN else ["legacy", "apilib"]
    for strat in order:
        try:
            if strat == "apilib" and APILIB_TOKEN:
                r = await http().get(
                    APILIB_BASE + path,
                    params=params,
                    headers={"Authorization": f"Bearer {APILIB_TOKEN}"},
                )
            elif strat == "legacy" and SPTRANS_TOKEN:
                if not _legacy_logged and not await _legacy_login():
                    continue
                r = await http().get(LEGACY_BASE + path, params=params)
                if r.status_code in (401, 403):
                    _legacy_logged = False
            else:
                continue
            if r.status_code == 200:
                return r.json()
        except (httpx.HTTPError, ValueError):
            continue
    return None


def _cache_put(key, val):
    _cache[key] = (time.time(), val)
    if len(_cache) > 800:
        for k in sorted(_cache, key=lambda x: _cache[x][0])[:200]:
            _cache.pop(k, None)


async def sptrans(path, params=None, ttl=20):
    """Appel SPTrans avec cache. Si l'API échoue, renvoie l'ancienne valeur ou None."""
    params = params or {}
    key = path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    if DEMO:
        return None
    val = None
    for attempt in range(2):
        val = await _call(path, params)
        if val is not None:
            break
        await asyncio.sleep(0.4)
    if val is not None:
        _cache_put(key, val)
        return val
    if hit and now - hit[0] < max(ttl * 6, 180):
        return hit[1]
    return None


# ---------------------------------------------------------------------------
# Géométrie et utilitaires
# ---------------------------------------------------------------------------

def hav(lat1, lon1, lat2, lon2):
    """Distance à vol d'oiseau en mètres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000.0 * math.asin(min(1.0, math.sqrt(a)))


def nearest_idx(geom, lat, lon):
    best, bi = None, 0
    cos = math.cos(math.radians(lat))
    for i, (a, b) in enumerate(geom):
        d = (a - lat) ** 2 + ((b - lon) * cos) ** 2
        if best is None or d < best:
            best, bi = d, i
    return bi


def destino_de(ln):
    """Terminal de destination selon le sens (sl = 1 : tp vers ts)."""
    return ln.get("lt1") if ln.get("sl") == 1 else ln.get("lt0")


def mins_ate(t):
    if not t:
        return None
    try:
        dt = datetime.fromisoformat(str(t))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return max(0, round((dt - datetime.now(TZ)).total_seconds() / 60))


def lines_near(lines, lat, lon, r):
    """Renvoie {codigo_linha: (distance_min, ligne)} pour les lignes avec un bus dans le rayon r."""
    out = {}
    for ln in lines or []:
        best = None
        for v in ln.get("vs") or []:
            if v.get("py") is None or v.get("px") is None:
                continue
            d = hav(lat, lon, v["py"], v["px"])
            if d <= r and (best is None or d < best):
                best = d
        if best is not None:
            out[ln.get("cl")] = (best, ln)
    return out


def _stop_list(raw):
    out = []
    for s in raw or []:
        if s.get("py") is None or s.get("px") is None:
            continue
        out.append({"cp": s.get("cp"), "nome": s.get("np"), "endereco": s.get("ed"),
                    "lat": s["py"], "lon": s["px"]})
    return out


def _near(stops, lat, lon, r):
    res = []
    for i, s in enumerate(stops):
        d = hav(lat, lon, s["lat"], s["lon"])
        if d <= r:
            res.append((i, d))
    return res


def _cell(lat, lon):
    return (round(lat / 0.003), round(lon / 0.003))


def _resumo(trechos):
    tempo = sum(t["min"] + (t["espera"] if t["tipo"] == "onibus" else 0) for t in trechos)
    caminhada = sum(t["metros"] for t in trechos if t["tipo"] == "pe")
    n_bus = sum(1 for t in trechos if t["tipo"] == "onibus")
    return {"tempo": round(tempo), "caminhada": round(caminhada),
            "trocas": max(0, n_bus - 1), "trechos": trechos}


# ---------------------------------------------------------------------------
# Lignes, paradas et tracés
# ---------------------------------------------------------------------------

async def line_stops(cl):
    data = await sptrans("/Parada/BuscarParadasPorLinha", {"codigoLinha": cl}, 86400)
    return data if isinstance(data, list) else []


async def osrm_route(chunk):
    """Route entre des paradas consécutives. Renvoie [[lat, lon], ...] ou None."""
    coords = ";".join(f"{s['lon']},{s['lat']}" for s in chunk)
    try:
        async with _osrm_sem:
            r = await http().get(
                f"{OSRM}/route/v1/driving/{coords}",
                params={"overview": "full", "geometries": "geojson", "steps": "false"},
                timeout=25,
            )
        js = r.json()
        if r.status_code != 200 or js.get("code") != "Ok":
            return None
        route = js["routes"][0]
        geom = [[c[1], c[0]] for c in route["geometry"]["coordinates"]]
        dist = float(route.get("distance", 0))
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    reta = sum(hav(chunk[k]["lat"], chunk[k]["lon"], chunk[k + 1]["lat"], chunk[k + 1]["lon"])
               for k in range(len(chunk) - 1))
    # Repli en ligne droite si le routage semble accroché à une mauvaise rue.
    if dist > 3 * reta + 300:
        return None
    return geom


async def _compute_shape(cl):
    stops = _stop_list(await line_stops(cl))
    shape = {
        "segs": [],
        "pts": [],
        "idx": [None] * len(stops),
        "ids": {s["cp"]: i for i, s in enumerate(stops)},
        "stops": stops,
    }
    if len(stops) < 2:
        return shape
    pts = []
    start = 0
    while start < len(stops) - 1:
        end = min(start + 40, len(stops) - 1)
        chunk = stops[start:end + 1]
        g = (await osrm_route(chunk)) or [[s["lat"], s["lon"]] for s in chunk]
        shape["segs"].append(g)
        off = len(pts) - 1 if pts else 0
        pts.extend(g[1:] if pts else g)
        for k, s in enumerate(chunk):
            if shape["idx"][start + k] is None:
                shape["idx"][start + k] = off + nearest_idx(g, s["lat"], s["lon"])
        start = end
    shape["pts"] = pts
    return shape


async def _build_shape(cl):
    try:
        shape = await _compute_shape(cl)
        _shape_cache[cl] = (time.time(), shape)
        return shape
    finally:
        _shape_tasks.pop(cl, None)


async def line_shape(cl):
    """Tracé d'une ligne (cache 24 h, une seule construction à la fois par ligne)."""
    hit = _shape_cache.get(cl)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    task = _shape_tasks.get(cl)
    if task is None:
        task = asyncio.create_task(_build_shape(cl))
        _shape_tasks[cl] = task
    return await task


def shape_slice(shape, de, ate):
    """Portion du tracé entre deux paradas. Repli en ligne droite si impossible."""
    straight = [[de["lat"], de["lon"]], [ate["lat"], ate["lon"]]]
    i = shape.get("ids", {}).get(de["cp"])
    j = shape.get("ids", {}).get(ate["cp"])
    pts = shape.get("pts") or []
    if i is None or j is None or not pts or i >= j:
        return straight
    pi, pj = shape["idx"][i], shape["idx"][j]
    if pi is None or pj is None or pj <= pi:
        return straight
    return pts[pi:pj + 1]


async def stops_near(lat, lon, raio, limit=40):
    """Paradas proches. SPTrans n'a pas de recherche géographique : on utilise les lignes
    qui circulent près du point."""
    data = await sptrans("/Posicao", {}, 20) or {}
    near = lines_near(data.get("l") or [], lat, lon, raio + 500)
    ordem = sorted(near, key=lambda c: near[c][0])[:20]
    raws = await asyncio.gather(*[line_stops(c) for c in ordem])
    vistos, out = set(), []
    for raw in raws:
        for s in raw:
            cp = s.get("cp")
            if cp in vistos or s.get("py") is None or s.get("px") is None:
                continue
            d = hav(lat, lon, s["py"], s["px"])
            if d <= raio:
                vistos.add(cp)
                out.append({"cp": cp, "nome": s.get("np"), "endereco": s.get("ed"),
                            "lat": s["py"], "lon": s["px"], "dist": round(d)})
    out.sort(key=lambda x: x["dist"])
    return out[:limit]


async def previsao_linha(cp, cl):
    """Minutes avant le prochain bus de la ligne cl à la parada cp, ou None."""
    data = await sptrans("/Previsao/Parada", {"codigoParada": cp}, 15) or {}
    for ln in (data.get("p") or {}).get("l") or []:
        if ln.get("cl") == cl:
            mins = [m for m in (mins_ate(v.get("t")) for v in ln.get("vs") or []) if m is not None]
            if mins:
                return min(mins)
    return None


# ---------------------------------------------------------------------------
# Marche à pied et géocodage
# ---------------------------------------------------------------------------

async def walk_geom(lat1, lon1, lat2, lon2):
    key = (round(lat1, 4), round(lon1, 4), round(lat2, 4), round(lon2, 4))
    if key in _walk_cache:
        return _walk_cache[key]
    res = {"pts": [[lat1, lon1], [lat2, lon2]], "real": False}
    if ORS_KEY:
        try:
            r = await http().post(
                ORS_URL,
                json={"coordinates": [[lon1, lat1], [lon2, lat2]]},
                headers={"Authorization": ORS_KEY, "Content-Type": "application/json"},
                timeout=20,
            )
            if r.status_code == 200:
                coords = r.json()["features"][0]["geometry"]["coordinates"]
                res = {"pts": [[c[1], c[0]] for c in coords], "real": True}
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            pass
    if len(_walk_cache) > 3000:
        _walk_cache.clear()
    _walk_cache[key] = res
    return res


async def geocode(q):
    global _nominatim_last
    key = q.lower()
    if key in _geo_cache:
        return _geo_cache[key]
    async with _nominatim_lock:
        espera = 1.1 - (time.time() - _nominatim_last)
        if espera > 0:
            await asyncio.sleep(espera)
        _nominatim_last = time.time()
        try:
            r = await http().get(
                NOMINATIM,
                params={
                    "q": q,
                    "format": "json",
                    "limit": 5,
                    "countrycodes": "br",
                    "viewbox": "-46.95,-23.35,-46.35,-23.85",
                    "bounded": 1,
                },
                headers={"User-Agent": "BusSP/1.0 (application personnelle)", "Accept-Language": "pt-BR"},
                timeout=15,
            )
            r.raise_for_status()
            js = r.json()
        except (httpx.HTTPError, ValueError):
            return []
    res = []
    for it in js if isinstance(js, list) else []:
        try:
            res.append({"nome": it.get("display_name", q), "lat": float(it["lat"]), "lon": float(it["lon"])})
        except (KeyError, TypeError, ValueError):
            continue
    _geo_cache[key] = res
    return res


# ---------------------------------------------------------------------------
# Planificateur de trajets
# ---------------------------------------------------------------------------

def leg_pe(a, b, nome_a, nome_b):
    return {"tipo": "pe", "a": a, "b": b, "de": nome_a, "ate": nome_b,
            "metros": round(hav(a[0], a[1], b[0], b[1]))}


def leg_bus(cl, linha, destino, s_de, s_ate, i, j):
    return {"tipo": "onibus", "cl": cl, "linha": linha, "destino": destino,
            "de_s": s_de, "ate_s": s_ate, "i": i, "j": j,
            "metros": round(hav(s_de["lat"], s_de["lon"], s_ate["lat"], s_ate["lon"]) * 1.3)}


async def montar(cand):
    trechos = []
    for leg in cand["legs"]:
        if leg["tipo"] == "pe":
            g = await walk_geom(leg["a"][0], leg["a"][1], leg["b"][0], leg["b"][1])
            trechos.append({
                "tipo": "pe", "pts": g["pts"], "real": g["real"], "metros": leg["metros"],
                "min": max(1, round(leg["metros"] / WALK_M_MIN)),
                "de": leg["de"], "ate": leg["ate"],
            })
        else:
            shape = await line_shape(leg["cl"])
            pts = shape_slice(shape, leg["de_s"], leg["ate_s"])
            prev = await previsao_linha(leg["de_s"]["cp"], leg["cl"])
            trechos.append({
                "tipo": "onibus", "pts": pts, "linha": leg["linha"], "destino": leg["destino"],
                "espera": prev if prev is not None else WAIT_MIN,
                "real_espera": prev is not None,
                "min": max(1, round(leg["metros"] / BUS_M_MIN)),
                "paradas": leg["j"] - leg["i"],
                "de": leg["de_s"]["nome"], "ate": leg["ate_s"]["nome"],
                "metros": leg["metros"],
            })
    return _resumo(trechos)


async def planejar(olat, olon, dlat, dlon):
    data = await sptrans("/Posicao", {}, 20) or {}
    lines = data.get("l") or []
    on = lines_near(lines, olat, olon, PLAN_RADIUS)
    dn = lines_near(lines, dlat, dlon, PLAN_RADIUS)
    cands_lines = list(set(on) | set(dn))
    if not cands_lines:
        return {"motivo": "Nenhum ônibus circula perto da origem ou do destino agora. Tente mais tarde ou escolha outro ponto."}
    cands_lines = sorted(
        cands_lines,
        key=lambda c: min(on.get(c, (1e9,))[0], dn.get(c, (1e9,))[0]),
    )[:25]

    raws = await asyncio.gather(*[line_stops(c) for c in cands_lines])
    stops = {}
    for c, raw in zip(cands_lines, raws):
        st = _stop_list(raw)
        if len(st) >= 2:
            stops[c] = st

    meta = {}
    for c in stops:
        ln = (on.get(c) or dn.get(c))[1]
        meta[c] = {"linha": ln.get("c"), "destino": destino_de(ln)}

    cands = []

    # 1. Trajets directs : une seule ligne
    for c, st in stops.items():
        no = _near(st, olat, olon, STOP_NEAR_M)
        nd = _near(st, dlat, dlon, STOP_NEAR_M)
        best = None
        for i, dwo in no:
            for j, dwd in nd:
                if j <= i:
                    continue
                bus = hav(st[i]["lat"], st[i]["lon"], st[j]["lat"], st[j]["lon"]) * 1.3
                cost = (dwo + dwd) / WALK_M_MIN + bus / BUS_M_MIN + WAIT_MIN
                if best is None or cost < best[0]:
                    best = (cost, i, j)
        if best:
            cost, i, j = best
            legs = [
                leg_pe((olat, olon), (st[i]["lat"], st[i]["lon"]), "Origem", st[i]["nome"]),
                leg_bus(c, meta[c]["linha"], meta[c]["destino"], st[i], st[j], i, j),
                leg_pe((st[j]["lat"], st[j]["lon"]), (dlat, dlon), st[j]["nome"], "Destino"),
            ]
            cands.append({"cost": cost, "legs": legs})

    # 2. Trajets avec une baldeação : deux lignes
    grid = {}
    dest_idx = {}
    for c, st in stops.items():
        nd = _near(st, dlat, dlon, STOP_NEAR_M)
        if not nd:
            continue
        dest_idx[c] = nd
        for m, s in enumerate(st):
            grid.setdefault(_cell(s["lat"], s["lon"]), []).append((c, m))

    best_pair = {}
    for a, st in stops.items():
        no = _near(st, olat, olon, STOP_NEAR_M)
        for i, dwo in no:
            for k in range(i + 1, min(len(st), i + 30)):
                sk = st[k]
                ax, ay = _cell(sk["lat"], sk["lon"])
                for gx in (-1, 0, 1):
                    for gy in (-1, 0, 1):
                        for b, m in grid.get((ax + gx, ay + gy), ()):
                            if b == a:
                                continue
                            sb = stops[b][m]
                            dtr = hav(sk["lat"], sk["lon"], sb["lat"], sb["lon"])
                            if dtr > TRANSFER_M:
                                continue
                            melhor_j = None
                            for j, dwd in dest_idx[b]:
                                if j > m and (melhor_j is None or dwd < melhor_j[1]):
                                    melhor_j = (j, dwd)
                            if melhor_j is None:
                                continue
                            j, dwd = melhor_j
                            bus_a = hav(st[i]["lat"], st[i]["lon"], sk["lat"], sk["lon"]) * 1.3
                            bus_b = hav(sb["lat"], sb["lon"], stops[b][j]["lat"], stops[b][j]["lon"]) * 1.3
                            cost = ((dwo + dtr + dwd) / WALK_M_MIN
                                    + (bus_a + bus_b) / BUS_M_MIN
                                    + 2 * WAIT_MIN + 3)
                            key = (a, b)
                            if key not in best_pair or cost < best_pair[key][0]:
                                best_pair[key] = (cost, i, k, m, j)

    for (a, b), (cost, i, k, m, j) in best_pair.items():
        sa, sbl = stops[a], stops[b]
        legs = [
            leg_pe((olat, olon), (sa[i]["lat"], sa[i]["lon"]), "Origem", sa[i]["nome"]),
            leg_bus(a, meta[a]["linha"], meta[a]["destino"], sa[i], sa[k], i, k),
            leg_pe((sa[k]["lat"], sa[k]["lon"]), (sbl[m]["lat"], sbl[m]["lon"]), sa[k]["nome"], sbl[m]["nome"]),
            leg_bus(b, meta[b]["linha"], meta[b]["destino"], sbl[m], sbl[j], m, j),
            leg_pe((sbl[j]["lat"], sbl[j]["lon"]), (dlat, dlon), sbl[j]["nome"], "Destino"),
        ]
        cands.append({"cost": cost, "legs": legs})

    if not cands:
        return {"motivo": "Nenhuma combinação de ônibus encontrada entre estes pontos com os ônibus em circulação agora."}

    cands.sort(key=lambda c: c["cost"])
    opts = await asyncio.gather(*[montar(c) for c in cands[:6]])
    opts = sorted(opts, key=lambda o: o["tempo"])
    return {"demo": False, "agora": datetime.now(TZ).strftime("%H:%M"), "opcoes": opts}


def demo_buses(lat, lon, raio):
    out = []
    base = int(time.time() // 30)
    for i in range(12):
        ang = i * 0.52 + base * 0.05
        d = raio * (0.25 + 0.05 * (i % 8))
        dlat = d * math.cos(ang) / 111000
        dlon = d * math.sin(ang) / (111000 * math.cos(math.radians(lat)))
        out.append({"cl": 9000 + i, "linha": f"DEMO-{i:02d}", "destino": "Modo demonstração",
                    "lat": lat + dlat, "lon": lon + dlon, "acess": False, "dist": round(d)})
    return out


def demo_plan(olat, olon, dlat, dlon):
    def pe(a, b, nome_a, nome_b):
        mt = hav(a[0], a[1], b[0], b[1])
        return {"tipo": "pe", "pts": [list(a), list(b)], "real": False, "metros": round(mt),
                "min": max(1, round(mt / WALK_M_MIN)), "de": nome_a, "ate": nome_b}

    def bus(a, b, linha, espera, nome_a, nome_b):
        mt = hav(a[0], a[1], b[0], b[1]) * 1.3
        return {"tipo": "onibus", "pts": [list(a), list(b)], "linha": linha,
                "destino": "Modo demonstração", "espera": espera, "real_espera": False,
                "min": max(1, round(mt / BUS_M_MIN)), "paradas": 0,
                "de": nome_a, "ate": nome_b, "metros": round(mt)}

    o = (olat, olon)
    d = (dlat, dlon)
    p1 = (olat + (dlat - olat) * 0.25, olon + (dlon - olon) * 0.25)
    p2 = (olat + (dlat - olat) * 0.8, olon + (dlon - olon) * 0.8)
    t1 = [pe(o, p1, "Origem", "Parada demo A"),
          bus(p1, p2, "DEMO-01", 4, "Parada demo A", "Parada demo B"),
          pe(p2, d, "Parada demo B", "Destino")]
    t2 = [pe(o, p1, "Origem", "Parada demo C"),
          bus(p1, d, "DEMO-02", 9, "Parada demo C", "Destino"),
          pe(d, d, "Destino", "Destino")]
    opts = sorted([_resumo(t1), _resumo(t2)], key=lambda x: x["tempo"])
    return {"demo": True, "agora": datetime.now(TZ).strftime("%H:%M"), "opcoes": opts}


# ---------------------------------------------------------------------------
# Routes API
# ---------------------------------------------------------------------------

@app.get("/api/status")
async def status():
    return {"demo": DEMO, "center": SP_CENTER, "ors": bool(ORS_KEY), "osrm": OSRM}


@app.get("/api/debug")
async def debug():
    data = None if DEMO else await sptrans("/Posicao", {}, 5)
    return {
        "demo": DEMO,
        "apilib_token": bool(APILIB_TOKEN),
        "legacy_token": bool(SPTRANS_TOKEN),
        "legacy_logado": _legacy_logged,
        "ors": bool(ORS_KEY),
        "osrm": OSRM,
        "linhas_posicao": len((data or {}).get("l") or []),
        "cache_entradas": len(_cache),
    }


@app.get("/api/nearby")
async def nearby(lat: float, lon: float, raio: int = Query(1000, ge=100, le=5000)):
    if DEMO:
        return {"demo": True, "hr": "", "onibus": demo_buses(lat, lon, raio)}
    data = await sptrans("/Posicao", {}, 20) or {}
    out = []
    for ln in data.get("l") or []:
        for v in ln.get("vs") or []:
            if v.get("px") is None or v.get("py") is None:
                continue
            d = hav(lat, lon, v["py"], v["px"])
            if d <= raio:
                out.append({"cl": ln.get("cl"), "linha": ln.get("c"), "destino": destino_de(ln),
                            "lat": v["py"], "lon": v["px"], "acess": bool(v.get("a")),
                            "dist": round(d)})
    out.sort(key=lambda x: x["dist"])
    return {"demo": False, "hr": data.get("hr", ""), "onibus": out[:400]}


@app.get("/api/paradas/perto")
async def paradas_perto(lat: float, lon: float, raio: int = Query(400, ge=50, le=1500)):
    if DEMO:
        return []
    return await stops_near(lat, lon, raio)


@app.get("/api/linhas")
async def linhas(q: str = Query("", max_length=60)):
    q = q.strip()
    if len(q) < 2 or DEMO:
        return []
    data = await sptrans("/Linha/Buscar", {"termosBusca": q}, 3600)
    out = []
    for x in (data if isinstance(data, list) else []):
        out.append({"cl": x.get("cl"), "letreiro": f"{x.get('lt', '')}-{x.get('tl', '')}",
                    "tp": x.get("tp"), "ts": x.get("ts"), "sl": x.get("sl")})
    return out[:40]


@app.get("/api/paradas")
async def paradas(q: str = Query("", max_length=80)):
    q = q.strip()
    if len(q) < 2 or DEMO:
        return []
    data = await sptrans("/Parada/Buscar", {"termosBusca": q}, 3600)
    out = []
    for s in (data if isinstance(data, list) else []):
        if s.get("py") is None or s.get("px") is None:
            continue
        out.append({"cp": s.get("cp"), "nome": s.get("np"), "endereco": s.get("ed"),
                    "lat": s["py"], "lon": s["px"]})
    return out[:40]


@app.get("/api/linha/{cl}/onibus")
async def onibus_linha(cl: int):
    if DEMO:
        return {"demo": True, "onibus": []}
    data = await sptrans("/Posicao/Linha", {"codigoLinha": cl}, 15)
    if isinstance(data, dict):
        vs = data.get("vs") or []
    elif isinstance(data, list):
        vs = data
    else:
        vs = []
    out = [{"lat": v["py"], "lon": v["px"], "p": v.get("p"), "acess": bool(v.get("a"))}
           for v in vs if v.get("py") is not None and v.get("px") is not None]
    return {"demo": False, "onibus": out}


@app.get("/api/linha/{cl}/detalhe")
async def detalhe_linha(cl: int, label: str = Query("", max_length=40)):
    shape = await line_shape(cl)
    return {"cl": cl, "letreiro": label, "paradas": shape["stops"]}


@app.get("/api/linha/{cl}/trajeto")
async def trajeto(cl: int, label: str = Query("", max_length=40)):
    shape = await line_shape(cl)
    return {"segs": shape["segs"], "label": label}


@app.get("/api/parada/{cp}/previsao")
async def previsao_parada(cp: int):
    if DEMO:
        return {"demo": True, "hr": "", "agora": datetime.now(TZ).strftime("%H:%M"),
                "linhas": [{"cl": 9000, "linha": "DEMO-00", "destino": "Modo demonstração",
                            "previsoes": [{"min": 4, "a": False}, {"min": 12, "a": True}]}]}
    data = await sptrans("/Previsao/Parada", {"codigoParada": cp}, 15) or {}
    linhas_out = []
    for ln in (data.get("p") or {}).get("l") or []:
        prev = []
        for v in ln.get("vs") or []:
            m = mins_ate(v.get("t"))
            if m is not None:
                prev.append({"min": m, "a": bool(v.get("a"))})
        prev.sort(key=lambda x: x["min"])
        linhas_out.append({"cl": ln.get("cl"), "linha": ln.get("c"),
                           "destino": destino_de(ln), "previsoes": prev[:3]})
    return {"demo": False, "hr": data.get("hr", ""),
            "agora": datetime.now(TZ).strftime("%H:%M"), "linhas": linhas_out}


@app.get("/api/geocode")
async def geocode_ep(q: str = Query("", max_length=120)):
    q = q.strip()
    if len(q) < 3:
        return []
    return await geocode(q)


@app.get("/api/pe")
async def pe_ep(lat1: float, lon1: float, lat2: float, lon2: float):
    return await walk_geom(lat1, lon1, lat2, lon2)


@app.get("/api/planejar")
async def planejar_ep(olat: float, olon: float, dlat: float, dlon: float):
    if DEMO:
        return demo_plan(olat, olon, dlat, dlon)
    return await planejar(olat, olon, dlat, dlon)


# ---------------------------------------------------------------------------
# PWA : manifest, icône, service worker, page
# ---------------------------------------------------------------------------

MANIFEST = {
    "name": "BusSP",
    "short_name": "BusSP",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0e1116",
    "theme_color": "#0e1116",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" rx="20" fill="#0e1116"/><rect x="22" y="20" width="52" height="46" rx="10" fill="#ffd60a"/><rect x="28" y="28" width="40" height="16" rx="4" fill="#0e1116"/><circle cx="34" cy="74" r="7" fill="#ffd60a"/><circle cx="62" cy="74" r="7" fill="#ffd60a"/></svg>"""

SW_JS = r"""
const CACHE = 'bussp-v5';
self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE)
      .then(c => c.addAll(['/', '/icon.svg', '/manifest.json']))
      .catch(() => {})
      .then(() => self.skipWaiting())
  );
});
self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== self.location.origin || u.pathname.startsWith('/api/')) return;
  e.respondWith(
    fetch(e.request)
      .then(r => { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); return r; })
      .catch(() => caches.match(e.request))
  );
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(
    self.clients.matchAll({ type: 'window' })
      .then(cs => cs.length ? cs[0].focus() : self.clients.openWindow('/'))
  );
});
"""

HTML = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="theme-color" content="#0e1116">
<meta name="mobile-web-app-capable" content="yes">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<title>BusSP</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;600;700&family=Barlow+Condensed:wght@600;700&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#0e1116;color:#e9edf3;font-family:Barlow,system-ui,sans-serif;overflow:hidden}
#map{position:absolute;inset:0}
.leaflet-container{background:#0e1116;font-family:Barlow,sans-serif}
.leaflet-tile-pane{filter:invert(1) hue-rotate(180deg) brightness(.95) contrast(.9)}
.leaflet-control-attribution{font-size:10px!important;background:rgba(0,0,0,.55)!important;color:#ccc!important}
#top{position:absolute;top:12px;left:12px;right:12px;z-index:1000;display:flex;gap:8px}
#searchbar{flex:1;position:relative}
#q{width:100%;height:44px;border-radius:12px;border:1px solid #2a3140;background:rgba(18,22,30,.94);color:#e9edf3;padding:0 40px 0 14px;font:600 16px Barlow,sans-serif;outline:none}
#q:focus{border-color:#ffd60a}
#clear{position:absolute;right:6px;top:6px;width:32px;height:32px;border:0;border-radius:8px;background:transparent;color:#9aa4b2;font-size:20px;cursor:pointer}
.btn{width:44px;height:44px;border-radius:12px;border:1px solid #2a3140;background:rgba(18,22,30,.94);color:#ffd60a;font-size:20px;cursor:pointer;flex:none}
#results{position:absolute;top:64px;left:12px;right:12px;z-index:1001;background:rgba(18,22,30,.97);border:1px solid #2a3140;border-radius:12px;max-height:45vh;overflow:auto;display:none}
#banner{position:absolute;top:66px;left:12px;right:12px;z-index:999;background:#3a2f0b;color:#ffd60a;padding:8px 12px;border-radius:10px;font-size:14px;display:none}
#side{position:absolute;right:12px;top:45%;transform:translateY(-50%);z-index:999;display:flex;flex-direction:column;gap:8px}
#sheet{position:absolute;left:0;right:0;bottom:0;z-index:1002;background:#12161e;border-radius:18px 18px 0 0;max-height:52vh;display:flex;flex-direction:column;transform:translateY(105%);transition:transform .25s;box-shadow:0 -6px 24px #0008}
#sheet.open{transform:none}
#sheetHead{display:flex;align-items:center;justify-content:space-between;padding:14px 16px 8px;gap:10px}
#sheetTitle{font:700 20px 'Barlow Condensed',sans-serif;letter-spacing:.3px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#sheetClose{width:34px;height:34px;border:0;border-radius:10px;background:#1c2330;color:#e9edf3;font-size:20px;cursor:pointer;flex:none}
#sheetBody{overflow:auto;padding:0 14px 22px}
.row{display:flex;gap:10px;align-items:center;padding:10px;border-radius:12px;background:#171c26;margin:6px 0;cursor:pointer;flex-wrap:wrap}
.row b{color:#ffd60a;min-width:44px}
.row span{flex:1;color:#c9d1dc;font-size:15px}
.row small{color:#8b95a5}
.row.col{flex-direction:column;align-items:stretch}
.rl{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.etas{display:flex;gap:6px;flex-wrap:wrap;margin:4px 0}
.eta{background:#222a38;border-radius:8px;padding:3px 8px;font-weight:600}
.eta.hot{background:#ffd60a;color:#111}
.pill{background:#1c2330;border:1px solid #2a3140;color:#e9edf3;border-radius:999px;padding:8px 14px;font:600 15px Barlow,sans-serif;cursor:pointer}
.pill.sm{padding:5px 10px;font-size:13px}
.pill.on{background:#ffd60a;color:#111}
.pill.big{width:100%;margin:10px 0;background:#ffd60a;color:#111;border:0}
.actions{display:flex;gap:8px;margin:6px 0;flex-wrap:wrap}
.sec{font:700 15px 'Barlow Condensed',sans-serif;color:#8b95a5;text-transform:uppercase;margin:14px 0 4px;letter-spacing:.5px}
.hint{color:#9aa4b2;font-size:14px;margin:4px 0 8px}
.empty{color:#8b95a5;padding:12px 4px}
.res{padding:10px 12px;border-bottom:1px solid #222a38;cursor:pointer;display:flex;gap:8px;flex-wrap:wrap}
.res b{color:#ffd60a}
.res span{color:#c9d1dc;font-size:14px}
.plan .pin{display:flex;gap:6px;align-items:center;margin:6px 0}
.plan input{flex:1;min-width:0;height:40px;border-radius:10px;border:1px solid #2a3140;background:#0b0e13;color:#e9edf3;padding:0 10px;font:16px Barlow,sans-serif}
.dot{width:12px;height:12px;border-radius:50%;flex:none}
.dot.o{background:#2ec4ff}
.dot.d{background:#ff4d6d}
.gres{background:#171c26;border-radius:10px;overflow:hidden;margin-bottom:6px}
.gres:empty{display:none}
.step{padding:10px 12px;border-radius:12px;margin:6px 0;background:#171c26;line-height:1.4}
.step.walk{border-left:4px solid #9aa4b2}
.step.bus{border-left:4px solid #ffd60a}
.bus-pill{background:#ffd60a;color:#111;font:700 12px Barlow,sans-serif;padding:2px 6px;border-radius:8px;white-space:nowrap;box-shadow:0 1px 4px #000a;transform:translate(-50%,-50%)}
.zlow .bus-pill{font-size:0;width:9px;height:9px;padding:0;border-radius:50%}
#toast{position:absolute;left:50%;top:70px;transform:translateX(-50%);z-index:1100;background:#1c2330;border:1px solid #ffd60a;color:#e9edf3;padding:10px 14px;border-radius:12px;max-width:90vw;opacity:0;pointer-events:none;transition:opacity .2s;font-size:15px}
#toast.show{opacity:1}
</style>
</head>
<body>
<div id="map"></div>

<div id="top">
  <div id="searchbar">
    <input id="q" placeholder="Linha ou parada (ex: 8000, Paulista)" autocomplete="off">
    <button id="clear" title="Limpar">×</button>
  </div>
  <button id="planBtn" class="btn" title="Planejar trajeto">⇄</button>
  <button id="favBtn" class="btn" title="Favoritos e alertas">★</button>
</div>
<div id="results"></div>
<div id="banner"></div>

<div id="side">
  <button id="zin" class="btn" title="Aproximar">+</button>
  <button id="zout" class="btn" title="Afastar">−</button>
  <button id="locBtn" class="btn" title="Minha posição">◎</button>
</div>

<div id="sheet">
  <div id="sheetHead">
    <div id="sheetTitle"></div>
    <button id="sheetClose" title="Fechar">×</button>
  </div>
  <div id="sheetBody"></div>
</div>
<div id="toast"></div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<script>
const SP = [-23.5505, -46.6333];
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const load = (k, d) => { try { const v = JSON.parse(localStorage.getItem(k)); return v == null ? d : v; } catch (e) { return d; } };
const save = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} };

const S = {
  thr: 5, nearby: [], booted: false, mode: 'near',
  fav: load('bussp:fav', []), alerts: load('bussp:alerts', []),
  plan: { o: null, d: null }, planHtml: '', pick: null, lastOpts: [], stopArgs: []
};

const map = L.map('map', { zoomControl: false, minZoom: 11, maxZoom: 20 }).setView(SP, 16);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> colaboradores',
  maxZoom: 20,
  maxNativeZoom: 19
}).addTo(map);

const busLayer = L.layerGroup().addTo(map);
const stopLayer = L.layerGroup().addTo(map);
const routeLayer = L.layerGroup().addTo(map);
const pinLayer = L.layerGroup().addTo(map);
const meLayer = L.layerGroup().addTo(map);

function zoomClass() { document.body.classList.toggle('zlow', map.getZoom() < 15); }
map.on('zoomend', zoomClass);
zoomClass();
$('zin').onclick = () => map.zoomIn();
$('zout').onclick = () => map.zoomOut();

async function api(url) {
  try {
    const r = await fetch(url);
    if (!r.ok) return null;
    return await r.json();
  } catch (e) { return null; }
}

function setBanner(t) { const b = $('banner'); b.textContent = t || ''; b.style.display = t ? 'block' : 'none'; }

let toastT;
function toast(t) {
  const el = $('toast');
  el.textContent = t;
  el.classList.add('show');
  clearTimeout(toastT);
  toastT = setTimeout(() => el.classList.remove('show'), 3500);
}

function beep() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    const ac = new AC();
    [0, .35].forEach(d => {
      const o = ac.createOscillator(), g = ac.createGain();
      o.frequency.value = 880;
      g.gain.value = .2;
      o.connect(g); g.connect(ac.destination);
      o.start(ac.currentTime + d);
      o.stop(ac.currentTime + d + .2);
    });
  } catch (e) {}
}

function openSheet(title, html) {
  $('sheetTitle').textContent = title;
  $('sheetBody').innerHTML = html;
  $('sheet').classList.add('open');
}
function closeSheet() {
  $('sheet').classList.remove('open');
  routeLayer.clearLayers();
}
$('sheetClose').onclick = closeSheet;

// ----- Ônibus et paradas sur la carte -----

function busIcon(t) {
  return L.divIcon({ className: '', html: `<div class="bus-pill">${esc(t)}</div>`, iconSize: null });
}

async function refreshBuses() {
  const c = map.getCenter();
  const bd = map.getBounds();
  const r = Math.min(5000, Math.max(300, Math.round(map.distance(c, bd.getNorthEast()))));
  const d = await api(`/api/nearby?lat=${c.lat}&lon=${c.lng}&raio=${r}`);
  if (!d) { setBanner('Sem resposta do servidor. Nova tentativa automática…'); return; }
  setBanner(d.demo ? 'Modo demonstração : configure APILIB_TOKEN ou SPTRANS_TOKEN no Render.' : '');
  busLayer.clearLayers();
  S.nearby = d.onibus || [];
  for (const b of S.nearby) {
    L.marker([b.lat, b.lon], { icon: busIcon(String(b.linha || '?').split(' ')[0]) })
      .on('click', () => openLine(b.cl, b.linha))
      .addTo(busLayer);
  }
  if (!S.booted) { S.booted = true; renderNear(); }
  else if (S.mode === 'near' && $('sheet').classList.contains('open')) renderNear();
  checkAlerts();
}

async function refreshStops() {
  stopLayer.clearLayers();
  if (map.getZoom() < 16) return;
  const c = map.getCenter();
  const d = await api(`/api/paradas/perto?lat=${c.lat}&lon=${c.lng}&raio=500`);
  if (!d) return;
  for (const s of d) {
    L.circleMarker([s.lat, s.lon], { radius: 5, color: '#ffd60a', weight: 2, fillColor: '#0e1116', fillOpacity: 1 })
      .bindTooltip(esc(s.nome || 'Parada'))
      .on('click', () => openStop(s.cp, s.nome, s.lat, s.lon))
      .addTo(stopLayer);
  }
}

let mvT;
map.on('moveend', () => {
  clearTimeout(mvT);
  mvT = setTimeout(() => { refreshBuses(); refreshStops(); }, 600);
});
setInterval(refreshBuses, 15000);

// ----- Listes -----

function renderNear() {
  S.mode = 'near';
  const seen = new Map();
  for (const b of S.nearby) if (!seen.has(b.cl)) seen.set(b.cl, b);
  const list = [...seen.values()].slice(0, 60);
  let h = `<div class="hint">${list.length} linhas com ônibus perto do centro do mapa. Toque numa linha para ver o trajeto e as paradas.</div>`;
  h += list.map(b => `
    <div class="row" data-act="line" data-cl="${esc(b.cl)}" data-label="${esc(b.linha)}">
      <b>${esc(String(b.linha || '').split(' ')[0])}</b>
      <span>${esc(b.destino || '')}</span>
      <small>${b.dist} m</small>
    </div>`).join('') || '<div class="empty">Nenhum ônibus na área. Dê zoom ou mova o mapa.</div>';
  h += '<div class="hint" style="margin-top:14px">Dados : SPTrans Olho Vivo · Rotas : OSRM</div>';
  openSheet('Ônibus próximos', h);
}

async function openLine(cl, label) {
  const [det, tr, bus] = await Promise.all([
    api(`/api/linha/${cl}/detalhe?label=${encodeURIComponent(label || '')}`),
    api(`/api/linha/${cl}/trajeto?label=${encodeURIComponent(label || '')}`),
    api(`/api/linha/${cl}/onibus`)
  ]);
  routeLayer.clearLayers();
  const segs = (tr && tr.segs) || [];
  for (const s of segs) {
    if (s.length > 1) L.polyline(s, { color: '#ffd60a', weight: 5, opacity: .85 }).addTo(routeLayer);
  }
  const all = segs.flat();
  if (all.length) map.fitBounds(all, { maxZoom: 16, paddingTopLeft: [20, 80], paddingBottomRight: [20, 280] });

  const paradas = (det && det.paradas) || [];
  const onibus = (bus && bus.onibus) || [];
  const isFav = S.fav.some(f => f.t === 'line' && f.cl === cl);
  let h = `<div class="actions"><button class="pill" data-act="fav-line" data-cl="${esc(cl)}" data-label="${esc(label)}">${isFav ? '★ Favorita' : '☆ Favoritar'}</button></div>`;
  h += `<div class="sec">Ônibus em circulação (${onibus.length})</div>`;
  h += onibus.slice(0, 30).map((o, i) => `
    <div class="row"><b>#${i + 1}</b><span>${esc(o.p || '')}</span><small>${o.acess ? '♿ acessível' : ''}</small></div>`).join('')
    || '<div class="empty">Nenhum ônibus transmitindo agora.</div>';
  h += `<div class="sec">Paradas (${paradas.length})</div>`;
  h += paradas.map((p, i) => `
    <div class="row" data-act="stop" data-cp="${esc(p.cp)}" data-nome="${esc(p.nome)}" data-lat="${esc(p.lat)}" data-lon="${esc(p.lon)}">
      <b>${i + 1}</b><span>${esc(p.nome || 'Parada')}</span><small>${esc(p.endereco || '')}</small>
    </div>`).join('') || '<div class="empty">Sem paradas disponíveis.</div>';
  openSheet(label || 'Linha', h);
}

async function openStop(cp, nome, lat, lon, center = true) {
  S.stopArgs = [cp, nome, lat, lon];
  if (center && lat && lon) map.setView([lat, lon], Math.max(map.getZoom(), 18));
  const d = await api(`/api/parada/${cp}/previsao`);
  const isFav = S.fav.some(f => f.t === 'stop' && f.cp === cp);
  let h = `<div class="actions"><button class="pill" data-act="fav-stop" data-cp="${esc(cp)}" data-nome="${esc(nome)}" data-lat="${esc(lat)}" data-lon="${esc(lon)}">${isFav ? '★ Favorita' : '☆ Favoritar'}</button></div>`;
  const linhas = (d && d.linhas) || [];
  if (!d) h += '<div class="empty">Sem previsão agora. Tente de novo.</div>';
  else if (!linhas.length) h += '<div class="empty">Nenhuma linha prevista nesta parada agora.</div>';
  for (const l of linhas) {
    const pr = l.previsoes.map(p => `<span class="eta ${p.min <= 2 ? 'hot' : ''}">${p.min <= 0 ? 'agora' : p.min + ' min'}${p.a ? ' ♿' : ''}</span>`).join('') || '<span class="eta">—</span>';
    h += `
      <div class="row col">
        <div class="rl"><b>${esc(l.linha)}</b><span>${esc(l.destino || '')}</span></div>
        <div class="etas">${pr}</div>
        <div><button class="pill sm" data-act="alert" data-cl="${esc(l.cl)}" data-linha="${esc(l.linha)}" data-destino="${esc(l.destino || '')}" data-cp="${esc(cp)}" data-nome="${esc(nome)}">🔔 Alertar quando faltar ${S.thr} min</button></div>
      </div>`;
  }
  h += `<div class="actions" style="margin-top:12px"><span class="hint">Avisar com antecedência :</span>${[2, 5, 10].map(t => `<button class="pill sm ${S.thr === t ? 'on' : ''}" data-act="thr" data-t="${t}">${t} min</button>`).join('')}</div>`;
  openSheet(nome || 'Parada', h);
}

function openFav() {
  S.mode = 'fav';
  let h = '<div class="sec">Favoritos</div>';
  h += S.fav.map(f => f.t === 'line'
    ? `<div class="row" data-act="line" data-cl="${esc(f.cl)}" data-label="${esc(f.letreiro)}"><b>${esc(String(f.letreiro || '').split(' ')[0])}</b><span>Linha</span></div>`
    : `<div class="row" data-act="stop" data-cp="${esc(f.cp)}" data-nome="${esc(f.nome)}" data-lat="${esc(f.lat)}" data-lon="${esc(f.lon)}"><b>★</b><span>${esc(f.nome)}</span></div>`
  ).join('') || '<div class="empty">Nenhum favorito.</div>';
  h += '<div class="sec">Alertas ativos</div>';
  h += S.alerts.map(a => `
    <div class="row"><b>${esc(a.linha)}</b><span>${esc(a.nome || '')} · ≤ ${esc(a.thr)} min</span>
      <button class="pill sm" data-act="del-alert" data-id="${esc(a.id)}">Remover</button></div>`).join('')
    || '<div class="empty">Nenhum alerta. Abra uma parada e toque em 🔔.</div>';
  openSheet('Favoritos e alertas', h);
}

function toggleFavLine(cl, label) {
  const i = S.fav.findIndex(f => f.t === 'line' && f.cl === cl);
  if (i >= 0) S.fav.splice(i, 1);
  else {
    if (S.fav.length >= 20) return toast('Limite de 20 favoritos');
    S.fav.push({ t: 'line', cl, letreiro: label });
  }
  save('bussp:fav', S.fav);
  openLine(cl, label);
}

function toggleFavStop(cp, nome, lat, lon) {
  const i = S.fav.findIndex(f => f.t === 'stop' && f.cp === cp);
  if (i >= 0) S.fav.splice(i, 1);
  else {
    if (S.fav.length >= 20) return toast('Limite de 20 favoritos');
    S.fav.push({ t: 'stop', cp, nome, lat, lon });
  }
  save('bussp:fav', S.fav);
  openStop(cp, nome, lat, lon, false);
}

// ----- Alertes -----

function addAlert(cl, linha, destino, cp, nome) {
  const id = `${cp}:${cl}:${linha}`;
  if (S.alerts.some(a => a.id === id)) return toast('Este alerta já existe');
  if (S.alerts.length >= 20) return toast('Limite de 20 alertas');
  S.alerts.push({ id, cl, linha, destino, cp, nome, thr: S.thr, last: 0, created: Date.now() });
  save('bussp:alerts', S.alerts);
  if ('Notification' in window && Notification.permission === 'default') Notification.requestPermission();
  toast(`Alerta criado : ${linha} em ${S.thr} min`);
  checkAlerts();
}

let checking = false;
async function checkAlerts() {
  if (checking || !S.alerts.length) return;
  checking = true;
  try {
    const now = Date.now();
    const before = S.alerts.length;
    S.alerts = S.alerts.filter(a => now - a.created < 6 * 3600e3);
    if (S.alerts.length !== before) save('bussp:alerts', S.alerts);
    for (const a of S.alerts) {
      const d = await api(`/api/parada/${a.cp}/previsao`);
      if (!d) continue;
      const ln = (d.linhas || []).find(x => x.cl === a.cl);
      if (!ln || !ln.previsoes.length) continue;
      const m = ln.previsoes[0].min;
      if (m <= a.thr && now - a.last > 10 * 60e3) {
        a.last = now;
        save('bussp:alerts', S.alerts);
        notify(`${a.linha} chega em ${m} min`, `Parada : ${a.nome || ''}`);
      }
    }
  } finally {
    checking = false;
  }
}

async function notify(title, body) {
  beep();
  if (navigator.vibrate) navigator.vibrate([300, 150, 300]);
  toast(title + ' · ' + body);
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  try {
    const reg = await navigator.serviceWorker.ready;
    await reg.showNotification(title, { body, icon: '/icon.svg', tag: 'bussp-' + title, renotify: true });
  } catch (e) {
    try { new Notification(title, { body }); } catch (_) {}
  }
}

// ----- Recherche -----

let qT;
$('q').addEventListener('input', () => { clearTimeout(qT); qT = setTimeout(doSearch, 350); });
$('q').addEventListener('keydown', e => { if (e.key === 'Enter') doSearch(); });
$('clear').onclick = () => { $('q').value = ''; $('results').style.display = 'none'; };

async function doSearch() {
  const q = $('q').value.trim();
  if (q.length < 2) { $('results').style.display = 'none'; return; }
  const [ls, ps] = await Promise.all([
    api(`/api/linhas?q=${encodeURIComponent(q)}`),
    api(`/api/paradas?q=${encodeURIComponent(q)}`)
  ]);
  let h = '';
  (ls || []).slice(0, 12).forEach(l => {
    h += `<div class="res" data-act="line" data-cl="${esc(l.cl)}" data-label="${esc(l.letreiro)}"><b>${esc(l.letreiro)}</b><span>Linha</span></div>`;
  });
  (ps || []).slice(0, 12).forEach(p => {
    h += `<div class="res" data-act="stop" data-cp="${esc(p.cp)}" data-nome="${esc(p.nome)}" data-lat="${esc(p.lat)}" data-lon="${esc(p.lon)}"><b>${esc(p.nome || 'Parada')}</b><span>${esc(p.endereco || '')}</span></div>`;
  });
  $('results').innerHTML = h || '<div class="res"><span>Nada encontrado</span></div>';
  $('results').style.display = 'block';
}

$('results').addEventListener('click', e => {
  const el = e.target.closest('[data-act]');
  if (!el) return;
  const d = el.dataset;
  $('results').style.display = 'none';
  if (d.act === 'line') openLine(+d.cl, d.label);
  else if (d.act === 'stop') openStop(+d.cp, d.nome, +d.lat, +d.lon);
});

// ----- Planificateur -----

function drawPins() {
  pinLayer.clearLayers();
  if (S.plan.o) L.circleMarker([S.plan.o.lat, S.plan.o.lon], { radius: 8, color: '#fff', weight: 2, fillColor: '#2ec4ff', fillOpacity: 1 }).addTo(pinLayer);
  if (S.plan.d) L.circleMarker([S.plan.d.lat, S.plan.d.lon], { radius: 8, color: '#fff', weight: 2, fillColor: '#ff4d6d', fillOpacity: 1 }).addTo(pinLayer);
}

function pickGeo(w, lat, lon, nome) {
  S.plan[w] = { lat, lon, nome };
  const inp = $(w === 'o' ? 'pO' : 'pD');
  const box = $(w === 'o' ? 'gO' : 'gD');
  if (inp) inp.value = String(nome).split(',').slice(0, 2).join(',');
  if (box) box.innerHTML = '';
  drawPins();
}

function bindGeo(w) {
  const inp = $(w === 'o' ? 'pO' : 'pD');
  const box = $(w === 'o' ? 'gO' : 'gD');
  let t;
  inp.addEventListener('input', () => {
    clearTimeout(t);
    t = setTimeout(async () => {
      const q = inp.value.trim();
      if (q.length < 3) { box.innerHTML = ''; return; }
      const r = await api(`/api/geocode?q=${encodeURIComponent(q)}`);
      box.innerHTML = (r || []).map(x => `
        <div class="res" data-act="geo-pick" data-which="${w}" data-lat="${x.lat}" data-lon="${x.lon}" data-nome="${esc(x.nome)}"><span>${esc(x.nome)}</span></div>`).join('')
        || '<div class="res"><span>Endereço não encontrado em São Paulo</span></div>';
    }, 600);
  });
}

function openPlan() {
  S.mode = 'plan';
  const o = S.plan.o, d = S.plan.d;
  openSheet('Planejar trajeto', `
    <div class="plan">
      <div class="pin"><span class="dot o"></span>
        <input id="pO" placeholder="Origem : endereço" value="${esc(o ? o.nome : '')}" autocomplete="off">
        <button class="pill sm" data-act="gps" data-which="o" title="Minha posição">📍</button>
        <button class="pill sm" data-act="pick" data-which="o" title="Escolher no mapa">🗺</button>
      </div>
      <div id="gO" class="gres"></div>
      <div class="pin"><span class="dot d"></span>
        <input id="pD" placeholder="Destino : endereço" value="${esc(d ? d.nome : '')}" autocomplete="off">
        <button class="pill sm" data-act="gps" data-which="d" title="Minha posição">📍</button>
        <button class="pill sm" data-act="pick" data-which="d" title="Escolher no mapa">🗺</button>
      </div>
      <div id="gD" class="gres"></div>
      <button class="pill big" data-act="go">Buscar trajetos</button>
      <div id="planOut">${S.planHtml || ''}</div>
    </div>`);
  bindGeo('o');
  bindGeo('d');
  drawPins();
}

function usarGps(w) {
  if (!navigator.geolocation) return toast('GPS indisponível');
  navigator.geolocation.getCurrentPosition(p => {
    pickGeo(w, p.coords.latitude, p.coords.longitude, 'Minha localização');
    openPlan();
  }, () => toast('Não foi possível obter sua posição'), { enableHighAccuracy: true, timeout: 10000 });
}

async function planGo() {
  const o = S.plan.o, d = S.plan.d;
  if (!o || !d) return toast('Escolha origem e destino');
  const out = $('planOut');
  out.innerHTML = '<div class="hint">Calculando trajetos com os ônibus em circulação…</div>';
  const r = await api(`/api/planejar?olat=${o.lat}&olon=${o.lon}&dlat=${d.lat}&dlon=${d.lon}`);
  if (!r) { out.innerHTML = '<div class="empty">Falha ao calcular. Tente de novo.</div>'; return; }
  if (r.motivo || !r.opcoes || !r.opcoes.length) {
    out.innerHTML = `<div class="empty">${esc(r.motivo || 'Nenhum trajeto encontrado.')}</div>`;
    return;
  }
  S.lastOpts = r.opcoes;
  S.planHtml = `<div class="hint">Atualizado às ${esc(r.agora || '')}${r.demo ? ' · modo demonstração' : ''}</div>` +
    r.opcoes.map((op, i) => `
      <div class="row col" data-act="opt" data-i="${i}">
        <div class="rl"><b>${op.tempo} min</b><span>${op.trocas === 0 ? 'direto' : op.trocas + ' baldeação(ões)'}</span></div>
        <small>caminhada ${op.caminhada} m · ${op.trechos.filter(t => t.tipo === 'onibus').map(t => esc(t.linha)).join(' → ')}</small>
      </div>`).join('');
  out.innerHTML = S.planHtml;
}

function showOption(i) {
  const op = S.lastOpts[i];
  if (!op) return;
  routeLayer.clearLayers();
  const all = [];
  for (const t of op.trechos) {
    if (t.tipo === 'pe') {
      L.polyline(t.pts, { color: '#9aa4b2', weight: 4, dashArray: t.real ? null : '6 8', opacity: .9 }).addTo(routeLayer);
    } else {
      L.polyline(t.pts, { color: '#ffd60a', weight: 6, opacity: .9 }).addTo(routeLayer);
    }
    t.pts.forEach(p => all.push(p));
  }
  if (all.length) map.fitBounds(all, { maxZoom: 17, paddingTopLeft: [20, 80], paddingBottomRight: [20, 300] });

  let h = '<div class="actions"><button class="pill sm" data-act="back-plan">← Voltar</button></div>';
  for (const t of op.trechos) {
    if (t.tipo === 'pe') {
      h += `<div class="step walk">🚶 ${t.min} min · ${t.metros} m${t.real ? '' : ' <i>(ligne droite)</i>'}<br><small>de <b>${esc(t.de || '')}</b> até <b>${esc(t.ate || '')}</b></small></div>`;
    } else {
      h += `<div class="step bus">🚌 <b>${esc(t.linha)}</b> → ${esc(t.destino || '')}<br>
        Espera ${t.espera} min${t.real_espera ? '' : ' (estimée)'} · viagem ${t.min} min · ${t.paradas} paradas<br>
        <small>Embarque : ${esc(t.de || '')} · Desembarque : ${esc(t.ate || '')}</small></div>`;
    }
  }
  openSheet(`${op.tempo} min · ${op.trocas === 0 ? 'direto' : op.trocas + ' baldeação(ões)'}`, h);
}

// ----- Localisation -----

$('locBtn').onclick = () => {
  if (!navigator.geolocation) return toast('GPS indisponível');
  navigator.geolocation.getCurrentPosition(p => {
    const ll = [p.coords.latitude, p.coords.longitude];
    meLayer.clearLayers();
    L.circleMarker(ll, { radius: 7, color: '#fff', weight: 2, fillColor: '#2ec4ff', fillOpacity: 1 }).addTo(meLayer);
    map.setView(ll, 17);
  }, () => toast('Permissão de localização negada'), { enableHighAccuracy: true, timeout: 10000 });
};

// ----- Clics délégués (feuille, résultats) -----

$('planBtn').onclick = openPlan;
$('favBtn').onclick = openFav;

$('sheetBody').addEventListener('click', e => {
  const el = e.target.closest('[data-act]');
  if (!el) return;
  const d = el.dataset;
  switch (d.act) {
    case 'line': openLine(+d.cl, d.label); break;
    case 'stop': openStop(+d.cp, d.nome, +d.lat, +d.lon); break;
    case 'fav-line': toggleFavLine(+d.cl, d.label); break;
    case 'fav-stop': toggleFavStop(+d.cp, d.nome, +d.lat, +d.lon); break;
    case 'alert': addAlert(+d.cl, d.linha, d.destino, +d.cp, d.nome); break;
    case 'del-alert':
      S.alerts = S.alerts.filter(a => a.id !== d.id);
      save('bussp:alerts', S.alerts);
      openFav();
      break;
    case 'thr':
      S.thr = +d.t;
      openStop(...S.stopArgs, false);
      break;
    case 'opt': showOption(+d.i); break;
    case 'pick':
      S.pick = d.which;
      closeSheet();
      toast('Toque no mapa para escolher o ponto');
      break;
    case 'gps': usarGps(d.which); break;
    case 'geo-pick': pickGeo(d.which, +d.lat, +d.lon, d.nome); break;
    case 'go': planGo(); break;
    case 'back-plan': openPlan(); break;
  }
});

map.on('click', e => {
  if (!S.pick) return;
  const w = S.pick;
  S.pick = null;
  const nome = `${e.latlng.lat.toFixed(5)}, ${e.latlng.lng.toFixed(5)}`;
  pickGeo(w, e.latlng.lat, e.latlng.lng, nome);
  openPlan();
});

// ----- Démarrage -----

if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
refreshBuses();
refreshStops();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(HTML)


@app.get("/manifest.json")
async def manifest():
    return JSONResponse(MANIFEST)


@app.get("/icon.svg")
async def icon():
    return Response(ICON_SVG, media_type="image/svg+xml")


@app.get("/sw.js")
async def service_worker():
    return Response(SW_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})
