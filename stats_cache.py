"""Cache des statistiques de dépôt (étoiles/fourches) récupérées pour chaque app.

Ces chiffres sont décoratifs, mais un rafraîchissement complet du catalogue
représente ~4 000 dépôts GitHub : de quoi épuiser le quota horaire de l'API d'un
run Actions, et faire dormir le job jusqu'au reset (jusqu'à une heure). Les
entrées sont donc réutilisées d'un run à l'autre, et rafraîchies à échéance.

Le fichier de cache est versionné : les entrées sont stockées de façon compacte
``[fetched_at (epoch seconds), stars, forks]``, une ligne par dépôt, ce qui
garde le fichier et ses diffs petits.
"""

import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Un run hebdomadaire rafraîchit tout le catalogue ; cette échéance sert surtout
# à ne rien re-télécharger quand un run est relancé dans la même semaine.
DEFAULT_TTL_DAYS = 7
STATS_KEYS = ("repository_stars_count", "repository_forks_count")
_ENTRY_LENGTH = 3


def load(path: str) -> dict:
    try:
        with open(path) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(cache, dict):
        logger.warning(f"Ignoring malformed cache file {path}.")
        return {}
    return cache


def save(path: str, cache: dict) -> None:
    with open(path, "w") as f:
        json.dump(cache, f, indent=1, sort_keys=True)
        f.write("\n")


def _fetched_at(cache: dict, key: str):
    entry = cache.get(key)
    if not isinstance(entry, list) or len(entry) != _ENTRY_LENGTH:
        return None
    fetched_at = entry[0]
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
        return None
    return fetched_at


def get(cache: dict, key: str):
    """Return the cached stats for `key`, whatever their age, or None."""
    if _fetched_at(cache, key) is None:
        return None
    _, stars, forks = cache[key]
    return dict(zip(STATS_KEYS, (stars, forks)))


def age(cache: dict, key: str, now=None) -> float | None:
    """Seconds since `key` was fetched, or None when it is absent/unusable."""
    fetched_at = _fetched_at(cache, key)
    if fetched_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0.0, now.timestamp() - fetched_at)


def put(cache: dict, key: str, stats: dict, now=None) -> None:
    now = now or datetime.now(timezone.utc)
    cache[key] = [
        int(now.timestamp()),
        *(stats.get(name) for name in STATS_KEYS),
    ]
