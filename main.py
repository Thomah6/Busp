Readme # BusSP Ônibus de São Paulo em tempo real. Mapa com ônibus perto de você, busca de linhas e
claude-sonnet-5-5-high
# BusSP: versão corrigida e mais completa

Vou ser direto: esta versão corrige os erros reais do seu código e acrescenta recursos úteis, mas não supera o Moovit sozinha. A seção "O que falta para superar o Moovit" no fim explica isso.

## Erros corrigidos

1. **Popup dos ônibus (JS quebrado).** No código que você colou, as strings do `bindPopup` têm quebras de linha reais, o que é erro de sintaxe e pode derrubar o script inteiro. Troquei por `<br>`.
2. **Modo demo removido**, como você pediu. Sem token aparece uma faixa vermelha.
3. **Sentido da linha errado.** O título usava sempre `ts`. Agora o destino depende de `sl`: sentido 1 vai para `ts`, sentido 2 vai para `tp`.
4. **Tela inicial.** Os ônibus eram agrupados por letreiro, misturando os dois sentidos, e o toque abria um sentido aleatório. Agora é agrupado por `cl` (sentido), e cada linha mostra o destino e a distância do ônibus mais perto.
5. **Horários em minutos.** Antes só mostrava "14:32". Agora mostra "4 min", calculado pelo horário de São Paulo. A ordenação por texto também falhava na virada da meia-noite ("00:05" vindo antes de "23:50"), e isso foi corrigido.
6. **Paradas.** Tocar numa linha abre a linha. Os ônibus que estão chegando aparecem no mapa.
7. **Tela da linha.** Mostra a parada mais perto de você, as próximas chegadas, a lista completa de paradas e o botão **⇄ outro sentido**.
8. **Mapa.** Os ônibus acompanham o centro do mapa: se você arrastar para outro bairro, ele atualiza.
9. **Botão voltar do Android** volta para a tela inicial em vez de fechar o app.
10. **Busca.** Se linhas ou paradas falharem, a outra parte ainda aparece (`allSettled`).
11. **Servidor.**
    - Uma única chamada à SPTrans quando o cache expira (antes, vários usuários disparavam várias).
    - Posições guardadas de forma compacta, para economizar memória no plano grátis.
    - Cache que não é apagado inteiro.
    - Gzip nas respostas.
    - Login único com trava.
    - Se as paradas da linha falharem, os ônibus ainda aparecem.
12. **PWA.**
    - Ícones PNG (o iPhone não aceita SVG como ícone).
    - Limpeza de caches antigos no service worker.
    - Pausa das atualizações quando a aba está em segundo plano, o que poupa bateria e servidor.
    - Horário da última atualização na tela.
    - Rota `/health`.

## main.py (completo)

`requirements.txt` não muda.

