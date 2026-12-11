"""Read-only CI status adapters for GitHub Actions and GitLab pipelines."""
import json, os, urllib.parse, urllib.request, urllib.error
from _common import ToolError, run


def request_json(url, headers, timeout):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "dsh-python-tools/0.3" , **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read(4 * 1024 * 1024).decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as e:
        body = e.read(1000).decode("utf-8", "replace")
        if e.code == 401 or e.code == 403:
            raise ToolError("CI API authentication/permission failure (%d); set a token with repo/workflow or api read scope" % e.code)
        if e.code == 404:
            raise ToolError("CI project or workflow not found (404)")
        raise ToolError("CI API returned HTTP %d: %s" % (e.code, body[:500]))
    except urllib.error.URLError as e:
        raise ToolError("CI API network error: %s" % e.reason)


def github(req):
    token = req.get("token") or os.environ.get(req.get("token_env") or "GITHUB_TOKEN")
    headers = {"X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + token
    repo = req.get("repo")
    if not isinstance(repo, str) or repo.count("/") != 1:
        raise ToolError("repo must be owner/name")
    owner, name = repo.split("/", 1)
    if not owner or not name or any(c in repo for c in "?#"):
        raise ToolError("repo must be owner/name")
    branch = req.get("branch")
    page = max(1, min(int(req.get("page") or 1), 100))
    per = max(1, min(int(req.get("per_page") or 20), 100))
    qs = {"per_page": per, "page": page}
    if branch:
        qs["branch"] = branch
    url = "https://api.github.com/repos/%s/actions/runs?%s" % (urllib.parse.quote(owner), urllib.parse.urlencode(qs))
    status, body, h = request_json(url, headers, float(req.get("timeout_sec") or 30))
    runs = body.get("workflow_runs", [])
    return {"ok": True, "provider": "github-actions", "repo": repo, "total": body.get("total_count", len(runs)),
            "runs": [{"id": r.get("id"), "name": r.get("name"), "workflow": r.get("path"), "branch": r.get("head_branch"),
                      "sha": r.get("head_sha"), "event": r.get("event"), "status": r.get("status"), "conclusion": r.get("conclusion"),
                      "createdAt": r.get("created_at"), "updatedAt": r.get("updated_at"), "url": r.get("html_url")} for r in runs]}


def gitlab(req):
    token = req.get("token") or os.environ.get(req.get("token_env") or "GITLAB_TOKEN")
    base = (req.get("base_url") or "https://gitlab.com/api/v4").rstrip("/")
    project = req.get("project")
    if not isinstance(project, str) or not project.strip():
        raise ToolError("project must be a GitLab project path (group/project) or numeric id")
    headers = {"PRIVATE-TOKEN": token} if token else {}
    encoded = urllib.parse.quote(project, safe="")
    page = max(1, min(int(req.get("page") or 1), 100))
    per = max(1, min(int(req.get("per_page") or 20), 100))
    qs = {"page": page, "per_page": per}
    if req.get("branch"):
        qs["ref"] = req["branch"]
    url = "%s/projects/%s/pipelines?%s" % (base, encoded, urllib.parse.urlencode(qs))
    _, rows, h = request_json(url, headers, float(req.get("timeout_sec") or 30))
    return {"ok": True, "provider": "gitlab-ci", "project": project, "nextPage": h.get("X-Next-Page"),
            "pipelines": [{"id": r.get("id"), "iid": r.get("iid"), "ref": r.get("ref"), "sha": r.get("sha"),
                           "status": r.get("status"), "source": r.get("source"), "createdAt": r.get("created_at"),
                           "updatedAt": r.get("updated_at"), "url": r.get("web_url")} for r in rows]}


def status(req):
    provider = req.get("provider")
    if provider == "github":
        return github(req)
    if provider == "gitlab":
        return gitlab(req)
    raise ToolError("provider must be github or gitlab")


if __name__ == "__main__":
    run({"status": status})
