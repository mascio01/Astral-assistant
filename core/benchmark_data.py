# -*- coding: utf-8 -*-
# benchmark_data.py - Sorgenti REALI dei punteggi per il routing dinamico.
#
# Fonti (verificate 2026-09-14):
#  1) LiveBench: file statici alla root di https://livebench.ai/
#     table_{YYYY_MM_DD}.csv + categories_{YYYY_MM_DD}.json
#     La release corrente e' l'ULTIMO elemento dell'array di date (variabile
#     minified "pe") dentro static/js/main.<hash>.js (verificare in .lb_sync_state.json).
#     Salviamo la release nota in .lb_sync_state.json -> path dei file noti.
#  2) OpenRouter: https://openrouter.ai/api/v1/models (API pubblica, no key).
#     FONTE UNICA e REALE per il PREZZO (pricing prompt/completion in $/token)
#     + contesto. (Punto 5 del brief: il prezzo si considera valido solo qui.)
#
# Intreccio (punto 1): modelli LiveBench -> ID OpenRouter via normalizzazione
# nome + fuzzy match (difflib). Categorie in comune usate (punto 2):
#   coding, reasoning, math, language, data_analysis, agentic_coding, if
# Parafrasi per il routing (punto 3): SOLO 3 gruppi (i restanti restano dati grezzi):
#   codice        -> coding  (media di Coding + Agentic Coding)
#   conversazione -> language
#   ragionamento  -> reasoning  (disponibile per estensioni future)
# Prezzo: SOLO OpenRouter (scala 0-10, 10 = economico). Affidabilita: IF (LB).
# Sync (punto 4): thread non bloccante con TTL 36h; file di stato e cache su disco.

import csv
import difflib
import glob
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

from core.core_io import log_error

# Il modulo vive in core/: la root del progetto e' il livello superiore.
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(BASE_DIR, ".lb_sync_state.json")
OR_CACHE = os.path.join(BASE_DIR, ".or_models_cache.json")
LB_BASE = "https://livebench.ai"
# Il bundle JS di LiveBench ha un hash nel nome che cambia ad ogni deploy:
# l'URL viene risolto dinamicamente dalla homepage (fallback: ultimo noto).
LB_RELEASES_URL_FALLBACK = LB_BASE + "/static/js/main.f4698f08.js"
OR_MODELS_URL = "https://openrouter.ai/api/v1/models"
SYNC_TTL = 36 * 3600  # 36 ore per prezzi e LiveBench
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# --- Parafrasi categorie Astral <- macro LiveBench ---------------------------
# LiveBench cambia le proprie macro ad ogni generazione (v1 aveva language/if,
# v2 ha research/design/data_analysis/long_agentic/browser). Invece di leggere UNA
# colonna fissa per categoria (che si rompe quando la colonna sparisce), ogni
# categoria di routing e' definita come COMPOSIZIONE PESATA delle macro correnti.
# Le chiavi sono i nomi normalizzati letti da categories.json della release:
# aggiungere una nuova macro qui basta per farla entrare nei punteggi.
COMPOSIZIONI_CATEGORIE = {
    # codice -> coding resta diretto e stabile tra le generazioni.
    "codice": {"coding": 1.00},
    # conversazione era language (=qualità linguistica generale): la si ricostruisce
    # come sintesi informativa/contenutistica/responsive sulle tre nuove dimensioni.
    "conversazione": {"research": 0.45, "design": 0.30, "data_analysis": 0.25},
}
# Categorie che leggono una singola macro reale del benchmark.
CATEGORIE_MACRO_DIRETTE = {"ragionamento": "reasoning"}
GRUPPI_ROUTING = ["coding", "language", "reasoning"]
GROUP_ROUTING = {
    "codice": "coding",
    "conversazione": "language",
    "misto": "reasoning",
    "ragionamento": "reasoning",
}
def comporre_macro(lb_scores: dict) -> dict:
    """Deriva le categorie Astral dalle macro LiveBench disponibili.

    Ritorna {nome_categoria_astral: score 0-10}. Regola scalabile:
      1. ogni categoria con composizione pesata usa le macro presenti;
      2. le categorie a macro diretta leggono quella colonna;
      3. se una macro attesa manca, il peso viene rinormalizzato su quelle
         presenti (cosi' un cambio di schema non azzera il punteggio).
    Nessuna dipendenza da nomi di colonna hardcoded fuori da queste tabelle.
    """
    lb = lb_scores or {}
    out = {}
    for cat, pesi in COMPOSIZIONI_CATEGORIE.items():
        num = den = 0.0
        for macro, w in pesi.items():
            v = lb.get(macro)
            if v is None:
                continue
            num += float(v) * w
            den += w
        if den > 0:
            out[cat] = round(num / den, 2)
    for cat, macro in CATEGORIE_MACRO_DIRETTE.items():
        if lb.get(macro) is not None:
            out[cat] = round(float(lb[macro]), 2)
    # 'affidabilita' (asse di robustezza/istruzioni): in v1 era la macro 'if',
    # ora assente. La si approssima con la media delle dimensioni piu' solide e
    # meno 'creative' disponibili, senza inventare una colonna che non esiste.
    rif = [lb[k] for k in ("reasoning", "coding", "data_analysis") if lb.get(k) is not None]
    if rif:
        out["affidabilita"] = round(sum(rif) / len(rif), 2)
    return out


