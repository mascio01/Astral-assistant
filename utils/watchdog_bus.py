# -*- coding: utf-8 -*-
"""watchdog_bus.py - Bus di eventi su file per il watchdog di Astral.

Perche' esiste: il vecchio watchdog faceva tail di error_log.txt e confrontava
i primi 30 caratteri di una riga. Perdeva il contesto (tipo di errore, traceback,
file target) e poteva agganciare l'errore sbagliato. Ora l'errore viene
pubblicato QUI, nel punto in cui viene catturato, con tutto il contesto.

Code (tutte sotto .astral_bus/):
  events/          eventi nuovi: un JSON per errore, con contesto completo
  events/claimed/  eventi presi in carico da un subagente di riparazione
  events/done/     eventi chiusi (esito in results/)
  notices/         notifiche BROADCAST: ogni processo Astral attivo le legge
  results/         esito indirizzato al processo che ha generato l'errore
  cursors/         cursore di lettura per singolo processo
  processes/       heartbeat dei processi Astral attivi

Regole: best-effort assoluto (nessuna eccezione al chiamante), scritture atomiche.
"""

import hashlib
import json
import os
import re
import tempfile
import time
import uuid

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUS = os.path.join(BASE, ".astral_bus")
EVENTS = os.path.join(BUS, "events")
CLAIMED = os.path.join(EVENTS, "claimed")
DONE = os.path.join(EVENTS, "done")
NOTICES = os.path.join(BUS, "notices")
RESULTS = os.path.join(BUS, "results")
CURSORS = os.path.join(BUS, "cursors")
PROC_DIR = os.path.join(BUS, "processes")

NOTICE_TTL_S = 3600.0        # notifiche piu' vecchie di 1h non vengono mostrate
DEDUP_WINDOW_S = 120.0       # stesso errore entro 2 min: non ripubblicato
CLAIM_STALE_S = 900.0        # evento preso in carico e mai chiuso: rimesso in coda
PROC_ALIVE_S = 30.0          # heartbeat oltre questa eta' = processo considerato morto
EVENT_MAX_AGE_S = 1800.0     # evento piu' vecchio di 30 min: archiviato come stale
FAIL_WINDOW_S = 3600.0       # finestra in cui contano i fallimenti di repair per target
FAIL_THRESHOLD = 3           # fallimenti sullo stesso target: stop ai tentativi automatici
FAIL_FILE = os.path.join(BUS, ".repair_failures.json")


