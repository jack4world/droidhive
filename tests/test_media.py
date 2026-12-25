"""Pictures and video. The stand-in model here decodes every JPEG it is sent,
so these tests fail if the wrong pixels (or too many of them) reach the model.
Needs ffmpeg; set DROIDHIVE_REQUIRE_MEDIA=1 to fail instead of skip without it."""
import base64
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from droidhive import media
from droidhive.agent import llm as L
from droidhive.extract import InputError, run_extraction
from droidhive.extract import visual as V
from droidhive.extract.task import extract_one
from droidhive.hive import Hive
from droidhive.protocol import HiveError
from droidhive.simcluster import SimCluster
from tests.test_llm import MockModel

HAVE = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
if os.environ.get("DROIDHIVE_REQUIRE_MEDIA") and not HAVE:
    raise RuntimeError("DROIDHIVE_REQUIRE_MEDIA is set but ffmpeg/ffprobe are not installed")
needs_ffmpeg = unittest.skipUnless(HAVE, "ffmpeg not installed")


class LocalHttp:
    """Stands in for the worker's connection: talks to a Hive object directly."""

    def __init__(self, hive):
        self.hive, self.requests = hive, 0

    def post(self, path, body, timeout=None):
        assert path == "/blob"
        self.requests += 1
        return self.hive.blob(body["path"], body.get("offset", 0), body.get("length", media.CHUNK))


