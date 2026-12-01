"""
BusSP - ônibus de São Paulo em tempo real (MVP).

Um único arquivo: API (FastAPI) + site/PWA embutido.

Variáveis de ambiente (no Render > Environment):
  APILIB_TOKEN   token do portal oficial APILIB da Prefeitura (recomendado)
  SPTRANS_TOKEN  token do portal antigo da SPTrans (opcional)
Sem nenhum dos dois, o app roda em modo DEMO (dados fictícios).

Para ver por que a SPTrans está recusando o acesso, abra /api/debug no navegador.
"""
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
DEMO = not (APILIB_TOKEN or LEGACY_TOKEN)

GATEWAY_BASE = "https://gateway.apilib.prefeitura.sp.gov.br/sptrans/olhovivo/v2.1"
LEGACY_BASE = "https://api.olhovivo.sptrans.com.br/v2.1"

TZ = ZoneInfo("America/Sao_Paulo")
SP_CENTER = (-23.5505, -46.6333)

app = FastAPI(title="BusSP")
client = httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10), follow_redirects=True)
_cache: dict = {}
_state = {"strategy": None, "legacy_logged": False}

# Se só SPTRANS_TOKEN existir, tenta o modo antigo primeiro; com APILIB_TOKEN, o oficial primeiro.
ORDER = ["apilib", "legacy"] if APILIB_TOKEN else ["legacy", "apilib"]


# ----------------------------------------------------------------------------
# Acesso à API Olho Vivo (dois caminhos possíveis, detecta o que funciona)
# ----------------------------------------------------------------------------
class UpstreamError(Exception):
    pass


async def _get(strategy: str, path: str, params: dict | None):
    """Faz uma chamada e devolve o JSON, ou levanta UpstreamError com o motivo."""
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
                        raise UpstreamError(f"login recusado (HTTP {lr.status_code}, resposta: {lr.text.strip()[:40] or 'vazia'})")
                    _state["legacy_logged"] = True
                r = await client.get(f"{LEGACY_BASE}{path}", params=params)
                if r.status_code == 401 and attempt == 0:
                    _state["legacy_logged"] = False
                    continue
                break
    except httpx.HTTPError as e:
        raise UpstreamError(f"sem conexão ({type(e).__name__})")

    if r.status_code in (401, 403):
        raise UpstreamError(f"HTTP {r.status_code}, acesso negado (token recusado)")
    if r.status_code != 200:
        raise UpstreamError(f"HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise UpstreamError(f"resposta inesperada: {r.text.strip()[:60]!r}")


async def sptrans(path: str, params: dict | None = None, ttl: int = 0):
    params = params or {}
    key = (path, tuple(sorted(params.items())))
    now = time.time()
    hit = _cache.get(key)
    if ttl and hit and now - hit[0] < ttl:
        return hit[1]

    strategies = [_state["strategy"]] if _state["strategy"] else ORDER
    errors = []
    for s in strategies:
        try:
            data = await _get(s, path, params)
        except UpstreamError as e:
            errors.append(f"{s}: {e}")
            if _state["strategy"] == s:
                _state["strategy"] = None
            continue
        _state["strategy"] = s
        if ttl:
            if len(_cache) > 200:
                _cache.clear()
            _cache[key] = (now, data)
        return data
    raise HTTPException(502, " | ".join(errors))


def dist_m(lat1, lon1, lat2, lon2) -> float:
    """Distância aproximada em metros."""
    dy = (lat2 - lat1) * 111_320
    dx = (lon2 - lon1) * 111_320 * math.cos(math.radians(lat1))
    return math.hypot(dx, dy)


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
            "linha": line["letreiro"],
            "destino": line["ts"],
            "previsoes": [(now + timedelta(minutes=m)).strftime("%H:%M") for m in mins],
        })
    return linhas


