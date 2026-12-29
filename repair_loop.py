# -*- coding: utf-8 -*-
"""repair_loop.py — Graph-based Self-Repair Agent for Astral.
Ispirato a snath-ai/code-repair-demo (Lár Engine pattern).

Nodi del grafo:
  1. LLMNode — diagnostica errore + genera patch
  2. ToolNode — applica patch con apply_code_patch
  3. TestNode — testa con test_python_file
  4. RouterNode — classifica errore, decide prossimo passo
  5. ClearErrorNode — resetta stato errore prima del retry

Loop: Test → Diagnosi → Patch → Clear Error → Retest (max max_attempts)
"""

from dataclasses import dataclass, field
from typing import Optional
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from core.core_io import BASE_DIR, console, log_error


def _log_run(message: str) -> None:
    """[FIX REPAIR-VISIBLE] Traccia l'attivita' del riparatore su file.

    Il processo viene lanciato con stdout/stderr rediretti: senza questo log
    un'uscita silenziosa (lock attivo, abort precoce) e' indistinguibile da
    un successo. Non solleva mai eccezioni.
    """
    try:
        path = os.path.join(BASE_DIR, ".repair_run.log")
        with open(path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write("[%s] pid=%s %s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), message))
    except Exception:
        pass


@dataclass
class SelfRepairState:
    """Stato del ciclo di auto-riparazione (GraphState)."""
    file_path: str
    mode: str = "compile"
    attempts: int = 0
    max_attempts: int = 3
    last_error: Optional[str] = None
    error_type: str = "unknown"
    fix_hint: str = ""
    patches_applied: list = field(default_factory=list)
    test_results: list = field(default_factory=list)
    audit_trail: list = field(default_factory=list)
    status: str = "pending"
    # Feedback dell'ultima patch fallita (es. "search non trovato"): senza
    # questo il LLM riceveva ogni volta lo stesso prompt e riproponeva la
    # stessa patch invalida fino a esaurire i tentativi.
    patch_feedback: str = ""

    def next_attempt(self):
        self.attempts += 1

    def is_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts

    def summary(self) -> str:
        return (
            f"[RepairState] file={self.file_path} mode={self.mode} "
            f"attempts={self.attempts}/{self.max_attempts} "
            f"status={self.status} error_type={self.error_type}"
        )


ERROR_PATTERNS = {
    "SyntaxError": ["SyntaxError", "invalid syntax", "unexpected EOF", "unmatched", "EOL while scanning"],
    "IndentationError": ["IndentationError", "unexpected indent", "unindent does not match"],
    "ImportError": ["ImportError", "ModuleNotFoundError", "No module named"],
    "NameError": ["NameError", "is not defined"],
    "TypeError": ["TypeError", "unsupported operand", "cannot unpack"],
    "AttributeError": ["AttributeError", "has no attribute"],
    "KeyError": ["KeyError"],
    "IndexError": ["IndexError", "list index out of range"],
    "ValueError": ["ValueError"],
    "RecursionError": ["RecursionError", "maximum recursion depth"],
    "TimeoutError": ["Timeout", "timed out"],
    "FileNotFoundError": ["FileNotFoundError", "No such file or directory"],
    "ProcessError": ["CalledProcessError", "subprocess.CalledProcessError"],
    "ZeroDivisionError": ["ZeroDivisionError", "division by zero"],
    "AssertionError": ["AssertionError"],
    "MarkupError": ["MarkupError", "closing tag", "doesn't match any open tag"],
}


def classify_error(error_msg: str) -> str:
    """RouterNode: classifica errore per routing intelligente.

    Vince il pattern che compare PIU' TARDI nel testo: in un traceback con
    eccezioni concatenate ("During handling of the above exception...") conta
    l'eccezione finale, non la prima riga che fa match.
    """
    if not error_msg:
        return "unknown"
    lowered = error_msg.lower()
    best_type = None
    best_pos = -1
    for err_type, patterns in ERROR_PATTERNS.items():
        for pat in patterns:
            pos = lowered.rfind(pat.lower())
            if pos > best_pos:
                best_pos = pos
                best_type = err_type
    return best_type or "other"


FIX_HINTS = {
    "SyntaxError": "Mancano parentesi, virgole o caratteri. Controlla sintassi.",
    "IndentationError": "Indentazione errata. Usa 4 spazi per livello.",
    "ImportError": "Aggiungi import mancante o installa il pacchetto.",
    "NameError": "Variabile/funzione non definita. Controlla nome e scope.",
    "TypeError": "Tipo incompatibile. Aggiungi cast o type-check.",
    "AttributeError": "Oggetto non ha attributo. Controlla nome o API.",
    "KeyError": "Chiave mancante. Usa .get() o check presenza.",
    "IndexError": "Indice fuori range. Controlla lunghezza lista.",
    "ValueError": "Valore non valido. Controlla input.",
    "RecursionError": "Manca base case o recursione infinita.",
    "TimeoutError": "Troppo lento. Aumenta timeout o ottimizza.",
    "FileNotFoundError": "Percorso errato. Usa percorso assoluto.",
    "ProcessError": "Errore subprocess. Controlla comando e args.",
    "ZeroDivisionError": "Divisione per zero. Aggiungi b==0 check.",
    "AssertionError": "Test fallito. Controlla valori attesi.",
}


def route_fix_hint(error_type: str) -> str:
    """Restituisce hint fix per tipo errore."""
    return FIX_HINTS.get(error_type, "Errore sconosciuto. Analizza traceback.")


def _llm_diagnose(state: SelfRepairState) -> Optional[dict]:
    """LLMNode: usa LLM per diagnosticare errore e suggerire patch."""
    from llm_core import MODEL_CODE, call_with_dynamic_fallback

    file_content = ""
    if os.path.exists(state.file_path):
        try:
            with open(state.file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
                file_content = "".join(lines[-200:])
        except Exception:
            file_content = "(lettura fallita)"

    prompt = (
        f"Sei un assistente di auto-riparazione codice. Analizza errore e "
        f"proponi UNA patch search/replace.\n\n"
        f"FILE: {state.file_path}\n"
        f"ERRORE ({state.error_type}):\n{state.last_error[:2000]}\n\n"
        f"HINT: {state.fix_hint}\n\n"
        + (
            f"TENTATIVO PRECEDENTE FALLITO:\n{state.patch_feedback}\n"
            "Non riproporre lo stesso SEARCH: deve corrispondere ESATTAMENTE "
            "a un frammento presente nel file.\n\n"
            if state.patch_feedback else ""
        )
        + f"CONTENUTO (ultime 200 righe):\n```\n{file_content[:3000]}\n```\n\n"
        f"Formato risposta:\n"
        f"SEARCH=<codice da sostituire>\n"
        f"REPLACE=<nuovo codice>\n"
        f"Oppure: NO_FIX_KNOWN se non sai cosa correggere."
    )

    try:
        resp, used_model = call_with_dynamic_fallback(
            [{"role": "user", "content": prompt}],
            primary_model=MODEL_CODE,
            show_reasoning=True,
        )
        msg_obj = resp.choices[0].message if resp.choices else None
        text = ((getattr(msg_obj, "content", None) or "").strip()) if msg_obj else ""
        # [FIX REASONING-VISIBLE] Il ragionamento del modello viene mostrato in
        # chiaro nella finestra del riparatore, come fa la CLI principale: prima
        # restava invisibile e l'unica cosa che l'utente vedeva erano i messaggi
        # di retry del watchdog.
        try:
            reasoning_txt = (getattr(msg_obj, "reasoning_content", None)
                             or getattr(msg_obj, "reasoning", None) or "")
            if isinstance(reasoning_txt, str) and reasoning_txt.strip():
                console.print("[dim][Repair][ragionamento][/dim]")
                console.print(reasoning_txt.strip()[:4000], style="dim", markup=False)
        except Exception as exc:
            log_error("repair_loop/show_reasoning", exc)
        return {"diagnosis": text, "model": used_model}
    except Exception as e:
        log_error("repair_loop/llm_diagnose", e)
        return None


_PROSE_RE = re.compile(
    r"^\s*(?:```|note\b|nota\b|spiegazione\b|explanation\b|perch[eé]\b|why\b|"
    r"questo\b|this\b|attenzione\b|warning\b|esempio\b|example\b)",
    re.IGNORECASE,
)


def _extract_patch_from_diagnosis(text: str) -> Optional[list]:
    """Estrae blocchi search/replace dal responso LLM.

    Regole (ognuna nasce da un fallimento reale):
    - l'indentazione del codice va PRESERVATA (niente .strip() sul valore);
    - la prosa dopo il blocco non deve finire dentro il replace;
    - sono supportate piu' coppie SEARCH/REPLACE nello stesso responso.
    """
    if not text or "NO_FIX_KNOWN" in text:
        return None

    pairs = []
    search_lines = []
    replace_lines = []
    mode = None  # "search" | "replace"

    def _flush():
        if search_lines and replace_lines:
            pairs.append({
                "search": "\n".join(search_lines).rstrip("\n"),
                "replace": "\n".join(replace_lines).rstrip("\n"),
            })

    for line in text.splitlines():
        stripped = line.strip()
        upper = stripped.upper()
        if upper.startswith("SEARCH") and "=" in stripped:
            if mode == "replace":
                _flush()
                search_lines, replace_lines = [], []
            mode = "search"
            val = line.split("=", 1)[1]
            if val.startswith(" "):
                val = val[1:]  # rimuove solo il separatore, non l'indentazione
            if val.strip():
                search_lines.append(val)
            continue
        if upper.startswith("REPLACE") and "=" in stripped:
            mode = "replace"
            val = line.split("=", 1)[1]
            if val.startswith(" "):
                val = val[1:]
            if val.strip():
                replace_lines.append(val)
            continue
        if mode is None:
            continue
        if _PROSE_RE.match(line):
            # fine del blocco: la prosa non e' codice
            if mode == "replace":
                _flush()
                search_lines, replace_lines = [], []
            mode = None
            continue
        if mode == "search":
            search_lines.append(line)
        else:
            replace_lines.append(line)

    _flush()
    return pairs or None


_MISSING_MODULE_RE = re.compile(
    r"(?:No module named|ModuleNotFoundError: No module named)\s+['\"]([\w\.\-]+)['\"]"
)


def _missing_module(error_msg: str) -> Optional[str]:
    """Nome del pacchetto mancante, se l'errore e' un import non risolvibile."""
    if not error_msg:
        return None
    matches = _MISSING_MODULE_RE.findall(error_msg)
    if not matches:
        return None
    return matches[-1].split(".")[0]


def _is_allowed_target(path: str) -> bool:
    """Consente al riparatore di modificare soltanto codice Python del progetto."""
    try:
        root = os.path.normcase(os.path.abspath(BASE_DIR))
        target = os.path.normcase(os.path.abspath(path))
        return target.startswith(root + os.sep) and target.endswith(".py")
    except (TypeError, OSError):
        return False


def _file_snapshot(path: str):
    """Legge uno snapshot binario e il relativo hash prima della patch."""
    with open(path, "rb") as f:
        data = f.read()
    return data, hashlib.sha256(data).hexdigest()


def _restore_snapshot(path: str, data: bytes) -> bool:
    """Ripristina uno snapshot con sostituzione atomica e verifica hash."""
    tmp = path + ".repair-rollback.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest() == hashlib.sha256(data).hexdigest()
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def _record_repair_event(state: SelfRepairState, event: dict):
    """Registra ogni tentativo in memoria e in un audit JSONL persistente."""
    event = {"timestamp": time.time(), "file": state.file_path, **event}
    state.audit_trail.append(event)
    try:
        with open(os.path.join(BASE_DIR, ".repair_audit.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def _result_ok(result: dict) -> bool:
    return bool(result.get("success") or result.get("status") == "ok")


def _result_error(result: dict) -> str:
    """Testo d'errore di un risultato di test, qualunque sia la chiave usata.

    test_python_file restituisce 'stderr'; i vecchi percorsi usavano 'error' o
    'traceback'. Leggere solo le ultime due rendeva l'errore SEMPRE vuoto e la
    diagnosi LLM partiva senza contesto.
    """
    if not isinstance(result, dict):
        return str(result)
    for key in ("error", "traceback", "stderr", "stdout"):
        value = result.get(key)
        if value:
            return str(value)
    return ""


def auto_repair_graph(file_path: str, mode: str = "compile", max_attempts: int = 3) -> SelfRepairState:
    """Graph-based self-repair loop completo.

    Nodi: TestNode -> RouterNode -> LLMNode -> ToolNode -> ClearErrorNode -> retry.
    """
    from tools.tools_patch import apply_code_patch, test_python_file

    state = SelfRepairState(file_path=file_path, mode=mode, max_attempts=max_attempts)
    if not _is_allowed_target(file_path):
        state.status = "aborted"
        state.last_error = "Target fuori dal progetto Astral o non Python"
        _record_repair_event(state, {"attempt": 0, "phase": "guard", "status": "aborted"})
        return state

    while not state.is_exhausted() and state.status not in ("success", "aborted"):
        state.next_attempt()
        attempt = state.attempts

        # Nodo 1: TestNode
        console.print(f"[dim][Repair] Test #{attempt}/{max_attempts}: {file_path}[/dim]")
        result = test_python_file(file_path, mode=mode)
        state.test_results.append(result)
        _record_repair_event(state, {"attempt": attempt, "phase": "pre_patch_test",
                                     "status": "ok" if _result_ok(result) else "failed",
                                     "test": result})

        if _result_ok(result):
            state.status = "success"
            console.print(f"[green][Repair] Successo al tentativo #{attempt}![/green]")
            break

        # Nodo 2: RouterNode
        error_msg = _result_error(result)
        state.last_error = error_msg
        state.error_type = classify_error(error_msg)
        state.fix_hint = route_fix_hint(state.error_type)
        console.print(f"[dim][Repair] Errore: [orange1]{state.error_type}[/]: {error_msg[:120]}[/dim]")

        # Guard: errori di dipendenza mancante non si riparano con una patch
        # al codice. Tentarci produce patch inventate e rollback inutili.
        if state.error_type == "ImportError" and _missing_module(error_msg):
            state.status = "aborted"
            state.fix_hint = _missing_module(error_msg)
            console.print(
                f"[yellow][Repair] Dipendenza mancante: {state.fix_hint}. "
                "Serve 'pip install', non una patch al codice.[/yellow]"
            )
            _record_repair_event(state, {"attempt": attempt, "phase": "guard_dependency",
                                         "status": "aborted", "module": state.fix_hint})
            break

        if state.is_exhausted():
            state.status = "failed"
            console.print(f"[red][Repair] Tentativi esauriti ({max_attempts}).[/red]")
            break

        # Nodo 3: LLMNode
        console.print("[dim][Repair] Diagnosi con LLM...[/dim]")
        llm_result = _llm_diagnose(state)
        if llm_result is None:
            state.status = "aborted"
            break

        diagnosis = llm_result.get("diagnosis", "")
        console.print(f"[dim][Repair] Analisi completata ({llm_result.get('model', '?')})[/dim]")

        # Nodo 4: ToolNode
        patches = _extract_patch_from_diagnosis(diagnosis)
        if not patches:
            console.print("[yellow][Repair] LLM non ha proposto patch. Abort.[/yellow]")
            state.status = "aborted"
            break

        console.print("[dim][Repair] Applicazione patch...[/dim]")
        try:
            snapshot, before_sha256 = _file_snapshot(file_path)
        except OSError as exc:
            state.status = "aborted"
            state.last_error = str(exc)
            _record_repair_event(state, {"attempt": attempt, "phase": "snapshot", "status": "aborted"})
            break
        patch_result = apply_code_patch(file_path, patches)
        state.patches_applied.append(patch_result)

        if patch_result.get("status") == "success":
            console.print("[dim][Repair] Patch applicata.[/dim]")
            test = test_python_file(file_path, mode=mode)
            state.test_results.append(test)
            if _result_ok(test):
                state.status = "success"
                _record_repair_event(state, {"attempt": attempt, "phase": "patch_test",
                                             "status": "success", "before_sha256": before_sha256,
                                             "patch": patch_result, "test": test})
                break
            rolled_back = _restore_snapshot(file_path, snapshot)
            state.last_error = _result_error(test) or str(test)
            _record_repair_event(state, {"attempt": attempt, "phase": "patch_test",
                                         "status": "rolled_back" if rolled_back else "rollback_failed",
                                         "before_sha256": before_sha256, "patch": patch_result,
                                         "test": test, "rollback_verified": rolled_back})
            console.print("[yellow][Repair] Retest fallito: patch annullata.[/yellow]")
        else:
            _record_repair_event(state, {"attempt": attempt, "phase": "patch",
                                         "status": "failed", "before_sha256": before_sha256,
                                         "patch": patch_result})
            # Il fallimento della patch va retroalimentato al LLM: senza questo
            # il ciclo ripeteva la stessa proposta fino all'esaurimento.
            _msgs = [str(r.get("message", "")) for r in patch_result.get("results", [])
                     if isinstance(r, dict) and r.get("status") != "ok"]
            state.patch_feedback = (
                "La patch precedente non e' stata applicata: "
                + ("; ".join(m for m in _msgs if m) or str(patch_result))
            )
            console.print(f"[yellow][Repair] Patch fallita: {patch_result}[/yellow]")

        # Nodo 5: ClearErrorNode — reset implicito al prossimo tentativo

    if state.status == "pending":
        state.status = "failed"
    return state


def _latest_error_block(log_path: str) -> str:
    """Recupera l'ultimo evento completo, non soltanto l'ultima riga del log."""
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()[-20000:]
    starts = list(re.finditer(r"(?m)^\[\d{4}-\d{2}-\d{2} .*?\] (?:EARLY )?ERROR", content))
    return content[starts[-1].start():] if starts else content


_CHAIN_RE = re.compile(
    r"(?:During handling of the above exception|The above exception was the direct cause)",
    re.IGNORECASE,
)


def _target_from_traceback(error_text: str) -> str:
    """Sceglie il frame del progetto dove l'errore e' NATO.

    Con eccezioni concatenate conta solo l'ULTIMO blocco: i frame dei blocchi
    precedenti appartengono a un errore diverso e ripararli e' sbagliato.
    """
    if not error_text:
        return os.path.join(BASE_DIR, "astral.py")
    blocks = _CHAIN_RE.split(error_text)
    last_block = blocks[-1] if blocks else error_text
    candidates = re.findall(r'File "([^"]+\.py)", line \d+', last_block)
    base = os.path.normcase(os.path.abspath(BASE_DIR)) + os.sep
    for candidate in reversed(candidates):
        path = os.path.abspath(candidate)
        if os.path.normcase(path).startswith(base) and os.path.isfile(path):
            return path
    return os.path.join(BASE_DIR, "astral.py")


def repair_from_log(log_path: Optional[str] = None, max_attempts: int = 3) -> SelfRepairState:
    """Ripara l'ultimo crash leggendolo dal log (percorso legacy)."""
    log_path = log_path or os.path.join(BASE_DIR, "error_log.txt")
    state = SelfRepairState(file_path=os.path.join(BASE_DIR, "astral.py"), max_attempts=max_attempts)
    if not os.path.exists(log_path):
        state.status = "aborted"
        state.last_error = "Log errori assente"
        return state

    state.last_error = _latest_error_block(log_path)
    state.file_path = _target_from_traceback(state.last_error)
    return _run_repair(state)


def repair_event(event: dict, max_attempts: int = 3) -> SelfRepairState:
    """Ripara un singolo evento del bus watchdog (contesto completo, no tail del log).

    A differenza del percorso legacy qui il target e il tipo di errore arrivano
    dall'evento pubblicato nel punto in cui l'errore e' nato: nessuna ambiguita'
    su quale errore si sta riparando.
    """
    event = event or {}
    state = SelfRepairState(file_path=os.path.join(BASE_DIR, "astral.py"), max_attempts=max_attempts)
    state.last_error = str(event.get("error_text") or "")
    if not state.last_error.strip():
        state.status = "aborted"
        state.last_error = "Evento senza traceback"
        return state
    state.file_path = (event.get("target_file")
                       or _target_from_traceback(state.last_error))
    return _run_repair(state)


def _run_repair(state: SelfRepairState) -> SelfRepairState:
    """Ciclo diagnosi/patch/test/rollback condiviso dai due entry point."""
    from tools.tools_patch import apply_code_patch, test_python_file

    # [FIX TEST-TARGET] Un errore che nasce nella suite di test e' un crash
    # SIMULATO dal test stesso: ripararlo significa applicare patch a codice
    # sano e ritentare fino all'esaurimento dei round. Il caso osservato era
    # test_audit_fixes.py che solleva RuntimeError apposta per verificare il
    # crash handler.
    try:
        from utils.watchdog_bus import is_test_target as _is_test_target
        if _is_test_target(state.file_path):
            state.status = "skipped"
            state.last_error += ("\nerrori della suite di test: nessuna riparazione automatica")
            _record_repair_event(state, {"attempt": 0, "phase": "guard",
                                         "status": "skipped", "reason": "test_target"})
            return state
    except Exception as exc:
        log_error("repair_loop/test_target_guard", exc)

    if not _is_allowed_target(state.file_path):
        state.status = "aborted"
        state.last_error = "Target del traceback fuori dal progetto Astral o non Python"
        _record_repair_event(state, {"attempt": 0, "phase": "guard", "status": "aborted"})
        return state
    state.error_type = classify_error(state.last_error)
    state.fix_hint = route_fix_hint(state.error_type)

    while not state.is_exhausted():
        state.next_attempt()
        llm_result = _llm_diagnose(state)
        patches = _extract_patch_from_diagnosis((llm_result or {}).get("diagnosis", ""))
        if not patches:
            state.status = "aborted"
            break

        try:
            snapshot, before_sha256 = _file_snapshot(state.file_path)
        except OSError as exc:
            state.status = "aborted"
            state.last_error = str(exc)
            _record_repair_event(state, {"attempt": state.attempts, "phase": "snapshot", "status": "aborted"})
            break
        result = apply_code_patch(state.file_path, patches)
        state.patches_applied.append(result)
        if result.get("status") != "success":
            state.last_error += "\nPatch non applicabile: " + json.dumps(result, ensure_ascii=False)
            _record_repair_event(state, {"attempt": state.attempts, "phase": "patch",
                                         "status": "failed", "before_sha256": before_sha256,
                                         "patch": result})
            continue

        test = test_python_file(state.file_path, mode="compile")
        state.test_results.append(test)
        if _result_ok(test):
            state.status = "success"
            _record_repair_event(state, {"attempt": state.attempts, "phase": "patch_test",
                                         "status": "success", "before_sha256": before_sha256,
                                         "patch": result, "test": test})
            try:
                from utils import selfmap
                selfmap.generate()
            except Exception as exc:
                log_error("repair_from_log/selfmap", exc)
            break

        rolled_back = _restore_snapshot(state.file_path, snapshot)
        _record_repair_event(state, {"attempt": state.attempts, "phase": "patch_test",
                                     "status": "rolled_back" if rolled_back else "rollback_failed",
                                     "before_sha256": before_sha256, "patch": result,
                                     "test": test, "rollback_verified": rolled_back})
        state.last_error += "\nLa patch non compila ed e' stata annullata:\n" + str(test)

    if state.status == "pending":
        state.status = "failed"
    return state


# [FIX HOLD-NOLIMIT] Il numero di round non e' piu' un tetto rigido: un
# repair lungo deve poter finire il suo lavoro invece di essere troncato a
# cinque giri con venti secondi di attesa tra l'uno e l'altro (era la causa
# dei messaggi "nuovo tentativo tra 20s (2/5)"). Il valore resta solo come
# default prudente ed e' sovrascrivibile da ASTRAL_REPAIR_MAX_ROUNDS.
def _hold_max_rounds():
    try:
        return max(1, int(os.environ.get("ASTRAL_REPAIR_MAX_ROUNDS", "20")))
    except Exception:
        return 20


def _hold_retry_delay():
    try:
        return max(0.0, float(os.environ.get("ASTRAL_REPAIR_RETRY_DELAY", "5")))
    except Exception:
        return 5.0


_HOLD_MAX_ROUNDS = 20
_HOLD_RETRY_DELAY_S = 5


def _say(message):
    """Scrive una riga nella finestra del riparatore senza mai sollevare."""
    try:
        console.print(message)
        return
    except Exception:
        pass
    try:
        sys.stdout.write(str(message) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _wait_or_key(seconds):
    """Attende ``seconds`` oppure un tasto premuto nella finestra."""
    try:
        import msvcrt

        deadline = time.time() + seconds
        while time.time() < deadline:
            if msvcrt.kbhit():
                msvcrt.getch()
                return True
            time.sleep(0.2)
        return False
    except Exception:
        try:
            time.sleep(seconds)
        except Exception:
            pass
        return False


def _run_with_hold(event):
    """Esegue la riparazione; con ``--hold`` ritenta finche' l'errore non e' risolto.

    La finestra del watchdog resta aperta tra un tentativo e l'altro invece di
    chiudersi al primo fallimento silenzioso.

    [FIX HOLD-NOLIMIT] Due cambiamenti rispetto alla versione a round fissi:
      * il numero di round e' ampio e configurabile (ASTRAL_REPAIR_MAX_ROUNDS),
        cosi' un repair lungo non viene troncato mentre sta lavorando;
      * si interrompe PRIMA se due round consecutivi non producono alcun
        progresso (stesso esito, nessuna patch applicata): continuare sarebbe
        solo rumore nella finestra.
    """
    hold = "--hold" in sys.argv
    rounds = _hold_max_rounds() if hold else 1
    delay = _hold_retry_delay()
    state = None
    prev_signature = None
    for i in range(rounds):
        state = repair_event(event) if event is not None else repair_from_log()
        if state.status == "success" or not hold:
            return state
        # Firma del progresso: se identica al round precedente il ciclo sta
        # girando a vuoto sullo stesso errore senza applicare nulla.
        signature = (state.status, state.error_type,
                     len(state.patches_applied), len(state.test_results))
        stalled = prev_signature is not None and signature == prev_signature \
            and not any(_result_ok(p) for p in state.patches_applied)
        prev_signature = signature
        if stalled:
            _say("[yellow]Nessun progresso su %s (%s): interrompo i tentativi "
                 "automatici dopo %d round.[/yellow]" % (
                     os.path.basename(state.file_path or "?"),
                     state.error_type or "?", i + 1))
            break
        if i + 1 < rounds:
            _say("[yellow]Errore non ancora risolto su %s (%s): nuovo tentativo "
                 "tra %gs (%d/%d).[/yellow]" % (
                     os.path.basename(state.file_path or "?"),
                     state.error_type or "?", delay,
                     i + 2, rounds))
            time.sleep(delay)
    return state


def _hold_finish(state):
    """Mostra l'esito nella finestra del watchdog e la lascia chiudere."""
    ok = getattr(state, "status", "") == "success"
    name = os.path.basename(getattr(state, "file_path", "") or "?")
    etype = getattr(state, "error_type", "") or "?"
    if ok:
        _say("[green]Riparazione riuscita su %s (%s).[/green]" % (name, etype))
        _say("[dim]Errore risolto: la finestra si chiude fra pochi secondi "
             "(o premi un tasto per chiuderla subito).[/dim]")
        wait_s = 10
    else:
        _say("[red]Riparazione NON riuscita su %s (%s).[/red]" % (name, etype))
        _say("[yellow]L'errore non e' stato risolto automaticamente dopo %d tentativi.[/yellow]"
             % getattr(state, "attempts", 0))
        wait_s = 60

    try:
        from ui import sys_notify as _sys_notify

        if ok:
            _sys_notify.notify("Astral - Self-repair",
                               "Riparazione riuscita su %s." % name,
                               kind="repair_done")
        else:
            _sys_notify.notify("Astral - Self-repair",
                               "Riparazione NON riuscita su %s." % name,
                               kind="repair_failed")
    except Exception:
        pass
    _wait_or_key(wait_s)


def _cli():
    # [FIX ENC-3] Il riparatore non deve pubblicare eventi sul bus: se fallisce
    # (es. errore di rendering) genererebbe un nuovo evento -> nuovo repair ->
    # loop autoalimentato. core_io.log_error rispetta questo flag.
    os.environ["ASTRAL_IN_REPAIR"] = "1"
    event_id = ""
    if "--event" in sys.argv:
        try:
            event_id = sys.argv[sys.argv.index("--event") + 1]
        except IndexError:
            event_id = ""
    if "--from-log" not in sys.argv and not event_id:
        return
    _log_run("avvio riparatore argv=%s" % (sys.argv[1:],))
    lock = os.path.join(BASE_DIR, ".repair_active.lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
    except FileExistsError:
        # [FIX REPAIR-LOCK] Prima un lock anche di un processo MORTO bloccava
        # il riparatore per 10 minuti in silenzio: l'utente vedeva
        # "autoriparazione avviata" e poi nulla. Ora verifichiamo che il PID
        # nel lock sia vivo; se non lo e' il lock e' stale e va rimosso subito.
        holder = ""
        try:
            with open(lock, "r", encoding="ascii", errors="replace") as fh:
                holder = fh.read().strip()
        except OSError:
            holder = ""
        alive = False
        if holder.isdigit():
            try:
                os.kill(int(holder), 0)
                alive = True
            except OSError:
                alive = False
        age = time.time() - os.path.getmtime(lock)
        if alive and age < 600:
            _log_run("lock attivo detenuto dal PID %s (%.0fs): nessuna azione." % (holder, age))
            return
        _log_run("lock stale (PID %s vivo=%s eta=%.0fs): rimosso." % (holder or "?", alive, age))
        try:
            os.remove(lock)
        except OSError as exc:
            _log_run("impossibile rimuovere il lock: %s" % exc)
            return
        return _cli()
    try:
        bus = None
        event = None
        if event_id:
            try:
                from utils import watchdog_bus as bus
                event = bus.claim_event(event_id)
            except Exception:
                bus = None
        if event_id and event is None:
            return  # evento gia' preso in carico da un altro riparatore
        state = _run_with_hold(event)
        # [FIX LOOP] Conta i fallimenti per target: dopo FAIL_THRESHOLD il
        # watchdog smette di rilanciare repair automatici su quel file.
        if state.status != "success":
            try:
                from utils import watchdog_bus as _bus
                _bus.record_repair_failure(state.file_path)
            except Exception:
                pass
        summary = {"status": state.status, "file": state.file_path,
                   "attempts": state.attempts, "error_type": state.error_type,
                   "last_error": state.last_error, "audit": state.audit_trail,
                   "patches": state.patches_applied, "tests": state.test_results,
                   "timestamp": time.time()}
        with open(os.path.join(BASE_DIR, ".repair_last.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        if bus is not None and event_id:
            # Esito indirizzato al processo che ha visto l'errore + broadcast a tutti.
            try:
                bus.write_result(event_id, {
                    "status": state.status,
                    "file": state.file_path,
                    "error_type": state.error_type,
                    "attempts": state.attempts,
                    "origin_pid": (event or {}).get("pid"),
                })
                origin_pid = (event or {}).get("pid")
                bus.close_event(event_id, status=state.status)
                ok = state.status == "success"
                bus.publish_notice(
                    "repair",
                    "Astral - Self-repair",
                    ("Riparazione riuscita su %s (%s)." % (os.path.basename(state.file_path), state.error_type)
                     if ok else
                     "Riparazione NON riuscita su %s (%s): intervento manuale."
                     % (os.path.basename(state.file_path), state.error_type)),
                    event_id=event_id,
                    origin_pid=origin_pid,
                    target_pid=origin_pid,
                )
            except Exception:
                pass
        if state.status == "success" and "--restart" in sys.argv:
            _log_run("riparazione riuscita: riavvio astral.py")
            subprocess.Popen([sys.executable, os.path.join(BASE_DIR, "astral.py")], cwd=BASE_DIR,
                             creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        else:
            _log_run("fine riparazione: status=%s file=%s tentativi=%s" % (
                state.status, os.path.basename(state.file_path or "?"), state.attempts))
        # [FIX HOLD-WINDOW] Con --hold la finestra resta aperta fino all'esito
        # e mostra un messaggio di conferma prima di chiudersi.
        if "--hold" in sys.argv:
            try:
                _hold_finish(state)
            except Exception as exc:
                log_error("repair_loop/hold_finish", exc)
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


if __name__ == "__main__":
    _cli()
