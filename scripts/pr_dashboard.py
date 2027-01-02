"""Draw the upstream PR dashboard (SVG) and refresh the tables in README.md."""

import html
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

USERNAME = os.environ.get("USERNAME", "ibnaleem")
# Manual fallback for PRs opened by others that include my commits.
EXTRA_PRS = [("microsoft/FreeHand", 877)]
DISCOVERY_MAX_REQUESTS = 150
DISCOVERY_MAX_SECONDS = 120
DISCOVERY_MAX_SEARCH_GROUPS = 12
DISCOVERY_GLOBAL_PAGES = 1
DISCOVERY_MAX_OTHER_COMMITS = 20
DISCOVERY_MAX_COMMITS_PER_OTHER_REPO = 3
DISCOVERY_MAX_TRACED_PRS = 20
NOW = datetime.now(timezone.utc)
STALE_AFTER_DAYS = 180   # open PRs untouched this long are left out
TIMELINE_DAYS = 21
RATE_DAYS = 90           # window for merge rate and median time to merge
MAX_PROJECTS = 8

WIDTH = 1000
MARGIN = 28
RIGHT_EDGE = WIDTH - MARGIN
TIMELINE_LEFT = 610
FONT = "system-ui, -apple-system, 'Segoe UI', 'Helvetica Neue', Arial, sans-serif"

# Order here is the order of the sections on the dashboard.
SECTIONS = ["Ready for maintainer", "Needs proof", "In review", "Draft", "Merged"]

THEMES = {
    "dark": {
        "background": "#0d1117", "panel": "#151b23", "border": "#30363d",
        "text": "#f0f6fc", "muted": "#9198a1", "grid": "#262c36",
        "Ready for maintainer": "#199e70", "Needs proof": "#c98500",
        "In review": "#3987e5", "Draft": "#6e7681", "Merged": "#9d75f0",
    },
    "light": {
        "background": "#ffffff", "panel": "#f6f8fa", "border": "#d1d9e0",
        "text": "#1f2328", "muted": "#59636e", "grid": "#e4e8ec",
        "Ready for maintainer": "#1baf7a", "Needs proof": "#eda100",
        "In review": "#2a78d6", "Draft": "#8c959f", "Merged": "#8250df",
    },
}


# ---------- data ----------

def search_github(kind, query):
    """Return every item for a GitHub search, following pages."""
    headers = github_headers()
    items = []
    page = 1
    while True:
        parameters = urllib.parse.urlencode({"q": query, "per_page": 100, "page": page})
        url = f"https://api.github.com/search/{kind}?{parameters}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as response:
            result = json.load(response)
        if result["incomplete_results"]:
            raise SystemExit("GitHub returned partial results; keeping the old dashboard")
        items.extend(result["items"])
        if not result["items"] or len(items) >= result["total_count"]:
            return items
        page += 1


