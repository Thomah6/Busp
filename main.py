"""
BusSP - ônibus de São Paulo em tempo real (produção).

Um único arquivo: API (FastAPI) + site/PWA embutido.
API Olho Vivo da SPTrans (https).
"""
import asyncio
import logging
import math
import os
import time

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response

log = logging.getLogger("uvicorn.error")

# Token no código (tem prioridade). Para usar a variável SPTRANS_TOKEN do Render,
# deixe TOKEN_FIXO = "".
TOKEN_FIXO = "9688c8a5ad7ba3ac193d55bcb4750927b3e96d81d4b44d90e8677cf480ca28fe"

TOKEN = (TOKEN_FIXO or os.getenv("SPTRANS_TOKEN", "")).strip().strip('"').strip("'").strip()
BASE = os.getenv("SPTRANS_BASE", "https://api.olhovivo.sptrans.com.br/v2.1").rstrip("/")
SP_CENTER = (-23.5505, -46.6333)

POS_TTL = 10          # segundos entre atualizações de /Posicao
STALE_MAX = 300       # usa dado antigo por até 5 min se a SPTrans cair

app = FastAPI(title="BusSP", docs_url=None, redoc_url=None)
client = httpx.AsyncClient(
    timeout=httpx.Timeout(25.0, connect=10.0),
    follow_redirects=True,
    headers={"User-Agent": "BusSP/1.0"},
)
_cache: dict = {}
_session = {"ok": False, "err": ""}
_login_lock = asyncio.Lock()
_pos_lock = asyncio.Lock()
_pos = {"ts": 0.0, "hr": None, "veic": []}

if not TOKEN:
    log.error("Token da SPTrans não definido: a API vai responder 503.")


# ----------------------------------------------------------------------------
# Acesso à API Olho Vivo
# ----------------------------------------------------------------------------
def need_token():
    if not TOKEN:
        raise HTTPException(503, "Servidor sem token da SPTrans")


async def _login() -> bool:
    try:
        r = await client.post(f"{BASE}/Login/Autenticar", params={"token": TOKEN})
    except httpx.HTTPError as e:
        _session.update(ok=False, err=f"Sem conexão com a SPTrans ({e.__class__.__name__})")
        log.error("Login SPTrans falhou: %r", e)
        return False

    body = r.text.strip()
    ok = r.status_code == 200 and body.lower() == "true"
    if ok:
        _session.update(ok=True, err="")
        log.info("Login SPTrans OK")
    else:
        _session.update(ok=False, err=f"Login recusado pela SPTrans (HTTP {r.status_code}: {body[:60]!r})")
        log.error("Login SPTrans recusado: %s %r", r.status_code, body[:200])
    return ok


async def _ensure_login():
    if _session["ok"]:
        return
    async with _login_lock:
        if not _session["ok"]:
            await _login()
    if not _session["ok"]:
        raise HTTPException(502, _session["err"] or "Token da SPTrans inválido")


