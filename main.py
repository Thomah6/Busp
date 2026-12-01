# -*- coding: utf-8 -*-
"""
BusSP - ônibus de São Paulo em tempo real (SPTrans Olho Vivo)
Arquivo único: API FastAPI + PWA embutido.

Variáveis de ambiente (Render):
  APILIB_TOKEN   token do gateway APILIB (recomendado)
  SPTRANS_TOKEN  token legado do Olho Vivo (opcional)
"""
import os
import time
import math
import asyncio
import struct
import zlib
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

log = logging.getLogger("bussp")
logging.basicConfig(level=logging.INFO)

# ───────────────────────── Configuração ─────────────────────────
def _clean(v):
    if not v:
        return ""
    return v.strip().strip('"').strip("'").strip()


APILIB_TOKEN = _clean(os.getenv("APILIB_TOKEN"))
SPTRANS_TOKEN = _clean(os.getenv("SPTRANS_TOKEN"))
API_TOKEN = APILIB_TOKEN or SPTRANS_TOKEN
LEG_TOKEN = SPTRANS_TOKEN or APILIB_TOKEN
CONFIGURED = bool(APILIB_TOKEN or SPTRANS_TOKEN)

GATEWAY = "https://gateway.apilib.prefeitura.sp.gov.br/sptrans/olhovivo/v2.1"
LEGACY = "https://api.olhovivo.sptrans.com.br/v2.1"
ORDER = ["apilib", "legacy"] if APILIB_TOKEN else ["legacy", "apilib"]
SP_CENTER = [-23.5505, -46.6333]
TZ = ZoneInfo("America/Sao_Paulo")

_state = {"strategy": None}
_legacy = {"ok": False, "ts": 0.0}

apilib_client = None
legacy_client = None
SEM = None
LOGIN_LOCK = None


@asynccontextmanager
async def lifespan(app):
    global apilib_client, legacy_client, SEM, LOGIN_LOCK
    hdr = {"User-Agent": "BusSP/1.0"}
    tmo = httpx.Timeout(15.0, connect=8.0)
    apilib_client = httpx.AsyncClient(timeout=tmo, follow_redirects=True, headers=hdr)
    legacy_client = httpx.AsyncClient(timeout=tmo, follow_redirects=True, headers=hdr)
    SEM = asyncio.Semaphore(6)
    LOGIN_LOCK = asyncio.Lock()
    yield
    await apilib_client.aclose()
    await legacy_client.aclose()


app = FastAPI(title="BusSP", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=800)


class UpstreamError(Exception):
    def __init__(self, msg, auth=False):
        super().__init__(msg)
        self.auth = auth


@app.exception_handler(UpstreamError)
async def _upstream_handler(request, exc):
    return JSONResponse({"detail": "SPTrans indisponível: " + str(exc)}, status_code=502)


@app.exception_handler(httpx.HTTPError)
async def _http_handler(request, exc):
    return JSONResponse({"detail": "Falha de rede com a SPTrans"}, status_code=502)


def _scrub(s):
    s = str(s)
    for t in (APILIB_TOKEN, SPTRANS_TOKEN):
        if t:
            s = s.replace(t, "***")
    return s


# ───────────────────────── Cliente SPTrans ─────────────────────────
async def _legacy_login(force):
    async with LOGIN_LOCK:
        if not force and _legacy["ok"] and time.time() - _legacy["ts"] < 1500:
            return
        try:
            r = await legacy_client.post(LEGACY + "/Login/Autenticar", params={"token": LEG_TOKEN})
        except httpx.HTTPError as e:
            raise UpstreamError("legacy: login " + type(e).__name__)
        if r.status_code == 200 and r.text.strip().lower() == "true":
            _legacy["ok"] = True
            _legacy["ts"] = time.time()
            return
        _legacy["ok"] = False
        raise UpstreamError("legacy: login recusado (HTTP %s)" % r.status_code, auth=True)


async def _legacy_get(path, params):
    await _legacy_login(False)
    r = await legacy_client.get(LEGACY + path, params=params)
    if r.status_code == 401:
        await _legacy_login(True)
        r = await legacy_client.get(LEGACY + path, params=params)
    return r


async def _call(strategy, path, params):
    try:
        if strategy == "apilib":
            r = await apilib_client.get(
                GATEWAY + path,
                params=params,
                headers={"Authorization": "Bearer " + API_TOKEN, "Accept": "application/json"},
            )
        else:
            r = await _legacy_get(path, params)
    except httpx.HTTPError as e:
        raise UpstreamError("%s: %s" % (strategy, type(e).__name__))
    if r.status_code in (401, 403):
        raise UpstreamError("%s: HTTP %s" % (strategy, r.status_code), auth=True)
    if r.status_code != 200:
        raise UpstreamError("%s: HTTP %s" % (strategy, r.status_code))
    try:
        return r.json()
    except ValueError:
        raise UpstreamError("%s: resposta inválida" % strategy)


async def upstream(path, params=None):
    if not CONFIGURED:
        raise HTTPException(503, "Servidor sem token da SPTrans. Defina APILIB_TOKEN no Render.")
    params = params or {}
    known = _state["strategy"]
    order = ([known] if known else []) + [s for s in ORDER if s != known]
    first = None
    for s in order:
        try:
            async with SEM:
                data = await _call(s, path, params)
            _state["strategy"] = s
            return data
        except UpstreamError as e:
            log.warning("upstream %s %s: %s", s, path, _scrub(e))
            if first is None:
                first = e
            if known and s == known and not e.auth:
                break
    raise first or UpstreamError("sem estratégia disponível")


# ───────────────────────── Cache ─────────────────────────
_cache = {}
_locks = {}
MAX_CACHE = 500


async def cached(key, ttl, fn):
    now = time.time()
    ent = _cache.get(key)
    if ent and now - ent[0] < ttl:
        return ent[1]
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        ent = _cache.get(key)
        if ent and time.time() - ent[0] < ttl:
            return ent[1]
        try:
            data = await fn()
        except UpstreamError:
            if ent and time.time() - ent[0] < max(ttl * 6, 180):
                return ent[1]
            raise
        _cache[key] = (time.time(), data)
        if len(_cache) > MAX_CACHE:
            old = sorted(_cache.items(), key=lambda kv: kv[1][0])[: len(_cache) - MAX_CACHE + 50]
            for k, _ in old:
                _cache.pop(k, None)
                lk = _locks.get(k)
                if lk is not None and not lk.locked():
                    _locks.pop(k, None)
        return data


