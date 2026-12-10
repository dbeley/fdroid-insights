"""Tests for the repository stats cache.

The cache only exists to keep the weekly export cheap: it returns whatever it
has, the exporter decides what is worth refreshing, and a broken cache file
must never abort a run.
"""

from datetime import datetime, timedelta, timezone

import stats_cache

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
KEY = "github.com/dbeley/fdroid-insights"
STATS = {"repository_stars_count": 12, "repository_forks_count": 3}


def test_put_then_get_reports_the_age():
    cache = {}
    stats_cache.put(cache, KEY, STATS, now=NOW)

    assert stats_cache.get(cache, KEY) == STATS
    assert stats_cache.age(cache, KEY, now=NOW + timedelta(days=2)) == 2 * 86400


def test_old_entries_are_still_usable():
    """The exporter decides what to refresh; the cache never drops a value."""
    cache = {}
    stats_cache.put(cache, KEY, STATS, now=NOW)

    later = NOW + timedelta(days=stats_cache.DEFAULT_TTL_DAYS + 1)

    assert stats_cache.get(cache, KEY) == STATS
    assert stats_cache.age(cache, KEY, now=later) > (
        stats_cache.DEFAULT_TTL_DAYS * 86400
    )


def test_missing_and_malformed_entries_are_ignored():
    cache = {
        "github.com/a/b": "not an entry",
        "github.com/c/d": ["only two", 1],
        "github.com/e/f": ["not a timestamp", 1, 2],
        "github.com/g/h": [True, 1, 2],
    }

    for key in cache:
        assert stats_cache.get(cache, key) is None
        assert stats_cache.age(cache, key, now=NOW) is None
    assert stats_cache.get(cache, "github.com/unknown/repo") is None
    assert stats_cache.age(cache, "github.com/unknown/repo", now=NOW) is None


def test_load_ignores_broken_or_missing_file(tmp_path):
    assert stats_cache.load(str(tmp_path / "does-not-exist.json")) == {}

    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert stats_cache.load(str(broken)) == {}

    not_a_mapping = tmp_path / "list.json"
    not_a_mapping.write_text("[1, 2, 3]")
    assert stats_cache.load(str(not_a_mapping)) == {}


def test_save_then_load_roundtrip(tmp_path):
    path = str(tmp_path / "cache.json")
    cache = {}
    stats_cache.put(
        cache,
        "gitlab.com/group/project",
        {"repository_stars_count": 7, "repository_forks_count": None},
        now=NOW,
    )

    stats_cache.save(path, cache)

    assert stats_cache.get(stats_cache.load(path), "gitlab.com/group/project") == {
        "repository_stars_count": 7,
        "repository_forks_count": None,
    }
