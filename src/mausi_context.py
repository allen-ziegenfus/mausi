"""mausi context: everything mausi knows right now, fetched once, in one file.

One collector fetches each source on its own schedule (the board for PRs, Jira
and tasks; mail; the calendar; docker and Kubernetes; the notification log,
which carries Slack too; the running Claude sessions) and writes the result
to CONTEXT (~/.cache/mausi/context.json, mode 0600: it holds mail and Slack).
The dashboard draws from it, the triage step reads it, and nothing else
fetches. docs/context.md describes the format.

Whoever holds the lock on CONTEXT + ".lock" is the collector:

    ctx = mausi_context.attach(on_update)   # the dashboard: collect in-process
                                            # if nobody else does, else follow
                                            # the file
    ctx.get("board")                        # {"at", "error", "data"} or None
    ctx.refresh("board", hard=True)         # fetch now (hard: the board drops
                                            # its caches too); None: all but triage

`mausi context --watch` runs a collector on its own (a service, or for the Go
port); a dashboard started next to it only reads.
"""
import datetime
import fcntl
import glob
import html
import json
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.request

import mausi_common as cfg

CONTEXT = os.path.join(cfg.CACHE_DIR, "context.json")
LOCK = CONTEXT + ".lock"
REFRESH_REQ = CONTEXT + ".refresh"  # a follower asks the collector: "board hard\nmail\n"
VERSION = 1

BOARD_URL = cfg.get("board", "url").rstrip("/")
JIRA_SITE = cfg.get("jira", "site").rstrip("/")
CALENDAR_CMD = shlex.split(os.path.expanduser(cfg.get("commands", "calendar")))
WEATHER_CMD = shlex.split(os.path.expanduser(cfg.get("commands", "weather")))
WORD_CMD = shlex.split(os.path.expanduser(cfg.get("commands", "word")))
MAIL_CMD = shlex.split(os.path.expanduser(cfg.get("commands", "mail")))
REMINDERS_CMDS = cfg.reminders_commands()
MAIL_SYNC_CMD = shlex.split(os.path.expanduser(cfg.get("mail", "sync")))
NOTIFICATIONS = cfg.data_path("notifications", "log", "notifications.jsonl")
DISMISSED = os.path.join(cfg.CACHE_DIR, "dismissed.json")
NOTIFY_KEEP = 3 * 86400  # how far back the notifications source goes (Slack's zoomed window)
NOTIFY_SKIP = {"kitty", "COSMIC Screenshot", " ", ""}  # never interesting; "Claude Code" stays for triage

MERGED_COMMENT_RE = re.compile(r"^\s*merged\b", re.I)
FORWARDED_COMMENT_RE = re.compile(r"\bforwarded to\b|^\s*see [\w.-]+#\d+\W*$", re.I)
SUPERSEDED_COMMENT_RE = re.compile(r"^\s*superseded\b", re.I)


def run(cmd, timeout=5):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


# --- sources: each returns (data, error) ----------------------------------

def fetch_board(hard=False):
    """The board's dash.json ([board] url or command): PRs, Jira, tasks."""
    try:
        return mark_review_merges(cfg.clean(cfg.board_get("dash.json", hard))), None
    except (OSError, ValueError) as e:
        return None, (f"board unreachable ({e})" if BOARD_URL else f"board command failed ({e})")


def mark_review_merges(data):
    """Reviewers often merge by pushing the commits themselves and closing the
    PR with "Merged. Thank you.": GitHub calls that closed, not merged. Such a
    PR is marked merged when the board lists it to close in Jira or the last
    comment, by someone other than its author, starts with "merged". A PR
    closed because it went on to another repo ("forwarded to …", "See
    owner#123") is marked forwarded; one closed as "Superseded…", superseded."""
    if not isinstance(data, dict):
        return data
    to_close = {i.get("id") for i in data.get("to_close") or []}
    lists = [data.get(k) for k in ("mine", "forwards", "involved")]
    lists.append((data.get("recent") or {}).get("prs") if isinstance(data.get("recent"), dict) else None)
    for prs in lists:
        for pr in prs or []:
            if not isinstance(pr, dict) or pr.get("merged") or not pr.get("closed"):
                continue
            said = pr.get("last_comment_text") or ""
            by_other = pr.get("last_comment") and pr.get("last_comment") != pr.get("author")
            if pr.get("ref") in to_close or (by_other and MERGED_COMMENT_RE.search(said)):
                pr["merged"] = True
            elif FORWARDED_COMMENT_RE.search(said):
                pr["forwarded"] = True
            elif SUPERSEDED_COMMENT_RE.search(said):
                pr["superseded"] = True
    return data


def fetch_mail(hard=False, cmd=MAIL_CMD):
    """The mail command's output: {"unread": [...], ...}."""
    try:
        return cfg.clean(json.loads(run(cmd, 60) or "")), None
    except (TypeError, json.JSONDecodeError):
        return None, f"{cmd[0]} failed"


