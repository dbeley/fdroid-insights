"""Lance l'export réel avec un watchdog qui dumpe les piles de tous les threads.

Sert à identifier où les workers se bloquent quand le job CI reste muet pendant
plus d'une heure (le job est alors tué par son timeout).
"""

import faulthandler
import os
import runpy
import sys
import threading
import time

DUMP_EVERY_SECONDS = 300


def progress_watchdog() -> None:
    """Trace l'heure toutes les minutes pour dater les silences du log."""
    while True:
        time.sleep(60)
        print(
            f"[watchdog] {time.strftime('%H:%M:%S')} "
            f"threads={threading.active_count()}",
            flush=True,
        )


if __name__ == "__main__":
    # Piles complètes de tous les threads, toutes les 5 minutes.
    faulthandler.dump_traceback_later(DUMP_EVERY_SECONDS, repeat=True, exit=False)
    threading.Thread(target=progress_watchdog, daemon=True).start()
    sys.path.insert(0, os.getcwd())
    sys.argv = ["fdroid_data_exporter.py"]
    runpy.run_path("fdroid_data_exporter.py", run_name="__main__")