_state = {}
_lock = threading.RLock()


def _read_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_state():
    """Salva lo stato su disco. Chiamare SOLO tenendo _lock."""
    try:
        keys = ("synced", "lb_release", "release_checked", "lb_release_known")
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: _state.get(k) for k in keys}, f)
    except Exception:
        pass


_state = {"synced": 0.0, "lb_release": None, "release_checked": 0.0,
          "lb_release_known": None, "models": None, "thread": None}
_state.update(_read_state())


def _http_get(url: str, timeout: int = 20, binary: bool = False):
    """GET con urllib e fallback curl.exe (utile dietro Cloudflare).
    Ritorna (payload, status) oppure (None, 0)."""
    raw = None
    status = 0
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except Exception:
        raw = None
    if raw is None:
        try:
            p = subprocess.run(["curl", "-sS", "-L", "--max-time", str(timeout),
                                "-A", _UA, url], capture_output=True,
                               timeout=timeout + 5)
            if p.returncode == 0 and p.stdout:
                raw = p.stdout
                status = 200
        except Exception:
            return None, 0
    if raw is None:
        return None, 0
    return (raw if binary else raw.decode("utf-8", "replace")), status


# ---------------------------------------------------------------- LiveBench --
def _macro(cat: str) -> str:
    return re.sub(r"\s+", "_", (cat or "").strip().lower())


def _lb_files():
    """Ultima coppia (table, categories) gia' scaricata, ordinata per release."""
    tabs = sorted(glob.glob(os.path.join(BASE_DIR, ".lb_table_*.csv")))
    cats = sorted(glob.glob(os.path.join(BASE_DIR, ".lb_categories_*.json")))
    if not tabs or not cats:
        return None, None
    return tabs[-1], cats[-1]


def _lb_bundle_url() -> str:
    """URL del bundle JS corrente: l'hash nel nome cambia ad ogni deploy, quindi
    lo si risolve dalla homepage e lo si memorizza nello stato (fallback: ultimo
    noto). Evita il 404 da URL hardcoded obsoleto."""
    with _lock:
        cached = _state.get("lb_bundle_url")
    if cached:
        return cached
    page, status = _http_get(LB_BASE + "/", timeout=20)
    url = None
    if status == 200 and page:
        found = re.findall(r'/static/js/main\.[A-Za-z0-9]+\.js', page)
        if found:
            url = LB_BASE + found[0]
    if not url:
        url = LB_RELEASES_URL_FALLBACK
    with _lock:
        _state["lb_bundle_url"] = url
        try:
            _write_state()
        except Exception:
            pass
    return url