def fetch_mail_sync(hard=False):
    """[mail] sync: bring the local mail copy up to date (here, where the
    dashboard's permissions apply, rather than in a background job of its
    own). {"at", "seconds"}."""
    start = time.time()
    try:
        r = subprocess.run(MAIL_SYNC_CMD, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"mail sync: {e}"
    if r.returncode != 0:
        return None, f"mail sync: {(r.stderr.strip().splitlines() or ['exit %d' % r.returncode])[-1][:120]}"
    return {"at": start, "seconds": round(time.time() - start, 1)}, None


ITEM_FIELDS = ("id", "title", "detail", "group", "due", "priority", "note", "url", "bg", "more")


def fetch_items(cmds, default_title):
    """What item commands print (the reminders format, also [sections]),
    merged: {"items": [...], "digests": [{"title", "lines"}]}; each item knows
    its command ("source": its index), items without an id or title are left
    out. One that fails leaves the others' items, and an error."""
    out, errors = {"items": [], "digests": []}, []
    for n, cmd in enumerate(cmds):
        name = os.path.basename(cmd[0])
        try:
            data = cfg.clean(json.loads(run(cmd, 60) or ""))
        except (TypeError, json.JSONDecodeError):
            errors.append(f"{name} failed")
            continue
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            errors.append(f"{name}: no items list")
            continue
        if data.get("error"):  # the command's own complaint, shown with whatever items it has
            errors.append(f"{name}: {str(data['error'])[:120]}")
        keep = [i for i in items if isinstance(i, dict) and i.get("id") and i.get("title")]
        out["items"] += [dict({k: str(i.get(k) or "") for k in ITEM_FIELDS}, source=n) for i in keep]
        if isinstance(data.get("digest"), list) and data["digest"]:  # what the command gives triage
            out["digests"].append({"title": str(data.get("digest_title") or default_title),
                                   "lines": [str(x) for x in data["digest"]]})
    if errors and not out["items"]:
        return None, "; ".join(errors)
    return out, ("; ".join(errors) or None)


def fetch_reminders(hard=False):
    """The reminders commands' output, due first."""
    out, error = fetch_items(REMINDERS_CMDS, "Reminders")
    if out:
        out["items"].sort(key=lambda r: (not r["due"], r["due"], r["group"], r["title"].lower()))
    return out, error


def section_fetch(key, conf):
    """The fetch for a [sections.<key>] section. triage = true: its items go
    to triage too, unless the command hands over its own digest. One with a
    mail folder gets that folder's mail, as fetch_mail's (to triage only with
    links = true, and then only for its Links)."""
    if conf["folder"]:
        return lambda hard=False: fetch_mail(hard, conf["command"])

    def fetch(hard=False):
        out, error = fetch_items([conf["command"]], conf["title"])
        if out and conf["triage"] and not out["digests"] and out["items"]:
            out["digests"].append({"title": conf["title"], "lines": [
                " · ".join(x for x in (i["title"], i["detail"], i["group"], i["due"] and f"due {i['due']}",
                                       i["priority"] and f"priority {i['priority']}", i["url"]) if x)
                for i in out["items"]]})
        return out, error
    return fetch


def git(path, *args, timeout=5):
    # --no-optional-locks: status here must never hold index.lock while I commit
    out = run(["git", "--no-optional-locks", "-C", path, *args], timeout)
    return out.strip() if out is not None else None


def folder_state(path):
    """{path, name, git, branch, commit, changes, last}: last is the newest
    commit (git) or the newest top-level change (a plain folder), epoch
    seconds. A folder is a repo only at its top: a plain folder inside some
    other repo (a dotfiles home, say) stays plain."""
    out = {"path": path, "name": os.path.basename(path), "git": False, "branch": "", "commit": "",
           "changes": 0, "last": 0}
    top = git(path, "rev-parse", "--show-toplevel")
    if top and os.path.realpath(top) == path:
        status = (git(path, "status", "--porcelain=v2", "--branch") or "").splitlines()
        head = next((l[14:] for l in status if l.startswith("# branch.head ")), "")
        oid = next((l[13:] for l in status if l.startswith("# branch.oid ")), "")
        last = git(path, "log", "-1", "--format=%ct") if oid != "(initial)" else ""
        out.update(git=True, branch="HEAD" if head == "(detached)" else "" if oid == "(initial)" else head,
                   commit=oid[:8] if oid != "(initial)" else "",
                   changes=sum(1 for l in status if not l.startswith("#")),
                   last=int(last) if last and last.isdigit() else 0)
        if out["changes"] or not out["last"]:  # uncommitted work counts as activity
            out["last"] = max(out["last"], _mtime(path))
    else:
        out["last"] = _mtime(path)
    return out


def part_state(top, sub):
    """folder_state for sub, a folder inside the repo checked out at top (a
    part of a monorepo): the branch is the checkout's, the changes and the
    last commit only those under sub."""
    path = os.path.join(top, sub)
    out = {"path": path, "name": os.path.basename(sub.rstrip("/")), "git": True, "branch": "", "commit": "",
           "changes": 0, "last": 0, "part": sub, "repo": os.path.basename(top)}
    status = (git(top, "status", "--porcelain=v2", "--branch", "--", sub) or "").splitlines()
    head = next((l[14:] for l in status if l.startswith("# branch.head ")), "")
    oid = next((l[13:] for l in status if l.startswith("# branch.oid ")), "")
    last = git(top, "log", "-1", "--format=%ct", "--", sub) if oid != "(initial)" else ""
    out.update(branch="HEAD" if head == "(detached)" else "" if oid == "(initial)" else head,
               commit=oid[:8] if oid != "(initial)" else "",
               changes=sum(1 for l in status if not l.startswith("#")),
               last=int(last) if last and last.isdigit() else 0)
    if out["changes"] or not out["last"]:
        out["last"] = max(out["last"], _mtime(path))
    return out


def part_worktrees(top, sub, listed, bases=None):
    """The repo's other checkouts that changed something under sub: uncommitted,
    or in a commit of their own (one that no copy of the main checkout's branch
    has, local or on any remote: a worktree started from a newer master doesn't
    count master's commits). bases: those branches instead of the main
    checkout's, e.g. ["master", "master-temp"] when worktrees start from either.
    Each as part_state, at the same folder inside it."""
    blocks = (git(top, "worktree", "list", "--porcelain") or "").split("\n\n")
    trees = [os.path.realpath(l[9:]) for b in blocks for l in b.splitlines() if l.startswith("worktree ")]
    if not trees:
        return []
    main = trees[0]  # the first one listed is the main checkout
    branches = list(bases or []) or [b for b in [git(main, "symbolic-ref", "--quiet", "--short", "HEAD")] if b]
    # What isn't a worktree's own: the base branches, here and on every remote; detached, its commit.
    # (Only refs that exist: rev-list fails on an unknown one, and that would hide every worktree.)
    exclude = ["--not"] + [f"--remotes=*/{b}" for b in branches]
    exclude += [b for b in branches if git(main, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}")]
    if not branches:
        exclude.append(git(main, "rev-parse", "HEAD") or "HEAD")

    def check(wt):
        if wt == top or wt in listed or not os.path.isdir(os.path.join(wt, sub)):
            return None
        state = part_state(wt, sub)
        state["name"] = os.path.basename(wt)
        if not state["changes"] and not git(wt, "rev-list", "-1", "HEAD", *exclude, "--", sub):
            return None
        return state
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(8) as pool:  # a monorepo can have dozens of worktrees
        return sorted((w for w in pool.map(check, trees) if w), key=lambda w: -w["last"])  # the newest first


def _mtime(path):
    try:
        entries = [os.path.join(path, n) for n in os.listdir(path) if n != ".git"]
        return int(max([os.lstat(p).st_mtime for p in entries] + [os.stat(path).st_mtime]))
    except OSError:
        return 0


def braces(pattern):
    """Shell-style {a,b} alternatives, which glob doesn't do."""
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    return [x for alt in m.group(1).split(",") for x in braces(pattern[:m.start()] + alt + pattern[m.end():])]


def fetch_projects(hard=False):
    """[projects] folders: per group, each folder's git state, its worktrees,
    and the open tasks linked to them (repos: or code/ links)."""
    import mausi_tasks  # here: only the collector needs it
    links = {}  # real path -> [(task id, title)]
    for t in mausi_tasks.load_all():
        if t.get("status") != "open":
            continue
        targets = set(mausi_tasks.task_repos(t).values())
        code = os.path.join(os.path.dirname(t["path"]), mausi_tasks.CODE)
        if os.path.isdir(code):
            targets |= {os.path.realpath(os.path.join(code, n)) for n in os.listdir(code)}
        for p in targets:
            links.setdefault(p, []).append({"id": t["id"], "title": t.get("title", "")})
    groups = []
    bases = {}  # repo top -> its base branches ({base = [...]} in a parts entry)
    for name, patterns in (cfg.config().get("projects") or {}).items():
        if isinstance(patterns, str):
            patterns = [patterns]
        paths = []  # (folder, None) or (repo top, part inside it)
        for pat in patterns:
            if isinstance(pat, dict):  # {repo = "~/src/mono", parts = ["services/api", "web/*"]}
                top = os.path.realpath(os.path.expanduser(str(pat.get("repo", ""))))
                base = pat.get("base") or []
                if base:  # one entry's base counts for the repo's parts in every group
                    bases[top] = [base] if isinstance(base, str) else [str(b) for b in base]
                parts = pat.get("parts") or []
                for part in [parts] if isinstance(parts, str) else parts:
                    for b in braces(os.path.join(top, str(part))):
                        for g_ in sorted(glob.glob(b)):
                            g_ = os.path.realpath(g_)
                            if os.path.isdir(g_) and g_.startswith(top + os.sep) and (top, g_) not in paths:
                                paths.append((top, g_))
                continue
            for p in sorted(g for b in braces(os.path.expanduser(str(pat))) for g in glob.glob(b)):
                p = os.path.realpath(p)
                if os.path.isdir(p) and (p, None) not in paths:
                    paths.append((p, None))
        groups.append({"name": name, "paths": paths})
    listed = {p for g in groups for p, part in g["paths"] if part is None}

    def tasks_under(*folders):
        """The tasks linked to one of folders or to a folder inside one."""
        seen = {}
        for target, ts in links.items():
            if any(target == f or target.startswith(f + os.sep) for f in folders if f):
                for t in ts:
                    seen.setdefault(t["id"], t)
        return list(seen.values())

    for g in groups:
        projects = []
        for p, part in g.pop("paths"):
            if part is not None:  # a part of a monorepo: p is the repo, part the folder
                sub = os.path.relpath(part, p)
                state = part_state(p, sub)
                state["tasks"] = tasks_under(part)
                state["worktrees"] = part_worktrees(p, sub, listed, bases.get(p))
                for w in state["worktrees"]:
                    root = w["path"][:-len(sub) - 1]
                    w["tasks"] = links.get(root, []) + [t for t in tasks_under(w["path"])
                                                         if t not in links.get(root, [])]
                projects.append(state)
                continue
            state = folder_state(p)
            state["tasks"] = links.get(p, [])
            state["worktrees"] = []
            if state["git"]:
                # The repo's other checkouts (the main one included, when p is
                # a worktree); those listed as projects themselves stay out.
                for block in (git(p, "worktree", "list", "--porcelain") or "").split("\n\n"):
                    wt = next((l[9:] for l in block.splitlines() if l.startswith("worktree ")), None)
                    wt = os.path.realpath(wt) if wt else None
                    if wt and wt != p and wt not in listed and os.path.isdir(wt):
                        w = folder_state(wt)
                        w["tasks"] = links.get(w["path"], [])
                        state["worktrees"].append(w)
            projects.append(state)
        g["projects"] = projects
    return {"groups": groups}, None


def calendar_days(start, stop):
    """{date: <calendar command output>} for the days start..stop-1 from today."""
    first = datetime.date.today()  # calendar days, so a DST change can't skip or repeat one
    out = {}
    for n in range(start, stop):
        date = (first + datetime.timedelta(days=n)).isoformat()
        try:
            out[date] = cfg.clean(json.loads(run(CALENDAR_CMD + [date], 60) or ""))
        except (TypeError, json.JSONDecodeError):  # shown as unknown, not as a free day
            out[date] = {"events": [], "error": f"{os.path.basename(CALENDAR_CMD[0])} failed"}
    return out


def fetch_calendar_later(hard=False):
    """{date: <calendar command output>} for the two weeks after fetch_calendar's
    days: the zoomed Today fills a tall window with them."""
    return calendar_days(7, 21), None


def fetch_calendar(hard=False):
    """{"today": <calendar command output>, "tomorrow": {...}, "week": {date: {...}}}:
    week is the 5 days after tomorrow, for the zoomed Today."""
    later = next(iter(calendar_days(1, 2).values()))
    week = calendar_days(2, 7)
    try:
        today = cfg.clean(json.loads(run(CALENDAR_CMD, 60) or ""))
        today.setdefault("running", True)  # the command can say its source isn't running
    except (TypeError, json.JSONDecodeError):
        return {"today": {"events": [], "synced": None}, "tomorrow": later, "week": week}, f"{CALENDAR_CMD[0]} failed"
    return {"today": today, "tomorrow": later, "week": week}, None


def fetch_weather(hard=False):
    """The weather command's output: {"alerts": [{"day", "kind", "text"}], ...}."""
    try:
        return cfg.clean(json.loads(run(WEATHER_CMD, 60) or "")), None
    except (TypeError, json.JSONDecodeError):
        return None, f"{WEATHER_CMD[0]} failed"


def fetch_word(hard=False):
    """The word command's output: today's word (the command keeps it for the day)."""
    try:
        return cfg.clean(json.loads(run(WORD_CMD, 600) or "")), None
    except (TypeError, json.JSONDecodeError):
        return None, f"{WORD_CMD[0]} failed"


KUBE_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or cfg.CACHE_DIR, "mausi-kube")


def kubectl_json(kube_args, *args, timeout=3):
    out = run(["kubectl", *kube_args, *args, "-o", "json", f"--request-timeout={timeout}s"], timeout + 3)
    try:
        return json.loads(out) if out else None
    except json.JSONDecodeError:
        return None


def local_server(url):
    """Whether a kubeconfig server URL is on this machine (loopback, a private
    or Docker address): only those are polled, never a remote cluster that
    would be slow or ask for a login every 15 s."""
    import ipaddress
    import urllib.parse
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    if host in ("localhost", "host.docker.internal", "0.0.0.0") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_unspecified


def k3s_kubeconfig(container):
    """A host kubeconfig for a plain k3s container (one k3d doesn't manage,
    e.g. a docker compose stack): its admin config with 127.0.0.1 swapped for
    the container's IP, which the host reaches without a published port.
    Kept in $XDG_RUNTIME_DIR (tmpfs, 0600): it holds admin credentials."""
    name = container["Names"]
    ip = (run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", name]) or "").split()
    if not ip:
        return None, None
    path = os.path.join(KUBE_DIR, f"{name}.yaml")
    stamp = f"# mausi: {container.get('ID', '')} {ip[0]}\n"
    try:
        with open(path) as f:
            if f.readline() == stamp:
                return path, f"https://{ip[0]}:6443"
    except OSError:
        pass
    text = run(["docker", "exec", name, "cat", "/etc/rancher/k3s/k3s.yaml"])
    if not text:
        return None, None
    os.makedirs(KUBE_DIR, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(stamp + text.replace("127.0.0.1", ip[0]))
    return path, f"https://{ip[0]}:6443"


def discover_clusters(containers, k3d):
    """Every local cluster: k3d clusters, k3s containers k3d doesn't manage,
    and the kubeconfig's other contexts with a local server. Each is
    {name, kind, args (kubectl flags to reach it), server, running, current}."""
    clusters, servers = [], set()
    view = kubectl_json([], "config", "view") or {}
    current = view.get("current-context", "")
    server_of = {c["name"]: c.get("cluster", {}).get("server") for c in view.get("clusters", [])}
    contexts = {c["name"]: server_of.get(c.get("context", {}).get("cluster")) for c in view.get("contexts", [])}

    for c in k3d:
        nodes = c.get("nodes", [])
        ctx = f"k3d-{c['name']}"
        running = any(n.get("State", {}).get("Running") for n in nodes)
        clusters.append({"name": c["name"], "kind": "k3d", "args": ["--context", ctx] if ctx in contexts else None,
                         "server": contexts.get(ctx), "running": running, "current": ctx == current,
                         "nodes_up": sum(1 for n in nodes if n.get("State", {}).get("Running")), "nodes_total": len(nodes)})
        servers.add(contexts.get(ctx))

    for c in containers or []:
        labels = c.get("Labels", "")
        if "rancher/k3s" not in c.get("Image", "") or "k3d.cluster=" in labels:
            continue
        project = re.search(r"com\.docker\.compose\.project=([^,]+)", labels)
        path, server = k3s_kubeconfig(c)
        clusters.append({"name": project.group(1) if project else c["Names"], "kind": "k3s", "container": c["Names"],
                         "args": ["--kubeconfig", path] if path else None, "server": server, "running": True,
                         "current": server is not None and contexts.get(current) == server})
        servers.add(server)

    # One entry per server: the current context if it's one of them, else the first.
    chosen = {}
    for ctx, server in contexts.items():
        if server in servers or not local_server(server) or ctx.startswith("k3d-"):
            continue  # (only among the contexts this loop can add)
        if server not in chosen or ctx == current:
            chosen[server] = ctx
    for ctx, server in contexts.items():
        if chosen.get(server) != ctx:
            continue
        clusters.append({"name": ctx, "kind": "context", "args": ["--context", ctx], "server": server,
                         "running": None, "current": ctx == current})  # running: unknown until asked
        servers.add(server)
    return clusters


def query_cluster(cluster):
    """Fill a cluster's pods, nodes and hosts ({"<ns>/<service>": host}, from
    Ingress and Gateway API HTTPRoutes); pods None = unreachable."""
    cluster.update(pods=None, nodes=[], hosts={})
    if not cluster["args"] or cluster["running"] is False:
        return
    objs = kubectl_json(cluster["args"], "get", "pods,nodes,ingress", "-A")
    if objs is None:
        if cluster["running"] is None:
            cluster["running"] = False  # a context nobody answers on: a stopped cluster
        return
    cluster["running"] = True
    items = objs.get("items", [])
    cluster["pods"] = [i for i in items if i.get("kind") == "Pod"]
    cluster["nodes"] = [i for i in items if i.get("kind") == "Node"]
    for ing in (i for i in items if i.get("kind") == "Ingress"):
        ns = ing["metadata"]["namespace"]
        for rule in ing["spec"].get("rules", []):
            for path in rule.get("http", {}).get("paths", []):
                svc = path.get("backend", {}).get("service", {}).get("name")
                if svc and rule.get("host"):
                    cluster["hosts"].setdefault(f"{ns}/{svc}", rule["host"])
    routes = kubectl_json(cluster["args"], "get", "httproutes.gateway.networking.k8s.io", "-A") or {"items": []}
    for route in routes["items"]:
        ns = route["metadata"]["namespace"]
        hosts = route["spec"].get("hostnames") or []
        for rule in route["spec"].get("rules", []):
            for ref in rule.get("backendRefs", []):
                if hosts and ref.get("name"):
                    # (a backendRef may name a service in another namespace)
                    cluster["hosts"].setdefault(f"{ref.get('namespace') or ns}/{ref['name']}", hosts[0])


def docker_stats():
    """{container name: {"cpu": %, "mem": bytes, "mem_pct": %}} from docker stats."""
    out = run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], 10) or ""
    units = {"b": 1, "kib": 1 << 10, "mib": 1 << 20, "gib": 1 << 30, "tib": 1 << 40, "kb": 1e3, "mb": 1e6, "gb": 1e9}
    stats = {}
    for line in out.splitlines():
        try:
            s = json.loads(line)
            used = re.match(r"([\d.]+)\s*([A-Za-z]+)", s["MemUsage"])
            stats[s["Name"]] = {"cpu": float(s["CPUPerc"].rstrip("%") or 0),
                                "mem": int(float(used.group(1)) * units.get(used.group(2).lower(), 1)) if used else 0,
                                "mem_pct": float(s["MemPerc"].rstrip("%") or 0)}
        except (ValueError, KeyError, json.JSONDecodeError):
            continue
    return stats


def fetch_infra(hard=False):
    """{"docker": [...] | None, "stats": {name: {cpu, mem, mem_pct}}, "k3d": [...],
    "clusters": [{name, kind, server, running, current, pods, nodes, hosts}],
    "kube": the current context's cluster {ctx, pods, nodes, hosts} | None}."""
    data = {"docker": None, "stats": {}, "k3d": [], "clusters": []}
    out = run(["docker", "ps", "--format", "{{json .}}"])
    if out is not None:
        data["docker"] = [json.loads(line) for line in out.splitlines() if line.strip()]
    out = run(["k3d", "cluster", "list", "-o", "json"])
    data["k3d"] = json.loads(out) if out else []

    clusters = discover_clusters(data["docker"], data["k3d"])
    threads = [threading.Thread(target=query_cluster, args=(c,)) for c in clusters]
    stats = {}
    if data["docker"]:
        threads.append(threading.Thread(target=lambda: stats.update(docker_stats())))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data["stats"] = stats
    data["clusters"] = clusters
    # "kube": the current context's cluster alone, as before the cluster list
    current = next((c for c in clusters if c["current"] and c.get("pods") is not None), None)
    data["kube"] = current and {"ctx": current["name"], "pods": current["pods"], "nodes": current["nodes"],
                                "hosts": current["hosts"]}
    return data, None


# --- the system: load, memory, disks, the busiest processes ----------------

_cpu_prev = {}  # pid: (utime + stime ticks, when), for CPU % since the last fetch
_cpu_total_prev = [None]
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
REAL_FS = {"ext4", "ext3", "xfs", "btrfs", "zfs", "f2fs", "vfat", "exfat", "ntfs3", "fuseblk", "bcachefs"}


def meminfo():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, _, value = line.partition(":")
            info[key] = int(value.split()[0]) * 1024
    return {"total": info["MemTotal"], "available": info["MemAvailable"],
            "swap_total": info.get("SwapTotal", 0), "swap_used": info.get("SwapTotal", 0) - info.get("SwapFree", 0)}


def cpu_busy():
    """Whole-machine CPU % since the last call (None the first time)."""
    with open("/proc/stat") as f:
        fields = [int(x) for x in f.readline().split()[1:]]
    idle, total = fields[3] + fields[4], sum(fields[:8])
    prev, _cpu_total_prev[0] = _cpu_total_prev[0], (idle, total)
    if not prev or total == prev[1]:
        return None
    return round(100 * (1 - (idle - prev[0]) / (total - prev[1])), 1)


def disks():
    seen, out = set(), []
    with open("/proc/mounts") as f:
        for line in f:
            dev, mount, fstype = line.split()[:3]
            if fstype not in REAL_FS or dev in seen:
                continue
            seen.add(dev)
            try:
                st = os.statvfs(mount.replace("\\040", " "))
            except OSError:
                continue
            total = st.f_blocks * st.f_frsize
            if total:
                out.append({"mount": mount, "device": dev, "fs": fstype, "total": total,
                            "free": st.f_bavail * st.f_frsize, "used": (st.f_blocks - st.f_bfree) * st.f_frsize})
    return out


def processes():
    """Every process: pid, ppid, user id, name, command line, rss, CPU % since
    the last fetch (None on the first)."""
    now, procs, seen = time.monotonic(), [], set()
    for pid_dir in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{pid_dir}/stat") as f:
                stat = f.read()
            with open(f"{pid_dir}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
            uid = os.stat(pid_dir).st_uid
        except OSError:
            continue  # gone meanwhile
        name = stat[stat.index("(") + 1:stat.rindex(")")]
        rest = stat[stat.rindex(")") + 2:].split()
        pid, ticks, rss = int(pid_dir[6:]), int(rest[11]) + int(rest[12]), int(rest[21]) * PAGE
        started = rest[19]  # field 22: a reused PID is another process
        if rss == 0 and not cmd:
            continue  # kernel threads
        seen.add(pid)
        prev = _cpu_prev.get(pid)
        if prev and prev[2] != started:
            prev = None
        cpu = round(100 * (ticks - prev[0]) / CLK_TCK / (now - prev[1]), 1) if prev and now > prev[1] else None
        _cpu_prev[pid] = (ticks, now, started)
        procs.append({"pid": pid, "ppid": int(rest[1]), "uid": uid, "name": name, "cmd": cmd[:300], "rss": rss, "cpu": cpu})
    for pid in set(_cpu_prev) - seen:
        del _cpu_prev[pid]
    return procs


PROCS_KEEP = 25  # the busiest by CPU and by memory, each


def fetch_system(hard=False):
    """{"load": [1, 5, 15 min], "cpus", "cpu": %, "uptime": s, "mem": {...},
    "disks": [...], "top_cpu": [procs], "top_mem": [procs], "apps": [{name,
    count, rss, cpu}]} (apps: processes summed by name, e.g. every chrome)."""
    if not os.path.exists("/proc/meminfo"):
        return None, "system status needs Linux (/proc)"
    first = not _cpu_prev
    procs = processes()
    cpu = cpu_busy()
    if first:  # no CPU % without a previous sample: take one a moment later
        time.sleep(0.5)
        procs = processes()
        cpu = cpu_busy()
    with open("/proc/loadavg") as f:
        load = [float(x) for x in f.read().split()[:3]]
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])
    apps = {}
    for p in procs:
        a = apps.setdefault(p["name"], {"name": p["name"], "count": 0, "rss": 0, "cpu": 0.0})
        a["count"] += 1
        a["rss"] += p["rss"]
        a["cpu"] = round(a["cpu"] + (p["cpu"] or 0), 1)
    return {"load": load, "cpus": os.cpu_count(), "cpu": cpu, "uptime": int(uptime), "mem": meminfo(),
            "disks": disks(), "procs": len(procs),
            "top_cpu": sorted(procs, key=lambda p: -(p["cpu"] or 0))[:PROCS_KEEP],
            "top_mem": sorted(procs, key=lambda p: -p["rss"])[:PROCS_KEEP],
            "apps": sorted(apps.values(), key=lambda a: -a["rss"])[:PROCS_KEEP]}, None


