"""Regression tests for the per-repository lookups.

Fetching metadata for a repository that cannot be read (deleted, renamed,
blocked after a DMCA takedown, network error...) used to raise an unhandled
exception and abort the whole export, leaving the published data stale. Every
failing repository must now be skipped instead.
"""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests
from github.GithubException import (
    GithubException,
    RateLimitExceededException,
    UnknownObjectException,
)
from gitlab.exceptions import GitlabGetError

import utils
from utils import (
    get_codeberg_repository_data,
    get_github_repository_data,
    get_gitlab_repository_data,
)


def github_exception(status: int, message: str) -> GithubException:
    return GithubException(status, {"message": message}, None)


# --- Github -----------------------------------------------------------------


def test_github_repository_stats():
    g = MagicMock()
    g.get_repo.return_value = MagicMock(stargazers_count=1234, forks_count=42)

    assert get_github_repository_data(g, "dbeley/fdroid-insights") == {
        "repository_stars_count": 1234,
        "repository_forks_count": 42,
    }


def test_github_blocked_repository_is_skipped(caplog):
    """451: repository blocked, e.g. after a DMCA takedown."""
    g = MagicMock()
    g.get_repo.side_effect = github_exception(451, "Repository access blocked")

    with caplog.at_level(logging.WARNING):
        assert get_github_repository_data(g, "Arturo254/OpenTune") == {}
    assert "Arturo254/OpenTune" in caplog.text


def test_github_forbidden_repository_is_skipped():
    """403: repository disabled or blocked from third-party access."""
    g = MagicMock()
    g.get_repo.side_effect = github_exception(403, "Repository access blocked")

    assert get_github_repository_data(g, "someone/private-repo") == {}


def test_github_missing_repository_is_skipped():
    g = MagicMock()
    g.get_repo.side_effect = UnknownObjectException(404, {"message": "Not Found"}, None)

    assert get_github_repository_data(g, "dbeley/does-not-exist") == {}


def test_github_rate_limit_is_skipped_without_sleeping(monkeypatch, caplog):
    """Sleeping until the reset stalled the whole export for hours."""
    monkeypatch.setattr(utils, "_rate_limit_warned", False)
    g = MagicMock()
    g.get_repo.side_effect = RateLimitExceededException(
        403, {"message": "API rate limit exceeded"}, None
    )

    with caplog.at_level(logging.WARNING):
        assert get_github_repository_data(g, "dbeley/fdroid-insights") == {}

    assert "rate limit reached" in caplog.text


def test_github_rate_limit_warns_only_once(monkeypatch, caplog):
    monkeypatch.setattr(utils, "_rate_limit_warned", False)
    g = MagicMock()
    g.get_repo.side_effect = RateLimitExceededException(
        403, {"message": "API rate limit exceeded"}, None
    )

    with caplog.at_level(logging.WARNING):
        for repo_name in ("a/b", "c/d", "e/f"):
            assert get_github_repository_data(g, repo_name) == {}

    assert caplog.text.count("rate limit reached") == 1


# --- Gitlab -----------------------------------------------------------------


def test_gitlab_repository_stats():
    gl = MagicMock()
    gl.projects.get.return_value = MagicMock(star_count=10, forks_count=3)

    assert get_gitlab_repository_data(gl, "group/project") == {
        "repository_stars_count": 10,
        "repository_forks_count": 3,
    }


def test_gitlab_missing_repository_is_skipped():
    gl = MagicMock()
    gl.projects.get.side_effect = GitlabGetError("404 Not Found", response_code=404)

    assert get_gitlab_repository_data(gl, "group/deleted-project") == {}


@pytest.mark.parametrize("status", [403, 451, 500])
def test_gitlab_error_is_skipped(status):
    gl = MagicMock()
    gl.projects.get.side_effect = GitlabGetError("error", response_code=status)

    assert get_gitlab_repository_data(gl, "group/project") == {}


