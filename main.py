
"""
BusSP - ônibus de São Paulo em tempo real (MVP).

Um único arquivo: API (FastAPI) + site/PWA embutido.

Variáveis de ambiente (Render > Environment):
  APILIB_TOKEN   token do portal oficial APILIB da Prefeitura (recomendado)
  SPTRANS_TOKEN  token do portal antigo da SPTrans (opcional)
  ORS_API_KEY    chave gratuita do OpenRouteService (opcional: caminhadas pelas ruas)
  OSRM_BASE      servidor OSRM para traçar as ruas das linhas
                 (padrão: servidor público de demonstração; o ideal é hospedar o seu)
Sem token da SPTrans, o app roda em modo DEMO (dados fictícios).
Para ver por que a SPTrans recusa o acesso, abra /api/debug.
"""
import asyncio
import math
import os
import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response

APILIB_TOKEN = os.getenv("APILIB_TOKEN", "").strip()
LEGACY_TOKEN = os.getenv("SPTRANS_TOKEN", "").strip()
ORS_KEY = os.getenv("ORS_API_KEY", "").strip()
OSRM = os.getenv("OSRM_BASE", "https://router.project-osrm.org").rstrip("/")
DEMO = not (APILIB_TOKEN or LEGACY_TOKEN)

GATEWAY_BASE = "https://gateway.apilib.prefeitura.sp.gov.br/sptrans/olhovivo/v2.1"
LEGACY_BASE = "https://api.olhovivo.sptrans.com.br/v2.1"

TZ = ZoneInfo("America/Sao_Paulo")
SP_CENTER = (-23.5505, -46.6333)
UA = {"User-Agent": "BusSP/1.0 (MVP pessoal)"}

WALK_M_MIN = 70   # caminhada ~4,2 km/h
BUS_M_MIN = 250   # ônibus ~15 km/h (média com paradas)
WAIT_MIN = 5      # espera média quando não há previsão

app = FastAPI(title="BusSP")
client = httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10), follow_redirects=True)
_cache: dict = {}
_shape_cache: dict = {}
_geo_cache: dict = {}
_state = {"strategy": None, "legacy_logged": False}
ORDER = ["apilib", "legacy"] if APILIB_TOKEN else ["legacy", "apilib"]


# ----------------------------------------------------------------------------
# Acesso à API Olho Vivo (dois caminhos possíveis, detecta o que funciona)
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
                f"{GATEWAY_BASE}{path}", params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
        else:
            token = LEGACY_TOKEN or APILIB_TOKEN
            for attempt in range(2):
                if not _state["legacy_logged"]:
                    lr = await client.post(f"{LEGACY_BASE}/Login/Autenticar", params={"token": token})
                    if lr.status_code != 200 or lr.text.strip().lower() != "true":
                        raise UpstreamError(
                            f"login recusado (HTTP {lr.status_code}, resposta: {lr.text.strip()[:40] or 'vazia'})")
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
    """Chamada com cache curto, nova tentativa em falha passageira e dado antigo como reserva."""
    params = params or {}
    key = (path, tuple(sorted(params.items())))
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
    """Distância aproximada em metros."""
    dy = (lat2 - lat1) * 111_320
    dx = (lon2 - lon1) * 111_320 * math.cos(math.radians(lat1))
    return math.hypot(dx, dy)


def agora_hhmm() -> str:
    return datetime.now(TZ).strftime("%H:%M")


def mins_ate(hhmm: str, ref: str | None = None):
    """Minutos entre 'ref' (padrão: agora em SP) e um horário HH:MM. None se inválido."""
    try:
        h, m = map(int, hhmm.split(":"))
    except (ValueError, AttributeError):
        return None
    if ref is None:
        ref = agora_hhmm()
    h2, m2 = map(int, ref.split(":"))
    d = (h * 60 + m) - (h2 * 60 + m2)
    if d < -720:
        d += 1440
    return d


async def stops_of_line(cl: int):
    """Paradas de uma linha, na ordem do trajeto (guardadas por 6 horas)."""
    data = await sptrans("/Parada/BuscarParadasPorLinha", {"codigoLinha": cl}, ttl=21600)
    return [
        {"cp": s["cp"], "nome": s.get("np", ""), "end": s.get("ed", ""), "lat": s["py"], "lon": s["px"]}
        for s in data
    ]


