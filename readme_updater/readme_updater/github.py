"""Talking to the GitHub API — the one place that makes network calls.

Every method that reaches the network is named ``fetch_*`` (or ``_fetch_*``);
the ``_build_*``, ``_parse_*`` and ``_is_*`` helpers are pure. All requests go
through :class:`Profile`, which turns the parsed JSON into typed
:class:`Contribution` and :class:`RepoTotals` values at this boundary and keeps
the number of distinct API calls to a minimum.
"""

from __future__ import annotations

import json
import logging
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

import urllib3

from readme_updater.cache import repo_key

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

API = "https://api.github.com"
SEARCH_LIMIT = 50
# Page size for the list endpoints; GitHub caps it at 100. Every page is
# enumerated until exhausted, so the results stay complete at any repo size.
PER_PAGE = 100

REQUEST_TIMEOUT = 30
RETRIES = 3
RETRY_BACKOFF = 2
# Transient statuses worth retrying; a dropped connection is retried too.
RETRY_STATUSES = (429, 500, 502, 503, 504)
# Caps concurrent commit-detail fetches; the pool maxsize below matches so the
# workers reuse connections instead of thrashing them.
MAX_CONCURRENCY = 16
# Stands for the repository in a request path: filled with its name to send
# the request, and with str(repo) to log or raise it.
REPO_SLOT = "{repo}"

_http = urllib3.PoolManager(
    timeout=REQUEST_TIMEOUT,
    maxsize=MAX_CONCURRENCY,
    retries=urllib3.Retry(
        total=RETRIES,
        backoff_factor=RETRY_BACKOFF,
        status_forcelist=RETRY_STATUSES,
    ),
)

# A contribution's state, named to match the octicon GitHub draws for it.
Status = Literal[
    "commit",
    "pr_open",
    "pr_draft",
    "pr_merged",
    "pr_closed",
    "issue_open",
    "issue_closed",
    "issue_not_planned",
]


