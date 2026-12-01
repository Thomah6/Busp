"""
BusSP - app de ônibus em tempo real para São Paulo (MVP).

Um único arquivo: API (FastAPI) + site/PWA embutido.
- Sem SPTRANS_TOKEN  -> modo DEMO (dados fictícios, só para testar a interface)
- Com SPTRANS_TOKEN  -> dados reais da API Olho Vivo da SPTrans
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

TOKEN = os.getenv("SPTRANS_TOKEN", "").strip()
BASE = "http://api.olhovivo.sptrans.com.br/v2.1"
DEMO = not TOKEN
TZ = ZoneInfo("America/Sao_Paulo")
SP_CENTER = (-23.5505, -46.6333)

app = FastAPI(title="BusSP")
client = httpx.AsyncClient(timeout=20)
_cache: dict = {}
_session = {"ok": False}


# ----------------------------------------------------------------------------
# Acesso à API Olho Vivo (com login automático e cache curto)
# ----------------------------------------------------------------------------
async def _login() -> bool:
    r = await client.post(f"{BASE}/Login/Autenticar", params={"token": TOKEN})
    _session["ok"] = r.status_code == 200 and r.text.strip().lower() == "true"
    return _session["ok"]


async def sptrans(path: str, params: dict | None = None, ttl: int = 0):
    params = params or {}
    key = (path, tuple(sorted(params.items())))
    now = time.time()
    hit = _cache.get(key)
    if ttl and hit and now - hit[0] < ttl:
        return hit[1]

    for _ in range(2):
        if not _session["ok"] and not await _login():
            raise HTTPException(502, "Token da SPTrans inválido ou sem resposta")
        try:
            r = await client.get(f"{BASE}{path}", params=params)
        except httpx.HTTPError:
            raise HTTPException(502, "SPTrans fora do ar, tente de novo")
        if r.status_code == 401:
            _session["ok"] = False
            continue
        r.raise_for_status()
        data = r.json()
        if ttl:
            if len(_cache) > 200:
                _cache.clear()
            _cache[key] = (now, data)
        return data
    raise HTTPException(502, "Não consegui autenticar na SPTrans")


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
            "d": line["ts"],
            "p": 10000 + i,
            "lat": lat + r.uniform(-0.007, 0.007) + math.sin(t / 50 + i) * 0.0006,
            "lon": lon + r.uniform(-0.007, 0.007) + math.cos(t / 50 + i) * 0.0006,
            "acess": bool(i % 2),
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


@app.get("/api/nearby")
async def nearby(lat: float, lon: float, raio: int = Query(1000, ge=100, le=5000)):
    """Ônibus num raio (metros) ao redor do ponto."""
    if DEMO:
        buses = demo_buses(lat, lon)
        return {"demo": True, "buses": buses}

    data = await sptrans("/Posicao", ttl=10)
    found = []
    for line in data.get("l", []):
        destino = line.get("lt0") or ""
        for v in line.get("vs", []):
            d = dist_m(lat, lon, v["py"], v["px"])
            if d <= raio:
                found.append({
                    "l": line.get("c", ""),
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
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}],
    })


@app.get("/icon.svg")
async def icon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<rect width="512" height="512" rx="110" fill="#0f172a"/>'
        '<rect x="96" y="120" width="320" height="230" rx="40" fill="#22c55e"/>'
        '<rect x="128" y="152" width="256" height="90" rx="14" fill="#0f172a"/>'
        '<circle cx="164" cy="378" r="30" fill="#e2e8f0"/><circle cx="348" cy="378" r="30" fill="#e2e8f0"/>'
        '<rect x="136" y="274" width="60" height="22" rx="8" fill="#0f172a"/>'
        '<rect x="316" y="274" width="60" height="22" rx="8" fill="#0f172a"/></svg>'
    )
    return Response(svg, media_type="image/svg+xml")


@app.get("/sw.js")
async def sw():
    js = """