# ----------------------------------------------------------------------------
# Ruas reais das linhas (OSRM) - cada tronco entre paradas consecutivas
# ----------------------------------------------------------------------------
async def line_shape(cl: int):
    """Devolve {'segs': [trecho entre parada k e k+1 pelas ruas], 'stops': [...]}. Cache de 24 h."""
    hit = _shape_cache.get(cl)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    stops = await stops_of_line(cl)
    n = len(stops)
    segs = [None] * max(0, n - 1)
    i = 0
    while i < n - 1:
        j = min(i + 40, n - 1)  # blocos de até 41 paradas, com uma parada em comum entre blocos
        legs = None
        try:
            coords = ";".join(f"{s['lon']},{s['lat']}" for s in stops[i:j + 1])
            r = await client.get(
                f"{OSRM}/route/v1/driving/{coords}",
                params={"overview": "full", "steps": "true", "geometries": "geojson"},
                headers=UA, timeout=25,
            )
            data = r.json()
            if data.get("code") == "Ok" and data.get("routes"):
                legs = data["routes"][0].get("legs", [])
        except Exception:
            legs = None
        for k in range(j - i):
            a, b = i + k, i + k + 1
            pts = None
            if legs and k < len(legs):
                pts = []
                for st in legs[k].get("steps", []):
                    for lon_, lat_ in st.get("geometry", {}).get("coordinates", []):
                        p = [round(lat_, 6), round(lon_, 6)]
                        if not pts or pts[-1] != p:
                            pts.append(p)
                reta = dist_m(stops[a]["lat"], stops[a]["lon"], stops[b]["lat"], stops[b]["lon"])
                # rota absurdamente longa = erro de encaixe na rua: usa a reta
                if legs[k].get("distance", 0) > reta * 3 + 300:
                    pts = None
            if not pts or len(pts) < 2:
                pts = [[stops[a]["lat"], stops[a]["lon"]], [stops[b]["lat"], stops[b]["lon"]]]
            segs[a] = pts
        i = j
    out = {"segs": segs, "stops": stops}
    _shape_cache[cl] = (time.time(), out)
    return out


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
    {"cp": 100, "nome": "Av. Paulista, 1000", "end": "Av. Paulista", "lat": -23.5645, "lon": -46.6520},
    {"cp": 101, "nome": "Metrô Brigadeiro", "end": "Av. Brigadeiro Luís Antônio", "lat": -23.5707, "lon": -46.6455},
    {"cp": 102, "nome": "Term. Pq. D. Pedro II", "end": "Pq. D. Pedro II", "lat": -23.5453, "lon": -46.6285},
]
DEMO_PLACES = [
    {"nome": "Av. Paulista, São Paulo", "lat": -23.5614, "lon": -46.6559},
    {"nome": "Praça da Sé, São Paulo", "lat": -23.5505, "lon": -46.6333},
    {"nome": "Parque Ibirapuera, São Paulo", "lat": -23.5874, "lon": -46.6576},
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
        mins = sorted(random.Random(cp * 31 + i).sample(range(2, 25), 2))
        linhas.append({
            "cl": line["cl"],
            "linha": line["letreiro"],
            "destino": line["ts"],
            "previsoes": [(now + timedelta(minutes=m)).strftime("%H:%M") for m in mins],
        })
    return linhas


def demo_line_detail(label: str):
    now = datetime.now(TZ)
    t = time.time()
    stops = []
    for i in range(10):
        stops.append({
            "cp": 200 + i, "nome": f"Parada demo {i + 1}", "end": "Av. Paulista",
            "lat": SP_CENTER[0] - 0.014 + i * 0.003,
            "lon": SP_CENTER[1] - 0.025 + i * 0.005 + math.sin(i) * 0.002,
            "eta": [],
        })
    for i in (2, 4, 7):
        stops[i]["eta"] = [(now + timedelta(minutes=3 + i * 2)).strftime("%H:%M"),
                           (now + timedelta(minutes=13 + i * 2)).strftime("%H:%M")]
    buses = []
    for k, j in enumerate((1, 4, 7)):
        buses.append({
            "l": label, "p": 10000 + k, "acess": bool(k % 2),
            "lat": stops[j]["lat"] + math.sin(t / 40 + k) * 0.0008,
            "lon": stops[j]["lon"] + math.cos(t / 40 + k) * 0.0008,
        })
    return {"demo": True, "buses": buses, "stops": stops}


# ----------------------------------------------------------------------------
# Planejador: monta trajetos (direto e com uma baldeação)
# ----------------------------------------------------------------------------
def lines_near(lines, lat, lon, r):
    """Linhas com algum ônibus circulando a até r metros do ponto: {cl: (dist, linha)}."""
    out = {}
    for ln in lines:
        cl = ln.get("cl")
        if cl is None:
            continue
        best = None
        for v in ln.get("vs", []):
            d = dist_m(lat, lon, v["py"], v["px"])
            if best is None or d < best:
                best = d
        if best is not None and best <= r:
            out[cl] = (best, ln)
    return out


def _brief(s):
    return {"cp": s["cp"], "nome": s.get("nome", ""), "lat": s["lat"], "lon": s["lon"]}


def _walk_min(m):
    return max(1, round(m * 1.2 / WALK_M_MIN))


def _ride_min(st, i, j):
    path = sum(dist_m(st[k]["lat"], st[k]["lon"], st[k + 1]["lat"], st[k + 1]["lon"]) for k in range(i, j))
    return max(1, round(path * 1.25 / BUS_M_MIN + (j - i) * 0.3))


def _cell(lat, lon):
    return (math.floor(lat / 0.003), math.floor(lon / 0.003))


def _bus_trecho(cl, inf, st, i, j, ride):
    return {"tipo": "onibus", "cl": cl, "letreiro": inf["letreiro"], "sl": inf["sl"], "destino": inf["destino"],
            "embarque": _brief(st[i]), "desembarque": _brief(st[j]), "paradas": j - i, "min": ride,
            "espera": None, "proximo": None, "geom": None, "_i": i, "_j": j}


def _walk_trecho(a, b, d):
    return {"tipo": "pe", "de": list(a), "ate": list(b), "m": round(d), "min": _walk_min(d)}


def _finish(o):
    tempo = walk = nb = 0
    for t in o["trechos"]:
        if t["tipo"] == "pe":
            walk += t["m"]
            tempo += t["min"]
        else:
            nb += 1
            tempo += t["min"] + (WAIT_MIN if t.get("espera") is None else t["espera"])
    o["tempo"] = round(tempo)
    o["caminhada"] = round(walk)
    o["trocas"] = max(0, nb - 1)
    return o


def _geom(t, sh):
    """Trecho da linha pelas ruas, entre o embarque e o desembarque."""
    i, j = t["_i"], t["_j"]
    if sh and len(sh["segs"]) >= j:
        pts = []
        for seg in sh["segs"][i:j]:
            for p in seg:
                if not pts or pts[-1] != p:
                    pts.append(p)
        if len(pts) >= 2:
            return pts
    return [[t["embarque"]["lat"], t["embarque"]["lon"]], [t["desembarque"]["lat"], t["desembarque"]["lon"]]]


async def planejar(olat, olon, dlat, dlon):
    pos = await sptrans("/Posicao", ttl=10)
    lines = pos.get("l", [])
    no = lines_near(lines, olat, olon, 900)
    nd = lines_near(lines, dlat, dlon, 900)
    cls = list(dict.fromkeys(
        [c for c, _ in sorted(no.items(), key=lambda kv: kv[1][0])[:14]]
        + [c for c, _ in sorted(nd.items(), key=lambda kv: kv[1][0])[:14]]))
    if not cls:
        return {"demo": False, "opcoes": [],
                "motivo": "Nenhum ônibus circula perto da origem ou do destino agora."}

    res = await asyncio.gather(*[stops_of_line(c) for c in cls], return_exceptions=True)
    stops = {c: r for c, r in zip(cls, res) if isinstance(r, list) and len(r) > 1}
    if not stops:
        return {"demo": False, "opcoes": [], "motivo": "Não consegui carregar as paradas das linhas agora."}

    info = {}
    for c in stops:
        ln = (no.get(c) or nd.get(c))[1]
        info[c] = {"letreiro": ln.get("c", ""), "sl": ln.get("sl"), "destino": ln.get("lt0", "")}

    # paradas perto da origem (embarque) e do destino (desembarque)
    boards, alights = {}, {}
    for c, st in stops.items():
        boards[c], alights[c] = {}, {}
        for k, s in enumerate(st):
            d1 = dist_m(olat, olon, s["lat"], s["lon"])
            if d1 <= 450:
                boards[c][k] = d1
            d2 = dist_m(dlat, dlon, s["lat"], s["lon"])
            if d2 <= 500:
                alights[c][k] = d2

    cands = []

    # 1) trajetos diretos
    for c, st in stops.items():
        best = None
        for i, di in boards[c].items():
            for j, dj in alights[c].items():
                if j <= i:
                    continue
                ride = _ride_min(st, i, j)
                cost = _walk_min(di) + ride + _walk_min(dj) + WAIT_MIN
                if best is None or cost < best[0]:
                    best = (cost, i, j, di, dj, ride)
        if best:
            cost, i, j, di, dj, ride = best
            cands.append({"cost": cost, "trechos": [
                _walk_trecho((olat, olon), (st[i]["lat"], st[i]["lon"]), di),
                _bus_trecho(c, info[c], st, i, j, ride),
                _walk_trecho((st[j]["lat"], st[j]["lon"]), (dlat, dlon), dj)]})

    # 2) uma baldeação: linha A (embarque) -> caminhada curta -> linha B (desembarque)
    grids = {}
    for b, st in stops.items():
        g = {}
        for m, s in enumerate(st):
            g.setdefault(_cell(s["lat"], s["lon"]), []).append(m)
        grids[b] = g
    pares = {}
    for a, sa in stops.items():
        if not boards[a]:
            continue
        i0 = min(boards[a], key=boards[a].get)  # embarque mais perto de você
        di = boards[a][i0]
        for k in range(i0 + 1, min(len(sa), i0 + 30)):
            sk = sa[k]
            ck = _cell(sk["lat"], sk["lon"])
            ra = _ride_min(sa, i0, k)
            for b, sb in stops.items():
                if b == a or not alights[b]:
                    continue
                gb = grids[b]
                for ci in (-1, 0, 1):
                    for cj in (-1, 0, 1):
                        for m in gb.get((ck[0] + ci, ck[1] + cj), ()):
                            dt = dist_m(sk["lat"], sk["lon"], sb[m]["lat"], sb[m]["lon"])
                            if dt > 250:
                                continue
                            for j, dj in alights[b].items():
                                if j <= m:
                                    continue
                                rb = _ride_min(sb, m, j)
                                cost = (_walk_min(di) + ra + _walk_min(dt) + rb + _walk_min(dj)
                                        + 2 * WAIT_MIN)
                                key = (a, b)
                                if key not in pares or cost < pares[key][0]:
                                    pares[key] = (cost, i0, k, m, j, di, dt, dj, ra, rb)
    for (a, b), (cost, i, k, m, j, di, dt, dj, ra, rb) in sorted(
            pares.items(), key=lambda kv: kv[1][0])[:8]:
        sa, sb = stops[a], stops[b]
        cands.append({"cost": cost, "trechos": [
            _walk_trecho((olat, olon), (sa[i]["lat"], sa[i]["lon"]), di),
            _bus_trecho(a, info[a], sa, i, k, ra),
            _walk_trecho((sa[k]["lat"], sa[k]["lon"]), (sb[m]["lat"], sb[m]["lon"]), dt),
            _bus_trecho(b, info[b], sb, m, j, rb),
            _walk_trecho((sb[j]["lat"], sb[j]["lon"]), (dlat, dlon), dj)]})

    if not cands:
        return {"demo": False, "opcoes": [],
                "motivo": "Nenhum trajeto direto ou com uma baldeação encontrado perto desses pontos agora."}

    cands.sort(key=lambda o: o["cost"])
    top = cands[:6]

    # ruas das linhas usadas e previsões reais nas paradas de embarque
    usadas = list(dict.fromkeys(t["cl"] for o in top for t in o["trechos"] if t["tipo"] == "onibus"))
    formas = await asyncio.gather(*[line_shape(c) for c in usadas], return_exceptions=True)
    shapes = {c: f for c, f in zip(usadas, formas) if isinstance(f, dict)}

    cps = list(dict.fromkeys(t["embarque"]["cp"] for o in top for t in o["trechos"] if t["tipo"] == "onibus"))
    previs = await asyncio.gather(
        *[sptrans("/Previsao/Parada", {"codigoParada": cp}, ttl=15) for cp in cps], return_exceptions=True)
    agora = agora_hhmm()
    esperas = {}
    for cp, data in zip(cps, previs):
        if not isinstance(data, dict):
            continue
        for l in (data.get("p") or {}).get("l", []):
            hs = []
            for v in l.get("vs", []):
                hhmm = v.get("t")
                mn = mins_ate(hhmm, agora) if hhmm else None
                if mn is not None and mn >= -1:
                    hs.append((max(0, mn), hhmm))
            if hs:
                esperas[(cp, l.get("cl"))] = sorted(hs)

    for o in top:
        for t in o["trechos"]:
            if t["tipo"] != "onibus":
                continue
            t["geom"] = _geom(t, shapes.get(t["cl"]))
            e = esperas.get((t["embarque"]["cp"], t["cl"]))
            if e:
                t["espera"], t["proximo"] = e[0]
            t.pop("_i", None)
            t.pop("_j", None)
        o.pop("cost", None)
        _finish(o)
    top.sort(key=lambda o: o["tempo"])
    return {"demo": False, "agora": agora, "opcoes": top}


def demo_plan(olat, olon, dlat, dlon):
    now = datetime.now(TZ)

    def bus(linha, a, b, n, espera, nome_a, nome_b):
        return {"tipo": "onibus", "cl": linha["cl"], "letreiro": linha["letreiro"], "sl": 1,
                "destino": linha["ts"],
                "embarque": {"cp": 900, "nome": nome_a, "lat": a[0], "lon": a[1]},
                "desembarque": {"cp": 901, "nome": nome_b, "lat": b[0], "lon": b[1]},
                "paradas": n, "min": max(1, round(n * 1.6)), "espera": espera,
                "proximo": (now + timedelta(minutes=espera)).strftime("%H:%M"),
                "geom": [list(a), list(b)]}

    O, D = (olat, olon), (dlat, dlon)
    A = (olat + 0.0009, olon + 0.0005)
    B = (dlat - 0.0007, dlon + 0.0006)
    T1 = ((olat + dlat) / 2 + 0.0012, (olon + dlon) / 2 - 0.0008)
    T2 = (T1[0] + 0.0003, T1[1] + 0.0004)
    direto = {"trechos": [
        _walk_trecho(O, A, dist_m(*O, *A)),
        bus(DEMO_LINES[0], A, B, 7, 4, "Ponto demo A", "Ponto demo B"),
        _walk_trecho(B, D, dist_m(*B, *D))]}
    baldeacao = {"trechos": [
        _walk_trecho(O, A, dist_m(*O, *A)),
        bus(DEMO_LINES[0], A, T1, 4, 3, "Ponto demo A", "Baldeação demo"),
        _walk_trecho(T1, T2, dist_m(*T1, *T2)),
        bus(DEMO_LINES[1], T2, B, 5, 8, "Baldeação demo", "Ponto demo B"),
        _walk_trecho(B, D, dist_m(*B, *D))]}
    return {"demo": True, "opcoes": [_finish(direto), _finish(baldeacao)]}


# ----------------------------------------------------------------------------
# API
# ----------------------------------------------------------------------------
@app.get("/api/status")
async def status():
    return {"demo": DEMO, "center": SP_CENTER, "ors": bool(ORS_KEY), "osrm": OSRM}


@app.get("/api/debug")
async def debug():
    """Mostra o que a SPTrans responde para cada forma de acesso (sem revelar o token)."""
    info = {
        "demo": DEMO,
        "apilib_token_definido": bool(APILIB_TOKEN),
        "sptrans_token_definido": bool(LEGACY_TOKEN),
        "tamanho_token": len(APILIB_TOKEN or LEGACY_TOKEN),
        "caminho_ativo": _state["strategy"],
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
    """Ônibus num raio (metros) ao redor do ponto."""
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
    """Paradas num raio (metros). Descobre pelas linhas que passam por perto."""
    if DEMO:
        out = []
        for i, (dy, dx) in enumerate([(0.0012, 0.0008), (-0.0018, 0.0015), (0.0025, -0.001),
                                      (-0.002, -0.0022), (0.0032, 0.0028)]):
            s = {"cp": 300 + i, "nome": f"Parada demo {i + 1}", "end": "Rua de demonstração",
                 "lat": lat + dy, "lon": lon + dx}
            s["dist"] = round(dist_m(lat, lon, s["lat"], s["lon"]))
            out.append(s)
        return sorted(out, key=lambda s: s["dist"])

    pos = await sptrans("/Posicao", ttl=10)
    near = lines_near(pos.get("l", []), lat, lon, 1000)
    cls = [cl for cl, _ in sorted(near.items(), key=lambda kv: kv[1][0])[:8]]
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
        return [l for l in DEMO_LINES
                if ql in l["letreiro"].lower() or ql in l["ts"].lower() or ql in l["tp"].lower()]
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
    """Tela da linha: ônibus em circulação, paradas em ordem e próximas chegadas."""
    if DEMO:
        return demo_line_detail(label)
    stops = await stops_of_line(cl)
    buses_data, prev_data = await asyncio.gather(
        sptrans("/Posicao/Linha", {"codigoLinha": cl}, ttl=8),
        sptrans("/Previsao/Linha", {"codigoLinha": cl}, ttl=10),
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
    }


@app.get("/api/linha/{cl}/trajeto")
async def trajeto(cl: int, label: str = ""):
    """Traçado da linha pelas ruas, em trechos entre paradas consecutivas."""
    if DEMO:
        st = demo_line_detail(label)["stops"]
        return {"demo": True,
                "segs": [[[a["lat"], a["lon"]], [b["lat"], b["lon"]]] for a, b in zip(st, st[1:])]}
    sh = await line_shape(cl)
    return {"demo": False, "segs": sh["segs"]}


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
        return {"demo": True, "agora": agora_hhmm(), "linhas": demo_prevision(cp)}
    data = await sptrans("/Previsao/Parada", {"codigoParada": cp}, ttl=15)
    p = data.get("p") or {}
    out = []
    for l in p.get("l", []):
        horarios = [v.get("t") for v in l.get("vs", []) if v.get("t")]
        out.append({"cl": l.get("cl"), "linha": l.get("c", ""), "destino": l.get("lt0", ""),
                    "previsoes": horarios[:3]})
    out.sort(key=lambda x: x["previsoes"][0] if x["previsoes"] else "99:99")
    return {"demo": False, "hr": data.get("hr"), "agora": agora_hhmm(), "linhas": out}


@app.get("/api/geocode")
async def geocode(q: str = Query(..., min_length=3, max_length=120)):
    """Endereço -> coordenadas (OpenStreetMap/Nominatim), restrito a São Paulo."""
    if DEMO:
        ql = q.lower()
        return [p for p in DEMO_PLACES if ql in p["nome"].lower()] or DEMO_PLACES[:1]
    key = q.lower().strip()
    if key in _geo_cache:
        return _geo_cache[key]
    termo = q if "paulo" in key else f"{q}, São Paulo"
    try:
        r = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": termo, "format": "json", "limit": 5, "countrycodes": "br",
                    "viewbox": "-46.95,-23.35,-46.35,-23.85", "bounded": 1, "accept-language": "pt-BR"},
            headers={**UA, "Accept-Language": "pt-BR"},
        )
        arr = r.json()
    except Exception:
        raise HTTPException(502, "Não consegui localizar o endereço agora. Tente de novo.")
    out = [{"nome": x.get("display_name", ""), "lat": float(x["lat"]), "lon": float(x["lon"])}
           for x in arr[:5]]
    _geo_cache[key] = out
    return out