def _last_release():
    """Release LiveBench corrente: ultimo elemento dell'array di release nel
    bundle JS. Cache 36h; la release nota resta anche offline."""
    with _lock:
        last = _state.get("release_checked", 0.0)
    if time.time() - last < SYNC_TTL and _state.get("lb_release_known"):
        return _state.get("lb_release_known")
    body, status = _http_get(_lb_bundle_url())
    rel = None
    if status == 200 and body:
        # LiveBench 1.0: array di date ISO ("2024-06-24", ...).
        arrays = re.findall(r"\[(\"20\d{2}-\d{2}-\d{2}\"(?:,\"20\d{2}-\d{2}-\d{2}\")+)\]", body)
        best = None
        for a in arrays:
            dates = [d.strip('"') for d in a.split(",")]
            if len(dates) >= 5 and (best is None or dates[-1] > best[-1]):
                best = dates
        if best:
            rel = best[-1]
        # LiveBench 2.0: array di label compatte ("20261014"). Vince la piu'
        # recente tra le due generazioni.
        # NB: il gruppo cattura l'INTERO array, non il primo elemento: con
        # `\["(20\d{6})"(?:,...)*\]` findall restituiva solo la prima data e la
        # release restava congelata alla prima voce (bug: 2026-10-14 invece di
        # 2026-12-16). Si prende esplicitamente l'ultima label dell'array.
        compact = re.findall(r'\[("(?:20\d{6}")(?:,"20\d{6}")*)\]', body)
        for c in compact:
            labels = re.findall(r'20\d{6}', c)
            if not labels:
                continue
            last = labels[-1]
            iso = "%s-%s-%s" % (last[:4], last[4:6], last[6:])
            if rel is None or iso > rel:
                rel = iso
    with _lock:
        _state["release_checked"] = time.time()
        if rel:
            _state["lb_release_known"] = rel
            _write_state()
    return rel or _state.get("lb_release_known")


def _fetch_release(rel: str) -> bool:
    """Scarica table+categories della release; scrive SOLO se entrambi ok.

    G02: i nomi salvati su disco DEVONO essere compatibili con _lb_files()
    (".lb_table_<d>.csv" e ".lb_categories_<d>.json"). Il nome remoto
    ("table_<d>.csv") e il nome locale (dot-prefixed, con estensione) sono
    due cose diverse: tenerli separati in una tabella evita di nuovo lo
    scollamento che rendeva la release scaricata invisibile al lettore.
    """
    d = rel.replace("-", "_")
    compact = rel.replace("-", "")
    # LiveBench 2.0 serve i dati da /data/<YYYYMMDD>/{table,categories}.csv|json;
    # LiveBench 1.0 da /v1/ o dalla root con nome table_<YYYY_MM_DD>.csv.
    layouts = (
        ("data/%s/table.csv" % compact, "data/%s/categories.json" % compact),
        ("v1/table_%s.csv" % d, "v1/categories_%s.json" % d),
        ("table_%s.csv" % d, "categories_%s.json" % d),
    )

    def _valid(txt):
        return bool(txt) and not txt.lstrip().startswith("<!DOCTYPE") \
            and not txt.lstrip().startswith("<html")

    got = {}
    for table_name, cat_name in layouts:
        tbody, tst = _http_get(LB_BASE + "/" + table_name)
        if tst != 200 or not _valid(tbody):
            continue
        cbody, cst = _http_get(LB_BASE + "/" + cat_name)
        if cst != 200 or not _valid(cbody):
            continue
        got["table"] = tbody
        got["categories"] = cbody
        break
    if "table" not in got or "categories" not in got:
        return False
    targets_save = (".lb_table_%s.csv" % d, ".lb_categories_%s.json" % d)
    for suffix, local in zip(("table", "categories"), targets_save):
        try:
            with open(os.path.join(BASE_DIR, local), "w",
                      encoding="utf-8", newline="") as f:
                f.write(got[suffix])
        except Exception as e:
            log_error("benchmark_data/save_release", e)
            return False
    with _lock:
        _state["lb_release"] = d
        _write_state()
    _invalidate_knowledge_map()
    return True

