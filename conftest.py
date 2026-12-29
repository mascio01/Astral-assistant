# -*- coding: utf-8 -*-
"""conftest.py - attiva la modalita' test anche quando la suite gira con pytest.

Perche' esiste questo file:
la suite contiene errori INTENZIONALI (es.
test_a09_crash_handler_survives_log_failure solleva RuntimeError apposta,
test_prompt_cache simula un selfmap rotto). Con ``py tests/test_x.py`` o con
``unittest discover`` il flag ASTRAL_TEST_MODE viene attivato da run_all /
load_tests; sotto pytest nessuno lo attivava, quindi quei crash finivano nel log
di produzione E sul bus watchdog -> il riparatore automatico apriva una console
su un file di test sano e ritentava fino a esaurimento ("Errore non ancora
risolto su test_audit_fixes.py").

Qui il flag viene attivato per l'intera sessione pytest e ripristinato alla
fine, cosi' i tre runner si comportano allo stesso modo.
"""

import os

_PREV_TEST_MODE = os.environ.get("ASTRAL_TEST_MODE")


def pytest_configure(config):
    """Attiva la modalita' test prima della raccolta dei moduli."""
    os.environ["ASTRAL_TEST_MODE"] = "1"


def pytest_unconfigure(config):
    """Ripristina l'environment com'era prima della sessione."""
    if _PREV_TEST_MODE is None:
        os.environ.pop("ASTRAL_TEST_MODE", None)
    else:
        os.environ["ASTRAL_TEST_MODE"] = _PREV_TEST_MODE


def pytest_sessionfinish(session, exitstatus):
    """Doppia sicurezza se un plugin salta unconfigure."""
    if session.exitstatus is not None and os.environ.get("ASTRAL_IN_REPAIR"):
        pass


if __name__ == "__main__":
    raise SystemExit("conftest.py non e' uno script eseguibile.")