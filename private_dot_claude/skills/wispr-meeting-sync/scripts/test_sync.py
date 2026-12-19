#!/usr/bin/env python3
"""Tests for export_meetings.py, push_notion.py and backup_meetings.sh.

Export runs against a fake Wispr support directory. Push runs against a local mock
of the Notion API, so failure paths can be exercised without touching a real workspace.
Backup runs with HOME set to a temporary directory.

  python3 test_sync.py
"""
import fcntl, http.server, importlib.util, json, os, shutil, sqlite3, subprocess, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, env):
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def speaker_map(names):
    people = {f"p{i}": {"name": n} for i, n in names.items()}
    assignments = {str(i): {"consensus": f"p{i}"} for i in names}
    return json.dumps({"people": people, "assignments": assignments})


class FakeWispr:
    COLS = ["id", "title", "createdAt", "isDeleted", "summary", "notes", "speakerMap", "contentWithheld"]

    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, "meetings"))
        self.db = os.path.join(root, "flow.sqlite")
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE Meetings (id TEXT, title TEXT, createdAt TEXT, isDeleted INT, "
                    "summary TEXT, notes TEXT, speakerMap TEXT, contentWithheld INT)")
        con.commit(); con.close()

    def add(self, mid, title, summary="### Topic\n- <@speaker:1> said hi", speakers=None, utterances=3):
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO Meetings VALUES (?,?,?,?,?,?,?,?)",
                    (mid, title, "2026-09-16 03:01:00.000 +00:00", 0, summary, None,
                     speaker_map(speakers) if speakers else None, 0))
        con.commit(); con.close()
        d = os.path.join(self.root, "meetings", mid)
        os.makedirs(d)
        with open(os.path.join(d, "refined.ndjson"), "w") as f:
            for i in range(utterances):
                f.write(json.dumps({"id": i, "timestamp": f"00:0{i}", "text": f"line {i}",
                                    "speaker": {"id": 1 + i % 2, "source": "refined", "name": None}}) + "\n")
        open(os.path.join(d, "upload.ogg"), "wb").write(b"OggS" + b"\0" * 1000)

    def update(self, mid, **cols):
        con = sqlite3.connect(self.db)
        for k, v in cols.items():
            con.execute(f"UPDATE Meetings SET {k}=? WHERE id=?", (v, mid))
        con.commit(); con.close()


def snapshot(folder):
    return {f: (os.stat(os.path.join(folder, f)).st_mtime_ns, open(os.path.join(folder, f), "rb").read())
            for f in os.listdir(folder)}