# ----------------------------------------------------------------------------
# API
# ----------------------------------------------------------------------------
@app.get("/api/status")
async def status():
    return {"demo": DEMO, "center": SP_CENTER}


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
# PWA (site instalável)
# ----------------------------------------------------------------------------
@app.get("/manifest.json")
async def manifest():
    return JSONResponse({
        "name": "BusSP",
        "short_name": "BusSP",
        "description": "Ônibus de São Paulo em tempo real",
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
const CACHE = 'bussp-v2';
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
  :root { --ink:#0b0d10; --panel:#14181d; --panel2:#1b2127; --line:#2a3139; --text:#e8eaed; --mut:#8b94a0; --amber:#ffb000; --blue:#4da3ff; --red:#ff7a6b; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { height:100%; margin:0; background:var(--ink); color:var(--text); font:400 16px/1.35 'Barlow', system-ui, sans-serif; }
  button { font-family:inherit; cursor:pointer; }
  button:focus-visible, input:focus-visible { outline:2px solid var(--amber); outline-offset:2px; }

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
  #demo { display:none; margin-top:8px; width:max-content; max-width:100%; background:var(--amber); color:#000; font-weight:600; font-size:13px; border-radius:20px; padding:4px 12px; }
  #results { display:none; margin-top:8px; max-height:52vh; overflow:auto; background:rgba(20,24,29,.97); border:1px solid var(--line); border-radius:16px; box-shadow:0 12px 32px rgba(0,0,0,.5); }

  .sec { color:var(--mut); font-size:13px; font-weight:500; padding:12px 14px 4px; }
  .row { display:flex; align-items:center; gap:12px; padding:11px 14px; border-bottom:1px solid var(--line); cursor:pointer; }
  .row:last-child { border-bottom:0; }
  .row:active { background:var(--panel2); }
  .row .t { min-width:0; flex:1; }
  .row .t b { display:block; font-weight:600; }
  .row .t span { display:block; color:var(--mut); font-size:14px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .pin { flex:none; width:14px; height:14px; margin:0 6px; border-radius:50%; border:3px solid var(--amber); }

  .led-tag { flex:none; font:700 18px/1.3 'Barlow Condensed', sans-serif; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:7px; padding:0 8px; white-space:nowrap; text-shadow:0 0 6px rgba(255,176,0,.5); }

  #sheet { position:fixed; z-index:1000; left:10px; right:10px; bottom:calc(10px + env(safe-area-inset-bottom)); max-height:44vh; display:flex; flex-direction:column;
           background:rgba(20,24,29,.95); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); border:1px solid var(--line); border-radius:22px; box-shadow:0 -4px 30px rgba(0,0,0,.5); }
  #sheetBody { overflow:auto; padding:16px 16px 8px; }
  .foot { padding:0 16px 10px; font-size:11px; color:#5d6670; }
  #loc { position:absolute; right:4px; top:-58px; width:46px; height:46px; border-radius:50%; display:grid; place-items:center; background:var(--panel); border:1px solid var(--line); color:var(--text); box-shadow:0 6px 18px rgba(0,0,0,.45); }

  .head { display:flex; align-items:center; gap:12px; margin-bottom:12px; }
  .head > div { min-width:0; }
  .title { font-weight:600; font-size:20px; line-height:1.15; }
  .sub { color:var(--mut); font-size:14px; margin-top:2px; }
  .back { flex:none; width:38px; height:38px; border-radius:12px; display:grid; place-items:center; background:var(--panel2); border:1px solid var(--line); color:var(--text); }

  .leds { display:flex; flex-wrap:wrap; gap:8px; padding-bottom:8px; }
  .led { display:inline-flex; align-items:center; gap:8px; padding:5px 10px; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:10px; font:700 21px/1.2 'Barlow Condensed', sans-serif; box-shadow:0 0 12px rgba(255,176,0,.12); }
  .led .n { font:600 12px/1.5 'Barlow', sans-serif; color:#000; background:var(--amber); border-radius:9px; padding:0 6px; min-width:18px; text-align:center; }

  .pv { display:flex; align-items:center; gap:12px; padding:10px 0; border-bottom:1px solid var(--line); }
  .pv:last-child { border-bottom:0; }
  .pv .d { flex:1; min-width:0; color:var(--mut); font-size:14px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .times { display:flex; gap:6px; }
  .time { font:700 18px/1.2 'Barlow Condensed', sans-serif; color:var(--amber); background:#1d1600; border-radius:7px; padding:1px 8px; }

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
  <div id="demo">Modo demonstração: dados fictícios</div>
  <div id="results"></div>
</div>

<div id="sheet">
  <button id="loc" aria-label="Minha localização">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/></svg>
  </button>
  <div id="sheetBody"><div class="msg">Carregando ônibus por perto…</div></div>
  <div class="foot">&copy; OpenStreetMap contributors</div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
<script>
const $ = s => document.querySelector(s);
const sheet = $('#sheetBody');
let me = null, meMarker = null, timer = null;
let mode = { type: 'nearby' };               // nearby | line | stop
const busLayer = L.layerGroup(), stopLayer = L.layerGroup();

const map = L.map('map', { zoomControl: false, attributionControl: false }).setView([-23.5505, -46.6333], 15);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, className: 'tiles-dark' }).addTo(map);
busLayer.addTo(map); stopLayer.addTo(map);
function syncZoom() { document.body.classList.toggle('zlow', map.getZoom() < 15); }
map.on('zoomend', syncZoom); syncZoom();

function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
const short = l => String(l || '').split('-')[0];
const errHtml = msg => '<div class="err"><b>A SPTrans não respondeu.</b><span>' + esc(msg) + '</span></div>';

async function api(path) {
  let r;
  try { r = await fetch(path); } catch (e) { throw new Error('Sem conexão com o servidor do BusSP.'); }
  if (!r.ok) {
    let m = 'Erro ' + r.status;
    try { const j = await r.json(); if (j.detail) m = j.detail; } catch (e) {}
    throw new Error(m);
  }
  return r.json();
}

/* ---------- mapa ---------- */
function drawBuses(buses, fit) {
  busLayer.clearLayers();
  const pts = [];
  buses.forEach(b => {
    const icon = L.divIcon({ className: '', html: '<div class="bus"><span>' + esc(short(b.l)) + '</span></div>', iconSize: [0, 0] });
    const m = L.marker([b.lat, b.lon], { icon });
    m.bindPopup('<b>' + esc(b.l) + '</b>' + (b.d ? '<br>' + esc(b.d) : '') + '<br>Veículo ' + esc(b.p) + (b.acess ? '<br>Acessível' : ''));
    busLayer.addLayer(m);
    pts.push([b.lat, b.lon]);
  });
  if (fit && pts.length) map.fitBounds(pts, { padding: [50, 50], maxZoom: 16 });
}

/* ---------- painel inferior ---------- */
function renderNearby(d) {
  const g = {};
  d.buses.forEach(b => {
    if (!g[b.l]) g[b.l] = { l: b.l, cl: b.cl, d: b.d, n: 0, min: b.dist || 0 };
    g[b.l].n++;
    if ((b.dist || 0) < g[b.l].min) g[b.l].min = b.dist;
  });
  const arr = Object.values(g).sort((a, b) => a.min - b.min).slice(0, 14);
  let h = '<div class="head"><div><div class="title">Perto de você</div><div class="sub">' +
    (d.buses.length ? d.buses.length + ' ônibus em 1 km' : 'Nenhum ônibus em 1 km') + '</div></div></div>';
  if (arr.length) {
    h += '<div class="leds">' + arr.map((x, i) => '<button class="led" data-i="' + i + '">' + esc(short(x.l)) + '<span class="n">' + x.n + '</span></button>').join('') + '</div>';
  } else {
    h += '<div class="msg">Busque uma linha ou parada na barra de cima.</div>';
  }
  sheet.innerHTML = h;
  sheet.querySelectorAll('.led').forEach(el => el.onclick = () => {
    const x = arr[+el.dataset.i];
    if (x.cl) openLine({ cl: x.cl, letreiro: x.l, tp: '', ts: x.d || '' });
  });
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

const BACK = '<button class="back" id="back" aria-label="Voltar"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg></button>';

function openLine(l) {
  hideResults();
  mode = { type: 'line', cl: l.cl, label: l.letreiro };
  stopLayer.clearLayers();
  sheet.innerHTML = '<div class="head">' + BACK + '<span class="led-tag">' + esc(l.letreiro) + '</span><div><div class="title">' +
    esc(l.ts || l.tp || 'Linha') + '</div><div class="sub" id="linfo">Carregando…</div></div></div>';
  $('#back').onclick = backToNearby;
  refresh(true); startLoop();
}

function openStop(s) {
  hideResults();
  mode = { type: 'stop', cp: s.cp };
  busLayer.clearLayers(); stopLayer.clearLayers();
  L.marker([s.lat, s.lon], { icon: L.divIcon({ className: '', html: '<div class="stop"></div>', iconSize: [0, 0] }) }).addTo(stopLayer);
  map.setView([s.lat, s.lon], 17);
  sheet.innerHTML = '<div class="head">' + BACK + '<div><div class="title">' + esc(s.nome) + '</div><div class="sub">' + esc(s.end) +
    '</div></div></div><div id="prev"><div class="msg">Carregando previsões…</div></div>';
  $('#back').onclick = backToNearby;
  refresh(false); startLoop();
}

function backToNearby() {
  mode = { type: 'nearby' };
  stopLayer.clearLayers();
  sheet.innerHTML = '<div class="msg">Carregando ônibus por perto…</div>';
  refresh(false); startLoop();
}

/* ---------- atualização ---------- */
async function refresh(fit) {
  const m = mode;
  try {
    if (m.type === 'nearby') {
      const c = me ? { lat: me[0], lng: me[1] } : map.getCenter();
      const d = await api('/api/nearby?lat=' + c.lat + '&lon=' + c.lng + '&raio=1000');
      if (mode !== m) return;
      drawBuses(d.buses, false); renderNearby(d);
    } else if (m.type === 'line') {
      const d = await api('/api/linha/' + m.cl + '/onibus?label=' + encodeURIComponent(m.label));
      if (mode !== m) return;
      drawBuses(d.buses, fit);
      const el = $('#linfo');
      if (el) el.textContent = d.buses.length ? d.buses.length + ' ônibus circulando agora' : 'Nenhum ônibus circulando agora';
    } else {
      const d = await api('/api/parada/' + m.cp + '/previsao');
      if (mode !== m) return;
      renderPrevision(d.linhas);
    }
  } catch (e) {
    if (mode !== m) return;
    if (m.type === 'nearby') sheet.innerHTML = errHtml(e.message);
    else if (m.type === 'line') { const el = $('#linfo'); if (el) el.textContent = e.message; }
    else { const el = $('#prev'); if (el) el.innerHTML = errHtml(e.message); }
  }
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

/* ---------- localização ---------- */
function locate(initial) {
  if (!navigator.geolocation) return;
  navigator.geolocation.getCurrentPosition(pos => {
    me = [pos.coords.latitude, pos.coords.longitude];
    if (meMarker) map.removeLayer(meMarker);
    meMarker = L.marker(me, { icon: L.divIcon({ className: '', html: '<div class="me"></div>', iconSize: [0, 0] }), interactive: false }).addTo(map);
    map.setView(me, 16);
    if (mode.type === 'nearby') refresh(false);
  }, () => {}, { enableHighAccuracy: true, timeout: 10000 });
}
$('#loc').onclick = () => { if (mode.type !== 'nearby') backToNearby(); locate(false); };

api('/api/status').then(s => { if (s.demo) $('#demo').style.display = 'block'; }).catch(() => {});
refresh(false); startLoop(); locate(true);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
</script>
</body>
</html>
"""
