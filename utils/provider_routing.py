# -*- coding: utf-8 -*-
"""provider_routing.py - Scelta dell'endpoint OpenRouter (provider) per modello.

Perche' esiste
--------------
Uno slug OpenRouter (es. ``deepseek/deepseek-v4.1-flash``) non identifica UN
servizio: identifica N endpoint, serviti da provider diversi, con prezzi,
velocita' e affidabilita' diverse. Senza preferenze il gateway sceglie lui, e
la scelta non e' ne' stabile ne' ottimale per noi.

Qui costruiamo una classifica locale degli endpoint combinando quattro assi:
  * costo         - prezzo prompt+completion, normalizzato sul piu' economico;
  * velocita'     - EWMA di latenza MISURATA sul campo + prior dal service_tier;
  * affidabilita' - uptime come FILTRO duro sotto soglia + fattore morbido
                   moltiplicativo sopra soglia (non come termine pesato);
  * qualita'      - quantizzazione (fp8/fp16 meglio di fp4/mxfp4).
La classifica viene passata come ``provider.order`` lasciando
``allow_fallbacks`` attivo: se il preferito e' giu' o lento il gateway passa al
successivo senza far fallire la chiamata.

Nota sulle metriche OpenRouter: i campi ``latency_last_30m`` e
``throughput_last_30m`` esistono nello schema ma oggi tornano ``null`` per tutti
i modelli osservati. Per questo la velocita' reale la misuriamo noi
(``record_call``) e la usiamo come segnale primario appena c'e' storia.

Tutto e' best-effort: qualunque errore qui non deve mai rompere una chiamata LLM.
"""
import json
import os
import threading
import time
import urllib.request

from core.core_io import BASE_DIR, log_error
from core.memory_store import get_config

API_BASE = "https://openrouter.ai/api/v1/models/{slug}/endpoints"
CACHE_PATH = os.path.join(BASE_DIR, ".provider_cache.json")
DEFAULT_TTL_H = 6.0

_LOCK = threading.Lock()
_MEM = {"models": {}, "local": {}}
_LOADED = False

# Prior di velocita' per service_tier dichiarato dall'endpoint.
_TIER_SPEED = {"priority": 1.0, "standard": 0.70, "flex": 0.45, "spot": 0.35}

# Curva del costo (<1 comprime la scala dei prezzi relativi): senza compressione
# il provider piu' economico vale ~1 e tutti gli altri ~min/max -> l'asse diventa
# un criterio quasi binario invece che graduato.
COST_CURVE_DEFAULT = 0.75

# Quanto pesa l'affidabilita' come fattore moltiplicativo sopra la soglia minima.
# Con k=2 un uptime del 95% costa il 10% di punteggio, il 99% solo il 2%.
UPTIME_SOFT_DEFAULT = 2.0

# Soglia minima di uptime (percento) sotto la quale l'endpoint viene scartato.
MIN_UPTIME_PCT_DEFAULT = 90.0
# Punteggio neutro quando il prezzo non e' dichiarato.
COST_UNKNOWN_SCORE = 0.5
# Pavimento del fattore affidabilita' (evita di azzerare un endpoint).
UP_FACTOR_FLOOR_MIN = 0.5

# Punteggio qualita' per quantizzazione (1.0 = pesi pieni).
_QUANT_SCORE = {"fp16": 1.0, "bf16": 1.0, "fp8": 0.95, "int8": 0.90,
                "nvfp4": 0.85, "fp4": 0.85, "mxfp4": 0.82, "int4": 0.80}


# --- config ------------------------------------------------------------------
def _cfg_float(key, default):
    try:
        raw = get_config(key, None)
        if raw is None or str(raw).strip() == "":
            return float(default)
        return float(raw)
    except Exception:
        return float(default)


def _cfg_bool(key, default=True):
    try:
        raw = get_config(key, None)
        if raw is None:
            return default
        return str(raw).strip().lower() not in ("0", "false", "no", "off", "")
    except Exception:
        return default


# --- cache su disco ----------------------------------------------------------
def _load_cache():
    global _LOADED
    if _LOADED:
        return _MEM
    with _LOCK:
        if _LOADED:
            return _MEM
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                _MEM["models"] = data.get("models") or {}
                _MEM["local"] = data.get("local") or {}
        except Exception:
            pass
        _LOADED = True
    return _MEM


def _save_cache():
    try:
        with _LOCK:
            payload = json.dumps({"models": _MEM["models"], "local": _MEM["local"]},
                                 ensure_ascii=False)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, CACHE_PATH)
    except Exception as e:
        log_error("provider_routing_save", e)


