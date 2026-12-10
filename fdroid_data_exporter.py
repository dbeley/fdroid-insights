import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timezone

import pandas as pd
from github import Github
from gitlab import Gitlab
from urllib3.util.retry import Retry

import stats_cache
from utils import (
    GithubQuotaExhausted,
    get_codeberg_repository_data,
    get_github_repositories_data,
    get_gitlab_repository_data,
    get_graphql_rate_limit,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s :: %(message)s")
logger = logging.getLogger(__name__)

# A single unhandled error used to abort the whole export and freeze the
# published data, so apps are now exported individually. Above a certain
# failure ratio the run still aborts, to avoid silently publishing a partial
# dataset (for instance after a change in the F-Droid metadata format).
MAX_UNEXPECTED_ERROR_RATIO = 0.01

# GitHub repositories are fetched in GraphQL batches (~40 requests for the
# whole catalogue); the other forges are queried one by one, with a small pool.
MAX_WORKERS = 6
API_TIMEOUT_SECONDS = 15
STATS_CACHE_FILE = "repository_stats_cache.json"

# Statistics older than this are refreshed. A weekly run walks the whole
# catalogue, so this mostly avoids re-fetching when a run is triggered again
# within the same week.
STATS_CACHE_TTL_DAYS = 7

# GitHub allows 5,000 GraphQL points/hour (1 point per repository). Keep a
# margin, so a re-dispatched run still has quota left: past that point apps
# keep their cached statistics instead of the export failing.
GITHUB_QUOTA_RESERVE = 200

# Hard deadline for the non-GitHub lookups. GitLab/Codeberg can hang (DNS or
# throttling on shared runner IPs): whatever is not fetched by then is
# published from the cache, and the next run picks it up. The workers are
# daemon threads, so a request still in flight cannot hold the job open.
MAX_FETCH_SECONDS = 120

# A forge that answers slower than this is not worth waiting for: after a few
# slow calls it is skipped for the rest of the run.
SLOW_CALL_SECONDS = 5
MAX_SLOW_CALLS = 3

_thread_local = threading.local()
_slow_calls = {}
_slow_calls_lock = threading.Lock()


def _repository_apis() -> dict:
    """Build the API clients, one set per thread (sessions are not shared)."""
    apis = getattr(_thread_local, "apis", None)
    if apis is None:
        # Retry 5xx and network errors a couple of times, but never 403:
        # PyGithub's own GithubRetry waits until X-RateLimit-Reset (up to a
        # full hour) on a rate limit, silently, which is what made the CI job
        # hang until its timeout.
        retry = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=frozenset({"GET"}),
        )
        apis = _thread_local.apis = {
            "github.com": Github(
                os.environ.get("GITHUB_TOKEN"),
                timeout=API_TIMEOUT_SECONDS,
                retry=retry,
            ),
            "gitlab.com": Gitlab(
                private_token=os.environ.get("GITLAB_TOKEN"),
                timeout=API_TIMEOUT_SECONDS,
            ),
            "invent.kde.org": Gitlab(
                url="https://invent.kde.org",
                private_token=os.environ.get("GITLAB_KDE_TOKEN"),
                timeout=API_TIMEOUT_SECONDS,
            ),
        }
    return apis


def _extract_repository_name(repository: str, repository_domain: str) -> str:
    repository_name = (
        repository.split("://")[-1].split(f"{repository_domain}/")[-1].strip("/")
    )
    if repository_name.count("/") > 1:
        repository_name = (
            repository_name.split("/")[0] + "/" + repository_name.split("/")[1]
        )
    return repository_name


def _parse_app(item) -> dict | None:
    """Build the record of one app (no network call)."""
    index, (app_name, app_raw_data) = item
    try:
        metadata = app_raw_data["metadata"]
        repository = metadata.get("sourceCode", "")
        repository_domain = (
            repository.split("://")[1].split("/")[0] if repository else ""
        )
        repository_name = (
            _extract_repository_name(repository, repository_domain)
            if repository
            else ""
        )
        summary_en = (
            metadata["summary"].get("en-US", "") if "summary" in metadata else ""
        )
        icon_url = metadata["icon"].get("en-US", "") if "icon" in metadata else ""
        if icon_url:
            icon_url = f"https://f-droid.org/repo{icon_url['name']}"

        categories = ", ".join(metadata.get("categories", []))

        return {
            "app": app_name,
            "key": (
                f"{repository_domain}/{repository_name}" if repository_name else ""
            ),
            "domain": repository_domain,
            "repository_name": repository_name,
            "record": {
                "name": metadata["name"]["en-US"],
                "icon": icon_url,
                "id": app_name,
                "repository": repository,
                "repository_domain": repository_domain,
                "summary": summary_en,
                # "description" is left out on purpose: too large for the page.
                "categories": categories,
                "added": metadata["added"],
                "last_updated": metadata["lastUpdated"],
                "url": f"https://f-droid.org/en/packages/{app_name}",
            },
        }
    except Exception as error:
        logger.warning(
            "Skipping %s: unexpected %s (%s)",
            app_name,
            type(error).__name__,
            error,
        )
        return None