# Chromium web apps put their site first in the body:
#   <a href="https://app.slack.com/">app.slack.com</a>\n\nAlex Example: Hey team!
ORIGIN_RE = re.compile(r'^\s*<a href="(https?://[^"]+)">[^<]*</a>\s*')
SITES = (("app.slack.com", "Slack"), ("mail.google.com", "Mail"), ("calendar.google.com", "Calendar"),
         ("meet.google.com", "Meet"), ("atlassian.net", "Jira"), ("github.com", "GitHub"))


def notification_source(n):
    """(label, url to open, message text) for a captured notification."""
    app, summary = n.get("app", ""), n.get("summary", "")
    body = n.get("body", "") or ""
    origin = ORIGIN_RE.match(body)
    if origin:
        body = body[origin.end():]
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()
    if text == "default":
        text = ""  # logged before mausi-notif-capture parsed multi-line bodies
    link = re.search(r"https?://[^\s<>\"]+", text)

    label, home = app, None
    if origin:
        site = origin.group(1)
        label = next((name for host, name in SITES if host in site), re.sub(r"^https?://|/.*$", "", site))
        home = site
    elif app == "Chromium":
        # Older entries without a body: tell the web apps apart by title.
        if summary.endswith("(Jira)"):
            label, home = "Jira", (f"{JIRA_SITE}/jira/your-work" if JIRA_SITE else None)
        elif re.search(r"\(.+ - [A-Z][a-z]{2} \d{1,2}\)$", summary):
            label, home = "Meet", "https://meet.google.com"
        else:
            # Mostly Slack, though Gmail ones (sender as title) look the same.
            label, home = "Slack", "https://app.slack.com/client"
    return label, (link.group(0) if link else home), text