def _invalidate_knowledge_map():
    """KM03: dopo una sync riuscita lo snapshot della knowledge map e' obsoleto.
    Best-effort: un errore dell'indice non deve far fallire la sincronizzazione."""
    try:
        from core import knowledge_map
        knowledge_map.invalidate()
    except Exception as e:
        log_error("benchmark_data/knowledge_map_invalidate", e)


def _load_lb():
    """{modello_livebench: {macro_categoria: score 0-10}}, release."""
    table_path, cat_path = _lb_files()
    if not table_path or not cat_path:
        return {}, None
    try:
        with open(cat_path, "r", encoding="utf-8-sig") as f:
            cats = json.load(f)
    except Exception:
        cats = {}
    raw = {}
    try:
        with open(table_path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                name = (row.get("model") or "").strip()
                if name:
                    raw[name] = row
    except Exception as e:
        log_error("benchmark_data/lb_table", e)
        return {}, None
    m = re.search(r"(\d{4}_\d{2}_\d{2})", os.path.basename(table_path))
    release = m.group(1) if m else None
    out = {}
    for name, row in raw.items():
        agg = {}
        for cat, subs in (cats or {}).items():
            vals = []
            for s in subs:
                v = row.get(s)
                if v in (None, ""):
                    continue
                try:
                    vals.append(float(v))
                except (TypeError, ValueError):
                    pass
            if vals:
                agg[_macro(cat)] = sum(vals) / len(vals)
        out[name] = agg
    for agg in out.values():  # scala 0-100 -> 0-10 se necessario
        if max(agg.values(), default=0) > 15:
            for k in agg:
                agg[k] = agg[k] / 10.0
    return out, release


# -------------------------------------------------------------- OpenRouter --
def _sync_openrouter(timeout: int = 8) -> bool:
    body, status = _http_get(OR_MODELS_URL, timeout=timeout)
    models = None
    if status == 200 and body:
        try:
            models = (json.loads(body) or {}).get("data") or []
        except Exception:
            models = None
    if not models:
        return False
    slim = []
    for m in models:
        pr = m.get("pricing") or {}
        if m.get("id") and pr.get("prompt") is not None:
            slim.append({"id": m["id"], "name": m.get("name") or m["id"],
                         "context_length": m.get("context_length") or 0,
                         "prompt": pr.get("prompt"), "completion": pr.get("completion"),
                         # Prezzo dei token di input serviti dalla cache del
                         # provider (~10x piu' economico): senza questo campo la
                         # stima di costo sovrastima l'input ripetuto.
                         "input_cache_read": pr.get("input_cache_read"),
                         "input_cache_write": pr.get("input_cache_write")})
    if not slim:
        return False
    # Arricchimento provider: per ogni modello del pool operativo scarichiamo
    # gli endpoints (provider con prezzi, latenza, uptime, throughput). Questi
    # dati servono al costo medio ponderato intelligente e alla scelta del
    # provider a runtime. Un solo fetch extra per modello, TTL 36h come il resto.
    _fetch_endpoints(slim, timeout=timeout)
    try:
        with open(OR_CACHE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "models": slim}, f)
        return True
    except Exception as e:
        log_error("benchmark_data/or_cache", e)
        return False


def _fetch_endpoints(slim: list, timeout: int = 8) -> None:
    """Arricchisce ogni entry di ``slim`` con la chiave ``endpoints``: lista dei
    provider OpenRouter per quel modello, con pricing (USD/token), latenza,
    throughput e uptime reali. Fallisce in silenzio (endpoints = []) se l'API
    non risponde: il routing usa il prezzo aggregato come fallback.
    """
    for m in slim:
        mid = m.get("id")
        if not mid:
            continue
        try:
            body, status = _http_get(OR_MODELS_URL + "/" + mid + "/endpoints",
                                     timeout=timeout)
            if status != 200 or not body:
                m["endpoints"] = []
                continue
            data = (json.loads(body) or {}).get("data") or {}
            eps = data.get("endpoints") or []
            out = []
            for e in eps:
                pr = e.get("pricing") or {}
                try:
                    p = float(pr.get("prompt") or 0)
                    c = float(pr.get("completion") or 0)
                except (TypeError, ValueError):
                    continue
                if p <= 0 and c <= 0:
                    continue
                # Prezzo di cache per-provider: l'API endpoints lo espone in
                # pricing.input_cache_read ed e' l'unico dato corretto per i
                # modelli con forte cache-hit (il valore a livello modello e'
                # un aggregato che sottostima il costo reale).
                try:
                    _cr = pr.get("input_cache_read")
                    cr = float(_cr) if _cr is not None else None
                except (TypeError, ValueError):
                    cr = None
                out.append({
                    "provider": e.get("provider_name") or e.get("name") or "?",
                    "prompt": p,
                    "completion": c,
                    "input_cache_read": cr,
                    "latency": e.get("latency_last_30m"),
                    "throughput": e.get("throughput_last_30m"),
                    "uptime_5m": e.get("uptime_last_5m"),
                    "uptime_1d": e.get("uptime_last_1d"),
                    "status": e.get("status"),
                    "quantization": e.get("quantization"),
                    "context_length": e.get("context_length"),
                })
            m["endpoints"] = out
        except Exception:
            m["endpoints"] = []


