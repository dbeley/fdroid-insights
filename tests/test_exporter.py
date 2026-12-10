"""Tests for the export planning.

A full pass over the catalogue is ~4,000 GitHub repositories, close to the
hourly API quota of an Actions token: the exporter must refresh the most
useful repositories first and never exceed what the quota can pay for.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import fdroid_data_exporter as exporter
import stats_cache

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
STATS = {"repository_stars_count": 1, "repository_forks_count": 2}


def app(repository: str, domain: str = "github.com") -> dict:
    return {
        "app": f"app.{repository.replace('/', '.')}",
        "key": f"{domain}/{repository}" if repository else "",
        "domain": domain,
        "repository_name": repository,
        "record": {},
    }


def core(remaining: int, limit: int = 5000) -> MagicMock:
    return MagicMock(
        get_rate_limit=lambda: MagicMock(
            resources=MagicMock(core=MagicMock(remaining=remaining, limit=limit))
        )
    )


def test_new_repositories_are_fetched_before_old_ones():
    cache = {}
    stats_cache.put(cache, "github.com/recent/repo", STATS, now=NOW - timedelta(days=1))
    stats_cache.put(cache, "github.com/old/repo", STATS, now=NOW - timedelta(days=20))
    parsed = [
        app("old/repo"),
        app("recent/repo"),
        app("brand-new/repo"),
    ]

    planned = exporter._lookups_by_priority(parsed, cache, NOW)

    # The new app first, then the oldest entry; the recent one is still fresh.
    assert [job[0] for job in planned] == [
        "github.com/brand-new/repo",
        "github.com/old/repo",
    ]


def test_a_repository_shared_by_several_apps_is_fetched_once():
    cache = {}
    parsed = [app("owner/repo"), app("owner/repo"), app("owner/repo")]

    planned = exporter._lookups_by_priority(parsed, cache, NOW)

    assert planned == [("github.com/owner/repo", "github.com", "owner/repo")]


def test_apps_without_a_repository_are_never_fetched():
    planned = exporter._lookups_by_priority([app("")], {}, NOW)

    assert planned == []


def test_github_lookups_are_capped_by_the_remaining_quota():
    planned = [
        ("github.com/a/b", "github.com", "a/b"),
        ("gitlab.com/c/d", "gitlab.com", "c/d"),
    ]

    with patch.object(exporter, "_repository_apis") as apis:
        apis.return_value = {"github.com": core(remaining=150)}
        capped = exporter._github_budget(planned)

    # 150 - 200 reserve: nothing left for GitHub, but GitLab still runs.
    assert capped == [("gitlab.com/c/d", "gitlab.com", "c/d")]


def test_github_lookups_are_kept_when_the_quota_allows_them():
    planned = [
        ("github.com/a/b", "github.com", "a/b"),
        ("gitlab.com/c/d", "gitlab.com", "c/d"),
    ]

    with patch.object(exporter, "_repository_apis") as apis:
        apis.return_value = {"github.com": core(remaining=4000)}
        capped = exporter._github_budget(planned)

    assert capped == planned


def test_github_budget_survives_an_unreadable_rate_limit():
    planned = [("github.com/a/b", "github.com", "a/b")]

    with patch.object(exporter, "_repository_apis") as apis:
        apis.return_value = {
            "github.com": MagicMock(
                get_rate_limit=MagicMock(side_effect=OSError("boom"))
            )
        }
        assert exporter._github_budget(planned) == planned


def test_parse_app_builds_a_record_without_any_network_call():
    item = (
        1,
        (
            "com.example.app",
            {
                "metadata": {
                    "name": {"en-US": "Example"},
                    "summary": {"en-US": "An example"},
                    "sourceCode": "https://github.com/owner/repo/tree/main",
                    "categories": ["Internet", "Tools"],
                    "added": 1600000000,
                    "lastUpdated": 1700000000,
                }
            },
        ),
    )

    parsed = exporter._parse_app(item)

    assert parsed["key"] == "github.com/owner/repo"
    assert parsed["domain"] == "github.com"
    assert parsed["record"] == {
        "name": "Example",
        "icon": "",
        "id": "com.example.app",
        "repository": "https://github.com/owner/repo/tree/main",
        "repository_domain": "github.com",
        "summary": "An example",
        "categories": "Internet, Tools",
        "added": 1600000000,
        "last_updated": 1700000000,
        "url": "https://f-droid.org/en/packages/com.example.app",
    }


def test_parse_app_handles_a_missing_source_code():
    item = (
        1,
        (
            "com.example.app",
            {
                "metadata": {
                    "name": {"en-US": "Example"},
                    "added": 1600000000,
                    "lastUpdated": 1700000000,
                }
            },
        ),
    )

    parsed = exporter._parse_app(item)

    assert parsed["key"] == ""
    assert parsed["record"]["repository"] == ""


def test_parse_app_skips_unusable_metadata():
    assert exporter._parse_app((1, ("com.example.app", {}))) is None