def parse_time(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def find_status(item, label_names):
    if item["pull_request"].get("merged_at"):
        return "Merged"
    if item["state"] == "closed":
        return "Closed"
    if NOW - parse_time(item["updated_at"]) > timedelta(days=STALE_AFTER_DAYS):
        return "Stale"
    if item.get("draft"):
        return "Draft"
    for name in label_names:
        if name.startswith("status:") and "ready for maintainer" in name:
            return "Ready for maintainer"
        if name.startswith("status:") and "needs proof" in name:
            return "Needs proof"
    return "In review"


def find_label_value(label_names, prefix):
    for name in label_names:
        if name.startswith(prefix):
            return name.removeprefix(prefix).strip()
    return ""


def github_headers():
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


class DiscoveryStopped(Exception):
    pass


def is_user(login):
    return bool(login) and login.lower() == USERNAME.lower()


def discover_contributed_pull_requests(authored):
    """Find PRs by others that contain my commits.

    Commit search covers default branches, so it finds merged PRs, including
    squash and rebase merges. Tracing my unmerged PRs also finds salvage PRs
    that kept my original commits, even when another maintainer authored the
    squash commit. Open PRs by others are not scanned in bulk; EXTRA_PRS covers
    anything discovery misses.
    """
    discovered = []
    seen = {
        (item["repository_url"].split("/repos/")[1].lower(), item["number"])
        for item in authored
    }
    cache = {}
    checked_commits = set()
    state = {"requests": 0, "search_exhausted": False}
    started = time.monotonic()

    def warn(message):
        print("Dashboard discovery: " + message, file=sys.stderr)

    def request(path, body=None):
        key = (path, json.dumps(body, sort_keys=True)) if body else (path, None)
        if key in cache:
            return cache[key]
        if state["requests"] >= DISCOVERY_MAX_REQUESTS:
            raise DiscoveryStopped("request limit reached")
        if state.get("core_exhausted"):
            raise DiscoveryStopped("GitHub rate limit is nearly exhausted")
        if time.monotonic() - started > DISCOVERY_MAX_SECONDS:
            raise DiscoveryStopped("time limit reached")
        headers = github_headers()
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        state["requests"] += 1
        try:
            with urllib.request.urlopen(
                urllib.request.Request("https://api.github.com/" + path, data=data, headers=headers),
                timeout=20,
            ) as response:
                result = json.load(response)
                remaining = response.headers.get("X-RateLimit-Remaining")
                resource = response.headers.get("X-RateLimit-Resource")
        except urllib.error.HTTPError as error:
            remaining = error.headers.get("X-RateLimit-Remaining") if error.headers else None
            retry = error.headers.get("Retry-After") if error.headers else None
            if error.code == 429 or (error.code == 403 and (remaining == "0" or retry)):
                if path.startswith("search/"):
                    state["search_exhausted"] = True
                    raise
                raise DiscoveryStopped(f"GitHub rate limit reached ({error.code})") from error
            raise
        cache[key] = result
        if remaining is not None and remaining.isdigit():
            if resource == "search_commits" or path.startswith("search/"):
                if int(remaining) <= 2:
                    state["search_exhausted"] = True
            elif resource == "core" and int(remaining) <= 10:
                # Leave room for the manual fallback requests.
                state["core_exhausted"] = True
        return result

    def eligible_repo(repository):
        name = repository["full_name"]
        return (
            not is_user(name.split("/")[0])
            and not repository.get("fork")
            and not repository.get("private")
        )

    def add_pull(repo, pull):
        base = pull["base"]["repo"]
        if not eligible_repo(base) or not pull.get("user") or is_user(pull["user"].get("login")):
            return
        if base["full_name"].lower() != repo.lower():
            return
        if not pull.get("merged_at") and pull.get("state") != "open":
            return
        key = (base["full_name"].lower(), pull["number"])
        if key in seen:
            return
        item = {
            "repository_url": base["url"],
            "number": pull["number"],
            "title": pull["title"],
            "html_url": pull["html_url"],
            "labels": [{"name": label["name"]} for label in pull["labels"]],
            "pull_request": {"merged_at": pull.get("merged_at")},
            "state": pull["state"],
            "created_at": pull["created_at"],
            "closed_at": pull["closed_at"],
            "updated_at": pull["updated_at"],
            "draft": pull.get("draft", False),
        }
        # Check the fields the renderer needs before accepting this PR.
        for field in ("created_at", "updated_at", "closed_at"):
            if item[field] is not None:
                parse_time(item[field])
        item["title"].strip()
        parse_time(item["created_at"])
        parse_time(item["updated_at"])
        if item["pull_request"]["merged_at"]:
            parse_time(item["pull_request"]["merged_at"])
        discovered.append(item)
        seen.add(key)

    def map_commit(repo, commit):
        if not is_user((commit.get("author") or {}).get("login")):
            return
        if len(commit.get("parents") or []) > 1:
            return
        key = (repo.lower(), commit["sha"])
        if key in checked_commits:
            return
        checked_commits.add(key)
        try:
            pulls = request(f"repos/{repo}/commits/{commit['sha']}/pulls?per_page=100")
            for pull in pulls:
                try:
                    add_pull(repo, pull)
                except Exception as error:
                    warn(f"skipping a PR for {repo}@{commit['sha'][:10]}: {error}")
        except DiscoveryStopped:
            raise
        except Exception as error:
            warn(f"could not read PRs for {repo}@{commit['sha'][:10]}: {error}")

    def search_commits(query, max_pages):
        found = []
        for page in range(1, max_pages + 1):
            if state["search_exhausted"]:
                warn("commit search stopped to preserve the search rate limit")
                break
            parameters = urllib.parse.urlencode({
                "q": query, "per_page": 100, "page": page,
                "sort": "committer-date", "order": "desc",
            })
            try:
                result = request("search/commits?" + parameters)
                if result.get("incomplete_results"):
                    warn("GitHub returned partial commit search results")
                batch = result["items"]
                found.extend(batch)
                if len(batch) < 100 or len(found) >= result["total_count"]:
                    break
                if page == max_pages and result["total_count"] > len(found) and query != f"author:{USERNAME} -user:{USERNAME}":
                    warn(f"commit search limited to {max_pages} page(s) for: {query}")
            except DiscoveryStopped:
                raise
            except Exception as error:
                warn(f"commit search failed: {error}")
                break
        return found

    try:
        known = {}
        candidates = [
            item["repository_url"].split("/repos/")[1] for item in authored
        ] + [repo for repo, _ in EXTRA_PRS]
        for repo in candidates:
            if not is_user(repo.split("/")[0]):
                known.setdefault(repo.lower(), repo)

        # Search my existing upstream repositories first. A global search also
        # returns many copies of the same commits in unrelated repositories.
        base_query = f"author:{USERNAME} -user:{USERNAME}"
        groups = []
        group = []
        for repo in known.values():
            proposed = group + [repo]
            query = base_query + " " + " ".join("repo:" + name for name in proposed)
            if group and len(query) > 240:
                groups.append(group)
                group = [repo]
            else:
                group = proposed
        if group:
            groups.append(group)

        known_shas = set()
        for group in groups[:DISCOVERY_MAX_SEARCH_GROUPS]:
            query = base_query + " " + " ".join("repo:" + name for name in group)
            for commit in search_commits(query, 2):
                try:
                    repository = commit["repository"]
                    repo = repository["full_name"]
                    if eligible_repo(repository) and repo.lower() in known:
                        known_shas.add(commit["sha"])
                        map_commit(repo, commit)
                except DiscoveryStopped:
                    raise
                except Exception as error:
                    warn(f"skipping a commit: {error}")
        if len(groups) > DISCOVERY_MAX_SEARCH_GROUPS:
            warn("some upstream repositories were skipped because of the search limit")

        # A salvage PR can preserve a commit from my own unmerged PR while the
        # final squash commit is authored by a maintainer.
        try:
            trace_unmerged_commits(authored, request, map_commit, checked_commits, warn)
        except DiscoveryStopped:
            raise
        except Exception as error:
            warn(f"could not trace unmerged PRs: {error}")

        # Look for contributions to repositories where I have no PR of my own.
        global_commits = search_commits(base_query, DISCOVERY_GLOBAL_PAGES)
        unknown_counts = {}
        unknown_total = 0
        for commit in global_commits:
            try:
                repository = commit["repository"]
                repo = repository["full_name"]
                if not eligible_repo(repository) or repo.lower() in known:
                    continue
                if commit["sha"] in known_shas:
                    continue
                if unknown_total >= DISCOVERY_MAX_OTHER_COMMITS:
                    warn("limited discovery in other repositories")
                    break
                if unknown_counts.get(repo.lower(), 0) >= DISCOVERY_MAX_COMMITS_PER_OTHER_REPO:
                    continue
                unknown_counts[repo.lower()] = unknown_counts.get(repo.lower(), 0) + 1
                unknown_total += 1
                map_commit(repo, commit)
            except DiscoveryStopped:
                raise
            except Exception as error:
                warn(f"skipping a commit: {error}")
    except Exception as error:
        warn(f"discovery stopped; keeping available PRs: {error}")

    return discovered


def trace_unmerged_commits(authored, request, map_commit, checked_commits, warn):
    """Trace commits from my closed, unmerged PRs into PRs opened by others."""
    unmerged = [
        item for item in authored
        if item["state"] == "closed" and not item["pull_request"].get("merged_at")
    ]
    unmerged.sort(key=lambda item: item["updated_at"], reverse=True)
    unmerged = unmerged[:DISCOVERY_MAX_TRACED_PRS]
    if not unmerged:
        return
    if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        warn("skipping original-commit tracing without a token")
        return

    # GraphQL returns the original commits and their associated PRs together.
    for start in range(0, len(unmerged), 5):
        batch = unmerged[start:start + 5]
        parts = []
        for index, item in enumerate(batch):
            repo = item["repository_url"].split("/repos/")[1]
            owner, name = repo.split("/")
            parts.append(
                f"p{index}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{"
                f" pullRequest(number: {int(item['number'])}) {{"
                " commits(first: 50) { nodes { commit {"
                " oid author { user { login } }"
                " associatedPullRequests(first: 10) { nodes {"
                " number state author { login } repository { nameWithOwner }"
                " } } } } }"
                " } }"
            )
        try:
            result = request("graphql", {"query": "{ " + " ".join(parts) + " }"})
            if result.get("errors"):
                warn("GitHub returned partial results while tracing unmerged PRs")
            data = result.get("data") or {}
        except DiscoveryStopped:
            raise
        except Exception as error:
            warn(f"could not trace unmerged PRs: {error}")
            continue

        for index, item in enumerate(batch):
            repo = item["repository_url"].split("/repos/")[1]
            try:
                pull = (data.get(f"p{index}") or {}).get("pullRequest") or {}
                for node in (pull.get("commits") or {}).get("nodes") or []:
                    commit = node["commit"]
                    login = ((commit.get("author") or {}).get("user") or {}).get("login")
                    if not is_user(login):
                        continue
                    sha = commit["oid"]
                    if (repo.lower(), sha) in checked_commits:
                        continue
                    related = False
                    for other in commit["associatedPullRequests"]["nodes"]:
                        other_login = (other.get("author") or {}).get("login")
                        if (
                            other["repository"]["nameWithOwner"].lower() == repo.lower()
                            and other_login and not is_user(other_login)
                            and other["state"] in ("OPEN", "MERGED")
                        ):
                            related = True
                            break
                    if related:
                        map_commit(repo, {"sha": sha, "author": {"login": login}, "parents": []})
            except DiscoveryStopped:
                raise
            except Exception as error:
                warn(f"could not trace {repo}#{item['number']}: {error}")


def fetch_pull_requests():
    pull_requests = []
    items = search_github("issues", f"is:pr is:public author:{USERNAME} -user:{USERNAME}")
    seen = {
        (item["repository_url"].split("/repos/")[1].lower(), item["number"])
        for item in items
    }
    items.extend(discover_contributed_pull_requests(items))
    seen.update(
        (item["repository_url"].split("/repos/")[1].lower(), item["number"])
        for item in items
    )
    headers = github_headers()
    for repo, number in EXTRA_PRS:
        if (repo.lower(), number) in seen:
            continue
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/issues/{number}", headers=headers
        )
        with urllib.request.urlopen(request) as response:
            items.append(json.load(response))
        seen.add((repo.lower(), number))

    for item in items:
        label_names = [label["name"] for label in item["labels"]]
        finished = item["pull_request"].get("merged_at") or item["closed_at"]
        pull_requests.append({
            "repo": item["repository_url"].split("/repos/")[1],
            "number": item["number"],
            "title": item["title"].strip(),
            "url": item["html_url"],
            "status": find_status(item, label_names),
            "opened": parse_time(item["created_at"]),
            "finished": parse_time(finished) if finished else None,
            "size": find_label_value(label_names, "size:"),
            "rating": find_label_value(label_names, "rating:"),
        })
    pull_requests.sort(key=get_sort_date, reverse=True)
    return pull_requests


