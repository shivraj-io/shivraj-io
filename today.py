import datetime
import hashlib
import os
import re
import time
from xml.dom import minidom

import requests
from dateutil import relativedelta

TOKEN = os.environ.get("ACCESS_TOKEN") or os.environ.get("GITHUB_TOKEN")
if not TOKEN:
    raise RuntimeError("Missing ACCESS_TOKEN or GITHUB_TOKEN environment variable.")

HEADERS = {"authorization": f"token {TOKEN}"}
USER_NAME = os.environ.get("USER_NAME", "shivraj-io")
CACHE_COMMENT_LINES = 7


def format_plural(unit: int) -> str:
    return "s" if unit != 1 else ""


def calc_age(start_date: datetime.datetime) -> str:
    """Return human-readable duration since start_date."""
    diff = relativedelta.relativedelta(datetime.datetime.utcnow(), start_date)
    return (
        f"{diff.years} year{format_plural(diff.years)}, "
        f"{diff.months} month{format_plural(diff.months)}, "
        f"{diff.days} day{format_plural(diff.days)}"
    )


def graphql_request(func_name: str, query: str, variables: dict) -> dict:
    """Execute a GitHub GraphQL query and return the JSON payload."""
    response = requests.post(
        "https://api.github.com/graphql",
        json={"query": query, "variables": variables},
        headers=HEADERS,
        timeout=30,
    )
    if response.status_code == 200:
        payload = response.json()
        if "errors" not in payload:
            return payload
        raise RuntimeError(f"{func_name} GraphQL error: {payload['errors']}")
    raise RuntimeError(f"{func_name} failed ({response.status_code}): {response.text}")


def user_getter(username: str) -> tuple[str, datetime.datetime]:
    """Return the user's GraphQL node ID and account creation datetime."""
    query = """
    query($login: String!) {
      user(login: $login) {
        id
        createdAt
        followers {
          totalCount
        }
      }
    }"""
    data = graphql_request("user_getter", query, {"login": username})["data"]["user"]
    created_at = datetime.datetime.strptime(data["createdAt"], "%Y-%m-%dT%H:%M:%SZ")
    return data["id"], created_at, int(data["followers"]["totalCount"])


def graph_repos_stars(count_type: str, owner_affiliation: list[str]) -> int:
    """Return total repository count or total star count for the given affiliations."""
    query = """
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
      user(login: $login) {
        repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation) {
          totalCount
          edges {
            node {
              stargazers {
                totalCount
              }
            }
          }
          pageInfo {
            endCursor
            hasNextPage
          }
        }
      }
    }"""
    cursor = None
    total_stars = 0
    total_count = 0

    while True:
        data = graphql_request(
            "graph_repos_stars",
            query,
            {"owner_affiliation": owner_affiliation, "login": USER_NAME, "cursor": cursor},
        )["data"]["user"]["repositories"]
        total_count = data["totalCount"]
        if count_type == "stars":
            total_stars += sum(edge["node"]["stargazers"]["totalCount"] for edge in data["edges"])
        if not data["pageInfo"]["hasNextPage"] or count_type == "repos":
            break
        cursor = data["pageInfo"]["endCursor"]

    return total_count if count_type == "repos" else total_stars


def recursive_loc(
    owner: str,
    repo_name: str,
    owner_id: str,
) -> tuple[int, int, int]:
    """Count additions, deletions, and commits authored by owner_id in a repo."""
    query = """
    query ($repo_name: String!, $owner: String!, $cursor: String) {
      repository(name: $repo_name, owner: $owner) {
        defaultBranchRef {
          target {
            ... on Commit {
              history(first: 100, after: $cursor) {
                edges {
                  node {
                    author {
                      user {
                        id
                      }
                    }
                    deletions
                    additions
                  }
                }
                pageInfo {
                  endCursor
                  hasNextPage
                }
              }
            }
          }
        }
      }
    }"""
    addition_total = 0
    deletion_total = 0
    my_commits = 0
    cursor = None

    while True:
        data = graphql_request(
            "recursive_loc",
            query,
            {"repo_name": repo_name, "owner": owner, "cursor": cursor},
        )["data"]["repository"]["defaultBranchRef"]

        if data is None:
            break

        history = data["target"]["history"]
        for edge in history["edges"]:
            author_user = edge["node"]["author"]["user"]
            if author_user and author_user["id"] == owner_id:
                my_commits += 1
                addition_total += edge["node"]["additions"]
                deletion_total += edge["node"]["deletions"]

        if not history["pageInfo"]["hasNextPage"]:
            break
        cursor = history["pageInfo"]["endCursor"]

    return addition_total, deletion_total, my_commits


