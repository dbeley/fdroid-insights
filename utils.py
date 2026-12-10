import json
import logging
import time

import requests
from github import Github
from gitlab import Gitlab
from gitlab.exceptions import GitlabAuthenticationError
from gitlab.exceptions import GitlabError
from gitlab.exceptions import GitlabGetError
from github.GithubException import GithubException
from github.GithubException import UnknownObjectException
from github.GithubException import RateLimitExceededException

logger = logging.getLogger(__name__)

# Fetched repository metadata is only used to display stars/forks counts, so any
# repository we cannot read (blocked, deleted, renamed, rate-limited...) is
# skipped rather than aborting the whole export.

# Waiting for a rate-limit reset can cost a full hour, and one sleep per app
# multiplies it by the size of the catalogue: on a rate limit the repository is
# skipped instead (its cached statistics are kept), and the next run refreshes
# it. The quota is also checked before the export starts (fdroid_data_exporter).
_rate_limit_warned = False


# Fetching ~4,000 repositories one by one is what made the weekly export slow:
# it hammers the REST API, is close to the hourly quota, and PyGithub's retry
# policy then sleeps until the quota resets. GitHub's GraphQL API returns the
# stars/forks of 100 repositories per request, so the same catalogue costs ~40
# requests instead of ~4,000 (1 point per repository, 5,000 points/hour).
GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
GITHUB_BATCH_SIZE = 100
GITHUB_TIMEOUT_SECONDS = 20

# GitHub also enforces a secondary rate limit on GraphQL (~2,000 points per
# minute): batches are spaced out, and a 403 secondary limit pauses the run
# instead of dropping the remaining repositories.
GITHUB_BATCH_DELAY_SECONDS = 4
GITHUB_SECONDARY_LIMIT_PAUSE_SECONDS = 30


class GithubQuotaExhausted(Exception):
    """The GitHub API refused a request because of the rate limit."""


def get_graphql_rate_limit(g: Github):
    """Return the GraphQL rate limit (1 point per repository fetched)."""
    rate_limit = g.get_rate_limit()
    resources = getattr(rate_limit, "resources", None)
    return resources.graphql if resources is not None else rate_limit.graphql


def _graphql_query(repository_names: list[str]) -> tuple[str, dict[str, str]]:
    """Build one aliased GraphQL query asking for the stars/forks of each repo."""
    fields = []
    aliases = {}
    for index, repository_name in enumerate(repository_names):
        owner, _, name = repository_name.partition("/")
        alias = f"r{index}"
        aliases[alias] = repository_name
        fields.append(
            f"{alias}: repository("
            f"owner: {json.dumps(owner)}, name: {json.dumps(name)}"
            ") { stargazerCount forkCount }"
        )
    return "query { " + " ".join(fields) + " }", aliases


def _query_github_batch(
    token: str, repository_names: list[str], allow_secondary_limit_retry: bool = True
) -> dict[str, dict]:
    """Fetch one batch; repositories that cannot be read are simply absent."""
    query, aliases = _graphql_query(repository_names)
    response = requests.post(
        GITHUB_GRAPHQL_URL,
        json={"query": query},
        headers={
            "Authorization": f"bearer {token}",
            "Accept": "application/json",
            "User-Agent": "fdroid-insights",
        },
        timeout=GITHUB_TIMEOUT_SECONDS,
    )
    if response.status_code in (401, 403):
        message = response.text[:400]
        if "secondary rate limit" in message and allow_secondary_limit_retry:
            logger.warning(
                "GitHub secondary rate limit reached, pausing %ss.",
                GITHUB_SECONDARY_LIMIT_PAUSE_SECONDS,
            )
            time.sleep(GITHUB_SECONDARY_LIMIT_PAUSE_SECONDS)
            return _query_github_batch(token, repository_names, False)
        raise GithubQuotaExhausted(f"HTTP {response.status_code}: {message}")
    if response.status_code != 200:
        logger.warning(
            "GitHub GraphQL batch failed (HTTP %s), %s repositories not refreshed.",
            response.status_code,
            len(repository_names),
        )
        return {}

    data = response.json().get("data") or {}
    stats = {}
    for alias, repository_name in aliases.items():
        node = data.get(alias)
        if not isinstance(node, dict):
            # Blocked (DMCA), deleted or renamed repository: GraphQL returns
            # null for that alias, the other aliases of the batch are fine.
            continue
        stats[repository_name] = {
            "repository_stars_count": node.get("stargazerCount"),
            "repository_forks_count": node.get("forkCount"),
        }
    return stats


