from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import wave

from practiceturn.adapter import LocalAdapter, Suggestion
from practiceturn.script import Script
from practiceturn.server import PACKAGE, make_server
from practiceturn.session import Conflict, Rehearsal


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.script = Script(PACKAGE / "data/show.json")

    def test_pauses_do_not_add_time_and_takes_start_again(self):
        tick = [1000]
        engine = Rehearsal(self.script, LocalAdapter(), clock=lambda: tick[0])
        room = engine.start("jetty", "灯塔员")
        tick[0] = 1300
        engine.apply(room, "pause", {})
        self.assertEqual(engine.suggest(room, "灯还亮吗"), [])
        tick[0] = 3300
        engine.apply(room, "resume", {})
        tick[0] = 3500
        event = engine.apply(room, "confirm", {"line_id": "lamp-in", "reading": "灯还亮吗"})
        self.assertEqual(event["at_ms"], 500)
        engine.apply(room, "restart", {})
        self.assertEqual([take["status"] for take in room["takes"]], ["archived", "active"])
        self.assertEqual(engine.view(room)["completed"], [])
        self.assertEqual(engine.view(room)["available"][0]["id"], "lamp-in")

    def test_adapter_cannot_suggest_a_locked_line(self):
        class NoisyAdapter:
            def suggest(self, reading, lines):
                return [Suggestion("rope-heard", 1, reading), Suggestion("lamp-in", 1, reading)]

        engine = Rehearsal(self.script, NoisyAdapter())
        room = engine.start("jetty", "灯塔员")
        self.assertEqual([row["line_id"] for row in engine.suggest(room, "灯还亮吗")], ["lamp-in"])

    def test_rejects_a_cycle_in_script(self):
        raw = self.script.public
        raw["scenes"][1]["lines"][0]["after"] = ["wave"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycle.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "成环"):
                Script(path)

    def test_ending_declarations_are_validated(self):
        raw = self.script.public
        scene = raw["scenes"][0]

        def reload(mutate):
            copy = json.loads(json.dumps(raw))
            mutate(copy["scenes"][0])
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "ending.json"
                path.write_text(json.dumps(copy), encoding="utf-8")
                return Script(path)

        with self.assertRaisesRegex(ValueError, "两种结尾"):
            reload(lambda row: row.update(endings=[{"id": "solo", "title": "单结尾"}]))

        def add_unused(row):
            row["endings"] = [{"id": "aboard", "title": "上船结尾"},
                              {"id": "unused", "title": "空置结尾"}]
            for line in row["lines"]:
                if line.get("ending") == "ashore":
                    line["ending"] = "aboard"
        with self.assertRaisesRegex(ValueError, "专属台词"):
            reload(add_unused)
        with self.assertRaisesRegex(ValueError, "未声明的结尾"):
            reload(lambda row: row["lines"][6].update(ending="ghost"))
        cross = json.loads(json.dumps(raw))
        jetty = cross["scenes"][0]
        aboard = next(line for line in jetty["lines"] if line["id"] == "aboard-step")
        aboard["after"] = ["ashore-call"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cross-ending.json"
            path.write_text(json.dumps(cross), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "不同结尾"):
                Script(path)

    def test_choice_only_opens_at_the_fork_and_pause_blocks_it(self):
        engine = Rehearsal(self.script, LocalAdapter())
        room = engine.start("jetty", "灯塔员")
        with self.assertRaises(Conflict):
            engine.apply(room, "choose", {"ending": "aboard"})
        engine.apply(room, "confirm", {"line_id": "lamp-in", "reading": "灯还亮吗"})
        engine.apply(room, "partner", {"line_id": "rope-down"})
        engine.apply(room, "partner", {"line_id": "clock-start"})
        engine.apply(room, "confirm", {"line_id": "rope-heard", "reading": "我听见了"})
        engine.apply(room, "confirm", {"line_id": "clock-heard", "reading": "我听见了"})
        engine.apply(room, "partner", {"line_id": "cross"})
        self.assertTrue(engine.ending_open(room))
        engine.apply(room, "pause", {})
        with self.assertRaises(Conflict):
            engine.apply(room, "choose", {"ending": "aboard"})
        engine.apply(room, "resume", {})
        engine.apply(room, "choose", {"ending": "ashore"})
        self.assertEqual(engine.view(room)["ending"], "ashore")
        with self.assertRaises(Conflict):
            engine.apply(room, "choose", {"ending": "aboard"})
        scene = self.script.scene("jetty")
        chosen = [line.id for line in scene.available(
            {event["line_id"] for event in room["takes"][-1]["events"]}, "ashore")]
        self.assertEqual(chosen, ["ashore-call"])


class HttpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.sqlite"
        logging = redirect_stderr(io.StringIO())
        logging.__enter__()
        self.addCleanup(logging.__exit__, None, None, None)
        server = make_server("127.0.0.1", 0, self.db)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        status, self.room = self.call("/api/rooms", {"scene": "jetty", "role": "灯塔员"})
        self.assertEqual(status, 201)
        self.path = "/api/rooms/" + self.room["id"]

    def call(self, path, payload=None, mime="application/json"):
        if isinstance(payload, dict):
            payload = json.dumps(payload).encode()
        request = Request(self.base + path, payload, {"Content-Type": mime})
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            body = response.read()
            if response.headers.get_content_type() == "application/json":
                body = json.loads(body)
            return response.status, body

    def action(self, name, **fields):
        status, result = self.call(self.path + "/" + name, {"revision": self.room["revision"], **fields})
        self.assertEqual(status, 200, result)
        if name == "suggest":
            return result
        self.room = result["room"]
        return result["event"]

    def test_ending_choice_gates_the_two_ways_to_the_shared_closing(self):
        self.assertIn(b"PracticeTurn", self.call("/")[1])
        first = self.action("suggest", reading="灯还亮吗")
        self.assertEqual([(item["line_id"], item["score"]) for item in first], [("lamp-in", 1.0)])
        self.action("confirm", line_id="lamp-in", reading="灯还亮吗")
        self.action("partner", line_id="clock-start")
        self.assertEqual([item["line_id"] for item in self.action("suggest", reading="我听见了")], ["clock-heard"])
        self.action("partner", line_id="rope-down")
        self.assertEqual([item["line_id"] for item in self.action("suggest", reading="我听见了")],
                         ["rope-heard", "clock-heard"])
        self.action("confirm", line_id="clock-heard", reading="我听见了")
        blocked, _ = self.call(self.path + "/partner", {"revision": self.room["revision"], "line_id": "cross"})
        self.assertEqual(blocked, 409)
        self.action("confirm", line_id="rope-heard", reading="我听见了")
        self.action("partner", line_id="cross")
        # 共同开场走完：两种结尾都可选，但未选前分支句与收场都不能接
        self.assertTrue(self.room["ending_open"])
        self.assertIsNone(self.room["ending"])
        self.assertEqual([item["id"] for item in self.room["available"]], [])
        blocked, _ = self.call(self.path + "/partner",
                               {"revision": self.room["revision"], "line_id": "aboard-call"})
        self.assertEqual(blocked, 409)
        blocked, _ = self.call(self.path + "/partner",
                               {"revision": self.room["revision"], "line_id": "last-bell"})
        self.assertEqual(blocked, 409)
        blocked, _ = self.call(self.path + "/choose",
                               {"revision": self.room["revision"], "ending": "unknown"})
        self.assertEqual(blocked, 400)
        # 选定上船结尾：只显示该演法的对手和本角色台词，留岸演法保持锁定
        self.action("choose", ending="aboard")
        self.assertEqual(self.room["ending"], "aboard")
        self.assertFalse(self.room["ending_open"])
        available = {item["id"] for item in self.room["available"]}
        self.assertEqual(available, {"aboard-call"})
        blocked, _ = self.call(self.path + "/partner",
                               {"revision": self.room["revision"], "line_id": "ashore-call"})
        self.assertEqual(blocked, 409)
        # 同一遍不能反悔改选
        blocked, _ = self.call(self.path + "/choose",
                               {"revision": self.room["revision"], "ending": "ashore"})
        self.assertEqual(blocked, 409)
        self.action("partner", line_id="aboard-call")
        self.action("confirm", line_id="aboard-step", reading="我上船了")
        # 共用收场只等已选演法的前置，此时解锁
        self.assertEqual([item["id"] for item in self.room["available"]], ["last-bell"])
        self.action("partner", line_id="last-bell")
        self.assertEqual(self.room["status"], "finished")
        review = self.call(self.path + "/review")[1]
        self.assertEqual(review[0]["ending"], "aboard")
        self.assertEqual([entry["line_id"] for entry in review[0]["entries"]],
                         ["lamp-in", "clock-start", "rope-down", "clock-heard", "rope-heard",
                          "cross", "aboard-call", "aboard-step", "last-bell"])

    def test_a_new_take_can_pick_the_other_ending_and_review_keeps_both(self):
        self.action("confirm", line_id="lamp-in", reading="灯还亮吗")
        self.action("partner", line_id="rope-down")
        self.action("partner", line_id="clock-start")
        self.action("confirm", line_id="rope-heard", reading="我听见了")
        self.action("confirm", line_id="clock-heard", reading="我听见了")
        self.action("partner", line_id="cross")
        self.action("choose", ending="aboard")
        self.action("partner", line_id="aboard-call")
        self.action("confirm", line_id="aboard-step", reading="我上船了")
        self.action("partner", line_id="last-bell")
        self.assertEqual(self.room["status"], "finished")
        # 从场首重演：选择复位，可以改走留岸结尾
        self.action("restart")
        self.assertIsNone(self.room["ending"])
        self.assertFalse(self.room["ending_open"])
        self.action("confirm", line_id="lamp-in", reading="灯还亮吗")
        self.action("partner", line_id="rope-down")
        self.action("partner", line_id="clock-start")
        self.action("confirm", line_id="rope-heard", reading="我听见了")
        self.action("confirm", line_id="clock-heard", reading="我听见了")
        self.action("partner", line_id="cross")
        self.assertTrue(self.room["ending_open"])
        self.action("choose", ending="ashore")
        available = {item["id"] for item in self.room["available"]}
        self.assertEqual(available, {"ashore-call"})
        blocked, _ = self.call(self.path + "/partner",
                               {"revision": self.room["revision"], "line_id": "aboard-call"})
        self.assertEqual(blocked, 409)
        self.action("partner", line_id="ashore-call")
        self.action("confirm", line_id="ashore-wait", reading="我等到天亮")
        self.action("partner", line_id="last-bell")
        self.assertEqual(self.room["status"], "finished")
        review = self.call(self.path + "/review")[1]
        self.assertEqual([take["ending"] for take in review], ["aboard", "ashore"])
        self.assertEqual([entry["line_id"] for entry in review[1]["entries"] if entry["line_id"] in
                          ("ashore-call", "ashore-wait", "last-bell")],
                         ["ashore-call", "ashore-wait", "last-bell"])
        # 纸面复盘页标注这一遍实际选的结尾
        code, sheet = self.call("/api/production/review/" + self.room["id"] + "/sheet",
                                {"number": 2, "title": "二遍", "reviewer": "宁", "note": "换结尾"})
        self.assertEqual(code, 200)
        self.assertIn("ashore".encode(), sheet)

    def test_revised_cues_and_recordings_are_bound_to_events(self):
        actor = self.action("confirm", line_id="lamp-in", reading="灯还亮吗")
        original = self.action("partner", line_id="rope-down")
        original_path = self.path + "/audio/" + original["id"]
        _, original_audio = self.call(original_path)
        with wave.open(io.BytesIO(original_audio)) as sound:
            self.assertEqual(sound.getframerate(), 8000)
            self.assertGreater(sound.getnframes(), 0)
        self.action("hint", line_id="rope-down", hint="松绳")
        self.action("restart")
        self.action("confirm", line_id="lamp-in", reading="灯还亮吗")
        new = self.action("partner", line_id="rope-down")
        self.assertNotEqual(self.call(self.path + "/audio/" + new["id"])[1], original_audio)
        self.assertEqual(self.call(original_path)[1], original_audio)
        actor_audio = self.path + "/audio/" + actor["id"]
        self.assertEqual(self.call(actor_audio, original_audio, "audio/wav")[0], 200)
        self.assertEqual(self.call(actor_audio), (200, original_audio))
        review = self.call(self.path + "/review")[1]
        self.assertEqual([take["status"] for take in review], ["archived", "active"])
        self.assertEqual([take["entries"][1]["hint"] for take in review], ["绳子已经放下了。", "松绳"])
        self.assertEqual(review[0]["entries"][0]["audio"], "recording")
        self.assertIsNone(review[1]["entries"][0]["audio"])
        self.assertEqual(self.call(original_path, original_audio, "audio/wav")[0], 400)

    def test_two_clients_cannot_commit_the_same_rehearsal_revision(self):
        payload = {"line_id": "lamp-in", "reading": "灯还亮吗", "revision": self.room["revision"]}
        with ThreadPoolExecutor(max_workers=2) as clients:
            statuses = sorted(clients.map(lambda _: self.call(self.path + "/confirm", payload)[0], range(2)))
        self.assertEqual(statuses, [200, 409])
        self.assertEqual(len(self.call(self.path + "/review")[1][0]["entries"]), 1)


if __name__ == "__main__":
    unittest.main()
