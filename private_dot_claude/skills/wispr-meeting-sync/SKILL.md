---
name: wispr-meeting-sync
description: Sync Wispr Flow meeting recordings to ~/meetings (timestamped markdown transcripts, summaries, metadata, audio) and back them up to the Notion "Meeting Notes" database as text. Use when the user says "sync meetings", "sync wispr", "sync kan ulang", "export meetings", "pull new meetings", "backup meetings to Notion", or asks to refresh local copies of Wispr Flow meetings, or to back up ~/meetings.
---

# Wispr Flow meeting sync

Two steps, always in this order. Both are safe to re-run.

## 1. Export to ~/meetings

```bash
python3 ~/.claude/skills/wispr-meeting-sync/scripts/export_meetings.py
```

Reads the Wispr Flow database read-only, so the app may stay open. `--no-audio` skips `audio.ogg`.

- One folder per meeting: `<date>_<title-slug>_<id8>`. A title change in Wispr renames the folder and keeps its `notion.json`.
- Text files are regenerated from the database on every run, so speaker names or titles Wispr fills in later reach the export. A file is rewritten only when its content changed, atomically.
- `meeting.json` is the raw Wispr `Meetings` row. Before it is replaced, the version on disk is copied to `meeting.prev.json`, so `diff meeting.prev.json meeting.json` shows what Wispr changed. Only the last previous version is kept, and the copy is not listed in the export report.
- Nothing is ever deleted. When Wispr no longer has a meeting's source folder, existing local files are kept.
- `<@speaker:N>` placeholders in summaries are replaced with the speaker's name, or `Speaker N` when Wispr has not named that slot.
- Meetings marked deleted in Wispr are not exported.
- A meeting Wispr withholds (`contentWithheld` is 1, see below) is left untouched once exported: no file in its folder is rewritten and the folder is not renamed. Its status is `withheld by Wispr, kept existing files`. A withheld meeting with no export yet is exported as usual, with whatever Wispr still has.

## 2. Push to Notion

Requires `NOTION_TOKEN`, `NOTION_MEETINGS_DB_ID` and `NOTION_OWNER_ID`, all in `~/.zshrc-secrets`. Check they are set without printing them: `test -n "$NOTION_TOKEN" -a -n "$NOTION_MEETINGS_DB_ID" -a -n "$NOTION_OWNER_ID" && echo ENV_OK`.

```bash
python3 ~/.claude/skills/wispr-meeting-sync/scripts/push_notion.py
```

Text only: summary, participants, transcript. Audio is never uploaded.

- `notion.json` in each meeting folder records the page id and a hash of what was pushed.
- Unchanged hash: no request is sent.
- Changed hash: a new page is created and its block count verified, then the old page is archived. On any failure the partial page is archived and the old page and state stay as they were.
- A meeting Tactiq already captured within 10 minutes of the same start time is skipped.
- `--dry-run` shows what would happen. `--only <folder-substring>` limits the run.
- Only one run at a time. A non-dry run holds an `flock` on `~/meetings/.notion-push.lock`. A second run exits 1 at once with `another push_notion.py run holds ...` and sends nothing to Notion. The lock is released when the process ends, also on a crash or kill, so there is never a stale lock to remove. `--dry-run` takes no lock.

## Wispr's 30-day meeting history limit

On the free plan, Wispr Flow locks meetings older than 30 days. In Wispr's own `config.json` the account shows `subscription.plan = 'FLOW_BASIC'` and `isSubscribed = False`, and the access flags `notetaker-history-limit-eligible` and `notetaker-history-limit-active` are on. The limit first hit this account on 2026-12-11.

What Wispr does to a locked meeting:

- The `Meetings` row gets `contentWithheld = 1` and `historyLocked = 1`. `summary`, `notes`, `speakerMap` and `shareSlug` become null, `transcriptReady` becomes 0, and only a short `summaryPreview` is left.
- The source folder `meetings/<id>/` in Wispr's support directory loses `refined.ndjson`, `live.ndjson` and `upload.ogg`.

So once a meeting is older than 30 days, its folder in `~/meetings` is the only full copy. The export must run at least once within 30 days of a meeting, which the nightly routine does. Upgrading to Pro is said to unlock the full history, but whether locked content comes back after an upgrade has not been checked.

