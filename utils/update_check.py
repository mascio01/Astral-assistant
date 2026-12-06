"""Controllo aggiornamenti git all'avvio di Astral.

Obiettivi di design (impatto minimo sull'avvio):
- nessuna chiamata di rete se una decisione "continua senza aggiornare" e'
  ancora valida (TTL 6 ore) oppure se l'ultimo controllo e' molto recente;
- ogni comando git ha un timeout breve e qualunque errore viene ignorato;
- nessun prompt se stdin non e' interattivo (es. avvio da script/servizio).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(BASE_DIR, "logs", "update_state.json")

SKIP_TTL = 6 * 3600      # dopo un "no" non si richiede nulla per 6 ore
CHECK_TTL = 15 * 60      # fra due controlli di rete almeno 15 minuti
GIT_TIMEOUT = 4          # secondi per singolo comando git
FETCH_WAIT = 1.5         # attesa massima del main sul thread di fetch
PROMPT_TIMEOUT = 12      # secondi di attesa della risposta utente


def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def _git(*args):
    """Esegue un comando git con timeout breve. Ritorna (rc, stdout, stderr)."""
    try:
        r = subprocess.run(
            ["git", "-C", BASE_DIR] + list(args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT,
        )
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as exc:  # timeout o git assente
        return -1, "", str(exc)


def _behind_count():
    """Numero di commit di cui il repo locale e' indietro rispetto all'upstream."""
    rc, _, _ = _git("fetch", "--quiet", "--no-tags", "origin")
    if rc != 0:
        return None
    rc, out, _ = _git("rev-list", "--count", "HEAD..@{u}")
    if rc != 0:
        rc2, out2, _ = _git("rev-list", "--count", "HEAD..origin/main")
        if rc2 != 0:
            return None
        out = out2
    try:
        return int(out.strip())
    except Exception:
        return None


def _pull():
    """Fast-forward dal remoto. Ritorna (ok, messaggio)."""
    rc_upstream, _, _ = _git("rev-parse", "--abbrev-ref", "@{u}")
    args = ("pull", "--ff-only")
    if rc_upstream != 0:
        args += ("origin", "main")
    rc, out, err = _git(*args)
    msg = out or err or ""
    lines = [ln for ln in msg.splitlines() if ln.strip()]
    tail = lines[-1] if lines else ""
    return rc == 0 and not err.lower().startswith("fatal"), tail


def _ask_timeout(text, timeout=PROMPT_TIMEOUT):
    """Legge una risposta da tastiera con timeout. None se scade."""
    try:
        import msvcrt
    except ImportError:
        try:
            return input(text)
        except Exception:
            return ""
    sys.stdout.write(text)
    sys.stdout.flush()
    buf = []
    t0 = time.time()
    while time.time() - t0 < timeout:
        if msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\r", "\n"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                return "".join(buf)
            if ch == "\x1b":
                sys.stdout.write("\n")
                sys.stdout.flush()
                return ""
            if ch == "\b":
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            buf.append(ch)
            sys.stdout.write(ch)
            sys.stdout.flush()
        time.sleep(0.05)
    sys.stdout.write("\n")
    sys.stdout.flush()
    return None


def check_on_startup(console=None):
    """Controlla se il repo locale e' indietro rispetto al remoto.

    Ritorna un dict con 'status': skipped | up_to_date | updated | declined |
             error | not_interactive.
    """
    def say(text):
        try:
            if console is not None:
                console.print(text)
            else:
                print(text)
        except Exception:
            pass

    state = _load_state()
    now = time.time()

    # Decisione recente di NON aggiornare: nessuna rete.
    try:
        skip_until = float(state.get("skip_until") or 0)
    except Exception:
        skip_until = 0
    if now < skip_until:
        return {"status": "skipped"}

    # Controllo recente concluso con "tutto aggiornato": nessuna rete.
    try:
        last_check = float(state.get("last_check") or 0)
    except Exception:
        last_check = 0
    if state.get("last_result") == "up_to_date" and (now - last_check) < CHECK_TTL:
        return {"status": "skipped"}

    # Il fetch gira in background: il main aspetta al massimo FETCH_WAIT secondi.
    result_box = {}

    def _worker():
        try:
            result_box["behind"] = _behind_count()
        except Exception as exc:
            result_box["error"] = str(exc)

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    th.join(FETCH_WAIT)

    if th.is_alive():
        # Fetch ancora in corso: non blocchiamo l'avvio, si riprovera' al prossimo giro.
        return {"status": "pending"}

    behind = result_box.get("behind")

    if behind is None:
        state["last_check"] = now
        state["last_result"] = "error"
        _save_state(state)
        return {"status": "error", "error": result_box.get("error", "git non disponibile")}

    if behind <= 0:
        state["last_check"] = now
        state["last_result"] = "up_to_date"
        _save_state(state)
        return {"status": "up_to_date"}

    # Ci sono aggiornamenti: serve una decisione umana.
    if not sys.stdin or not sys.stdin.isatty():
        state["last_check"] = now
        state["last_result"] = "not_interactive"
        _save_state(state)
        return {"status": "not_interactive", "behind": behind}

    say(f"[dim][update] {behind} commit disponibili sul remoto[/dim]")
    ans = _ask_timeout("[update] Aggiorno ora? (s/N, invio fra %ds = no): " % PROMPT_TIMEOUT)

    if ans is None or ans.strip().lower() not in ("s", "si", "y", "yes"):
        state["skip_until"] = now + SKIP_TTL
        state["last_check"] = now
        state["last_result"] = "declined"
        _save_state(state)
        say("[dim][update] salto: non chiedero' piu' per 6 ore[/dim]")
        return {"status": "declined", "behind": behind}

    ok, msg = _pull()
    state["last_check"] = now
    state["skip_until"] = 0
    if ok:
        state["last_result"] = "updated"
        _save_state(state)
        say(f"[dim][update] aggiornato: {msg}[/dim]")
        say("[dim][update] riavvia Astral per usare il nuovo codice[/dim]")
        return {"status": "updated", "message": msg}

    state["last_result"] = "error"
    _save_state(state)
    say(f"[dim][update] pull non riuscito: {msg}[/dim]")
    return {"status": "error", "error": msg}
