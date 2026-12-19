#!/usr/bin/env python3
"""Push exported Wispr Flow meetings from ~/meetings to the Notion "Meeting Notes" database.

Text only: summary, participants, and transcript. Audio is never uploaded.

State lives in <meeting>/notion.json with the page id and a hash of what was pushed.
- No state: create a page, unless Tactiq already captured a meeting at the same start time.
- Same hash: nothing is sent to Notion.
- Different hash: a new page is created and verified block by block count, then the old
  page is archived. If anything fails first, the new partial page is archived and the old
  page and state stay untouched.

Only one run at a time: a non-dry run holds an flock on <meetings>/.notion-push.lock, and a
second run fails at once instead of racing the first over the same pages.

  python3 push_notion.py [--dry-run] [--only <folder-substring>] [--meetings <dir>]

Needs NOTION_TOKEN, NOTION_MEETINGS_DB_ID (the database) and NOTION_OWNER_ID (the Notion
user set as Attendees) in the environment.
"""
import datetime, fcntl, glob, hashlib, json, os, re, sys, time, urllib.error, urllib.request

DB_ID = os.environ.get("NOTION_MEETINGS_DB_ID")
OWNER_ID = os.environ.get("NOTION_OWNER_ID")  # the Notion user set as Attendees, as on Tactiq pages
API = os.environ.get("NOTION_API_BASE", "https://api.notion.com/v1")
VERSION = "2022-06-28"
MAX_TEXT = 2000        # Notion rich_text content limit
MAX_CHILDREN = 100     # Notion children per request
DUPLICATE_WINDOW = datetime.timedelta(minutes=10)
THROTTLE = float(os.environ.get("NOTION_THROTTLE", "0.35"))
LOCK_FILE = ".notion-push.lock"


class NotionError(Exception):
    pass


class AlreadyRunning(Exception):
    pass


def notion(method, path, body=None):
    for attempt in range(5):
        req = urllib.request.Request(
            API + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {os.environ['NOTION_TOKEN']}",
                     "Notion-Version": VERSION, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                time.sleep(THROTTLE)
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and attempt < 4:
                time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt) * (THROTTLE > 0))
                continue
            raise NotionError(f"{method} {path}: HTTP {e.code} {e.read().decode()[:300]}")


def rich(text):
    return [{"type": "text", "text": {"content": text[i:i + MAX_TEXT]}}
            for i in range(0, len(text), MAX_TEXT)]


def block(kind, text):
    return {"object": "block", "type": kind, kind: {"rich_text": rich(text)}}


def summary_blocks(md):
    out = []
    for line in md.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            out.append(block("heading_3", s.lstrip("#").strip()))
        elif s.startswith("- "):
            out.append(block("bulleted_list_item", s[2:].strip()))
        else:
            out.append(block("paragraph", s))
    return out


def meeting_start(meta):
    dt = datetime.datetime.strptime(meta["createdAt"][:23], "%Y-%m-%d %H:%M:%S.%f")
    return dt.replace(tzinfo=datetime.timezone.utc).astimezone()


def people(meta):
    try:
        sm = json.loads(meta.get("speakerMap") or "{}")
    except json.JSONDecodeError:
        return []
    return [p["name"] for p in (sm.get("people") or {}).values() if p.get("name")]


def render(folder):
    """Page properties and body blocks for one exported meeting."""
    meta = json.load(open(os.path.join(folder, "meeting.json"), encoding="utf-8"))
    start = meeting_start(meta)
    names = people(meta)
    children = [block("heading_2", "Summary")]
    summary = os.path.join(folder, "summary.md")
    if os.path.exists(summary):
        children += summary_blocks(open(summary, encoding="utf-8").read())
    if names:
        children.append(block("heading_2", "Participants"))
        children += [block("bulleted_list_item", n) for n in names]
    lines = [l for l in open(os.path.join(folder, "transcript.md"), encoding="utf-8").read().splitlines()
             if l.startswith("[")]
    children.append(block("heading_2", "Transcript"))
    children += [block("paragraph", l) for l in lines]
    props = {
        "Meeting": {"title": rich(meta.get("title") or start.strftime("%B %d, %Y %I:%M %p"))},
        "Date": {"date": {"start": start.isoformat(timespec="minutes")}},
        "Attendees": {"people": [{"object": "user", "id": OWNER_ID}]},
    }
    if len(names) == 2:
        props["Tags"] = {"multi_select": [{"name": "1:1"}]}
    digest = hashlib.sha256(json.dumps([props, children], sort_keys=True).encode()).hexdigest()
    return meta, start, props, children, digest