def _lookups_by_priority(parsed: list[dict], cache: dict, now) -> list[tuple]:
    """Repositories to fetch, the most useful first: new apps, then the oldest."""
    repositories = {}
    for app in parsed:
        if not app["key"]:
            continue
        repositories[app["key"]] = (app["domain"], app["repository_name"])

    missing, stale = [], []
    for key, (domain, name) in repositories.items():
        entry_age = stats_cache.age(cache, key, now=now)
        if entry_age is None:
            missing.append((key, domain, name))
        elif entry_age > STATS_CACHE_TTL_DAYS * 86400:
            stale.append((entry_age, key, domain, name))
    stale.sort(reverse=True)
    return missing + [(key, domain, name) for _, key, domain, name in stale]


def _github_budget(planned: list[tuple]) -> list[tuple]:
    """Drop the GitHub lookups the remaining hourly quota cannot pay for."""
    github_planned = [job for job in planned if job[1] == "github.com"]
    if not github_planned:
        return planned
    try:
        graphql = get_graphql_rate_limit(_repository_apis()["github.com"])
    except Exception as error:  # noqa: BLE001
        logger.warning("Could not read the GitHub rate limit (%s).", error)
        return planned
    budget = max(0, graphql.remaining - GITHUB_QUOTA_RESERVE)
    if len(github_planned) <= budget:
        return planned
    logger.warning(
        "GitHub quota: %s/%s points left, refreshing %s of %s repositories "
        "this run; the others keep their cached statistics.",
        graphql.remaining,
        graphql.limit,
        budget,
        len(github_planned),
    )
    allowed = {
        job[0] for job in github_planned[:budget]  # misses first, then the oldest
    }
    return [job for job in planned if job[1] != "github.com" or job[0] in allowed]


def _refresh_github(jobs: list[tuple], cache: dict, now) -> int:
    """Refresh every GitHub repository with a handful of batched queries."""
    names = [job[2] for job in jobs]
    if not names:
        return 0
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        logger.warning("GITHUB_TOKEN is not set, skipping the GitHub lookups.")
        return 0
    try:
        stats_by_name = get_github_repositories_data(token, names)
    except GithubQuotaExhausted as error:
        logger.warning(
            "GitHub quota exhausted, the remaining repositories keep their "
            "cached statistics (%s).",
            error,
        )
        return 0
    for repository_name, stats in stats_by_name.items():
        stats_cache.put(cache, f"github.com/{repository_name}", stats, now=now)
    unreadable = len(names) - len(stats_by_name)
    if unreadable:
        logger.warning(
            "%s/%s GitHub repositories could not be read (blocked or deleted).",
            unreadable,
            len(names),
        )
    return len(stats_by_name)


def _is_domain_disabled(domain: str) -> bool:
    with _slow_calls_lock:
        return _slow_calls.get(domain, 0) >= MAX_SLOW_CALLS


def _record_call_duration(domain: str, seconds: float) -> None:
    if seconds <= SLOW_CALL_SECONDS:
        return
    with _slow_calls_lock:
        count = _slow_calls.get(domain, 0) + 1
        _slow_calls[domain] = count
        disabled = count == MAX_SLOW_CALLS
    if disabled:
        logger.warning(
            "%s answered in more than %ss on %s calls, skipping it for the "
            "rest of the run.",
            domain,
            SLOW_CALL_SECONDS,
            MAX_SLOW_CALLS,
        )


