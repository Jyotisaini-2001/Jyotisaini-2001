import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


BASE_URL = "https://api.github.com"
ROOT = Path(__file__).resolve().parents[1]
DATA_FILE = ROOT / "data" / "repository_traffic.json"
README_FILE = ROOT / "README.md"
START_MARKER = "<!-- REPOSITORY_TRAFFIC_START -->"
END_MARKER = "<!-- REPOSITORY_TRAFFIC_END -->"


def github_api(endpoint, token):
    request = Request(
        f"{BASE_URL}{endpoint}",
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
            "User-Agent": "github-profile-analytics",
        },
    )
    # Keep credentials on the original request if GitHub redirects it.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def get_repositories(username, token):
    """List public project repositories owned by the profile account."""
    repositories = {}
    owner = quote(username, safe="")
    page = 1
    while True:
        batch = github_api(
            f"/users/{owner}/repos?type=owner&sort=full_name&per_page=100&page={page}",
            token,
        )
        for repo in batch:
            if (
                repo["owner"]["login"].casefold() == username.casefold()
                and repo["visibility"] == "public"
                and not repo["private"]
                and not repo["fork"]
                and not repo["archived"]
                and repo["name"].casefold() != username.casefold()
            ):
                repositories[str(repo["id"])] = repo
        if len(batch) < 100:
            return repositories
        page += 1


def update_traffic(history, response, metric):
    """Replace overlapping UTC dates with GitHub's most recent observation."""
    for entry in response[metric]:
        day = date.fromisoformat(entry["timestamp"][:10]).isoformat()
        history[day] = {"count": entry["count"], "uniques": entry["uniques"]}


def generate_analytics(username, token, history):
    repositories = get_repositories(username, token)
    snapshots = {}
    owner = quote(username, safe="")

    for repo_id, repo in repositories.items():
        name = quote(repo["name"], safe="")
        endpoint = f"/repos/{owner}/{name}/traffic"
        try:
            views = github_api(f"{endpoint}/views?per=day", token)
            clones = github_api(f"{endpoint}/clones?per=day", token)
        except HTTPError as error:
            headers = error.headers or {}
            rate_limited = headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After")
            if error.code in (403, 404) and not rate_limited:
                continue
            raise
        snapshots[repo_id] = (views, clones)

    # Confirm visibility again before publishing and discard ineligible history.
    current = get_repositories(username, token)
    results = []
    updated_history = {}
    for repo_id, repo in current.items():
        previous = history.get(repo_id, {})
        repo_history = {
            "name": repo["name"],
            "views": dict(previous.get("views", {})),
            "clones": dict(previous.get("clones", {})),
        }
        if repo_id in snapshots and repo["name"] == repositories[repo_id]["name"]:
            views, clones = snapshots[repo_id]
            update_traffic(repo_history["views"], views, "views")
            update_traffic(repo_history["clones"], clones, "clones")
            results.append({
                "name": repo["name"],
                "url": f"https://github.com/{owner}/{quote(repo['name'], safe='')}",
                "stars": repo["stargazers_count"],
                "views": views["count"],
                "visitors": views["uniques"],
                "clones": clones["count"],
            })
            updated_history[repo_id] = repo_history
        elif previous:
            updated_history[repo_id] = repo_history

    results.sort(key=lambda repo: (-repo["views"], repo["name"].casefold()))
    return results, len(current) - len(results), updated_history


def generate_markdown(results, skipped, history):
    updated = datetime.now(timezone.utc).strftime("%d %B %Y")
    if not results:
        return "\n".join([
            "#### Public Repository Traffic — Last 14 Days",
            "",
            "GitHub returned no publishable traffic snapshots for this update.",
            f"Last checked on {updated} (UTC).",
        ])

    total_views = sum(repo["views"] for repo in results)
    total_clones = sum(repo["clones"] for repo in results)
    total_stars = sum(repo["stars"] for repo in results)
    historical_views = sum(
        entry["count"] for repo in history.values() for entry in repo["views"].values()
    )
    historical_clones = sum(
        entry["count"] for repo in history.values() for entry in repo["clones"].values()
    )

    lines = [
        "#### Public Repository Traffic — Last 14 Days",
        "",
        f"![Repository views](https://img.shields.io/badge/Repository_Views-{total_views}-6366F1?style=flat-square)",
        f"![Repository clones](https://img.shields.io/badge/Repository_Clones-{total_clones}-4338CA?style=flat-square)",
        f"![Current stars](https://img.shields.io/badge/Current_Stars-{total_stars}-818CF8?style=flat-square)",
        f"![Repositories tracked](https://img.shields.io/badge/Repositories_Tracked-{len(results)}-2563EB?style=flat-square)",
        "",
        "Top 15 repositories by views. Badges cover all repositories with available traffic.",
        "",
        "| Repository | Views | Unique Visitors | Clones | Current Stars |",
        "|:---|---:|---:|---:|---:|",
    ]
    for repo in results[:15]:
        lines.append(
            f"| [{repo['name']}]({repo['url']}) | {repo['views']:,} "
            f"| {repo['visitors']:,} | {repo['clones']:,} | {repo['stars']:,} |"
        )

    lines.extend([
        "",
        "<details>",
        "<summary><b>Historical Traffic</b></summary>",
        "",
        "| Metric | Recorded Total |",
        "|:---|---:|",
        f"| Repository views | {historical_views:,} |",
        f"| Repository clones | {historical_clones:,} |",
        "",
        "Totals cover collected dates for currently eligible repositories.",
        "",
        "</details>",
        "",
    ])
    if skipped:
        lines.extend([f"<sub>Traffic unavailable for {skipped} eligible repositories.</sub>", ""])

    lines.append(
        f"<sub>Last updated on {updated} (UTC). Data comes from the GitHub Traffic API. "
        "Unique visitors are GitHub’s 14-day counts per repository.</sub>"
    )
    return "\n".join(lines)


def update_readme(readme, markdown):
    """Replace only the text between one ordered pair of analytics markers."""
    if readme.count(START_MARKER) != 1 or readme.count(END_MARKER) != 1:
        raise RuntimeError("Expected exactly one analytics marker pair.")

    before, _, after_start = readme.partition(START_MARKER)
    _, end_marker, after = after_start.partition(END_MARKER)
    if not end_marker:
        raise RuntimeError("The analytics start marker must precede the end marker.")

    newline = "\r\n" if after_start.startswith("\r\n") else "\n"
    generated = markdown.strip("\n").replace("\n", newline)
    return before + START_MARKER + newline * 2 + generated + newline * 2 + END_MARKER + after


def main():
    token = os.environ.get("GH_TRAFFIC_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Configure GH_TRAFFIC_TOKEN in GitHub Actions secrets.")
    username = os.environ.get("GH_USERNAME", "").strip()
    if not username:
        raise RuntimeError("Set GH_USERNAME to the GitHub profile owner.")

    readme = README_FILE.read_bytes().decode("utf-8")
    history = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
    results, skipped, history = generate_analytics(username, token, history)
    markdown = generate_markdown(results, skipped, history)
    updated_readme = update_readme(readme, markdown)

    if not results and skipped:
        # Clear stale public output when eligibility changes, while reporting access problems.
        print(f"::warning::Traffic unavailable for all {skipped} eligible repositories. Check token permissions.")

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(history, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    README_FILE.write_bytes(updated_readme.encode("utf-8"))
    print(f"Analytics updated for {len(results)} repositories.")


if __name__ == "__main__":
    main()