# ───────────────────────── Utilidades ─────────────────────────
def _hav(lat1, lng1, lat2, lng2):
    p = math.pi / 180
    dlat = (lat2 - lat1) * p
    dlng = (lng2 - lng1) * p
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin(dlng / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def _mins(t, hr=None):
    """Minutos até o horário t (HH:MM), no fuso de São Paulo."""
    try:
        h, m = [int(x) for x in str(t).split(":")[:2]]
        if hr:
            hh, hm = [int(x) for x in str(hr).split(":")[:2]]
        else:
            n = datetime.now(TZ)
            hh, hm = n.hour, n.minute
    except Exception:
        return None
    d = (h * 60 + m) - (hh * 60 + hm)
    if d < -120:
        d += 1440
    return max(d, 0)


def _compact_pos(data):
    out = []
    if not isinstance(data, dict):
        return out
    for l in data.get("l") or []:
        cl = l.get("cl")
        c = l.get("c") or ""
        dest = l.get("lt0") or ""
        for v in l.get("vs") or []:
            y, x = v.get("py"), v.get("px")
            if y is None or x is None:
                continue
            out.append((y, x, v.get("p"), cl, c, dest, 1 if v.get("a") else 0))
    return out


async def _fetch_positions():
    return _compact_pos(await upstream("/Posicao"))


async def _positions():
    return await cached("pos", 10, _fetch_positions)


def _near(pos, lat, lng, r, limit):
    dlat = r / 111320.0
    dlng = r / (111320.0 * max(math.cos(math.radians(lat)), 0.2))
    out = []
    for (y, x, p, cl, c, dest, a) in pos:
        if abs(y - lat) > dlat or abs(x - lng) > dlng:
            continue
        d = _hav(lat, lng, y, x)
        if d <= r:
            out.append({"p": p, "lat": round(y, 6), "lng": round(x, 6), "cl": cl,
                        "c": c, "dest": dest, "a": bool(a), "d": int(d)})
    out.sort(key=lambda b: b["d"])
    return out[:limit]


async def _fetch_stops(cl):
    data = await upstream("/Parada/BuscarParadasPorLinha", {"codigoLinha": cl})
    out = []
    for s in data if isinstance(data, list) else []:
        if s.get("py") is None or s.get("px") is None:
            continue
        out.append({"cp": s.get("cp"), "np": s.get("np") or "", "ed": s.get("ed") or "",
                    "lat": s.get("py"), "lng": s.get("px")})
    return out


async def _stops_of_line(cl):
    return await cached("sl:%s" % cl, 3600, lambda: _fetch_stops(cl))


# ───────────────────────── API ─────────────────────────
@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"ok": True}


@app.get("/api/status")
async def api_status():
    return {"configured": CONFIGURED, "center": SP_CENTER, "strategy": _state["strategy"]}


@app.get("/api/debug")
async def api_debug():
    out = {
        "configured": CONFIGURED,
        "apilib_token_len": len(APILIB_TOKEN),
        "sptrans_token_len": len(SPTRANS_TOKEN),
        "order": ORDER,
        "strategy": _state["strategy"],
        "tests": {},
    }
    if not CONFIGURED:
        return out
    for s in ("apilib", "legacy"):
        t0 = time.time()
        try:
            async with SEM:
                d = await _call(s, "/Linha/Buscar", {"termosBusca": "8000"})
            out["tests"][s] = {"ok": True, "results": len(d) if isinstance(d, list) else None,
                               "ms": int((time.time() - t0) * 1000)}
        except Exception as e:
            out["tests"][s] = {"ok": False, "error": _scrub(e)[:300],
                               "ms": int((time.time() - t0) * 1000)}
    return out


@app.get("/api/nearby")
async def api_nearby(lat: float = Query(..., ge=-90, le=90),
                     lng: float = Query(..., ge=-180, le=180),
                     r: int = Query(1000, ge=100, le=3000)):
    pos = await _positions()
    return {"buses": _near(pos, lat, lng, r, 150)}


@app.get("/api/paradas/perto")
async def api_paradas_perto(lat: float = Query(..., ge=-90, le=90),
                            lng: float = Query(..., ge=-180, le=180),
                            r: int = Query(400, ge=100, le=1000)):
    pos = await _positions()
    buses = _near(pos, lat, lng, 1000, 400)
    lines = {}
    for b in buses:
        if b["cl"] not in lines and len(lines) < 14:
            lines[b["cl"]] = b["c"]
    if not lines:
        return {"paradas": []}
    res = await asyncio.gather(*[_stops_of_line(cl) for cl in lines], return_exceptions=True)
    if all(isinstance(x, Exception) for x in res):
        raise res[0]
    found = {}
    for (cl, c), stops in zip(lines.items(), res):
        if isinstance(stops, Exception):
            continue
        for s in stops:
            d = _hav(lat, lng, s["lat"], s["lng"])
            if d > r:
                continue
            e = found.get(s["cp"])
            if e is None:
                e = found[s["cp"]] = {**s, "d": int(d), "lines": []}
            if c not in e["lines"]:
                e["lines"].append(c)
    out = sorted(found.values(), key=lambda x: x["d"])[:25]
    return {"paradas": out}


@app.get("/api/linhas")
async def api_linhas(q: str = Query(..., min_length=1, max_length=60)):
    q = q.strip()
    data = await cached("lb:" + q.lower(), 300, lambda: upstream("/Linha/Buscar", {"termosBusca": q}))
    out = []
    for l in (data if isinstance(data, list) else [])[:80]:
        sl = l.get("sl")
        dest = l.get("ts") if sl == 1 else l.get("tp")
        orig = l.get("tp") if sl == 1 else l.get("ts")
        out.append({"cl": l.get("cl"), "c": "%s-%s" % (l.get("lt"), l.get("tl")), "sl": sl,
                    "d": dest or "", "o": orig or "", "circ": bool(l.get("lc"))})
    return {"linhas": out}


@app.get("/api/linha/{cl}/detalhe")
async def api_linha_detalhe(cl: int):
    pos, stops, prev = await asyncio.gather(
        cached("lp:%s" % cl, 8, lambda: upstream("/Posicao/Linha", {"codigoLinha": cl})),
        _stops_of_line(cl),
        cached("pl:%s" % cl, 12, lambda: upstream("/Previsao/Linha", {"codigoLinha": cl})),
        return_exceptions=True,
    )
    for x in (pos, stops):
        if isinstance(x, HTTPException):
            raise x
    if isinstance(pos, Exception) and isinstance(stops, Exception):
        raise pos
    buses, hr = [], None
    if isinstance(pos, dict):
        hr = pos.get("hr")
        for v in pos.get("vs") or []:
            if v.get("py") is None or v.get("px") is None:
                continue
            buses.append({"p": v.get("p"), "lat": v.get("py"), "lng": v.get("px"), "a": bool(v.get("a"))})
    stops = stops if isinstance(stops, list) else []
    etas = {}
    if isinstance(prev, dict):
        phr = prev.get("hr") or hr
        for ps in prev.get("ps") or []:
            ms = sorted(m for m in (_mins(v.get("t"), phr) for v in ps.get("vs") or []) if m is not None)
            if ms:
                etas[ps.get("cp")] = ms[:3]
    out = []
    for s in stops:
        e = etas.get(s["cp"])
        out.append({**s, "eta": e[0] if e else None, "etas": e or []})
    return {"cl": cl, "hr": hr, "buses": buses, "stops": out}


