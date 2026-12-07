# -*- coding: utf-8 -*-
# test_task_hook.py - Copertura del dispatcher degli hook git (policy Astral):
# accettazione/rifiuto dei messaggi, merge e revert esenti, log dei bypass.
# Standalone ("py test_task_hook.py") e compatibile pytest.
# --- bootstrap path (file spostati in sottocartelle) ---
import os as _os_boot, sys as _sys_boot
_ROOT_BOOT = _os_boot.path.dirname(_os_boot.path.dirname(_os_boot.path.abspath(__file__)))
if _ROOT_BOOT not in _sys_boot.path:
    _sys_boot.path.insert(0, _ROOT_BOOT)
# --- fine bootstrap ---
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils import task_hook as H
from _test_support import Patcher, cleanup, run_all, temp_dir


# Stato finto delle task usato dai test: id -> status.
# 42 e 1 sono 'in_progress' (validi), 7 e' 'integrated' (chiuso).
_FAKE_TASKS = {1: "in_progress", 42: "in_progress", 7: "integrated"}


class Hook(object):
    """Isola task_hook su una cartella temporanea (log bypass e repo finto)."""

    def __init__(self):
        self.tmp = temp_dir()
        self.p = Patcher()

    def __enter__(self):
        self.p.set(H, "BASE_DIR", self.tmp)
        os.makedirs(os.path.join(self.tmp, ".git"), exist_ok=True)
        # Isola la validazione dell'ID dal DB reale: senza questo i test
        # dipenderebbero dallo stato delle task sulla macchina.
        from tools import task_tracker as _tt

        def _fake_get_task(task_id):
            if task_id in _FAKE_TASKS:
                return {"id": task_id, "status": _FAKE_TASKS[task_id]}
            return {"error": "Task %s inesistente." % task_id}

        self.p.set(_tt, "get_task", _fake_get_task)
        return self

    def scrivi(self, contenuto):
        percorso = os.path.join(self.tmp, "COMMIT_EDITMSG")
        with open(percorso, "w", encoding="utf-8") as f:
            f.write(contenuto)
        return percorso

    def bypass_log(self):
        percorso = os.path.join(self.tmp, ".git", "task_bypass.log")
        if not os.path.exists(percorso):
            return ""
        with open(percorso, encoding="utf-8") as f:
            return f.read()

    def __exit__(self, *exc):
        self.p.restore()
        cleanup(self.tmp)
        return False


# ------------------------------------------------------------------ commit-msg

def test_commit_msg_accetta_la_convenzione():
    with Hook() as h:
        assert H.cmd_commit_msg(h.scrivi("feat(#42): aggiunge tracker\n")) == 0
        assert h.bypass_log() == ""


def test_commit_msg_rifiuta_senza_id_e_logga():
    with Hook() as h:
        assert H.cmd_commit_msg(h.scrivi("aggiunge tracker senza id\n")) == 1
        log = h.bypass_log()
        assert "RIFIUTATO" in log
        assert "aggiunge tracker senza id" in log


def test_commit_msg_esenta_merge_e_revert():
    with Hook() as h:
        assert H.cmd_commit_msg(h.scrivi("Merge branch 'task/1-x'\n")) == 0
        assert H.cmd_commit_msg(h.scrivi("Revert \"feat(#1): x\"\n")) == 0
        assert h.bypass_log() == ""


def test_commit_msg_file_inesistente_non_blocca():
    with Hook() as h:
        # Non riuscire a leggere il messaggio non deve impedire il commit.
        assert H.cmd_commit_msg(os.path.join(h.tmp, "manca.txt")) == 0


def test_commit_msg_usa_la_prima_riga_per_le_esenzioni():
    with Hook() as h:
        assert H.cmd_commit_msg(h.scrivi("feat(#1): titolo\n\nMerge di altra roba\n")) == 0


def test_commit_msg_rifiuta_id_inesistente_nel_db():
    with Hook() as h:
        assert H.cmd_commit_msg(h.scrivi("feat(#999): id mai allocato\n")) == 1
        assert "inesistente" in h.bypass_log()


def test_commit_msg_rifiuta_id_gia_integrato():
    with Hook() as h:
        # Riusare un ID chiuso per lavoro nuovo e' l'errore che ha generato i #0.
        assert H.cmd_commit_msg(h.scrivi("chore(#7): lavoro nuovo su id chiuso\n")) == 1
        assert "integrato" in h.bypass_log()


# ------------------------------------------------------------------ post-merge

def test_post_merge_non_scrive_mai_sul_registro():
    with Hook() as h:
        # Il post-merge e' SOLO notifica: nessuna scrittura su DB o file.
        prima = os.listdir(h.tmp)
        assert H.cmd_post_merge("0") == 0
        assert set(os.listdir(h.tmp)) == set(prima)


def test_post_merge_tollera_un_repo_non_git():
    with Hook() as h:
        # BASE_DIR temporaneo non e' un repo: git fallisce, l'hook non deve crashare.
        assert H.cmd_post_merge("1") == 0


# ---------------------------------------------------------------------- main

def test_main_dispatch_e_argomenti_insufficienti():
    with Hook() as h:
        assert H.main(["task_hook.py"]) == 0
        assert H.main(["task_hook.py", "azione-ignota"]) == 0
        assert H.main(["task_hook.py", "commit-msg", h.scrivi("feat(#1): ok\n")]) == 0
        assert H.main(["task_hook.py", "commit-msg", h.scrivi("no id\n")]) == 1


if __name__ == "__main__":
    run_all(globals(), title="test_task_hook.py")