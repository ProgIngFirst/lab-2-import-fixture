"""Import the published Parts Unlimited planning data into an existing GitHub Project."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import time


WORK_ITEM_TYPES = {
    "Epic": "Epic",
    "Feature": "Feature",
    "Product Backlog Item": "PBI",
    "Task": "Task",
    "Bug": "Bug",
}
IMPORT_MARKER = re.compile(r"<!-- parts-unlimited-source:(\d+) -->")


def load_template(template):
    def read_json(path):
        return json.loads((template / path).read_text(encoding="utf-8-sig"))

    milestones = [child["name"] for child in read_json("Iterations.json")["children"]]
    items = {}
    links = set()
    for filename, kind in WORK_ITEM_TYPES.items():
        for item in read_json(f"WorkItems/{filename}.json")["value"]:
            fields = item["fields"]
            identifier = item["id"]
            sprint = fields["System.IterationPath"].rsplit("\\", 1)[-1]
            items[identifier] = {
                "title": fields["System.Title"].strip(),
                "description": (fields.get("System.Description") or "").strip(),
                "state": fields["System.State"],
                "kind": kind,
                "sprint": sprint if sprint in milestones else None,
            }
            for relation in item.get("relations") or []:
                if relation["rel"] == "System.LinkTypes.Hierarchy-Forward":
                    child = int(relation["url"].rsplit("/", 1)[-1])
                    links.add((identifier, child))
    return items, milestones, sorted((parent, child) for parent, child in links if child in items)


def gh(*arguments, body=None, rate_limit=False):
    if rate_limit:
        time.sleep(0.9)
    result = subprocess.run(
        ["gh", *arguments],
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"GitHub CLI failed with exit code {result.returncode}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def api(endpoint, method="GET", body=None, paginate=False):
    arguments = ["api", "-X", method, endpoint]
    if body is not None:
        arguments += ["--input", "-"]
    if paginate:
        arguments += ["--paginate", "--slurp"]
    value = gh(*arguments, body=body, rate_limit=method != "GET")
    return [record for page in value for record in page] if paginate else value


def import_items(repository, project_number, items, milestone_names, links):
    owner = repository.split("/", 1)[0]
    endpoint = f"repos/{repository}"
    repository_info = api(endpoint)
    if not repository_info["permissions"]["push"]:
        raise RuntimeError(f"No issue write access to {repository}")

    gh("project", "view", str(project_number), "--owner", owner, "--format", "json")
    project = gh("project", "item-list", str(project_number), "--owner", owner, "--limit", "1000", "--format", "json")
    project_urls = {item["content"].get("url") for item in project["items"] if item.get("content")}

    current_labels = {entry["name"] for entry in api(f"{endpoint}/labels?per_page=100", paginate=True)}
    for kind in WORK_ITEM_TYPES.values():
        label = f"template: {kind}"
        if label not in current_labels:
            api(f"{endpoint}/labels", "POST", {"name": label, "color": "216277"})

    milestones = {
        record["title"]: record["number"]
        for record in api(f"{endpoint}/milestones?per_page=100&state=all", paginate=True)
    }
    for name in milestone_names:
        if name not in milestones:
            milestones[name] = api(f"{endpoint}/milestones", "POST", {"title": name})["number"]

    issues = {}
    for issue in api(f"{endpoint}/issues?per_page=100&state=all", paginate=True):
        if "pull_request" in issue or issue.get("state_reason") == "duplicate":
            continue
        marker = IMPORT_MARKER.search(issue["body"] or "")
        if marker:
            identifier = int(marker.group(1))
            if identifier in issues:
                raise RuntimeError(f"Multiple issues already use source identifier {identifier}")
            issues[identifier] = issue

    for index, (identifier, item) in enumerate(items.items(), 1):
        issue = issues.get(identifier)
        if issue is None:
            marker = f"<!-- parts-unlimited-source:{identifier} -->"
            body = f"{item['description']}\n\nУчебный шаблон Parts Unlimited · {item['kind']} · {item['state']}\n\n{marker}"
            fields = {"title": item["title"], "body": body, "labels": [f"template: {item['kind']}"]}
            if item["sprint"]:
                fields["milestone"] = milestones[item["sprint"]]
            issue = api(f"{endpoint}/issues", "POST", fields)
            issues[identifier] = issue

        if issue["html_url"] not in project_urls:
            gh("project", "item-add", str(project_number), "--owner", owner, "--url", issue["html_url"], "--format", "json", rate_limit=True)
            project_urls.add(issue["html_url"])
        if item["state"] == "Done" and issue["state"] == "open":
            api(f"{endpoint}/issues/{issue['number']}", "PATCH", {"state": "closed"})
        print(f"[{index}/{len(items)}] #{issue['number']} {item['title']}", flush=True)

    child_ids = {}
    for parent, child in links:
        parent_path = f"{endpoint}/issues/{issues[parent]['number']}/sub_issues"
        if parent not in child_ids:
            child_ids[parent] = {issue["id"] for issue in api(f"{parent_path}?per_page=100", paginate=True)}
        child_id = issues[child]["id"]
        if child_id not in child_ids[parent]:
            api(parent_path, "POST", {"sub_issue_id": child_id})
            child_ids[parent].add(child_id)

    print(f"Импортировано и проверено: {len(items)} карточек, {len(milestone_names)} вех, {len(links)} связей.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=Path(__file__).parent / "generator/Templates/Gen-PartsUnlimited")
    parser.add_argument("--repo", help="Target GitHub repository as OWNER/REPO")
    parser.add_argument("--project", type=int, help="GitHub Project number under the same owner")
    parser.add_argument("--apply", action="store_true", help="Write to GitHub. Default: preview only.")
    args = parser.parse_args()
    items, milestones, links = load_template(args.template)
    counts = Counter(item["kind"] for item in items.values())
    print(" | ".join(f"{key}: {value}" for key, value in counts.items()))
    print(f"Всего: {len(items)} карточек, {len(milestones)} вех, {len(links)} связей.")
    if args.apply:
        if not args.repo or "/" not in args.repo or not args.project:
            parser.error("--apply requires --repo OWNER/REPO and --project NUMBER")
        import_items(args.repo, args.project, items, milestones, links)


if __name__ == "__main__":
    main()
