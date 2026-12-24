#!/usr/bin/env python3
"""Generate self-hosted, hero-matched GitHub telemetry SVGs.

Zero third-party dependencies (Python 3 stdlib only).
Produces:
  - stats.svg   (590x286): GitHub Stats + Days on GitHub Ring
  - langs.svg   (590x286): Top Languages bar + 2x4 grid
  - streak.svg  (1200x240): Total Contributions, Streak Gauge, Longest Streak, Activity Sparkline
  - joke.svg    (1200xvar): Telemetry-matched programming joke card

Primary mode uses GitHub GraphQL API via METRICS_TOKEN (optional PAT for private
contributions) or GITHUB_TOKEN (provided automatically in GitHub Actions).
Use --public-preview locally when no token is configured to render a preview from
public REST endpoints + streak JSON.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import sys
import textwrap
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

GRAPHQL_URL = "https://api.github.com/graphql"
REST_BASE = "https://api.github.com"

# Official GitHub Linguist colors (with cohesive fallbacks for unlisted langs).
LANG_COLORS: dict[str, str] = {
    "Python": "#3572A5",
    "TypeScript": "#3178C6",
    "JavaScript": "#F1E05A",
    "Kotlin": "#A97BFF",
    "Java": "#B07219",
    "C++": "#F34B7D",
    "C": "#6B7280",
    "C#": "#178600",
    "HTML": "#E34C26",
    "CSS": "#663399",
    "SCSS": "#C6538C",
    "Shell": "#89E051",
    "Batchfile": "#C1F12E",
    "Go": "#00ADD8",
    "Rust": "#DEA584",
    "SQL": "#E38C00",
    "Jupyter Notebook": "#DA5B0B",
    "Dockerfile": "#384D54",
    "CUDA": "#3A4E3A",
    "Lua": "#000080",
    "Swift": "#F05138",
    "Dart": "#00B4AB",
    "Ruby": "#701516",
    "PHP": "#4F5D95",
}

FALLBACK_COLORS = [
    "#a78bfa",
    "#60a5fa",
    "#22d3ee",
    "#34d399",
    "#818cf8",
    "#38bdf8",
    "#c084fc",
    "#67e8f9",
]


OTHER_LANG_COLOR = "#64748b"


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def fmt_num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:,}"


def fmt_date(iso_date: str, include_year: bool = True) -> str:
    d = dt.date.fromisoformat(iso_date)
    return d.strftime("%b %-d, %Y" if os.name != "nt" else "%b %#d, %Y") if include_year else d.strftime("%b %-d" if os.name != "nt" else "%b %#d")


def fmt_range(start_iso: str | None, end_iso: str | None) -> str:
    if not start_iso or not end_iso:
        return "No active streak"
    if start_iso == end_iso:
        return fmt_date(start_iso, include_year=True)
    s = dt.date.fromisoformat(start_iso)
    e = dt.date.fromisoformat(end_iso)
    if s.year == e.year:
        return f"{fmt_date(start_iso, include_year=False)} – {fmt_date(end_iso, include_year=True)}"
    return f"{fmt_date(start_iso, include_year=True)} – {fmt_date(end_iso, include_year=True)}"


def http_json(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, payload: dict[str, Any] | None = None, timeout: int = 25) -> Any:
    hdrs = {"User-Agent": "aditya-github-metrics-generator/1.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def graphql(query: str, variables: dict[str, Any], token: str) -> dict[str, Any]:
    res = http_json(
        GRAPHQL_URL,
        method="POST",
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"},
        payload={"query": query, "variables": variables},
    )
    if "errors" in res and res["errors"]:
        raise RuntimeError(f"GitHub GraphQL error: {json.dumps(res['errors'])}")
    return res["data"]


def compute_account_age(created_at_iso: str, today: dt.date) -> tuple[int, float]:
    """Return (days_on_github, progress_through_current_year_0_to_1)."""
    created_date = dt.date.fromisoformat(created_at_iso[:10])
    days = max(0, (today - created_date).days)
    if days == 0:
        return 0, 0.06
    day_of_year = days % 365
    progress = 1.0 if day_of_year == 0 else max(0.06, day_of_year / 365.0)
    return days, progress


def group_small_languages(
    languages: list[tuple[str, int, str]],
    *,
    min_pct: float = 1.0,
    max_items: int = 8,
) -> tuple[list[tuple[str, int, str]], int]:
    """Group languages below min_pct (and overflow beyond max_items) into 'Other'."""
    total_bytes = sum(size for _, size, _ in languages if size > 0)
    if total_bytes <= 0:
        return [], 0

    major: list[tuple[str, int, str]] = []
    other_bytes = 0
    for name, size, color in languages:
        if size <= 0:
            continue
        if (size / total_bytes) * 100.0 >= min_pct:
            major.append((name, size, color))
        else:
            other_bytes += size

    # Reserve the final slot for 'Other' if overflow or tiny languages exist.
    if len(major) > max_items - 1 and (other_bytes > 0 or len(major) > max_items):
        for _, size, _ in major[max_items - 1 :]:
            other_bytes += size
        major = major[: max_items - 1]

    grouped = list(major)
    if other_bytes > 0:
        grouped.append(("Other", other_bytes, OTHER_LANG_COLOR))
    return grouped, total_bytes


def compute_streaks(days_map: dict[str, int], today: dt.date) -> dict[str, Any]:
    """Compute total contributions, active days, current streak, and longest streak."""
    today_iso = today.isoformat()
    filtered = [(d, c) for d, c in sorted(days_map.items()) if d <= today_iso]

    total_contributions = sum(c for _, c in filtered)
    active_days = sum(1 for _, c in filtered if c > 0)
    first_contrib = next((d for d, c in filtered if c > 0), None)

    longest_len = 0
    longest_start: str | None = None
    longest_end: str | None = None

    run_len = 0
    run_start: str | None = None
    prev_date: dt.date | None = None

    for d_iso, count in filtered:
        cur_date = dt.date.fromisoformat(d_iso)
        if count > 0:
            if prev_date is not None and (cur_date - prev_date).days == 1 and run_len > 0:
                run_len += 1
            else:
                run_len = 1
                run_start = d_iso
            if run_len >= longest_len:
                longest_len = run_len
                longest_start = run_start
                longest_end = d_iso
        else:
            run_len = 0
            run_start = None
        prev_date = cur_date

    # Current streak: ends today if > 0, else yesterday (grace period) if > 0.
    yesterday_iso = (today - dt.timedelta(days=1)).isoformat()
    end_date: dt.date | None = None
    if days_map.get(today_iso, 0) > 0:
        end_date = today
    elif days_map.get(yesterday_iso, 0) > 0:
        end_date = today - dt.timedelta(days=1)

    curr_len = 0
    curr_start: str | None = None
    curr_end: str | None = None
    if end_date is not None:
        curr_end = end_date.isoformat()
        cursor = end_date
        while days_map.get(cursor.isoformat(), 0) > 0:
            curr_len += 1
            curr_start = cursor.isoformat()
            cursor -= dt.timedelta(days=1)

    # Last 14 weeks (14 weekly buckets) for the compact sparkline.
    weekly_bars: list[int] = []
    for w in range(13, -1, -1):
        week_end = today - dt.timedelta(days=w * 7)
        week_sum = sum(
            days_map.get((week_end - dt.timedelta(days=d)).isoformat(), 0)
            for d in range(6, -1, -1)
        )
        weekly_bars.append(week_sum)

    return {
        "total_contributions": total_contributions,
        "active_days": active_days,
        "first_contribution": first_contrib,
        "current_streak": {"length": curr_len, "start": curr_start, "end": curr_end},
        "longest_streak": {"length": longest_len, "start": longest_start, "end": longest_end},
        "weekly_bars": weekly_bars,
    }


def fetch_graphql_data(user: str, token: str) -> dict[str, Any]:
    overview_query = """
    query($login: String!) {
      user(login: $login) {
        login
        createdAt
        followers { totalCount }
        pullRequests(states: [OPEN, CLOSED, MERGED]) { totalCount }
        issues(states: [OPEN, CLOSED]) { totalCount }
        repositoriesContributedTo(
          first: 1
          contributionTypes: [COMMIT, ISSUE, PULL_REQUEST, REPOSITORY]
        ) { totalCount }
        contributionsCollection {
          contributionYears
          totalPullRequestReviewContributions
        }
      }
    }
    """
    overview = graphql(overview_query, {"login": user}, token)["user"]
    if not overview:
        raise RuntimeError(f"GitHub user not found: {user}")

    # Paginate non-fork owned repositories for exact stars & language byte counts.
    repos_query = """
    query($login: String!, $cursor: String) {
      user(login: $login) {
        repositories(
          first: 100
          after: $cursor
          ownerAffiliations: OWNER
          isFork: false
          privacy: PUBLIC
        ) {
          totalCount
          pageInfo { hasNextPage endCursor }
          nodes {
            name
            stargazerCount
            languages(first: 20, orderBy: { field: SIZE, direction: DESC }) {
              edges {
                size
                node { name color }
              }
            }
          }
        }
      }
    }
    """
    total_stars = 0
    public_repo_count = 0
    lang_bytes: dict[str, int] = {}
    lang_colors: dict[str, str] = {}
    cursor: str | None = None
    repos_with_code = 0

    while True:
        repo_page = graphql(repos_query, {"login": user, "cursor": cursor}, token)["user"]["repositories"]
        public_repo_count = repo_page["totalCount"]
        for node in repo_page["nodes"] or []:
            total_stars += node.get("stargazerCount", 0)
            edges = (node.get("languages") or {}).get("edges") or []
            if edges:
                repos_with_code += 1
            for edge in edges:
                name = edge["node"]["name"]
                size = int(edge["size"])
                color = edge["node"].get("color")
                lang_bytes[name] = lang_bytes.get(name, 0) + size
                if color and name not in lang_colors:
                    lang_colors[name] = color
        if not repo_page["pageInfo"]["hasNextPage"]:
            break
        cursor = repo_page["pageInfo"]["endCursor"]

    # Fetch contribution calendar + commit/review totals for every active year.
    years = sorted(set(overview["contributionsCollection"].get("contributionYears") or []))
    now_utc = dt.datetime.now(dt.timezone.utc)
    today = now_utc.date()
    if today.year not in years:
        years.append(today.year)
        years.sort()

    year_query = """
    query($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) {
        contributionsCollection(from: $from, to: $to) {
          totalCommitContributions
          restrictedContributionsCount
          totalPullRequestReviewContributions
          contributionCalendar {
            totalContributions
            weeks {
              contributionDays {
                date
                contributionCount
              }
            }
          }
        }
      }
    }
    """
    total_commits = 0
    total_reviews = 0
    days_map: dict[str, int] = {}

    for yr in years:
        yr_start = f"{yr}-01-01T00:00:00Z"
        yr_end = f"{yr}-12-31T23:59:59Z"
        col = graphql(year_query, {"login": user, "from": yr_start, "to": yr_end}, token)["user"]["contributionsCollection"]
        total_commits += int(col.get("totalCommitContributions") or 0) + int(col.get("restrictedContributionsCount") or 0)
        total_reviews += int(col.get("totalPullRequestReviewContributions") or 0)
        for week in (col.get("contributionCalendar") or {}).get("weeks") or []:
            for day in week.get("contributionDays") or []:
                d_str = day["date"]
                c_val = int(day["contributionCount"])
                # Keep max if overlapping year boundaries ever occur.
                days_map[d_str] = max(days_map.get(d_str, 0), c_val)

    streak_info = compute_streaks(days_map, today)
    sorted_langs = sorted(lang_bytes.items(), key=lambda kv: kv[1], reverse=True)
    created_at = overview["createdAt"]
    created_year = created_at[:4]
    days_on_github, github_age_progress = compute_account_age(created_at, today)
    prs = int(overview["pullRequests"]["totalCount"])
    issues = int(overview["issues"]["totalCount"])
    contributed_to = int(overview["repositoriesContributedTo"]["totalCount"])
    followers = int(overview["followers"]["totalCount"])

    return {
        "user": overview["login"],
        "created_year": created_year,
        "updated_date": today.isoformat(),
        "public_repos": public_repo_count,
        "repos_with_code": repos_with_code,
        "followers": followers,
        "stars": total_stars,
        "commits": total_commits,
        "prs": prs,
        "issues": issues,
        "contributed_to": contributed_to,
        "days_on_github": days_on_github,
        "github_age_progress": github_age_progress,
        "languages": [
            (name, size, lang_colors.get(name) or LANG_COLORS.get(name) or FALLBACK_COLORS[i % len(FALLBACK_COLORS)])
            for i, (name, size) in enumerate(sorted_langs)
        ],
        "streak": streak_info,
    }


def fetch_public_preview_data(user: str) -> dict[str, Any]:
    """Local preview helper using unauthenticated public endpoints (no PAT required)."""
    profile = http_json(f"{REST_BASE}/users/{user}")
    repos = http_json(f"{REST_BASE}/users/{user}/repos?per_page=100&type=owner")
    today = dt.datetime.now(dt.timezone.utc).date()

    lang_bytes: dict[str, int] = {}
    repos_with_code = 0
    total_stars = 0
    for r in repos:
        if r.get("fork"):
            continue
        total_stars += int(r.get("stargazers_count") or 0)
        langs = http_json(r["languages_url"])
        if langs:
            repos_with_code += 1
        for k, v in langs.items():
            lang_bytes[k] = lang_bytes.get(k, 0) + int(v)

    # Fetch public streak summary for accurate preview totals.
    try:
        streak_raw = http_json(f"https://github-readme-streak-stats.herokuapp.com/?user={user}&type=json", timeout=15)
        total_contribs = int(streak_raw.get("totalContributions") or 0)
        first_c = streak_raw.get("firstContribution")
        cs = streak_raw.get("currentStreak") or {}
        ls = streak_raw.get("longestStreak") or {}
        streak_info = {
            "total_contributions": total_contribs,
            "active_days": max(1, total_contribs // 3),
            "first_contribution": first_c,
            "current_streak": {"length": int(cs.get("length") or 0), "start": cs.get("start"), "end": cs.get("end")},
            "longest_streak": {"length": int(ls.get("length") or 0), "start": ls.get("start"), "end": ls.get("end")},
            "weekly_bars": [2, 5, 1, 0, 8, 12, 4, 6, 15, 9, 11, 7, 14, 18],
        }
    except Exception:
        total_contribs = 0
        streak_info = compute_streaks({}, today)

    sorted_langs = sorted(lang_bytes.items(), key=lambda kv: kv[1], reverse=True)
    followers = int(profile.get("followers") or 0)
    created_at = profile["created_at"]
    days_on_github, github_age_progress = compute_account_age(created_at, today)

    return {
        "user": profile["login"],
        "created_year": created_at[:4],
        "updated_date": today.isoformat(),
        "public_repos": int(profile.get("public_repos") or 0),
        "repos_with_code": repos_with_code,
        "followers": followers,
        "stars": total_stars,
        "commits": total_contribs,
        "prs": 0,
        "issues": 0,
        "contributed_to": repos_with_code,
        "days_on_github": days_on_github,
        "github_age_progress": github_age_progress,
        "languages": [
            (name, size, LANG_COLORS.get(name) or FALLBACK_COLORS[i % len(FALLBACK_COLORS)])
            for i, (name, size) in enumerate(sorted_langs)
        ],
        "streak": streak_info,
    }


def card_shell_defs(prefix: str, width: int, height: int, rx: int = 16) -> str:
    return f"""  <defs>
    <clipPath id="{prefix}-clip">
      <rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="{rx}" />
    </clipPath>
    <linearGradient id="{prefix}-bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#070b14" />
      <stop offset="50%" stop-color="#0b1120" />
      <stop offset="100%" stop-color="#0d1428" />
    </linearGradient>
    <linearGradient id="{prefix}-border" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#7c3aed" stop-opacity="0.7" />
      <stop offset="50%" stop-color="#2563eb" stop-opacity="0.58" />
      <stop offset="100%" stop-color="#06b6d4" stop-opacity="0.75" />
    </linearGradient>
    <linearGradient id="{prefix}-accent" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#a78bfa" />
      <stop offset="50%" stop-color="#60a5fa" />
      <stop offset="100%" stop-color="#22d3ee" />
    </linearGradient>
    <linearGradient id="{prefix}-shimmer" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#7c3aed" stop-opacity="0" />
      <stop offset="38%" stop-color="#a78bfa" stop-opacity="0.85" />
      <stop offset="55%" stop-color="#22d3ee" stop-opacity="1" />
      <stop offset="70%" stop-color="#e0f2fe" stop-opacity="0.95" />
      <stop offset="100%" stop-color="#06b6d4" stop-opacity="0" />
    </linearGradient>
    <linearGradient id="{prefix}-sheen" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.055" />
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0" />
    </linearGradient>
    <filter id="{prefix}-blur" filterUnits="userSpaceOnUse" x="-260" y="-220" width="{width + 520}" height="{height + 440}">
      <feGaussianBlur stdDeviation="44" />
    </filter>
    <filter id="{prefix}-glow" x="-140%" y="-140%" width="380%" height="380%">
      <feGaussianBlur stdDeviation="3.4" result="b" />
      <feMerge>
        <feMergeNode in="b" />
        <feMergeNode in="SourceGraphic" />
      </feMerge>
    </filter>
    <pattern id="{prefix}-grid" width="36" height="36" patternUnits="userSpaceOnUse">
      <path d="M 36 0 L 0 0 0 36" fill="none" stroke="#334155" stroke-width="0.7" stroke-opacity="0.34" />
      <circle cx="0" cy="0" r="1.05" fill="#64748b" fill-opacity="0.4" />
    </pattern>
    <radialGradient id="{prefix}-grid-fade" cx="72%" cy="48%" r="65%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.95" />
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0.1" />
    </radialGradient>
    <mask id="{prefix}-grid-mask">
      <rect width="{width}" height="{height}" fill="url(#{prefix}-grid-fade)" />
    </mask>"""


def render_stats_svg(data: dict[str, Any]) -> str:
    w, h = 590, 286
    p = "st"
    r = 50
    circumference = 2 * math.pi * r
    dash_len = round(circumference * data["github_age_progress"], 2)
    days_label = fmt_num(data["days_on_github"])
    days_font_size = 36 if len(days_label) <= 3 else (30 if len(days_label) <= 5 else 25)
    days_y = 6 if days_font_size >= 30 else 4

    rows = [
        ("Total Stars", fmt_num(data["stars"]), "#a78bfa", "M8 1.4l1.95 3.95 4.35.63-3.15 3.07.74 4.33L8 11.34l-3.89 2.04.74-4.33L1.7 5.98l4.35-.63L8 1.4z"),
        ("Total Commits", fmt_num(data["commits"]), "#22d3ee", "M10.5 8a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0zM1 8h2.5M12.5 8H15"),
        ("Pull Requests", fmt_num(data["prs"]), "#60a5fa", "M4 3.5a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3zM4 6.5v6M4 11a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3zM12 11a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3zM9.5 4.5H11a1 1 0 0 1 1 1V11"),
        ("Issues", fmt_num(data["issues"]), "#818cf8", "M8 1.8a6.2 6.2 0 1 0 0 12.4A6.2 6.2 0 0 0 8 1.8zm0 3.2v3.6m0 2.3v.1"),
        ("Contributed To", fmt_num(data["contributed_to"]), "#34d399", "M2.5 3.5h11a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1zm0 3h11M5.5 9.5h2"),
    ]

    row_markup = []
    start_y = 92
    step_y = 38
    for idx, (label, val, color, path_d) in enumerate(rows):
        y = start_y + idx * step_y
        icon_attrs = f'fill="{color}" fill-opacity="0.2" stroke="{color}" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"'
        row_markup.append(f"""    <g transform="translate(24, {y})">
      <svg x="0" y="-13" width="19" height="19" viewBox="0 0 16 16">
        <path d="{path_d}" {icon_attrs} />
      </svg>
      <text x="30" y="2" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="17.5" font-weight="500" fill="#cbd5e1">{esc(label)}</text>
      <text x="326" y="2" font-family="'Fira Code', 'JetBrains Mono', 'Cascadia Code', ui-monospace, monospace" font-size="18.5" font-weight="700" fill="#f8fafc" text-anchor="end">{esc(val)}</text>
    </g>""")
        if idx < len(rows) - 1:
            row_markup.append(f'    <line x1="24" y1="{y + 15}" x2="352" y2="{y + 15}" stroke="#1e293b" stroke-width="1" />')

    defs = card_shell_defs(p, w, h)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="GitHub Stats for {esc(data['user'])}">
{defs}
    <linearGradient id="{p}-ring" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#a78bfa" />
      <stop offset="50%" stop-color="#60a5fa" />
      <stop offset="100%" stop-color="#22d3ee" />
    </linearGradient>
    <linearGradient id="{p}-vdiv" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#334155" stop-opacity="0" />
      <stop offset="50%" stop-color="#475569" stop-opacity="0.65" />
      <stop offset="100%" stop-color="#334155" stop-opacity="0" />
    </linearGradient>
  </defs>

  <g clip-path="url(#{p}-clip)">
    <rect width="{w}" height="{h}" fill="url(#{p}-bg)" />
    <g filter="url(#{p}-blur)" opacity="0.52">
      <ellipse cx="95" cy="24" rx="150" ry="75" fill="#7c3aed">
        <animate attributeName="cx" values="95;140;80;95" dur="14s" repeatCount="indefinite" />
      </ellipse>
      <ellipse cx="500" cy="225" rx="160" ry="95" fill="#06b6d4" opacity="0.72">
        <animate attributeName="cy" values="225;195;240;225" dur="12s" repeatCount="indefinite" />
      </ellipse>
    </g>
    <rect width="{w}" height="{h}" fill="url(#{p}-grid)" mask="url(#{p}-grid-mask)" />
    <rect width="{w}" height="74" fill="url(#{p}-sheen)" />

    <!-- Header -->
    <circle cx="30" cy="34" r="4.4" fill="#22d3ee" filter="url(#{p}-glow)">
      <animate attributeName="opacity" values="1;0.45;1" dur="2.6s" repeatCount="indefinite" />
    </circle>
    <text x="45" y="40" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="19" font-weight="800" letter-spacing="0.9" fill="#f8fafc">GITHUB STATS</text>
    <rect x="410" y="20" width="156" height="28" rx="14" fill="#0f172a" fill-opacity="0.75" stroke="#334155" stroke-width="0.9" />
    <text x="488" y="38.5" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="13" font-weight="600" letter-spacing="0.4" fill="#93c5fd" text-anchor="middle">@{esc(data['user'])}</text>
    <line x1="24" y1="58" x2="{w - 24}" y2="58" stroke="#1e293b" stroke-width="1" />

    <!-- Stat Rows -->
{chr(10).join(row_markup)}

    <!-- Vertical Divider -->
    <line x1="372" y1="74" x2="372" y2="256" stroke="url(#{p}-vdiv)" stroke-width="1.2" />

    <!-- Right Days-on-GitHub Ring -->
    <g transform="translate(481, 140)">
      <circle cx="0" cy="0" r="64" fill="none" stroke="#334155" stroke-width="1" stroke-dasharray="3 6" opacity="0.6">
        <animateTransform attributeName="transform" type="rotate" from="0 0 0" to="360 0 0" dur="38s" repeatCount="indefinite" />
      </circle>
      <circle cx="0" cy="0" r="{r}" fill="#0f172a" fill-opacity="0.55" stroke="#1e293b" stroke-width="8" />
      <circle cx="0" cy="0" r="{r}" fill="none" stroke="url(#{p}-ring)" stroke-width="8" stroke-linecap="round"
        stroke-dasharray="{dash_len} {round(circumference, 2)}" transform="rotate(-90)" filter="url(#{p}-glow)" />
      <text x="0" y="{days_y}" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="{days_font_size}" font-weight="800" fill="#e0f2fe" text-anchor="middle">{esc(days_label)}</text>
      <text x="0" y="25" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="11.5" font-weight="600" letter-spacing="1.6" fill="#93c5fd" text-anchor="middle">DAYS</text>
    </g>

    <text x="481" y="223" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="11.5" font-weight="700" letter-spacing="1.5" fill="#a78bfa" text-anchor="middle">ON GITHUB</text>

    <!-- Bottom Account Meta Pill -->
    <rect x="387" y="236" width="188" height="28" rx="7" fill="#0f172a" fill-opacity="0.72" stroke="#334155" stroke-width="0.9" />
    <text x="481" y="254.5" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="12" font-weight="600" letter-spacing="0.4" fill="#94a3b8" text-anchor="middle">{data['public_repos']} REPOS · SINCE {esc(data['created_year'])}</text>

    <!-- Bottom Animated Shimmer Bar -->
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="#1e293b" />
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="url(#{p}-accent)" opacity="0.5" />
    <rect x="-240" y="{h - 4}" width="240" height="4" fill="url(#{p}-shimmer)">
      <animate attributeName="x" values="-240;{w}" dur="4.6s" repeatCount="indefinite" />
    </rect>
  </g>
  <rect x="1" y="1" width="{w - 2}" height="{h - 2}" rx="16" fill="none" stroke="url(#{p}-border)" stroke-width="1.4" />
</svg>
"""