async def _fetch(path: str, params: dict | None = None):
    """GET autenticado na SPTrans, com relogin e uma nova tentativa."""
    last = "SPTrans indisponível"
    for _ in range(2):
        await _ensure_login()
        try:
            r = await client.get(f"{BASE}{path}", params=params or {})
        except httpx.HTTPError as e:
            last = f"SPTrans fora do ar ({e.__class__.__name__})"
            log.error("Erro em %s: %r", path, e)
            continue
        if r.status_code in (401, 403):
            _session["ok"] = False
            last = "Sessão da SPTrans expirada"
            continue
        if r.status_code >= 400:
            log.error("SPTrans %s -> HTTP %s", path, r.status_code)
            raise HTTPException(502, f"SPTrans respondeu HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            log.error("Resposta inválida em %s: %r", path, r.text[:200])
            raise HTTPException(502, "Resposta inválida da SPTrans")
        if isinstance(data, dict) and "authorization has been denied" in str(data.get("Message", "")).lower():
            _session["ok"] = False
            last = "Sessão da SPTrans expirada"
            continue
        return data
    raise HTTPException(502, last)


async def sptrans(path: str, params: dict | None = None, ttl: int = 0):
    """Chamada com cache; se a SPTrans falhar, devolve o último dado conhecido."""
    params = params or {}
    key = (path, tuple(sorted(params.items())))
    now = time.time()
    hit = _cache.get(key)
    if ttl and hit and now - hit[0] < ttl:
        return hit[1]
    try:
        data = await _fetch(path, params)
    except HTTPException:
        if hit and now - hit[0] < STALE_MAX:
            return hit[1]
        raise
    if ttl:
        if len(_cache) > 300:
            _cache.clear()
        _cache[key] = (now, data)
    return data


async def get_positions() -> dict:
    """Posição de todos os ônibus (compacta e compartilhada entre usuários)."""
    if time.time() - _pos["ts"] < POS_TTL:
        return _pos
    async with _pos_lock:
        if time.time() - _pos["ts"] < POS_TTL:
            return _pos
        try:
            data = await _fetch("/Posicao")
        except HTTPException:
            if _pos["veic"] and time.time() - _pos["ts"] < STALE_MAX:
                return _pos
            raise
        veic = []
        for line in data.get("l", []):
            c = line.get("c", "")
            d = line.get("lt0") or ""
            for v in line.get("vs", []):
                veic.append((c, d, v.get("p"), bool(v.get("a")), v["py"], v["px"]))
        _pos.update(ts=time.time(), hr=data.get("hr"), veic=veic)
        return _pos


def dist_m(lat1, lon1, lat2, lon2) -> float:
    """Distância aproximada em metros."""
    dy = (lat2 - lat1) * 111_320
    dx = (lon2 - lon1) * 111_320 * math.cos(math.radians(lat1))
    return math.hypot(dx, dy)


# ----------------------------------------------------------------------------
# API
# ----------------------------------------------------------------------------
@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/status")
async def status():
    return {"configured": bool(TOKEN), "session": _session["ok"], "center": SP_CENTER}


@app.get("/api/debug")
async def debug():
    """Diagnóstico: IP de saída do servidor e teste de login."""
    info: dict = {"token_len": len(TOKEN), "base": BASE,
                  "token_inicio": TOKEN[:6], "token_fim": TOKEN[-6:]}
    try:
        r = await client.get("https://api.ipify.org", timeout=8)
        info["ip_servidor"] = r.text.strip()
    except Exception as e:
        info["ip_servidor"] = f"erro: {e.__class__.__name__}"
    if not TOKEN:
        info["erro"] = "Token não definido"
        return info
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{BASE}/Login/Autenticar", params={"token": TOKEN})
            res = {"status": r.status_code, "body": r.text[:120]}
            if r.text.strip().lower() == "true":
                r2 = await c.get(f"{BASE}/Linha/Buscar", params={"termosBusca": "8000"})
                res["linha_status"] = r2.status_code
                res["linha_amostra"] = r2.text[:150]
    except Exception as e:
        res = {"erro": repr(e)}
    info["login"] = res
    return info


@app.get("/api/nearby")
async def nearby(lat: float, lon: float, raio: int = Query(1000, ge=100, le=5000)):
    """Ônibus num raio (metros) ao redor do ponto."""
    need_token()
    pos = await get_positions()
    found = []
    for c, d, p, a, py, px in pos["veic"]:
        dist = dist_m(lat, lon, py, px)
        if dist <= raio:
            found.append({"l": c, "d": d, "p": p, "lat": py, "lon": px, "acess": a, "dist": round(dist)})
    found.sort(key=lambda b: b["dist"])
    return {"hr": pos["hr"], "buses": found[:150]}


@app.get("/api/linhas")
async def linhas(q: str = Query(..., min_length=2)):
    need_token()
    data = await sptrans("/Linha/Buscar", {"termosBusca": q}, ttl=300)
    out = []
    for l in data[:30]:
        try:
            letreiro = f'{l["lt"]}-{int(l["tl"]):02d}'
        except (KeyError, TypeError, ValueError):
            letreiro = str(l.get("lt", ""))
        out.append({
            "cl": l["cl"],
            "letreiro": letreiro,
            "sl": l.get("sl", 1),
            "tp": l.get("tp", ""),
            "ts": l.get("ts", ""),
        })
    return out


@app.get("/api/linha/{cl}/onibus")
async def onibus_da_linha(cl: int, label: str = ""):
    need_token()
    data = await sptrans("/Posicao/Linha", {"codigoLinha": cl}, ttl=8)
    return {
        "hr": data.get("hr"),
        "buses": [
            {"l": label, "p": v.get("p"), "lat": v["py"], "lon": v["px"], "acess": bool(v.get("a"))}
            for v in data.get("vs", [])
        ],
    }


@app.get("/api/paradas")
async def paradas(q: str = Query(..., min_length=2)):
    need_token()
    data = await sptrans("/Parada/Buscar", {"termosBusca": q}, ttl=300)
    return [
        {"cp": s["cp"], "nome": s.get("np", ""), "end": s.get("ed", ""), "lat": s["py"], "lon": s["px"]}
        for s in data[:30]
    ]


@app.get("/api/parada/{cp}/previsao")
async def previsao(cp: int):
    need_token()
    data = await sptrans("/Previsao/Parada", {"codigoParada": cp}, ttl=15)
    p = data.get("p") or {}
    out = []
    for l in p.get("l", []):
        horarios = [v.get("t") for v in l.get("vs", []) if v.get("t")]
        out.append({"linha": l.get("c", ""), "destino": l.get("lt0", ""), "previsoes": horarios[:3]})
    out.sort(key=lambda x: x["previsoes"][0] if x["previsoes"] else "99:99")
    return {"hr": data.get("hr"), "linhas": out}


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
const CACHE = 'bussp-v4';
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.add('/')).catch(()=>{})); self.skipWaiting(); });
self.addEventListener('activate', e => e.waitUntil(
  caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())
));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET' || new URL(e.request.url).pathname.startsWith('/api/')) return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request).then(r => r || caches.match('/'))));
});
"""
    return Response(js, media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})


@app.get("/teste", response_class=HTMLResponse)
async def teste():
    return TESTE


TESTE = """<!doctype html>
<meta name="viewport" content="width=device-width, initial-scale=1">
<body style="font-family:sans-serif;padding:16px">
<h3>Teste de login SPTrans (a partir do seu celular)</h3>
<form id="f" method="post">
  <input id="t" style="width:100%;padding:10px" placeholder="cole o token">
  <br><br>
  <button style="padding:10px 16px">Testar</button>