def get_sort_date(pull_request):
    return pull_request["finished"] or pull_request["opened"]


def fetch_stars(repos):
    query = " ".join(f"repo:{repo}" for repo in sorted(repos))
    stars = {}
    for item in search_github("repositories", query):
        stars[item["full_name"].lower()] = item["stargazers_count"]
    return stars


def select(pull_requests, status):
    return [pull_request for pull_request in pull_requests if pull_request["status"] == status]


# ---------- formatting ----------

def format_duration(duration):
    hours = duration.total_seconds() / 3600
    if hours < 1:
        return f"{max(round(hours * 60), 1)}m"
    if hours < 48:
        return f"{round(hours)}h"
    return f"{round(hours / 24)}d"


def format_count(number):
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 10_000:
        return f"{round(number / 1000)}k"
    if number >= 1000:
        return f"{number / 1000:.1f}k"
    return str(number)


def shorten(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


# ---------- drawing ----------

def draw_text(x, y, content, color, size=13, extra=""):
    return (f'<text x="{x:.1f}" y="{y:.1f}" fill="{color}" font-size="{size}" {extra}>'
            f"{html.escape(content)}</text>")


def draw_rect(x, y, width, height, color, radius=0, extra=""):
    return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" height="{height:.1f}" '
            f'rx="{radius}" fill="{color}" {extra}/>')