class TestFilesForPhones(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.root = os.path.join(self.d, "media")
        os.makedirs(os.path.join(self.root, "sub"))
        self.blob = os.urandom(5 * 1024 * 1024 + 123)
        with open(os.path.join(self.root, "sub", "big.bin"), "wb") as f:
            f.write(self.blob)
        with open(os.path.join(self.d, "secret.txt"), "w") as f:
            f.write("outside")
        self.hive = Hive(media_root=self.root)

    def tearDown(self):
        self.hive.close()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_a_file_arrives_whole_in_pieces(self):
        http, dest = LocalHttp(self.hive), os.path.join(self.d, "copy")
        n = media.fetch("sub/big.bin", dest, http)
        self.assertEqual((n, open(dest, "rb").read()), (len(self.blob), self.blob))
        self.assertEqual(http.requests, 3)                         # 2 MB a piece
        self.assertEqual(len(base64.b64decode(self.hive.blob("sub/big.bin", 0, 10 ** 9)["data"])), 4 * 1024 * 1024)

    def test_nothing_outside_the_media_folder_can_be_fetched(self):
        os.symlink(os.path.join(self.d, "secret.txt"), os.path.join(self.root, "link.jpg"))
        for path in ("../secret.txt", "sub/../../secret.txt", os.path.join(self.d, "secret.txt"), "/etc/hostname",
                     "link.jpg", "", "."):
            with self.assertRaises(HiveError, msg=path) as e:
                self.hive.blob(path)
            self.assertEqual(e.exception.code, "forbidden", path)
        with self.assertRaises(HiveError) as e:
            self.hive.blob("nope.jpg")
        self.assertEqual(e.exception.code, "not_found")
        with self.assertRaises(HiveError) as e:
            self.hive.blob("sub")                                  # a folder is not a file
        self.assertEqual(e.exception.code, "not_found")
        off = Hive()
        with self.assertRaises(HiveError) as e:
            off.blob("sub/big.bin")
        self.assertEqual(e.exception.code, "no_media_root")
        off.close()

    def test_refusals_come_back_as_a_reason_not_a_crash(self):
        http = LocalHttp(self.hive)
        for ref, why in (("../secret.txt", "不在协调器的媒体目录之内"), ("gone.mp4", "没有这个文件")):
            with self.assertRaises(media.MediaError) as e:
                media.fetch(ref, os.path.join(self.d, "x"), http)
            self.assertIn(why, str(e.exception))
        with self.assertRaises(media.MediaError) as e:
            media.fetch("sub/big.bin", os.path.join(self.d, "x"), http, max_bytes=1024 * 1024)
        self.assertIn("上限", str(e.exception))


class TestDownloads(unittest.TestCase):
    def setUp(self):
        test = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                test.hits.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://169.254.169.254/latest/meta-data")
                    self.end_headers()
                    return
                body = b"x" * (3 * 1024 * 1024 if self.path == "/big" else 1000)
                self.send_response(200 if self.path != "/missing" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.hits = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.dest = os.path.join(tempfile.mkdtemp(), "f")
        self.env = dict(os.environ)
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.environ.clear()
        os.environ.update(self.env)

    def test_a_phone_downloads_only_when_allowed_and_never_from_the_home_network(self):
        with self.assertRaises(media.MediaError) as e:
            media.fetch(self.url + "/ok", self.dest, caps=())
        self.assertIn("--allow-net", str(e.exception))
        for url in (self.url + "/ok", "http://192.168.1.1/cam.jpg", "http://localhost/x", "http://[::1]/x",
                    "http://no-such-host.invalid/x"):
            with self.assertRaises(media.MediaError, msg=url) as e:
                media.fetch(url, self.dest, caps=("net",))
            self.assertIn("内网", str(e.exception))
        self.assertEqual(self.hits, [])                            # refused before any request was made

    def test_size_cap_missing_file_and_redirects(self):
        from droidhive.agent import tools
        real, tools._public_host = tools._public_host, lambda host: True     # let the test reach its own server
        try:
            self.assertEqual(media.fetch(self.url + "/ok", self.dest, caps=("net",)), 1000)
            for path, why in (("/big", "上限"), ("/missing", "HTTP 404"), ("/redirect", "HTTP 302")):
                with self.assertRaises(media.MediaError, msg=path) as e:
                    media.fetch(self.url + path, self.dest, caps=("net",), max_bytes=1024 * 1024)
                self.assertIn(why, str(e.exception))
        finally:
            tools._public_host = real
        self.assertEqual(self.hits, ["/ok", "/big", "/missing", "/redirect"])   # the redirect was not followed


class TestWireFormat(unittest.TestCase):
    """What a picture looks like in each provider's request."""

    def setUp(self):
        self.env = dict(os.environ)
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        self.mock = MockModel(answer=lambda b: "{}")
        self.msgs = [{"role": "user", "content": [
            {"type": "image", "media_type": "image/jpeg", "data": "QUJD"}, {"type": "text", "text": "看图"}]},
            {"role": "assistant", "content": "{}"}, {"role": "user", "content": "再想想"}]

    def tearDown(self):
        self.mock.close()
        os.environ.clear()
        os.environ.update(self.env)

    def test_anthropic(self):
        L.Anthropic("m", api_key="k", base=self.mock.url).complete("s", self.msgs)
        body = self.mock.requests[0][2]
        self.assertEqual(body["messages"][0]["content"], [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}},
            {"type": "text", "text": "看图"}])
        self.assertEqual(body["messages"][1:], self.msgs[1:])      # plain text turns are untouched
        os.environ["ANTHROPIC_VERSION"] = "2099-01-01"
        L.Anthropic("m", api_key="k", base=self.mock.url).complete("s", self.msgs)
        self.assertEqual(self.mock.requests[1][1]["anthropic-version"], "2099-01-01")

    def test_openai_compatible(self):
        L.OpenAICompat("m", base=self.mock.url + "/v1", api_key="k").complete("s", self.msgs)
        body = self.mock.requests[0][2]
        self.assertEqual(body["messages"][1]["content"], [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
            {"type": "text", "text": "看图"}])
        self.assertEqual(body["messages"][2:], self.msgs[1:])

    def test_text_only_requests_are_unchanged(self):
        seen = []

        class Rec:
            def complete(self, system, messages, **kw):
                seen.append(messages)
                return {"text": '{"main_color":"红","sequence":"红","pictures":1,"mentions_discount":false}',
                        "tokens_in": 1, "tokens_out": 1}
        extract_one(Rec(), V.VISUAL_SCHEMA, {"text": "只有文字"})
        self.assertIsInstance(seen[0][0]["content"], str)
        part = {"type": "image", "media_type": "image/jpeg", "data": "QUJD"}
        extract_one(Rec(), V.VISUAL_SCHEMA, {"text": "带图"}, images=[part], note="（附有 1 张图片）")
        content = seen[1][0]["content"]
        self.assertEqual(content[0], part)                         # pictures first, then the text
        self.assertTrue(content[1]["text"].endswith("（附有 1 张图片）"))
        self.assertEqual(media.content_text(content), content[1]["text"])
        self.assertEqual(media.content_chars(content), len(content[1]["text"]))