@app.get("/api/paradas")
async def api_paradas(q: str = Query(..., min_length=1, max_length=80)):
    q = q.strip()
    data = await cached("pb:" + q.lower(), 300, lambda: upstream("/Parada/Buscar", {"termosBusca": q}))
    out = []
    for s in (data if isinstance(data, list) else [])[:40]:
        if s.get("py") is None or s.get("px") is None:
            continue
        out.append({"cp": s.get("cp"), "np": s.get("np") or "", "ed": s.get("ed") or "",
                    "lat": s.get("py"), "lng": s.get("px")})
    return {"paradas": out}


@app.get("/api/parada/{cp}/previsao")
async def api_parada_previsao(cp: int):
    data = await cached("pp:%s" % cp, 12, lambda: upstream("/Previsao/Parada", {"codigoParada": cp}))
    d = data if isinstance(data, dict) else {}
    p = d.get("p") or {}
    hr = d.get("hr")
    lines = []
    for l in p.get("l") or []:
        buses = []
        for v in l.get("vs") or []:
            buses.append({"p": v.get("p"), "mins": _mins(v.get("t"), hr), "t": v.get("t"),
                          "a": bool(v.get("a")), "lat": v.get("py"), "lng": v.get("px")})
        buses.sort(key=lambda b: 9999 if b["mins"] is None else b["mins"])
        lines.append({"cl": l.get("cl"), "c": l.get("c") or "", "dest": l.get("lt0") or "",
                      "orig": l.get("lt1") or "", "buses": buses})
    lines.sort(key=lambda l: l["buses"][0]["mins"]
               if l["buses"] and l["buses"][0]["mins"] is not None else 9999)
    return {"cp": cp, "np": p.get("np"), "lat": p.get("py"), "lng": p.get("px"), "hr": hr, "lines": lines}


# ───────────────────────── PWA: ícones, manifest, service worker ─────────────────────────
_AMB = (255, 179, 0)
_DARK = (11, 13, 16)


def _rr(u, v, x0, y0, x1, y1, r):
    if u < x0 or u > x1 or v < y0 or v > y1:
        return False
    cx = min(max(u, x0 + r), x1 - r)
    cy = min(max(v, y0 + r), y1 - r)
    return (u - cx) ** 2 + (v - cy) ** 2 <= r * r


def _px(u, v):
    if _rr(u, v, .27, .22, .73, .74, .07):
        if _rr(u, v, .33, .29, .67, .50, .03):
            return _AMB
        if (u - .38) ** 2 + (v - .63) ** 2 <= .0016 or (u - .62) ** 2 + (v - .63) ** 2 <= .0016:
            return _AMB
        return _DARK
    if _rr(u, v, .31, .72, .40, .80, .02) or _rr(u, v, .60, .72, .69, .80, .02):
        return _DARK
    return _AMB


def _png(size):
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        v = (y + .5) / size
        for x in range(size):
            raw += bytes(_px((x + .5) / size, v))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


_png_cache = {}

ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
            '<rect width="512" height="512" fill="#ffb300"/>'
            '<rect x="138" y="113" width="236" height="266" rx="36" fill="#0b0d10"/>'
            '<rect x="169" y="148" width="174" height="108" rx="15" fill="#ffb300"/>'
            '<circle cx="195" cy="322" r="20" fill="#ffb300"/><circle cx="317" cy="322" r="20" fill="#ffb300"/>'
            '<rect x="159" y="369" width="46" height="41" rx="10" fill="#0b0d10"/>'
            '<rect x="307" y="369" width="46" height="41" rx="10" fill="#0b0d10"/></svg>')