def gh_auth_token() -> str | None:
    """Returns the token the ``gh`` CLI is authenticated with, or ``None``.

    Runs ``gh auth token``, the very credential the GitHub CLI itself uses, so
    a developer already logged in with ``gh`` needs no separate token. Any
    failure — ``gh`` not installed or not logged in — yields ``None``.

    Returns:
      The token the ``gh`` CLI is logged in with, or ``None`` when it cannot
      supply one.
    """
    try:
        completed = subprocess.run(
            ("gh", "auth", "token"),  # noqa: S607 - gh is a dev tool resolved from PATH
            capture_output=True,
            text=True,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return completed.stdout.strip() or None


class GitHubError(Exception):
    """A GitHub API request came back with an error status."""


@dataclass(frozen=True)
class Repo:
    """A repository and whether GitHub reports it as public.

    The workflow's logs are public, so its string form, used wherever it is
    logged, is the name only for a public repository and its opaque
    :attr:`key` for any other: private, internal or of unknown visibility.
    """

    name: str
    public: bool

    @property
    def key(self) -> str:
        """The opaque cache key of the repository."""
        return repo_key(self.name)

    def __str__(self) -> str:
        """The name if public, else the key."""
        return self.name if self.public else self.key


@dataclass(frozen=True)
class RepoTotals:
    """Counts of the contributions to one repository."""

    commits: int
    pull_requests: int
    issues: int


@dataclass(frozen=True)
class Contribution:
    """A single public contribution: a pull request, an issue or a commit.

    ``status`` names its exact state so the activity log can draw the matching
    octicon. Its repository is public: every search is pinned to public
    activity.
    """

    repo: Repo
    title: str
    url: str
    date: datetime
    status: Status
    owned: bool


def _issue_status(item: dict[str, Any]) -> Status:
    """Names the state of one issues-search item.

    A merged pull request is also reported ``closed``, so merged is checked
    before closed; a reopened issue is reported ``open`` and needs no case of
    its own. Every field is already on the search item, so no extra request.

    Args:
      item:  A single result from the issues search endpoint.

    Returns:
      The matching :data:`Status`.
    """
    if "pull_request" in item:
        if item["pull_request"].get("merged_at"):
            return "pr_merged"
        if item.get("state") == "closed":
            return "pr_closed"
        return "pr_draft" if item.get("draft") else "pr_open"
    if item.get("state") == "closed":
        if item.get("state_reason") == "not_planned":
            return "issue_not_planned"
        return "issue_closed"
    return "issue_open"


@dataclass(frozen=True)
class Profile:
    """A GitHub identity whose public contributions the README reflects."""

    username: str
    owned_usernames: frozenset[str]
    api_url: str = API
    token: str | None = None

    @property
    def profile_repo(self) -> str:
        """The ``username/username`` repository that hosts the profile README."""
        return f"{self.username}/{self.username}"

    def fetch_recent_contributions(self) -> list[Contribution]:
        """Fetches the recent public contributions across issues, PRs and commits.

        Three GitHub searches back this, the fewest the feature allows: issues
        and commits are distinct search endpoints that cannot be combined, so
        one unrestricted search of each surfaces the owned repositories, which
        dominate any search by volume. A second issues search excludes the
        owned accounts so their volume cannot crowd external repositories out
        of the recent window. Pull requests and issues arrive from the issues
        endpoint and are told apart in Python by the ``pull_request`` key.

        These searches are global and span repositories the user does not own,
        so the token must not be owner-scoped — see the ``README_TOKEN`` note
        in ``.github/workflows/update-readme.yml``.

        Returns:
          The public contributions, with private commits removed.
        """
        logger.info(
            "fetching recent contributions for @%(user)s "
            "(up to %(limit)d each across issues, PRs and commits)",
            {"user": self.username, "limit": SEARCH_LIMIT},
        )
        external = " ".join(
            f"-user:{account}" for account in sorted(self.owned_usernames)
        )
        issues = self._fetch_search("issues", "created") + self._fetch_search(
            "issues", "created", external
        )
        commits = self._fetch_search("commits", "committer-date")
        contributions = [
            *(self._parse_issue(item) for item in issues),
            *(
                self._parse_commit(item)
                for item in commits
                if not item["repository"].get("private")
            ),
        ]
        logger.info(
            "fetched %(total)d contributions (%(issues)d issue/PR, %(commits)d commit)",
            {
                "total": len(contributions),
                "issues": len(issues),
                "commits": len(commits),
            },
        )
        return contributions

    def fetch_totals(self, repo: Repo) -> RepoTotals:
        """Fetches the commit, pull request and issue counts for one repository.

        Args:
          repo:  Repository whose totals are counted.

        Returns:
          The user's commit, pull request and issue counts in the repository.
        """
        scope = f"repo:{REPO_SLOT}"
        return RepoTotals(
            commits=self._fetch_count("commits", scope, repo),
            pull_requests=self._fetch_count("issues", f"type:pr {scope}", repo),
            issues=self._fetch_count("issues", f"type:issue {scope}", repo),
        )

    def fetch_owned_repos(self) -> list[Repo]:
        """Fetches every repository held by the owned accounts, forks included.

        Prefers the authenticated ``/user/repos`` listing, which reaches
        private repositories too, and falls back to each account's public
        listing without a user context. Forks are kept: work done on a fork
        still counts towards the statistics.

        Returns:
          The repositories owned by the tracked accounts, with their visibility.
        """
        try:
            listing = list(
                self._fetch_pages("/user/repos?affiliation=owner,organization_member")
            )
        except GitHubError:
            logger.warning("no user context for /user/repos; using public listings")
            listing = [
                repo
                for account in sorted(self.owned_usernames)
                for repo in self._fetch_pages(f"/users/{account}/repos")
            ]
        return [
            Repo(repo["full_name"], public=repo.get("visibility") == "public")
            for repo in listing
            if self._is_owned(repo["full_name"])
        ]

    def fetch_commit_shas(self, repo: Repo) -> set[str]:
        """Fetches just the SHAs of the author's commits in a repository.

        Reuses the listing walk of :meth:`_list_new_commit_refs` and fetches no
        commit detail, so it stays cheap on a large repository. Used to identify
        a fork's shared ancestor history, so those commits are counted once.

        Args:
          repo:  Repository whose commit SHAs are listed.

        Returns:
          The author's commit SHAs, or an empty set when none are accessible.
        """
        refs, _ = self._list_new_commit_refs(repo, None)
        return {ref["sha"] for ref in refs}

    def fetch_commits_since(
        self,
        repo: Repo,
        head: str | None,
        concurrency: int = 1,
        skip_shas: set[str] | None = None,
    ) -> tuple[Iterator[dict[str, Any]], bool]:
        """Streams the author's commits in a repository newer than a known head.

        Uses the list-commits API rather than search, so it reaches private
        repositories and stays cheap on huge ones: only the author's commits
        come back regardless of the repository's size. The listing is walked
        eagerly up to ``head`` (or the whole history on the first run); each
        commit's full detail is then fetched **lazily**, oldest first, as the
        returned iterator is consumed, so the caller can persist progress part
        way through a large repository. ``concurrency`` details are fetched in
        parallel per window while the yielded order stays oldest first.

        Args:
          repo:         Repository whose commits are listed.
          head:         Newest commit already counted, or ``None`` on a first
                        run.
          concurrency:  Number of commit details to fetch in parallel.
          skip_shas:    Commit SHAs to drop from the listing before any detail
                        is fetched — a fork's shared ancestor history, counted
                        under its parent instead — so they cost no extra request.

        Returns:
          A lazy oldest-first iterator of detailed commits newer than ``head``,
          and a flag that is true when ``head`` was reached. A false flag on a
          non-empty history means the head is gone (rewritten history) and the
          caller must rebuild the repository from scratch.
        """
        refs, found = self._list_new_commit_refs(repo, head, skip_shas)
        if refs:
            logger.info(
                "%(repo)s: fetching %(count)d commit details",
                {"repo": repo, "count": len(refs)},
            )
        return self._stream_commit_details(repo, refs, concurrency), found

    def _list_new_commit_refs(
        self, repo: Repo, head: str | None, skip_shas: set[str] | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Lists the author's commit refs newer than ``head``, newest first.

        Args:
          repo:       Repository whose commits are listed.
          head:       Newest commit already counted, or ``None`` on a first run.
          skip_shas:  Commit SHAs to omit from the result, such as a fork's
                      shared ancestor history counted under its parent.

        Returns:
          The commit refs newer than ``head`` (newest first) and a flag that is
          true when ``head`` was reached before the listing ran out.
        """
        skip = skip_shas or set()
        refs: list[dict[str, Any]] = []
        found = False
        path = f"/repos/{REPO_SLOT}/commits?author={self.username}"
        try:
            for item in self._fetch_pages(path, repo):
                if item["sha"] == head:
                    found = True
                    break
                if item["sha"] not in skip:
                    refs.append(item)
        except GitHubError:
            logger.debug("no accessible commits for %(repo)s", {"repo": repo})
        return refs, found

    def _stream_commit_details(
        self, repo: Repo, refs: list[dict[str, Any]], concurrency: int
    ) -> Iterator[dict[str, Any]]:
        """Yields each commit's full detail oldest first, stopping on failure.

        Each window of ``concurrency`` details is fetched in parallel but
        consumed in submission order, so the yielded order stays oldest first.
        Only ``_fetch_json`` runs on the worker threads; ingesting stays
        single-threaded. Fetching oldest first means a fetch that
        fails part way — a rate limit, a transient error — still yields a
        contiguous run of the oldest commits, so the caller advances the stored
        head to the newest one it received and the next run resumes from there;
        a later success within the same window is dropped. The failure is
        logged at ERROR, not swallowed, because a repository that trips it every
        run never advances and that is worth surfacing loudly.

        Args:
          repo:         Repository the refs belong to.
          refs:         Commit refs to fetch in full, newest first as listed.
          concurrency:  Number of details to fetch in parallel per window.

        Yields:
          Each commit's detailed payload, oldest first, up to the first failure.
        """
        total = len(refs)
        oldest_first = list(reversed(refs))
        done = 0
        with ThreadPoolExecutor(
            max_workers=concurrency, thread_name_prefix="commit"
        ) as pool:
            for start in range(0, total, concurrency):
                window = oldest_first[start : start + concurrency]
                # submit() starts every fetch now; result() only waits, so
                # consuming in order fixes the output without serializing.
                futures = [
                    pool.submit(
                        self._fetch_json,
                        f"/repos/{REPO_SLOT}/commits/{ref['sha']}",
                        repo,
                    )
                    for ref in window
                ]
                for ref, future in zip(window, futures, strict=True):
                    try:
                        detail = future.result()
                    except GitHubError:
                        logger.error(  # noqa: TRY400 - a stalled backfill is its own ERROR
                            "stopped fetching %(repo)s at %(sha)s after %(done)d "
                            "of %(total)d commits; resuming next run",
                            {
                                "repo": repo,
                                "sha": ref["sha"],
                                "done": done,
                                "total": total,
                            },
                        )
                        return
                    done += 1
                    yield detail

    def _fetch_pages(
        self, path: str, repo: Repo | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yields every item across all pages of a paginated list endpoint.

        Enumerates pages of ``PER_PAGE`` items until one comes back short, so
        the listing is complete however large it is. Items are yielded lazily,
        so a caller that stops early spares the remaining requests.

        Args:
          path:  List endpoint path, as for :meth:`_fetch_json`.
          repo:  Repository the path's ``REPO_SLOT`` stands for, if any.

        Yields:
          Each item in turn, page by page, until a short page ends the listing.
        """
        separator = "&" if "?" in path else "?"
        page = 1
        while True:
            suffix = f"{separator}per_page={PER_PAGE}&page={page}"
            batch = self._fetch_json(path + suffix, repo)
            yield from batch
            if len(batch) < PER_PAGE:
                return
            page += 1

    def _build_query(self, qualifiers: str = "") -> str:
        """Builds a search query pinned to the user's public activity.

        Restricting every search to public activity keeps anything the running
        token may privately see from leaking into the README.

        Args:
          qualifiers:  Extra search qualifiers appended to the query.

        Returns:
          The GitHub search query string.
        """
        return " ".join(
            filter(None, [f"author:{self.username}", "is:public", qualifiers])
        )

    def _fetch_search(
        self, endpoint: str, sort: str, qualifiers: str = ""
    ) -> list[dict[str, Any]]:
        """Fetches one page of results from a GitHub search endpoint.

        Args:
          endpoint:    Search endpoint, ``issues`` or ``commits``.
          sort:        Field the results are sorted by, newest first.
          qualifiers:  Extra search qualifiers narrowing the query.

        Returns:
          The result items, at most ``SEARCH_LIMIT`` of them.
        """
        params = urllib.parse.urlencode(
            {
                "q": self._build_query(qualifiers),
                "sort": sort,
                "order": "desc",
                "per_page": SEARCH_LIMIT,
                **self._extra_search_params(endpoint),
            }
        )
        return list(self._fetch_json(f"/search/{endpoint}?{params}")["items"])

    def _fetch_count(self, endpoint: str, qualifiers: str, repo: Repo) -> int:
        """Fetches the total number of search results matching a query.

        Args:
          endpoint:    Search endpoint, ``issues`` or ``commits``.
          qualifiers:  Extra search qualifiers narrowing the query.
          repo:        Repository the qualifiers' ``REPO_SLOT`` stands for.

        Returns:
          The total match count the endpoint reports.
        """
        params = urllib.parse.urlencode(
            {
                "q": self._build_query(qualifiers),
                "per_page": 1,
                **self._extra_search_params(endpoint),
            },
            safe="{}",  # keeps REPO_SLOT intact for _fetch_json to fill
        )
        return int(
            self._fetch_json(f"/search/{endpoint}?{params}", repo)["total_count"]
        )

    @staticmethod
    def _extra_search_params(endpoint: str) -> dict[str, str]:
        """Extra query parameters for a search endpoint.

        Advanced search has been the issues endpoint's only syntax since
        2025-09-04, so ``advanced_search=true`` is now the server-side default;
        it is set explicitly to pin the *and* semantics the external query
        relies on. A space between ``user:`` qualifiers means *and* there, not
        the legacy *or*, so ``author:… -user:… -user:…`` excludes the owned
        accounts instead of excluding nothing. The commits endpoint takes no
        such parameter. The flag is unrelated to the ``422`` a fine-grained PAT
        returns for a cross-owner search.

        Args:
          endpoint:  Search endpoint, ``issues`` or ``commits``.

        Returns:
          The endpoint's extra query parameters, empty when it has none.
        """
        return {"advanced_search": "true"} if endpoint == "issues" else {}

    def _parse_issue(self, item: dict[str, Any]) -> Contribution:
        """Parses one issues-search item into a contribution.

        Args:
          item:  A single result from the issues search endpoint.

        Returns:
          The contribution, a pull request when the item carries a
          ``pull_request`` key and an issue otherwise.
        """
        name = item["repository_url"].removeprefix(f"{self.api_url}/repos/")
        return Contribution(
            repo=Repo(name, public=True),
            title=item["title"],
            url=item["html_url"],
            date=datetime.fromisoformat(item["created_at"]),
            status=_issue_status(item),
            owned=self._is_owned(name),
        )

    def _parse_commit(self, item: dict[str, Any]) -> Contribution:
        """Parses one commits-search item into a contribution.

        The committer date is used, not the author date: it is what the GitHub
        UI shows, and reviewed commits land well after they are authored.

        Args:
          item:  A single result from the commits search endpoint.

        Returns:
          The commit as a contribution.
        """
        name = item["repository"]["full_name"]
        return Contribution(
            repo=Repo(name, public=True),
            title=item["commit"]["message"].splitlines()[0],
            url=item["html_url"],
            date=datetime.fromisoformat(item["commit"]["committer"]["date"]),
            status="commit",
            owned=self._is_owned(name),
        )

    def _is_owned(self, repo: str) -> bool:
        return repo.partition("/")[0].lower() in self.owned_usernames

    def _fetch_json(self, path: str, repo: Repo | None = None) -> Any:
        """Fetches and parses the JSON body of a GitHub API endpoint.

        Sends the GitHub JSON accept header and, when the profile carries a
        token, a bearer token.

        Args:
          path:  Endpoint path and query under ``api_url`` to GET.
          repo:  Repository the path's ``REPO_SLOT`` stands for, if any.

        Returns:
          The parsed JSON response body.

        Raises:
          GitHubError:      If the API responds with a client or server error.
          ConnectionError:  If GitHub stays unreachable through the retries.
        """
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{self.username}-readme-updater",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        url = shown = f"{self.api_url}{path}"
        if repo is not None:
            shown = url.replace(REPO_SLOT, str(repo))
            url = url.replace(REPO_SLOT, repo.name)
        logger.debug("GET %(url)s", {"url": shown})
        try:
            response = _http.request("GET", url, headers=headers)
        except urllib3.exceptions.HTTPError as error:
            # urllib3's message would carry the real URL into the traceback, so
            # name only the cause's type, such as a timeout or a 5xx streak.
            cause = getattr(error, "reason", None) or error
            message = f"GitHub unreachable for {shown} ({type(cause).__name__})"
            raise ConnectionError(message) from None
        if response.status >= 400:  # noqa: PLR2004 - HTTP client-error threshold
            logger.warning(
                "GitHub returned %(status)s for %(url)s",
                {"status": response.status, "url": shown},
            )
            raise GitHubError(f"GitHub returned {response.status} for {shown}")
        return json.loads(response.data)