class TestHelpers(unittest.TestCase):
    def test_picture_price(self):
        self.assertEqual(media.visual_tokens(1000, 1000), 1296)    # the provider's own table: 36 x 36 patches
        self.assertEqual(media.visual_tokens(200, 200), 64)
        self.assertEqual(media.visual_tokens(768, 432), 28 * 16)

    def test_switch_off(self):
        env = dict(os.environ)
        try:
            os.environ["DROIDHIVE_NO_MEDIA"] = "1"
            self.assertFalse(media.available())
            with self.assertRaises(media.MediaError):
                media.prepare({"image": "x.jpg"})
        finally:
            os.environ.clear()
            os.environ.update(env)


@needs_ffmpeg
class TestOnTheWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.d, ignore_errors=True)

    def p(self, name):
        return os.path.join(self.d, name)

    def test_pictures_are_shrunk_keeping_their_shape_and_never_enlarged(self):
        for (w, h), want in (((1600, 1200), (768, 576)), ((900, 1600), (432, 768)), ((4000, 3000), (768, 576)),
                             ((200, 100), (200, 100)), ((768, 768), (768, 768))):
            V.draw_image(self.p("a.jpg"), "蓝", w, h)
            jpeg = media.image_jpeg(self.p("a.jpg"))
            self.assertEqual(media.jpeg_size(jpeg), want)
            self.assertEqual(V.name_color(jpeg), "蓝")
            self.assertLess(len(jpeg), 60_000)
        self.assertEqual(media.jpeg_size(media.image_jpeg(self.p("a.jpg"), side=256)), (256, 256))

    def test_common_picture_formats(self):
        made = 0
        for ext in ("jpg", "png", "bmp", "gif", "webp"):
            try:
                V.draw_image(self.p("f." + ext), "绿", 640, 480)
            except RuntimeError:
                continue                                           # this ffmpeg build cannot write that format
            made += 1
            self.assertEqual(V.name_color(media.image_jpeg(self.p("f." + ext))), "绿", ext)
        self.assertGreaterEqual(made, 3)
        V._ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=0xE02020@0.0:s=320x240,format=rgba", "-frames:v", "1",
                   self.p("alpha.png")])                           # fully transparent: must still decode
        self.assertEqual(media.jpeg_size(media.image_jpeg(self.p("alpha.png"))), (320, 240))

    def test_video_frames_are_evenly_spread_and_in_order(self):
        V.draw_video(self.p("v.mp4"), ["红", "绿", "蓝", "黄"])
        for n, want in ((4, "红绿蓝黄"), (8, "红红绿绿蓝蓝黄黄"), (12, "红红红绿绿绿蓝蓝蓝黄黄黄"),
                        (99, "红" * 4 + "绿" * 4 + "蓝" * 4 + "黄" * 4)):       # never more than 16
            frames, info = media.video_frames(self.p("v.mp4"), n)
            self.assertEqual("".join(V.name_color(f) for f in frames), want)
            self.assertEqual(len(frames), min(n, media.MAX_FRAMES))
            self.assertTrue(all(media.jpeg_size(f) == (512, 288) for f in frames))
        self.assertAlmostEqual(info["duration"], 4.0, delta=0.2)
        self.assertEqual((info["width"], info["height"]), (640, 360))

    def test_a_long_video_costs_no_more_than_a_short_one(self):
        import time
        V._ffmpeg(["-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=120", "-c:v", "mpeg4", "-q:v", "8",
                   "-g", "50", self.p("long.mp4")])
        t0 = time.time()
        frames, info = media.video_frames(self.p("long.mp4"), 4)
        took = time.time() - t0
        self.assertEqual(len(frames), 4)
        self.assertAlmostEqual(info["duration"], 120, delta=1)
        self.assertEqual(len({f for f in frames}), 4)              # four different moments
        self.assertLess(took, 20)                                  # seeks, does not decode two minutes of video

    def test_a_still_picture_in_the_video_column_is_one_frame(self):
        V.draw_image(self.p("still.jpg"), "白", 800, 600)
        frames, info = media.video_frames(self.p("still.jpg"), 4)
        self.assertEqual([V.name_color(f) for f in frames], ["白"])

    def test_files_that_are_not_media(self):
        cases = {"empty.jpg": b"", "noise.jpg": os.urandom(5000), "text.mp4": b"hello, this is not a video\n" * 50,
                 "list.mp4": b"#EXTM3U\n#EXTINF:1,\n/etc/hostname\n", "concat.mp4": b"ffconcat version 1.0\nfile /etc/hostname\n",
                 "page.svg": b"<svg xmlns='http://www.w3.org/2000/svg'><image href='file:///etc/hostname'/></svg>",
                 "cut.jpg": None}
        V.draw_image(self.p("whole.jpg"), "红", 800, 600)
        cases["cut.jpg"] = open(self.p("whole.jpg"), "rb").read()[:300]
        for name, data in cases.items():
            with open(self.p(name), "wb") as f:
                f.write(data)
            for fn in (media.image_jpeg, media.video_frames):
                with self.assertRaises(media.MediaError, msg=name) as e:
                    fn(self.p(name))
                self.assertNotIn(self.d, str(e.exception), name)   # no local paths in what gets reported

    def test_prepare_cleans_up_after_itself(self):
        root = os.path.join(self.d, "root")
        os.makedirs(root, exist_ok=True)
        V.draw_image(os.path.join(root, "a.jpg"), "黄", 1000, 500)
        V.draw_video(os.path.join(root, "b.mp4"), ["黑", "白", "黑", "白"])
        hive, scratch = Hive(media_root=root), tempfile.mkdtemp()
        parts, note = media.prepare({"image": "a.jpg", "video": "b.mp4"}, LocalHttp(hive), scratch=scratch, frames=4)
        self.assertEqual([V.name_color(j) for j in media.content_images(parts)], ["黄", "黑", "白", "黑", "白"])
        self.assertIn("1 张图片", note)
        self.assertIn("4 帧", note)
        self.assertIn("4.0 秒", note)
        with self.assertRaises(media.MediaError):
            media.prepare({"image": "a.jpg", "video": "missing.mp4"}, LocalHttp(hive), scratch=scratch)
        self.assertEqual(os.listdir(scratch), [])                  # also after a failure
        hive.close()