@app.get("/api/planejar")
async def planejar_ep(olat: float, olon: float, dlat: float, dlon: float):
    if DEMO:
        return demo_plan(olat, olon, dlat, dlon)
    return await planejar(olat, olon, dlat, dlon)


@app.get("/api/pe")
async def caminhada(lat1: float, lon1: float, lat2: float, lon2: float):
    """Trecho a pé: pelas ruas (se houver ORS_API_KEY) ou em linha reta."""
    reta = [[lat1, lon1], [lat2, lon2]]
    if not ORS_KEY:
        return {"pts": reta, "real": False}
    try:
        r = await client.post(
            "https://api.openrouteservice.org/v2/directions/foot-walking/geojson",
            json={"coordinates": [[lon1, lat1], [lon2, lat2]]},
            headers={"Authorization": ORS_KEY, "Content-Type": "application/json"},
            timeout=15,
        )
        coords = r.json()["features"][0]["geometry"]["coordinates"]
        return {"pts": [[c[1], c[0]] for c in coords], "real": True}
    except Exception:
        return {"pts": reta, "real": False}


# ----------------------------------------------------------------------------
# PWA (site instalável)
# ----------------------------------------------------------------------------
@app.get("/manifest.json")
async def manifest():
    return JSONResponse({
        "name": "BusSP",
        "short_name": "BusSP",
        "description": "Ônibus de São Paulo em tempo real",
        "lang": "pt-BR",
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
self.addEventListener('install', e => { self.skipWaiting(); e.waitUntil(caches.open(CACHE).then(c => c.add('/')).catch(() => {})); });
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.pathname.startsWith('/api/')) return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request).then(r => r || caches.match('/'))));
});
self.addEventListener('notificationclick', e => { e.notification.close(); e.waitUntil(self.clients.openWindow('/')); });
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
  :root { --ink:#0b0d10; --panel:#14181d; --panel2:#1b2127; --line:#2a3139; --text:#e8eaed; --mut:#8b94a0;
          --amber:#ffb000; --blue:#4da3ff; --red:#ff7a6b; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { height:100%; margin:0; background:var(--ink); color:var(--text); font:400 16px/1.35 'Barlow', system-ui, sans-serif; overflow:hidden; }
  button { font-family:inherit; cursor:pointer; color:inherit; }
  button:focus-visible, input:focus-visible { outline:2px solid var(--amber); outline-offset:2px; }

  #map { position:fixed; inset:0; background:var(--ink); }
  .leaflet-container { background:var(--ink); font-family:inherit; }
  .leaflet-popup-content-wrapper, .leaflet-popup-tip { background:var(--panel); color:var(--text); border:1px solid var(--line); }
  .leaflet-popup-content { margin:10px 14px; line-height:1.4; }

  #top { position:fixed; z-index:1000; top:calc(10px + env(safe-area-inset-top)); left:10px; right:10px; }
  #searchbar { display:flex; align-items:center; gap:8px; height:52px; padding:0 6px 0 14px; background:rgba(20,24,29,.94);
               -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); border:1px solid var(--line); border-radius:16px; box-shadow:0 8px 28px rgba(0,0,0,.45); }
  #searchbar:focus-within { border-color:var(--amber); }
  #searchbar > svg { flex:none; color:var(--mut); }
  #q { flex:1; min-width:0; background:none; border:0; outline:0; color:var(--text); font:500 17px 'Barlow', sans-serif; }
  #q::placeholder { color:var(--mut); }
  .ibtn { flex:none; width:40px; height:40px; border:0; border-radius:12px; background:none; color:var(--mut); display:grid; place-items:center; }
  #clear { display:none; font-size:22px; }
  #planBtn { background:var(--panel2); color:var(--amber); border:1px solid var(--line); }
  #demo { display:none; margin-top:8px; width:max-content; max-width:100%; background:var(--amber); color:#000; font-weight:600; font-size:13px; border-radius:20px; padding:4px 12px; }
  #results { display:none; margin-top:8px; max-height:52vh; overflow:auto; background:rgba(20,24,29,.97); border:1px solid var(--line); border-radius:16px; box-shadow:0 12px 32px rgba(0,0,0,.5); }

  #zoomBox { position:fixed; z-index:900; right:10px; top:calc(84px + env(safe-area-inset-top)); display:flex; flex-direction:column; overflow:hidden;
             border:1px solid var(--line); border-radius:14px; background:var(--panel); box-shadow:0 6px 18px rgba(0,0,0,.45); }
  #zoomBox button { width:44px; height:44px; border:0; background:none; font:500 24px/1 'Barlow', sans-serif; }
  #zoomBox button + button { border-top:1px solid var(--line); }

  #toast { position:fixed; z-index:1100; left:50%; top:calc(78px + env(safe-area-inset-top)); transform:translate(-50%,-8px); opacity:0; pointer-events:none;
           background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:12px; padding:9px 14px; font-weight:600; max-width:calc(100% - 40px); text-align:center; transition:opacity .25s, transform .25s; }
  #toast.show { opacity:1; transform:translate(-50%,0); }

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
           background:rgba(20,24,29,.95); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); border:1px solid var(--line); border-radius:22px; box-shadow:0 -4px 30px rgba(0,0,0,.5); }
  #sheetBody { overflow:auto; min-height:0; padding:16px 16px 8px; overscroll-behavior:contain; }
  #sheetBody > :first-child { margin-top:0; }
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
  .leds { display:flex; flex-wrap:wrap; gap:8px; padding-bottom:4px; }
  .led { display:inline-flex; align-items:center; gap:8px; padding:5px 10px; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:10px; font:700 21px/1.2 'Barlow Condensed', sans-serif; box-shadow:0 0 12px rgba(255,176,0,.12); }
  .led .n { font:600 12px/1.5 'Barlow', sans-serif; color:#000; background:var(--amber); border-radius:9px; padding:0 6px; min-width:18px; text-align:center; }
  .chipstop { display:inline-flex; align-items:center; gap:2px; max-width:100%; padding:7px 12px 7px 4px; background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:12px; font:500 15px 'Barlow', sans-serif; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

  .pv { display:flex; flex-wrap:wrap; align-items:center; gap:10px; padding:10px 0; border-bottom:1px solid var(--line); }
  .pv:last-child { border-bottom:0; }
  .pv .d { flex:1; min-width:80px; color:var(--mut); font-size:14px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .times { display:flex; gap:6px; flex:none; }
  .time { font:700 18px/1.2 'Barlow Condensed', sans-serif; color:var(--amber); background:#1d1600; border-radius:7px; padding:1px 8px; }
  .thr { display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:6px; color:var(--mut); font-size:13px; }
  .chip { padding:5px 10px; border-radius:20px; border:1px solid var(--line); background:var(--panel2); color:var(--text); font-size:13px; }
  .chip.on { border-color:var(--amber); color:var(--amber); background:#1d1600; }
  .bell { flex:none; width:36px; height:36px; border-radius:11px; border:1px solid var(--line); background:var(--panel2); color:var(--mut); display:grid; place-items:center; }
  .bell.on { color:var(--amber); border-color:#5a4000; background:#1d1600; }

  .alert { display:flex; align-items:center; gap:10px; padding:9px 0; border-bottom:1px solid var(--line); }
  .alert .t { flex:1; min-width:0; display:flex; flex-direction:column; }
  .alert .t b { font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .alert .t span { color:var(--mut); font-size:13px; }
  .x { flex:none; width:34px; height:34px; border:0; background:none; color:var(--mut); font-size:22px; }

  .fld { display:flex; align-items:center; gap:8px; background:var(--panel2); border:1px solid var(--line); border-radius:14px; padding:4px 4px 4px 12px; margin-bottom:8px; }
  .fld:focus-within { border-color:var(--amber); }
  .fld input { flex:1; min-width:0; background:none; border:0; outline:0; color:var(--text); font:500 16px 'Barlow', sans-serif; padding:8px 0; }
  .fld input::placeholder { color:var(--mut); }
  .dot { flex:none; width:12px; height:12px; border-radius:50%; }
  .dot.o { background:var(--blue); box-shadow:0 0 0 3px rgba(77,163,255,.25); }
  .dot.d { background:var(--red); box-shadow:0 0 0 3px rgba(255,122,107,.25); }
  .mini { flex:none; width:36px; height:36px; border-radius:10px; border:1px solid var(--line); background:var(--panel); display:grid; place-items:center; color:var(--text); }
  .cta { width:100%; height:46px; border:0; border-radius:14px; background:var(--amber); color:#000; font:600 16px 'Barlow', sans-serif; margin:4px 0 12px; }
  .hint { background:#1d1600; color:var(--amber); border-radius:12px; padding:8px 12px; font-size:14px; margin-bottom:8px; }

  .opt { display:block; width:100%; text-align:left; padding:12px; margin-bottom:8px; background:var(--panel2); border:1px solid var(--line); border-radius:14px; color:var(--text); }
  .opt:active { background:#232a32; }
  .opt-top { display:flex; justify-content:space-between; align-items:baseline; gap:8px; }
  .opt-top b { font:700 24px/1.1 'Barlow Condensed', sans-serif; color:var(--amber); }
  .opt-top span { font-size:13px; color:var(--mut); }
  .opt-legs { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin:8px 0 4px; }
  .arr { color:var(--mut); }
  .opt-sub { font-size:13px; color:var(--mut); }
  .leg { display:flex; align-items:center; gap:12px; width:100%; padding:11px 12px; margin-bottom:8px; background:var(--panel2); border:1px solid var(--line); border-radius:14px; text-align:left; color:var(--text); }
  .leg.walk { border-style:dashed; background:transparent; color:var(--mut); }
  .leg .t { flex:1; min-width:0; display:flex; flex-direction:column; gap:2px; }
  .leg .t b { font-weight:600; }
  .leg .t span { font-size:14px; color:var(--mut); }
  .leg .ic { flex:none; color:var(--mut); }
  .leg .go { flex:none; color:var(--amber); font-size:14px; font-weight:600; }
  .foot2 { font-size:12px; color:#5d6670; margin:6px 2px 0; }

  .msg { color:var(--mut); padding:6px 2px 12px; font-size:15px; }
  .err { padding:2px 2px 12px; }
  .err b { display:block; color:var(--red); font-weight:600; }
  .err span { display:block; margin-top:4px; color:var(--mut); font-size:13px; word-break:break-word; }

  .bus { position:absolute; transform:translate(-50%,-50%); background:#000; border:1.5px solid var(--amber); color:var(--amber); border-radius:7px; padding:0 6px;
         font:700 14px/1.35 'Barlow Condensed', sans-serif; white-space:nowrap; box-shadow:0 0 10px rgba(255,176,0,.35); }
  body.zlow .bus { width:9px; height:9px; padding:0; border:0; border-radius:50%; background:var(--amber); }
  body.zlow .bus span { display:none; }
  .stop { position:absolute; width:18px; height:18px; margin:-9px 0 0 -9px; border-radius:50%; background:var(--amber); border:3px solid #fff; box-shadow:0 0 0 6px rgba(255,176,0,.25); }
  .stop.end { background:var(--red); box-shadow:0 0 0 6px rgba(255,122,107,.25); }
  .dotm { width:16px; height:16px; margin:-8px 0 0 -8px; border-radius:50%; border:3px solid #fff; box-shadow:0 2px 8px rgba(0,0,0,.5); }
  .dotm.o { background:var(--blue); }
  .dotm.d { background:var(--red); }
  .me { position:absolute; width:18px; height:18px; margin:-9px 0 0 -9px; border-radius:50%; background:var(--blue); border:3px solid #fff; animation:pulse 2s infinite; }
  @keyframes pulse { 0% { box-shadow:0 0 0 0 rgba(77,163,255,.6); } 100% { box-shadow:0 0 0 18px rgba(77,163,255,0); } }
  @media (prefers-reduced-motion: reduce) { .me { animation:none; } }
  .leaflet-tile-pane {
  filter: invert(1) hue-rotate(180deg) brightness(.95) contrast(.9);
}
</style>
</head>
<body>
<div id="map"></div>

<div id="zoomBox">
  <button id="zin" aria-label="Aproximar">+</button>
  <button id="zout" aria-label="Afastar">&minus;</button>
</div>

<div id="top">
  <div id="searchbar">
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>
    <input id="q" type="search" placeholder="Linha ou parada" autocomplete="off" enterkeyhint="search">
    <button id="clear" class="ibtn" aria-label="Limpar busca">&times;</button>
    <button id="planBtn" class="ibtn" aria-label="Planejar trajeto" title="Planejar trajeto"></button>
  </div>
  <div id="demo">Modo demonstração: dados fictícios</div>
  <div id="results"></div>
</div>

<div id="toast" role="status"></div>

<div id="sheet">
  <button id="loc" aria-label="Minha localização"></button>
  <div id="sheetBody"></div>
  <div class="foot">Ônibus: SPTrans Olho Vivo · Mapa: OpenStreetMap contributeurs  · Ruas: OSRM</div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
<script>
/* ============================ utilidades ============================ */
const $ = s => document.querySelector(s);
const enc = encodeURIComponent;
const sheet = $('#sheetBody');
const SP = [-23.5505, -46.6333];
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const short = l => String(l || '').split('-')[0];
const errHtml = msg => '<div class="err"><b>Não consegui atualizar agora.</b><span>' + esc(msg) + '</span></div>';

const ICON = {
  back: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>',
  star: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M12 3.5l2.6 5.4 5.9.8-4.3 4.1 1 5.9L12 17l-5.2 2.7 1-5.9-4.3-4.1 5.9-.8z"/></svg>',
  bell: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/></svg>',
  pin: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/></svg>',
  map: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M9 4L3 6v14l6-2 6 2 6-2V4l-6 2z"/><path d="M9 4v14M15 6v14"/></svg>',
  walk: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="2"/><path d="M9 22l1-7-2-3 3-3 3 3 2 1"/></svg>',
  route: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="19" r="2.5"/><circle cx="18" cy="5" r="2.5"/><path d="M8.5 19H14a3.5 3.5 0 0 0 0-7h-4a3.5 3.5 0 0 1 0-7h5.5"/></svg>'
};
const BACK = '<button class="back" id="back" aria-label="Voltar">' + ICON.back + '</button>';

const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} }
};
const favs = () => store.get('bussp:fav', []);
const favKey = f => f.t + ':' + (f.t === 'line' ? f.cl : f.cp);
function toggleFav(f) {
  const a = favs(), i = a.findIndex(x => favKey(x) === favKey(f));
  if (i >= 0) a.splice(i, 1); else a.unshift(f);
  store.set('bussp:fav', a.slice(0, 20));
  return i < 0;
}
const isFav = f => favs().some(x => favKey(x) === favKey(f));
function starBtn(f) {
  const on = isFav(f);
  return '<button class="star' + (on ? ' on' : '') + '" id="star" aria-label="Favoritar" aria-pressed="' + on + '">' + ICON.star + '</button>';
}
function bindStar(f) {
  const b = $('#star');
  if (b) b.onclick = () => { const on = toggleFav(f); b.classList.toggle('on', on); b.setAttribute('aria-pressed', on); };
}
function bindHead(f, back) { $('#back').onclick = back; bindStar(f); }

const alerts = () => store.get('bussp:alerts', []).filter(a => Date.now() - (a.created || 0) < 6 * 3600e3);
const saveAlerts = a => store.set('bussp:alerts', a.slice(0, 20));

async function api(path) {
  let r;
  try { r = await fetch(path); } catch (e) { throw new Error('Sem conexão com o BusSP.'); }
  if (!r.ok) {
    let m = 'Erro ' + r.status;
    try { const j = await r.json(); if (typeof j.detail === 'string') m = j.detail; } catch (e) {}
    throw new Error(m);
  }
  return r.json();
}

function minsAte(hhmm, ref) {
  const [h, m] = hhmm.split(':').map(Number), [h2, m2] = ref.split(':').map(Number);
  let d = (h * 60 + m) - (h2 * 60 + m2);
  if (d < -720) d += 1440;
  return d;
}

let toastT;
function toast(msg, ms = 2600) {
  const t = $('#toast');
  t.textContent = msg; t.classList.add('show');
  clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove('show'), ms);
}

function beep() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext, ctx = new AC();
    [0, 0.3].forEach(t => {
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.frequency.value = 880;
      g.gain.setValueAtTime(0.18, ctx.currentTime + t);
      g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + t + 0.25);
      o.connect(g); g.connect(ctx.destination);
      o.start(ctx.currentTime + t); o.stop(ctx.currentTime + t + 0.27);
    });
  } catch (e) {}
}

async function notify(title, body) {
  toast(title + ': ' + body, 5000);
  beep();
  if (navigator.vibrate) navigator.vibrate([250, 120, 250]);
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  try {
    const reg = navigator.serviceWorker ? await navigator.serviceWorker.getRegistration() : null;
    if (reg) reg.showNotification(title, { body, tag: 'bussp-alerta', icon: '/icon.svg', renotify: true });
    else new Notification(title, { body });
  } catch (e) {}
}

function getMe() {
  return new Promise((ok, err) => {
    if (!navigator.geolocation) return err(new Error('Localização indisponível neste aparelho.'));
    navigator.geolocation.getCurrentPosition(
      p => ok([p.coords.latitude, p.coords.longitude]),
      () => err(new Error('Permita o acesso à localização para usar “minha localização”.')),
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 15000 });
  });
}

/* ============================ mapa ============================ */
const map = L.map('map', { zoomControl: false, attributionControl: false, minZoom: 11, maxZoom: 20 }).setView(SP, 16);
/*L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png', {
  subdomains: 'abcd', maxZoom: 20, maxNativeZoom: 19, detectRetina: true,
  attribution: '&copy; OpenStreetMap &copy; CARTO'
}).addTo(map);*/

const TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
const TILE_ATTR = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributeurs';
L.tileLayer(TILE_URL, {
  attribution: TILE_ATTR,
  maxZoom: 20,
  maxNativeZoom: 19,   // OSM s'arrête à 19 ; au-delà, Leaflet agrandit les tuiles
  detectRetina: false  // OSM n'a pas de tuiles @2x
}).addTo(map);

const LR = {
  route: L.layerGroup().addTo(map),
  near: L.layerGroup().addTo(map),
  stops: L.layerGroup().addTo(map),
  buses: L.layerGroup().addTo(map),
  plan: L.layerGroup().addTo(map)
};
let meMarker = null;

$('#zin').onclick = () => map.zoomIn();
$('#zout').onclick = () => map.zoomOut();
function syncZoom() { document.body.classList.toggle('zlow', map.getZoom() < 15); }
map.on('zoomend', syncZoom); syncZoom();

function clearMap() { Object.values(LR).forEach(l => l.clearLayers()); }
function sheetH() { return $('#sheet').offsetHeight; }
function fitTo(pts, maxZ = 17) {
  pts = pts.filter(p => Array.isArray(p) && p.length === 2);
  if (!pts.length) return;
  map.fitBounds(pts, { paddingTopLeft: [24, 96], paddingBottomRight: [24, sheetH() + 20], maxZoom: maxZ });
}
function centerOn(ll, z) {
  map.setView(ll, z, { animate: false });
  map.panBy([0, Math.round(sheetH() / 2)], { animate: false });
}
function setMe(ll) {
  S.me = ll;
  if (!meMarker) meMarker = L.marker(ll, { icon: L.divIcon({ className: '', iconSize: [0, 0], html: '<div class="me"></div>' }), interactive: false, zIndexOffset: 1000 }).addTo(map);
  else meMarker.setLatLng(ll);
}

const busIcon = b => L.divIcon({ className: '', iconSize: [0, 0], html: '<div class="bus"><span>' + esc(short(b.l)) + '</span></div>' });
function drawBuses(buses) {
  LR.buses.clearLayers();
  buses.forEach(b => {
    const m = L.marker([b.lat, b.lon], { icon: busIcon(b) });
    m.bindPopup('<b>' + esc(b.l) + '</b>' + (b.d ? '<br>' + esc(b.d) : '') + '<br>Veículo ' + esc(b.p) + (b.acess ? '<br>Acessível' : ''));
    m.addTo(LR.buses);
  });
}
function stopDot(s) {
  return L.circleMarker([s.lat, s.lon], { radius: 5, color: '#ffb000', weight: 2, fillColor: '#0b0d10', fillOpacity: 1 })
    .on('click', () => openStop(s));
}
function drawStops(stops) { LR.stops.clearLayers(); stops.forEach(s => stopDot(s).addTo(LR.stops)); }
function drawNearStops() {
  LR.near.clearLayers();
  if (S.mode.t !== 'near') return;
  S.nearStops.forEach(s => stopDot(s).addTo(LR.near));
}
function drawRoute(segs) {
  LR.route.clearLayers();
  const pts = segs.flat();
  if (pts.length < 2) return;
  L.polyline(pts, { color: '#000', weight: 8, opacity: 0.55, lineJoin: 'round' }).addTo(LR.route);
  L.polyline(pts, { color: '#ffb000', weight: 4, opacity: 0.95, lineJoin: 'round' }).addTo(LR.route);
}
function pinMarker(lat, lon, cls, layer, onclick) {
  const m = L.marker([lat, lon], { icon: L.divIcon({ className: '', iconSize: [0, 0], html: '<div class="' + cls + '"></div>' }) });
  if (onclick) m.on('click', onclick);
  return m.addTo(layer);
}

/* ============================ estado ============================ */
const S = {
  me: null,
  mode: { t: 'near' },
  near: null, nearErr: null, nearFail: 0, nearStops: [],
  stopsAt: 0, stopsPos: null,
  timer: null, thr: 5,
  plan: { o: null, d: null, txtO: '', txtD: '', pick: null, opts: null, motivo: '' }
};

/* ============================ tela inicial ============================ */
function center() { return S.me || [map.getCenter().lat, map.getCenter().lng]; }

function renderNear() {
  if (S.mode.t !== 'near') return;
  const keep = sheet.scrollTop;
  const fl = favs(), al = alerts(), d = S.near;
  let h = '';
  if (fl.length) {
    h += '<div class="lab">Favoritos</div><div class="leds">' + fl.map((f, i) => f.t === 'line'
      ? '<button class="led" data-f="' + i + '">' + esc(short(f.letreiro)) + '</button>'
      : '<button class="chipstop" data-f="' + i + '"><span class="pin"></span>' + esc(f.nome) + '</button>').join('') + '</div>';
  }
  if (al.length) {
    h += '<div class="lab">Alertas ativos</div>' + al.map((a, i) =>
      '<div class="alert"><span class="led-tag">' + esc(short(a.letreiro)) + '</span><div class="t"><b>' + esc(a.nome) + '</b><span>' +
      (a.eta == null ? 'aguardando previsão' : (a.eta <= 0 ? 'chegando agora' : 'previsto em ' + a.eta + ' min')) +
      ' · avisa até ' + a.min + ' min</span></div><button class="x" data-a="' + i + '" aria-label="Remover alerta">&times;</button></div>').join('');
  }
  let arr = [];
  if (!d) {
    h += S.nearErr ? errHtml(S.nearErr) : '<div class="msg">Carregando ônibus por perto…</div>';
  } else {
    const g = {};
    d.buses.forEach(b => {
      const x = g[b.l] || (g[b.l] = { l: b.l, cl: b.cl, d: b.d, n: 0, min: Infinity });
      x.n++;
      if ((b.dist || 0) < x.min) { x.min = b.dist || 0; x.cl = b.cl; x.d = b.d; }
    });
    arr = Object.values(g).sort((a, b) => a.min - b.min).slice(0, 14);
    h += '<div class="lab">Perto de você · ' + (d.buses.length ? d.buses.length + ' ônibus em 1 km' : 'nenhum ônibus em 1 km') + '</div>';
    h += arr.length
      ? '<div class="leds">' + arr.map((x, i) => '<button class="led" data-i="' + i + '" title="' + esc(x.d) + '">' + esc(short(x.l)) + '<span class="n">' + x.n + '</span></button>').join('') + '</div>'
      : '<div class="msg">Busque uma linha ou parada na barra de cima.</div>';
    if (S.nearStops.length) {
      h += '<div class="lab">Paradas perto</div>' + S.nearStops.slice(0, 6).map((s, i) =>
        '<div class="row" data-s="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(s.nome) + '</b><span>' + esc(s.end) +
        '</span></div><span class="dist">' + esc(s.dist) + ' m</span></div>').join('');
    }
  }
  sheet.innerHTML = h;
  sheet.scrollTop = keep;
  sheet.querySelectorAll('[data-f]').forEach(el => el.onclick = () => {
    const f = fl[+el.dataset.f];
    if (f.t === 'line') openLine(f); else openStop(f);
  });
  sheet.querySelectorAll('[data-i]').forEach(el => el.onclick = () => {
    const x = arr[+el.dataset.i];
    if (x.cl != null) openLine({ cl: x.cl, letreiro: x.l, ts: x.d });
  });
  sheet.querySelectorAll('[data-s]').forEach(el => el.onclick = () => openStop(S.nearStops[+el.dataset.s]));
  sheet.querySelectorAll('[data-a]').forEach(el => el.onclick = () => {
    const list = alerts(); list.splice(+el.dataset.a, 1); saveAlerts(list); renderNear();
  });
}

async function loadNearStops(force) {
  const c = center();
  const moved = S.stopsPos ? Math.hypot((c[0] - S.stopsPos[0]) * 111000, (c[1] - S.stopsPos[1]) * 102000) : 1e9;
  if (!force && Date.now() - S.stopsAt < 60000 && moved < 150) return;
  S.stopsAt = Date.now(); S.stopsPos = c;
  try { S.nearStops = await api('/api/paradas/perto?lat=' + c[0] + '&lon=' + c[1] + '&raio=400'); } catch (e) { return; }
  if (S.mode.t === 'near') { drawNearStops(); renderNear(); }
}

function backToNear() {
  S.plan.pick = null;
  S.mode = { t: 'near' };
  clearMap();
  if (S.near) drawBuses(S.near.buses);
  drawNearStops();
  renderNear();
  refresh(); startLoop();
}

/* ============================ tela da linha ============================ */
function openLine(l) {
  hideResults();
  const m = { t: 'line', cl: l.cl, label: l.letreiro, ok: false, fail: 0 };
  const destino = l.ts || l.tp || 'Linha';
  const fav = { t: 'line', cl: l.cl, letreiro: l.letreiro, tp: l.tp || '', ts: l.ts || '' };
  S.mode = m; clearMap();
  sheet.innerHTML = '<div class="head">' + BACK + '<span class="led-tag">' + esc(l.letreiro) + '</span><div class="grow"><div class="title">' +
    esc(destino) + '</div><div class="sub" id="linfo">Carregando…</div></div>' + starBtn(fav) + '</div><div id="lstops"></div>';
  bindHead(fav, backToNear);
  refresh(true); loadRoute(m); startLoop();
}

async function loadRoute(m) {
  try {
    const d = await api('/api/linha/' + m.cl + '/trajeto');
    if (S.mode === m) drawRoute(d.segs);
  } catch (e) {}
}

function renderLineStops(d) {
  const box = $('#lstops');
  if (!box) return;
  const withEta = d.stops.filter(s => s.eta && s.eta.length).sort((a, b) => a.eta[0].localeCompare(b.eta[0])).slice(0, 8);
  if (!withEta.length) {
    box.innerHTML = '<div class="msg">Sem previsão de chegada nas paradas agora. O trajeto aparece no mapa.</div>';
    return;
  }
  box.innerHTML = '<div class="lab">Próximas chegadas</div>' + withEta.map((s, i) =>
    '<div class="row" data-s="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(s.nome) + '</b><span>' + esc(s.end) +
    '</span></div><span class="times">' + s.eta.map(t => '<span class="time">' + esc(t) + '</span>').join('') + '</span></div>').join('');
  box.querySelectorAll('[data-s]').forEach(el => el.onclick = () => openStop(withEta[+el.dataset.s]));
}

/* ============================ tela da parada ============================ */
function openStop(s) {
  hideResults();
  const fav = { t: 'stop', cp: s.cp, nome: s.nome, end: s.end || '', lat: s.lat, lon: s.lon };
  const m = { t: 'stop', cp: s.cp, nome: s.nome, linhas: null };
  S.mode = m; clearMap();
  pinMarker(s.lat, s.lon, 'stop', LR.stops);
  centerOn([s.lat, s.lon], 18);
  sheet.innerHTML = '<div class="head">' + BACK + '<div class="grow"><div class="title">' + esc(s.nome) + '</div><div class="sub">' +
    esc(s.end || '') + '</div></div>' + starBtn(fav) + '</div><div id="prev"><div class="msg">Carregando previsões…</div></div>';
  bindHead(fav, backToNear);
  refresh(); startLoop();
}

function renderPrev(d) {
  const m = S.mode;
  if (m.t !== 'stop') return;
  m.linhas = d;
  const box = $('#prev');
  if (!box) return;
  if (!d.linhas.length) { box.innerHTML = '<div class="msg">Sem previsão de chegada nesta parada agora.</div>'; return; }
  const al = alerts();
  box.innerHTML = '<div class="thr"><span>Avisar quando faltar</span>' + [2, 5, 10].map(n =>
    '<button class="chip' + (S.thr === n ? ' on' : '') + '" data-thr="' + n + '">' + n + ' min</button>').join('') + '</div>' +
    d.linhas.map((l, i) => {
      const id = m.cp + ':' + l.cl + ':' + l.linha;
      const on = al.some(a => a.id === id);
      const times = l.previsoes.length ? l.previsoes.map(t => '<span class="time">' + esc(t) + '</span>').join('') : '<span class="d">sem previsão</span>';
      return '<div class="pv"><span class="led-tag">' + esc(l.linha) + '</span><span class="d">' + esc(l.destino) +
        '</span><span class="times">' + times + '</span><button class="bell' + (on ? ' on' : '') + '" data-b="' + i +
        '" aria-label="' + (on ? 'Remover alerta' : 'Avisar quando chegar') + '">' + ICON.bell + '</button></div>';
    }).join('');
  box.querySelectorAll('[data-thr]').forEach(b => b.onclick = () => { S.thr = +b.dataset.thr; renderPrev(d); });
  box.querySelectorAll('[data-b]').forEach(b => b.onclick = () => toggleAlert(d.linhas[+b.dataset.b], m));
}

function toggleAlert(l, m) {
  let list = alerts();
  const id = m.cp + ':' + l.cl + ':' + l.linha;
  if (list.some(a => a.id === id)) {
    list = list.filter(a => a.id !== id);
    toast('Alerta removido');
  } else {
    if ('Notification' in window && Notification.permission === 'default') Notification.requestPermission().catch(() => {});
    list.unshift({ id, cl: l.cl, letreiro: l.linha, destino: l.destino, cp: m.cp, nome: m.nome,
                   min: S.thr, last: 0, eta: null, created: Date.now() });
    toast('Aviso criado: ' + l.linha + ' quando faltar ' + S.thr + ' min');
  }
  saveAlerts(list);
  renderPrev(m.linhas);
}

async function checkAlerts() {
  const list = alerts();
  if (!list.length) return;
  const cps = [...new Set(list.map(a => a.cp))];
  const got = {};
  await Promise.all(cps.map(cp => api('/api/parada/' + cp + '/previsao').then(d => { got[cp] = d; }).catch(() => {})));
  let changed = false;
  list.forEach(a => {
    const d = got[a.cp];
    if (!d) return;
    const row = d.linhas.find(l => l.cl === a.cl);
    const mins = row ? row.previsoes.map(t => minsAte(t, d.agora)).filter(x => x >= -1) : [];
    const eta = mins.length ? Math.min(...mins) : null;
    if (a.eta !== eta) { a.eta = eta; changed = true; }
    if (eta != null && eta <= a.min && (!a.last || Date.now() - a.last > 10 * 60000)) {
      a.last = Date.now(); changed = true;
      notify('Ônibus chegando', a.letreiro + ' em ' + a.nome + ': ' + (eta <= 0 ? 'chegando agora' : 'em ' + eta + ' min'));
    }
  });
  if (changed) saveAlerts(list);
  if (S.mode.t === 'near') renderNear();
}

/* ============================ planejador ============================ */
function openPlan() {
  hideResults();
  const P = S.plan;
  S.mode = { t: 'plan' };
  clearMap();
  sheet.innerHTML = '<div class="head">' + BACK + '<div class="grow"><div class="title">Planejar trajeto</div>' +
    '<div class="sub">Ônibus, baldeações e ruas reais</div></div></div>' +
    '<div class="fld"><span class="dot o"></span><input id="pO" placeholder="De onde? (endereço)" autocomplete="off" value="' + esc(P.txtO) + '">' +
    '<button class="mini" id="pOme" aria-label="Usar minha localização" title="Minha localização">' + ICON.pin + '</button>' +
    '<button class="mini" id="pOmap" aria-label="Escolher origem no mapa" title="Escolher no mapa">' + ICON.map + '</button></div>' +
    '<div class="fld"><span class="dot d"></span><input id="pD" placeholder="Para onde? (endereço)" autocomplete="off" value="' + esc(P.txtD) + '">' +
    '<button class="mini" id="pDmap" aria-label="Escolher destino no mapa" title="Escolher no mapa">' + ICON.map + '</button></div>' +
    (P.pick ? '<div class="hint">Toque no mapa para escolher ' + (P.pick === 'o' ? 'a origem' : 'o destino') + '.</div>' : '') +
    '<button class="cta" id="pGo">Buscar trajetos</button><div id="pRes"></div>';
  $('#back').onclick = backToNear;
  $('#pO').oninput = e => { P.txtO = e.target.value; };
  $('#pD').oninput = e => { P.txtD = e.target.value; };
  $('#pOme').onclick = async () => {
    try {
      const ll = await getMe();
      setMe(ll);
      P.o = { lat: ll[0], lon: ll[1], label: 'Minha localização' };
      P.txtO = 'Minha localização';
      $('#pO').value = P.txtO;
    } catch (e) { toast(e.message, 4000); }
  };
  $('#pOmap').onclick = () => startPick('o');
  $('#pDmap').onclick = () => startPick('d');
  $('#pGo').onclick = planGo;
  renderOptions();
}

function startPick(w) {
  const P = S.plan;
  P.txtO = $('#pO').value; P.txtD = $('#pD').value;
  P.pick = w;
  openPlan();
  toast('Toque no mapa para escolher ' + (w === 'o' ? 'a origem' : 'o destino'), 3500);
}

map.on('click', e => {
  const w = S.plan.pick;
  if (!w) return;
  S.plan.pick = null;
  S.plan[w] = { lat: e.latlng.lat, lon: e.latlng.lng, label: 'Ponto no mapa' };
  S.plan[w === 'o' ? 'txtO' : 'txtD'] = 'Ponto no mapa';
  S.plan.opts = null;
  openPlan();
  toast('Ponto ' + (w === 'o' ? 'de origem' : 'de destino') + ' escolhido');
});

async function resolvePlace(txt, cur) {
  if (cur && cur.label === txt) return cur;
  const arr = await api('/api/geocode?q=' + enc(txt));
  if (!arr.length) throw new Error('Endereço não encontrado: "' + txt + '"');
  return { lat: arr[0].lat, lon: arr[0].lon, label: txt };
}

async function planGo() {
  const P = S.plan;
  const tO = ($('#pO').value || '').trim(), tD = ($('#pD').value || '').trim();
  if (!tO || !tD) { toast('Preencha a origem e o destino'); return; }
  const res = $('#pRes');
  res.innerHTML = '<div class="msg">Procurando endereços e ônibus…</div>';
  P.opts = null;
  try {
    P.o = await resolvePlace(tO, P.o);
    P.d = await resolvePlace(tD, P.d);
    P.txtO = tO; P.txtD = tD;
    const d = await api('/api/planejar?olat=' + P.o.lat + '&olon=' + P.o.lon + '&dlat=' + P.d.lat + '&dlon=' + P.d.lon);
    P.opts = d.opcoes; P.motivo = d.motivo || '';
    renderOptions();
  } catch (e) {
    res.innerHTML = errHtml(e.message);
  }
}

function renderOptions() {
  const res = $('#pRes');
  if (!res) return;
  const ops = S.plan.opts;
  if (!ops) { res.innerHTML = ''; return; }
  if (!ops.length) { res.innerHTML = '<div class="msg">' + esc(S.plan.motivo || 'Nenhum trajeto encontrado.') + '</div>'; return; }
  res.innerHTML = '<div class="lab">' + ops.length + ' opções · tempos estimados</div>' + ops.map((o, i) => {
    const buses = o.trechos.filter(t => t.tipo === 'onibus');
    const first = buses[0];
    const trocas = o.trocas ? (o.trocas > 1 ? o.trocas + ' baldeações' : '1 baldeação') : 'direto';
    return '<button class="opt" data-o="' + i + '"><div class="opt-top"><b>' + o.tempo + ' min</b><span>' + trocas + ' · ' + o.caminhada + ' m a pé</span></div>' +
      '<div class="opt-legs">' + buses.map(t => '<span class="led-tag">' + esc(short(t.letreiro)) + '</span>').join('<span class="arr">›</span>') + '</div>' +
      '<div class="opt-sub">Embarque em ' + esc(first.embarque.nome) + (first.espera != null ? ' · próximo em ' + first.espera + ' min' : '') + '</div></button>';
  }).join('');
  res.querySelectorAll('[data-o]').forEach(b => b.onclick = () => selectOption(+b.dataset.o));
}

function legHtml(t) {
  if (t.tipo === 'pe') {
    return '<div class="leg walk"><span class="ic">' + ICON.walk + '</span><div class="t"><b>Caminhe ' + t.m + ' m</b><span>cerca de ' + t.min + ' min</span></div></div>';
  }
  const prox = t.espera != null ? ' · próximo ' + (t.proximo ? esc(t.proximo) + ' (' + t.espera + ' min)' : 'em ' + t.espera + ' min') : '';
  return '<button class="leg bus" data-cl="' + t.cl + '" data-l="' + esc(t.letreiro) + '" data-d="' + esc(t.destino) + '">' +
    '<span class="led-tag">' + esc(t.letreiro) + '</span><div class="t"><b>Embarque: ' + esc(t.embarque.nome) + '</b>' +
    '<span>Rumo a ' + esc(t.destino) + ' · ' + t.paradas + ' paradas · ~' + t.min + ' min' + prox + '</span>' +
    '<span>Desça em: ' + esc(t.desembarque.nome) + '</span></div><span class="go">Linha ›</span></button>';
}

async function selectOption(idx) {
  const o = S.plan.opts && S.plan.opts[idx];
  if (!o) return;
  const m = { t: 'opt' };
  S.mode = m; clearMap();
  const sub = o.caminhada + ' m a pé' + (o.trocas ? ' · ' + o.trocas + (o.trocas > 1 ? ' baldeações' : ' baldeação') : ' · direto');
  sheet.innerHTML = '<div class="head">' + BACK + '<div class="grow"><div class="title">' + o.tempo + ' min</div><div class="sub">' + sub + '</div></div></div>' +
    o.trechos.map(legHtml).join('') + '<div class="foot2">Tempos estimados. As previsões podem mudar.</div>';
  $('#back').onclick = openPlan;
  sheet.querySelectorAll('.leg.bus').forEach(el => el.onclick = () =>
    openLine({ cl: +el.dataset.cl, letreiro: el.dataset.l, ts: el.dataset.d }));

  const pts = [];
  const a = o.trechos[0].de, b = o.trechos[o.trechos.length - 1].ate;
  pinMarker(a[0], a[1], 'dotm o', LR.plan);
  pinMarker(b[0], b[1], 'dotm d', LR.plan);
  const jobs = o.trechos.map(async t => {
    if (t.tipo === 'pe') {
      let w = { pts: [t.de, t.ate], real: false };
      try { w = await api('/api/pe?lat1=' + t.de[0] + '&lon1=' + t.de[1] + '&lat2=' + t.ate[0] + '&lon2=' + t.ate[1]); } catch (e) {}
      if (S.mode !== m) return;
      L.polyline(w.pts, { color: '#e8eaed', weight: 4, opacity: 0.9, dashArray: w.real ? null : '2 8', lineCap: 'round' }).addTo(LR.plan);
      pts.push(...w.pts);
    } else {
      if (S.mode !== m) return;
      L.polyline(t.geom, { color: '#000', weight: 8, opacity: 0.55 }).addTo(LR.plan);
      L.polyline(t.geom, { color: '#ffb000', weight: 5, opacity: 0.95 }).addTo(LR.plan);
      pts.push(...t.geom);
      pinMarker(t.embarque.lat, t.embarque.lon, 'stop', LR.plan, () => openStop(t.embarque));
      pinMarker(t.desembarque.lat, t.desembarque.lon, 'stop end', LR.plan, () => openStop(t.desembarque));
    }
  });
  await Promise.all(jobs);
  if (S.mode === m) fitTo(pts);
}

/* ============================ atualização ============================ */
async function refresh(fit) {
  const m = S.mode;
  try {
    if (m.t === 'near') {
      const c = center();
      const d = await api('/api/nearby?lat=' + c[0] + '&lon=' + c[1] + '&raio=1000');
      if (S.mode !== m) return;
      S.near = d; S.nearErr = null; S.nearFail = 0;
      drawBuses(d.buses); drawNearStops(); renderNear(); loadNearStops(false);
    } else if (m.t === 'line') {
      const d = await api('/api/linha/' + m.cl + '/detalhe?label=' + enc(m.label));
      if (S.mode !== m) return;
      m.ok = true; m.fail = 0;
      drawBuses(d.buses); drawStops(d.stops);
      if (fit) fitTo(d.buses.map(b => [b.lat, b.lon]).concat(d.stops.map(s => [s.lat, s.lon])));
      const el = $('#linfo');
      if (el) el.textContent = d.buses.length ? d.buses.length + ' ônibus circulando agora' : 'Nenhum ônibus circulando agora';
      renderLineStops(d);
    } else if (m.t === 'stop') {
      const d = await api('/api/parada/' + m.cp + '/previsao');
      if (S.mode !== m) return;
      renderPrev(d);
    }
  } catch (e) {
    if (S.mode !== m) return;
    if (m.t === 'near') {
      S.nearFail++;
      if (S.near && S.nearFail < 3) return;
      S.nearErr = e.message; renderNear();
    } else if (m.t === 'line') {
      if (m.ok && ++m.fail < 3) return;
      const el = $('#linfo'); if (el) el.textContent = e.message;
    } else if (m.t === 'stop') {
      if (m.linhas) return;
      const el = $('#prev'); if (el) el.innerHTML = errHtml(e.message);
    }
  }
}

function startLoop() {
  clearInterval(S.timer);
  S.timer = setInterval(() => { refresh(false); checkAlerts(); }, 15000);
}

/* ============================ busca ============================ */
const results = $('#results'), q = $('#q'), clearBtn = $('#clear');
let debounce, seq = 0;
function showResults(h) { results.innerHTML = h; results.style.display = 'block'; }
function hideResults() { results.style.display = 'none'; results.innerHTML = ''; q.blur(); }

async function search(text) {
  const my = ++seq;
  if (text.length < 2) { results.style.display = 'none'; return; }
  showResults('<div class="msg" style="padding:14px">Buscando…</div>');
  try {
    const [ls, ps] = await Promise.all([api('/api/linhas?q=' + enc(text)), api('/api/paradas?q=' + enc(text))]);
    if (my !== seq) return;
    let h = '';
    if (ls.length) {
      h += '<div class="sec">Linhas</div>' + ls.map((l, i) =>
        '<div class="row" data-l="' + i + '"><span class="led-tag">' + esc(l.letreiro) + '</span><div class="t"><b>' + esc(l.ts || l.tp) +
        '</b><span>' + esc(l.tp) + ' · ' + esc(l.ts) + '</span></div></div>').join('');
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
q.addEventListener('input', () => {
  clearBtn.style.display = q.value ? 'block' : 'none';
  clearTimeout(debounce);
  debounce = setTimeout(() => search(q.value.trim()), 350);
});
clearBtn.onclick = () => { q.value = ''; clearBtn.style.display = 'none'; seq++; results.style.display = 'none'; q.focus(); };
$('#planBtn').onclick = () => { hideResults(); openPlan(); };

/* ============================ localização ============================ */
async function locate(opts = {}) {
  try {
    const ll = await getMe();
    setMe(ll);
    if (S.mode.t === 'near') {
      centerOn(ll, 17);
      refresh(); loadNearStops(true);
    }
  } catch (e) {
    if (!opts.silent) toast(e.message, 4000);
  }
}
$('#loc').onclick = () => { if (S.mode.t !== 'near') backToNear(); locate(); };

/* ============================ início ============================ */
$('#planBtn').innerHTML = ICON.route;
$('#loc').innerHTML = ICON.pin;
api('/api/status').then(s => { if (s.demo) $('#demo').style.display = 'block'; }).catch(() => {});
backToNear();
checkAlerts();
locate({ silent: true });
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
</script>
</body>
</html>
"""
