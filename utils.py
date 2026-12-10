import logging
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