# --- catalogo endpoint -------------------------------------------------------
def fetch_endpoints(slug, ttl_h=None):
    """Endpoint del modello, con cache su disco (default 6h)."""
    if not slug or "/" not in slug:
        return []
    ttl = _cfg_float("provider_cache_ttl_h", DEFAULT_TTL_H) if ttl_h is None else ttl_h
    cache = _load_cache()
    entry = cache["models"].get(slug) or {}
    ts = float(entry.get("ts") or 0)
    if entry.get("endpoints") and (time.time() - ts) < ttl * 3600:
        return entry["endpoints"]
    try:
        req = urllib.request.Request(API_BASE.format(slug=slug),
                                     headers={"User-Agent": "Astral/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.load(resp)
        eps = (data.get("data") or {}).get("endpoints") or []
        if eps:
            cache["models"][slug] = {"ts": time.time(), "endpoints": eps}
            _save_cache()
            return eps
    except Exception as e:
        log_error("provider_routing_fetch", e)
    return entry.get("endpoints") or []


# --- punteggi -----------------------------------------------------------------
def _provider_slug(ep):
    tag = str(ep.get("tag") or "").strip().lower()
    if tag:
        return tag.split("/")[0]
    return str(ep.get("provider_name") or "").strip().lower().replace(" ", "")


def _price(ep):
    p = ep.get("pricing") or {}
    try:
        return float(p.get("prompt") or 0) + float(p.get("completion") or 0)
    except Exception:
        return 0.0


def _speed_prior(ep):
    tier = str(ep.get("service_tier") or "standard").lower()
    score = _TIER_SPEED.get(tier, 0.70)
    tag = str(ep.get("tag") or "").lower()
    if "turbo" in tag or "fast" in tag:
        score = min(1.0, score + 0.15)
    lat = ep.get("latency_last_30m")
    if isinstance(lat, (int, float)) and lat > 0:
        score = max(score, 1.0 / (1.0 + float(lat) / 1000.0))
    thr = ep.get("throughput_last_30m")
    if isinstance(thr, (int, float)) and thr > 0:
        score = max(score, float(thr) / (float(thr) + 50.0))
    return score


def _local_latency(slug, provider):
    cache = _load_cache()
    rec = (cache["local"].get(slug) or {}).get(provider) or {}
    ms = rec.get("ewma_ms")
    if isinstance(ms, (int, float)) and ms > 0 and int(rec.get("samples") or 0) >= 2:
        return float(ms)
    return None


def _speed_score(slug, provider, ep):
    prior = _speed_prior(ep)
    ms = _local_latency(slug, provider)
    if ms is None:
        return prior
    measured = 1.0 / (1.0 + ms / 1000.0)
    return 0.65 * measured + 0.35 * prior


def _uptime_score(ep):
    for key in ("uptime_last_1d", "uptime_last_30m"):
        v = ep.get(key)
        if isinstance(v, (int, float)):
            return max(0.0, min(1.0, float(v) / 100.0))
    return 0.90


def rank_providers(slug, ttl_h=None):
    """Provider del modello ordinati dal migliore al peggiore (score 0-1)."""
    eps = fetch_endpoints(slug, ttl_h)
    if not eps:
        return []
    # Profilo bilanciato: costo .40 / velocita' .35 / qualita' .10.
    # L'affidabilita' NON e' un termine pesato (era quasi costante e diluiva
    # gli altri assi): e' un filtro duro sotto soglia + fattore morbido sopra.
    w_cost = _cfg_float("provider_w_cost", 0.40)
    w_speed = _cfg_float("provider_w_speed", 0.35)
    w_quant = _cfg_float("provider_w_quant", 0.10)
    tot = w_cost + w_speed + w_quant
    if tot <= 0:
        w_cost, w_speed, w_quant, tot = 0.40, 0.35, 0.10, 0.85
    max_mult = _cfg_float("provider_max_price_mult", 3.0)
    min_up_pct = _cfg_float("provider_min_uptime", MIN_UPTIME_PCT_DEFAULT)
    curve = _cfg_float("provider_cost_curve", COST_CURVE_DEFAULT)
    up_k = _cfg_float("provider_uptime_weight", UPTIME_SOFT_DEFAULT)

    positive = [p for p in (_price(e) for e in eps) if p > 0]
    min_price = min(positive) if positive else 0.0

    best = {}
    for ep in eps:
        status = ep.get("status")
        if isinstance(status, int) and status != 0:
            continue
        prov = _provider_slug(ep)
        if not prov:
            continue
        price = _price(ep)
        if min_price > 0 and price > 0 and max_mult > 0 and price > min_price * max_mult:
            continue
        up = _uptime_score(ep)
        if min_up_pct > 0 and up * 100.0 < min_up_pct:
            continue
        # Curva compressa: senza esponente la scala dei prezzi relativi e'
        # iperbolica e l'asse diventa quasi binario (1 per il piu' economico).
        cost_score = ((min_price / price) ** curve) if (price > 0 and min_price > 0) else COST_UNKNOWN_SCORE
        quant_raw = str(ep.get("quantization") or "").strip().lower()
        quant = _QUANT_SCORE.get(quant_raw)
        parts = [(w_cost, cost_score), (w_speed, _speed_score(slug, prov, ep))]
        if quant is not None:
            parts.append((w_quant, quant))
        denom = sum(w for w, _ in parts)
        base_score = (sum(w * s for w, s in parts) / denom) if denom > 0 else COST_UNKNOWN_SCORE
        # Affidabilita' come fattore morbido: uptime pieno -> nessuna penalita'.
        score = base_score * max(UP_FACTOR_FLOOR_MIN,
                                 1.0 - (1.0 - up) * max(up_k, UP_FACTOR_FLOOR_MIN))
        row = {"provider": prov, "score": round(score, 4), "price": price,
               "quantization": ep.get("quantization"),
               "service_tier": ep.get("service_tier"), "tag": ep.get("tag"),
               "uptime": round(up * 100.0, 2),
               "base_score": round(base_score, 4),
               "uptime_factor": round(max(UP_FACTOR_FLOOR_MIN,
                                          1.0 - (1.0 - up) * max(up_k,
                                                                UP_FACTOR_FLOOR_MIN)),
                                      4),
               "uptime_1d": ep.get("uptime_last_1d")}
        prev = best.get(prov)
        if prev is None or row["score"] > prev["score"]:
            best[prov] = row
    return sorted(best.values(), key=lambda r: r["score"], reverse=True)


# --- API usata da llm_core ----------------------------------------------------
def provider_preferences(slug):
    """Blocco ``provider`` da passare in extra_body, o None se non applicabile."""
    if not _cfg_bool("provider_routing_enabled", True):
        return None
    try:
        ranked = rank_providers(slug)
    except Exception as e:
        log_error("provider_routing_rank", e)
        return None
    if not ranked:
        return None
    limit = int(_cfg_float("provider_order_limit", 6))
    order = [r["provider"] for r in ranked[:max(1, limit)]]
    return {"order": order, "allow_fallbacks": True}


def provider_of(response):
    """Provider che ha effettivamente servito la risposta (best-effort)."""
    v = getattr(response, "provider", None)
    if isinstance(v, str) and v:
        return v.strip().lower()
    extra = getattr(response, "model_extra", None)
    if isinstance(extra, dict):
        v = extra.get("provider")
        if isinstance(v, str) and v:
            return v.strip().lower()
    return ""


def record_call(slug, provider, latency_ms, ok=True):
    """Registra latenza misurata per (modello, provider): alimenta lo score velocita'."""
    if not slug or not provider:
        return False
    try:
        cache = _load_cache()
        per_model = cache["local"].setdefault(slug, {})
        rec = per_model.setdefault(provider, {"ewma_ms": 0.0, "samples": 0, "errors": 0})
        if ok and isinstance(latency_ms, (int, float)) and latency_ms > 0:
            alpha = 0.30
            prev = float(rec.get("ewma_ms") or 0)
            rec["ewma_ms"] = (float(latency_ms) if prev <= 0
                              else alpha * float(latency_ms) + (1 - alpha) * prev)
            rec["samples"] = int(rec.get("samples") or 0) + 1
        elif not ok:
            rec["errors"] = int(rec.get("errors") or 0) + 1
        rec["ts"] = time.time()
        _save_cache()
        return True
    except Exception as e:
        log_error("provider_routing_record", e)
        return False


def describe(slug):
    """Vista testuale della classifica (per CLI / diagnostica)."""
    ranked = rank_providers(slug)
    if not ranked:
        return "provider_routing: nessun endpoint per %s" % slug
    lines = ["provider_routing %s (%d provider)" % (slug, len(ranked))]
    for i, r in enumerate(ranked, 1):
        lines.append("  %2d. %-16s score=%.3f price=%.3g q=%-6s tier=%-8s up1d=%s"
                     % (i, r["provider"], r["score"], r["price"],
                        r["quantization"], r["service_tier"], r["uptime_1d"]))
    return "\n".join(lines)