def existing_starts():
    """Start times of live pages in the database, parsed from Tactiq-style titles."""
    starts, cursor = [], None
    while True:
        res = notion("POST", f"/databases/{DB_ID}/query",
                     {"page_size": 100, **({"start_cursor": cursor} if cursor else {})})
        for p in res["results"]:
            title = "".join(t["plain_text"] for t in p["properties"]["Meeting"]["title"])
            m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M)", title)
            if m:
                starts.append((datetime.datetime.strptime(m.group(1), "%B %d, %Y %I:%M %p").astimezone(), p["id"]))
        if not res.get("has_more"):
            return starts
        cursor = res["next_cursor"]


def count_children(page_id):
    n, cursor = 0, None
    while True:
        res = notion("GET", f"/blocks/{page_id}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else ""))
        n += len(res["results"])
        if not res.get("has_more"):
            return n
        cursor = res["next_cursor"]


def create_verified(props, children):
    """Create a page with all blocks and confirm Notion holds every one. Archives it on failure."""
    page = notion("POST", "/pages", {"parent": {"database_id": DB_ID}, "properties": props,
                                     "children": children[:MAX_CHILDREN]})
    try:
        for i in range(MAX_CHILDREN, len(children), MAX_CHILDREN):
            notion("PATCH", f"/blocks/{page['id']}/children", {"children": children[i:i + MAX_CHILDREN]})
        got = count_children(page["id"])
        if got != len(children):
            raise NotionError(f"page {page['id']} has {got} blocks, expected {len(children)}")
    except Exception:
        try:
            notion("PATCH", f"/pages/{page['id']}", {"archived": True})
        except NotionError:
            pass
        raise
    return page


def write_state(folder, state):
    path = os.path.join(folder, "notion.json")
    with open(path + ".tmp", "w") as f:
        json.dump(state, f, indent=1)
    os.replace(path + ".tmp", path)


def push(root, only=None, dry_run=False):
    if dry_run:
        return _push(root, only, dry_run)
    with open(os.path.join(root, LOCK_FILE), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another push_notion.py run holds {lock.name}") from None
        return _push(root, only, dry_run)


def _push(root, only, dry_run):
    folders = sorted(f for f in glob.glob(os.path.join(root, "*"))
                     if os.path.exists(os.path.join(f, "transcript.md"))
                     and (only is None or only in os.path.basename(f)))
    starts = None
    report = []
    for folder in folders:
        name = os.path.basename(folder)
        state_path = os.path.join(folder, "notion.json")
        state = json.load(open(state_path)) if os.path.exists(state_path) else None
        if state and state.get("skipped"):
            report.append((name, "skipped, captured by Tactiq", None)); continue

        meta, start, props, children, digest = render(folder)
        if state and state.get("content_hash") == digest:
            report.append((name, "unchanged", None)); continue

        if state is None:
            if starts is None:
                starts = existing_starts()
            dup = next((pid for s, pid in starts if abs(s - start) <= DUPLICATE_WINDOW), None)
            if dup:
                if not dry_run:
                    write_state(folder, {"skipped": "already_in_notion", "page_id": dup})
                report.append((name, "skipped, captured by Tactiq", None)); continue

        action = "replaced" if state else "created"
        if dry_run:
            report.append((name, f"would be {action} ({len(children)} blocks)", None)); continue

        page = create_verified(props, children)
        if state:
            notion("PATCH", f"/pages/{state['page_id']}", {"archived": True})
        write_state(folder, {"page_id": page["id"], "url": page["url"], "content_hash": digest,
                             "pushed_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")})
        report.append((name, f"{action} ({len(children)} blocks)", page["url"]))
    return report


def main():
    for name in ("NOTION_TOKEN", "NOTION_MEETINGS_DB_ID", "NOTION_OWNER_ID"):
        if not os.environ.get(name):
            raise SystemExit(f"{name} is not set")
    argv = sys.argv[1:]
    root = os.path.expanduser(argv[argv.index("--meetings") + 1] if "--meetings" in argv else "~/meetings")
    only = argv[argv.index("--only") + 1] if "--only" in argv else None
    try:
        report = push(root, only, "--dry-run" in argv)
    except AlreadyRunning as e:
        raise SystemExit(str(e))
    for name, status, url in report:
        print(f"  {name:<58} {status}" + (f"  {url}" if url else ""))


if __name__ == "__main__":
    main()