def _fetch_other_forge(job: tuple) -> dict:
    key, repository_domain, repository_name = job
    if _is_domain_disabled(repository_domain):
        return {}
    apis = _repository_apis()
    started = time.monotonic()
    try:
        match repository_domain:
            case "gitlab.com":
                stats = get_gitlab_repository_data(apis["gitlab.com"], repository_name)
            case "invent.kde.org":
                stats = get_gitlab_repository_data(
                    apis["invent.kde.org"], repository_name
                )
            case "codeberg.org":
                stats = get_codeberg_repository_data(repository_name)
            case _:
                stats = {}
    except Exception as error:
        # One repository must never abort the whole export: the app keeps its
        # cached statistics (or none) and the run goes on.
        logger.warning(
            "Skipping %s/%s: unexpected %s (%s)",
            repository_domain,
            repository_name,
            type(error).__name__,
            error,
        )
        return {}
    _record_call_duration(repository_domain, time.monotonic() - started)
    return stats


def _refresh_other_forges(jobs: list[tuple], cache: dict, now) -> int:
    """Refresh the other forges in daemon threads, within a hard deadline."""
    if not jobs:
        return 0
    pending = queue.Queue()
    for job in jobs:
        pending.put(job)
    refreshed = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            try:
                job = pending.get_nowait()
            except queue.Empty:
                return
            stats = _fetch_other_forge(job)
            with lock:
                refreshed.append((job[0], stats))

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(MAX_WORKERS)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + MAX_FETCH_SECONDS
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))

    with lock:
        done = list(refreshed)
    if len(done) < len(jobs):
        logger.warning(
            "Lookup deadline (%ss) reached: %s of %s repositories on other "
            "forges were refreshed, the rest keeps its cached statistics.",
            MAX_FETCH_SECONDS,
            len(done),
            len(jobs),
        )
    for key, stats in done:
        if stats:
            stats_cache.put(cache, key, stats, now=now)
    return len(done)


def main() -> None:
    with open("index-v2.json", "rb") as f:
        json_object = json.load(f)

    # two parent objects: repo and packages
    # repo object: name, description, icon, address, mirrors, timestamp,
    # antiFeatures, categories, releaseChannels
    # packages object: name of all the apps (5000+)
    json_items = list(json_object["packages"].items())
    total_apps = len(json_items)
    logger.info("Parsing %s apps...", total_apps)

    parsed = []
    unexpected_errors = 0
    for item in enumerate(json_items, 1):
        app = _parse_app(item)
        if app is None:
            unexpected_errors += 1
        else:
            parsed.append(app)

    cache = stats_cache.load(STATS_CACHE_FILE)
    now = datetime.now(timezone.utc)
    planned = _github_budget(_lookups_by_priority(parsed, cache, now))
    github_jobs = [job for job in planned if job[1] == "github.com"]
    other_jobs = [job for job in planned if job[1] != "github.com"]
    logger.info(
        "%s repositories to refresh (%s apps, %s GitHub in batches, %s on other "
        "forges, %s served from the cache).",
        len(planned),
        total_apps,
        len(github_jobs),
        len(other_jobs),
        len({app["key"] for app in parsed if app["key"]}) - len(planned),
    )

    refreshed = _refresh_github(github_jobs, cache, now)
    refreshed += _refresh_other_forges(other_jobs, cache, now)

    # Saved before the export is written: what was fetched is still valid.
    stats_cache.save(STATS_CACHE_FILE, cache)
    logger.info("%s/%s repositories refreshed.", refreshed, len(planned))

    list_data = []
    for app in parsed:
        stats = stats_cache.get(cache, app["key"]) if app["key"] else None
        list_data.append({**app["record"], **(stats or {})})

    if unexpected_errors:
        logger.warning("%s/%s apps were skipped.", unexpected_errors, total_apps)
        if unexpected_errors > max(10, total_apps * MAX_UNEXPECTED_ERROR_RATIO):
            raise RuntimeError(
                f"{unexpected_errors}/{total_apps} apps could not be exported, "
                "aborting instead of publishing a partial export."
            )

    df = pd.DataFrame.from_records(list_data)
    # Columns are missing when every lookup failed (rate limit, invalid token):
    # fail on the export itself rather than on a KeyError at the end of a run.
    for column in ("repository_stars_count", "repository_forks_count"):
        if column not in df.columns:
            df[column] = pd.NA
    df = df.astype(
        {
            "repository_stars_count": "Int64",
            "repository_forks_count": "Int64",
        }
    )
    df = df.sort_values(by=["name"])
    df.to_csv("export.csv", index=False)


if __name__ == "__main__":
    main()
