"""Reproduit la charge réelle de l'export : ~4000 dépôts GitHub *distincts*.

Objectif : voir ce que GitHub renvoie quand l'export réel bloque (le job
s'arrête net après quelques centaines de dépôts puis reprend à l'heure pile).
On tape l'API en direct, sans PyGithub, pour ne pas masquer les retries.
"""

import collections
import os
import sys
import threading
import time

import requests

TOKEN = os.environ["GITHUB_TOKEN"]
WORKERS = 20
REPOS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "repos.txt")

repos = [line.strip() for line in open(REPOS_FILE) if line.strip()]
print(f"{len(repos)} dépôts à interroger, {WORKERS} threads", flush=True)

statuses = collections.Counter()
failures = []
lock = threading.Lock()
session = requests.Session()
session.headers.update(
    {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "fdroid-insights-probe",
    }
)


def rate_limit() -> dict:
    return requests.get(
        "https://api.github.com/rate_limit", headers=session.headers, timeout=30
    ).json()["resources"]["core"]


def fetch(repo_name: str) -> None:
    try:
        response = session.get(
            f"https://api.github.com/repos/{repo_name}", timeout=30
        )
        code = response.status_code
        remaining = response.headers.get("x-ratelimit-remaining")
        retry_after = response.headers.get("retry-after")
        reset = response.headers.get("x-ratelimit-reset")
    except Exception as error:  # noqa: BLE001
        code, remaining, retry_after, reset = f"EXC {type(error).__name__}", None, None, None
        response = None
    with lock:
        statuses[code] += 1
        if code != 200 and len(failures) < 10:
            failures.append(
                {
                    "repo": repo_name,
                    "status": code,
                    "remaining": remaining,
                    "retry_after": retry_after,
                    "reset": reset,
                    "body": (response.text[:200] if response is not None else ""),
                }
            )
            print(
                f"  FAIL {repo_name}: status={code} remaining={remaining} "
                f"retry_after={retry_after} reset={reset} "
                f"body={(response.text[:120] if response is not None else '')}",
                flush=True,
            )


before = rate_limit()
print("quota avant:", before, flush=True)
start = time.time()

threads = []
for repo_name in repos:
    thread = threading.Thread(target=fetch, args=(repo_name,))
    thread.start()
    threads.append(thread)
    while sum(1 for t in threads if t.is_alive()) >= WORKERS:
        time.sleep(0.01)
for thread in threads:
    thread.join()

elapsed = time.time() - start
print(f"terminé en {elapsed:.0f}s ({len(repos) / elapsed:.1f} req/s)", flush=True)
print("codes:", dict(statuses), flush=True)
print("échecs:", failures, flush=True)
print("quota après:", rate_limit(), flush=True)
sys.exit(0 if set(statuses) <= {200} else 1)