def draw_header(colors):
    return [
        draw_text(MARGIN, 50, f"@{USERNAME} upstream", colors["text"], 28, 'font-weight="700"'),
        draw_text(RIGHT_EDGE, 50, f"Updated {NOW.day} " + NOW.strftime("%b %Y, %H:%M UTC"),
                  colors["muted"], 13, 'text-anchor="end"'),
    ]


def draw_cards(pull_requests, stars, colors, top):
    merged = select(pull_requests, "Merged")
    open_count = 0
    for section in ("Ready for maintainer", "Needs proof", "In review"):
        open_count += len(select(pull_requests, section))

    window_start = NOW - timedelta(days=RATE_DAYS)
    merge_times = []
    decided = 0
    for pull_request in pull_requests:
        if pull_request["finished"] and pull_request["finished"] >= window_start:
            decided += 1
            if pull_request["status"] == "Merged":
                merge_times.append(pull_request["finished"] - pull_request["opened"])
    merge_rate = f"{round(100 * len(merge_times) / decided)}%" if decided else "n/a"
    median_time = format_duration(statistics.median(merge_times)) if merge_times else "n/a"

    merged_repos = {pull_request["repo"].lower() for pull_request in merged}
    total_stars = 0
    for repo in merged_repos:
        total_stars += stars.get(repo, 0)

    cards = [
        (str(len(merged)), "Merged", "all time", colors["Merged"]),
        (str(open_count), "Open", "not yet merged", colors["In review"]),
        (str(len(select(pull_requests, "Draft"))), "Draft", "in progress", colors["Draft"]),
        (merge_rate, "Merge rate", f"{len(merge_times)} of {decided}, last {RATE_DAYS}d", None),
        (median_time, "Median to merge", f"last {RATE_DAYS}d", None),
        (format_count(total_stars), "Combined stars", f"{len(merged_repos)} projects merged into", None),
    ]
    parts = []
    gap = 12
    card_width = (RIGHT_EDGE - MARGIN - gap * (len(cards) - 1)) / len(cards)
    x = MARGIN
    for value, label, note, accent in cards:
        parts.append(draw_rect(x, top, card_width, 104, colors["panel"], 10,
                               f'stroke="{colors["border"]}"'))
        if accent:
            parts.append(draw_rect(x + 14, top + 16, 24, 4, accent, 2))
        parts.append(draw_text(x + 14, top + 54, value, colors["text"], 30, 'font-weight="700"'))
        parts.append(draw_text(x + 14, top + 75, label, colors["text"], 13, 'font-weight="600"'))
        parts.append(draw_text(x + 14, top + 92, note, colors["muted"], 11))
        x += card_width + gap
    return parts


