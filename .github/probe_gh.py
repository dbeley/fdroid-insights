"""Sonde le quota GitHub d'un run Actions : 400 requêtes séquentielles puis 400 à 5 threads."""
import os, time, threading, collections, requests

TOKEN = os.environ["GITHUB_TOKEN"]
URL = "https://api.github.com/repos/dbeley/fdroid-insights"
S = requests.Session()
S.headers.update({"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"})

def one():
    r = S.get(URL, timeout=30)
    return r.status_code, r.headers.get("x-ratelimit-remaining"), r.headers.get("retry-after"), r.text[:120]

def report(label, results):
    codes = collections.Counter(c for c, *_ in results)
    rem = [r for _, r, _, _ in results if r is not None]
    print(f"{label}: codes={dict(codes)} remaining={rem[0] if rem else '?'}->{rem[-1] if rem else '?'}", flush=True)
    for c, r, ra, body in results:
        if c >= 400:
            print(f"  FAIL {c} remaining={r} retry-after={ra} body={body}", flush=True)
            break

start = time.time()
results = [one() for _ in range(400)]
report(f"400 sequentiel en {time.time()-start:.1f}s", results)

lock = threading.Lock()
results = []
def worker(_):
    res = one()
    with lock:
        results.append(res)

start = time.time()
threads = [threading.Thread(target=worker, args=(i,)) for i in range(400)]
for t in threads: t.start()
for t in threads: t.join()
report(f"400 concurrents en {time.time()-start:.1f}s", results)

r = requests.get("https://api.github.com/rate_limit", headers=S.headers, timeout=30).json()
print("final:", r["resources"]["core"], flush=True)
