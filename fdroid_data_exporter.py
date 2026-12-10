import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from concurrent.futures import as_completed
from datetime import datetime, timezone

import pandas as pd
from github import Github
from gitlab import Gitlab
from urllib3.util.retry import Retry

import stats_cache
from utils import (
    get_codeberg_repository_data,
    get_core_rate_limit,
    get_github_repository_data,
    get_gitlab_repository_data,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s :: %(message)s")
logger = logging.getLogger(__name__)

# A single unhandled error used to abort the whole export and freeze the
# published data, so apps are now exported individually. Above a certain
# failure ratio the run still aborts, to avoid silently publishing a partial
# dataset (for instance after a change in the F-Droid metadata format).
MAX_UNEXPECTED_ERROR_RATIO = 0.01

# Every app costs one HTTP request and the export is I/O bound: a full pass is
# ~4,000 repositories, which took hours when they were fetched one at a time.
# 10 threads bring that down to a couple of minutes (the API serves >70 req/s).
MAX_WORKERS = 10
API_TIMEOUT_SECONDS = 15
STATS_CACHE_FILE = "repository_stats_cache.json"

# Statistics older than this are refreshed. A weekly run walks the whole
# catalogue, so this mostly avoids re-fetching when a run is triggered again
# within the same week.
STATS_CACHE_TTL_DAYS = 7

# GitHub allows 5,000 requests/hour for the Actions token. Keep a margin, so a
# re-dispatched run still has quota left: past that point apps keep their
# cached statistics instead of the export failing or stalling.
GITHUB_QUOTA_RESERVE = 200

# Hard deadline for the lookup phase. Third-party APIs (GitLab, Codeberg) can
# hang for the whole request timeout, which is how 800 lookups once took half
# an hour: whatever is not fetched by then is published from the cache, and the
# next run picks it up.
MAX_FETCH_SECONDS = 420

_thread_local = threading.local()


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
        core = get_core_rate_limit(_repository_apis()["github.com"])
    except Exception as error:  # noqa: BLE001
        logger.warning("Could not read the GitHub rate limit (%s).", error)
        return planned
    budget = max(0, core.remaining - GITHUB_QUOTA_RESERVE)
    if len(github_planned) <= budget:
        return planned
    logger.warning(
        "GitHub quota: %s/%s requests left, refreshing %s of %s repositories "
        "this run; the others keep their cached statistics.",
        core.remaining,
        core.limit,
        budget,
        len(github_planned),
    )
    allowed = {
        job[0] for job in github_planned[:budget]  # misses first, then the oldest
    }
    return [job for job in planned if job[1] != "github.com" or job[0] in allowed]


def _fetch(job: tuple) -> tuple[str, dict]:
    key, repository_domain, repository_name = job
    apis = _repository_apis()
    try:
        match repository_domain:
            case "github.com":
                stats = get_github_repository_data(apis["github.com"], repository_name)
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
        return key, {}
    return key, stats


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
    logger.info(
        "%s repositories to refresh (%s apps, %s served from the cache).",
        len(planned),
        total_apps,
        len({app["key"] for app in parsed if app["key"]}) - len(planned),
    )

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(_fetch, job): job for job in planned}
        refreshed = 0
        try:
            for future in as_completed(futures, timeout=MAX_FETCH_SECONDS):
                key, stats = future.result()
                refreshed += 1
                if stats:
                    stats_cache.put(cache, key, stats, now=now)
                if refreshed % 100 == 0:
                    logger.info(
                        "[%s/%s] repositories refreshed", refreshed, len(planned)
                    )
        except FuturesTimeout:
            logger.warning(
                "Lookup deadline (%ss) reached: publishing %s of %s repositories, "
                "the rest keeps its cached statistics.",
                MAX_FETCH_SECONDS,
                refreshed,
                len(planned),
            )
            for future in futures:
                future.cancel()
        logger.info("[%s/%s] repositories refreshed", refreshed, len(planned))

    # Saved before the export is written: what was fetched is still valid.
    stats_cache.save(STATS_CACHE_FILE, cache)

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