def timeline_x(moment):
    start = NOW - timedelta(days=TIMELINE_DAYS)
    fraction = max((moment - start) / timedelta(days=TIMELINE_DAYS), 0)
    return TIMELINE_LEFT + fraction * (RIGHT_EDGE - 44 - TIMELINE_LEFT)


def draw_timeline(pull_requests, colors, top):
    """One row per PR, with a bar from the day it opened to the merge (or now)."""
    window_start = NOW - timedelta(days=TIMELINE_DAYS)
    parts = [
        draw_text(MARGIN, top, "Pipeline", colors["text"], 18, 'font-weight="700"'),
        draw_text(MARGIN + 84, top, f"opened to merged, or to now if still open, last {TIMELINE_DAYS} days",
                  colors["muted"], 12),
    ]
    rows = []
    y = top + 34
    for section in SECTIONS:
        entries = []
        for pull_request in select(pull_requests, section):
            if section != "Merged" or pull_request["finished"] >= window_start:
                entries.append(pull_request)
        if not entries:
            continue
        rows.append(draw_rect(MARGIN, y - 10, 10, 10, colors[section], 3))
        rows.append(draw_text(MARGIN + 18, y, section, colors["text"], 13, 'font-weight="700"'))
        rows.append(draw_text(TIMELINE_LEFT - 20, y, str(len(entries)), colors["muted"], 13,
                              'text-anchor="end"'))
        y += 24
        for entry in entries:
            name = f'{shorten(entry["repo"].split("/")[1], 15)} #{entry["number"]}'
            rows.append(draw_text(MARGIN + 18, y, name, colors["muted"], 12))
            rows.append(draw_text(MARGIN + 172, y, shorten(entry["title"], 58), colors["text"], 12))
            bar_start = timeline_x(entry["opened"])
            bar_end = timeline_x(entry["finished"] or NOW)
            bar_width = max(bar_end - bar_start, 6)
            pulse = 'class="live"' if section not in ("Merged", "Draft") else ""
            rows.append(draw_rect(bar_start, y - 10, bar_width, 11, colors[section], 4, pulse))
            duration = format_duration((entry["finished"] or NOW) - entry["opened"])
            rows.append(draw_text(bar_start + bar_width + 6, y, duration, colors["muted"], 11))
            y += 23
        y += 12
    bottom = y - 20

    for days_ago in range(0, TIMELINE_DAYS + 1, 7):
        moment = NOW - timedelta(days=days_ago)
        x = timeline_x(moment)
        label = "today" if days_ago == 0 else f"{moment.day} " + moment.strftime("%b")
        parts.append(f'<path d="M{x:.1f} {top + 12}V{bottom}" stroke="{colors["grid"]}"/>')
        parts.append(draw_text(x, top + 4, label, colors["muted"], 11, 'text-anchor="middle"'))
    return parts + rows, bottom