# --- Codeberg ---------------------------------------------------------------


def test_codeberg_repository_stats():
    response = MagicMock(status_code=200)
    response.json.return_value = {"stars_count": 5, "forks_count": 1}

    with patch("utils.requests.get", return_value=response) as get:
        assert get_codeberg_repository_data("someone/project") == {
            "repository_stars_count": 5,
            "repository_forks_count": 1,
        }
    assert get.call_args.kwargs.get("timeout"), "a request timeout must be set"


@pytest.mark.parametrize("status", [404, 429, 500])
def test_codeberg_http_error_is_skipped(status):
    response = MagicMock(status_code=status)

    with patch("utils.requests.get", return_value=response):
        assert get_codeberg_repository_data("someone/project") == {}


def test_codeberg_network_error_is_skipped():
    with patch("utils.requests.get", side_effect=requests.exceptions.ConnectionError):
        assert get_codeberg_repository_data("someone/project") == {}


# --- GitHub GraphQL batches -------------------------------------------------


def graphql_response(payload, status_code=200):
    response = MagicMock(status_code=status_code, text=json.dumps(payload))
    response.json.return_value = payload
    return response


def test_graphql_query_maps_each_repository_to_an_alias():
    query, aliases = utils._graphql_query(["owner/repo", 'weird/na"me'])

    assert aliases == {"r0": "owner/repo", "r1": 'weird/na"me'}
    assert 'r0: repository(owner: "owner", name: "repo")' in query
    assert "stargazerCount" in query and "forkCount" in query


def test_graphql_batch_reads_every_alias_and_skips_missing_ones():
    payload = {"data": {"r0": {"stargazerCount": 10, "forkCount": 2}, "r1": None}}

    with patch("utils.requests.post", return_value=graphql_response(payload)):
        stats = utils._query_github_batch("token", ["a/b", "blocked/repo"])

    assert stats == {"a/b": {"repository_stars_count": 10, "repository_forks_count": 2}}


def test_graphql_batch_raises_when_the_quota_is_exhausted():
    with patch("utils.requests.post", return_value=graphql_response({}, 403)):
        with pytest.raises(utils.GithubQuotaExhausted):
            utils._query_github_batch("token", ["a/b"])


def test_graphql_batch_survives_a_server_error(caplog):
    with patch("utils.requests.post", return_value=graphql_response({}, 502)):
        with caplog.at_level(logging.WARNING):
            assert utils._query_github_batch("token", ["a/b"]) == {}

    assert "GraphQL batch failed" in caplog.text


def test_repositories_are_fetched_in_batches_of_100(monkeypatch):
    batches = []

    def fake_batch(token, names):
        batches.append(list(names))
        return {
            name: {"repository_stars_count": 1, "repository_forks_count": 0}
            for name in names
        }

    monkeypatch.setattr(utils, "_query_github_batch", fake_batch)
    monkeypatch.setattr(utils.time, "sleep", lambda seconds: None)
    names = [f"owner/repo{index}" for index in range(250)]

    stats = utils.get_github_repositories_data("token", names)

    assert [len(batch) for batch in batches] == [100, 100, 50]
    assert len(stats) == 250


def test_secondary_rate_limit_pauses_then_retries(monkeypatch):
    responses = [
        graphql_response({"message": "You have exceeded a secondary rate limit."}, 403),
        graphql_response({"data": {"r0": {"stargazerCount": 1, "forkCount": 0}}}),
    ]
    sleeps = []
    monkeypatch.setattr(utils.time, "sleep", sleeps.append)
    monkeypatch.setattr(utils.requests, "post", lambda url, **kwargs: responses.pop(0))

    stats = utils._query_github_batch("token", ["a/b"])

    assert stats == {"a/b": {"repository_stars_count": 1, "repository_forks_count": 0}}
    assert sleeps == [utils.GITHUB_SECONDARY_LIMIT_PAUSE_SECONDS]