What happened on 2026-12-11, before the export skipped withheld meetings: the export overwrote `meeting.json` of 90 meetings with the emptied rows. Their content hash changed because `push_notion.py` takes participants from `speakerMap`, so the push started replacing Notion pages with versions that had no Participants section and no 1:1 tag. Two concurrent pushes also collided and left duplicate pages. The fix was to restore each `meeting.json` from `meeting.prev.json` and push again. The 20 degraded pages were replaced with full versions, and the degraded pages and duplicates were archived and are in Notion's trash. If a meeting ever shows `would be replaced` without a known reason, run `diff meeting.prev.json meeting.json` before pushing.

## Backup to iCloud Drive

```bash
~/.claude/skills/wispr-meeting-sync/scripts/backup_meetings.sh
```

Copies `~/meetings` to `~/Library/Mobile Documents/com~apple~CloudDocs/Backups/meetings/current` with rsync. Nothing is ever deleted from the copy. A file the copy already holds is moved to `Backups/meetings/replaced/<date>/` before a different version overwrites it, so a bad export cannot silently replace the good copy. `.notion-push.lock` and `*.tmp` are skipped.

- Every run lists each meeting folder as `.d..t....` because iCloud changes folder timestamps. That is not a content change. A copied or replaced file shows as `>f`.
- iCloud uploads in the background. `brctl status com.apple.CloudDocs` shows what is still pending.
- iCloud also evicts old files from the disk and keeps them only in the cloud (`ls -lO` shows `dataless`). A process started by a launchd service, such as a routine or an Agamemnon pane, may not download them, so reading one fails with `Resource deadlock avoided`.

To verify the copy, run this. It should print nothing:

```sh
cd ~/Library/Mobile\ Documents/com~apple~CloudDocs/Backups/meetings/current
# Every file: size and modification time
rsync -a -n --itemize-changes --exclude=.notion-push.lock --exclude='*.tmp' ~/meetings/ ./ | grep -v '^\.d'
# Files still on this disk: content
find . -type f ! -flags +dataless -exec sh -c 'for f; do cmp "$HOME/meetings/$f" "$f"; done' _ {} +
```

The content of an evicted file is not compared. Do not add `-c` to the rsync: it reads every file and fails on the evicted ones.

What happened on 2026-12-19: the nightly backup failed with `mmap: Resource deadlock avoided` on a `meeting.json`. Wispr had added an empty `summaryDeletedAt` field, so the export rewrote 63 `meeting.json` files, and iCloud had already evicted the old copies of some of them. rsync reads the old version before it replaces it, also with `--backup` and `--whole-file`. The fix was to have `backup_meetings.sh` move the old version to `replaced/<date>/` first, since a rename does not read the file. A replaced file therefore shows as `>f+++++++` in the output, the same as a new one.

## Nightly routines

The Agamemnon routine `wispr-meeting-sync` on the laptop runs both steps every day at 22:00 Asia/Jakarta:

```sh
zsh -c 'python3 ~/.claude/skills/wispr-meeting-sync/scripts/export_meetings.py && python3 ~/.claude/skills/wispr-meeting-sync/scripts/push_notion.py'
```

- A routine's command runs under `sh`, which reads no zsh startup file, so `NOTION_TOKEN` and the two Notion IDs are missing and the push fails. `zsh -c` reads `~/.zshenv`, which sources them from `~/.zshrc-secrets` and puts the mise shims on PATH.
- `agamemnon routine log wispr-meeting-sync` shows its runs. A failed run appears in Agamemnon's Needs you.
- The setup and the approaches that did not work are in Agamemnon knowledge item `2026-10-14-nightly-wispr-meeting-sync-routine-wispr`.
- "Run now" in Agamemnon while a push is running no longer races it: the second push fails on the lock, and that routine run shows as failed.

The Agamemnon routine `meetings-backup` runs `backup_meetings.sh` every day at 22:30 Asia/Jakarta, after the sync. It was created off, and only the person can turn it on. `agamemnon routine ls` shows whether it is on.

## Reporting

Report meetings whose status is `updated`, `created`, `replaced`, `no transcript yet, will retry`, or `source missing, kept existing files`, plus the size of `~/meetings`. For `withheld by Wispr, kept existing files`, give the count only. If a withheld meeting is less than 30 days old, say so, because it means Wispr changed the limit. Do not read or quote transcript content unless the user asks.

## Tests

```bash
cd ~/.claude/skills/wispr-meeting-sync/scripts && python3 -W ignore test_sync.py
```

Export tests use a fake Wispr directory. Push tests use a local mock of the Notion API. Backup tests run `backup_meetings.sh` with `HOME` set to a temporary directory. They do not cover evicted files, which exist only in a real iCloud Drive folder. Run them after changing any of the scripts.