@app.get("/icon.svg")
def icon_svg():
    return Response(ICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/icon-{size}.png")
def icon_png(size: int):
    if size not in (180, 192, 512):
        raise HTTPException(404)
    if size not in _png_cache:
        _png_cache[size] = _png(size)
    return Response(_png_cache[size], media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/manifest.json")
def manifest():
    return JSONResponse({
        "id": "/",
        "name": "BusSP — ônibus de São Paulo",
        "short_name": "BusSP",
        "description": "Ônibus de São Paulo em tempo real",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0b0d10",
        "theme_color": "#0b0d10",
        "lang": "pt-BR",
        "categories": ["navigation", "travel"],
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }, media_type="application/manifest+json")


SW_JS = r"""
const C='bussp-v6';
self.addEventListener('install',e=>{
  e.waitUntil(caches.open(C).then(c=>c.addAll(['/','/icon-192.png'])).then(()=>self.skipWaiting()));
});
self.addEventListener('activate',e=>{
  e.waitUntil(caches.keys().then(k=>Promise.all(k.filter(x=>x!==C).map(x=>caches.delete(x)))).then(()=>self.clients.claim()));
});
self.addEventListener('fetch',e=>{
  const r=e.request;
  if(r.method!=='GET')return;
  const u=new URL(r.url);
  if(u.pathname.startsWith('/api/')||u.pathname==='/health')return;
  if(u.origin===location.origin){
    e.respondWith(fetch(r).then(res=>{
      if(res.ok){const cp=res.clone();caches.open(C).then(c=>c.put(r,cp));}
      return res;
    }).catch(()=>caches.match(r).then(m=>m||caches.match('/'))));
  }else if(u.hostname==='unpkg.com'){
    e.respondWith(caches.match(r).then(m=>m||fetch(r).then(res=>{
      const cp=res.clone();caches.open(C).then(c=>c.put(r,cp));return res;
    })));
  }
});
"""


@app.get("/sw.js")
def sw():
    return Response(SW_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


# ───────────────────────── Interface (PWA) ─────────────────────────
HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0d10">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="BusSP">
<title>BusSP — ônibus de São Paulo ao vivo</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/icon-180.png">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
:root{--bg:#0b0d10;--panel:#12151a;--panel2:#1a1e25;--line:#262c35;--amber:#ffb300;--text:#ece9e2;--mut:#8d95a1;--ok:#3ddc84;--bad:#ff5050;--sh:220px}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font:15px/1.35 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow:hidden;overscroll-behavior:none}
button{font-family:inherit;cursor:pointer}
#map{position:fixed;inset:0;background:var(--bg)}
.leaflet-tile-pane{filter:invert(1) hue-rotate(180deg) brightness(.82) contrast(.92) saturate(.45)}
.leaflet-container{background:var(--bg);font:inherit}
.leaflet-bottom{bottom:var(--sh)}
.leaflet-control-attribution{background:rgba(11,13,16,.7)!important;color:var(--mut)!important;font-size:10px}
.leaflet-control-attribution a{color:var(--mut)!important}
.leaflet-popup-content-wrapper,.leaflet-popup-tip{background:var(--panel2);color:var(--text)}
.leaflet-popup-content{margin:10px 12px;font-size:13px;line-height:1.45}
.leaflet-popup-content a{color:var(--amber);font-weight:700}
.leaflet-tooltip{background:var(--panel2);color:var(--text);border:1px solid var(--line);box-shadow:none}
#top{position:fixed;top:0;left:0;right:0;z-index:1000;padding:calc(env(safe-area-inset-top,0px) + 8px) 10px 0;pointer-events:none}
#top>*{pointer-events:auto}
#bar{display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:0 10px;height:48px;box-shadow:0 4px 18px rgba(0,0,0,.5)}
#bar .mag{color:var(--amber);font-size:20px}
#q{flex:1;min-width:0;background:none;border:0;outline:0;color:var(--text);font-size:16px;height:100%}
#q::placeholder{color:var(--mut)}
#q::-webkit-search-cancel-button{display:none}
#qx{background:none;border:0;color:var(--mut);font-size:16px;padding:6px}
#led{font:600 11px ui-monospace,Menlo,monospace;padding:4px 8px;border-radius:99px;background:#1c2128;color:var(--mut);white-space:nowrap}
#led.ok{color:var(--ok);background:rgba(61,220,132,.1)}
#led.bad{color:var(--bad);background:rgba(255,80,80,.1)}
#alert{margin-top:8px;background:#b3201f;color:#fff;border-radius:12px;padding:10px 12px;font-weight:600;font-size:13px}
#sheet{position:fixed;left:0;right:0;bottom:0;z-index:1000;max-height:50vh;max-height:50dvh;display:flex;flex-direction:column;background:var(--panel);border-top:1px solid var(--line);border-radius:20px 20px 0 0;box-shadow:0 -8px 30px rgba(0,0,0,.55)}
#sheet.tall{max-height:84vh;max-height:84dvh}
#grip{padding:9px 0 5px;cursor:pointer;flex:none}
#grip i{display:block;width:42px;height:4px;border-radius:4px;background:#3a414c;margin:0 auto}
#sbody{overflow-y:auto;padding:0 14px calc(env(safe-area-inset-bottom,0px) + 14px);-webkit-overflow-scrolling:touch;overscroll-behavior:contain;min-height:90px}
h3{margin:14px 0 4px;font:700 11px/1 ui-monospace,Menlo,monospace;letter-spacing:.12em;text-transform:uppercase;color:var(--mut)}
.row{display:flex;align-items:center;gap:11px;padding:11px 2px;border-bottom:1px solid var(--line);cursor:pointer}
.row:active{background:var(--panel2)}
.row.sm{padding:8px 2px 8px 6px}
.grow{flex:1;min-width:0}
.t{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sub{color:var(--mut);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge{display:inline-block;background:#000;color:var(--amber);border:1px solid #5b4300;border-radius:7px;padding:3px 8px;font:800 14px ui-monospace,Menlo,monospace;text-shadow:0 0 8px rgba(255,179,0,.7);letter-spacing:.03em;white-space:nowrap}
.badge.big{font-size:18px;padding:5px 10px}
.eta{font:800 16px ui-monospace,Menlo,monospace;color:var(--amber);text-shadow:0 0 8px rgba(255,179,0,.5);white-space:nowrap}
.eta.now{color:var(--ok);text-shadow:0 0 8px rgba(61,220,132,.5)}
.dist{color:var(--mut);font:600 12px ui-monospace,Menlo,monospace;white-space:nowrap}
.ico{font-size:20px;width:30px;text-align:center}
.ico.big{font-size:26px}
.head{display:flex;align-items:center;gap:10px;padding:2px 0 8px}
.ib{background:var(--panel2);border:1px solid var(--line);color:var(--amber);border-radius:12px;width:40px;height:40px;font-size:18px;flex:none}
.btn{background:var(--panel2);border:1px solid var(--line);color:var(--text);border-radius:12px;padding:11px 14px;font:600 14px system-ui}
.btn.wide{display:block;width:100%;margin:8px 0}
.btn.amber{color:#000;background:var(--amber);border-color:var(--amber)}
.empty{color:var(--mut);padding:18px 4px;text-align:center}
.err{background:rgba(255,80,80,.12);color:#ff9d9d;border-radius:10px;padding:9px 12px;margin:6px 0;font-size:13px}
.sum{color:var(--mut);margin:2px 0 6px;font-size:13.5px}
.sum b{color:var(--amber);font-family:ui-monospace,Menlo,monospace}
.near{display:flex;align-items:center;gap:10px;background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:10px 12px;margin:8px 0;cursor:pointer}
.lbl{color:var(--amber);font:700 10.5px ui-monospace,monospace;letter-spacing:.1em;text-transform:uppercase}
.grp{padding:8px 0 4px;border-bottom:1px solid var(--line)}
.arr{color:var(--amber);font-weight:700}
.idx{color:var(--mut);font:600 11px ui-monospace,monospace;width:22px;text-align:right}
#fabs{position:fixed;right:12px;bottom:calc(var(--sh) + 30px);z-index:999;display:flex;flex-direction:column;gap:10px}
.fab{width:46px;height:46px;border-radius:50%;border:1px solid var(--line);background:var(--panel);color:var(--amber);font-size:22px;box-shadow:0 4px 14px rgba(0,0,0,.5)}
.fab.spin{animation:sp .6s linear}
@keyframes sp{to{transform:rotate(360deg)}}
.bm{width:0;height:0;overflow:visible}
.bus{position:absolute;left:0;top:0;transform:translate(-50%,-50%);background:#000;color:var(--amber);border:1.5px solid var(--amber);border-radius:8px;padding:2px 5px;font:800 11px ui-monospace,Menlo,monospace;white-space:nowrap;box-shadow:0 0 10px rgba(255,179,0,.55)}
.bus.l{border-radius:50%;font-size:14px;padding:0;line-height:1;width:26px;height:26px;display:flex;align-items:center;justify-content:center}
.me{position:absolute;width:16px;height:16px;left:0;top:0;transform:translate(-50%,-50%);border-radius:50%;background:#4da3ff;border:3px solid #fff;animation:pulse 2s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(77,163,255,.6)}70%{box-shadow:0 0 0 16px rgba(77,163,255,0)}100%{box-shadow:0 0 0 0 rgba(77,163,255,0)}}
#toast{position:fixed;left:50%;top:calc(env(safe-area-inset-top,0px) + 70px);transform:translate(-50%,-20px);background:#000;color:var(--amber);border:1px solid #5b4300;padding:9px 14px;border-radius:12px;font-size:13px;z-index:2000;opacity:0;pointer-events:none;transition:.25s;max-width:90vw;text-align:center}
#toast.on{opacity:1;transform:translate(-50%,0)}
</style>
</head>
<body>
<div id="map"></div>
<div id="top">
  <div id="bar">
    <span class="mag">⌕</span>
    <input id="q" type="search" placeholder="Linha (8000, 875C) ou parada…" autocomplete="off" autocorrect="off" enterkeyhint="search">
    <button id="qx" aria-label="Limpar" hidden>✕</button>
    <span id="led">Conectando…</span>
  </div>
  <div id="alert" hidden>⚠ Servidor sem token da SPTrans. Defina APILIB_TOKEN no Render e reinicie.</div>
</div>
<div id="fabs">
  <button class="fab" id="fabRef" aria-label="Atualizar">↻</button>
  <button class="fab" id="fabLoc" aria-label="Minha localização">◎</button>
</div>
<div id="sheet"><div id="grip"><i></i></div><div id="sbody"></div></div>
<div id="toast"></div>

<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
(function(){
'use strict';
var TILE='https://tile.openstreetmap.org/{z}/{x}/{y}.png';
var SP=[-23.5505,-46.6333];
var $=function(s){return document.querySelector(s)};
var esc=function(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})};
function hav(a,b,c,d){var R=6371000,p=Math.PI/180,x=(c-a)*p,y=(d-b)*p;var h=Math.sin(x/2)*Math.sin(x/2)+Math.cos(a*p)*Math.cos(c*p)*Math.sin(y/2)*Math.sin(y/2);return 2*R*Math.asin(Math.sqrt(h));}
function fmtD(m){return m<1000?(Math.round(m/10)*10)+' m':(m/1000).toFixed(1).replace('.',',')+' km';}
function etaTxt(m){return m==null?'—':(m<=0?'Agora':m+' min');}
function etaCls(m){return (m!=null&&m<=1)?'eta now':'eta';}
function etaChip(m){return m==null?'':'<span class="'+etaCls(m)+'">'+etaTxt(m)+'</span>';}

var tt;
function toast(m){var t=$('#toast');t.textContent=m;t.classList.add('on');clearTimeout(tt);tt=setTimeout(function(){t.classList.remove('on')},3500);}
function setLed(ok,txt){var l=$('#led');l.className=ok?'ok':'bad';l.textContent=ok?('Ao vivo '+new Date().toLocaleTimeString('pt-BR')):(txt||'offline');}

/* ── favoritos ── */
var FK='bussp:fav';
function favs(){try{return JSON.parse(localStorage.getItem(FK)||'[]')}catch(e){return []}}
function saveFavs(a){try{localStorage.setItem(FK,JSON.stringify(a))}catch(e){}}
function isFav(t,id){return favs().some(function(f){return f.t===t&&String(f.id)===String(id)})}
function toggleFav(it){
  if(!it)return;
  var a=favs(),i=a.findIndex(function(f){return f.t===it.t&&String(f.id)===String(it.id)});
  if(i>=0)a.splice(i,1);else a.unshift(it);
  saveFavs(a.slice(0,30));
}

/* ── estado ── */
var S={gen:0,view:{t:'home'},me:null,meAcc:50,outside:false,userMoved:false,fitted:false,allStops:false,
  timer:null,tick:null,redraw:null,data:null,other:null,lines:{},nearBuses:[],stops:null,stopsAt:null,stopsTs:0,err:'',stopDrawn:false,inst:null};

/* ── mapa ── */
var map=L.map('map',{zoomControl:false}).setView(SP,15);
map.attributionControl.setPrefix(false);
L.tileLayer(TILE,{maxZoom:19,attribution:'© OpenStreetMap'}).addTo(map);
var busL=L.layerGroup().addTo(map),stopL=L.layerGroup().addTo(map),lineL=L.layerGroup().addTo(map);
map.on('dragstart',function(){S.userMoved=true});

var sheetEl=$('#sheet'),sb=$('#sbody');
function updSh(){document.documentElement.style.setProperty('--sh',sheetEl.offsetHeight+'px');}
if(window.ResizeObserver)new ResizeObserver(updSh).observe(sheetEl);
updSh();
$('#grip').onclick=function(){sheetEl.classList.toggle('tall')};

function setSheet(h,keep){var st=keep?sb.scrollTop:0;sb.innerHTML=h;sb.scrollTop=st;}
function focusOn(ll,z){var h=sheetEl.offsetHeight;var p=map.project(ll,z);p.y+=h/2-30;map.setView(map.unproject(p,z),z);}
function fitAll(pts,maxZ){if(!pts.length)return;map.fitBounds(L.latLngBounds(pts),{paddingTopLeft:[30,90],paddingBottomRight:[30,sheetEl.offsetHeight+20],maxZoom:maxZ||17});}

/* ── minha posição ── */
var meM=null,meC=null,geoId=null;
function drawMe(){
  if(!S.me)return;
  if(!meM){
    meM=L.marker(S.me,{icon:L.divIcon({className:'bm',html:'<div class="me"></div>',iconSize:null}),interactive:false,keyboard:false,zIndexOffset:-100}).addTo(map);
    meC=L.circle(S.me,{radius:S.meAcc,color:'#4da3ff',weight:1,fillOpacity:.08,interactive:false}).addTo(map);
  }else{meM.setLatLng(S.me);meC.setLatLng(S.me);meC.setRadius(S.meAcc);}
}
function onGeo(p){
  var ll=[p.coords.latitude,p.coords.longitude];
  if(hav(ll[0],ll[1],SP[0],SP[1])>80000){
    if(!S.outside){S.outside=true;toast('Você está fora de São Paulo — mostrando o centro da cidade');}
    return;
  }
  var first=!S.me;
  S.me=ll;S.meAcc=Math.min(p.coords.accuracy||50,500);drawMe();
  if(first&&!S.userMoved&&S.view.t==='home')focusOn(ll,16);
}
function startGeo(manual){
  if(!navigator.geolocation){toast('Geolocalização indisponível neste aparelho');return;}
  if(geoId!==null){if(manual)toast(S.outside?'Você está fora de São Paulo':'Aguardando sinal do GPS…');return;}
  geoId=navigator.geolocation.watchPosition(onGeo,function(err){
    if(err.code===1){if(geoId!==null)navigator.geolocation.clearWatch(geoId);geoId=null;toast('Permita a localização nas configurações do navegador');}
    else if(manual)toast('Não foi possível obter a localização');
  },{enableHighAccuracy:true,maximumAge:15000,timeout:30000});
}
$('#fabLoc').onclick=function(){if(S.me){S.userMoved=false;focusOn(S.me,16);}else startGeo(true);};
$('#fabRef').onclick=function(){
  var b=$('#fabRef');b.classList.remove('spin');void b.offsetWidth;b.classList.add('spin');
  if(S.view.t==='home')loadStops(true);
  if(S.tick)S.tick();
};

/* ── API ── */
function api(p){
  return fetch(p,{headers:{Accept:'application/json'}}).then(function(r){
    if(!r.ok){
      return r.json().catch(function(){return {}}).then(function(j){
        var e=new Error(j.detail||('Erro '+r.status));e.status=r.status;throw e;
      });
    }
    return r.json();
  });
}

/* ── marcadores de ônibus ── */
var bm=new Map();
function busPop(b){
  var s='<b>'+esc(b.c||'')+'</b>';
  if(b.dest)s+='<br>→ '+esc(b.dest);
  s+='<br>Prefixo '+esc(b.p)+(b.a?' · ♿':'');
  if(b.cl&&S.view.t!=='line')s+='<br><a href="#" onclick="BusSP.line('+(+b.cl)+');return false">Ver linha</a>';
  return s;
}
function busIcon(b,mode){
  var lab=mode==='line'?'🚌':esc((b.c||'').split('-')[0]);
  return L.divIcon({className:'bm',html:'<div class="bus'+(mode==='line'?' l':'')+'">'+lab+'</div>',iconSize:null,popupAnchor:[0,-14]});
}
function drawBuses(list,mode){
  var seen={};
  list.forEach(function(b){
    var k=String(b.p);seen[k]=1;
    if(b.cl&&b.c)S.lines[b.cl]={cl:b.cl,c:b.c,d:b.dest||''};
    var m=bm.get(k);
    if(m){m.setLatLng([b.lat,b.lng]);m.setPopupContent(busPop(b));}
    else{
      m=L.marker([b.lat,b.lng],{icon:busIcon(b,mode),keyboard:false}).addTo(busL);
      m.bindPopup(busPop(b),{closeButton:false});
      bm.set(k,m);
    }
  });
  bm.forEach(function(m,k){if(!seen[k]){busL.removeLayer(m);bm.delete(k);}});
}
function clearMap(){busL.clearLayers();bm.clear();stopL.clearLayers();lineL.clearLayers();}
function stopMarker(s,big){
  var m=L.circleMarker([s.lat,s.lng],{radius:big?9:6,color:'#ffb300',weight:2,fillColor:big?'#ffb300':'#000',fillOpacity:1}).addTo(stopL);
  if(!big){m.bindTooltip(esc(s.np||''));m.on('click',function(){openStop(s)});}
  return m;
}

/* ── navegação ── */
var stack=[];
function go(v){stack.push(v);history.pushState({n:stack.length},'');render(v);}
function swap(v){
  if(stack.length)stack[stack.length-1]=v;else{stack.push(v);history.pushState({n:1},'');}
  render(v);
}
function back(){if(stack.length)history.back();else render({t:'home'});}
window.addEventListener('popstate',function(){stack.pop();render(stack[stack.length-1]||{t:'home'});});
function openStop(s){go({t:'stop',cp:+s.cp,n:s.np,e:s.ed,lat:s.lat==null?null:+s.lat,lng:s.lng==null?null:+s.lng});}
window.BusSP={line:function(cl){var i=S.lines[cl];map.closePopup();if(i)go({t:'line',cl:i.cl,c:i.c,d:i.d});}};

function render(v){
  S.gen++;clearInterval(S.timer);
  S.view=v;S.fitted=false;S.allStops=false;S.stopDrawn=false;S.data=null;S.other=null;S.tick=null;S.redraw=null;
  clearMap();
  sheetEl.classList.toggle('tall',v.t==='search');
  document.body.dataset.view=v.t;
  if(v.t==='home'){$('#q').value='';$('#qx').hidden=true;homeView();}
  else if(v.t==='search')searchView(v);
  else if(v.t==='line')lineView(v);
  else if(v.t==='stop')stopView(v);
  S.timer=setInterval(function(){if(!document.hidden&&S.tick)S.tick();},10000);
}
document.addEventListener('visibilitychange',function(){if(!document.hidden&&S.tick)S.tick();});
window.addEventListener('online',function(){toast('Conexão restabelecida');if(S.tick)S.tick();});
window.addEventListener('offline',function(){setLed(false,'sem internet');});

/* ── templates ── */
function stopAttrs(s){return 'data-act="stop" data-cp="'+esc(s.cp)+'" data-n="'+esc(s.np||'')+'" data-e="'+esc(s.ed||'')+'" data-lat="'+esc(s.lat)+'" data-lng="'+esc(s.lng)+'"';}
function lineAttrs(l){return 'data-act="line" data-cl="'+esc(l.cl)+'" data-c="'+esc(l.c)+'" data-d="'+esc(l.d||'')+'"';}
function stopRow(s){
  var ln='';
  if(s.lines&&s.lines.length)ln=' · '+esc(s.lines.slice(0,4).join(', '))+(s.lines.length>4?' +'+(s.lines.length-4):'');
  return '<div class="row" '+stopAttrs(s)+'><span class="ico">🚏</span><div class="grow"><div class="t">'+esc(s.np)+'</div><div class="sub">'+esc(s.ed||'')+ln+'</div></div>'+(s.d!=null?'<span class="dist">'+fmtD(s.d)+'</span>':'')+'</div>';
}
function lineRow(l){
  return '<div class="row" '+lineAttrs(l)+'><span class="badge">'+esc(l.c)+'</span><div class="grow"><div class="t">→ '+esc(l.d||'')+'</div><div class="sub">'+l.n+' por perto</div></div><span class="dist">'+fmtD(l.dm)+'</span></div>';
}
function favRow(f){
  if(f.t==='line')return '<div class="row" '+lineAttrs({cl:f.id,c:f.c,d:f.d})+'><span class="badge">'+esc(f.c)+'</span><div class="grow"><div class="t">→ '+esc(f.d||'')+'</div></div></div>';
  return '<div class="row" '+stopAttrs({cp:f.id,np:f.n,ed:f.e,lat:f.lat,lng:f.lng})+'><span class="ico">🚏</span><div class="grow"><div class="t">'+esc(f.n||('Parada '+f.id))+'</div><div class="sub">'+esc(f.e||'')+'</div></div></div>';
}
function curFav(){
  var v=S.view;
  if(v.t==='line')return {t:'line',id:v.cl,c:v.c,d:v.d};
  if(v.t==='stop')return {t:'stop',id:v.cp,n:v.n,e:v.e,lat:v.lat,lng:v.lng};
  return null;
}
function favBtn(){var f=curFav();return '<button class="ib" data-act="fav" aria-label="Favoritar">'+(f&&isFav(f.t,f.id)?'★':'☆')+'</button>';}

/* ── clique no painel ── */
sb.addEventListener('click',function(e){
  var el=e.target.closest('[data-act]');if(!el)return;
  var D=el.dataset;
  switch(D.act){
    case 'line':go({t:'line',cl:+D.cl,c:D.c,d:D.d});break;
    case 'stop':
      var lat=parseFloat(D.lat),lng=parseFloat(D.lng);
      go({t:'stop',cp:+D.cp,n:D.n,e:D.e,lat:isNaN(lat)?null:lat,lng:isNaN(lng)?null:lng});break;
    case 'fav':toggleFav(curFav());if(S.redraw)S.redraw();break;
    case 'all':S.allStops=!S.allStops;if(S.redraw)S.redraw();break;
    case 'other':if(S.other)swap({t:'line',cl:S.other.cl,c:S.other.c,d:S.other.d});break;
    case 'close':back();break;
    case 'install':if(S.inst){S.inst.prompt();S.inst=null;renderHome();}break;
  }
});

/* ── busca ── */
var st;
$('#q').addEventListener('input',function(){
  var q=this.value.trim();
  $('#qx').hidden=!this.value;
  clearTimeout(st);
  st=setTimeout(function(){doSearch(q)},350);
});
$('#q').addEventListener('keydown',function(e){if(e.key==='Enter')this.blur();});
$('#qx').onclick=function(){$('#q').value='';this.hidden=true;doSearch('');};
function doSearch(q){
  if(q.length<2){
    if(S.view.t==='search'){if(stack.length)back();else render({t:'home'});}
    return;
  }
  var v={t:'search',q:q};
  if(S.view.t==='search')swap(v);else go(v);
}
function searchView(v){
  var gen=S.gen;
  setSheet('<div class="empty">Buscando “'+esc(v.q)+'”…</div>');
  Promise.allSettled([api('/api/linhas?q='+encodeURIComponent(v.q)),api('/api/paradas?q='+encodeURIComponent(v.q))]).then(function(r){
    if(gen!==S.gen)return;
    var a=r[0],b=r[1];
    if(a.status==='rejected'&&b.status==='rejected'){
      setSheet('<div class="err">'+esc(a.reason&&a.reason.message||'Erro na busca')+'</div>');
      setLed(false,'offline');return;
    }
    var lines=a.status==='fulfilled'?a.value.linhas:[];
    var stops=b.status==='fulfilled'?b.value.paradas:[];
    var g=new Map();
    lines.forEach(function(l){if(!g.has(l.c))g.set(l.c,[]);g.get(l.c).push(l);});
    var h='';
    if(g.size){
      h+='<h3>Linhas</h3>';var n=0;
      g.forEach(function(arr,c){
        if(n++>=25)return;
        h+='<div class="grp"><span class="badge">'+esc(c)+'</span>'+arr.map(function(l){
          return '<div class="row sm" '+lineAttrs(l)+'><span class="arr">→</span><div class="grow"><div class="t">'+esc(l.d||('Sentido '+l.sl))+'</div></div></div>';
        }).join('')+'</div>';
      });
    }
    if(stops.length)h+='<h3>Paradas</h3>'+stops.slice(0,20).map(stopRow).join('');
    if(!h)h='<div class="empty">Nada encontrado para “'+esc(v.q)+'”.</div>';
    setSheet(h);
  });
}

/* ── home ── */
function radiusFor(){var z=map.getZoom();return z>=17?500:z>=16?800:z>=15?1300:z>=14?2000:3000;}
function nearLines(){
  var m=new Map();
  S.nearBuses.forEach(function(b){
    var e=m.get(b.cl);
    if(!e){e={cl:b.cl,c:b.c,d:b.dest,n:0,dm:1e9};m.set(b.cl,e);}
    e.n++;if(b.d<e.dm)e.dm=b.d;
  });
  return Array.from(m.values()).sort(function(a,b){return a.dm-b.dm}).slice(0,12);
}
function renderHome(){
  if(S.view.t!=='home')return;
  var h='';
  if(S.err)h+='<div class="err">'+esc(S.err)+'</div>';
  var F=favs();
  if(F.length)h+='<h3>★ Favoritos</h3>'+F.map(favRow).join('');
  h+='<h3>Paradas perto</h3>';
  if(S.stops===null)h+='<div class="empty">Procurando paradas…</div>';
  else if(!S.stops.length)h+='<div class="empty">Nenhuma parada num raio de 400 m do centro do mapa.</div>';
  else h+=S.stops.slice(0,10).map(stopRow).join('');
  var NL=nearLines();
  h+='<h3>Ônibus perto</h3>';
  if(!NL.length)h+='<div class="empty">Nenhum ônibus por aqui agora. Mova o mapa.</div>';
  else h+=NL.map(lineRow).join('');
  if(S.inst)h+='<button class="btn amber wide" data-act="install">Instalar o BusSP no celular</button>';
  setSheet(h,true);
}
function loadNear(){
  var gen=S.gen,c=map.getCenter();
  api('/api/nearby?lat='+c.lat.toFixed(5)+'&lng='+c.lng.toFixed(5)+'&r='+radiusFor()).then(function(j){
    if(gen!==S.gen)return;
    S.nearBuses=j.buses;S.err='';drawBuses(j.buses,'near');setLed(true);renderHome();
  }).catch(function(e){
    if(gen!==S.gen)return;
    S.err=e.message;setLed(false,e.status===503?'sem token':'offline');renderHome();
  });
}
function loadStops(force){
  var gen=S.gen,c=map.getCenter();
  if(!force&&S.stopsAt&&hav(c.lat,c.lng,S.stopsAt[0],S.stopsAt[1])<120&&Date.now()-S.stopsTs<60000)return;
  S.stopsAt=[c.lat,c.lng];S.stopsTs=Date.now();
  api('/api/paradas/perto?lat='+c.lat.toFixed(5)+'&lng='+c.lng.toFixed(5)+'&r=400').then(function(j){
    if(gen!==S.gen)return;
    S.stops=j.paradas;stopL.clearLayers();
    S.stops.forEach(function(s){stopMarker(s,false)});
    renderHome();
  }).catch(function(){
    if(gen!==S.gen)return;
    if(S.stops===null)S.stops=[];
    renderHome();
  });
}
function homeView(){
  S.nearBuses=[];S.stops=null;S.stopsAt=null;S.err='';
  S.redraw=renderHome;
  S.tick=function(){loadNear();loadStops(false);};
  renderHome();S.tick();
}
var mt;
map.on('moveend',function(){
  if(S.view.t!=='home')return;
  clearTimeout(mt);
  mt=setTimeout(function(){if(S.view.t==='home'){loadNear();loadStops(false);}},600);
});

/* ── linha ── */
function lineHead(v){
  var h='<div class="head"><span class="badge big">'+esc(v.c)+'</span><div class="grow"><div class="t">→ '+esc(v.d||'')+'</div><div class="sub">Linha '+esc(v.c)+'</div></div>'+favBtn()+'<button class="ib" data-act="close" aria-label="Fechar">✕</button></div>';
  if(S.other)h+='<button class="btn wide" data-act="other">⇄ Outro sentido: '+esc(S.other.d||'')+'</button>';
  return h;
}
function drawLineSheet(v,keep){
  var j=S.data,h=lineHead(v);
  if(!j){setSheet(h+'<div class="empty">Carregando…</div>',keep);return;}
  var nb=j.buses.length;
  h+='<div class="sum"><b>'+nb+'</b> ônibus em operação neste sentido</div>';
  if(!nb)h+='<div class="empty">Nenhum ônibus circulando agora neste sentido.</div>';
  if(S.me&&j.stops.length){
    var best=null,bd=1e12;
    j.stops.forEach(function(s){var d=hav(S.me[0],S.me[1],s.lat,s.lng);if(d<bd){bd=d;best=s;}});
    if(best)h+='<div class="near" '+stopAttrs(best)+'><span class="ico">🚏</span><div class="grow"><div class="lbl">Parada mais próxima de você</div><div class="t">'+esc(best.np)+'</div><div class="sub">'+fmtD(bd)+(best.ed?' · '+esc(best.ed):'')+'</div></div>'+etaChip(best.eta)+'</div>';
  }
  h+='<button class="btn wide" data-act="all">'+(S.allStops?'Ocultar paradas':'Todas as paradas ('+j.stops.length+')')+'</button>';
  if(S.allStops)h+=j.stops.map(function(s,i){
    return '<div class="row" '+stopAttrs(s)+'><span class="idx">'+(i+1)+'</span><div class="grow"><div class="t">'+esc(s.np)+'</div><div class="sub">'+esc(s.ed||'')+'</div></div>'+etaChip(s.eta)+'</div>';
  }).join('');
  setSheet(h,keep);
}
function drawLine(j,v){
  lineL.clearLayers();stopL.clearLayers();
  var pts=j.stops.map(function(s){return [s.lat,s.lng]});
  if(pts.length>1)L.polyline(pts,{color:'#ffb300',weight:4,opacity:.55}).addTo(lineL);
  j.stops.forEach(function(s){stopMarker(s,false)});
  var bl=j.buses.map(function(b){return {p:b.p,lat:b.lat,lng:b.lng,a:b.a,c:v.c,dest:v.d,cl:v.cl}});
  drawBuses(bl,'line');
  if(!S.fitted){
    var all=pts.concat(bl.map(function(b){return [b.lat,b.lng]}));
    if(all.length){fitAll(all,17);S.fitted=true;}
  }
}
function findOther(v,gen){
  api('/api/linhas?q='+encodeURIComponent(String(v.c).split('-')[0])).then(function(j){
    if(gen!==S.gen)return;
    var o=j.linhas.find(function(l){return l.c===v.c&&l.cl!==v.cl});
    if(o){S.other={cl:o.cl,c:o.c,d:o.d};if(S.redraw)S.redraw();}
  }).catch(function(){});
}
function lineView(v){
  var gen=S.gen;
  S.redraw=function(){drawLineSheet(v,true)};
  drawLineSheet(v,false);
  var load=function(){
    api('/api/linha/'+v.cl+'/detalhe').then(function(j){
      if(gen!==S.gen)return;
      S.data=j;drawLine(j,v);drawLineSheet(v,true);setLed(true);
    }).catch(function(e){
      if(gen!==S.gen)return;
      setLed(false,e.status===503?'sem token':'offline');
      if(!S.data)setSheet(lineHead(v)+'<div class="err">'+esc(e.message)+'</div>');
    });
  };
  S.tick=load;load();findOther(v,gen);
}

/* ── parada ── */
function drawStopSheet(v,keep){
  var j=S.data;
  var name=v.n||(j&&j.np)||('Parada '+v.cp);
  var lat=v.lat!=null?v.lat:(j&&j.lat),lng=v.lng!=null?v.lng:(j&&j.lng);
  var sub=v.e||'';
  if(S.me&&lat!=null&&lng!=null)sub+=(sub?' · ':'')+fmtD(hav(S.me[0],S.me[1],lat,lng))+' de você';
  var h='<div class="head"><span class="ico big">🚏</span><div class="grow"><div class="t">'+esc(name)+'</div><div class="sub">'+esc(sub)+'</div></div>'+favBtn()+'<button class="ib" data-act="close" aria-label="Fechar">✕</button></div>';
  if(!j)h+='<div class="empty">Carregando previsões…</div>';
  else if(!j.lines.length)h+='<div class="empty">Nenhuma previsão para esta parada agora.</div>';
  else h+=j.lines.map(function(l){
    var b=l.buses,f=b[0];
    var rest=b.slice(1,4).map(function(x){return etaTxt(x.mins)}).join(' · ');
    var sub2=f?(rest?'Depois: '+rest:'Único ônibus previsto'):'Sem previsão';
    if(f&&f.a)sub2+=' · ♿';
    return '<div class="row" '+lineAttrs({cl:l.cl,c:l.c,d:l.dest})+'><span class="badge">'+esc(l.c)+'</span><div class="grow"><div class="t">→ '+esc(l.dest)+'</div><div class="sub">'+esc(sub2)+'</div></div>'+(f?etaChip(f.mins):'')+'</div>';
  }).join('');
  setSheet(h,keep);
}
function drawStop(j,v){
  var lat=v.lat!=null?v.lat:j.lat,lng=v.lng!=null?v.lng:j.lng;
  var pts=[];
  if(lat!=null&&lng!=null){
    if(!S.stopDrawn){stopMarker({cp:v.cp,np:v.n,ed:v.e,lat:lat,lng:lng},true);S.stopDrawn=true;}
    pts.push([lat,lng]);
  }
  var bl=[];
  j.lines.forEach(function(l){l.buses.forEach(function(b){
    if(b.lat==null||b.lng==null)return;
    bl.push({p:b.p,lat:b.lat,lng:b.lng,c:l.c,dest:l.dest,cl:l.cl,a:b.a});
    if(b.mins!=null&&b.mins<=25)pts.push([b.lat,b.lng]);
  });});
  drawBuses(bl,'near');
  if(!S.fitted&&pts.length){fitAll(pts,17);S.fitted=true;}
}
function stopView(v){
  var gen=S.gen;
  S.redraw=function(){drawStopSheet(v,true)};
  if(v.lat!=null&&v.lng!=null){
    stopMarker({cp:v.cp,np:v.n,ed:v.e,lat:v.lat,lng:v.lng},true);S.stopDrawn=true;
    focusOn([v.lat,v.lng],17);
  }
  drawStopSheet(v,false);
  var load=function(){
    api('/api/parada/'+v.cp+'/previsao').then(function(j){
      if(gen!==S.gen)return;
      if(!v.n&&j.np)v.n=j.np;
      S.data=j;drawStop(j,v);drawStopSheet(v,true);setLed(true);
    }).catch(function(e){
      if(gen!==S.gen)return;
      setLed(false,e.status===503?'sem token':'offline');
      if(!S.data){
        drawStopSheet(v,false);
        sb.insertAdjacentHTML('beforeend','<div class="err">'+esc(e.message)+'</div>');
      }
    });
  };
  S.tick=load;load();
}

/* ── instalação / service worker ── */
window.addEventListener('beforeinstallprompt',function(e){e.preventDefault();S.inst=e;if(S.view.t==='home')renderHome();});
if('serviceWorker' in navigator){window.addEventListener('load',function(){navigator.serviceWorker.register('/sw.js').catch(function(){});});}

/* ── início ── */
fetch('/api/status').then(function(r){return r.json()}).then(function(j){
  if(!j.configured){$('#alert').hidden=false;setLed(false,'sem token');}
  if(j.center&&!S.me)map.setView(j.center,15);
}).catch(function(){});
render({t:'home'});
startGeo(false);
})();
</script>
</body>
</html>
"""


@app.api_route("/", methods=["GET", "HEAD"])
async def index():
    return HTMLResponse(HTML, headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