def tail(path, size=65536):
    """The last `size` bytes of path, as lines."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - size)
            f.seek(start)
            lines = f.read().decode(errors="ignore").splitlines()
            return lines[1:] if start else lines  # mid-file, the first line is cut
    except OSError:
        return []


def parse_notification(line):
    """A notification log line as {ts, id, app, label, url, summary, body}, or None."""
    try:
        n = cfg.clean(json.loads(line))
        ts = time.mktime(time.strptime(n["ts"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, KeyError, TypeError):
        return None
    label, url, body = notification_source(n)
    return {"ts": ts, "id": n.get("id"), "app": n.get("app", ""), "label": label, "url": url,
            "summary": n.get("summary", ""), "body": body}


def read_notifications(window=NOTIFY_KEEP, size=4 << 20):
    """Captured notifications from the last `window` seconds, newest first."""
    now, out = time.time(), []
    for line in reversed(tail(NOTIFICATIONS, size)):
        n = parse_notification(line)
        if n is None:
            continue
        if now - n["ts"] > window:
            break
        if n["app"] not in NOTIFY_SKIP:
            out.append(n)
    return out


def load_dismissed():
    try:
        with open(DISMISSED) as f:
            d = json.load(f)
        return {"before": d.get("before", 0), "ids": list(d.get("ids", []))}
    except (OSError, ValueError):
        return {"before": 0, "ids": []}


def fetch_notifications(hard=False):
    """{"items": [...], "dismissed": {"before": epoch, "ids": [...]}}: the
    desktop notifications of the last 3 days (Slack's among them) and what
    d/D dismissed."""
    return {"items": read_notifications(), "dismissed": load_dismissed()}, None


def fetch_sessions(hard=False):
    """The running Claude Code sessions: [{cwd, session}]."""
    import mausi_sessions
    return [{"cwd": cwd, "session": sid} for cwd, sid in mausi_sessions.live_sessions()], None


TRIAGE = os.path.join(cfg.CACHE_DIR, "triage.json")
TRIAGE_EVERY = 30 * 60  # at most this often on its own (and only when the input changed); i runs it now


TRIAGE_DONE = os.path.join(cfg.CACHE_DIR, "triage-done.json")
TRIAGE_DONE_KEEP = 3 * 86400


def triage_key(item):
    """What identifies a Needs-you item across runs (titles get reworded)."""
    return f"{item.get('source', '')}|{(item.get('ref') or item.get('title', '')).strip().lower()}"


def triage_done():
    """[{key, title, ref, source, at}] marked done in the last 3 days, newest last."""
    try:
        with open(TRIAGE_DONE) as f:
            done = json.load(f)
    except (OSError, ValueError):
        return []
    return [d for d in done if time.time() - d.get("at", 0) < TRIAGE_DONE_KEEP]


def _save_triage_done(done):
    if not os.path.exists(TRIAGE_DONE):
        os.makedirs(cfg.CACHE_DIR, exist_ok=True)
        os.close(os.open(TRIAGE_DONE, os.O_WRONLY | os.O_CREAT, 0o600))
    cfg.write_atomic(TRIAGE_DONE, json.dumps(done))


def mark_triage_done(item):
    done = [d for d in triage_done() if d["key"] != triage_key(item)]
    done.append({"key": triage_key(item), "title": item.get("title", ""), "ref": item.get("ref", ""),
                 "source": item.get("source", ""), "at": time.time()})
    _save_triage_done(done)


def unmark_triage_done():
    """Take back the last item marked done; returns its title or None."""
    done = triage_done()
    if not done:
        return None
    last = done.pop()
    _save_triage_done(done)
    return last["title"]


LINKS_DONE = os.path.join(cfg.CACHE_DIR, "links-done.json")
LINKS_KEEP = 14 * 86400  # a link nobody marked done goes after this long


def links_done():
    """{message id: when} of the Links entries marked done (d)."""
    try:
        with open(LINKS_DONE) as f:
            done = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: at for k, at in done.items() if time.time() - at < 2 * LINKS_KEEP}


def mark_link_done(message_id, done=True):
    marks = links_done()
    marks.pop(message_id, None)
    if done:
        marks[message_id] = time.time()
    if not os.path.exists(LINKS_DONE):
        os.close(os.open(LINKS_DONE, os.O_WRONLY | os.O_CREAT, 0o600))
    cfg.write_atomic(LINKS_DONE, json.dumps(marks))


def open_links(triage):
    """Triage's links still to show: not marked done, not too old."""
    done = links_done()
    return [l for l in (triage or {}).get("links") or []
            if l["id"] not in done and time.time() - l.get("first", 0) < LINKS_KEEP]


def fetch_triage(hard=False):
    """What mausi-triage (Claude over this context) last said needs me:
    {at, summary, items: [{title, why, urgency, source, ref, url}],
    links: [{id, title, url, host, from, subject, date, first}], error}.
    Runs it when asked (hard) or when its answer is older than TRIAGE_EVERY."""
    try:
        with open(TRIAGE) as f:
            last = json.load(f)
    except (OSError, ValueError):
        last = {}
    if hard or time.time() - last.get("at", 0) > TRIAGE_EVERY:
        here = os.path.dirname(os.path.realpath(__file__))
        run([os.path.join(here, "mausi-triage"), "--quiet"] + (["--force"] if hard else []), 300)
        try:
            with open(TRIAGE) as f:
                last = json.load(f)
        except (OSError, ValueError):
            pass
    return (last or None), (last or {}).get("error")


STANDUP = os.path.join(cfg.CACHE_DIR, "standup.json")


def fetch_standup(hard=False):
    """Standup drafts and progress from mausi-standup: {drafts: {name: {board,
    meeting, start, day, yesterday, today, blockers, nudge, text, error}},
    progress: {name: {board, since, tasks, other, prs}}}. A draft stays until
    the next one. Runs it every time: it only calls Claude when a standup is
    due and not drafted today."""
    here = os.path.dirname(os.path.realpath(__file__))
    run([os.path.join(here, "mausi-standup"), "--quiet"], 300)
    try:
        with open(STANDUP) as f:
            return json.load(f), None
    except (OSError, ValueError):
        return {"drafts": {}}, None


def notifications_changed():
    """A stamp that changes when the notification log or the dismissed list
    does, so the notifications source can be re-read only then."""
    stamp = []
    for path in (NOTIFICATIONS, DISMISSED):
        try:
            st = os.stat(path)
            stamp.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append(None)
    return tuple(stamp)


# name: (fetch, seconds between fetches, enabled). The order is the file's.
SOURCES = {
    "board": (fetch_board, 60 if BOARD_URL else 180, cfg.BOARD),  # a command (e.g. gh) is slower: every 3 min
    "mail": (fetch_mail, 120, bool(MAIL_CMD)),
    "calendar": (fetch_calendar, 120, bool(CALENDAR_CMD)),
    "calendar_later": (fetch_calendar_later, 1800, bool(CALENDAR_CMD)),  # a command a day: seldom
    "weather": (fetch_weather, 1800, bool(WEATHER_CMD)),  # forecasts change slowly
    "word": (fetch_word, 900, bool(WORD_CMD)),  # cached for the day: a new one soon after midnight
    "reminders": (fetch_reminders, 120, bool(REMINDERS_CMDS)),
    "mail_sync": (fetch_mail_sync, 300, bool(MAIL_SYNC_CMD)),
    "projects": (fetch_projects, 60, bool(cfg.config().get("projects"))),
    "notifications": (fetch_notifications, 2, True),  # cheap: re-read only when the log changes
    "infra": (fetch_infra, 15, True),
    "system": (fetch_system, 5, True),
    "sessions": (fetch_sessions, 15, True),
    "triage": (fetch_triage, 60, bool(cfg.get("triage", "enabled"))),
    "standup": (fetch_standup, 60, bool(cfg.get("standup", "enabled")) and cfg.BOARD),
}
# [sections.<key>]: one source each, "section:<key>"
CUSTOM_SECTIONS = cfg.custom_sections()
SOURCES.update({f"section:{key}": (section_fetch(key, conf), conf["every"], True) for key, conf in CUSTOM_SECTIONS.items()})


# --- the file ---------------------------------------------------------------

def read(path=CONTEXT):
    """The context file as a dict, or None."""
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write(state):
    """Write state ({name: entry}) to CONTEXT, readable only by me."""
    doc = {"version": VERSION, "written": time.time(), "collector": os.getpid(),
           "sources": {name: state[name] for name in SOURCES if name in state}}
    folder = os.path.dirname(CONTEXT)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)  # mail, calendar and Slack text live here
    if not os.path.exists(CONTEXT):
        os.close(os.open(CONTEXT, os.O_WRONLY | os.O_CREAT, 0o600))
    os.chmod(CONTEXT, 0o600)  # write_atomic keeps the mode: make sure it's this one
    cfg.write_atomic(CONTEXT, json.dumps(doc, separators=(",", ":")))