def _load_openrouter() -> list:
    data = None
    try:
        with open(OR_CACHE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = None
    if not (data and time.time() - data.get("ts", 0) < SYNC_TTL):
        if _sync_openrouter():
            try:
                with open(OR_CACHE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = None
    if not data:
        return []
    out = []
    for m in data.get("models", []):
        try:
            p = float(m.get("prompt") or 0)
            c = float(m.get("completion") or 0)
        except (TypeError, ValueError):
            continue
        mm = dict(m)
        mm["prompt"], mm["completion"] = p, c
        mm["_usd"] = 0.75 * p + 0.25 * c  # blend 3:1 input/output
        out.append(mm)
    return out


def _cost_score(usd_per_token: float) -> float:
    """Scala 0-10 (10 = economico), log su prezzo blended $/token.
    Calibrazione: gratis=10, $0.10/M=8.5, $1/M=6.5, $10/M=4.5, $50/M~3.
    (10 = 6.5 - 2*log10(prezzo blended in $/Mtoken))"""
    if not usd_per_token or usd_per_token <= 0:
        return 10.0
    return round(max(0.0, min(10.0, -5.5 - 2.0 * math.log10(usd_per_token))), 2)


# ---------------------------------------------------------------- Intreccio --
def normalize_name(name: str) -> str:
    """Normalizza un nome modello per l'intreccio LB<->OR: toglie vendor,
    varianti, date, suffissi di reasoning-effort e unifica '.'/'-'.
    NB: LiveBench scrive '-max' quando usa il modello al massimo della
    potenza di calcolo: NON e' una variante di modello, va rimosso."""
    s = (name or "").lower().strip()
    s = re.sub(r":.*$", "", s)                       # varianti :free/:batch/...
    s = re.sub(r"^[~a-z0-9_-]+/", "", s)             # prefisso vendor (x-ai/, anthropic/, ...)
    s = re.sub(r"-20\d{2}-\d{2}-\d{2}", "", s)        # date ovunque (-2025-12-11-...)
    s = re.sub(r"-20\d{6,}", "", s)                   # date compatte ovunque (-20251101...)
    for _ in range(3):                               # suffissi effort/limiter (ripetuti)
        s = re.sub(r"-(thinking|auto|high|medium|low|xhigh|effort|max|64k|128k|256k|latest)$", "", s)
    s = s.replace(".", "-")                           # claude-opus-4.5 == claude-opus-4-5
    s = re.sub(r"-+", "-", s).strip("-")
    return s


def _family_core(name: str) -> str:
    """Chiave di FAMIGLIA: vendor e cifre di versione rimossi.

    'openai/gpt-6-luna' e 'openai/gpt-5.6-luna' -> 'gpt-luna'. Serve a far
    ereditare i punteggi LiveBench a un id nuovo della stessa IA (es. gpt-6-luna
    da gpt-5.6-luna) quando il nome esatto non compare nella tabella.
    """
    s = re.sub(r"^.*/", "", name or "")
    s = re.sub(r"\d+(\.\d+)*", "", s)
    return re.sub(r"-+", "-", s).strip("-")


def match_lb_to_openrouter(lb_names: list, or_ids: list) -> dict:
    """lb_name -> or_id: diretto, normalizzato, fuzzy (cutoff 0.8, no ':variant')."""
    res = {}
    norm_or = {}
    for m in or_ids:
        if ":" not in m:  # evita varianti :batch/:free nel matching
            k = normalize_name(m)
            cur = norm_or.get(k)
            if cur is None or not m.startswith("~"):
                norm_or[k] = m  # preferisce id puliti ai dagger/alias "~vendor/..."
    for lb in lb_names:
        if lb in or_ids:
            res[lb] = lb
            continue
        nl = normalize_name(lb)
        if nl in norm_or:
            res[lb] = norm_or[nl]
            continue
        close = difflib.get_close_matches(nl, list(norm_or.keys()), n=1, cutoff=0.8)
        if close:
            res[lb] = norm_or[close[0]]
    return res


def _rank_scores(or_models: list) -> dict:
    """Score stimato 0-10 stile LiveBench per chi NON ha punteggi LB:
    posizione nel catalogo OpenRouter su prezzo (60%) e contesto (40%)."""
    n = len(or_models)
    if n == 0:
        return {}
    ord_p = sorted(or_models, key=lambda m: m["_usd"])
    ord_c = sorted(or_models, key=lambda m: -(m.get("context_length") or 0))
    rp = {m["id"]: 10.0 * (1 - i / max(1, n - 1)) for i, m in enumerate(ord_p)}
    rc = {m["id"]: 10.0 * (1 - i / max(1, n - 1)) for i, m in enumerate(ord_c)}
    return {m["id"]: round(0.6 * rp[m["id"]] + 0.4 * rc[m["id"]], 2) for m in or_models}


def _build_models() -> dict:
    """Intreccio completo: {or_id: metriche 0-10 + prezzi + provenienza}."""
    lb, rel = _load_lb()
    or_models = _load_openrouter()
    if not or_models:
        return {}
    or2lb = {v: k for k, v in
             match_lb_to_openrouter(list(lb.keys()),
                                    [m["id"] for m in or_models]).items()}
    ranks = _rank_scores(or_models)
    out = {}
    for m in or_models:
        lb_scores = lb.get(or2lb.get(m["id"], ""), {})
        entry = {
            "costo": _cost_score(m["_usd"]),
            "prezzo_in": round(float(m.get("prompt") or 0) * 1e6, 4),   # $/Mtoken
            "prezzo_out": round(float(m.get("completion") or 0) * 1e6, 4),
            "contesto": int(m.get("context_length") or 0),
            "sconto_alias": m["id"].startswith("~"),  # '~' = alias latest a prezzo scontato
            "lb": {k: round(v, 2) for k, v in lb_scores.items()},
            "lb_release": rel, "fonte": "openrouter(stimato)",
        }
        if lb_scores:
            # macro LiveBench grezze (tutte quelle della release) + composizione
            # nelle categorie di routing Astral (vedi COMPOSIZIONI_CATEGORIE).
            entry.update({k: round(v, 2) for k, v in lb_scores.items()})
            entry.update(comporre_macro(lb_scores))
            entry.setdefault("conversazione", 7.5)
            entry.setdefault("codice", 7.5)
            entry.setdefault("affidabilita", 7.5)
            entry["fonte"] = "livebench+openrouter"
        else:
            r = ranks.get(m["id"], 5.0)
            entry["conversazione"] = round(r * 0.7 + 5.0 * 0.3, 2)
            entry["codice"] = round(r * 0.7 + 5.0 * 0.3, 2)
            entry["affidabilita"] = round(r * 0.5 + 5.0 * 0.5, 2)
        out[m["id"]] = entry
    # Seconda passata: ereditarieta' di famiglia (es. ".../deepseek-v4-flash-0731"
    # eredita i punteggi LB di ".../deepseek-v4-flash").
    for mid, e in list(out.items()):
        if e.get("lb"):
            continue
        base = re.sub(r"-\d{4,8}$", "", mid)
        if base != mid and base in out and out[base].get("lb"):
            b = out[base]
            e.update({"lb": b["lb"], "lb_release": b.get("lb_release"),
                      "conversazione": b["conversazione"], "codice": b["codice"],
                      "affidabilita": b["affidabilita"],
                      "fonte": "livebench+openrouter(famiglia)"})
    # Terza passata: ereditarieta' per FAMIGLIA (stesso nome a meno della
    # versione). Es. "openai/gpt-6-luna" eredita i punteggi LB di
    # "openai/gpt-5.6-luna": e' la stessa IA a versione diversa, e senza questo
    # l'id nuovo resterebbe senza dati reali pur essendo lo stesso modello.
    fam = {}
    for mid, e in out.items():
        if e.get("lb"):
            fam.setdefault(_family_core(mid), mid)
    for mid, e in list(out.items()):
        if e.get("lb"):
            continue
        src = fam.get(_family_core(mid))
        if src and src != mid:
            b = out[src]
            e.update({"lb": b["lb"], "lb_release": b.get("lb_release"),
                      "conversazione": b["conversazione"], "codice": b["codice"],
                      "affidabilita": b["affidabilita"],
                      "fonte": "livebench+openrouter(famiglia)"})
    # Quarta passata: coerenza top-level <- lb. Le eredita' sopra copiano solo
    # conversazione/codice/affidabilita, quindi i modelli ereditati restavano
    # SENZA "reasoning" top-level: pool_suggerito() li ordinava a 0 pur avendo
    # il punteggio reale dentro "lb". Qui si propaga ogni metrica mancante.
    _strutturali = {"costo", "prezzo_in", "prezzo_out", "contesto",
                    "sconto_alias", "lb", "lb_release"}
    for mid, e in out.items():
        for k, v in (e.get("lb") or {}).items():
            if k not in _strutturali and k not in e:
                e[k] = v
    return out


# ------------------------------------------------------------------ Public --
# Pool CANONICO (specchio di llm_core.DYNAMIC_MODELS_POOL). Il routing NON si
# allarga mai oltre questi modelli: qualunque selezione per gruppo cade solo qui.
# Release LiveBench 2026-12-16, prezzi OpenRouter reali:
#   1214 = default. in 0.02 / out 0.10 $/M, coding 6.73, reasoning 9.11,
#          affidabilita' 7.93. Domina il 1017 su tutti e tre gli assi ed e'
#          piu' economico.
#   1017 = riserva di VELOCITA' (~3x il 1214). in 0.04 / out 0.30, coding
#          6.41, reasoning 8.91.
#   mistral-5-flash = specialista ragionamento. in 0.084 / out 0.24,
#          reasoning 9.16 (migliore del pool), coding 6.63, aff. 7.98.
#   haiku-5.5 = fallback di qualita'.
# Il 0731 e' stato rimosso: non compare piu' nella tabella LiveBench
# 2026-12-16 e i suoi punteggi erano ereditati per famiglia.
POOL_CANONICO = [
    "deepseek/deepseek-v4.1-flash-1214",
    "deepseek/deepseek-v4.1-flash-1017",
    "mistralai/mistral-5-flash",
    "anthropic/claude-haiku-5.5",
]

# Modelli ammessi SOLO nel gruppo ragionamento. Sono esclusi da codice e
# conversazione per non alterare la policy di costo (il 1214 resta il default
# economico dove non serve ragionamento forte).
POOL_REASONING_ONLY = {
    "mistralai/mistral-5-flash",
}


def pool_suggerito(min_costo: float = 5.5, top: int = 2, ctx_min: int = 32768,
                   top_reasoning: int = 3) -> dict:
    """Pool di routing consigliato su 3 gruppi:
    {"codice": [...], "conversazione": [...], "reasoning": [...]}.
    Selezione: SOLO tra i modelli di POOL_CANONICO con punteggi LiveBench reali,
    prezzo sostenibile e contesto sufficiente. I modelli di POOL_REASONING_ONLY
    sono esclusi da codice/conversazione e ammessi solo nel ragionamento.
    """
    models = get_models()
    cand = [(mid, v) for mid, v in models.items()
            if mid in POOL_CANONICO
            and str(v.get("fonte", "")).startswith("livebench+openrouter")
            and v.get("costo", 0) >= min_costo and v.get("contesto", 0) >= ctx_min]
    out = {}
    for gruppo, chiave in (("codice", "codice"), ("conversazione", "conversazione")):
        ordi = sorted((kv for kv in cand if kv[0] not in POOL_REASONING_ONLY),
                      key=lambda kv: -kv[1].get(chiave, 0))
        out[gruppo] = [mid for mid, _ in ordi[:top]]
    # Il ragionamento e' l'unico gruppo con un modello dedicato: qui si ordina
    # per la chiave reasoning reale e si tengono i primi top_reasoning.
    ordi_r = sorted(cand, key=lambda kv: -kv[1].get("reasoning", 0))
    out["reasoning"] = [mid for mid, _ in ordi_r[:top_reasoning]]
    return out


def _maybe_sync(force: bool = False):
    """Sync 36h NON bloccante (thread daemon): release LB + catalogo OR."""

    def job():
        try:
            rel = _last_release()
            _, disco = _load_lb()
            if rel and rel.replace("-", "_") != (disco or ""):
                _fetch_release(rel)   # nuova release LB: aggiorna i file su disco
            _sync_openrouter()        # prezzi/contesti sempre freschi
        except Exception as e:
            log_error("benchmark_data/sync", e)
        finally:
            # interprete in shutdown: non toccare stato/lock
            if not sys.is_finalizing():
                try:
                    with _lock:
                        _state["synced"] = time.time()
                        _state["thread"] = None
                        _state["models"] = None  # ricostruzione al prossimo get_models
                        _write_state()
                except Exception:
                    pass

    with _lock:
        if _state.get("thread") is not None:
            return
        if not force and _state.get("models") is not None \
                and time.time() - _state.get("synced", 0) < SYNC_TTL:
            return
        _state["thread"] = threading.Thread(target=job, daemon=True)
        _state["thread"].start()


def get_models(force_sync: bool = False) -> dict:
    """{or_id: {conversazione, codice, affidabilita, costo, prezzo_in,
    prezzo_out, contesto, lb{...}, lb_release, fonte}}"""
    with _lock:
        models = _state.get("models")
    if models is None:
        models = _build_models()
        with _lock:
            _state["models"] = models
    _maybe_sync(force=force_sync)
    return models


def info() -> dict:
    with _lock:
        synced = _state.get("synced", 0)
    models = get_models()
    fonti = {}
    for v in models.values():
        fonti[v.get("fonte", "?")] = fonti.get(v.get("fonte", "?"), 0) + 1
    rel = next((v.get("lb_release") for v in models.values() if v.get("lb_release")), None)
    return {"modelli": len(models), "release_lb": rel,
            "ultimo_sync": datetime_str(synced) if synced else "mai",
            "prossimo_sync": "36h dal sync", "fonti": fonti}


def datetime_str(ts: float) -> str:
    import time as _t
    return _t.strftime("%Y-%m-%d %H:%M", _t.localtime(ts))


if __name__ == "__main__":
    m = get_models(force_sync=True)
    t0 = time.time()  # demo CLI: attende il sync per persistere lo stato
    while _state.get("thread") is not None and time.time() - t0 < 30:
        time.sleep(0.5)
    print("Modelli totali:", len(m))
    with_lb = [k for k, v in m.items() if v.get("fonte", "").startswith("livebench")]
    print("Con punteggi LiveBench:", len(with_lb))
    for grp in ("codice", "conversazione", "reasoning"):
        top = sorted(m.items(), key=lambda kv: -kv[1].get(grp, 0))[:5]
        print(f"Top {grp}: " + ", ".join(f"{k.split('/')[-1]}={v.get(grp, 0):.1f}" for k, v in top))
    top_cost = sorted(m.items(), key=lambda kv: -kv[1]["costo"])[:5]
    print("Top economici: " + ", ".join(f"{k}={v['costo']:.1f}" for k, v in top_cost))