def _ensure():
    for d in (BUS, EVENTS, CLAIMED, DONE, NOTICES, RESULTS, CURSORS, PROC_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


def _atomic_write_json(path, payload):
    try:
        d = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".bus_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, default=str)
            os.replace(tmp, path)
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            return False
    except Exception:
        return False


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _list_json(folder):
    out = []
    try:
        names = sorted(os.listdir(folder))
    except Exception:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        data = _read_json(os.path.join(folder, name))
        if isinstance(data, dict):
            data.setdefault("_path", os.path.join(folder, name))
            out.append(data)
    return out


def target_from_traceback(error_text, base=None):
    """Ultimo frame .py dentro il progetto: e' il file che va riparato."""
    root = os.path.normcase(os.path.abspath(base or BASE)) + os.sep
    try:
        for candidate in reversed(re.findall(r'File "([^"]+\.py)", line \d+', error_text or "")):
            path = os.path.abspath(candidate)
            if os.path.normcase(path).startswith(root) and os.path.isfile(path):
                return path
    except Exception:
        pass
    return ""


# --- eventi ---------------------------------------------------------------

# [FIX TEST-TARGET] Gli errori che nascono dentro la suite di test sono
# INTENZIONALI (crash simulati per verificare l'exception handler). Ripararli
# apre una console su codice sano e ritenta fino a esaurimento dei round:
# era esattamente il caso "Errore non ancora risolto su test_audit_fixes.py".
_TEST_TARGET_RE = re.compile(
    r"(?:^|/)tests?/|(?:^|/)test_[^/]*\.py$|(?:^|/)conftest\.py$",
    re.IGNORECASE,
)


def is_test_target(path):
    """True se ``path`` appartiene alla suite di test del progetto.

    Serve al watchdog e al riparatore per NON trattare come guasto reale un
    errore sollevato apposta da un test.
    """
    try:
        p = str(path or "")
        if not p:
            return False
        return bool(_TEST_TARGET_RE.search(p.replace("\\", "/")))
    except Exception:
        return False


def publish_event(error_text, error_type="unknown", context="", target_file="",
                  pid=None, slot=None):
    """Pubblica un errore sul bus. Ritorna l'evento (o None se vuoto/fallito)."""
    _ensure()
    text = (error_text or "")[:8000]
    if not text.strip():
        return None
    pid = pid or os.getpid()
    if not target_file:
        target_file = target_from_traceback(text)
    # [FIX TEST-TARGET] Un errore che nasce nella suite di test non entra mai
    # nel bus: e' un crash simulato, non un guasto. Senza questo filtro il
    # watchdog apriva una console di riparazione su test_audit_fixes.py e la
    # ritentava per tutti i round ("Errore non ancora risolto ... 2/5, 3/5...").
    if is_test_target(target_file):
        return None
    digest = hashlib.sha256(
        (str(error_type) + "|" + text[:2000]).encode("utf-8", "replace")
    ).hexdigest()[:16]
    now = time.time()
    for ev in _list_json(EVENTS):
        if ev.get("digest") == digest and (now - float(ev.get("ts") or 0)) < DEDUP_WINDOW_S:
            return ev  # stesso errore gia' in coda: niente doppioni
    event = {
        "id": "%d_%s" % (int(now * 1000), uuid.uuid4().hex[:8]),
        "ts": now,
        "pid": pid,
        "slot": slot,
        "context": str(context or ""),
        "error_type": str(error_type or "unknown"),
        "error_text": text,
        "target_file": str(target_file or ""),
        "digest": digest,
        "status": "new",
    }
    _atomic_write_json(os.path.join(EVENTS, event["id"] + ".json"), event)
    return event


def pending_events(limit=5):
    """Eventi nuovi, dal piu' vecchio al piu' recente.

    [FIX STALE] Un evento rimasto in coda oltre EVENT_MAX_AGE_S viene archiviato
    in done/ come "stale" invece di essere riparato: dopo mezz'ora il contesto
    e' cambiato (spesso la causa e' gia' stata corretta a mano) e un repair
    automatico su un file sano applicherebbe patch distruttive.
    """
    _ensure()
    now = time.time()
    fresh = []
    for e in _list_json(EVENTS):
        if e.get("status", "new") != "new":
            continue
        age = now - float(e.get("ts") or 0)
        if age > EVENT_MAX_AGE_S:
            try:
                close_event(e.get("id"), status="stale")
            except Exception:
                pass
            continue
        fresh.append(e)
    fresh.sort(key=lambda e: float(e.get("ts") or 0))
    return fresh[:max(1, int(limit))]


def record_repair_failure(target_file):
    """Registra un fallimento di repair per target (best-effort)."""
    if not target_file:
        return
    _ensure()
    key = os.path.basename(str(target_file))
    now = time.time()
    try:
        data = _read_json(FAIL_FILE) or {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    stamps = [t for t in (data.get(key) or []) if now - float(t) < FAIL_WINDOW_S]
    stamps.append(now)
    data[key] = stamps
    try:
        _atomic_write_json(FAIL_FILE, data)
    except Exception:
        pass


def repair_failures(target_file):
    """Numero di fallimenti recenti di repair per il target indicato."""
    if not target_file:
        return 0
    key = os.path.basename(str(target_file))
    now = time.time()
    try:
        data = _read_json(FAIL_FILE) or {}
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    return len([t for t in (data.get(key) or []) if now - float(t) < FAIL_WINDOW_S])


def claim_event(event_id, owner_pid=None):
    """Presa in carico atomica: sposta l'evento in claimed/. None se gia' preso."""
    if not event_id:
        return None
    _ensure()
    src = os.path.join(EVENTS, str(event_id) + ".json")
    dst = os.path.join(CLAIMED, str(event_id) + ".json")
    try:
        os.replace(src, dst)
    except Exception:
        return None
    event = _read_json(dst) or {}
    event["status"] = "claimed"
    event["claimed_by"] = owner_pid or os.getpid()
    event["claimed_ts"] = time.time()
    _atomic_write_json(dst, event)
    return event


def requeue_stale(max_age_s=CLAIM_STALE_S):
    """Rimette in coda gli eventi presi in carico e mai chiusi (agente morto)."""
    _ensure()
    now = time.time()
    moved = 0
    for ev in _list_json(CLAIMED):
        if now - float(ev.get("claimed_ts") or 0) < max_age_s:
            continue
        event_id = ev.get("id")
        if not event_id:
            continue
        try:
            os.replace(os.path.join(CLAIMED, event_id + ".json"),
                       os.path.join(EVENTS, event_id + ".json"))
            moved += 1
        except Exception:
            pass
    return moved


def close_event(event_id, status="done"):
    """Chiude un evento: lo sposta in done/ con lo stato finale."""
    if not event_id:
        return None
    _ensure()
    for folder in (CLAIMED, EVENTS):
        src = os.path.join(folder, str(event_id) + ".json")
        if not os.path.exists(src):
            continue
        event = _read_json(src) or {}
        event["status"] = status
        event["closed_ts"] = time.time()
        _atomic_write_json(os.path.join(DONE, str(event_id) + ".json"), event)
        try:
            os.remove(src)
        except Exception:
            pass
        return event
    return None


# --- notifiche broadcast --------------------------------------------------

def publish_notice(kind, title, message, origin_pid=None, event_id=None, target_pid=None):
    """Notifica INDIRIZZATA: la legge un solo processo (default: chi l'ha generata).

    Non e' piu' un broadcast: `target_pid` individua il destinatario e
    `read_notices()` scarta tutto cio' che non e' indirizzato a se stesso.
    Se `target_pid` non e' indicato si usa `origin_pid`, cioe' il processo che
    ha generato l'evento: e' lui l'unico a dover sapere com'e' andata.
    """
    _ensure()
    now = time.time()
    if target_pid is None:
        target_pid = origin_pid if origin_pid is not None else os.getpid()
    notice = {
        "id": "%d_%s" % (int(now * 1000), uuid.uuid4().hex[:8]),
        "ts": now,
        "kind": str(kind or "watchdog"),
        "title": str(title or "Astral - Watchdog"),
        "message": str(message or "")[:600],
        "origin_pid": origin_pid or os.getpid(),
        "event_id": event_id,
        "target_pid": target_pid,
    }
    _atomic_write_json(os.path.join(NOTICES, notice["id"] + ".json"), notice)
    return notice


def _cursor_path(pid=None):
    return os.path.join(CURSORS, "%s.json" % (pid or os.getpid()))


def read_notices(pid=None, advance=True):
    """Notifiche indirizzate a QUESTO processo, non ancora viste.

    Le notifiche con `target_pid` diverso dal proprio vengono ignorate: un
    errore nato nella sessione 2 non disturba la sessione 1.
    """
    _ensure()
    pid = pid or os.getpid()
    cursor = _read_json(_cursor_path(pid)) or {}
    since = float(cursor.get("ts") or 0)
    seen = set(cursor.get("ids") or [])
    now = time.time()
    out = []
    for notice in _list_json(NOTICES):
        target = notice.get("target_pid")
        if target is not None and int(target) != int(pid):
            continue
        ts = float(notice.get("ts") or 0)
        if now - ts > NOTICE_TTL_S:
            continue
        if ts < since:
            continue
        if ts == since and notice.get("id") in seen:
            continue
        out.append(notice)
    out.sort(key=lambda n: float(n.get("ts") or 0))
    if advance and out:
        last_ts = float(out[-1].get("ts") or 0)
        ids = [n.get("id") for n in out if float(n.get("ts") or 0) == last_ts]
        _atomic_write_json(_cursor_path(pid), {"ts": last_ts, "ids": ids[-50:]})
    return out


# --- esiti ----------------------------------------------------------------

def write_result(event_id, payload):
    """Esito della riparazione, indirizzato al processo che ha generato l'errore."""
    _ensure()
    data = dict(payload or {})
    data.setdefault("event_id", event_id)
    data.setdefault("ts", time.time())
    return _atomic_write_json(os.path.join(RESULTS, str(event_id) + ".json"), data)


def read_result(event_id):
    return _read_json(os.path.join(RESULTS, str(event_id) + ".json"))


# --- collaborazione processo <-> watchdog ----------------------------------
# Il processo che ha visto l'errore non "spara e dimentica": puo' chiedere in
# che stato e' la riparazione e decidere se proseguire o aspettare il restart.

def event_state(event_id):
    """Stato corrente di un evento, senza consumarlo.

    Ritorna un dict con `phase`:
      pending   in coda, nessuno l'ha ancora preso
      repairing qualcuno l'ha in carico (claim atomico gia' avvenuto)
      done      chiuso, con esito in `result`
      unknown   id inesistente o gia' potato
    """
    _ensure()
    if not event_id:
        return {"phase": "unknown", "event_id": event_id}
    key = str(event_id) + ".json"
    for folder, phase in ((CLAIMED, "repairing"), (EVENTS, "pending")):
        event = _read_json(os.path.join(folder, key))
        if event is not None:
            out = {"phase": phase, "event_id": event_id}
            out.update({k: event.get(k) for k in
                        ("ts", "pid", "context", "error_type", "target_file")})
            return out
    event = _read_json(os.path.join(DONE, key))
    if event is not None:
        return {"phase": "done", "event_id": event_id,
                "status": event.get("status"),
                "result": read_result(event_id) or {},
                "error_type": event.get("error_type"),
                "target_file": event.get("target_file")}
    return {"phase": "unknown", "event_id": event_id}


def wait_for_repair(event_id, timeout=90.0, poll=1.0):
    """Attende l'esito della riparazione entro `timeout` secondi.

    Serve al processo d'origine per scegliere: se entro il timeout la
    riparazione e' riuscita puo' proseguire (o farsi riaprire), altrimenti
    prosegue da solo segnalando l'anomalia. Non solleva mai eccezioni.
    """
    import time as _time
    deadline = _time.time() + max(0.0, float(timeout))
    while True:
        state = event_state(event_id)
        if state.get("phase") == "done":
            return state
        if _time.time() >= deadline:
            state["timed_out"] = True
            return state
        _time.sleep(max(0.2, float(poll)))


def global_cooldown_ok(window_s=60.0):
    """Anti-storm globale: True se nessun riparatore e' partito nell'ultima finestra.

    Sostituisce il cooldown per-processo: con piu' sessioni attive ognuna
    aveva il proprio timer e partivano N riparatori in parallelo.
    """
    _ensure()
    marker = os.path.join(BUS, ".last_repair_ts")
    now = time.time()
    try:
        last = float((_read_json(marker) or {}).get("ts") or 0)
        if last and now - last < float(window_s):
            return False
        tmp = marker + ".%d.tmp" % os.getpid()
        _atomic_write_json(tmp, {"ts": now})
        os.replace(tmp, marker)
        return True
    except Exception:
        return True


# --- processi -------------------------------------------------------------

def register_process(pid=None, slot=None):
    """Heartbeat del processo: serve al crash handler per sapere se altri sono vivi."""
    _ensure()
    pid = pid or os.getpid()
    return _atomic_write_json(os.path.join(PROC_DIR, "%s.json" % pid),
                              {"pid": pid, "slot": slot, "ts": time.time()})


def active_processes(max_age_s=PROC_ALIVE_S):
    """Processi Astral con heartbeat recente."""
    _ensure()
    now = time.time()
    out = []
    for proc in _list_json(PROC_DIR):
        if now - float(proc.get("ts") or 0) <= max_age_s:
            out.append(proc)
    return out


def prune(max_age_s=86400.0):
    """Pulizia periodica: rimuove notifiche/esiti/eventi chiusi piu' vecchi di 24h."""
    _ensure()
    now = time.time()
    for folder in (NOTICES, RESULTS, DONE, PROC_DIR):
        try:
            names = os.listdir(folder)
        except Exception:
            continue
        for name in names:
            path = os.path.join(folder, name)
            try:
                if now - os.path.getmtime(path) > max_age_s:
                    os.remove(path)
            except Exception:
                pass