class Context:
    """The collector (when it holds the lock) or a follower of the file. Either
    way get() answers from memory and on_update(name, entry) runs whenever a
    source has new data."""

    def __init__(self, on_update=None):
        self.on_update = on_update or (lambda name, entry: None)
        self.state = {}
        self.lock = threading.Lock()
        self.wakes = {name: threading.Event() for name in SOURCES}
        self.hard = set()
        self.lock_fd = None
        self.collecting = False
        self._dirty = threading.Event()

    # -- shared --
    def get(self, name):
        with self.lock:
            return self.state.get(name)

    def data(self, name, default=None):
        entry = self.get(name)
        return default if entry is None or entry.get("data") is None else entry["data"]

    def _set(self, name, entry):
        with self.lock:
            self.state[name] = entry
        try:
            self.on_update(name, entry)
        except Exception:  # noqa: BLE001 — a bad view must not stop collecting
            cfg.log_error(f"context on_update {name}")

    def refresh(self, name=None, hard=False):
        """Fetch a source now; None: all of them except triage (a paid model
        call, run only when asked for by name)."""
        names = [n for n in SOURCES if n != "triage"] if name is None else [name]
        if self.collecting:
            self._wake(names, hard)
            return
        # A follower: leave the request for the collector, which polls for it.
        try:
            with open(REFRESH_REQ, "a") as f:
                f.write("".join(f"{n}{' hard' if hard else ''}\n" for n in names))
        except OSError:
            pass

    def _wake(self, names, hard):
        for n in names:
            if n in self.wakes:
                if hard:
                    with self.lock:
                        self.hard.add(n)
                self.wakes[n].set()

    # -- starting --
    def start(self):
        """Collect if nobody else does, else follow the file (and take over
        when that collector stops)."""
        if self._take_lock():
            self._start_collecting()
        else:
            threading.Thread(target=self._follow, daemon=True).start()
        return self

    def _take_lock(self):
        os.makedirs(os.path.dirname(LOCK), exist_ok=True)
        fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.lock_fd = fd
        return True

    def _start_collecting(self):
        self.collecting = True
        old = read()  # start from what the last collector saw, so views aren't empty
        if old and old.get("version") == VERSION:
            for name, entry in (old.get("sources") or {}).items():
                if name in SOURCES and SOURCES[name][2]:
                    self._set(name, dict(entry, stale=True))
        for name, (fetch, every, enabled) in SOURCES.items():
            if enabled:
                threading.Thread(target=self._loop, args=(name, fetch, every), daemon=True).start()
        threading.Thread(target=self._writer, daemon=True).start()
        threading.Thread(target=self._poll_requests, daemon=True).start()

    # -- collecting --
    def _fresh(self):
        """Whether every other source has fetched since this collector started."""
        with self.lock:
            return all(n in self.state and not self.state[n].get("stale")
                       for n, (_, _, on) in SOURCES.items() if on and n != "triage")

    def _put(self, name, data, error):
        """Store a fetch; write the file only when something changed (or a
        source's time is 5 minutes behind), not on every unchanged poll."""
        prev = self.get(name) or {}
        if data is None and prev.get("data") is not None:
            data = prev["data"]  # keep the last good data, with the error
        changed = prev.get("data") != data or prev.get("error") != error or prev.get("stale")
        now = time.time()
        if changed or now - prev.get("at", 0) > 300:
            self._set(name, {"at": now, "error": error, "data": data})
            self._dirty.set()

    def _loop(self, name, fetch, every):
        if name == "triage":
            # Not over the last collector's leftovers: wait for fresh data.
            for _ in range(120):
                if self._fresh():
                    break
                time.sleep(1)
        last_stamp = None
        while True:
            with self.lock:
                hard = name in self.hard
                self.hard.discard(name)
            try:
                if name == "notifications":
                    stamp = notifications_changed()
                    if stamp != last_stamp or hard:
                        last_stamp = stamp
                        self._put(name, *fetch(hard))
                else:
                    self._put(name, *fetch(hard))
            except Exception as e:  # noqa: BLE001
                cfg.log_error(f"context {name}")
                self._put(name, None, f"{type(e).__name__}: {e}")
            self.wakes[name].wait(every)
            self.wakes[name].clear()

    def _writer(self):
        while True:
            self._dirty.wait()
            time.sleep(0.5)  # gather sources that finish together into one write
            self._dirty.clear()
            with self.lock:
                state = dict(self.state)
            try:
                write(state)
            except OSError:
                cfg.log_error("context write")

    def _read_requests(self):
        # Move the file aside first: a request appended while we read goes
        # into a new file instead of being deleted unread.
        taken = f"{REFRESH_REQ}.{os.getpid()}"
        try:
            os.rename(REFRESH_REQ, taken)
            with open(taken) as f:
                lines = f.read().split("\n")
            os.unlink(taken)
        except OSError:
            return
        for line in lines:
            name, _, hard = line.partition(" ")
            self._wake([name], bool(hard))

    def _poll_requests(self):
        while True:
            time.sleep(1)
            if os.path.exists(REFRESH_REQ):
                self._read_requests()

    # -- following --
    def _follow(self):
        last = None
        while True:
            try:
                mtime = os.stat(CONTEXT).st_mtime_ns
            except OSError:
                mtime = None
            if mtime != last:
                last = mtime
                doc = read()
                if doc and doc.get("version") == VERSION:
                    for name, entry in (doc.get("sources") or {}).items():
                        prev = self.get(name) or {}
                        if name in SOURCES and (entry.get("data"), entry.get("error")) != (prev.get("data"), prev.get("error")):
                            self._set(name, entry)
            if self._take_lock():  # the collector stopped: collect here
                self._start_collecting()
                return
            time.sleep(1)


