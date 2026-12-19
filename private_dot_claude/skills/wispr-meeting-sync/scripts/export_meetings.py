#!/usr/bin/env python3
"""Export Wispr Flow meetings to plain folders.

Read-only against Wispr: the database is opened read-only, so the app may stay running.
Every run regenerates the text files from the database, so later speaker naming or
title edits in Wispr reach the export. A file is rewritten only when its content
changed, and always atomically. Nothing is deleted, and a file whose source is
missing is left as it is. A meeting Wispr withholds (contentWithheld) is not
touched once exported.

  python3 export_meetings.py [destination] [--no-audio]
"""
import datetime, glob, json, os, re, shutil, sqlite3, sys

SUPPORT = os.path.expanduser(os.environ.get("WISPR_SUPPORT_DIR",
                                            "~/Library/Application Support/Wispr Flow"))


def slug(s, n=60):
    s = re.sub(r"[^\w\s-]", "", (s or "").strip(), flags=re.U)
    s = re.sub(r"[\s_]+", "-", s).strip("-").lower()
    return s[:n] or "untitled"


def to_local(stamp):
    """'2026-09-11 03:32:24.362 +00:00' -> '2026-09-11 10:32:24 +0700'."""
    dt = datetime.datetime.strptime(stamp[:23], "%Y-%m-%d %H:%M:%S.%f")
    return dt.replace(tzinfo=datetime.timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def speaker_names(row):
    """Map speaker slot -> display name, from the speakerMap column."""
    try:
        sm = json.loads(row["speakerMap"] or "{}")
    except json.JSONDecodeError:
        return {}
    people = sm.get("people") or {}
    out = {}
    for slot, a in (sm.get("assignments") or {}).items():
        pid = a.get("consensus") or a.get("user") or a.get("mic") or a.get("llm") or a.get("dom")
        name = (people.get(pid) or {}).get("name") if pid else None
        if name:
            out[str(slot)] = name
    return out


def as_markdown(path, names):
    lines = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            sp = r.get("speaker")
            if isinstance(sp, dict):
                sid = str(sp.get("id"))
                who = sp.get("name") or names.get(sid) or f"Speaker {sid}"
            else:
                who = sp or "?"
            text = (r.get("text") or "").strip()
            if text:
                lines.append(f"[{r.get('timestamp', '')}] {who}: {text}")
    return lines


def write_if_changed(path, content):
    """Atomic write, skipped when the file already holds this content. Returns True if written."""
    data = content.encode("utf-8")
    if os.path.exists(path) and open(path, "rb").read() == data:
        return False
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def copy_if_changed(src, dst):
    if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src) \
            and open(dst, "rb").read() == open(src, "rb").read():
        return False
    tmp = dst + ".tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return True


def copy_audio_if_missing(src, dst):
    # audio is large and immutable once recorded, so size is enough to detect a change
    if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
        return False
    tmp = dst + ".tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return True


def resolve_folder(dest, m):
    """Folder for this meeting, renaming an existing one when the title changed."""
    mid = m["id"]
    date = (m["createdAt"] or "")[:10] or "undated"
    want = os.path.join(dest, f"{date}_{slug(m['title'])}_{mid[:8]}")
    found = [p for p in glob.glob(os.path.join(dest, f"*_{mid[:8]}")) if os.path.isdir(p)]
    found = [p for p in found if _folder_id(p) in (None, mid)]
    if len(found) > 1:
        raise SystemExit(f"more than one export folder for meeting {mid}: {found}")
    if found and found[0] != want:
        os.rename(found[0], want)
    return want


def _folder_id(path):
    meta = os.path.join(path, "meeting.json")
    if not os.path.exists(meta):
        return None
    return json.load(open(meta, encoding="utf-8")).get("id")


def export(dest, with_audio=True):
    con = sqlite3.connect(f"file:{os.path.join(SUPPORT, 'flow.sqlite')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM Meetings WHERE isDeleted=0 ORDER BY createdAt").fetchall()
    os.makedirs(dest, exist_ok=True)
    report = []
    for m in rows:
        if m["contentWithheld"]:
            kept = [p for p in glob.glob(os.path.join(dest, f"*_{m['id'][:8]}")) if _folder_id(p) == m["id"]]
            if kept:
                # Wispr empties the row and deletes the source files of meetings it withholds,
                # so the export already on disk is the only complete copy.
                report.append((kept[0], "withheld by Wispr, kept existing files", []))
                continue
        out = resolve_folder(dest, m)
        os.makedirs(out, exist_ok=True)
        srcd = os.path.join(SUPPORT, "meetings", m["id"])
        names = speaker_names(m)
        changed = []

        meta = os.path.join(out, "meeting.json")
        content = json.dumps({k: m[k] for k in m.keys()}, indent=1, ensure_ascii=False)
        if os.path.exists(meta) and open(meta, "rb").read() != content.encode("utf-8"):
            # keep the version being replaced, so a change Wispr makes to every row can be diffed
            copy_if_changed(meta, os.path.join(out, "meeting.prev.json"))
        if write_if_changed(meta, content):
            changed.append("meeting.json")

        for col, name in (("summary", "summary.md"), ("notes", "notes.md")):
            if m[col]:
                # Wispr references speakers as <@speaker:N> placeholders
                text = re.sub(r"<@speaker:(\d+)>",
                              lambda g: names.get(g.group(1)) or f"Speaker {g.group(1)}", m[col])
                if write_if_changed(os.path.join(out, name), text):
                    changed.append(name)

        n_utt = None
        if os.path.isdir(srcd):
            for fn in ("refined.ndjson", "live.ndjson", "audio-devices.json"):
                p = os.path.join(srcd, fn)
                if os.path.exists(p) and copy_if_changed(p, os.path.join(out, fn)):
                    changed.append(fn)
            ogg = os.path.join(srcd, "upload.ogg")
            if with_audio and os.path.exists(ogg) and copy_audio_if_missing(ogg, os.path.join(out, "audio.ogg")):
                changed.append("audio.ogg")
            ref = os.path.join(srcd, "refined.ndjson")
            if os.path.exists(ref):
                body = as_markdown(ref, names)
                n_utt = len(body)
                head = [f"# {m['title'] or 'Untitled meeting'}", "",
                        f"- meeting id: `{m['id']}`",
                        f"- recorded: {to_local(m['createdAt'])}",
                        f"- utterances: {n_utt}", "", "## Transcript", ""]
                if write_if_changed(os.path.join(out, "transcript.md"), "\n".join(head + body) + "\n"):
                    changed.append("transcript.md")

        has_transcript = os.path.exists(os.path.join(out, "transcript.md"))
        if not os.path.isdir(srcd):
            status = "source missing, kept existing files" if has_transcript else "no meeting folder on disk"
        elif n_utt is None:
            status = "no transcript yet, will retry"
        else:
            status = "updated" if changed else "unchanged"
        report.append((out, status, changed))
    return report


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    dest = os.path.expanduser(args[0] if args else "~/meetings")
    report = export(dest, with_audio="--no-audio" not in sys.argv[1:])
    print(f"destination : {dest}")
    print(f"meetings    : {len(report)}\n")
    for out, status, changed in report:
        print(f"  {os.path.basename(out):<58} {status:<34} {', '.join(changed)}")


if __name__ == "__main__":
    main()
