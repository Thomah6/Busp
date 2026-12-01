"""
BusSP - ônibus de São Paulo em tempo real (MVP evoluído).

Um único arquivo: API (FastAPI) + tracado real nas ruas + planejador + alertas + PWA embutido.

Variáveis de ambiente (no Render > Environment):
  APILIB_TOKEN   token do portal oficial APILIB da Prefeitura (recomendado)
  SPTRANS_TOKEN  token do portal antigo da SPTrans (opcional)
Sem nenhum dos dois, o app roda em modo DEMO (dados fictícios).
"""
import asyncio
import math
import os
import random
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

APILIB_TOKEN = os.getenv("APILIB_TOKEN", "").strip()
LEGACY_TOKEN = os.getenv("SPTRANS_TOKEN", "").strip()
DEMO = not (APILIB_TOKEN or LEGACY_TOKEN)

GATEWAY_BASE = "https://gateway.apilib.prefeitura.sp.gov.br/sptrans/olhovivo/v2.1"
LEGACY_BASE = "https://api.olhovivo.sptrans.com.br/v2.1"
OSRM_BASE = "https://router.project-osrm.org/route/v1/driving"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

TZ = ZoneInfo("America/Sao_Paulo")
SP_CENTER = (-23.5505, -46.6333)

app = FastAPI(title="BusSP")
client = httpx.AsyncClient(
    timeout=httpx.Timeout(20, connect=10),
    follow_redirects=True,
    headers={"User-Agent": "BusSP-PWA/1.0 (contato@bussp.app)"},
)
_cache: dict = {}
_state = {"strategy": None, "legacy_logged": False}
_alerts: dict[str, dict] = {}

ORDER = ["apilib", "legacy"] if APILIB_TOKEN else ["legacy", "apilib"]


# ----------------------------------------------------------------------------
# Acesso à API Olho Vivo
# ----------------------------------------------------------------------------
class UpstreamError(Exception):
    def __init__(self, msg: str, transient: bool = False):
        super().__init__(msg)
        self.transient = transient