const CACHE = 'bussp-v1';
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.add('/')).catch(()=>{})); self.skipWaiting(); });
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET' || new URL(e.request.url).pathname.startsWith('/api/')) return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request).then(r => r || caches.match('/'))));
});
"""
    return Response(js, media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})


@app.get("/", response_class=HTMLResponse)
async def home():
    return HTML


HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f172a">
<title>BusSP</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg">
<link rel="apple-touch-icon" href="/icon.svg">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css">
<style>
  :root { --bg:#0f172a; --card:#1e293b; --line:#334155; --txt:#e2e8f0; --mut:#94a3b8; --acc:#22c55e; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html,body { height:100%; margin:0; background:var(--bg); color:var(--txt); font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  #map { position:fixed; inset:0; z-index:0; }
  #demo { position:fixed; top:0; left:0; right:0; z-index:1000; background:#f59e0b; color:#111; text-align:center; font-size:12px; padding:5px 8px; display:none; }
  #sheet { position:fixed; left:0; right:0; bottom:0; z-index:1000; background:var(--bg); border-top-left-radius:18px; border-top-right-radius:18px;
           box-shadow:0 -6px 24px rgba(0,0,0,.4); max-height:56vh; display:flex; flex-direction:column; padding-bottom:env(safe-area-inset-bottom); }
  #grab { width:42px; height:4px; background:var(--line); border-radius:4px; margin:8px auto 4px; }
  #bar { display:flex; gap:8px; padding:6px 12px 10px; }
  #q { flex:1; background:var(--card); border:1px solid var(--line); color:var(--txt); border-radius:12px; padding:12px 14px; font-size:16px; outline:none; }
  #q:focus { border-color:var(--acc); }
  button { background:var(--card); color:var(--txt); border:1px solid var(--line); border-radius:12px; padding:0 14px; font-size:18px; }
  #content { overflow-y:auto; padding:0 12px 12px; }
  .sec { color:var(--mut); font-size:12px; text-transform:uppercase; letter-spacing:.06em; margin:10px 2px 6px; }
  .item { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:10px 12px; margin-bottom:8px; }
  .item:active { border-color:var(--acc); }
  .tag { display:inline-block; background:var(--acc); color:#052e16; font-weight:700; border-radius:7px; padding:1px 7px; margin-right:8px; font-size:14px; }
  .sub { color:var(--mut); font-size:13px; margin-top:3px; }
  .times { margin-top:6px; display:flex; gap:6px; flex-wrap:wrap; }
  .time { background:#0b3b22; color:#86efac; border-radius:8px; padding:2px 8px; font-weight:600; font-size:14px; }
  .chip { display:inline-flex; align-items:center; gap:6px; background:var(--card); border:1px solid var(--acc); border-radius:20px; padding:6px 12px; margin:2px 2px 8px 0; font-size:14px; }
  .msg { color:var(--mut); text-align:center; padding:14px 6px; font-size:14px; }
  .bus { background:var(--acc); color:#052e16; font-weight:700; font-size:11px; border:2px solid #052e16; border-radius:8px; padding:1px 4px; white-space:nowrap; transform:translate(-50%,-50%); position:absolute; }
  .leaflet-div-icon { background:none; border:none; }
</style>
</head>
<body>
<div id="demo">Modo demonstração: dados fictícios. Configure o token da SPTrans para ver ônibus reais.</div>
<div id="map"></div>
<div id="sheet">
  <div id="grab"></div>
  <div id="bar">
    <input id="q" type="search" placeholder="Linha (ex.: 8000) ou parada" autocomplete="off">
    <button id="loc" title="Minha localização">&#9737;</button>
  </div>
  <div id="content"><div class="msg">Mostrando ônibus perto de você. Busque uma linha ou parada acima.</div></div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
<script>
const $ = s => document.querySelector(s);
const content = $('#content');
let center = [-23.5505, -46.6333];
let me = null, meMarker = null;
let mode = { type: 'nearby' };      // nearby | line | stop
let busLayer = L.layerGroup();
let stopLayer = L.layerGroup();
let timer = null;

const map = L.map('map', { zoomControl: false }).setView(center, 15);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
  maxZoom: 19, attribution: '&copy; OpenStreetMap'
}).addTo(map);
busLayer.addTo(map); stopLayer.addTo(map);

function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
async function api(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error('Erro ' + r.status);
  return r.json();
}

function drawBuses(buses, fit) {
  busLayer.clearLayers();
  const pts = [];
  buses.forEach(b => {
    const icon = L.divIcon({ className: '', html: '<div class="bus">' + esc(b.l || '•') + '</div>', iconSize: [0, 0] });
    const m = L.marker([b.lat, b.lon], { icon });
    m.bindPopup('<b>' + esc(b.l) + '</b>' + (b.d ? '<br>→ ' + esc(b.d) : '') +
      '<br>Veículo ' + esc(b.p) + (b.acess ? '<br>♿ Acessível' : ''));
    busLayer.addLayer(m);
    pts.push([b.lat, b.lon]);
  });
  if (fit && pts.length) map.fitBounds(pts, { padding: [40, 40], maxZoom: 16 });
}

async function refresh(fit) {
  try {
    if (mode.type === 'nearby') {
      const c = me || map.getCenter();
      const lat = me ? me[0] : c.lat, lon = me ? me[1] : c.lng;
      const d = await api('/api/nearby?lat=' + lat + '&lon=' + lon + '&raio=1000');
      drawBuses(d.buses, false);
      if (!content.querySelector('.item, .chip')) {
        content.innerHTML = '<div class="msg">' + d.buses.length + ' ônibus num raio de 1 km. Busque uma linha ou parada acima.</div>';
      }
    } else if (mode.type === 'line') {
      const d = await api('/api/linha/' + mode.cl + '/onibus?label=' + encodeURIComponent(mode.label));
      drawBuses(d.buses, fit);
      $('#linfo').textContent = d.buses.length ? d.buses.length + ' ônibus em circulação agora' : 'Nenhum ônibus em circulação agora';
    } else if (mode.type === 'stop') {
      const d = await api('/api/parada/' + mode.cp + '/previsao');
      renderPrevision(d.linhas);
    }
  } catch (e) {
    if (mode.type === 'nearby' && !content.querySelector('.item')) content.innerHTML = '<div class="msg">Não consegui carregar agora. Tentando de novo...</div>';
  }
}

function startLoop() {
  clearInterval(timer);
  timer = setInterval(() => refresh(false), 15000);
}

function backToNearby() {
  mode = { type: 'nearby' };
  stopLayer.clearLayers();
  $('#q').value = '';
  content.innerHTML = '<div class="msg">Mostrando ônibus perto de você.</div>';
  refresh(false); startLoop();
}

function chip(text) {
  return '<div class="chip"><span>' + esc(text) + '</span><span id="back" style="color:#f87171;cursor:pointer">✕ voltar</span></div>';
}

function openLine(l) {
  mode = { type: 'line', cl: l.cl, label: l.letreiro };
  stopLayer.clearLayers();
  content.innerHTML = chip('Linha ' + l.letreiro) +
    '<div class="item"><span class="tag">' + esc(l.letreiro) + '</span>' + esc(l.tp) + ' ⇄ ' + esc(l.ts) +
    '<div class="sub" id="linfo">Carregando...</div></div>';
  $('#back').onclick = backToNearby;
  refresh(true); startLoop();
}

function renderPrevision(linhas) {
  const box = $('#prev');
  if (!box) return;
  if (!linhas.length) { box.innerHTML = '<div class="msg">Sem previsões para esta parada agora.</div>'; return; }
  box.innerHTML = linhas.map(l =>
    '<div class="item"><span class="tag">' + esc(l.linha) + '</span>' + esc(l.destino) +
    '<div class="times">' + (l.previsoes.length ? l.previsoes.map(t => '<span class="time">' + esc(t) + '</span>').join('') : '<span class="sub">sem previsão</span>') + '</div></div>'
  ).join('');
}

function openStop(s) {
  mode = { type: 'stop', cp: s.cp };
  busLayer.clearLayers(); stopLayer.clearLayers();
  L.circleMarker([s.lat, s.lon], { radius: 9, color: '#052e16', weight: 3, fillColor: '#22c55e', fillOpacity: 1 }).addTo(stopLayer);
  map.setView([s.lat, s.lon], 17);
  content.innerHTML = chip('Parada ' + s.nome) + '<div class="sub" style="margin:0 2px 8px">' + esc(s.end) + '</div><div id="prev"><div class="msg">Carregando previsões...</div></div>';
  $('#back').onclick = backToNearby;
  refresh(false); startLoop();
}

let searchSeq = 0;
async function search(q) {
  const seq = ++searchSeq;
  if (q.length < 2) { if (mode.type === 'nearby') content.innerHTML = '<div class="msg">Mostrando ônibus perto de você.</div>'; return; }
  content.innerHTML = '<div class="msg">Buscando...</div>';
  try {
    const [ls, ps] = await Promise.all([api('/api/linhas?q=' + encodeURIComponent(q)), api('/api/paradas?q=' + encodeURIComponent(q))]);
    if (seq !== searchSeq) return;
    let html = '';
    if (ls.length) {
      html += '<div class="sec">Linhas</div>';
      html += ls.map((l, i) => '<div class="item" data-l="' + i + '"><span class="tag">' + esc(l.letreiro) + '</span>' + esc(l.sl === 1 ? l.ts : l.tp) + '<div class="sub">' + esc(l.tp) + ' ⇄ ' + esc(l.ts) + '</div></div>').join('');
    }
    if (ps.length) {
      html += '<div class="sec">Paradas</div>';
      html += ps.map((p, i) => '<div class="item" data-p="' + i + '"><b>' + esc(p.nome) + '</b><div class="sub">' + esc(p.end) + '</div></div>').join('');
    }
    if (!html) html = '<div class="msg">Nada encontrado para "' + esc(q) + '".</div>';
    content.innerHTML = html;
    content.querySelectorAll('[data-l]').forEach(el => el.onclick = () => openLine(ls[+el.dataset.l]));
    content.querySelectorAll('[data-p]').forEach(el => el.onclick = () => openStop(ps[+el.dataset.p]));
  } catch (e) {
    content.innerHTML = '<div class="msg">Erro na busca. Tente de novo.</div>';
  }
}

let debounce;
$('#q').addEventListener('input', e => { clearTimeout(debounce); debounce = setTimeout(() => search(e.target.value.trim()), 350); });

function locate(initial) {
  if (!navigator.geolocation) { if (initial) { refresh(false); startLoop(); } return; }
  navigator.geolocation.getCurrentPosition(pos => {
    me = [pos.coords.latitude, pos.coords.longitude];
    if (meMarker) map.removeLayer(meMarker);
    meMarker = L.circleMarker(me, { radius: 8, color: '#fff', weight: 3, fillColor: '#3b82f6', fillOpacity: 1 }).addTo(map);
    map.setView(me, 16);
    if (mode.type === 'nearby') refresh(false);
  }, () => { if (initial) refresh(false); }, { enableHighAccuracy: true, timeout: 10000 });
  if (initial) startLoop();
}
$('#loc').onclick = () => { if (mode.type !== 'nearby') backToNearby(); locate(false); };

api('/api/status').then(s => { if (s.demo) $('#demo').style.display = 'block'; }).catch(() => {});
refresh(false);
locate(true);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
</script>
</body>
</html>
"""