def render_langs_svg(data: dict[str, Any]) -> str:
    w, h = 590, 286
    p = "lg"
    langs, total_bytes = group_small_languages(data["languages"], min_pct=1.0, max_items=8)
    total_bytes = total_bytes or 1

    bar_x, bar_y, bar_w, bar_h = 24, 76, w - 48, 16
    gap = 2.2
    visible_segs = len(langs)
    usable_w = bar_w - max(0, visible_segs - 1) * gap

    bar_segments = []
    cur_x = float(bar_x)
    for i, (name, size, color) in enumerate(langs):
        pct = size / total_bytes
        seg_w = max(4.0, usable_w * pct) if i < visible_segs - 1 else max(4.0, (bar_x + bar_w) - cur_x)
        if cur_x + seg_w > bar_x + bar_w:
            seg_w = max(2.0, (bar_x + bar_w) - cur_x)
        bar_segments.append(
            f'      <rect x="{cur_x:.2f}" y="{bar_y}" width="{seg_w:.2f}" height="{bar_h}" fill="{esc(color)}" />'
        )
        cur_x += seg_w + gap

    if not langs:
        bar_segments.append(f'      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" fill="#334155" />')

    # 2x4 language grid with subtle micro progress tracks.
    grid_items = []
    col_xs = [24, 306]
    col_w = 260
    start_y = 122
    row_step = 39
    for idx, (name, size, color) in enumerate(langs):
        col = idx % 2
        row = idx // 2
        x = col_xs[col]
        y = start_y + row * row_step
        pct_val = (size / total_bytes) * 100.0
        pct_str = "<0.1%" if 0 < pct_val < 0.05 else f"{pct_val:.1f}%"
        display_name = name if len(name) <= 15 else name[:13] + "…"
        fill_w = max(3.5, (col_w - 2) * (size / total_bytes))
        grid_items.append(f"""    <g transform="translate({x}, {y})">
      <circle cx="5.5" cy="0" r="5" fill="{esc(color)}" />
      <text x="18" y="5.5" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="16.5" font-weight="600" fill="#e2e8f0">{esc(display_name)}</text>
      <text x="{col_w}" y="5" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="15" font-weight="600" fill="#94a3b8" text-anchor="end">{esc(pct_str)}</text>
      <rect x="0" y="13" width="{col_w}" height="4" rx="2" fill="#1e293b" />
      <rect x="0" y="13" width="{fill_w:.2f}" height="4" rx="2" fill="{esc(color)}" opacity="0.88" />
    </g>""")

    defs = card_shell_defs(p, w, h)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="Top Languages for {esc(data['user'])}">
{defs}
    <clipPath id="{p}-bar-clip">
      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="8" />
    </clipPath>
    <linearGradient id="{p}-bar-gloss" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.28" />
      <stop offset="45%" stop-color="#ffffff" stop-opacity="0.04" />
      <stop offset="100%" stop-color="#000000" stop-opacity="0.18" />
    </linearGradient>
  </defs>

  <g clip-path="url(#{p}-clip)">
    <rect width="{w}" height="{h}" fill="url(#{p}-bg)" />
    <g filter="url(#{p}-blur)" opacity="0.52">
      <ellipse cx="485" cy="30" rx="150" ry="70" fill="#7c3aed">
        <animate attributeName="cx" values="485;435;505;485" dur="15s" repeatCount="indefinite" />
      </ellipse>
      <ellipse cx="110" cy="235" rx="155" ry="85" fill="#2563eb" opacity="0.68">
        <animate attributeName="cx" values="110;155;95;110" dur="13s" repeatCount="indefinite" />
      </ellipse>
    </g>
    <rect width="{w}" height="{h}" fill="url(#{p}-grid)" mask="url(#{p}-grid-mask)" />
    <rect width="{w}" height="74" fill="url(#{p}-sheen)" />

    <!-- Header -->
    <circle cx="30" cy="34" r="4.4" fill="#a78bfa" filter="url(#{p}-glow)">
      <animate attributeName="opacity" values="1;0.45;1" dur="2.9s" repeatCount="indefinite" />
    </circle>
    <text x="45" y="40" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="19" font-weight="800" letter-spacing="0.9" fill="#f8fafc">TOP LANGUAGES</text>
    <rect x="424" y="20" width="142" height="28" rx="14" fill="#0f172a" fill-opacity="0.75" stroke="#334155" stroke-width="0.9" />
    <text x="495" y="38.5" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="12.5" font-weight="600" letter-spacing="0.4" fill="#c4b5fd" text-anchor="middle">{data['repos_with_code']} CODE REPOS</text>
    <line x1="24" y1="58" x2="{w - 24}" y2="58" stroke="#1e293b" stroke-width="1" />

    <!-- Segmented Language Bar -->
    <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="8" fill="#0f172a" />
    <g clip-path="url(#{p}-bar-clip)">
{chr(10).join(bar_segments)}
      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" fill="url(#{p}-bar-gloss)" />
    </g>

    <!-- Language Breakdown Grid -->
{chr(10).join(grid_items)}

    <!-- Bottom Animated Shimmer Bar -->
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="#1e293b" />
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="url(#{p}-accent)" opacity="0.5" />
    <rect x="{w}" y="{h - 4}" width="240" height="4" fill="url(#{p}-shimmer)">
      <animate attributeName="x" values="{w};-240" dur="5.0s" repeatCount="indefinite" />
    </rect>
  </g>
  <rect x="1" y="1" width="{w - 2}" height="{h - 2}" rx="16" fill="none" stroke="url(#{p}-border)" stroke-width="1.4" />
</svg>
"""


def render_streak_svg(data: dict[str, Any]) -> str:
    w, h = 1200, 240
    p = "sk"
    st = data["streak"]
    total = int(st["total_contributions"])
    first_c = st["first_contribution"]
    total_range = f"{fmt_date(first_c)} – Present" if first_c else f"Since {data['created_year']}"
    cs = st["current_streak"]
    ls = st["longest_streak"]
    curr_len = int(cs["length"])
    long_len = int(ls["length"])
    curr_range = fmt_range(cs["start"], cs["end"]) if curr_len > 0 else "Start a streak today"
    long_range = fmt_range(ls["start"], ls["end"]) if long_len > 0 else "No streaks yet"

    # Build 14-week micro activity sparkline under Total Contributions.
    bars = st["weekly_bars"]
    max_bar = max(bars) if any(bars) else 1
    bar_markup = []
    bw, bgap, bmax_h = 12, 4, 28
    total_bw = len(bars) * bw + (len(bars) - 1) * bgap
    bx0, by_base = 210 - total_bw / 2, 194
    for i, val in enumerate(bars):
        bh = 3.5 if val == 0 else max(4.5, (val / max_bar) * bmax_h)
        ratio = val / max_bar if max_bar else 0
        if val == 0:
            col = "#1e293b"
        elif ratio < 0.35:
            col = "#3730a3"
        elif ratio < 0.7:
            col = "#2563eb"
        else:
            col = "#22d3ee"
        x = bx0 + i * (bw + bgap)
        y = by_base - bh
        bar_markup.append(f'      <rect x="{x:.1f}" y="{y:.1f}" width="{bw}" height="{bh:.1f}" rx="2.8" fill="{col}" opacity="0.92" />')

    # Progress ring for current streak relative to longest streak (or 100% if active & equal).
    ring_ratio = (curr_len / long_len) if long_len > 0 and curr_len > 0 else (0.08 if curr_len == 0 else 1.0)
    ring_r = 52
    ring_c = 2 * math.pi * ring_r
    ring_dash = round(ring_c * max(0.08, min(1.0, ring_ratio)), 2)

    defs = card_shell_defs(p, w, h)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="Contribution Streak for {esc(data['user'])}">
{defs}
    <linearGradient id="{p}-vdiv" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#334155" stop-opacity="0" />
      <stop offset="50%" stop-color="#475569" stop-opacity="0.7" />
      <stop offset="100%" stop-color="#334155" stop-opacity="0" />
    </linearGradient>
    <linearGradient id="{p}-ring" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#a78bfa" />
      <stop offset="55%" stop-color="#22d3ee" />
      <stop offset="100%" stop-color="#67e8f9" />
    </linearGradient>
  </defs>

  <g clip-path="url(#{p}-clip)">
    <rect width="{w}" height="{h}" fill="url(#{p}-bg)" />
    <g filter="url(#{p}-blur)" opacity="0.5">
      <ellipse cx="220" cy="48" rx="220" ry="95" fill="#7c3aed">
        <animate attributeName="cx" values="220;290;190;220" dur="15s" repeatCount="indefinite" />
      </ellipse>
      <ellipse cx="600" cy="210" rx="240" ry="90" fill="#2563eb" opacity="0.65" />
      <ellipse cx="990" cy="56" rx="220" ry="95" fill="#06b6d4">
        <animate attributeName="cx" values="990;920;1020;990" dur="13s" repeatCount="indefinite" />
      </ellipse>
    </g>
    <rect width="{w}" height="{h}" fill="url(#{p}-grid)" mask="url(#{p}-grid-mask)" />
    <rect width="{w}" height="74" fill="url(#{p}-sheen)" />

    <!-- Subtle Flanking Circuit Traces -->
    <g fill="none" stroke-linecap="round" stroke-linejoin="round" opacity="0.45">
      <path d="M 0 120 H 32 L 46 104 V 52" stroke="#7c3aed" stroke-width="1.2" />
      <path d="M 1200 120 H 1168 L 1154 104 V 184" stroke="#22d3ee" stroke-width="1.2" />
    </g>

    <!-- Synced Timestamp Badge -->
    <rect x="976" y="16" width="198" height="28" rx="14" fill="#0f172a" fill-opacity="0.72" stroke="#334155" stroke-width="0.9" />
    <circle cx="996" cy="30" r="3.8" fill="#34d399" filter="url(#{p}-glow)">
      <animate attributeName="opacity" values="1;0.35;1" dur="2.4s" repeatCount="indefinite" />
    </circle>
    <text x="1084" y="34.5" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="12.5" font-weight="600" letter-spacing="0.5" fill="#94a3b8" text-anchor="middle">SYNC {esc(data['updated_date'])}</text>

    <!-- Column 1: Total Contributions + 14-Week Activity Sparkline -->
    <g>
      <text x="210" y="82" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="52" font-weight="800" fill="#f8fafc" text-anchor="middle">{esc(fmt_num(total))}</text>
      <text x="210" y="114" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="15.5" font-weight="700" letter-spacing="1.2" fill="#93c5fd" text-anchor="middle">TOTAL CONTRIBUTIONS</text>
      <text x="210" y="140" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="15" font-weight="500" fill="#94a3b8" text-anchor="middle">{esc(total_range)}</text>
      <g>
{chr(10).join(bar_markup)}
      </g>
      <text x="210" y="216" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="12" font-weight="600" letter-spacing="1.1" fill="#64748b" text-anchor="middle">14-WEEK PULSE</text>
    </g>

    <!-- Divider 1 -->
    <line x1="400" y1="34" x2="400" y2="208" stroke="url(#{p}-vdiv)" stroke-width="1.2" />

    <!-- Column 2: Current Streak Gauge (Centerpiece) -->
    <g transform="translate(600, 0)">
      <g transform="translate(0, 92)">
        <circle cx="0" cy="0" r="65" fill="none" stroke="#334155" stroke-width="1" stroke-dasharray="4 7" opacity="0.58">
          <animateTransform attributeName="transform" type="rotate" from="0 0 0" to="360 0 0" dur="34s" repeatCount="indefinite" />
        </circle>
        <circle cx="0" cy="0" r="{ring_r}" fill="#0f172a" fill-opacity="0.6" stroke="#1e293b" stroke-width="7.5" />
        <circle cx="0" cy="0" r="{ring_r}" fill="none" stroke="url(#{p}-ring)" stroke-width="7.5" stroke-linecap="round"
          stroke-dasharray="{ring_dash} {round(ring_c, 2)}" transform="rotate(-90)" filter="url(#{p}-glow)" />
        <!-- Clean Flame / Spark Emblem Masked on Top of Ring -->
        <circle cx="0" cy="-52" r="13" fill="#0b1120" stroke="#334155" stroke-width="1" />
        <path d="M 0 -61 C 2.7 -56.8 6.2 -54 6.2 -50.2 A 6.2 6.2 0 0 1 -6.2 -50.2 C -6.2 -53.2 -3.9 -55.4 -2.5 -56.8 C -2.5 -54.7 -1.1 -54.2 -0.7 -55.9 C -0.35 -57.6 0 -59.5 0 -61 Z" fill="#a78bfa" filter="url(#{p}-glow)" />
        <text x="0" y="16" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="48" font-weight="800" fill="#22d3ee" text-anchor="middle">{esc(fmt_num(curr_len))}</text>
      </g>
      <text x="0" y="182" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="16" font-weight="700" letter-spacing="1.4" fill="#a78bfa" text-anchor="middle">CURRENT STREAK</text>
      <text x="0" y="208" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="15.5" font-weight="500" fill="#cbd5e1" text-anchor="middle">{esc(curr_range)}</text>
    </g>

    <!-- Divider 2 -->
    <line x1="800" y1="34" x2="800" y2="208" stroke="url(#{p}-vdiv)" stroke-width="1.2" />

    <!-- Column 3: Longest Streak -->
    <g>
      <text x="990" y="92" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="52" font-weight="800" fill="#f8fafc" text-anchor="middle">{esc(fmt_num(long_len))}</text>
      <text x="990" y="124" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="15.5" font-weight="700" letter-spacing="1.2" fill="#93c5fd" text-anchor="middle">LONGEST STREAK</text>
      <text x="990" y="150" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="15" font-weight="500" fill="#94a3b8" text-anchor="middle">{esc(long_range)}</text>
      <rect x="890" y="172" width="200" height="32" rx="8" fill="#0f172a" fill-opacity="0.72" stroke="#334155" stroke-width="0.9" />
      <text x="990" y="193" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="13.5" font-weight="600" letter-spacing="0.5" fill="#67e8f9" text-anchor="middle">{esc(fmt_num(st['active_days']))} ACTIVE DAYS</text>
    </g>

    <!-- Bottom Animated Shimmer Bar -->
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="#1e293b" />
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="url(#{p}-accent)" opacity="0.52" />
    <rect x="-380" y="{h - 4}" width="380" height="4" fill="url(#{p}-shimmer)">
      <animate attributeName="x" values="-380;{w}" dur="4.8s" repeatCount="indefinite" />
    </rect>
  </g>
  <rect x="1" y="1" width="{w - 2}" height="{h - 2}" rx="16" fill="none" stroke="url(#{p}-border)" stroke-width="1.4" />
</svg>
"""


JOKE_API_URL = (
    "https://v2.jokeapi.dev/joke/Programming"
    "?blacklistFlags=nsfw,religious,political,racist,sexist,explicit"
)

FALLBACK_JOKES: list[tuple[str, str]] = [
    ("Why do programmers prefer dark mode?", "Because light attracts bugs."),
    ("A SQL query walks into a bar, sees two tables, and asks…", "“Can I join you?”"),
    ("Why do Java developers wear glasses?", "Because they don’t C#."),
    ("There are 10 kinds of people in the world.", "Those who understand binary and those who don’t."),
    ("How many programmers does it take to change a light bulb?", "None — that’s a hardware problem."),
    ("Debugging is like being the detective in a crime movie", "where you are also the murderer."),
]


def fetch_dev_joke() -> tuple[str, str, str]:
    """Fetch a clean programming joke with deterministic fallback.

    Returns (setup_or_single, delivery_or_empty, source_label).
    """
    try:
        res = http_json(JOKE_API_URL, timeout=12)
        if not res.get("error"):
            if res.get("type") == "twopart" and res.get("setup") and res.get("delivery"):
                return str(res["setup"]).strip(), str(res["delivery"]).strip(), "JOKEAPI · 12H"
            if res.get("type") == "single" and res.get("joke"):
                text = str(res["joke"]).strip()
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    return lines[0], " ".join(lines[1:]), "JOKEAPI · 12H"
                return text, "", "JOKEAPI · 12H"
    except Exception:
        pass
    # Rotate deterministically by UTC half-day window on fallback.
    slot = int(dt.datetime.now(dt.timezone.utc).timestamp() // 43200) % len(FALLBACK_JOKES)
    setup, delivery = FALLBACK_JOKES[slot]
    return setup, delivery, "CURATED · 12H"


def render_joke_svg(joke: tuple[str, str, str], updated_date: str) -> str:
    w = 1200
    p = "jk"
    setup_raw, delivery_raw, source_label = joke
    setup_lines = textwrap.wrap(setup_raw, width=86) or [setup_raw]
    delivery_lines = textwrap.wrap(delivery_raw, width=82) if delivery_raw else []
    # Cap defensively so an unusually long joke never creates an oversized banner.
    setup_lines = setup_lines[:4]
    delivery_lines = delivery_lines[:4]

    line_h = 34
    body_top = 104
    gap_between = 14 if delivery_lines else 0
    total_lines_h = (len(setup_lines) + len(delivery_lines)) * line_h + gap_between
    h = max(168, body_top + total_lines_h + 26)

    text_markup: list[str] = []
    cur_y = body_top
    for i, line in enumerate(setup_lines):
        if i == 0:
            text_markup.append(
                f'      <text x="34" y="{cur_y}" font-family="\'Fira Code\', \'JetBrains Mono\', ui-monospace, monospace" '
                f'font-size="22" font-weight="700" fill="#22d3ee">&gt;</text>'
            )
        text_markup.append(
            f'      <text x="64" y="{cur_y}" font-family="system-ui, -apple-system, \'Segoe UI\', Inter, sans-serif" '
            f'font-size="23" font-weight="600" fill="#e0f2fe">{esc(line)}</text>'
        )
        cur_y += line_h

    if delivery_lines:
        cur_y += gap_between
        for i, line in enumerate(delivery_lines):
            if i == 0:
                text_markup.append(
                    f'      <text x="34" y="{cur_y}" font-family="\'Fira Code\', \'JetBrains Mono\', ui-monospace, monospace" '
                    f'font-size="21" font-weight="700" fill="#a78bfa">↳</text>'
                )
            text_markup.append(
                f'      <text x="64" y="{cur_y}" font-family="system-ui, -apple-system, \'Segoe UI\', Inter, sans-serif" '
                f'font-size="22" font-weight="500" fill="#c4b5fd">{esc(line)}</text>'
            )
            cur_y += line_h

    defs = card_shell_defs(p, w, h)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="Programming Joke: {esc(setup_raw)}">
{defs}
    <linearGradient id="{p}-title" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#a78bfa" />
      <stop offset="50%" stop-color="#60a5fa" />
      <stop offset="100%" stop-color="#22d3ee" />
    </linearGradient>
  </defs>

  <g clip-path="url(#{p}-clip)">
    <rect width="{w}" height="{h}" fill="url(#{p}-bg)" />
    <g filter="url(#{p}-blur)" opacity="0.48">
      <ellipse cx="180" cy="{h}" rx="220" ry="74" fill="#7c3aed">
        <animate attributeName="cx" values="180;250;150;180" dur="14s" repeatCount="indefinite" />
      </ellipse>
      <ellipse cx="640" cy="20" rx="220" ry="66" fill="#2563eb" opacity="0.62" />
      <ellipse cx="1020" cy="{h - 20}" rx="210" ry="76" fill="#06b6d4">
        <animate attributeName="cx" values="1020;960;1060;1020" dur="13s" repeatCount="indefinite" />
      </ellipse>
    </g>
    <rect width="{w}" height="{h}" fill="url(#{p}-grid)" mask="url(#{p}-grid-mask)" />
    <rect width="{w}" height="68" fill="url(#{p}-sheen)" />

    <!-- Subtle Right Circuit Accent -->
    <g fill="none" stroke-linecap="round" stroke-linejoin="round" opacity="0.42">
      <path d="M 1200 {h // 2} H 1166 L 1148 {h // 2 + 18} V {h - 14}" stroke="#22d3ee" stroke-width="1.2" />
      <circle cx="1166" cy="{h // 2}" r="2.8" fill="#22d3ee" filter="url(#{p}-glow)" />
    </g>

    <!-- Header -->
    <circle cx="34" cy="34" r="4.4" fill="#a78bfa" filter="url(#{p}-glow)">
      <animate attributeName="opacity" values="1;0.45;1" dur="2.8s" repeatCount="indefinite" />
    </circle>
    <text x="50" y="40" font-family="system-ui, -apple-system, 'Segoe UI', Inter, sans-serif" font-size="18.5" font-weight="800" letter-spacing="1.0" fill="url(#{p}-title)">DEV BYTE // RANDOM JOKE</text>
    <rect x="996" y="20" width="176" height="28" rx="14" fill="#0f172a" fill-opacity="0.74" stroke="#334155" stroke-width="0.9" />
    <text x="1084" y="38.5" font-family="'Fira Code', 'JetBrains Mono', ui-monospace, monospace" font-size="12.5" font-weight="600" letter-spacing="0.5" fill="#93c5fd" text-anchor="middle">{esc(source_label)}</text>
    <line x1="28" y1="60" x2="{w - 28}" y2="60" stroke="#1e293b" stroke-width="1" />

    <!-- Joke Body -->
    <g>
{chr(10).join(text_markup)}
    </g>

    <!-- Bottom Animated Shimmer Bar -->
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="#1e293b" />
    <rect x="0" y="{h - 4}" width="{w}" height="4" fill="url(#{p}-accent)" opacity="0.5" />
    <rect x="{w}" y="{h - 4}" width="360" height="4" fill="url(#{p}-shimmer)">
      <animate attributeName="x" values="{w};-360" dur="5.2s" repeatCount="indefinite" />
    </rect>
  </g>
  <rect x="1" y="1" width="{w - 2}" height="{h - 2}" rx="16" fill="none" stroke="url(#{p}-border)" stroke-width="1.4" />
</svg>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate self-hosted GitHub telemetry SVGs.")
    parser.add_argument("--user", required=True, help="GitHub username")
    parser.add_argument("--out", default="dist", help="Output directory for generated SVGs")
    parser.add_argument(
        "--public-preview",
        action="store_true",
        help="Use unauthenticated public REST endpoints for local preview only.",
    )
    args = parser.parse_args()

    token = os.environ.get("METRICS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if args.public_preview:
        data = fetch_public_preview_data(args.user)
    elif token:
        data = fetch_graphql_data(args.user, token)
    else:
        print("Error: set GITHUB_TOKEN (or METRICS_TOKEN), or pass --public-preview.", file=sys.stderr)
        return 1

    joke = fetch_dev_joke()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "stats.svg").write_text(render_stats_svg(data), encoding="utf-8")
    (out_dir / "langs.svg").write_text(render_langs_svg(data), encoding="utf-8")
    (out_dir / "streak.svg").write_text(render_streak_svg(data), encoding="utf-8")
    (out_dir / "joke.svg").write_text(render_joke_svg(joke, data["updated_date"]), encoding="utf-8")

    print(
        f"Generated stats.svg, langs.svg, streak.svg, joke.svg for {data['user']} "
        f"(commits={data['commits']}, stars={data['stars']}, "
        f"contribs={data['streak']['total_contributions']}, "
        f"streak={data['streak']['current_streak']['length']}d/"
        f"{data['streak']['longest_streak']['length']}d, "
        f"days={data['days_on_github']}, "
        f"langs={len(data['languages'])}, joke_src={joke[2]})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