async def _get(strategy: str, path: str, params: dict | None):
    try:
        if strategy == "apilib":
            token = APILIB_TOKEN or LEGACY_TOKEN
            r = await client.get(
                f"{GATEWAY_BASE}{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
        else:
            token = LEGACY_TOKEN or APILIB_TOKEN
            for attempt in range(2):
                if not _state["legacy_logged"]:
                    lr = await client.post(f"{LEGACY_BASE}/Login/Autenticar", params={"token": token})
                    if lr.status_code != 200 or lr.text.strip().lower() != "true":
                        raise UpstreamError(
                            f"login recusado (HTTP {lr.status_code}, resposta: {lr.text.strip()[:40] or 'vazia'})"
                        )
                    _state["legacy_logged"] = True
                r = await client.get(f"{LEGACY_BASE}{path}", params=params)
                if r.status_code == 401 and attempt == 0:
                    _state["legacy_logged"] = False
                    continue
                break
    except httpx.HTTPError as e:
        raise UpstreamError(f"sem conexão ({type(e).__name__})", transient=True)

    if r.status_code in (401, 403):
        raise UpstreamError(f"HTTP {r.status_code}, acesso negado (token recusado)")
    if r.status_code >= 500:
        raise UpstreamError(f"HTTP {r.status_code}", transient=True)
    if r.status_code != 200:
        raise UpstreamError(f"HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise UpstreamError(f"resposta inesperada: {r.text.strip()[:60]!r}", transient=True)


async def sptrans(path: str, params: dict | None = None, ttl: int = 0):
    params = params or {}
    key = ("sptrans", path, tuple(sorted(params.items())))
    now = time.time()
    hit = _cache.get(key)
    if ttl and hit and now - hit[0] < ttl:
        return hit[1]

    strategies = [_state["strategy"]] if _state["strategy"] else ORDER
    errors = []
    for s in strategies:
        for attempt in range(2):
            try:
                data = await _get(s, path, params)
            except UpstreamError as e:
                if e.transient and attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                errors.append(f"{s}: {e}")
                if _state["strategy"] == s and not e.transient:
                    _state["strategy"] = None
                break
            _state["strategy"] = s
            if ttl:
                if len(_cache) > 800:
                    _cache.clear()
                _cache[key] = (now, data)
            return data

    if hit and now - hit[0] < max(ttl * 6, 180):
        return hit[1]
    raise HTTPException(502, " | ".join(errors))


def dist_m(lat1, lon1, lat2, lon2) -> float:
    dy = (lat2 - lat1) * 111_320
    dx = (lon2 - lon1) * 111_320 * math.cos(math.radians(lat1))
    return math.hypot(dx, dy)


async def stops_of_line(cl: int):
    data = await sptrans("/Parada/BuscarParadasPorLinha", {"codigoLinha": cl}, ttl=21600)
    return [
        {"cp": s["cp"], "nome": s.get("np", ""), "end": s.get("ed", ""), "lat": s["py"], "lon": s["px"]}
        for s in data
    ]


# ----------------------------------------------------------------------------
# Traçado real nas ruas e avenidas (OSRM + cache)
# ----------------------------------------------------------------------------
async def road_geometry(points: list[tuple[float, float]]) -> list[list[float]]:
    """
    Recebe pontos [(lat, lon), ...] e devolve [[lat, lon], ...] seguindo as vias.
    Em caso de falha externa ou poucos pontos, retorna os pontos originais.
    """
    fallback = [[lat, lon] for lat, lon in points]
    if len(points) < 2:
        return fallback

    # Amostra até 45 pontos intermediários para respeitar limites de URL do OSRM público
    if len(points) > 45:
        step = (len(points) - 1) / 44
        sampled = [points[round(i * step)] for i in range(45)]
        sampled[-1] = points[-1]
    else:
        sampled = points

    cache_key = ("osrm", tuple((round(a, 5), round(b, 5)) for a, b in sampled))
    now = time.time()
    hit = _cache.get(cache_key)
    if hit and now - hit[0] < 86400:
        return hit[1]

    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in sampled)
    try:
        r = await client.get(
            f"{OSRM_BASE}/{coords}",
            params={"overview": "full", "geometries": "geojson"},
            timeout=httpx.Timeout(8, connect=5),
        )
        if r.status_code == 200:
            payload = r.json()
            routes = payload.get("routes") or []
            if routes:
                raw_coords = routes[0]["geometry"]["coordinates"]  # [lon, lat]
                snapped = [[pt[1], pt[0]] for pt in raw_coords]
                if len(_cache) > 800:
                    _cache.clear()
                _cache[cache_key] = (now, snapped)
                return snapped
    except Exception:
        pass

    return fallback


# ----------------------------------------------------------------------------
# Dados de demonstração
# ----------------------------------------------------------------------------
DEMO_LINES = [
    {"cl": 1, "letreiro": "8000-10", "sl": 1, "tp": "TERM. PQ. D. PEDRO II", "ts": "TERM. LAPA"},
    {"cl": 2, "letreiro": "875A-10", "sl": 1, "tp": "TERM. PQ. D. PEDRO II", "ts": "JD. ELIANA"},
    {"cl": 3, "letreiro": "3091-10", "sl": 1, "tp": "TERM. SACOMA", "ts": "TERM. SANTO AMARO"},
    {"cl": 4, "letreiro": "5111-10", "sl": 1, "tp": "TERM. VARGINHA", "ts": "METRO SANTANA"},
    {"cl": 5, "letreiro": "N631-11", "sl": 1, "tp": "TERM. PQ. D. PEDRO II", "ts": "VILA NOVA CACHOEIRINHA"},
]
DEMO_STOPS = [
    {"cp": 100, "nome": "Av. Paulista, 1000", "end": "Av. Paulista, Bela Vista", "lat": -23.5645, "lon": -46.6520},
    {"cp": 101, "nome": "Metrô Brigadeiro", "end": "Av. Brigadeiro Luís Antônio", "lat": -23.5707, "lon": -46.6455},
    {"cp": 102, "nome": "Term. Pq. D. Pedro II", "end": "Pq. Dom Pedro II, Centro", "lat": -23.5453, "lon": -46.6285},
    {"cp": 103, "nome": "Largo da Batata", "end": "Av. Faria Lima, Pinheiros", "lat": -23.5671, "lon": -46.6942},
]


def demo_buses(lat: float, lon: float, n: int = 16, label: str | None = None):
    t = time.time()
    out = []
    for i in range(n):
        r = random.Random(i * 7919)
        line = DEMO_LINES[i % len(DEMO_LINES)]
        out.append({
            "l": label or line["letreiro"],
            "cl": line["cl"],
            "d": line["ts"],
            "p": 10000 + i,
            "lat": lat + r.uniform(-0.007, 0.007) + math.sin(t / 50 + i) * 0.0006,
            "lon": lon + r.uniform(-0.007, 0.007) + math.cos(t / 50 + i) * 0.0006,
            "acess": bool(i % 2),
            "dist": 100 + i * 45,
        })
    return out


def demo_prevision(cp: int):
    now = datetime.now(TZ)
    linhas = []
    for i, line in enumerate(DEMO_LINES[:4]):
        mins = sorted(random.Random(cp * 31 + i).sample(range(2, 22), 2))
        linhas.append({
            "linha": line["letreiro"],
            "destino": line["ts"],
            "previsoes": [(now + timedelta(minutes=m)).strftime("%H:%M") for m in mins],
        })
    return linhas


async def demo_line_detail(label: str):
    now = datetime.now(TZ)
    t = time.time()
    stops = []
    for i in range(8):
        stops.append({
            "cp": 200 + i,
            "nome": f"Parada Paulista {i + 1}",
            "end": "Av. Paulista, São Paulo",
            "lat": -23.5700 + i * 0.0024,
            "lon": -46.6560 + i * 0.0018,
            "eta": [],
        })
    for i in (1, 3, 6):
        stops[i]["eta"] = [
            (now + timedelta(minutes=3 + i * 2)).strftime("%H:%M"),
            (now + timedelta(minutes=12 + i * 2)).strftime("%H:%M"),
        ]
    route = await road_geometry([(s["lat"], s["lon"]) for s in stops])
    buses = []
    for k, j in enumerate((1, 4, 6)):
        buses.append({
            "l": label or "8000-10",
            "p": 10000 + k,
            "acess": bool(k % 2),
            "lat": stops[j]["lat"] + math.sin(t / 40 + k) * 0.0004,
            "lon": stops[j]["lon"] + math.cos(t / 40 + k) * 0.0004,
        })
    return {"demo": True, "buses": buses, "stops": stops, "route": route}


# ----------------------------------------------------------------------------
# API Base + Tracado Real
# ----------------------------------------------------------------------------
@app.get("/api/status")
async def status():
    return {"demo": DEMO, "center": SP_CENTER}


@app.get("/api/debug")
async def debug():
    info = {
        "demo": DEMO,
        "apilib_token_definido": bool(APILIB_TOKEN),
        "sptrans_token_definido": bool(LEGACY_TOKEN),
        "tamanho_token": len(APILIB_TOKEN or LEGACY_TOKEN),
        "caminho_ativo": _state["strategy"],
        "alertas_ativos": len(_alerts),
        "testes": {},
    }
    if DEMO:
        return info
    _state["legacy_logged"] = False
    for s in ("apilib", "legacy"):
        try:
            data = await _get(s, "/Linha/Buscar", {"termosBusca": "8000"})
            info["testes"][s] = f"OK ({len(data)} linhas encontradas)"
        except UpstreamError as e:
            info["testes"][s] = f"FALHOU: {e}"
    return info


@app.get("/api/nearby")
async def nearby(lat: float, lon: float, raio: int = Query(1000, ge=100, le=5000)):
    if DEMO:
        return {"demo": True, "buses": demo_buses(lat, lon)}

    data = await sptrans("/Posicao", ttl=10)
    found = []
    for line in data.get("l", []):
        destino = line.get("lt0") or ""
        for v in line.get("vs", []):
            d = dist_m(lat, lon, v["py"], v["px"])
            if d <= raio:
                found.append({
                    "l": line.get("c", ""),
                    "cl": line.get("cl"),
                    "d": destino,
                    "p": v.get("p"),
                    "lat": v["py"],
                    "lon": v["px"],
                    "acess": bool(v.get("a")),
                    "dist": round(d),
                })
    found.sort(key=lambda b: b["dist"])
    return {"demo": False, "hr": data.get("hr"), "buses": found[:150]}


@app.get("/api/paradas/perto")
async def paradas_perto(lat: float, lon: float, raio: int = Query(400, ge=100, le=1500)):
    if DEMO:
        out = []
        for i, (dy, dx) in enumerate([
            (0.0012, 0.0008),
            (-0.0018, 0.0015),
            (0.0025, -0.001),
            (-0.002, -0.0022),
            (0.0032, 0.0028),
        ]):
            s = {
                "cp": 300 + i,
                "nome": f"Parada demo {i + 1}",
                "end": "Rua de demonstração, São Paulo",
                "lat": lat + dy,
                "lon": lon + dx,
            }
            s["dist"] = round(dist_m(lat, lon, s["lat"], s["lon"]))
            out.append(s)
        return sorted(out, key=lambda s: s["dist"])

    pos = await sptrans("/Posicao", ttl=10)
    cand = {}
    for line in pos.get("l", []):
        ds = [dist_m(lat, lon, v["py"], v["px"]) for v in line.get("vs", [])]
        if ds and min(ds) <= 1000 and line.get("cl") is not None:
            cand[line["cl"]] = min(ds)
    cls = [cl for cl, _ in sorted(cand.items(), key=lambda kv: kv[1])[:8]]
    if not cls:
        return []
    results = await asyncio.gather(*[stops_of_line(cl) for cl in cls], return_exceptions=True)
    seen = {}
    for res in results:
        if isinstance(res, Exception):
            continue
        for s in res:
            d = dist_m(lat, lon, s["lat"], s["lon"])
            if d <= raio and s["cp"] not in seen:
                seen[s["cp"]] = {**s, "dist": round(d)}
    return sorted(seen.values(), key=lambda s: s["dist"])[:12]


@app.get("/api/linhas")
async def linhas(q: str = Query(..., min_length=2)):
    if DEMO:
        ql = q.lower()
        return [l for l in DEMO_LINES if ql in l["letreiro"].lower() or ql in l["ts"].lower() or ql in l["tp"].lower()]
    data = await sptrans("/Linha/Buscar", {"termosBusca": q}, ttl=300)
    return [
        {
            "cl": l["cl"],
            "letreiro": f'{l["lt"]}-{int(l["tl"]):02d}',
            "sl": l["sl"],
            "tp": l.get("tp", ""),
            "ts": l.get("ts", ""),
        }
        for l in data[:30]
    ]


@app.get("/api/linha/{cl}/onibus")
async def onibus_da_linha(cl: int, label: str = ""):
    if DEMO:
        return {"demo": True, "buses": demo_buses(*SP_CENTER, n=6, label=label or None)}
    data = await sptrans("/Posicao/Linha", {"codigoLinha": cl}, ttl=8)
    return {
        "demo": False,
        "hr": data.get("hr"),
        "buses": [
            {"l": label, "p": v.get("p"), "lat": v["py"], "lon": v["px"], "acess": bool(v.get("a"))}
            for v in data.get("vs", [])
        ],
    }


@app.get("/api/linha/{cl}/detalhe")
async def detalhe_da_linha(cl: int, label: str = ""):
    if DEMO:
        return await demo_line_detail(label)

    stops = await stops_of_line(cl)
    buses_data, prev_data, route = await asyncio.gather(
        sptrans("/Posicao/Linha", {"codigoLinha": cl}, ttl=8),
        sptrans("/Previsao/Linha", {"codigoLinha": cl}, ttl=10),
        road_geometry([(s["lat"], s["lon"]) for s in stops]),
        return_exceptions=True,
    )
    if isinstance(buses_data, Exception):
        raise buses_data

    eta = {}
    if isinstance(prev_data, dict):
        for p in prev_data.get("ps", []) or []:
            times = [v.get("t") for v in p.get("vs", []) if v.get("t")]
            if times:
                eta[p.get("cp")] = times[:3]
    for s in stops:
        s["eta"] = eta.get(s["cp"], [])

    return {
        "demo": False,
        "hr": buses_data.get("hr"),
        "buses": [
            {"l": label, "p": v.get("p"), "lat": v["py"], "lon": v["px"], "acess": bool(v.get("a"))}
            for v in buses_data.get("vs", [])
        ],
        "stops": stops,
        "route": route if isinstance(route, list) else [[s["lat"], s["lon"]] for s in stops],
    }


@app.get("/api/paradas")
async def paradas(q: str = Query(..., min_length=2)):
    if DEMO:
        ql = q.lower()
        return [s for s in DEMO_STOPS if ql in s["nome"].lower() or ql in s["end"].lower()]
    data = await sptrans("/Parada/Buscar", {"termosBusca": q}, ttl=300)
    return [
        {"cp": s["cp"], "nome": s.get("np", ""), "end": s.get("ed", ""), "lat": s["py"], "lon": s["px"]}
        for s in data[:30]
    ]


@app.get("/api/parada/{cp}/previsao")
async def previsao(cp: int):
    if DEMO:
        return {"demo": True, "linhas": demo_prevision(cp)}
    data = await sptrans("/Previsao/Parada", {"codigoParada": cp}, ttl=15)
    p = data.get("p") or {}
    linhas_out = []
    for l in p.get("l", []):
        horarios = [v.get("t") for v in l.get("vs", []) if v.get("t")]
        linhas_out.append({"linha": l.get("c", ""), "destino": l.get("lt0", ""), "previsoes": horarios[:3]})
    linhas_out.sort(key=lambda x: x["previsoes"][0] if x["previsoes"] else "99:99")
    return {"demo": False, "hr": data.get("hr"), "linhas": linhas_out}


# ----------------------------------------------------------------------------
# Planejador de Itinerário (A -> B)
# ----------------------------------------------------------------------------
@app.get("/api/geocode")
async def geocode(q: str = Query(..., min_length=3)):
    if DEMO:
        ql = q.lower()
        presets = [
            {"label": "Av. Paulista, 1578 - Bela Vista, São Paulo", "lat": -23.5614, "lon": -46.6559},
            {"label": "Pinheiros / Largo da Batata, São Paulo", "lat": -23.5671, "lon": -46.6942},
            {"label": "Terminal Parque Dom Pedro II, Centro, São Paulo", "lat": -23.5453, "lon": -46.6285},
            {"label": "Terminal Lapa, Lapa, São Paulo", "lat": -23.5218, "lon": -46.7024},
            {"label": "Vila Mariana / Metrô Ana Rosa, São Paulo", "lat": -23.5818, "lon": -46.6382},
        ]
        matched = [p for p in presets if ql in p["label"].lower()]
        return matched or presets[:3]

    cache_key = ("geo", q.strip().lower())
    now = time.time()
    hit = _cache.get(cache_key)
    if hit and now - hit[0] < 86400:
        return hit[1]

    try:
        r = await client.get(
            NOMINATIM_URL,
            params={
                "q": f"{q}, São Paulo, SP, Brasil",
                "format": "json",
                "limit": 5,
                "addressdetails": 1,
                "viewbox": "-46.83,-23.35,-46.36,-24.00",
                "bounded": 0,
            },
            timeout=httpx.Timeout(10, connect=5),
        )
        r.raise_for_status()
        items = r.json()
        out = [
            {
                "label": it.get("display_name", q).split(", Brasil")[0],
                "lat": float(it["lat"]),
                "lon": float(it["lon"]),
            }
            for it in items
        ]
        if len(_cache) > 800:
            _cache.clear()
        _cache[cache_key] = (now, out)
        return out
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Erro ao buscar endereço: {e}")


@app.get("/api/planejar")
async def planejar(
    olat: float,
    olon: float,
    dlat: float,
    dlon: float,
):
    """
    Calcula opções de trajeto entre origem (olat, olon) e destino (dlat, dlon):
    - Caminhada direta se a distância for curta (< 1200 m)
    - Linhas de ônibus com paradas próximas à origem e ao destino, com traçado nas ruas
    """
    walk_dist = round(dist_m(olat, olon, dlat, dlon))
    walk_mins = max(1, round(walk_dist / 80))  # ~4.8 km/h
    walk_geom = await road_geometry([(olat, olon), (dlat, dlon)])

    options = []
    if walk_dist <= 1300:
        options.append({
            "tipo": "walk",
            "titulo": f"Caminhada direta ({walk_dist} m)",
            "duracao_min": walk_mins,
            "resumo": f"Siga a pé por ~{walk_mins} min até o destino.",
            "legs": [
                {
                    "mode": "walk",
                    "label": "A pé",
                    "from": {"nome": "Origem", "lat": olat, "lon": olon},
                    "to": {"nome": "Destino", "lat": dlat, "lon": dlon},
                    "path": walk_geom,
                }
            ],
        })

    if DEMO:
        line = DEMO_LINES[0]
        p1 = (olat + (dlat - olat) * 0.2, olon + (dlon - olon) * 0.2)
        p2 = (olat + (dlat - olat) * 0.8, olon + (dlon - olon) * 0.8)
        bus_path = await road_geometry([p1, p2])
        a_path = await road_geometry([(olat, olon), p1])
        b_path = await road_geometry([p2, (dlat, dlon)])
        bus_dist = dist_m(p1[0], p1[1], p2[0], p2[1])
        bus_mins = max(4, round(bus_dist / 280)) + walk_mins
        options.append({
            "tipo": "bus_direct",
            "titulo": f"Linha {line['letreiro']} → {line['ts']}",
            "duracao_min": bus_mins,
            "resumo": f"Caminhe até o ponto de embarque, pegue o {line['letreiro']} e siga até o destino.",
            "legs": [
                {"mode": "walk", "label": "Acesso a pé", "from": {"nome": "Origem", "lat": olat, "lon": olon}, "to": {"nome": "Embarque", "lat": p1[0], "lon": p1[1]}, "path": a_path},
                {"mode": "bus", "label": line["letreiro"], "cl": line["cl"], "from": {"nome": "Embarque", "lat": p1[0], "lon": p1[1]}, "to": {"nome": "Desembarque", "lat": p2[0], "lon": p2[1]}, "path": bus_path},
                {"mode": "walk", "label": "Caminhada final", "from": {"nome": "Desembarque", "lat": p2[0], "lon": p2[1]}, "to": {"nome": "Destino", "lat": dlat, "lon": dlon}, "path": b_path},
            ],
        })
        return {"options": options}

    # Modo real: busca linhas ativas próximas à origem e ao destino
    pos = await sptrans("/Posicao", ttl=10)
    orig_lines = {}
    dest_lines = {}
    for line in pos.get("l", []):
        cl = line.get("cl")
        if cl is None:
            continue
        vs = line.get("vs", [])
        if not vs:
            continue
        d_o = min(dist_m(olat, olon, v["py"], v["px"]) for v in vs)
        d_d = min(dist_m(dlat, dlon, v["py"], v["px"]) for v in vs)
        if d_o <= 1800:
            orig_lines[cl] = (line.get("c", ""), line.get("lt0", ""), d_o)
        if d_d <= 1800:
            dest_lines[cl] = (line.get("c", ""), line.get("lt0", ""), d_d)

    common_cls = sorted(
        set(orig_lines.keys()) & set(dest_lines.keys()),
        key=lambda cl: orig_lines[cl][2] + dest_lines[cl][2],
    )[:4]

    for cl in common_cls:
        try:
            stops = await stops_of_line(cl)
            if len(stops) < 2:
                continue
            s_orig = min(stops, key=lambda s: dist_m(olat, olon, s["lat"], s["lon"]))
            s_dest = min(stops, key=lambda s: dist_m(dlat, dlon, s["lat"], s["lon"]))
            idx_o = stops.index(s_orig)
            idx_d = stops.index(s_dest)
            if idx_o >= idx_d:
                continue
            seg_stops = stops[idx_o : idx_d + 1]
            bus_path = await road_geometry([(s["lat"], s["lon"]) for s in seg_stops])
            a_path = await road_geometry([(olat, olon), (s_orig["lat"], s_orig["lon"])])
            b_path = await road_geometry([(s_dest["lat"], s_dest["lon"]), (dlat, dlon)])
            seg_m = sum(
                dist_m(seg_stops[i]["lat"], seg_stops[i]["lon"], seg_stops[i + 1]["lat"], seg_stops[i + 1]["lon"])
                for i in range(len(seg_stops) - 1)
            )
            eta_min = max(3, round(seg_m / 260)) + max(1, round(dist_m(olat, olon, s_orig["lat"], s_orig["lon"]) / 80))
            code, dest_name, _ = orig_lines[cl]
            options.append({
                "tipo": "bus_direct",
                "titulo": f"Linha {code} → {dest_name}",
                "duracao_min": eta_min,
                "resumo": f"Embarque em {s_orig['nome']} e desça em {s_dest['nome']}.",
                "legs": [
                    {"mode": "walk", "label": "A pé até o ponto", "from": {"nome": "Origem", "lat": olat, "lon": olon}, "to": s_orig, "path": a_path},
                    {"mode": "bus", "label": code, "cl": cl, "from": s_orig, "to": s_dest, "path": bus_path},
                    {"mode": "walk", "label": "A pé até o destino", "from": s_dest, "to": {"nome": "Destino", "lat": dlat, "lon": dlon}, "path": b_path},
                ],
            })
        except Exception:
            continue

    options.sort(key=lambda o: o["duracao_min"])
    return {"options": options}


# ----------------------------------------------------------------------------
# Alertas (Chegada no ponto / Desembarque)
# ----------------------------------------------------------------------------
class AlertCreate(BaseModel):
    kind: str = "arrival"  # "arrival" | "alight"
    title: str
    cp: int | None = None
    line: str | None = None
    threshold_min: int = 5
    target_lat: float | None = None
    target_lon: float | None = None
    radius_m: int = 300


@app.get("/api/alertas")
async def list_alerts():
    return {"alerts": list(_alerts.values())}


@app.post("/api/alertas")
async def create_alert(payload: AlertCreate):
    aid = str(uuid.uuid4())[:8]
    item = {
        "id": aid,
        "kind": payload.kind,
        "title": payload.title,
        "cp": payload.cp,
        "line": payload.line,
        "threshold_min": payload.threshold_min,
        "target_lat": payload.target_lat,
        "target_lon": payload.target_lon,
        "radius_m": payload.radius_m,
        "triggered": False,
        "reason": None,
        "created_at": datetime.now(TZ).strftime("%H:%M"),
    }
    _alerts[aid] = item
    return item


@app.delete("/api/alertas/{aid}")
async def delete_alert(aid: str):
    _alerts.pop(aid, None)
    return {"ok": True}


@app.get("/api/alertas/verificar")
async def check_alerts():
    """Avalia alertas de chegada com base nas previsões atuais da parada."""
    now = datetime.now(TZ)
    triggered_now = []

    for aid, al in list(_alerts.items()):
        if al["triggered"] or al["kind"] != "arrival" or not al.get("cp"):
            continue
        try:
            prev = await previsao(al["cp"])
            for l in prev.get("linhas", []):
                if al.get("line") and al["line"].lower() not in (l.get("linha") or "").lower():
                    continue
                for hhmm in l.get("previsoes", []):
                    try:
                        h, m = map(int, hhmm.split(":"))
                        target_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
                        if target_dt < now - timedelta(minutes=1):
                            target_dt += timedelta(days=1)
                        diff_min = (target_dt - now).total_seconds() / 60.0
                        if 0 <= diff_min <= al["threshold_min"]:
                            al["triggered"] = True
                            al["reason"] = f"Linha {l['linha']} prevista para {hhmm} (~{max(1, round(diff_min))} min)."
                            triggered_now.append(al)
                            break
                    except ValueError:
                        continue
                if al["triggered"]:
                    break
        except Exception:
            continue

    return {"triggered": triggered_now, "alerts": list(_alerts.values())}


# ----------------------------------------------------------------------------
# PWA (site instalável)
# ----------------------------------------------------------------------------
@app.get("/manifest.json")
async def manifest():
    return JSONResponse({
        "name": "BusSP",
        "short_name": "BusSP",
        "description": "Ônibus de São Paulo em tempo real, rotas nas ruas e alertas",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b0d10",
        "theme_color": "#0b0d10",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}],
    })