</form>
<script>
f.onsubmit = () => {
  f.action = 'https://api.olhovivo.sptrans.com.br/v2.1/Login/Autenticar?token=' + encodeURIComponent(t.value.trim());
};
</script>
"""


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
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
  #alert { position:fixed; top:0; left:0; right:0; z-index:1000; background:#b91c1c; color:#fff; text-align:center; font-size:12px; padding:5px 8px; display:none; }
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
  .msg.err { color:#fca5a5; }
  .bus { background:var(--acc); color:#052e16; font-weight:700; font-size:11px; border:2px solid #052e16; border-radius:8px; padding:1px 4px; white-space:nowrap; transform:translate(-50%,-50%); position:absolute; }
  .leaflet-div-icon { background:none; border:none; }
</style>
</head>
<body>
<div id="alert"></div>
<div id="map"></div>
<div id="sheet">
  <div id="grab"></div>
  <div id="bar">
    <input id="q" type="search" placeholder="Linha (ex.: 8000) ou parada" autocomplete="off">
    <button id="loc" title="Minha localização">&#9737;</button>
  </div>
  <div id="content"><div class="msg">Carregando ônibus perto de você...</div></div>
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
  if (!r.ok) {
    let msg = 'Erro ' + r.status;
    try { const j = await r.json(); if (j.detail) msg = j.detail; } catch (e) {}
    throw new Error(msg);
  }
  return r.json();
}

function drawBuses(buses, fit) {
  busLayer.clearLayers();
  const pts = [];
  buses.forEach(b => {
    const icon = L.divIcon({ className: '', html: '<div class="bus">' + esc(b.l || '•') + '</div>', iconSize: [0, 0] });
    const m = L.marker([b.lat, b.lon], { icon });
    m.bindPopup(
      '<b>' + esc(b.l) + '</b>' +
      (b.d ? '<br>→ ' + esc(b.d) : '') +
      '<br>Veículo ' + esc(b.p) +
      (b.acess ? '<br>♿ Acessível' : '')
    );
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
      const info = $('#linfo');
      if (info) info.textContent = d.buses.length ? d.buses.length + ' ônibus em circulação agora' : 'Nenhum ônibus em circulação agora';
    } else if (mode.type === 'stop') {
      const d = await api('/api/parada/' + mode.cp + '/previsao');
      renderPrevision(d.linhas);
    }
  } catch (e) {
    if (mode.type === 'nearby' && !content.querySelector('.item, .chip')) {
      content.innerHTML = '<div class="msg err">' + esc(e.message) + '<br>Tentando de novo...</div>';
    } else if (mode.type === 'line') {
      const info = $('#linfo'); if (info) info.textContent = e.message;
    } else if (mode.type === 'stop') {
      const box = $('#prev'); if (box) box.innerHTML = '<div class="msg err">' + esc(e.message) + '</div>';
    }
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
    if (seq !== searchSeq) return;
    content.innerHTML = '<div class="msg err">' + esc(e.message || 'Erro na busca. Tente de novo.') + '</div>';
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

api('/api/status').then(s => {
  if (!s.configured) {
    const a = $('#alert');
    a.textContent = 'Servidor sem token da SPTrans.';
    a.style.display = 'block';
  }
}).catch(() => {});
refresh(false);
locate(true);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
</script>
</body>
</html>
"""