def draw_projects(pull_requests, stars, colors, top):
    """Stacked bar per project, coloured by status."""
    projects = {}
    for pull_request in pull_requests:
        if pull_request["status"] in SECTIONS:
            projects.setdefault(pull_request["repo"], []).append(pull_request)

    def get_rank(repo):
        return len(projects[repo]), stars.get(repo.lower(), 0)

    ranked = sorted(projects, key=get_rank, reverse=True)
    parts = [draw_text(MARGIN, top, "Projects", colors["text"], 18, 'font-weight="700"'),
             draw_text(MARGIN + 86, top, "PRs by status, colours as above", colors["muted"], 12)]
    unit = 210 / len(projects[ranked[0]])
    y = top + 34
    for repo in ranked[:MAX_PROJECTS]:
        parts.append(draw_text(MARGIN, y, shorten(repo.split("/")[1], 23), colors["text"], 12))
        x = MARGIN + 172
        for section in SECTIONS:
            count = len(select(projects[repo], section))
            if count:
                parts.append(draw_rect(x, y - 11, count * unit - 2, 14, colors[section], 3))
                x += count * unit
        parts.append(draw_text(x + 6, y, str(len(projects[repo])), colors["text"], 12, 'font-weight="600"'))
        parts.append(draw_text(550, y, "★ " + format_count(stars.get(repo.lower(), 0)),
                               colors["muted"], 12, 'text-anchor="end"'))
        y += 26
    if len(ranked) > MAX_PROJECTS:
        parts.append(draw_text(MARGIN, y, f"and {len(ranked) - MAX_PROJECTS} more", colors["muted"], 12))
        y += 26
    return parts, y