def get_github_repositories_data(
    token: str, repository_names: list[str]
) -> dict[str, dict]:
    """Fetch the stats of many repositories with batched GraphQL queries."""
    stats = {}
    for start in range(0, len(repository_names), GITHUB_BATCH_SIZE):
        if start:
            time.sleep(GITHUB_BATCH_DELAY_SECONDS)
        end = start + GITHUB_BATCH_SIZE
        stats.update(_query_github_batch(token, repository_names[start:end]))
    return stats


def get_core_rate_limit(g: Github):
    """Return the REST rate limit, whatever the PyGithub version.

    PyGithub >= 2.6 exposes ``get_rate_limit().resources.core``; older versions
    had the ``core`` limit directly on the overview object.
    """
    rate_limit = g.get_rate_limit()
    resources = getattr(rate_limit, "resources", None)
    return resources.core if resources is not None else rate_limit.core


def _fetch_github_repo(g: Github, repository_name: str):
    global _rate_limit_warned
    try:
        return g.get_repo(repository_name)
    except RateLimitExceededException:
        if not _rate_limit_warned:
            _rate_limit_warned = True
            logger.warning(
                "GitHub rate limit reached: skipping the remaining lookups, "
                "the cached statistics are kept and the next run refreshes them."
            )
        raise


def get_github_repository_data(g: Github, repository_name: str):
    try:
        repo = _fetch_github_repo(g, repository_name)
    except UnknownObjectException:
        logger.warning(f"Repository {repository_name} was not found on Github.")
        return {}
    except RateLimitExceededException:
        # Already logged once by _fetch_github_repo: stay quiet, the cached
        # statistics are kept for the apps that cannot be refreshed.
        return {}
    except GithubException as e:
        # e.g. 451: repository access blocked after a DMCA takedown, 403:
        # repository disabled or blocked from third-party access.
        logger.warning(
            f"Repository {repository_name} is not accessible on Github "
            f"(HTTP {e.status}), skipping it."
        )
        return {}
    return {
        "repository_stars_count": repo.stargazers_count,
        "repository_forks_count": repo.forks_count,
    }


def get_gitlab_repository_data(gl: Gitlab, repository_name: str):
    try:
        repo = gl.projects.get(repository_name)
    except GitlabAuthenticationError:
        logger.warning(f"Invalid GitLab token, skipping {repository_name}.")
        return {}
    except GitlabGetError:
        logger.warning(f"Repository {repository_name} was not found on Gitlab.")
        return {}
    except GitlabError as e:
        logger.warning(
            f"Repository {repository_name} is not accessible on Gitlab ({e}), "
            f"skipping it."
        )
        return {}
    return {
        "repository_stars_count": repo.star_count,
        "repository_forks_count": repo.forks_count,
    }


def get_codeberg_repository_data(repository_name: str):
    try:
        result = requests.get(
            f"https://codeberg.org/api/v1/repos/{repository_name}", timeout=30
        )
    except requests.RequestException as e:
        logger.warning(
            f"Repository {repository_name} could not be fetched on Codeberg ({e}), "
            f"skipping it."
        )
        return {}
    if result.status_code != 200:
        logger.warning(
            f"Repository {repository_name} is not accessible on Codeberg "
            f"(HTTP {result.status_code}), skipping it."
        )
        return {}
    json_result = result.json()
    return {
        "repository_stars_count": json_result.get("stars_count"),
        "repository_forks_count": json_result.get("forks_count"),
    }