@app.get("/icon.svg")
async def icon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<rect width="512" height="512" rx="110" fill="#0b0d10"/>'
        '<rect x="84" y="150" width="344" height="212" rx="34" fill="#000" stroke="#ffb000" stroke-width="14"/>'
        '<text x="256" y="300" text-anchor="middle" font-family="Arial Narrow, Arial, sans-serif" '
        'font-weight="700" font-size="150" fill="#ffb000">8000</text></svg>'
    )
    return Response(svg, media_type="image/svg+xml")


@app.get("/sw.js")
async def sw():
    js = """
const CACHE = 'bussp-v4';
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.add('/')).catch(()=>{})); self.skipWaiting(); });
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET' || new URL(e.request.url).pathname.startsWith('/api/')) return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request).then(r => r || caches.match('/'))));
});
"""
    return Response(js, media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def home():
    return HTML


HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0d10">
<title>BusSP</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg">
<link rel="apple-touch-icon" href="/icon.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600&family=Barlow+Condensed:wght@600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css">
<style>
  :root { --ink:#0b0d10; --panel:#14181d; --panel2:#1b2127; --line:#2a3139; --text:#e8eaed; --mut:#8b94a0; --amber:#ffb000; --blue:#4da3ff; --red:#ff7a6b; --ok:#38d399; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { height:100%; margin:0; background:var(--ink); color:var(--text); font:400 16px/1.35 'Barlow', system-ui, sans-serif; }
  button, input, select { font-family:inherit; }
  button { cursor:pointer; }
  button:focus-visible, input:focus-visible, select:focus-visible { outline:2px solid var(--amber); outline-offset:2px; }

  #map { position:fixed; inset:0; background:var(--ink); }
  .leaflet-container { background:var(--ink); font-family:inherit; }
  .tiles-dark { filter:invert(1) hue-rotate(180deg) brightness(.92) contrast(.9) saturate(.75); }
  .leaflet-popup-content-wrapper, .leaflet-popup-tip { background:var(--panel); color:var(--text); border:1px solid var(--line); }
  .leaflet-popup-content { margin:10px 14px; line-height:1.4; }

  #top { position:fixed; z-index:1000; top:calc(10px + env(safe-area-inset-top)); left:10px; right:10px; }
  #searchbar { display:flex; align-items:center; gap:10px; height:50px; padding:0 6px 0 14px; background:rgba(20,24,29,.93); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px);
               border:1px solid var(--line); border-radius:16px; box-shadow:0 8px 28px rgba(0,0,0,.45); }
  #searchbar:focus-within { border-color:var(--amber); }
  #searchbar svg { flex:none; color:var(--mut); }
  #q { flex:1; min-width:0; background:none; border:0; outline:0; color:var(--text); font:500 17px 'Barlow', sans-serif; }
  #q::placeholder { color:var(--mut); }
  #clear { display:none; width:38px; height:38px; border:0; border-radius:12px; background:none; color:var(--mut); font-size:22px; }
  .top-pills { display:flex; gap:8px; margin-top:8px; flex-wrap:wrap; }
  .pill { background:rgba(20,24,29,.94); color:var(--text); border:1px solid var(--line); border-radius:20px; padding:5px 12px; font-size:13px; font-weight:500; }
  .pill.active { background:var(--amber); color:#000; border-color:var(--amber); font-weight:600; }
  #demo { display:none; background:var(--amber); color:#000; font-weight:600; font-size:13px; border-radius:20px; padding:5px 12px; }
  #results { display:none; margin-top:8px; max-height:50vh; overflow:auto; background:rgba(20,24,29,.97); border:1px solid var(--line); border-radius:16px; box-shadow:0 12px 32px rgba(0,0,0,.5); }

  .sec { color:var(--mut); font-size:13px; font-weight:500; padding:12px 14px 4px; }
  .row { display:flex; align-items:center; gap:12px; padding:11px 14px; border-bottom:1px solid var(--line); cursor:pointer; }
  .row:last-child { border-bottom:0; }
  .row:active { background:var(--panel2); }
  .row .t { min-width:0; flex:1; }
  .row .t b { display:block; font-weight:600; }
  .row .t span { display:block; color:var(--mut); font-size:14px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .pin { flex:none; width:14px; height:14px; margin:0 6px; border-radius:50%; border:3px solid var(--amber); }
  .dist { flex:none; color:var(--mut); font-size:14px; }

  .led-tag { flex:none; font:700 18px/1.3 'Barlow Condensed', sans-serif; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:7px; padding:0 8px; white-space:nowrap; text-shadow:0 0 6px rgba(255,176,0,.5); }

  #sheet { position:fixed; z-index:1000; left:10px; right:10px; bottom:calc(10px + env(safe-area-inset-bottom)); max-height:48vh; display:flex; flex-direction:column;
           background:rgba(20,24,29,.96); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); border:1px solid var(--line); border-radius:22px; box-shadow:0 -4px 30px rgba(0,0,0,.5); }
  #sheetBody { overflow:auto; padding:16px 16px 8px; }
  #sheetBody .row { padding:10px 2px; }
  .foot { padding:0 16px 10px; font-size:11px; color:#5d6670; }
  #loc { position:absolute; right:4px; top:-58px; width:46px; height:46px; border-radius:50%; display:grid; place-items:center; background:var(--panel); border:1px solid var(--line); color:var(--text); box-shadow:0 6px 18px rgba(0,0,0,.45); }

  .head { display:flex; align-items:center; gap:12px; margin-bottom:12px; }
  .head > div { min-width:0; }
  .head .grow { flex:1; }
  .title { font-weight:600; font-size:20px; line-height:1.15; }
  .sub { color:var(--mut); font-size:14px; margin-top:2px; }
  .back, .star { flex:none; width:38px; height:38px; border-radius:12px; display:grid; place-items:center; background:var(--panel2); border:1px solid var(--line); color:var(--text); }
  .star { color:var(--mut); }
  .star.on { color:var(--amber); border-color:#5a4000; }
  .star.on svg { fill:var(--amber); }

  .lab { color:var(--mut); font-size:13px; font-weight:500; margin:14px 0 6px; }
  .lab.first { margin-top:0; }
  .leds { display:flex; flex-wrap:wrap; gap:8px; padding-bottom:4px; }
  .led { display:inline-flex; align-items:center; gap:8px; padding:5px 10px; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:10px; font:700 21px/1.2 'Barlow Condensed', sans-serif; box-shadow:0 0 12px rgba(255,176,0,.12); }
  .led .n { font:600 12px/1.5 'Barlow', sans-serif; color:#000; background:var(--amber); border-radius:9px; padding:0 6px; min-width:18px; text-align:center; }
  .chipstop { display:inline-flex; align-items:center; gap:2px; max-width:100%; padding:7px 12px 7px 4px; background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:12px; font:500 15px 'Barlow', sans-serif; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

  .pv { display:flex; align-items:center; gap:12px; padding:10px 0; border-bottom:1px solid var(--line); }
  .pv:last-child { border-bottom:0; }
  .pv .d { flex:1; min-width:0; color:var(--mut); font-size:14px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .times { display:flex; gap:6px; flex:none; }
  .time { font:700 18px/1.2 'Barlow Condensed', sans-serif; color:var(--amber); background:#1d1600; border-radius:7px; padding:1px 8px; }

  .field { display:flex; gap:8px; margin-bottom:8px; }
  .field input, .field select { flex:1; min-width:0; background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:12px; padding:9px 12px; font-size:14px; }
  .btn-amber { background:var(--amber); color:#000; border:0; border-radius:12px; padding:9px 14px; font-weight:600; font-size:14px; }
  .btn-sub { background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:12px; padding:9px 12px; font-size:13px; }
  .geo-list { background:var(--panel2); border:1px solid var(--line); border-radius:12px; margin-bottom:8px; max-height:140px; overflow:auto; }
  .geo-item { padding:8px 12px; border-bottom:1px solid var(--line); font-size:13px; cursor:pointer; }
  .geo-item:last-child { border-bottom:0; }
  .opt-card { background:var(--panel2); border:1px solid var(--line); border-radius:14px; padding:11px 12px; margin-bottom:8px; cursor:pointer; }
  .opt-card:hover { border-color:var(--amber); }
  .opt-top { display:flex; justify-content:space-between; align-items:center; font-weight:600; }
  .opt-badge { font-family:'Barlow Condensed',sans-serif; font-size:16px; color:var(--amber); }

  .alert-card { display:flex; align-items:center; justify-content:space-between; gap:10px; background:var(--panel2); border:1px solid var(--line); border-radius:12px; padding:10px 12px; margin-bottom:8px; }
  .alert-card.fired { border-color:var(--ok); }
  .alert-del { background:none; border:1px solid var(--line); color:var(--red); border-radius:8px; padding:4px 8px; font-size:12px; }

  .msg { color:var(--mut); padding:6px 2px 12px; font-size:15px; }
  .err { padding:2px 2px 12px; }
  .err b { display:block; color:var(--red); font-weight:600; }
  .err span { display:block; margin-top:4px; color:var(--mut); font-size:13px; word-break:break-word; }

  .bus { position:absolute; transform:translate(-50%,-50%); background:#000; border:1.5px solid var(--amber); color:var(--amber); border-radius:7px; padding:0 6px;
         font:700 14px/1.35 'Barlow Condensed', sans-serif; white-space:nowrap; box-shadow:0 0 10px rgba(255,176,0,.35); }
  body.zlow .bus { width:9px; height:9px; padding:0; border:0; border-radius:50%; background:var(--amber); }
  body.zlow .bus span { display:none; }
  .stop { position:absolute; width:18px; height:18px; margin:-9px 0 0 -9px; border-radius:50%; background:var(--amber); border:3px solid #fff; box-shadow:0 0 0 6px rgba(255,176,0,.25); }
  .me { position:absolute; width:18px; height:18px; margin:-9px 0 0 -9px; border-radius:50%; background:var(--blue); border:3px solid #fff; animation:pulse 2s infinite; }
  @keyframes pulse { 0% { box-shadow:0 0 0 0 rgba(77,163,255,.6); } 100% { box-shadow:0 0 0 18px rgba(77,163,255,0); } }
  @media (prefers-reduced-motion: reduce) { .me { animation:none; } }
</style>
</head>
<body>
<div id="map"></div>

<div id="top">
  <div id="searchbar">
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>
    <input id="q" type="search" placeholder="Linha ou parada" autocomplete="off" enterkeyhint="search">
    <button id="clear" aria-label="Limpar busca">&times;</button>
  </div>
  <div class="top-pills">
    <button class="pill active" id="tabNearby">Por perto</button>
    <button class="pill" id="tabPlan">Rota A → B</button>
    <button class="pill" id="tabAlerts">Alertas</button>
    <div id="demo">Modo demonstração</div>
  </div>
  <div id="results"></div>
</div>

<div id="sheet">
  <button id="loc" aria-label="Minha localização">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/></svg>
  </button>
  <div id="sheetBody"><div class="msg">Carregando ônibus por perto…</div></div>
  <div class="foot">&copy; OpenStreetMap contributors &bull; Rotas via OSRM</div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
<script>
const $ = s => document.querySelector(s);
const sheet = $('#sheetBody');
let me = null, meMarker = null, timer = null, watchId = null;
let mode = { type: 'nearby' };               // nearby | line | stop | planner | alerts
let lastNearby = null, nearFail = 0;
let nearStops = [], lastStopsAt = 0, lastStopsPos = null;
let alertsCache = [];
const notifiedIds = new Set();

const routeLayer = L.layerGroup(), nearLayer = L.layerGroup(), stopLayer = L.layerGroup(), busLayer = L.layerGroup();
const map = L.map('map', { zoomControl: false, attributionControl: false }).setView([-23.5505, -46.6333], 15);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, className: 'tiles-dark' }).addTo(map);
routeLayer.addTo(map); nearLayer.addTo(map); stopLayer.addTo(map); busLayer.addTo(map);
function syncZoom() { document.body.classList.toggle('zlow', map.getZoom() < 15); }
map.on('zoomend', syncZoom); syncZoom();

function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
const short = l => String(l || '').split('-')[0];
const errHtml = msg => '<div class="err"><b>A SPTrans não respondeu.</b><span>' + esc(msg) + '</span></div>';

function setActiveTab(name) {
  $('#tabNearby').classList.toggle('active', name === 'nearby');
  $('#tabPlan').classList.toggle('active', name === 'planner');
  $('#tabAlerts').classList.toggle('active', name === 'alerts');
}

async function api(path, opts = {}) {
  let r;
  try { r = await fetch(path, opts); } catch (e) { throw new Error('Sem conexão com o servidor do BusSP.'); }
  if (!r.ok) {
    let m = 'Erro ' + r.status;
    try { const j = await r.json(); if (j.detail) m = j.detail; } catch (e) {}
    throw new Error(m);
  }
  return r.json();
}

/* ---------- favoritos ---------- */
const FKEY = 'bussp:fav';
function favs() { try { return JSON.parse(localStorage.getItem(FKEY) || '[]'); } catch (e) { return []; } }
function saveFavs(a) { try { localStorage.setItem(FKEY, JSON.stringify(a.slice(0, 20))); } catch (e) {} }
const favId = f => f.t + ':' + (f.t === 'line' ? f.cl : f.cp);
function isFav(f) { return favs().some(x => favId(x) === favId(f)); }
function toggleFav(f) {
  const a = favs(), i = a.findIndex(x => favId(x) === favId(f));
  if (i >= 0) a.splice(i, 1); else a.unshift(f);
  saveFavs(a);
  return i < 0;
}
const STAR_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M12 3.5l2.6 5.4 5.9.8-4.3 4.1 1 5.9L12 17l-5.2 2.7 1-5.9-4.3-4.1 5.9-.8z"/></svg>';
function starBtn(f) { const on = isFav(f); return '<button class="star' + (on ? ' on' : '') + '" id="star" aria-label="Favoritar" aria-pressed="' + on + '">' + STAR_SVG + '</button>'; }
function bindStar(f) {
  const b = $('#star'); if (!b) return;
  b.onclick = () => { const on = toggleFav(f); b.classList.toggle('on', on); b.setAttribute('aria-pressed', on); };
}

/* ---------- mapa ---------- */
function fitTo(pts) {
  if (!pts.length) return;
  map.fitBounds(pts, { paddingTopLeft: [30, 110], paddingBottomRight: [30, Math.round(innerHeight * 0.5)], maxZoom: 16 });
}
function clearMap() { busLayer.clearLayers(); stopLayer.clearLayers(); routeLayer.clearLayers(); nearLayer.clearLayers(); }

function drawBuses(buses) {
  busLayer.clearLayers();
  buses.forEach(b => {
    const icon = L.divIcon({ className: '', html: '<div class="bus"><span>' + esc(short(b.l)) + '</span></div>', iconSize: [0, 0] });
    const m = L.marker([b.lat, b.lon], { icon });
    m.bindPopup('<b>' + esc(b.l) + '</b>' + (b.d ? '<br>' + esc(b.d) : '') + '<br>Veículo ' + esc(b.p) + (b.acess ? '<br>Acessível' : ''));
    busLayer.addLayer(m);
  });
}

function drawRoute(stops, exactPoly) {
  routeLayer.clearLayers();
  const linePts = (exactPoly && exactPoly.length > 1) ? exactPoly : stops.map(s => [s.lat, s.lon]);
  if (linePts.length > 1) {
    L.polyline(linePts, { color: '#ffb000', weight: 4, opacity: 0.85 }).addTo(routeLayer);
  }
  stops.forEach(s => L.circleMarker([s.lat, s.lon], { radius: 5, color: '#ffb000', weight: 2, fillColor: '#0b0d10', fillOpacity: 1 })
    .on('click', () => openStop(s)).addTo(routeLayer));
}

function drawNearStops() {
  nearLayer.clearLayers();
  if (mode.type !== 'nearby') return;
  nearStops.forEach(s => L.circleMarker([s.lat, s.lon], { radius: 7, color: '#fff', weight: 2, fillColor: '#0b0d10', fillOpacity: 1 })
    .on('click', () => openStop(s)).addTo(nearLayer));
}

/* ---------- tela inicial ---------- */
function renderNearby(d) {
  const keep = sheet.scrollTop;
  const g = {};
  d.buses.forEach(b => {
    if (!g[b.l]) g[b.l] = { l: b.l, cl: b.cl, d: b.d, n: 0, min: b.dist || 0 };
    g[b.l].n++;
    if ((b.dist || 0) < g[b.l].min) g[b.l].min = b.dist;
  });
  const arr = Object.values(g).sort((a, b) => a.min - b.min).slice(0, 14);
  const fl = favs();
  let h = '';
  if (fl.length) {
    h += '<div class="lab first">Favoritos</div><div class="leds">' + fl.map((f, i) => f.t === 'line'
      ? '<button class="led" data-f="' + i + '">' + esc(short(f.letreiro)) + '</button>'
      : '<button class="chipstop" data-f="' + i + '"><span class="pin"></span>' + esc(f.nome) + '</button>').join('') + '</div>';
  }
  h += '<div class="lab' + (fl.length ? '' : ' first') + '">Perto de você: ' +
    (d.buses.length ? d.buses.length + ' ônibus em 1 km' : 'nenhum ônibus em 1 km') + '</div>';
  if (arr.length) {
    h += '<div class="leds">' + arr.map((x, i) => '<button class="led" data-i="' + i + '">' + esc(short(x.l)) + '<span class="n">' + x.n + '</span></button>').join('') + '</div>';
  } else {
    h += '<div class="msg">Busque uma linha ou parada na barra de cima.</div>';
  }
  if (nearStops.length) {
    h += '<div class="lab">Paradas perto</div>' + nearStops.slice(0, 6).map((s, i) =>
      '<div class="row" data-s="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(s.nome) + '</b><span>' + esc(s.end) +
      '</span></div><span class="dist">' + esc(s.dist) + ' m</span></div>').join('');
  }
  sheet.innerHTML = h;
  sheet.scrollTop = keep;
  sheet.querySelectorAll('[data-f]').forEach(el => el.onclick = () => {
    const f = fl[+el.dataset.f];
    if (f.t === 'line') openLine({ cl: f.cl, letreiro: f.letreiro, tp: f.tp || '', ts: f.ts || '' }); else openStop(f);
  });
  sheet.querySelectorAll('[data-i]').forEach(el => el.onclick = () => {
    const x = arr[+el.dataset.i];
    if (x.cl) openLine({ cl: x.cl, letreiro: x.l, tp: '', ts: x.d || '' });
  });
  sheet.querySelectorAll('[data-s]').forEach(el => el.onclick = () => openStop(nearStops[+el.dataset.s]));
}

async function loadNearStops(force) {
  const c = me ? { lat: me[0], lng: me[1] } : map.getCenter();
  const moved = lastStopsPos ? Math.hypot((c.lat - lastStopsPos.lat) * 111000, (c.lng - lastStopsPos.lng) * 102000) : 1e9;
  if (!force && Date.now() - lastStopsAt < 60000 && moved < 150) return;
  lastStopsAt = Date.now(); lastStopsPos = { lat: c.lat, lng: c.lng };
  try { nearStops = await api('/api/paradas/perto?lat=' + c.lat + '&lon=' + c.lng + '&raio=400'); } catch (e) { return; }
  if (mode.type === 'nearby') { drawNearStops(); if (lastNearby) renderNearby(lastNearby); }
}

function backToNearby() {
  setActiveTab('nearby');
  mode = { type: 'nearby' };
  clearMap();
  if (lastNearby) { drawBuses(lastNearby.buses); drawNearStops(); renderNearby(lastNearby); }
  else sheet.innerHTML = '<div class="msg">Carregando ônibus por perto…</div>';
  refresh(); startLoop();
}

/* ---------- tela da linha ---------- */
const BACK = '<button class="back" id="back" aria-label="Voltar"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg></button>';

function openLine(l) {
  hideResults();
  setActiveTab('nearby');
  const fav = { t: 'line', cl: l.cl, letreiro: l.letreiro, tp: l.tp || '', ts: l.ts || '' };
  mode = { type: 'line', cl: l.cl, label: l.letreiro, loaded: false, fail: 0 };
  clearMap();
  sheet.innerHTML = '<div class="head">' + BACK + '<span class="led-tag">' + esc(l.letreiro) + '</span><div class="grow"><div class="title">' +
    esc(l.ts || l.tp || 'Linha') + '</div><div class="sub" id="linfo">Carregando traçado…</div></div>' + starBtn(fav) + '</div><div id="lstops"></div>';
  $('#back').onclick = backToNearby;
  bindStar(fav);
  refresh(true); startLoop();
}

function renderLineStops(d) {
  const box = $('#lstops'); if (!box) return;
  const withEta = d.stops.filter(s => s.eta && s.eta.length).sort((a, b) => a.eta[0].localeCompare(b.eta[0])).slice(0, 8);
  if (!withEta.length) { box.innerHTML = '<div class="msg">Sem previsão de chegada nas paradas agora. O traçado da linha está no mapa.</div>'; return; }
  box.innerHTML = '<div class="lab first">Próximas chegadas</div>' + withEta.map((s, i) =>
    '<div class="row" data-s="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(s.nome) + '</b><span>' + esc(s.end) + '</span></div>' +
    '<span class="times">' + s.eta.map(t => '<span class="time">' + esc(t) + '</span>').join('') + '</span></div>').join('');
  box.querySelectorAll('[data-s]').forEach(el => el.onclick = () => openStop(withEta[+el.dataset.s]));
}

/* ---------- tela da parada ---------- */
function openStop(s) {
  hideResults();
  setActiveTab('nearby');
  const fav = { t: 'stop', cp: s.cp, nome: s.nome, end: s.end, lat: s.lat, lon: s.lon };
  mode = { type: 'stop', cp: s.cp, stopObj: s };
  clearMap();
  L.marker([s.lat, s.lon], { icon: L.divIcon({ className: '', html: '<div class="stop"></div>', iconSize: [0, 0] }) }).addTo(stopLayer);
  map.setView([s.lat, s.lon], 17, { animate: false });
  map.panBy([0, Math.round(innerHeight * 0.22)], { animate: false });
  sheet.innerHTML = '<div class="head">' + BACK + '<div class="grow"><div class="title">' + esc(s.nome) + '</div><div class="sub">' + esc(s.end) +
    '</div></div>' + starBtn(fav) + '</div><div class="field"><button class="btn-sub" id="quickStopAlert">Alertar chegada aqui (5 min)</button><button class="btn-sub" id="quickAlight">Alertar desembarque aqui</button></div><div id="prev"><div class="msg">Carregando previsões…</div></div>';
  $('#back').onclick = backToNearby;
  bindStar(fav);
  $('#quickStopAlert').onclick = () => createAlert({ kind: 'arrival', title: 'Chegada em ' + s.nome, cp: s.cp, threshold_min: 5 });
  $('#quickAlight').onclick = () => createAlert({ kind: 'alight', title: 'Descer em ' + s.nome, target_lat: s.lat, target_lon: s.lon, radius_m: 300 });
  refresh(); startLoop();
}

function renderPrevision(linhas) {
  const box = $('#prev');
  if (!box) return;
  if (!linhas.length) { box.innerHTML = '<div class="msg">Sem previsão de chegada nesta parada agora.</div>'; return; }
  box.innerHTML = linhas.map(l =>
    '<div class="pv"><span class="led-tag">' + esc(l.linha) + '</span><span class="d">' + esc(l.destino) + '</span>' +
    '<span class="times">' + (l.previsoes.length ? l.previsoes.map(t => '<span class="time">' + esc(t) + '</span>').join('') : '<span class="d">sem previsão</span>') + '</span></div>'
  ).join('');
}

/* ---------- planejador A -> B ---------- */
function openPlanner() {
  hideResults();
  setActiveTab('planner');
  mode = { type: 'planner' };
  clearMap();
  let origPt = me ? { label: 'Minha localização atual', lat: me[0], lon: me[1] } : null;
  let destPt = null;

  sheet.innerHTML = `
    <div class="head">${BACK}<div class="grow"><div class="title">Planejador de Rota</div><div class="sub">Origem e destino em São Paulo</div></div></div>
    <div class="field">
      <input id="pOrig" placeholder="Origem (ex: Av. Paulista, 1578)" value="${origPt ? esc(origPt.label) : ''}">
      <button class="btn-sub" id="pUseMe">GPS</button>
    </div>
    <div id="pOrigList"></div>
    <div class="field">
      <input id="pDest" placeholder="Destino (ex: Pinheiros, Largo da Batata)">
    </div>
    <div id="pDestList"></div>
    <div class="field"><button class="btn-amber" id="pCalc" style="width:100%">Calcular trajeto</button></div>
    <div id="pOpts"></div>
  `;
  $('#back').onclick = backToNearby;

  function bindGeo(inputId, listId, setter) {
    let t = null;
    $(inputId).addEventListener('input', () => {
      clearTimeout(t);
      const val = $(inputId).value.trim();
      if (val.length < 3) { $(listId).innerHTML = ''; return; }
      t = setTimeout(async () => {
        try {
          const items = await api('/api/geocode?q=' + encodeURIComponent(val));
          $(listId).innerHTML = '<div class="geo-list">' + items.map((it, idx) =>
            '<div class="geo-item" data-g="' + idx + '">' + esc(it.label) + '</div>').join('') + '</div>';
          $(listId).querySelectorAll('[data-g]').forEach(el => {
            el.onclick = () => {
              const chosen = items[+el.dataset.g];
              setter(chosen);
              $(inputId).value = chosen.label;
              $(listId).innerHTML = '';
            };
          });
        } catch (e) {}
      }, 300);
    });
  }

  bindGeo('#pOrig', '#pOrigList', pt => origPt = pt);
  bindGeo('#pDest', '#pDestList', pt => destPt = pt);

  $('#pUseMe').onclick = () => {
    if (!me) { locate(); return; }
    origPt = { label: 'Minha localização atual', lat: me[0], lon: me[1] };
    $('#pOrig').value = origPt.label;
    $('#pOrigList').innerHTML = '';
  };

  $('#pCalc').onclick = async () => {
    const box = $('#pOpts');
    if (!origPt && $('#pOrig').value.trim().length >= 3) {
      const g = await api('/api/geocode?q=' + encodeURIComponent($('#pOrig').value.trim()));
      if (g[0]) origPt = g[0];
    }
    if (!destPt && $('#pDest').value.trim().length >= 3) {
      const g = await api('/api/geocode?q=' + encodeURIComponent($('#pDest').value.trim()));
      if (g[0]) destPt = g[0];
    }
    if (!origPt || !destPt) {
      box.innerHTML = '<div class="msg">Selecione ou digite origem e destino válidos.</div>';
      return;
    }
    box.innerHTML = '<div class="msg">Calculando rotas…</div>';
    try {
      const data = await api(`/api/planejar?olat=${origPt.lat}&olon=${origPt.lon}&dlat=${destPt.lat}&dlon=${destPt.lon}`);
      const opts = data.options || [];
      if (!opts.length) { box.innerHTML = '<div class="msg">Nenhuma rota direta encontrada para esses pontos.</div>'; return; }
      box.innerHTML = opts.map((o, idx) => `
        <div class="opt-card" data-o="${idx}">
          <div class="opt-top"><span>${esc(o.titulo)}</span><span class="opt-badge">${esc(o.duracao_min)} min</span></div>
          <div class="sub">${esc(o.resumo)}</div>
        </div>
      `).join('');
      const drawOpt = o => {
        routeLayer.clearLayers();
        const allPts = [];
        (o.legs || []).forEach(leg => {
          const isWalk = leg.mode === 'walk';
          const poly = L.polyline(leg.path || [], {
            color: isWalk ? '#4da3ff' : '#ffb000',
            weight: isWalk ? 3 : 5,
            opacity: 0.9,
            dashArray: isWalk ? '6 6' : null,
          }).addTo(routeLayer);
          allPts.push(...(leg.path || []));
        });
        fitTo(allPts);
      };
      drawOpt(opts[0]);
      box.querySelectorAll('[data-o]').forEach(el => {
        el.onclick = () => drawOpt(opts[+el.dataset.o]);
      });
    } catch (e) {
      box.innerHTML = errHtml(e.message);
    }
  };
}

/* ---------- alertas ---------- */
async function requestNotifyPerm() {
  if ('Notification' in window && Notification.permission === 'default') {
    try { await Notification.requestPermission(); } catch (e) {}
  }
}

function fireLocalNotice(title, body) {
  if (navigator.vibrate) navigator.vibrate([250, 120, 250]);
  if ('Notification' in window && Notification.permission === 'granted') {
    try { new Notification(title, { body }); } catch (e) {}
  }
}

async function createAlert(payload) {
  await requestNotifyPerm();
  try {
    await api('/api/alertas', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (payload.kind === 'alight' && payload.target_lat != null && payload.target_lon != null) {
      startAlightWatcher();
    }
    openAlerts();
  } catch (e) {
    alert(e.message);
  }
}

function startAlightWatcher() {
  if (!navigator.geolocation || watchId != null) return;
  watchId = navigator.geolocation.watchPosition(pos => {
    const lat = pos.coords.latitude, lon = pos.coords.longitude;
    me = [lat, lon];
    alertsCache.forEach(al => {
      if (al.kind === 'alight' && !al.triggered && al.target_lat != null && al.target_lon != null) {
        const dy = (al.target_lat - lat) * 111320;
        const dx = (al.target_lon - lon) * 111320 * Math.cos(lat * Math.PI / 180);
        const d = Math.hypot(dx, dy);
        if (d <= (al.radius_m || 300) && !notifiedIds.has(al.id)) {
          notifiedIds.add(al.id);
          al.triggered = true;
          al.reason = `Você está a ${Math.round(d)} m do ponto de desembarque.`;
          fireLocalNotice('Hora de descer — BusSP', al.title);
          if (mode.type === 'alerts') renderAlertsList();
        }
      }
    });
  }, () => {}, { enableHighAccuracy: true, maximumAge: 5000 });
}

function renderAlertsList() {
  const box = $('#alertsList');
  if (!box) return;
  if (!alertsCache.length) {
    box.innerHTML = '<div class="msg">Nenhum alerta ativo. Crie um alerta de chegada ou desembarque.</div>';
    return;
  }
  box.innerHTML = alertsCache.map(al => `
    <div class="alert-card ${al.triggered ? 'fired' : ''}">
      <div>
        <b>${esc(al.title)}</b>
        <div class="sub">${esc(al.triggered ? (al.reason || 'Disparado!') : (al.kind === 'arrival' ? `Avisar com até ${al.threshold_min} min` : `Desembarque em até ${al.radius_m || 300} m`))}</div>
      </div>
      <button class="alert-del" data-del="${esc(al.id)}">Remover</button>
    </div>
  `).join('');
  box.querySelectorAll('[data-del]').forEach(btn => {
    btn.onclick = async () => {
      await api('/api/alertas/' + encodeURIComponent(btn.dataset.del), { method: 'DELETE' });
      openAlerts();
    };
  });
}

async function openAlerts() {
  hideResults();
  setActiveTab('alerts');
  mode = { type: 'alerts' };
  sheet.innerHTML = `
    <div class="head">${BACK}<div class="grow"><div class="title">Alertas de Viagem</div><div class="sub">Chegada no ponto e desembarque</div></div></div>
    <div class="field">
      <input id="alTitle" placeholder="Ex: Linha 8000-10 na Paulista">
      <input id="alMin" type="number" min="1" max="30" value="5" style="max-width:74px" title="Minutos">
      <button class="btn-amber" id="alAdd">+ Criar</button>
    </div>
    <div id="alertsList"><div class="msg">Carregando alertas…</div></div>
  `;
  $('#back').onclick = backToNearby;

  $('#alAdd').onclick = () => {
    const title = $('#alTitle').value.trim() || 'Alerta de ônibus';
    const mins = Math.max(1, Math.min(30, parseInt($('#alMin').value || '5', 10)));
    const cp = nearStops[0]?.cp || 100;
    createAlert({ kind: 'arrival', title, cp, threshold_min: mins });
  };

  try {
    const res = await api('/api/alertas');
    alertsCache = res.alerts || [];
    renderAlertsList();
  } catch (e) {
    $('#alertsList').innerHTML = errHtml(e.message);
  }
}

async function pollAlerts() {
  try {
    const res = await api('/api/alertas/verificar');
    alertsCache = res.alerts || [];
    (res.triggered || []).forEach(al => {
      if (!notifiedIds.has(al.id)) {
        notifiedIds.add(al.id);
        fireLocalNotice('BusSP — Alerta', al.reason || al.title);
      }
    });
    if (mode.type === 'alerts') renderAlertsList();
  } catch (e) {}
}

/* ---------- atualização ---------- */
async function refresh(fit) {
  const m = mode;
  try {
    if (m.type === 'nearby') {
      const c = me ? { lat: me[0], lng: me[1] } : map.getCenter();
      const d = await api('/api/nearby?lat=' + c.lat + '&lon=' + c.lng + '&raio=1000');
      if (mode !== m) return;
      lastNearby = d; nearFail = 0;
      drawBuses(d.buses); renderNearby(d); loadNearStops(false);
    } else if (m.type === 'line') {
      const d = await api('/api/linha/' + m.cl + '/detalhe?label=' + encodeURIComponent(m.label));
      if (mode !== m) return;
      m.loaded = true; m.fail = 0;
      drawBuses(d.buses); drawRoute(d.stops, d.route);
      if (fit) {
        const pts = (d.route && d.route.length) ? d.route : d.stops.map(s => [s.lat, s.lon]);
        fitTo(d.buses.map(b => [b.lat, b.lon]).concat(pts));
      }
      const el = $('#linfo');
      if (el) el.textContent = d.buses.length ? d.buses.length + ' ônibus circulando agora' : 'Nenhum ônibus circulando agora';
      renderLineStops(d);
    } else if (m.type === 'stop') {
      const d = await api('/api/parada/' + m.cp + '/previsao');
      if (mode !== m) return;
      renderPrevision(d.linhas);
    }
  } catch (e) {
    if (mode !== m) return;
    if (m.type === 'nearby') {
      if (lastNearby && ++nearFail < 3) return;
      sheet.innerHTML = errHtml(e.message);
    } else if (m.type === 'line') {
      if (m.loaded && ++m.fail < 3) return;
      const el = $('#linfo'); if (el) el.textContent = e.message;
    } else if (m.type === 'stop') {
      const el = $('#prev'); if (el && el.querySelector('.msg')) el.innerHTML = errHtml(e.message);
    }
  }
  pollAlerts();
}
function startLoop() { clearInterval(timer); timer = setInterval(() => refresh(false), 15000); }

/* ---------- busca ---------- */
const results = $('#results'), q = $('#q'), clearBtn = $('#clear');
function showResults(html) { results.innerHTML = html; results.style.display = 'block'; }
function hideResults() { results.style.display = 'none'; results.innerHTML = ''; q.blur(); }

let seq = 0;
async function search(text) {
  const my = ++seq;
  if (text.length < 2) { results.style.display = 'none'; return; }
  showResults('<div class="msg" style="padding:14px">Buscando…</div>');
  try {
    const [ls, ps] = await Promise.all([api('/api/linhas?q=' + encodeURIComponent(text)), api('/api/paradas?q=' + encodeURIComponent(text))]);
    if (my !== seq) return;
    let h = '';
    if (ls.length) {
      h += '<div class="sec">Linhas</div>' + ls.map((l, i) =>
        '<div class="row" data-l="' + i + '"><span class="led-tag">' + esc(l.letreiro) + '</span><div class="t"><b>' + esc(l.sl === 1 ? l.ts : l.tp) +
        '</b><span>' + esc(l.tp) + ' &#8644; ' + esc(l.ts) + '</span></div></div>').join('');
    }
    if (ps.length) {
      h += '<div class="sec">Paradas</div>' + ps.map((p, i) =>
        '<div class="row" data-p="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(p.nome) + '</b><span>' + esc(p.end) + '</span></div></div>').join('');
    }
    if (!h) h = '<div class="msg" style="padding:14px">Nada encontrado para "' + esc(text) + '".</div>';
    showResults(h);
    results.querySelectorAll('[data-l]').forEach(el => el.onclick = () => openLine(ls[+el.dataset.l]));
    results.querySelectorAll('[data-p]').forEach(el => el.onclick = () => openStop(ps[+el.dataset.p]));
  } catch (e) {
    if (my === seq) showResults('<div style="padding:12px 14px">' + errHtml(e.message) + '</div>');
  }
}
let debounce;
q.addEventListener('input', () => {
  clearBtn.style.display = q.value ? 'block' : 'none';
  clearTimeout(debounce); debounce = setTimeout(() => search(q.value.trim()), 350);
});
clearBtn.onclick = () => { q.value = ''; clearBtn.style.display = 'none'; seq++; results.style.display = 'none'; q.focus(); };

/* ---------- localização & abas ---------- */
function locate() {
  if (!navigator.geolocation) return;
  navigator.geolocation.getCurrentPosition(pos => {
    me = [pos.coords.latitude, pos.coords.longitude];
    if (meMarker) map.removeLayer(meMarker);
    meMarker = L.marker(me, { icon: L.divIcon({ className: '', html: '<div class="me"></div>', iconSize: [0, 0] }), interactive: false }).addTo(map);
    if (mode.type === 'nearby') {
      map.setView(me, 16, { animate: false });
      map.panBy([0, Math.round(innerHeight * 0.12)], { animate: false });
      refresh(); loadNearStops(true);
    }
  }, () => {}, { enableHighAccuracy: true, timeout: 10000 });
}
$('#loc').onclick = () => { if (mode.type !== 'nearby') backToNearby(); locate(); };
$('#tabNearby').onclick = backToNearby;
$('#tabPlan').onclick = openPlanner;
$('#tabAlerts').onclick = openAlerts;

api('/api/status').then(s => { if (s.demo) $('#demo').style.display = 'block'; }).catch(() => {});
refresh(); startLoop(); locate();
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
</script>
</body>
</html>
"""