def loc_query(owner_affiliation: list[str], owner_id: str) -> tuple[int, int, int, int]:
    """Fetch and cache LOC and commit counts across all accessible repositories."""
    query = """
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
      user(login: $login) {
        repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation) {
          edges {
            node {
              nameWithOwner
              defaultBranchRef {
                target {
                  ... on Commit {
                    history {
                      totalCount
                    }
                  }
                }
              }
            }
          }
          pageInfo {
            endCursor
            hasNextPage
          }
        }
      }
    }"""
    edges = []
    cursor = None
    while True:
        data = graphql_request(
            "loc_query",
            query,
            {"owner_affiliation": owner_affiliation, "login": USER_NAME, "cursor": cursor},
        )["data"]["user"]["repositories"]
        edges.extend(data["edges"])
        if not data["pageInfo"]["hasNextPage"]:
            break
        cursor = data["pageInfo"]["endCursor"]

    os.makedirs("cache", exist_ok=True)
    cache_file = os.path.join("cache", f"{hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest()}.txt")
    header_comment = [
        "# Cached repository commit & LOC stats\n"
        for _ in range(CACHE_COMMENT_LINES)
    ]

    cached_rows: dict[str, list[str]] = {}
    if os.path.exists(cache_file):
        with open(cache_file, "r", encoding="utf-8") as f:
            lines = f.readlines()[CACHE_COMMENT_LINES:]
        for line in lines:
            parts = line.split()
            if len(parts) == 5:
                cached_rows[parts[0]] = parts

    new_lines = []
    loc_add = 0
    loc_del = 0
    total_commits = 0

    for edge in edges:
        name_with_owner = edge["node"]["nameWithOwner"]
        repo_hash = hashlib.sha256(name_with_owner.encode("utf-8")).hexdigest()
        branch_ref = edge["node"]["defaultBranchRef"]
        branch_commits = branch_ref["target"]["history"]["totalCount"] if branch_ref else 0

        cached = cached_rows.get(repo_hash)
        if cached and int(cached[1]) == branch_commits:
            my_commits, add_c, del_c = int(cached[2]), int(cached[3]), int(cached[4])
        elif branch_commits == 0:
            my_commits, add_c, del_c = 0, 0, 0
        else:
            owner, repo_name = name_with_owner.split("/", 1)
            add_c, del_c, my_commits = recursive_loc(owner, repo_name, owner_id)

        loc_add += add_c
        loc_del += del_c
        total_commits += my_commits
        new_lines.append(f"{repo_hash} {branch_commits} {my_commits} {add_c} {del_c}\n")

    with open(cache_file, "w", encoding="utf-8") as f:
        f.writelines(header_comment)
        f.writelines(new_lines)

    return loc_add, loc_del, loc_add - loc_del, total_commits


def update_svg(filename: str, values: dict[str, str]) -> None:
    """Update <tspan> elements in the SVG file by their id attribute."""
    svg = minidom.parse(filename)
    for tspan in svg.getElementsByTagName("tspan"):
        elem_id = tspan.getAttribute("id")
        if elem_id in values and tspan.firstChild is not None:
            tspan.firstChild.data = values[elem_id]

    with open(filename, "w", encoding="utf-8") as f:
        f.write(svg.toxml("utf-8").decode("utf-8"))


def update_readme(filename: str, age_data: str) -> None:
    """Update the GitHub Age marker inside README.md."""
    if not os.path.exists(filename):
        return
    with open(filename, "r", encoding="utf-8") as f:
        content = f.read()
    updated = re.sub(
        r"<!-- GITHUB_AGE -->.*?<!-- /GITHUB_AGE -->",
        f"<!-- GITHUB_AGE -->{age_data}<!-- /GITHUB_AGE -->",
        content,
        flags=re.DOTALL,
    )
    if updated != content:
        with open(filename, "w", encoding="utf-8") as f:
            f.write(updated)


def main() -> None:
    start = time.perf_counter()
    owner_id, created_at, followers = user_getter(USER_NAME)
    age_data = calc_age(created_at)
    loc_add, loc_del, loc_net, total_commits = loc_query(
        ["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"], owner_id
    )
    stars = graph_repos_stars("stars", ["OWNER"])
    repos = graph_repos_stars("repos", ["OWNER"])
    contributed = graph_repos_stars("repos", ["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"])
    today_utc = datetime.datetime.utcnow().strftime("%Y-%m-%d UTC")

    values = {
        "age_data": age_data,
        "repo_data": f"{repos:,}",
        "contrib_data": f"{contributed:,}",
        "star_data": f"{stars:,}",
        "commit_data": f"{total_commits:,}",
        "follower_data": f"{followers:,}",
        "loc_total": f"{loc_net:,}",
        "loc_add": f"{loc_add:,}++",
        "loc_del": f"{loc_del:,}--",
        "last_updated": today_utc,
    }

    update_svg("dark_mode.svg", values)
    update_svg("light_mode.svg", values)
    update_readme("README.md", age_data)
    print(f"Updated SVGs and README for {USER_NAME} in {time.perf_counter() - start:.2f}s")


if __name__ == "__main__":
    main()