```python
"""
BusSP - ônibus de São Paulo em tempo real.

Um único arquivo: API (FastAPI) + site/PWA embutido.

Variáveis de ambiente (Render > Environment):
  APILIB_TOKEN   token do portal oficial APILIB da Prefeitura (recomendado)
  SPTRANS_TOKEN  token do portal antigo da SPTrans (opcional)

Diagnóstico: abra /api/debug no navegador.
"""
import asyncio
import math
import os
import struct
import time
import zlib
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response


def _clean(v: str) -> str:
    return (v or "").strip().strip('"').strip("'").strip()


APILIB_TOKEN = _clean(os.getenv("APILIB_TOKEN", ""))
LEGACY_TOKEN = _clean(os.getenv("SPTRANS_TOKEN", ""))
CONFIGURED = bool(APILIB_TOKEN or LEGACY_TOKEN)

GATEWAY_BASE = "https://gateway.apilib.prefeitura.sp.gov.br/sptrans/olhovivo/v2.1"
LEGACY_BASE = "https://api.olhovivo.sptrans.com.br/v2.1"

TZ = ZoneInfo("America/Sao_Paulo")
SP_CENTER = (-23.5505, -46.6333)

app = FastAPI(title="BusSP", docs_url=None, redoc_url=None)
app.add_middleware(GZipMiddleware, minimum_size=800)
client = httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10), follow_redirects=True,
                           headers={"User-Agent": "BusSP/2.0"})

_cache: dict = {}
_locks: dict = {}
_legacy_lock = asyncio.Lock()
_state = {"strategy": None, "legacy_logged": False}

# Com APILIB_TOKEN, o caminho oficial vai primeiro; senão, o antigo.
ORDER = ["apilib", "legacy"] if APILIB_TOKEN else ["legacy", "apilib"]


# ----------------------------------------------------------------------------
# Acesso à API Olho Vivo (dois caminhos possíveis, detecta o que funciona)
# ----------------------------------------------------------------------------
class UpstreamError(Exception):
    def __init__(self, msg: str, transient: bool = False):
        super().__init__(msg)
        self.transient = transient  # falha passageira: vale tentar de novo


async def _legacy_login(token: str):
    async with _legacy_lock:
        if _state["legacy_logged"]:
            return
        lr = await client.post(f"{LEGACY_BASE}/Login/Autenticar", params={"token": token})
        if lr.status_code != 200 or lr.text.strip().lower() != "true":
            raise UpstreamError(
                f"login recusado (HTTP {lr.status_code}, resposta: {lr.text.strip()[:40] or 'vazia'})")
        _state["legacy_logged"] = True


async def _get(strategy: str, path: str, params: dict | None):
    """Faz uma chamada e devolve o JSON, ou levanta UpstreamError com o motivo."""
    try:
        if strategy == "apilib":
            token = APILIB_TOKEN or LEGACY_TOKEN
            r = await client.get(f"{GATEWAY_BASE}{path}", params=params,
                                 headers={"Authorization": f"Bearer {token}"})
        else:
            token = LEGACY_TOKEN or APILIB_TOKEN
            r = None
            for attempt in range(2):
                if not _state["legacy_logged"]:
                    await _legacy_login(token)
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


async def _call(path: str, params: dict):
    if not CONFIGURED:
        raise HTTPException(503, "Servidor sem token da SPTrans (defina APILIB_TOKEN no Render)")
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
            return data
    raise HTTPException(502, " | ".join(errors))


def _store(key, data):
    _cache[key] = (time.time(), data)
    if len(_cache) > 500:
        for k, _ in sorted(_cache.items(), key=lambda kv: kv[1][0])[:100]:
            _cache.pop(k, None)
    if len(_locks) > 1000:
        for k in [k for k, lk in _locks.items() if not lk.locked()]:
            _locks.pop(k, None)


async def sptrans(path: str, params: dict | None = None, ttl: int = 0, transform=None):
    """Chamada com cache, uma única requisição por vez para a mesma chave
    e dado antigo como reserva se a SPTrans falhar."""
    params = params or {}
    key = (path, tuple(sorted(params.items())))
    hit = _cache.get(key)
    if ttl and hit and time.time() - hit[0] < ttl:
        return hit[1]
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if ttl and hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            data = await _call(path, params)
        except HTTPException:
            if hit and time.time() - hit[0] < max(ttl * 6, 180):
                return hit[1]
            raise
        if transform:
            data = transform(data)
        if ttl:
            _store(key, data)
        return data


# ----------------------------------------------------------------------------
# Utilitários
# ----------------------------------------------------------------------------
def dist_m(lat1, lon1, lat2, lon2) -> float:
    """Distância aproximada em metros."""
    dy = (lat2 - lat1) * 111_320
    dx = (lon2 - lon1) * 111_320 * math.cos(math.radians(lat1))
    return math.hypot(dx, dy)


def _mins(t: str) -> int:
    """Minutos até o horário 'HH:MM' (horário de São Paulo)."""
    try:
        h, m = (int(x) for x in t.split(":")[:2])
    except (ValueError, AttributeError):
        return 9999
    now = datetime.now(TZ)
    d = (h * 60 + m - (now.hour * 60 + now.minute)) % 1440
    return 0 if d > 1000 else d  # já passou há poucos minutos


def _eta(vs: list) -> list:
    return [{"t": v["t"], "min": _mins(v["t"])} for v in vs or [] if v.get("t")]


def _compact_pos(data):
    """Guarda as posições de todos os ônibus de forma compacta (economiza memória)."""
    veic = []
    for line in data.get("l", []) or []:
        c = line.get("c", "")
        cl = line.get("cl")
        d = line.get("lt0") or ""
        for v in line.get("vs", []) or []:
            py, px = v.get("py"), v.get("px")
            if py is None or px is None:
                continue
            veic.append((c, cl, d, v.get("p"), bool(v.get("a")), py, px))
    return {"hr": data.get("hr"), "veic": veic}


async def positions():
    return await sptrans("/Posicao", ttl=10, transform=_compact_pos)


def _bbox(lat, lon, raio):
    dlat = raio / 111_320
    dlon = raio / (111_320 * max(math.cos(math.radians(lat)), 0.2))
    return dlat, dlon


async def stops_of_line(cl: int):
    """Paradas de uma linha, na ordem do trajeto (guardadas por 6 horas)."""
    data = await sptrans("/Parada/BuscarParadasPorLinha", {"codigoLinha": cl}, ttl=21600)
    return [{"cp": s["cp"], "nome": s.get("np", ""), "end": s.get("ed", ""), "lat": s["py"], "lon": s["px"]}
            for s in data or []]


# ----------------------------------------------------------------------------
# API
# ----------------------------------------------------------------------------
@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/status")
async def status():
    return {"configured": CONFIGURED, "center": SP_CENTER}


@app.get("/api/debug")
async def debug():
    """Mostra o que a SPTrans responde para cada forma de acesso (sem revelar o token)."""
    info = {
        "configurado": CONFIGURED,
        "apilib_token_definido": bool(APILIB_TOKEN),
        "sptrans_token_definido": bool(LEGACY_TOKEN),
        "caminho_ativo": _state["strategy"],
        "testes": {},
    }
    if not CONFIGURED:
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
async def nearby(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180),
                 raio: int = Query(1000, ge=100, le=5000)):
    """Ônibus num raio (metros) ao redor do ponto."""
    pos = await positions()
    dlat, dlon = _bbox(lat, lon, raio)
    found = []
    for c, cl, d, p, a, py, px in pos["veic"]:
        if abs(py - lat) > dlat or abs(px - lon) > dlon:
            continue
        dist = dist_m(lat, lon, py, px)
        if dist <= raio:
            found.append({"l": c, "cl": cl, "d": d, "p": p, "lat": py, "lon": px, "acess": a, "dist": round(dist)})
    found.sort(key=lambda b: b["dist"])
    return {"hr": pos["hr"], "buses": found[:150]}


@app.get("/api/paradas/perto")
async def paradas_perto(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180),
                        raio: int = Query(400, ge=100, le=1500)):
    """Paradas num raio (metros), descobertas pelas linhas que circulam por perto."""
    pos = await positions()
    dlat, dlon = _bbox(lat, lon, 1200)
    cand: dict = {}
    for c, cl, d, p, a, py, px in pos["veic"]:
        if cl is None or abs(py - lat) > dlat or abs(px - lon) > dlon:
            continue
        dd = dist_m(lat, lon, py, px)
        if dd <= 1200 and dd < cand.get(cl, 1e9):
            cand[cl] = dd
    cls = [cl for cl, _ in sorted(cand.items(), key=lambda kv: kv[1])[:10]]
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
    data = await sptrans("/Linha/Buscar", {"termosBusca": q}, ttl=300)
    out = []
    for l in (data or [])[:60]:
        try:
            letreiro = f'{l["lt"]}-{int(l["tl"]):02d}'
        except (KeyError, TypeError, ValueError):
            letreiro = str(l.get("lt", ""))
        out.append({"cl": l["cl"], "letreiro": letreiro, "sl": l.get("sl", 1),
                    "tp": l.get("tp", ""), "ts": l.get("ts", "")})
    return out


@app.get("/api/linha/{cl}/detalhe")
async def detalhe_da_linha(cl: int, label: str = ""):
    """Tela da linha: ônibus em circulação, paradas em ordem e próximas chegadas."""
    stops_r, buses_r, prev_r = await asyncio.gather(
        stops_of_line(cl),
        sptrans("/Posicao/Linha", {"codigoLinha": cl}, ttl=8),
        sptrans("/Previsao/Linha", {"codigoLinha": cl}, ttl=10),
        return_exceptions=True,
    )
    if isinstance(buses_r, Exception):
        raise buses_r
    stops = [dict(s) for s in stops_r] if isinstance(stops_r, list) else []
    eta = {}
    if isinstance(prev_r, dict):
        for p in prev_r.get("ps", []) or []:
            e = _eta(p.get("vs"))
            if e:
                eta[p.get("cp")] = e[:3]
    for s in stops:
        s["eta"] = eta.get(s["cp"], [])
    return {
        "hr": buses_r.get("hr"),
        "buses": [{"l": label, "p": v.get("p"), "lat": v["py"], "lon": v["px"], "acess": bool(v.get("a"))}
                  for v in buses_r.get("vs", []) or [] if v.get("py") is not None and v.get("px") is not None],
        "stops": stops,
    }


@app.get("/api/paradas")
async def paradas(q: str = Query(..., min_length=2)):
    data = await sptrans("/Parada/Buscar", {"termosBusca": q}, ttl=300)
    return [{"cp": s["cp"], "nome": s.get("np", ""), "end": s.get("ed", ""), "lat": s["py"], "lon": s["px"]}
            for s in (data or [])[:30]]


@app.get("/api/parada/{cp}/previsao")
async def previsao(cp: int):
    data = await sptrans("/Previsao/Parada", {"codigoParada": cp}, ttl=15)
    p = data.get("p") or {}
    out = []
    for l in p.get("l", []) or []:
        vs = l.get("vs", []) or []
        out.append({
            "linha": l.get("c", ""),
            "cl": l.get("cl"),
            "destino": l.get("lt0", ""),
            "origem": l.get("lt1", ""),
            "previsoes": _eta(vs)[:3],
            "veic": [{"lat": v["py"], "lon": v["px"], "p": v.get("p")}
                     for v in vs[:3] if v.get("py") is not None and v.get("px") is not None],
        })
    out.sort(key=lambda x: x["previsoes"][0]["min"] if x["previsoes"] else 99999)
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
        "lang": "pt-BR",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0d10",
        "theme_color": "#0b0d10",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        ],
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


def _rr(x, y, x0, y0, x1, y1, r):
    if x < x0 or x >= x1 or y < y0 or y >= y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


@lru_cache(maxsize=4)
def _png(size: int) -> bytes:
    """Ícone PNG simples (ônibus com painel âmbar), gerado sem bibliotecas externas."""
    s = size
    INK, AMB, BLK = (11, 13, 16), (255, 176, 0), (0, 0, 0)
    body = (.18 * s, .27 * s, .82 * s, .70 * s, .07 * s)
    inner = (.205 * s, .295 * s, .795 * s, .675 * s, .05 * s)
    band = (.26 * s, .35 * s, .74 * s, .47 * s, .02 * s)
    wheels = ((.34 * s, .74 * s), (.66 * s, .74 * s))
    wr = .055 * s
    raw = bytearray()
    for y in range(s):
        raw.append(0)
        for x in range(s):
            if any((x - wx) ** 2 + (y - wy) ** 2 <= wr * wr for wx, wy in wheels) or _rr(x, y, *band):
                c = AMB
            elif _rr(x, y, *inner):
                c = BLK
            elif _rr(x, y, *body):
                c = AMB
            else:
                c = INK
            raw += bytes(c)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", s, s, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


@app.get("/icon-{size}.png")
async def icon_png(size: int):
    if size not in (180, 192, 512):
        raise HTTPException(404)
    data = await asyncio.to_thread(_png, size)
    return Response(data, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/sw.js")
async def sw():
    js = """
const CACHE = 'bussp-v5';
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.add('/')).catch(()=>{})); self.skipWaiting(); });
self.addEventListener('activate', e => e.waitUntil(
  caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())
));
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin || u.pathname.startsWith('/api/')) return;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok && u.pathname === '/') { const c = r.clone(); caches.open(CACHE).then(ch => ch.put('/', c)); }
    return r;
  }).catch(() => caches.match(e.request).then(r => r || caches.match('/'))));
});
"""
    return Response(js, media_type="application/javascript",
                    headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def home():
    return HTML


HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0d10">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="BusSP">
<title>BusSP</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg">
<link rel="apple-touch-icon" href="/icon-180.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600&family=Barlow+Condensed:wght@600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css">
<style>
  :root { --ink:#0b0d10; --panel:#14181d; --panel2:#1b2127; --line:#2a3139; --text:#e8eaed; --mut:#8b94a0; --amber:#ffb000; --blue:#4da3ff; --red:#ff7a6b; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { height:100%; margin:0; background:var(--ink); color:var(--text); font:400 16px/1.35 'Barlow', system-ui, sans-serif; overscroll-behavior:none; }
  button { font-family:inherit; cursor:pointer; }
  button:focus-visible, input:focus-visible, summary:focus-visible { outline:2px solid var(--amber); outline-offset:2px; }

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
  #alert { display:none; margin-top:8px; background:#b91c1c; color:#fff; font-weight:600; font-size:13px; border-radius:12px; padding:6px 12px; }
  #results { display:none; margin-top:8px; max-height:52vh; overflow:auto; background:rgba(20,24,29,.97); border:1px solid var(--line); border-radius:16px; box-shadow:0 12px 32px rgba(0,0,0,.5); }

  .sec { color:var(--mut); font-size:13px; font-weight:500; padding:12px 14px 4px; }
  .row { display:flex; align-items:center; gap:12px; padding:11px 14px; border-bottom:1px solid var(--line); cursor:pointer; }
  .row:last-child { border-bottom:0; }
  .row:active, .pv.go:active { background:var(--panel2); }
  .row .t { min-width:0; flex:1; }
  .row .t b { display:block; font-weight:600; }
  .row .t span { display:block; color:var(--mut); font-size:14px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .pin { flex:none; width:14px; height:14px; margin:0 6px; border-radius:50%; border:3px solid var(--amber); }
  .dist { flex:none; color:var(--mut); font-size:14px; }

  .led-tag { flex:none; font:700 18px/1.3 'Barlow Condensed', sans-serif; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:7px; padding:0 8px; white-space:nowrap; text-shadow:0 0 6px rgba(255,176,0,.5); }

  #sheet { position:fixed; z-index:1000; left:10px; right:10px; bottom:calc(10px + env(safe-area-inset-bottom)); max-height:46vh; display:flex; flex-direction:column;
           background:rgba(20,24,29,.95); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); border:1px solid var(--line); border-radius:22px; box-shadow:0 -4px 30px rgba(0,0,0,.5); }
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
  .swap { width:100%; margin-bottom:10px; padding:9px 12px; text-align:left; background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:12px; font:500 15px 'Barlow', sans-serif; }

  .lab { color:var(--mut); font-size:13px; font-weight:500; margin:14px 0 6px; }
  .lab.first { margin-top:0; }
  .leds { display:flex; flex-wrap:wrap; gap:8px; padding-bottom:4px; }
  .led { display:inline-flex; align-items:center; gap:8px; padding:5px 10px; background:#000; color:var(--amber); border:1px solid #5a4000; border-radius:10px; font:700 21px/1.2 'Barlow Condensed', sans-serif; box-shadow:0 0 12px rgba(255,176,0,.12); }
  .chipstop { display:inline-flex; align-items:center; gap:2px; max-width:100%; padding:7px 12px 7px 4px; background:var(--panel2); color:var(--text); border:1px solid var(--line); border-radius:12px; font:500 15px 'Barlow', sans-serif; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

  .pv { display:flex; align-items:center; gap:12px; padding:10px 0; border-bottom:1px solid var(--line); }
  .pv.go { cursor:pointer; }
  .pv:last-child { border-bottom:0; }
  .pv .d { flex:1; min-width:0; color:var(--mut); font-size:14px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .times { display:flex; gap:6px; flex:none; }
  .time { font:700 18px/1.2 'Barlow Condensed', sans-serif; color:var(--amber); background:#1d1600; border-radius:7px; padding:1px 8px; white-space:nowrap; }
  .time.now { color:#000; background:var(--amber); }

  details { margin-top:10px; }
  summary { color:var(--mut); font-size:13px; font-weight:500; padding:8px 0; cursor:pointer; }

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
  <div id="alert">Servidor sem token da SPTrans. Defina APILIB_TOKEN no Render.</div>
  <div id="results"></div>
</div>

<div id="sheet">
  <button id="loc" aria-label="Minha localização">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/></svg>
  </button>
  <div id="sheetBody"><div class="msg">Carregando ônibus por perto…</div></div>
  <div class="foot"><span id="upd"></span>&copy; OpenStreetMap contributors</div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
<script>
const $ = s => document.querySelector(s);
const sheet = $('#sheetBody');
let me = null, meMarker = null, timer = null, watching = false, geo = 'unknown';
let mode = { type: 'nearby' };               // nearby | line | stop
let lastNearby = null, nearFail = 0, lastQ = null;
let nearStops = [], lastStopsAt = 0, lastStopsPos = null;
let pushed = false;

const routeLayer = L.layerGroup(), nearLayer = L.layerGroup(), stopLayer = L.layerGroup(), busLayer = L.layerGroup();
const map = L.map('map', { zoomControl: false, attributionControl: false }).setView([-23.5505, -46.6333], 15);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, className: 'tiles-dark' }).addTo(map);
routeLayer.addTo(map); nearLayer.addTo(map); stopLayer.addTo(map); busLayer.addTo(map);
function syncZoom() { document.body.classList.toggle('zlow', map.getZoom() < 15); }
map.on('zoomend', syncZoom); syncZoom();
map.on('click', () => hideResults());

/* ---------- utilitários ---------- */
function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
const short = l => String(l || '').split('-')[0];
const lineDest = l => l.dest || (l.sl === 2 ? l.tp : l.ts) || l.tp || '';
function distM(la1, lo1, la2, lo2) {
  return Math.hypot((la2 - la1) * 111320, (lo2 - lo1) * 111320 * Math.cos(la1 * Math.PI / 180));
}
function fmtDist(m) { return m < 1000 ? Math.max(10, Math.round(m / 10) * 10) + ' m' : (m / 1000).toFixed(1).replace('.', ',') + ' km'; }
function fmtEta(e) { if (e.min == null || e.min >= 60) return e.t; return e.min <= 0 ? 'Agora' : e.min + ' min'; }
function etaChips(eta, n) {
  return (eta || []).slice(0, n).map(e => '<span class="time' + (e.min <= 0 ? ' now' : '') + '">' + esc(fmtEta(e)) + '</span>').join('');
}
const errHtml = msg => '<div class="err"><b>Não foi possível carregar os dados.</b><span>' + esc(msg) + '</span></div>';
function stamp() {
  const el = $('#upd');
  if (el) el.textContent = 'Atualizado ' + new Date().toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', second: '2-digit' }) + ' · ';
}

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

/* ---------- favoritos (ficam salvos no celular) ---------- */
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

/* ---------- navegação (botão voltar do Android) ---------- */
function pushNav() {
  if (mode.type === 'nearby' && !pushed) { history.pushState({ bussp: 1 }, ''); pushed = true; }
}
function leaveToNearby() { if (pushed) history.back(); else goNearby(); }
window.addEventListener('popstate', () => { pushed = false; if (mode.type !== 'nearby') goNearby(); });

/* ---------- mapa ---------- */
function fitTo(pts, maxZoom) {
  if (!pts.length) return;
  map.fitBounds(pts, { paddingTopLeft: [30, 90], paddingBottomRight: [30, Math.round(innerHeight * 0.48)], maxZoom: maxZoom || 16 });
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

function drawRoute(stops) {
  routeLayer.clearLayers();
  if (!stops.length) return;
  L.polyline(stops.map(s => [s.lat, s.lon]), { color: '#ffb000', weight: 3, opacity: 0.45 }).addTo(routeLayer);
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
    const k = b.cl != null ? 'c' + b.cl : 'l' + b.l;
    const x = g[k] || (g[k] = { l: b.l, cl: b.cl, d: b.d, n: 0, min: Infinity });
    x.n++;
    if (b.dist < x.min) x.min = b.dist;
  });
  const arr = Object.values(g).sort((a, b) => a.min - b.min).slice(0, 10);
  const fl = favs();
  let h = '';
  if (fl.length) {
    h += '<div class="lab first">Favoritos</div><div class="leds">' + fl.map((f, i) => f.t === 'line'
      ? '<button class="led" data-f="' + i + '">' + esc(short(f.letreiro)) + '</button>'
      : '<button class="chipstop" data-f="' + i + '"><span class="pin"></span>' + esc(f.nome) + '</button>').join('') + '</div>';
  }
  h += '<div class="lab' + (fl.length ? '' : ' first') + '">Ônibus nesta área: ' + (d.buses.length ? d.buses.length + ' em 1 km' : 'nenhum em 1 km') + '</div>';
  if (arr.length) {
    h += arr.map((x, i) => '<div class="row" data-i="' + i + '"><span class="led-tag">' + esc(short(x.l)) + '</span><div class="t"><b>' + esc(x.d || 'Linha ' + x.l) +
      '</b><span>' + x.n + (x.n === 1 ? ' ônibus' : ' ônibus') + ' · mais perto a ' + fmtDist(x.min) + '</span></div></div>').join('');
  } else {
    h += '<div class="msg">Mova o mapa ou busque uma linha ou parada na barra de cima.</div>';
  }
  if (nearStops.length) {
    h += '<div class="lab">Paradas perto</div>' + nearStops.slice(0, 6).map((s, i) =>
      '<div class="row" data-s="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(s.nome) + '</b><span>' + esc(s.end) +
      '</span></div><span class="dist">' + fmtDist(s.dist) + '</span></div>').join('');
  }
  if (geo === 'denied') h += '<div class="msg">Localização desativada. Ative a permissão do navegador para centralizar o mapa em você.</div>';
  sheet.innerHTML = h;
  sheet.scrollTop = keep;
  sheet.querySelectorAll('[data-f]').forEach(el => el.onclick = () => {
    const f = fl[+el.dataset.f];
    if (f.t === 'line') openLine({ cl: f.cl, letreiro: f.letreiro, dest: f.dest || f.ts || '' }); else openStop(f);
  });
  sheet.querySelectorAll('[data-i]').forEach(el => el.onclick = () => {
    const x = arr[+el.dataset.i];
    if (x.cl != null) openLine({ cl: x.cl, letreiro: x.l, dest: x.d });
  });
  sheet.querySelectorAll('[data-s]').forEach(el => el.onclick = () => openStop(nearStops[+el.dataset.s]));
}

async function loadNearStops(force) {
  const c = map.getCenter();
  const moved = lastStopsPos ? distM(c.lat, c.lng, lastStopsPos.lat, lastStopsPos.lng) : 1e9;
  if (!force && Date.now() - lastStopsAt < 60000 && moved < 150) return;
  lastStopsAt = Date.now(); lastStopsPos = { lat: c.lat, lng: c.lng };
  try { nearStops = await api('/api/paradas/perto?lat=' + c.lat + '&lon=' + c.lng + '&raio=400'); } catch (e) { return; }
  if (mode.type === 'nearby') { drawNearStops(); if (lastNearby) renderNearby(lastNearby); }
}

function goNearby() {
  mode = { type: 'nearby' };
  clearMap();
  if (lastNearby) { drawBuses(lastNearby.buses); drawNearStops(); renderNearby(lastNearby); }
  else sheet.innerHTML = '<div class="msg">Carregando ônibus por perto…</div>';
  refresh(); startLoop();
}

let moveT;
map.on('moveend', () => {
  if (mode.type !== 'nearby') return;
  clearTimeout(moveT);
  moveT = setTimeout(() => {
    if (mode.type !== 'nearby') return;
    const c = map.getCenter();
    if (!lastQ || distM(c.lat, c.lng, lastQ.lat, lastQ.lng) > 150) refresh();
  }, 600);
});

/* ---------- tela da linha ---------- */
const BACK = '<button class="back" id="back" aria-label="Voltar"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg></button>';

function openLine(l) {
  hideResults(); pushNav();
  const dest = lineDest(l);
  const fav = { t: 'line', cl: l.cl, letreiro: l.letreiro, dest };
  mode = { type: 'line', cl: l.cl, label: l.letreiro, loaded: false, fail: 0, swapDone: false };
  clearMap();
  sheet.innerHTML = '<div class="head">' + BACK + '<span class="led-tag">' + esc(l.letreiro) + '</span><div class="grow"><div class="title">' +
    esc(dest || 'Linha ' + l.letreiro) + '</div><div class="sub" id="linfo">Carregando…</div></div>' + starBtn(fav) + '</div><div id="lswap"></div><div id="lstops"></div>';
  $('#back').onclick = leaveToNearby;
  bindStar(fav);
  refresh(true); startLoop();
}

async function findOther(m) {
  try {
    const r = await api('/api/linhas?q=' + encodeURIComponent(short(m.label)));
    if (mode !== m) return;
    const o = r.find(x => x.letreiro === m.label && x.cl !== m.cl);
    const box = $('#lswap');
    if (o && box) {
      box.innerHTML = '<button class="swap" id="swap">&#8644; Ver sentido ' + esc(lineDest(o)) + '</button>';
      $('#swap').onclick = () => openLine(o);
    }
  } catch (e) {}
}

function stopRow(s, reg) {
  reg.push(s);
  const eta = etaChips(s.eta, 2);
  return '<div class="row" data-ls="' + (reg.length - 1) + '"><span class="pin"></span><div class="t"><b>' + esc(s.nome) + '</b><span>' + esc(s.end) + '</span></div>' +
    (eta ? '<span class="times">' + eta + '</span>' : '') + '</div>';
}

function renderLineStops(d) {
  const box = $('#lstops'); if (!box) return;
  const keep = sheet.scrollTop;
  const prev = box.querySelector('details');
  const wasOpen = !!(prev && prev.open);
  const reg = [];
  let h = '';
  if (me && d.stops.length) {
    let best = null, bd = 1e9;
    d.stops.forEach(s => { const x = distM(me[0], me[1], s.lat, s.lon); if (x < bd) { bd = x; best = s; } });
    if (best && bd <= 1500) h += '<div class="lab first">Parada mais perto de você (' + fmtDist(bd) + ')</div>' + stopRow(best, reg);
  }
  const up = d.stops.filter(s => s.eta && s.eta.length).sort((a, b) => a.eta[0].min - b.eta[0].min).slice(0, 6);
  h += '<div class="lab' + (h ? '' : ' first') + '">Próximas chegadas</div>' +
    (up.length ? up.map(s => stopRow(s, reg)).join('') : '<div class="msg">Sem previsão de chegada nas paradas agora.</div>');
  if (d.stops.length) h += '<details' + (wasOpen ? ' open' : '') + '><summary>Todas as paradas (' + d.stops.length + ')</summary>' + d.stops.map(s => stopRow(s, reg)).join('') + '</details>';
  box.innerHTML = h;
  sheet.scrollTop = keep;
  box.querySelectorAll('[data-ls]').forEach(el => el.onclick = () => openStop(reg[+el.dataset.ls]));
}

/* ---------- tela da parada ---------- */
function openStop(s) {
  hideResults(); pushNav();
  const fav = { t: 'stop', cp: s.cp, nome: s.nome, end: s.end, lat: s.lat, lon: s.lon };
  mode = { type: 'stop', cp: s.cp, fitted: false };
  clearMap();
  L.marker([s.lat, s.lon], { icon: L.divIcon({ className: '', html: '<div class="stop"></div>', iconSize: [0, 0] }) }).addTo(stopLayer);
  map.setView([s.lat, s.lon], 17, { animate: false });
  map.panBy([0, Math.round(innerHeight * 0.2)], { animate: false });
  mode.pos = [s.lat, s.lon];
  sheet.innerHTML = '<div class="head">' + BACK + '<div class="grow"><div class="title">' + esc(s.nome) + '</div><div class="sub">' + esc(s.end) +
    '</div></div>' + starBtn(fav) + '</div><div id="prev"><div class="msg">Carregando previsões…</div></div>';
  $('#back').onclick = leaveToNearby;
  bindStar(fav);
  refresh(); startLoop();
}

function renderPrevision(linhas) {
  const box = $('#prev');
  if (!box) return;
  if (!linhas.length) { box.innerHTML = '<div class="msg">Sem previsão de chegada nesta parada agora.</div>'; return; }
  box.innerHTML = linhas.map((l, i) =>
    '<div class="pv' + (l.cl != null ? ' go' : '') + '" data-pl="' + i + '"><span class="led-tag">' + esc(l.linha) + '</span><span class="d">' + esc(l.destino) + '</span>' +
    '<span class="times">' + (l.previsoes.length ? etaChips(l.previsoes, 3) : '<span class="d">sem previsão</span>') + '</span></div>'
  ).join('');
  box.querySelectorAll('.go').forEach(el => el.onclick = () => {
    const l = linhas[+el.dataset.pl];
    openLine({ cl: l.cl, letreiro: l.linha, dest: l.destino });
  });
}

/* ---------- atualização ---------- */
async function refresh(fit) {
  const m = mode;
  try {
    if (m.type === 'nearby') {
      const c = map.getCenter();
      lastQ = { lat: c.lat, lng: c.lng };
      const d = await api('/api/nearby?lat=' + c.lat + '&lon=' + c.lng + '&raio=1000');
      if (mode !== m) return;
      lastNearby = d; nearFail = 0; stamp();
      drawBuses(d.buses); renderNearby(d); loadNearStops(false);
    } else if (m.type === 'line') {
      const d = await api('/api/linha/' + m.cl + '/detalhe?label=' + encodeURIComponent(m.label));
      if (mode !== m) return;
      m.loaded = true; m.fail = 0; stamp();
      drawBuses(d.buses); drawRoute(d.stops);
      if (fit) fitTo(d.buses.map(b => [b.lat, b.lon]).concat(d.stops.map(s => [s.lat, s.lon])));
      const el = $('#linfo');
      if (el) el.textContent = d.buses.length ? d.buses.length + ' ônibus circulando agora' : 'Nenhum ônibus circulando agora';
      renderLineStops(d);
      if (!m.swapDone) { m.swapDone = true; findOther(m); }
    } else {
      const d = await api('/api/parada/' + m.cp + '/previsao');
      if (mode !== m) return;
      stamp();
      renderPrevision(d.linhas);
      const buses = [];
      d.linhas.forEach(l => (l.veic || []).forEach(v => buses.push({ l: l.linha, lat: v.lat, lon: v.lon, p: v.p, d: l.destino })));
      drawBuses(buses);
      if (!m.fitted && buses.length) { m.fitted = true; fitTo(buses.map(b => [b.lat, b.lon]).concat([m.pos]), 17); }
    }
  } catch (e) {
    if (mode !== m) return;
    if (m.type === 'nearby') {
      if (lastNearby && ++nearFail < 3) return;      // falha passageira: mantém o que já estava na tela
      sheet.innerHTML = errHtml(e.message);
    } else if (m.type === 'line') {
      if (m.loaded && ++m.fail < 3) return;
      const el = $('#linfo'); if (el) el.textContent = e.message;
    } else {
      const el = $('#prev'); if (el && el.querySelector('.msg')) el.innerHTML = errHtml(e.message);
    }
  }
}
function startLoop() { clearInterval(timer); timer = setInterval(() => { if (!document.hidden) refresh(false); }, 15000); }
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(false); });

/* ---------- busca ---------- */
const results = $('#results'), q = $('#q'), clearBtn = $('#clear');
function showResults(html) { results.innerHTML = html; results.style.display = 'block'; }
function hideResults() { results.style.display = 'none'; results.innerHTML = ''; q.blur(); }

let seq = 0;
async function search(text) {
  const my = ++seq;
  if (text.length < 2) { results.style.display = 'none'; return; }
  showResults('<div class="msg" style="padding:14px">Buscando…</div>');
  const [rl, rp] = await Promise.allSettled([api('/api/linhas?q=' + encodeURIComponent(text)), api('/api/paradas?q=' + encodeURIComponent(text))]);
  if (my !== seq) return;
  if (rl.status === 'rejected' && rp.status === 'rejected') {
    showResults('<div style="padding:12px 14px">' + errHtml(rl.reason.message) + '</div>');
    return;
  }
  const ls = rl.status === 'fulfilled' ? rl.value.slice(0, 40) : [];
  const ps = rp.status === 'fulfilled' ? rp.value : [];
  let h = '';
  if (ls.length) {
    h += '<div class="sec">Linhas</div>' + ls.map((l, i) =>
      '<div class="row" data-l="' + i + '"><span class="led-tag">' + esc(l.letreiro) + '</span><div class="t"><b>' + esc(lineDest(l)) +
      '</b><span>' + esc(l.tp) + ' &#8644; ' + esc(l.ts) + '</span></div></div>').join('');
  }
  if (ps.length) {
    h += '<div class="sec">Paradas</div>' + ps.map((p, i) =>
      '<div class="row" data-p="' + i + '"><span class="pin"></span><div class="t"><b>' + esc(p.nome) + '</b><span>' + esc(p.end) + '</span></div></div>').join('');
  }
  if (rl.status === 'rejected' || rp.status === 'rejected') {
    h += '<div style="padding:4px 14px 10px">' + errHtml((rl.status === 'rejected' ? rl : rp).reason.message) + '</div>';
  }
  if (!h) h = '<div class="msg" style="padding:14px">Nada encontrado para "' + esc(text) + '".</div>';
  showResults(h);
  results.querySelectorAll('[data-l]').forEach(el => el.onclick = () => openLine(ls[+el.dataset.l]));
  results.querySelectorAll('[data-p]').forEach(el => el.onclick = () => openStop(ps[+el.dataset.p]));
}
let debounce;
q.addEventListener('input', () => {
  clearBtn.style.display = q.value ? 'block' : 'none';
  clearTimeout(debounce); debounce = setTimeout(() => search(q.value.trim()), 350);
});
clearBtn.onclick = () => { q.value = ''; clearBtn.style.display = 'none'; seq++; results.style.display = 'none'; q.focus(); };

/* ---------- localização ---------- */
function setMe(lat, lon) {
  me = [lat, lon];
  if (meMarker) meMarker.setLatLng(me);
  else meMarker = L.marker(me, { icon: L.divIcon({ className: '', html: '<div class="me"></div>', iconSize: [0, 0] }), interactive: false }).addTo(map);
}
function locate(center) {
  if (!navigator.geolocation) { geo = 'denied'; if (!lastNearby) refresh(); return; }
  navigator.geolocation.getCurrentPosition(pos => {
    geo = 'ok';
    setMe(pos.coords.latitude, pos.coords.longitude);
    if (center && mode.type === 'nearby') {
      map.setView(me, 16, { animate: false });
      map.panBy([0, Math.round(innerHeight * 0.12)], { animate: false });
      refresh(); loadNearStops(true);
    }
    if (!watching) {
      watching = true;
      navigator.geolocation.watchPosition(p => setMe(p.coords.latitude, p.coords.longitude), () => {}, { enableHighAccuracy: true, maximumAge: 10000 });
    }
  }, err => {
    if (err && err.code === 1) geo = 'denied';
    if (!lastNearby) refresh();
    else if (mode.type === 'nearby') renderNearby(lastNearby);
  }, { enableHighAccuracy: true, timeout: 10000, maximumAge: 15000 });
}
$('#loc').onclick = () => { if (mode.type !== 'nearby') leaveToNearby(); locate(true); };

api('/api/status').then(s => { if (!s.configured) $('#alert').style.display = 'block'; }).catch(() => {});
startLoop();
locate(true);
setTimeout(() => { if (!lastNearby) refresh(); }, 3000);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
</script>
</body>
</html>
"""