class ExportTest(unittest.TestCase):
    MID = "d5ce2d5c-0000-4000-8000-000000000001"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.wispr = FakeWispr(os.path.join(self.tmp, "wispr"))
        self.dest = os.path.join(self.tmp, "meetings")
        self.mod = load("export_meetings", {"WISPR_SUPPORT_DIR": self.wispr.root})

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def folder(self):
        [f] = [p for p in os.listdir(self.dest)]
        return os.path.join(self.dest, f)

    def test_second_run_touches_nothing(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        before = snapshot(self.folder())
        time.sleep(0.01)
        [(_, status, changed)] = self.mod.export(self.dest)
        self.assertEqual(status, "unchanged")
        self.assertEqual(changed, [])
        self.assertEqual(snapshot(self.folder()), before)

    def test_speaker_names_arrive_later(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        folder = self.folder()
        self.assertIn("Speaker 1: line 0", open(os.path.join(folder, "transcript.md")).read())
        audio_before = os.stat(os.path.join(folder, "audio.ogg")).st_mtime_ns

        self.wispr.update(self.MID, speakerMap=speaker_map({1: "Husni", 2: "Fajar"}))
        [(_, status, changed)] = self.mod.export(self.dest)

        self.assertEqual(status, "updated")
        self.assertEqual(sorted(changed), ["meeting.json", "summary.md", "transcript.md"])
        transcript = open(os.path.join(folder, "transcript.md")).read()
        self.assertIn("[00:00] Husni: line 0", transcript)
        self.assertIn("[00:01] Fajar: line 1", transcript)
        self.assertNotIn("Speaker", transcript)
        self.assertEqual(open(os.path.join(folder, "summary.md")).read(), "### Topic\n- Husni said hi")
        self.assertEqual(os.stat(os.path.join(folder, "audio.ogg")).st_mtime_ns, audio_before)

    def test_meeting_json_change_keeps_previous_copy(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        folder = self.folder()
        before = open(os.path.join(folder, "meeting.json"), "rb").read()
        self.assertFalse(os.path.exists(os.path.join(folder, "meeting.prev.json")))

        con = sqlite3.connect(self.wispr.db)
        con.execute("ALTER TABLE Meetings ADD COLUMN speakerRoomLabelEdits TEXT")
        con.commit(); con.close()
        [(_, status, changed)] = self.mod.export(self.dest)

        self.assertEqual(status, "updated")
        self.assertEqual(changed, ["meeting.json"])
        self.assertEqual(open(os.path.join(folder, "meeting.prev.json"), "rb").read(), before)
        self.assertIn("speakerRoomLabelEdits", json.load(open(os.path.join(folder, "meeting.json"))))

    def test_title_change_renames_folder_and_keeps_state(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        open(os.path.join(self.folder(), "notion.json"), "w").write('{"page_id": "x"}')

        self.wispr.update(self.MID, title="Renamed Standup")
        self.mod.export(self.dest)

        self.assertEqual(os.listdir(self.dest), ["2026-09-16_renamed-standup_d5ce2d5c"])
        self.assertEqual(json.load(open(os.path.join(self.folder(), "notion.json"))), {"page_id": "x"})

    def test_missing_source_keeps_existing_files(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        before = open(os.path.join(self.folder(), "transcript.md"), "rb").read()

        shutil.rmtree(os.path.join(self.wispr.root, "meetings", self.MID))
        [(_, status, _)] = self.mod.export(self.dest)

        self.assertEqual(status, "source missing, kept existing files")
        self.assertEqual(open(os.path.join(self.folder(), "transcript.md"), "rb").read(), before)
        self.assertTrue(os.path.exists(os.path.join(self.folder(), "audio.ogg")))

    def test_withheld_meeting_is_left_alone(self):
        self.wispr.add(self.MID, "Daily Standup", speakers={1: "Husni", 2: "Fajar"})
        self.mod.export(self.dest)
        before = snapshot(self.folder())

        self.wispr.update(self.MID, contentWithheld=1, summary=None, speakerMap=None, title=None)
        src = os.path.join(self.wispr.root, "meetings", self.MID)
        open(os.path.join(src, "refined.ndjson"), "w").close()
        os.remove(os.path.join(src, "upload.ogg"))
        [(_, status, changed)] = self.mod.export(self.dest)

        self.assertEqual(status, "withheld by Wispr, kept existing files")
        self.assertEqual(changed, [])
        self.assertEqual(snapshot(self.folder()), before)

    def test_deleted_meeting_is_left_alone(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        before = snapshot(self.folder())
        self.wispr.update(self.MID, isDeleted=1)
        self.assertEqual(self.mod.export(self.dest), [])
        self.assertEqual(snapshot(self.folder()), before)

    def test_no_temp_files_left(self):
        self.wispr.add(self.MID, "Daily Standup")
        self.mod.export(self.dest)
        self.wispr.update(self.MID, speakerMap=speaker_map({1: "Husni"}))
        self.mod.export(self.dest)
        self.assertEqual([f for f in os.listdir(self.folder()) if f.endswith(".tmp")], [])


class MockNotion:
    """Just enough of the Notion API: pages, block children, archive, database query."""

    def __init__(self):
        self.pages, self.blocks, self.requests = {}, {}, []
        self.fail_append_call = None   # fail the Nth children append (1-based)
        self.drop_blocks = False       # silently lose a block on create
        self.db_titles = []            # extra live pages, e.g. Tactiq titles
        self._appends = 0
        self._n = 0
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                mock.requests.append((method, self.path))
                code, out = mock.route(method, self.path, body)
                self.reply(code, out)

            def do_GET(self): self.handle_any("GET")
            def do_POST(self): self.handle_any("POST")
            def do_PATCH(self): self.handle_any("PATCH")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"

    def route(self, method, path, body):
        path = path.split("?")[0]
        if method == "POST" and path.endswith("/query"):
            results = [{"id": pid, "properties": {"Meeting": {"title": [{"plain_text": t}]}}}
                       for pid, t in self.db_titles]
            return 200, {"results": results, "has_more": False}
        if method == "POST" and path == "/v1/pages":
            self._n += 1
            pid = f"page-{self._n}"
            kids = body.get("children", [])
            if self.drop_blocks:
                kids = kids[:-1]
            self.pages[pid] = {"archived": False, "properties": body["properties"]}
            self.blocks[pid] = list(kids)
            return 200, {"id": pid, "url": f"https://notion.test/{pid}"}
        if method == "PATCH" and path.startswith("/v1/blocks/"):
            pid = path.split("/")[3]
            self._appends += 1
            if self._appends == self.fail_append_call:
                return 400, {"message": "injected failure"}
            self.blocks[pid] += body["children"]
            return 200, {}
        if method == "GET" and path.startswith("/v1/blocks/"):
            pid = path.split("/")[3]
            return 200, {"results": self.blocks[pid], "has_more": False}
        if method == "PATCH" and path.startswith("/v1/pages/"):
            pid = path.split("/")[3]
            self.pages[pid]["archived"] = body["archived"]
            return 200, {}
        return 404, {"message": f"unmocked {method} {path}"}

    def live(self):
        return [p for p, v in self.pages.items() if not v["archived"]]


class PushTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.notion = MockNotion()
        self.mod = load("push_notion", {"NOTION_API_BASE": self.notion.base,
                                        "NOTION_TOKEN": "test", "NOTION_THROTTLE": "0",
                                        "NOTION_MEETINGS_DB_ID": "test-db", "NOTION_OWNER_ID": "test-owner"})
        self.folder = os.path.join(self.tmp, "2026-09-16_standup_d5ce2d5c")
        self.write_meeting(utterances=250)

    def tearDown(self):
        self.notion.server.shutdown()
        shutil.rmtree(self.tmp)

    def write_meeting(self, utterances, speaker="Speaker 1"):
        os.makedirs(self.folder, exist_ok=True)
        json.dump({"id": "d5ce2d5c", "title": "Daily Standup", "createdAt": "2026-09-16 03:01:00.000 +00:00",
                   "speakerMap": None}, open(os.path.join(self.folder, "meeting.json"), "w"))
        open(os.path.join(self.folder, "summary.md"), "w").write("### Topic\n- point")
        lines = [f"[00:{i:02d}] {speaker}: line {i}" for i in range(utterances)]
        open(os.path.join(self.folder, "transcript.md"), "w").write("# Daily Standup\n\n" + "\n".join(lines))

    def state(self):
        return json.load(open(os.path.join(self.folder, "notion.json")))

    def expected_blocks(self, utterances):
        return 1 + 2 + 1 + utterances   # Summary heading, 2 summary blocks, Transcript heading, lines

    def test_create_then_unchanged_sends_nothing(self):
        [(_, status, _)] = self.mod.push(self.tmp)
        self.assertTrue(status.startswith("created"))
        pid = self.state()["page_id"]
        self.assertEqual(len(self.notion.blocks[pid]), self.expected_blocks(250))

        self.notion.requests.clear()
        [(_, status, _)] = self.mod.push(self.tmp)
        self.assertEqual(status, "unchanged")
        self.assertEqual(self.notion.requests, [])

    def test_change_replaces_page_and_archives_old(self):
        self.mod.push(self.tmp)
        old = self.state()["page_id"]

        self.write_meeting(utterances=250, speaker="Husni")
        [(_, status, _)] = self.mod.push(self.tmp)

        new = self.state()["page_id"]
        self.assertTrue(status.startswith("replaced"))
        self.assertNotEqual(old, new)
        self.assertTrue(self.notion.pages[old]["archived"])
        self.assertEqual(self.notion.live(), [new])
        self.assertIn("Husni", json.dumps(self.notion.blocks[new]))
        self.assertEqual(len(self.notion.blocks[new]), self.expected_blocks(250))

    def test_failure_mid_replace_keeps_old_page_and_state(self):
        self.mod.push(self.tmp)
        old_state = self.state()
        self.write_meeting(utterances=250, speaker="Husni")
        self.notion._appends = 0
        self.notion.fail_append_call = 2

        with self.assertRaises(self.mod.NotionError):
            self.mod.push(self.tmp)

        self.assertEqual(self.state(), old_state)
        self.assertFalse(self.notion.pages[old_state["page_id"]]["archived"])
        self.assertEqual(self.notion.live(), [old_state["page_id"]])

    def test_block_count_mismatch_is_caught(self):
        self.notion.drop_blocks = True
        with self.assertRaises(self.mod.NotionError):
            self.mod.push(self.tmp)
        self.assertFalse(os.path.exists(os.path.join(self.folder, "notion.json")))
        self.assertEqual(self.notion.live(), [])

    def test_tactiq_duplicate_is_skipped(self):
        self.notion.db_titles = [("tactiq-page", "@September 16, 2026 10:03 AM")]
        [(_, status, _)] = self.mod.push(self.tmp)
        self.assertEqual(status, "skipped, captured by Tactiq")
        self.assertEqual(self.notion.pages, {})
        self.assertEqual(self.state(), {"skipped": "already_in_notion", "page_id": "tactiq-page"})

    def hold_lock(self):
        lock = open(os.path.join(self.tmp, self.mod.LOCK_FILE), "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lock.close)

    def test_concurrent_push_is_refused(self):
        self.hold_lock()
        with self.assertRaises(self.mod.AlreadyRunning):
            self.mod.push(self.tmp)
        self.assertEqual(self.notion.requests, [])
        self.assertFalse(os.path.exists(os.path.join(self.folder, "notion.json")))

        [(_, status, _)] = self.mod.push(self.tmp, dry_run=True)
        self.assertTrue(status.startswith("would be created"))

    def test_lock_is_released_after_a_failed_run(self):
        self.notion.drop_blocks = True
        with self.assertRaises(self.mod.NotionError):
            self.mod.push(self.tmp)
        self.notion.drop_blocks = False
        [(_, status, _)] = self.mod.push(self.tmp)
        self.assertTrue(status.startswith("created"))


class BackupTest(unittest.TestCase):
    MEETING = "2026-09-16_standup_d5ce2d5c"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src = os.path.join(self.tmp, "meetings")
        self.dst = os.path.join(self.tmp, "Library/Mobile Documents/com~apple~CloudDocs/Backups/meetings")

    def write(self, name, text):
        path = os.path.join(self.src, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def backup(self):
        """Run the script and return the dates it ran on: two if it crossed midnight."""
        days = [time.strftime("%Y-%m-%d")]
        run = subprocess.run([os.path.join(HERE, "backup_meetings.sh")], capture_output=True, text=True,
                             env={**os.environ, "HOME": self.tmp})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return days + [time.strftime("%Y-%m-%d")]

    def tree(self, root):
        files = {}
        for folder, _, names in os.walk(root):
            for name in names:
                path = os.path.join(folder, name)
                with open(path) as f:
                    files[os.path.relpath(path, root)] = f.read()
        return files

    def current(self):
        return self.tree(os.path.join(self.dst, "current"))

    def replaced(self, days):
        [day] = os.listdir(os.path.join(self.dst, "replaced"))
        self.assertIn(day, days)
        return self.tree(os.path.join(self.dst, "replaced", day))

    def test_changed_file_moves_to_replaced(self):
        name = f"{self.MEETING}/meeting.json"
        self.write(name, "old")
        self.write(f"{self.MEETING}/summary.md", "same")
        self.backup()
        self.write(name, "new version")
        days = self.backup()

        self.assertEqual(self.replaced(days), {name: "old"})
        self.assertEqual(self.current(), {name: "new version", f"{self.MEETING}/summary.md": "same"})

    def test_new_file_is_copied_and_replaces_nothing(self):
        self.write(f"{self.MEETING}/meeting.json", "one")
        self.backup()
        self.write(f"{self.MEETING}/summary.md", "two")
        self.write("2026-09-17_retro_aaaaaaaa/meeting.json", "three")
        self.backup()

        self.assertEqual(self.current(), {f"{self.MEETING}/meeting.json": "one",
                                          f"{self.MEETING}/summary.md": "two",
                                          "2026-09-17_retro_aaaaaaaa/meeting.json": "three"})
        self.assertFalse(os.path.exists(os.path.join(self.dst, "replaced")))

    def check_names(self, changed, added):
        self.write(changed, "old")
        self.backup()
        self.write(changed, "new version")
        self.write(added, "added")
        days = self.backup()

        self.assertEqual(self.replaced(days), {changed: "old"})
        self.assertEqual(self.current(), {changed: "new version", added: "added"})

    def test_names_with_spaces(self):
        self.check_names("2026-09-16 daily  standup/my  notes .md", "2026-09-16 daily  standup/ new file.md")

    def test_names_with_non_ascii_characters(self):
        self.check_names("2026-09-16_café/rapat – satu.md", "2026-09-16_café/会議.md")


if __name__ == "__main__":
    unittest.main(verbosity=2)