@needs_ffmpeg
class TestOnCluster(unittest.TestCase):
    def run_media(self, chaos=0.0, frames=4, runs=1, **kw):
        out = tempfile.mkdtemp()
        rows, expected = V.make_media(os.path.join(out, "media"), frames=frames, **kw)
        good = {k for k, v in expected.items() if isinstance(v, dict)}
        oracle = V.PixelOracle()
        with SimCluster(3, chaos, llm=oracle, slots=2, chaos_interval=0.5, seed=3) as c:
            c.hive.media_root = os.path.join(out, "media")
            for _ in range(runs):        # a batch that phones kept dropping is finished by running again
                results, summary = run_extraction(c.client, rows, V.VISUAL_SCHEMA, out, llm="proxy", chunk=4,
                                                  image_field="image", video_field="video", frames=frames,
                                                  timeout=600)
                if all(r["status"] == "ok" for r in results if r["id"] in good):
                    break
            kills, used = c.kills, summary["run"]["coordinator_tokens_this_run"]
        return rows, expected, results, summary, oracle, kills, out, used

    def test_the_right_pixels_reach_the_model(self):
        rows, expected, results, summary, oracle, kills, out, used = self.run_media()
        for name, passed, detail in V.check(rows, expected, results, summary, oracle):
            self.assertTrue(passed, f"{name}: {detail}")
        st = summary["status"]
        self.assertEqual((st["ok"], st["failed"], st["skipped"]), (22, 5, 1))
        self.assertFalse(summary["run"]["complete"])               # five rows could not be read, and it says so
        self.assertEqual(used, summary["run"]["tokens"])           # pictures are counted in the token bill
        self.assertGreater(used, 21 * 300)
        page = open(os.path.join(out, "results.csv"), encoding="utf-8-sig").read()
        self.assertIn("媒体读取失败", page)
        self.assertNotIn("outside the media folder", json.dumps(results, ensure_ascii=False))

    def test_phones_dying_in_the_middle(self):
        rows, expected, results, summary, oracle, kills, out, used = self.run_media(
            chaos=0.6, images=20, videos=12, runs=4)
        for name, passed, detail in V.check(rows, expected, results, summary, oracle, undisturbed=False):
            self.assertTrue(passed, f"{name}: {detail}")
        self.assertGreater(kills, 0)

    def test_more_frames(self):
        rows, expected, results, summary, oracle, kills, out, used = self.run_media(frames=8, images=2, videos=3)
        by_id = {r["id"]: r for r in results}
        for k in ("v000", "v001", "v002"):
            self.assertEqual((by_id[k]["pictures"], by_id[k]["sequence"]), (8, expected[k]["sequence"]))
        self.assertEqual(by_id["both"]["pictures"], 9)

    def test_a_file_that_turns_up_later_is_picked_up_by_the_next_run(self):
        out = tempfile.mkdtemp()
        root = os.path.join(out, "media")
        os.makedirs(root)
        V.draw_image(os.path.join(root, "a.jpg"), "红")
        rows = [{"id": "a", "text": "", "image": "a.jpg"}, {"id": "b", "text": "", "image": "late.jpg"}]
        oracle = V.PixelOracle()
        with SimCluster(2, llm=oracle, slots=2) as c:
            c.hive.media_root = root
            kw = dict(llm="proxy", image_field="image", timeout=300)
            first, s1 = run_extraction(c.client, rows, V.VISUAL_SCHEMA, out, **kw)
            V.draw_image(os.path.join(root, "late.jpg"), "蓝")
            second, s2 = run_extraction(c.client, rows, V.VISUAL_SCHEMA, out, **kw)
        self.assertEqual([(r["status"], r["main_color"]) for r in first], [("ok", "红"), ("failed", None)])
        self.assertIn("没有这个文件", first[1]["problems"])
        self.assertEqual([(r["status"], r["main_color"], r["problems"]) for r in second],
                         [("ok", "红", None), ("ok", "蓝", None)])
        self.assertEqual((s2["run"]["resumed_texts"], s2["run"]["complete"]), (1, True))
        self.assertEqual(oracle.calls, 2)                          # the first picture was not paid for twice

    def test_command_line_and_a_coordinator_started_with_a_media_folder(self):
        import socket
        import subprocess
        import sys
        import time
        from droidhive.client import Client
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = tempfile.mkdtemp()
        rows, expected = V.make_media(os.path.join(d, "media"), images=3, videos=2)
        with open(os.path.join(d, "in.csv"), "w", encoding="utf-8", newline="") as f:
            f.write("id,caption,pic,clip\n" + "\n".join(
                f"{r['id']},{r['text']},{r['image']},{r['video']}" for r in rows) + "\n")
        with open(os.path.join(d, "schema.json"), "w", encoding="utf-8") as f:
            json.dump(V.VISUAL_SCHEMA, f, ensure_ascii=False)
        oracle = V.PixelOracle()
        with SimCluster(2, llm=oracle, slots=2) as c:
            c.hive.media_root = os.path.join(d, "media")
            env = dict(os.environ, DROIDHIVE_TOKEN=c.token, PYTHONPATH=root_dir, PYTHONIOENCODING="utf-8")
            run = subprocess.run([sys.executable, "-m", "droidhive", "extract", "run", "--coordinator", c.url,
                                  "--input", "in.csv", "--schema", "schema.json", "--text-field", "caption",
                                  "--image-field", "pic", "--video-field", "clip", "--frames", "8", "--out", "out"],
                                 env=env, capture_output=True, text=True, cwd=d)
            est = subprocess.run([sys.executable, "-m", "droidhive", "extract", "estimate", "--input", "in.csv",
                                  "--schema", "schema.json", "--text-field", "caption", "--image-field", "pic",
                                  "--video-field", "clip", "--frames", "8"], env=env, capture_output=True, text=True, cwd=d)
        self.assertEqual(run.returncode, 2, run.stderr[-500:])     # finished, but five rows could not be read
        self.assertIn("NOT COMPLETE", run.stdout)
        got = {r["id"]: r for r in map(json.loads, open(os.path.join(d, "out", "results.jsonl"), encoding="utf-8"))}
        self.assertEqual(got["i000"]["main_color"], expected["i000"]["main_color"])
        self.assertEqual((got["v000"]["pictures"], got["v001"]["pictures"], got["both"]["pictures"]), (8, 8, 9))
        self.assertEqual(got["v000"]["main_color"], expected["v000"]["main_color"])
        self.assertIn("没有这个文件", got["missing"]["problems"])
        self.assertIn("pictures", est.stdout)
        self.assertIn("videos x 8 frames", est.stdout)
        # the real coordinator process, started with --media-root
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        env = dict(os.environ, DROIDHIVE_TOKEN="tok", PYTHONPATH=root_dir)
        p = subprocess.Popen([sys.executable, "-m", "droidhive", "coordinator", "--host", "127.0.0.1", "--port",
                              str(port), "--db", os.path.join(d, "hive.db"), "--media-root", os.path.join(d, "media")],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            client = Client(f"http://127.0.0.1:{port}", "tok")
            for _ in range(300):                         # a loaded machine can take a while to start a process
                try:
                    client.stats()
                    break
                except HiveError:
                    time.sleep(0.1)
            dest = os.path.join(d, "copy.jpg")
            n = media.fetch("img000.jpg", dest, client.http)
            self.assertEqual(open(dest, "rb").read(), open(os.path.join(d, "media", "img000.jpg"), "rb").read())
            self.assertGreater(n, 1000)
            with self.assertRaises(media.MediaError) as e:
                media.fetch("../outside-secret.txt", dest, client.http)
            self.assertIn("不在协调器的媒体目录之内", str(e.exception))
            with self.assertRaises(HiveError) as e:                # and not without the token
                Client(f"http://127.0.0.1:{port}", "wrong").http.post("/blob", {"path": "img000.jpg"})
            self.assertEqual(e.exception.code, "unauthorized")
        finally:
            p.kill()
            p.wait()
        bad = subprocess.run([sys.executable, "-m", "droidhive", "coordinator", "--media-root", os.path.join(d, "nope")],
                             env=env, capture_output=True, text=True)
        self.assertIn("no such folder", bad.stderr)

    def test_the_check_with_a_real_model_separates_plumbing_from_how_well_the_model_did(self):
        class Sloppy(V.PixelOracle):                       # right answers, untidy form, and it miscounts
            def complete(self, system, messages, **kw):
                r = super().complete(system, messages, **kw)
                d = json.loads(r["text"])
                if d["sequence"]:
                    d["sequence"] = " > ".join(c + "色" for c in d["sequence"].split(">"))
                if d["pictures"] == 4:
                    d["pictures"] = 5
                return dict(r, text="好的，结果如下：\n```json\n" + json.dumps(d, ensure_ascii=False) + "\n```")

        class Refuses:                                     # an interface that does not take pictures
            def complete(self, system, messages, **kw):
                if not isinstance(messages[0]["content"], str):
                    raise RuntimeError("LLM HTTP 400: image blocks are not supported")
                return {"text": '{"main_color": null, "sequence": null, "pictures": 0, "mentions_discount": true}',
                        "tokens_in": 5, "tokens_out": 5}

        said = []
        ok, _ = V.media_demo(tempfile.mkdtemp(), real=True, llm=Sloppy(), log=said.append)
        text = "\n".join(said)
        self.assertTrue(ok, text)                          # the plumbing held
        self.assertIn("视频各帧的颜色和先后顺序认对了：8 / 8", text)      # '红色 > 绿色' is still the right order
        self.assertIn("画面张数数对了：15 / 21", text)                 # and the miscount is reported, not hidden
        self.assertIn("应为 4，模型答 5", text)
        said.clear()
        ok, _ = V.media_demo(tempfile.mkdtemp(), real=True, llm=Refuses(), log=said.append)
        text = "\n".join(said)
        self.assertFalse(ok)
        self.assertIn("[失败] 模型接口接受了带图片的请求", text)
        self.assertIn("image blocks are not supported", text)
        env = dict(os.environ)
        try:                                               # no model configured in this terminal: say so
            for k in ("DROIDHIVE_LLM", "DROIDHIVE_MODEL"):
                os.environ.pop(k, None)
            said.clear()
            self.assertEqual(V.media_demo(tempfile.mkdtemp(), real=True, log=said.append), (False, None))
            self.assertIn("没有配置真实模型", said[0])
            os.environ["ANTHROPIC_API_KEY"] = os.environ["OPENAI_API_KEY"] = "secret"
            with SimCluster(1) as c:                       # the pretend phones are not handed the key either
                argv, worker_env = c._worker_cmd(0)
            self.assertNotIn("ANTHROPIC_API_KEY", worker_env)
            self.assertNotIn("OPENAI_API_KEY", worker_env)
        finally:
            os.environ.clear()
            os.environ.update(env)

    def test_no_phone_can_do_it(self):
        env = dict(os.environ)
        os.environ["DROIDHIVE_NO_MEDIA"] = "1"                     # the simulated phones start without ffmpeg
        try:
            with SimCluster(2, llm=V.PixelOracle()) as c:
                os.environ.pop("DROIDHIVE_NO_MEDIA")
                rows = [{"id": "a", "text": "有图", "image": "a.jpg"}]
                with self.assertRaises(InputError) as e:
                    run_extraction(c.client, rows, V.VISUAL_SCHEMA, llm="proxy", image_field="image", timeout=60)
                self.assertIn("ffmpeg", str(e.exception))
                self.assertEqual(c.hive.stats()["jobs"], {})       # nothing was submitted to wait for ever
                with self.assertRaises(InputError) as e:           # a web address needs --allow-net as well
                    run_extraction(c.client, [{"id": "a", "text": "", "image": "https://example.com/a.jpg"}],
                                   V.VISUAL_SCHEMA, llm="proxy", image_field="image", timeout=60)
                self.assertIn("--allow-net", str(e.exception))
                text_only, s = run_extraction(c.client, [{"id": "t", "text": "只有文字", "image": ""}],
                                              V.VISUAL_SCHEMA, llm="proxy", image_field="image", timeout=60)
                self.assertEqual(text_only[0]["status"], "ok")     # rows without media need no ffmpeg
        finally:
            os.environ.clear()
            os.environ.update(env)


if __name__ == "__main__":
    unittest.main()