def draw_ratings(pull_requests, colors, top):
    """How OpenClaw's review bot rated each PR."""
    counts = {}
    for pull_request in pull_requests:
        if pull_request["rating"] and pull_request["status"] in SECTIONS:
            rating = pull_request["rating"]
            counts[rating] = counts.get(rating, 0) + 1
    left = TIMELINE_LEFT
    parts = [draw_text(left, top, "OpenClaw ratings", colors["text"], 18, 'font-weight="700"')]
    y = top + 34
    for rating in sorted(counts, key=counts.get, reverse=True):
        count = counts[rating]
        width = 160 * count / max(counts.values())
        parts.append(draw_text(left, y, rating, colors["text"], 12))
        parts.append(draw_rect(left + 150, y - 11, width, 14, colors["In review"], 3))
        parts.append(draw_text(left + 156 + width, y, str(count), colors["text"], 12, 'font-weight="600"'))
        y += 26
    return parts, y


def draw_dashboard(pull_requests, stars, colors):
    body = draw_header(colors) + draw_cards(pull_requests, stars, colors, 76)
    timeline, bottom = draw_timeline(pull_requests, colors, 222)
    projects, projects_bottom = draw_projects(pull_requests, stars, colors, bottom + 50)
    ratings, ratings_bottom = draw_ratings(pull_requests, colors, bottom + 50)
    body += timeline + projects + ratings
    height = max(projects_bottom, ratings_bottom) + 4
    style = ("@keyframes live{50%{opacity:.55}}.live{animation:live 2.4s ease-in-out infinite}"
             "@media (prefers-reduced-motion:reduce){.live{animation:none}}")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" '
            f'width="{WIDTH}" height="{height}" font-family="{FONT}">\n<style>{style}</style>\n'
            + draw_rect(0.5, 0.5, WIDTH - 1, height - 1, colors["background"], 14,
                        f'stroke="{colors["border"]}"')
            + "\n" + "\n".join(body) + "\n</svg>\n")


# ---------- README ----------

def build_readme_block(pull_requests):
    lines = [
        "<picture>",
        '  <source media="(prefers-color-scheme: dark)" srcset="dashboard-dark.svg">',
        '  <img alt="Pull request dashboard; every PR is also listed in the tables below" '
        'src="dashboard-light.svg" width="100%">',
        "</picture>",
        "",
        "<details>",
        "<summary>every pull request, with links</summary>",
    ]
    for section in SECTIONS:
        entries = select(pull_requests, section)
        if not entries:
            continue
        time_heading = "Time to merge" if section == "Merged" else "Open for"
        lines += ["", f"**{section} ({len(entries)})**", "",
                  f"| PR | Change | Size | Rating | Opened | {time_heading} |",
                  "|---|---|---|---|---|---|"]
        for entry in entries:
            title = re.sub(r"([\\\[\]<>*_|])", r"\\\1", entry["title"])
            duration = format_duration((entry["finished"] or NOW) - entry["opened"])
            lines.append(f'| [{entry["repo"]}#{entry["number"]}]({entry["url"]}) | {title} '
                         f'| {entry["size"]} | {entry["rating"]} '
                         f'| {entry["opened"].strftime("%Y-%m-%d")} | {duration} |')
    lines += ["", "</details>"]
    return "\n".join(lines)


def update_readme(block):
    start_marker, end_marker = "<!--DASHBOARD_START-->", "<!--DASHBOARD_END-->"
    with open("README.md", encoding="utf-8") as readme:
        content = readme.read()
    before, rest = content.split(start_marker)
    after = rest.split(end_marker)[1]
    with open("README.md", "w", encoding="utf-8") as readme:
        readme.write(f"{before}{start_marker}\n{block}\n{end_marker}{after}")


def main():
    pull_requests = fetch_pull_requests()
    stars = fetch_stars({pull_request["repo"] for pull_request in pull_requests
                         if pull_request["status"] in SECTIONS})
    for theme_name, colors in THEMES.items():
        with open(f"dashboard-{theme_name}.svg", "w", encoding="utf-8") as image:
            image.write(draw_dashboard(pull_requests, stars, colors))
    update_readme(build_readme_block(pull_requests))


if __name__ == "__main__":
    main()
