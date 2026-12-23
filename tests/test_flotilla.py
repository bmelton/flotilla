"""Pure-function tests. Run: python3 -m unittest discover tests"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import flotilla as f  # noqa: E402


class Urls(unittest.TestCase):
    def test_default_url(self):
        self.assertEqual(f.default_url("sv08.local", "moonraker"), "http://sv08.local/webcam/?action=stream")
        self.assertEqual(f.default_url("https://q2.lan:7125/", ""), "https://q2.lan:7125/webcam/?action=stream")
        self.assertEqual(f.default_url("cc.lan", "ElegooLink"), "http://cc.lan:3031/video")
        self.assertEqual(f.default_url("", "moonraker"), "")

    def test_candidate_urls_fallback(self):
        urls = f.candidate_urls("u1.lan", "moonraker")
        self.assertEqual(urls[0], "http://u1.lan/webcam/?action=stream")
        self.assertIn("http://u1.lan/webcam/stream.mjpg", urls)  # Snapmaker U1 mod (#5)
        self.assertEqual(f.candidate_urls("cc.lan", "elegoolink"), ["http://cc.lan:3031/video"])
        self.assertTrue(f.is_elegoo_stream(f.default_url("cc.lan", "ElegooLink")))
        self.assertFalse(f.is_elegoo_stream("http://u1.lan/webcam/stream.mjpg") or f.is_elegoo_stream(None))
        t = f.tiles([{"name": "U1", "print_host": "u1.lan", "host_type": "moonraker"},
                     {"name": "Q2", "print_host": "b", "host_type": ""}], {"Q2": "http://relay/x"})
        self.assertEqual(t[0]["alts"], urls[1:])
        self.assertEqual(t[1]["alts"], [])  # explicit config: no guessing
        page = f.page_html(t)
        self.assertIn("stream.mjpg", page)
        self.assertIn("REFRESH_MS", page)  # #6: <img> live tiles re-request every 15 min
        self.assertIn("createImageBitmap", page)  # #9: canvas path, no multipart <img> port leak
        self.assertNotIn("<img src=", page)  # JS decides when a tile opens its stream

    def test_send_defined_before_first_start(self):  # a bambu:// tile calls send() inside start(); the other order killed the page script
        self.assertLess(f._JS.index("const send="), f._JS.index("tiles.forEach(start)"))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_js_parses(self):
        p = pathlib.Path(tempfile.mkdtemp()) / "page.js"
        p.write_text("const orca={postMessage(){}};\n" + f._JS)
        subprocess.run(["node", "--check", str(p)], check=True)


class Printers(unittest.TestCase):
    def test_dedupe_and_tiles(self):
        d = f.dedupe([{"name": "SV08 - Copy", "print_host": "a", "host_type": ""}, {"name": "SV08", "print_host": "a", "host_type": ""},
                      {"name": "sys", "print_host": "", "host_type": ""}, {"name": "Q2", "print_host": "b", "host_type": ""}])
        self.assertEqual([p["name"] for p in d], ["Q2", "SV08"])
        t = f.tiles([{"name": "Q2", "print_host": "b", "host_type": ""}], {"Q2": "http://relay/x"})
        self.assertEqual(t[0]["url"], "http://relay/x")
        page = f.page_html(t)
        for needle in ("Q2", "data-host='b'", "⚠ E-Stop", "class='row confirm'", "id='ar'"):
            self.assertIn(needle, page)
        self.assertIn("Q2", f.config_html(d))

    def test_list_row(self):  # #4
        row = f._row_html({"name": "Big <one>", "host": "sv08.lan", "model": "Sovol SV08"})
        self.assertIn("Sovol SV08 · sv08.lan", row)
        self.assertIn("Big &lt;one&gt;", row)
        cam = f._row_html({"name": "A1", "host": "bambu://SECRET@1.2.3.4", "camera": True})
        self.assertNotIn("SECRET", cam)


class Status(unittest.TestCase):
    def test_moonraker(self):
        sm = f.summarize({"status": {"print_stats": {"state": "printing", "filename": "a.gcode", "print_duration": 600},
                                     "display_status": {"progress": 0.25}, "extruder": {"temperature": 210.4, "target": 210},
                                     "heater_bed": {"temperature": 59.6, "target": 60}}})
        self.assertEqual((sm["progress"], sm["remaining"], sm["nozzle"]), (25, 1800, [210, 210]))
        self.assertIsNone(f.summarize({"status": {}})["remaining"])
        self.assertIsNone(sm["chamber"])
        ch = f.summarize({"status": {"heater_generic chamber": {}, "temperature_sensor chamber": {"temperature": 41.6}}})
        self.assertEqual(ch["chamber"], [42, 0])
        self.assertNotIn(" ", f._QUERY)

    def test_sdcp(self):
        ss = f.summarize_sdcp({"PrintInfo": {"Status": 13, "CurrentTicks": 2615.4, "TotalTicks": 10314, "Filename": "x.gcode", "Progress": 20},
                               "TempOfNozzle": 234.85, "TempTargetNozzle": 235, "TempOfHotbed": 80.1, "TempTargetHotbed": 80})
        self.assertEqual((ss["state"], ss["remaining"], ss["nozzle"]), ("printing", 7698, [235, 235]))
        self.assertEqual(f.summarize_sdcp({"PrintInfo": {"Status": 6}})["state"], "paused")
        self.assertIsNone(ss["chamber"])
        self.assertEqual(f.summarize_sdcp({"TempOfBox": 38.7, "TempTargetBox": 0})["chamber"], [39, 0])


class Log(unittest.TestCase):
    def test_jsonl_with_printer_context(self):
        d = pathlib.Path(tempfile.mkdtemp())
        old = f.log_path
        f.log_path = lambda: d / "flotilla.log"
        try:
            f._names["h"] = "P"; f._firmware["h"] = "fw1"
            f.log("status", "h", cmd="status", state="printing"); f.log("plugin_loaded", python="3")
            lines = [json.loads(l) for l in f.log_path().read_text().splitlines()]
        finally:
            f.log_path = old
        self.assertEqual((lines[0]["printer"], lines[0]["firmware"], lines[1]["event"]), ("P", "fw1", "plugin_loaded"))


class Snapshot(unittest.TestCase):
    def test_first_frame_from_mjpeg(self):
        import io
        body = b"--foo\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8junk\xff\xd9\r\n--foo\r\n\xff\xd8more\xff\xd9"
        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass
        orig = f.urllib.request.urlopen
        f.urllib.request.urlopen = lambda url, timeout=0: (_ for _ in ()).throw(OSError("down")) if "bad" in url else R(body)
        try:
            self.assertEqual(f.snapshot(["http://bad/", "http://ok/"]), ("http://ok/", b"\xff\xd8junk\xff\xd9"))
            with self.assertRaises(OSError):
                f.snapshot(["http://bad/"])
        finally:
            f.urllib.request.urlopen = orig


class Cameras(unittest.TestCase):
    RELAY = "http://127.0.0.1:1984/api/stream.mjpeg?src=x2d"

    def test_host_with_query_is_used_verbatim(self):  # #17
        self.assertEqual(f.candidate_urls(self.RELAY, "moonraker"), [self.RELAY])
        self.assertEqual(f.candidate_urls("http://h/printer1", "")[0], "http://h/printer1/webcam/?action=stream")  # subpath hosts unchanged

    def test_old_config_gives_the_same_tiles(self):  # a 0.3.2 config has no _cameras key
        printers = [{"name": "Q2", "print_host": "b", "host_type": ""}]
        self.assertEqual(f.tiles(printers, {"Q2": "http://relay/x"}),
                         [{"name": "Q2", "host": "b", "url": "http://relay/x", "alts": [], "model": ""}])

    def test_extra_cameras(self):  # #19, #20
        cfg = {f._CAMERAS: f"X2D = {self.RELAY}\n\nno url here\n = http://nameless/\n"}
        self.assertEqual(f.cameras(cfg), [{"name": "X2D", "url": self.RELAY}])
        t = f.tiles([{"name": "Q2", "print_host": "b", "host_type": ""}], cfg)
        self.assertEqual(t[1], {"name": "X2D", "host": self.RELAY, "url": self.RELAY, "alts": [], "camera": True})
        cam, printer = f.page_html(t[1:]), f.page_html(t[:1])
        self.assertIn("data-camera='1'", cam)
        self.assertIn("camera only", cam)
        self.assertNotIn("E-Stop", cam)  # nothing to control
        self.assertIn("E-Stop", printer)
        self.assertNotIn("data-camera", printer)
        self.assertIn("t.dataset.camera", f._JS)  # status polls skip camera tiles
        self.assertIn(f'name="{f._CAMERAS}"', f.config_html([]))


class Bambu(unittest.TestCase):
    def test_frame_parser(self):
        import io, struct
        jpg = b"\xff\xd8body\xff\xd9"
        read = io.BytesIO(struct.pack("<IIII", len(jpg), 0, 1, 0) + jpg + b"next").read
        self.assertEqual(f.bambu_read_frame(read), jpg)
        with self.assertRaises(ValueError):
            f.bambu_read_frame(io.BytesIO(struct.pack("<IIII", 4, 0, 0, 0) + b"nope").read)

    def test_access_code_kept_out_of_log(self):
        d = pathlib.Path(tempfile.mkdtemp())
        old = f.log_path
        f.log_path = lambda: d / "flotilla.log"
        try:
            f.log("snap_failed", "bambu://12345678@10.0.0.5", url="bambu://12345678@10.0.0.5")
            text = f.log_path().read_text()
        finally:
            f.log_path = old
        self.assertNotIn("12345678", text)
        self.assertIn("bambu://***@10.0.0.5", text)


if __name__ == "__main__":
    unittest.main()