def attach(on_update=None):
    return Context(on_update).start()


# --- the command -------------------------------------------------------------

def age(seconds):
    seconds = int(seconds)
    return f"{seconds}s" if seconds < 120 else f"{seconds // 60}m" if seconds < 7200 else f"{seconds // 3600}h"


def main(args):
    """mausi context [--watch | --json | --refresh [SOURCE]]"""
    if "--watch" in args:
        ctx = Context()
        if not ctx._take_lock():
            doc = read() or {}
            print(f"a collector already runs (pid {doc.get('collector', '?')})")
            return 1
        ctx._start_collecting()
        print(f"collecting into {CONTEXT} (Ctrl-C stops)")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0
    if "--refresh" in args:
        rest = [a for a in args if a != "--refresh"]
        Context().refresh(rest[0] if rest else None, hard=True)  # triage only by name
        return 0
    doc = read()
    if doc is None:
        print(f"no context yet at {CONTEXT}: start the dashboard (mausi dash) or `mausi context --watch`")
        return 1
    if "--json" in args:
        print(json.dumps(doc, indent=2))
        return 0
    now = time.time()
    alive = False
    try:
        fd = os.open(LOCK, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            alive = True
        os.close(fd)
    except OSError:
        pass
    print(f"{CONTEXT}  written {age(now - doc['written'])} ago by pid {doc.get('collector')}"
          + ("" if alive else "  (no collector running)"))
    for name, entry in doc.get("sources", {}).items():
        data = entry.get("data")
        size = (len(data) if isinstance(data, list)
                else len(data.get("items", [])) if isinstance(data, dict) and "items" in data
                else len(data.get("unread", [])) if isinstance(data, dict) and "unread" in data
                else "")
        print(f"  {name:<14} {age(now - entry['at']):>4} ago  {size!s:>4}  {entry.get('error') or ''}")
    return 0
