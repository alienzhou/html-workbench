import contextlib
import importlib.util
import io
import json
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace
from unittest import mock
from html.parser import HTMLParser
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = PROJECT_ROOT / "service" / "server" / "workbench.py"
SPEC = importlib.util.spec_from_file_location("workbench", MODULE_PATH)
workbench = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = workbench
SPEC.loader.exec_module(workbench)


SAMPLE_HTML = """<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="utf-8">
  <link rel="stylesheet" href="styles/site.css">
  <style>.card { color: red; }</style>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="page">
  <main><h1>Hello</h1><img src="images/demo.png"></main>
  <script>window.ready = true</script>
</body>
</html>
"""


class BundleInspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.links = []
        self.bundles = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script":
            self.scripts.append(attributes)
        if tag == "link":
            self.links.append(attributes)
        if attributes.get("data-bundle"):
            self.bundles.append((tag, attributes["data-bundle"]))


class BundleTests(unittest.TestCase):
    def test_frontend_bundle_is_self_contained(self):
        bundle = PROJECT_ROOT / "skill" / "html-workbench" / "assets" / "workbench.html"
        inspector = BundleInspector()
        inspector.feed(bundle.read_text(encoding="utf-8"))
        self.assertTrue(inspector.scripts)
        self.assertEqual(
            [script.get("src") for script in inspector.scripts if script.get("src")],
            [],
        )
        self.assertEqual(
            [link.get("href") for link in inspector.links if link.get("rel") == "stylesheet"],
            [],
        )
        self.assertEqual(sorted(inspector.bundles), [
            ("script", "workbench"),
            ("style", "workbench"),
        ])
        self.assertLess(bundle.stat().st_size, 145_000)

    def test_frontend_exposes_edit_and_preview_modes(self):
        bundle = PROJECT_ROOT / "skill" / "html-workbench" / "assets" / "workbench.html"
        source = bundle.read_text(encoding="utf-8")
        self.assertIn('data-mode="edit"', source)
        self.assertIn('data-mode="preview"', source)
        self.assertIn("'iframe', 'board-preview'", source)
        self.assertIn("board.preview.srcdoc = frameSource(board, board.current)", source)
        self.assertIn("mode !== 'edit'", source)


class ParserTests(unittest.TestCase):
    def test_fixture_contains_realistic_editable_sections(self):
        fixture = (PROJECT_ROOT / "tests" / "fixtures" / "sample.html").read_text(encoding="utf-8")
        document = workbench.parse_source(fixture)
        self.assertIn("class=\"hero", document["bodyHtml"])
        self.assertIn("class=\"bento", document["bodyHtml"])
        self.assertIn("class=\"workflow", document["bodyHtml"])
        self.assertIn("assets/workbench-studio.webp", document["bodyHtml"])
        self.assertGreaterEqual(document["bodyHtml"].count("<section"), 3)
        self.assertIn("<h1", document["bodyHtml"])
        self.assertIn("<img", document["bodyHtml"])

    def test_extracts_document_context(self):
        document = workbench.parse_source(SAMPLE_HTML)
        self.assertEqual(document["htmlAttributes"]["lang"], "zh-CN")
        self.assertEqual(document["bodyAttributes"]["class"], "page")
        self.assertEqual(document["links"], ["styles/site.css"])
        self.assertIn(".card", document["sourceCss"])
        self.assertEqual(document["headScripts"][0]["attributes"]["src"], "https://cdn.tailwindcss.com")
        self.assertNotIn("window.ready", document["bodyHtml"])
        self.assertIn("window.ready", document["bodyScripts"][0])

    def test_requires_complete_document(self):
        with self.assertRaises(workbench.WorkbenchError) as context:
            workbench.parse_source("<div>fragment</div>")
        self.assertEqual(context.exception.code, "INVALID_DOCUMENT")


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.page = self.root / "page.html"
        self.page.write_text(SAMPLE_HTML, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_saves_body_and_override_css_atomically(self):
        current = workbench.read_document(self.page)
        updated = workbench.save_document(self.page, {
            "baseRevision": current["revision"],
            "bodyHtml": "<main><h1>Updated</h1></main>",
            "css": "h1 { color: blue; }",
            "bodyScripts": current["bodyScripts"],
        })
        source = self.page.read_text(encoding="utf-8")
        self.assertIn("<h1>Updated</h1>", source)
        self.assertIn("data-grapesjs-overrides", source)
        self.assertIn("h1 { color: blue; }", source)
        self.assertIn("window.ready = true", source)
        self.assertNotEqual(current["revision"], updated["revision"])

    def test_preserves_inline_event_attributes_stripped_by_grapesjs(self):
        source = """<!doctype html>
<html><head><title>Events</title></head><body>
  <button id="switcher" onclick="switchMode('daemon')">Daemon</button>
  <section data-mode="daemon"><p>Content</p></section>
  <script>function switchMode() {}</script>
</body></html>"""
        self.page.write_text(source, encoding="utf-8")
        current = workbench.read_document(self.page)
        # Simulate GrapesJS serialization: component markup retains the element
        # but silently drops its inline onclick attribute.
        workbench.save_document(self.page, {
            "baseRevision": current["revision"],
            "bodyHtml": """
  <button id=\"switcher\">Daemon</button>
  <section data-mode=\"daemon\"><p>Edited content</p></section>
""",
            "css": "",
            "bodyScripts": current["bodyScripts"],
        })
        saved = self.page.read_text(encoding="utf-8")
        self.assertIn('onclick="switchMode(&#x27;daemon&#x27;)"', saved)
        self.assertIn("Edited content", saved)

    def test_does_not_restore_handler_when_source_element_was_deleted(self):
        source = """<!doctype html>
<html><head><title>Events</title></head><body>
  <button id="removed" onclick="run()">Remove me</button>
</body></html>"""
        self.page.write_text(source, encoding="utf-8")
        current = workbench.read_document(self.page)
        workbench.save_document(self.page, {
            "baseRevision": current["revision"],
            "bodyHtml": "<main>Remaining content</main>",
            "css": "",
        })
        saved = self.page.read_text(encoding="utf-8")
        self.assertNotIn("onclick=", saved)

    def test_rejects_stale_revision(self):
        current = workbench.read_document(self.page)
        self.page.write_text(SAMPLE_HTML.replace("Hello", "External"), encoding="utf-8")
        with self.assertRaises(workbench.WorkbenchError) as context:
            workbench.save_document(self.page, {
                "baseRevision": current["revision"],
                "bodyHtml": "<main>Browser</main>",
                "css": "",
            })
        self.assertEqual(context.exception.code, "REVISION_CONFLICT")
        self.assertIn("External", context.exception.extra["document"]["html"])


class FontMetadataTests(unittest.TestCase):
    def test_reads_family_alias_and_weight_from_font_tables(self):
        strings = b""
        records = b""
        for language, name_id, text in (
            (0x0409, 1, "Sample Sans"),
            (0x0804, 1, "示例字体"),
            (0x0409, 2, "SemiBold"),
        ):
            value = text.encode("utf-16-be")
            records += struct.pack(">HHHHHH", 3, 1, language, name_id, len(value), len(strings))
            strings += value
        names = struct.pack(">HHH", 0, 3, 6 + len(records)) + records + strings
        os2 = struct.pack(">HhH", 0, 0, 600)
        header = struct.pack(">4sHHHH", b"OTTO", 2, 0, 0, 0)
        offset = len(header) + 32
        tables = struct.pack(">4sIII4sIII", b"name", 0, offset, len(names),
                             b"OS/2", 0, offset + len(names), len(os2))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "filename-is-not-the-font-family.otf"
            path.write_bytes(header + tables + names + os2)
            self.assertEqual(workbench.font_faces(path), [
                {"family": "Sample Sans", "aliases": ["示例字体"], "style": "SemiBold", "weight": 600},
            ])


class BatchSaveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.journal = self.root / "journal.json"
        self.pages = [self.root / folder / "index.html" for folder in ("first", "second")]
        for page in self.pages:
            page.parent.mkdir()
            page.write_bytes(SAMPLE_HTML.replace("\n", "\r\n").encode("utf-8"))
        self.before = [page.read_bytes() for page in self.pages]

    def changes(self):
        return [
            {"file": str(page), "baseRevision": workbench.read_document(page)["revision"],
             "html": SAMPLE_HTML.replace("Hello", f"Edit {index}")}
            for index, page in enumerate(self.pages)
        ]

    def test_stale_file_leaves_every_other_file_untouched(self):
        changes = self.changes()
        external = SAMPLE_HTML.replace("Hello", "External")
        self.pages[1].write_text(external, encoding="utf-8")
        with self.assertRaises(workbench.WorkbenchError) as caught:
            workbench.save_batch(self.journal, changes)
        self.assertEqual(caught.exception.code, "REVISION_CONFLICT")
        self.assertEqual(caught.exception.extra["file"], str(self.pages[1]))
        self.assertEqual(self.pages[0].read_bytes(), self.before[0])
        self.assertEqual(self.pages[1].read_text(encoding="utf-8"), external)
        self.assertFalse(self.journal.exists())

    def test_interrupted_batch_is_recovered_from_journal(self):
        original_write = workbench.write_atomic

        def interrupt(target, content):
            if target == self.pages[1]:
                raise KeyboardInterrupt()
            original_write(target, content)

        with mock.patch.object(workbench, "write_atomic", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                workbench.save_batch(self.journal, self.changes())
        self.assertNotEqual(self.pages[0].read_bytes(), self.before[0])
        self.assertEqual(self.pages[1].read_bytes(), self.before[1])
        self.assertTrue(self.journal.exists())
        workbench.recover_batch(self.journal)
        self.assertEqual([page.read_bytes() for page in self.pages], self.before)
        self.assertFalse(self.journal.exists())

    def test_success_returns_revisions_for_both_same_named_files(self):
        changes = self.changes()
        result = workbench.save_batch(self.journal, changes)
        self.assertEqual([item["filePath"] for item in result], list(map(str, self.pages)))
        self.assertEqual([page.read_text(encoding="utf-8") for page in self.pages], [item["html"] for item in changes])
        self.assertFalse(self.journal.exists())

    def test_external_write_during_batch_is_preserved_and_other_file_rolls_back(self):
        original_write = workbench.write_atomic
        external = SAMPLE_HTML.replace("Hello", "External")
        changes = self.changes()

        def concurrent_write(target, content):
            original_write(target, content)
            if target == self.pages[1] and content == changes[1]["html"]:
                target.write_text(external, encoding="utf-8")

        with mock.patch.object(workbench, "write_atomic", side_effect=concurrent_write):
            with self.assertRaises(workbench.WorkbenchError) as caught:
                workbench.save_batch(self.journal, changes)
        self.assertEqual(caught.exception.code, "REVISION_CONFLICT")
        self.assertEqual(self.pages[0].read_bytes(), self.before[0])
        self.assertEqual(self.pages[1].read_text(encoding="utf-8"), external)
        self.assertFalse(self.journal.exists())


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.page = self.root / "page.html"
        self.page.write_text(SAMPLE_HTML, encoding="utf-8")
        self.asset = self.root / "workbench.html"
        self.asset.write_text("<!doctype html><title>Workbench</title>", encoding="utf-8")
        self.vendor = {}
        for name in workbench.VENDOR_ASSETS:
            path = self.root / name
            path.write_bytes(f"test-{name}".encode())
            self.vendor[name] = path
        self.server = workbench.WorkbenchServer(
            ("127.0.0.1", 0), self.asset, self.root, self.vendor,
            log_dir=self.root / "logs", vendor_cache=self.root / "vendor",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def read_json(self, route):
        with urllib.request.urlopen(self.base + route, timeout=2) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_batch_endpoint_saves_revision_checked_source(self):
        target = self.page.resolve()
        change = {"file": str(target), "baseRevision": workbench.read_document(target)["revision"],
                  "html": SAMPLE_HTML.replace("Hello", "Batch")}
        request = urllib.request.Request(self.base + "/api/batch", method="PUT",
                                         data=json.dumps({"changes": [change]}).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=2) as response:
            result = json.load(response)
        self.assertEqual(result["documents"][0]["html"], change["html"])
        self.assertEqual(target.read_text(encoding="utf-8"), change["html"])

    def test_version_history_preserves_current_before_restore_and_rejects_stale_requests(self):
        target = self.page.resolve()
        route = "/api/versions?" + urllib.parse.urlencode({"file": str(target)})
        _, initial = self.read_json(route)
        old_revision = initial["current"]["revision"]
        self.assertEqual(initial["versions"], [])

        updated = SAMPLE_HTML.replace("Hello", "Updated")
        change = {"file": str(target), "baseRevision": old_revision, "html": updated}
        save = urllib.request.Request(self.base + "/api/batch", method="PUT",
                                      data=json.dumps({"changes": [change]}).encode("utf-8"),
                                      headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(save, timeout=2) as response:
            new_revision = json.load(response)["documents"][0]["revision"]

        _, history = self.read_json(route)
        self.assertEqual(history["current"]["revision"], new_revision)
        self.assertEqual([entry["revision"] for entry in history["versions"]], [old_revision])
        _, historical = self.read_json(route + "&revision=" + old_revision)
        self.assertEqual(historical["html"], SAMPLE_HTML)

        def restore(base_revision):
            return urllib.request.Request(self.base + route, method="POST",
                                          data=json.dumps({"baseRevision": base_revision, "revision": old_revision}).encode("utf-8"),
                                          headers={"Content-Type": "application/json"})

        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(restore(old_revision), timeout=2)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(target.read_text(encoding="utf-8"), updated)

        with urllib.request.urlopen(restore(new_revision), timeout=2) as response:
            self.assertEqual(json.load(response)["html"], SAMPLE_HTML)
        self.assertEqual(target.read_text(encoding="utf-8"), SAMPLE_HTML)
        _, restored = self.read_json(route)
        self.assertEqual(restored["current"]["revision"], old_revision)
        self.assertEqual([entry["revision"] for entry in restored["versions"]], [new_revision])

    def test_health_and_document_endpoints(self):
        status, health = self.read_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["service"], workbench.SERVICE_NAME)
        # The host reports these in its diagnostics. A REUSED service leaves it no
        # startup output, so /api/health is the only way it can learn — and show —
        # the directories really in use.
        self.assertEqual(health["logDir"], str(self.root / "logs"))
        self.assertEqual(health["vendorCache"], str(self.root / "vendor"))
        query = urllib.parse.urlencode({"file": str(self.page)})
        status, document = self.read_json(f"/api/document?{query}")
        self.assertEqual(status, 200)
        self.assertEqual(document["fileName"], "page.html")

    def test_serves_file_outside_editor_root(self):
        outside = Path(self.temp.name).parent / "outside-workbench.html"
        outside.write_text(SAMPLE_HTML, encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        query = urllib.parse.urlencode({"file": str(outside)})
        status, document = self.read_json(f"/api/document?{query}")
        self.assertEqual(status, 200)
        self.assertEqual(document["fileName"], "outside-workbench.html")

    def test_serves_vendor_assets_locally(self):
        route = workbench.VENDOR_ASSETS["grapes.min.js"]["route"]
        with urllib.request.urlopen(self.base + route, timeout=2) as response:
            self.assertEqual(response.read(), b"test-grapes.min.js")
            self.assertIn("immutable", response.headers["Cache-Control"])

    def test_lists_nested_html_files_relative_to_working_directory(self):
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "other.HTML").write_text(SAMPLE_HTML, encoding="utf-8")
        (nested / "skip.txt").write_text("no", encoding="utf-8")
        query = urllib.parse.urlencode({"directory": str(self.root)})
        status, result = self.read_json(f"/api/files?{query}")
        self.assertEqual(status, 200)
        self.assertEqual(result["directory"], str(self.root.resolve()))
        self.assertEqual([item["relativePath"] for item in result["files"]], ["nested/other.HTML", "page.html", "workbench.html"])

    def test_preview_adds_an_asset_base_without_changing_source(self):
        query = urllib.parse.urlencode({"file": str(self.page)})
        with urllib.request.urlopen(self.base + f"/api/preview?{query}", timeout=2) as response:
            preview = response.read().decode("utf-8")
        self.assertIn('<base href="/assets/', preview)
        self.assertEqual(self.page.read_text(encoding="utf-8"), SAMPLE_HTML)

    def test_document_asset_base_resolves_parent_relative_resources(self):
        folder = self.root / "子目录"
        folder.mkdir()
        page = folder / "index.html"
        page.write_text(SAMPLE_HTML, encoding="utf-8")
        (self.root / "asset.svg").write_text("<svg/>", encoding="utf-8")
        _, document = self.read_json("/api/document?" + urllib.parse.urlencode({"file": str(page)}))
        resource = urllib.parse.urljoin(document["assetBase"], "../asset.svg")
        with urllib.request.urlopen(self.base + resource, timeout=2) as response:
            self.assertEqual(response.read(), b"<svg/>")

    def test_font_endpoint_returns_a_list(self):
        status, result = self.read_json("/api/fonts")
        self.assertEqual(status, 200)
        self.assertIsInstance(result["fonts"], list)

    def test_failed_request_can_be_correlated_without_logging_query_or_body(self):
        query = urllib.parse.urlencode({"file": str(self.page), "marker": "private-query-marker"})
        request = urllib.request.Request(self.base + f"/api/document?{query}", method="PUT", data=b"private-body-marker")
        with self.assertLogs(workbench.get_logger()) as logs:
            self.read_json("/api/health")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=2)
        error = caught.exception
        self.addCleanup(error.close)
        request_id = error.headers["X-Workbench-Request-Id"]
        self.assertEqual(error.code, 400)
        self.assertRegex(request_id, r"^[a-f0-9]{12}$")
        access = "\n".join(logs.output)
        self.assertIn(f"http_request id={request_id} method=PUT route=/api/document status=400", access)
        self.assertIn("code=INVALID_SAVE", access)
        self.assertNotIn("/api/health", access)
        self.assertNotIn("private-query-marker", access)
        self.assertNotIn("private-body-marker", access)


HEALTHY_PAYLOAD = {
    "service": workbench.SERVICE_NAME,
    "capabilities": list(workbench.SERVICE_CAPABILITIES),
    "serviceDigest": workbench.SERVICE_DIGEST,
    "editorDigest": workbench.hashlib.sha256((PROJECT_ROOT / "skill/html-workbench/assets/workbench.html").read_bytes()).hexdigest(),
}


class OpenCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.page = self.root / "page.html"
        self.page.write_text(SAMPLE_HTML, encoding="utf-8")
        self.args = SimpleNamespace(
            file=str(self.page),
            editor_root=str(self.root),
            port=4317,
            asset=str(PROJECT_ROOT / "skill/html-workbench/assets/workbench.html"),
            vendor_cache=str(self.root / "vendor"),
            log_dir=str(self.root / "logs"),
            wait=0.2,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_open_reuses_healthy_service_without_starting_again(self):
        output = io.StringIO()
        with mock.patch.object(workbench, "health", return_value=HEALTHY_PAYLOAD), \
             mock.patch.object(workbench, "start_detached") as start, \
             contextlib.redirect_stdout(output):
            self.assertEqual(workbench.command_open(self.args, MODULE_PATH), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["reused"])
        self.assertNotIn("pid", payload)
        start.assert_not_called()

    def test_open_starts_service_when_no_healthy_service_exists(self):
        output = io.StringIO()
        with mock.patch.object(workbench, "health", side_effect=[None, HEALTHY_PAYLOAD]), \
             mock.patch.object(workbench, "start_detached", return_value=(12345, self.root / "service.log")) as start, \
             contextlib.redirect_stdout(output):
            self.assertEqual(workbench.command_open(self.args, MODULE_PATH), 0)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["reused"])
        self.assertEqual(payload["pid"], 12345)
        start.assert_called_once()

    # A long-lived service keeps running the code it was started with, but serves
    # HTML/JS from disk on every request. Reusing an old process therefore feeds a
    # NEW frontend to an OLD API, and the missing route answers 501 with an HTML
    # error page that the frontend cannot parse as JSON. These tests pin the gate
    # that makes `open` retire such a process instead of reusing it.
    def test_open_refuses_to_reuse_service_missing_a_capability(self):
        stale = {"service": workbench.SERVICE_NAME, "capabilities": ["grapesjs-canvas", "autosave"]}
        output = io.StringIO()
        with mock.patch.object(workbench, "health", side_effect=[stale, None, HEALTHY_PAYLOAD]), \
             mock.patch.object(workbench, "stop_service", return_value=True) as stop, \
             mock.patch.object(workbench, "start_detached", return_value=(999, self.root / "service.log")) as start, \
             contextlib.redirect_stdout(output):
            self.assertEqual(workbench.command_open(self.args, MODULE_PATH), 0)
        stop.assert_called_once()
        start.assert_called_once()
        self.assertFalse(json.loads(output.getvalue())["reused"])

    def test_matching_schema_replaces_different_editor_but_reuses_identical_bundle(self):
        asset = Path(self.args.asset)
        self.assertTrue(workbench.compatible_editor(HEALTHY_PAYLOAD, asset))
        self.assertFalse(workbench.compatible_editor({**HEALTHY_PAYLOAD, "serviceDigest": "0" * 64}, asset))
        old = {**HEALTHY_PAYLOAD, "editorDigest": "0" * 64}
        with mock.patch.object(workbench, "health", side_effect=[old, None, HEALTHY_PAYLOAD]), \
             mock.patch.object(workbench, "stop_service", return_value=True) as stop, \
             mock.patch.object(workbench, "start_detached", return_value=(999, self.root / "service.log")), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            workbench.command_open(self.args, MODULE_PATH)
        stop.assert_called_once_with(self.args.port)
        self.assertFalse(json.loads(output.getvalue())["reused"])

    def test_open_fails_loudly_when_outdated_service_will_not_stop(self):
        stale = {"service": workbench.SERVICE_NAME, "capabilities": []}
        with mock.patch.object(workbench, "health", return_value=stale), \
             mock.patch.object(workbench, "stop_service", return_value=False), \
             mock.patch.object(workbench, "start_detached") as start:
            with self.assertRaises(workbench.WorkbenchError) as caught:
                workbench.command_open(self.args, MODULE_PATH)
        self.assertEqual(caught.exception.code, "SERVER_OUTDATED")
        start.assert_not_called()

    def test_is_reusable_requires_every_advertised_capability(self):
        self.assertTrue(workbench.is_reusable(HEALTHY_PAYLOAD))
        # A future service may advertise more; that is still compatible.
        self.assertTrue(workbench.is_reusable({"capabilities": list(workbench.SERVICE_CAPABILITIES) + ["future"]}))
        self.assertFalse(workbench.is_reusable({"capabilities": []}))
        self.assertFalse(workbench.is_reusable({}))
        self.assertFalse(workbench.is_reusable(None))


class StopCommandTests(unittest.TestCase):
    """`stop` exists so a caller can recover from PORT_IN_USE.

    The listener is often a process the caller does not own (a leftover from an
    earlier run), so the plugin calls this blindly before spawning. That makes
    "nothing was listening" a SUCCESS, not an error.
    """

    def test_stop_succeeds_when_nothing_listens(self):
        args = SimpleNamespace(port=4318)
        output = io.StringIO()
        with mock.patch.object(workbench, "health", return_value=None), \
             mock.patch.object(workbench, "listeners_on_port", return_value=[]), \
             mock.patch.object(workbench, "stop_service") as stop, \
             contextlib.redirect_stdout(output):
            self.assertEqual(workbench.command_stop(args), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["stopped"])
        stop.assert_not_called()

    def test_stop_retires_a_live_service(self):
        args = SimpleNamespace(port=4318)
        output = io.StringIO()
        with mock.patch.object(workbench, "health", return_value=HEALTHY_PAYLOAD), \
             mock.patch.object(workbench, "stop_service", return_value=True) as stop, \
             contextlib.redirect_stdout(output):
            self.assertEqual(workbench.command_stop(args), 0)
        self.assertTrue(json.loads(output.getvalue())["stopped"])
        stop.assert_called_once_with(4318)

    def test_stop_kills_a_listener_that_fails_health(self):
        # A half-dead process still holds the port, so binding would fail. It must
        # be retired even though `health` cannot reach it.
        args = SimpleNamespace(port=4318)
        output = io.StringIO()
        with mock.patch.object(workbench, "health", return_value=None), \
             mock.patch.object(workbench, "listeners_on_port", return_value=[4242]), \
             mock.patch.object(workbench, "stop_service", return_value=True) as stop, \
             contextlib.redirect_stdout(output):
            self.assertEqual(workbench.command_stop(args), 0)
        self.assertTrue(json.loads(output.getvalue())["stopped"])
        stop.assert_called_once()

    def test_stop_reports_failure_when_the_port_stays_busy(self):
        args = SimpleNamespace(port=4318)
        with mock.patch.object(workbench, "health", return_value=HEALTHY_PAYLOAD), \
             mock.patch.object(workbench, "stop_service", return_value=False):
            with self.assertRaises(workbench.WorkbenchError) as caught:
                workbench.command_stop(args)
        self.assertEqual(caught.exception.code, "SERVER_OUTDATED")


class CrossPlatformProcessTests(unittest.TestCase):
    """The service is dependency-free, including on Windows.

    DSH uses the same `stop` recovery path everywhere, so a Windows port holder
    must be visible and terminable without relying on Unix-only `lsof`/signals.
    """

    def test_windows_listener_parser_reads_netstat_listening_pid(self):
        netstat = """\
  Proto  Local Address          Foreign Address        State           PID
  TCP    127.0.0.1:4317         0.0.0.0:0              LISTENING       9123
  TCP    127.0.0.1:9999         0.0.0.0:0              LISTENING       4567
  TCP    [::]:4317              [::]:0                 LISTENING       9124
  TCP    127.0.0.1:4317         127.0.0.1:55555        ESTABLISHED     9999
"""
        result = SimpleNamespace(stdout=netstat)
        with mock.patch.object(workbench.os, "name", "nt"), \
             mock.patch.object(workbench.subprocess, "run", return_value=result) as run, \
             mock.patch.object(workbench.os, "getpid", return_value=1):
            self.assertEqual(workbench.listeners_on_port(4317), [9123, 9124])
        run.assert_called_once_with(
            ["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, timeout=5,
        )

    def test_windows_terminate_uses_taskkill_for_the_process_tree(self):
        with mock.patch.object(workbench.os, "name", "nt"), \
             mock.patch.object(workbench.subprocess, "run") as run:
            workbench.terminate_process(9123)
        run.assert_called_once_with(
            ["taskkill", "/PID", "9123", "/T", "/F"], capture_output=True, text=True, timeout=5,
        )

    def test_wait_for_port_free_does_not_treat_unhealthy_listener_as_free(self):
        # Regression: health=None only says the service does not answer; it does
        # NOT say TCP bind will work. We must wait for the listener to disappear.
        with mock.patch.object(workbench, "listeners_on_port", side_effect=[[9123], []]), \
             mock.patch.object(workbench.time, "sleep"):
            self.assertTrue(workbench.wait_for_port_free(4317, 1.0))


class FileReferenceTests(unittest.TestCase):
    """Address-bar input accepts native paths and browser-copied file:// URLs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.page = self.root / "含 空格.html"
        self.page.write_text(SAMPLE_HTML, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_decodes_percent_encoded_file_url(self):
        url = self.page.as_uri()
        self.assertIn("%20", url)
        self.assertEqual(workbench.normalize_file_reference(url), str(self.page))
        self.assertEqual(workbench.resolve_html_file(url), self.page.resolve())

    def test_native_path_is_unchanged(self):
        self.assertEqual(workbench.normalize_file_reference(str(self.page)), str(self.page))

    def test_rejects_file_url_with_query_or_hash(self):
        for suffix in ("?version=2", "#section"):
            with self.assertRaises(workbench.WorkbenchError) as caught:
                workbench.normalize_file_reference(self.page.as_uri() + suffix)
            self.assertEqual(caught.exception.code, "INVALID_FILE_URL")

    def test_windows_drive_url_loses_leading_url_slash(self):
        with mock.patch.object(workbench.os, "name", "nt"):
            self.assertEqual(
                workbench.normalize_file_reference("file:///C:/Users/Alice/page.html"),
                "C:/Users/Alice/page.html",
            )

    def test_windows_unc_url_becomes_unc_path(self):
        with mock.patch.object(workbench.os, "name", "nt"):
            self.assertEqual(
                workbench.normalize_file_reference("file://server/share/page.html"),
                "//server/share/page.html",
            )

    def test_default_log_dir_is_fixed_and_user_scoped(self):
        log_dir = workbench.default_log_dir()
        self.assertEqual(log_dir.name, "logs")
        self.assertEqual(log_dir.parent.name, "html-workbench")
        # Same project base as the vendor cache, so everything lives under one dir.
        self.assertEqual(log_dir, workbench.default_vendor_cache().parents[2] / "logs")

    def test_setup_logging_writes_rotating_file(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as cleanup:
            port = 4399
            logger, directory = workbench.setup_logging(tmp, port)
            for handler in list(logger.handlers):
                if isinstance(handler, workbench.RotatingFileHandler):
                    cleanup.callback(handler.close)
                    cleanup.callback(logger.removeHandler, handler)
            logger.info("hello %s", "world")
            # The resolved directory comes back so the host can report where the
            # log really is; asserting the file is INSIDE it states that contract
            # without assuming the requested directory was the one that won.
            log_file = directory / f"workbench-{port}.log"
            self.assertTrue(log_file.is_file(), f"log written to {directory}")
            self.assertIn("hello world", log_file.read_text(encoding="utf-8"))

    def test_serve_failure_before_binding_is_logged_and_reports_the_log_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, str(MODULE_PATH), "serve", "--port", "4399",
                 "--log-dir", tmp, "--asset", str(Path(tmp) / "missing.html")],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stderr)
            log_file = Path(payload["logFile"])
            self.assertEqual(log_file, Path(tmp) / "workbench-4399.log")
            logs = log_file.read_text(encoding="utf-8")
            self.assertIn("service_starting", logs)
            self.assertIn("service_failed code=FILE_NOT_FOUND", logs)
            self.assertIn("FileNotFoundError", logs)

    def test_setup_logging_survives_when_no_directory_is_writable(self):
        # The whole point of the fallback chain is that the service still binds
        # its port. If EVERY candidate refuses writes, losing the file log is
        # acceptable; refusing to start is the bug this replaced.
        with mock.patch.object(workbench, "make_temp_file", side_effect=PermissionError(13, "denied")), \
             mock.patch.object(workbench.Path, "mkdir"):
            logger, directory = workbench.setup_logging("/definitely/not/writable/logs", 4399)

        self.assertEqual(directory, Path("/definitely/not/writable/logs"))
        self.assertFalse(
            any(isinstance(handler, workbench.RotatingFileHandler) for handler in logger.handlers),
            "an unopenable log file must leave no handler behind",
        )
        # And the logger stays usable: a call must not raise.
        logger.info("service continues without a file log")


class BoundedLoggingTests(unittest.TestCase):
    def test_health_preserves_probe_failure_reasons(self):
        failures = []
        with mock.patch.object(workbench.urllib.request, "urlopen", side_effect=TimeoutError("probe timed out")):
            self.assertIsNone(workbench.health(4399, failures=failures))
        self.assertEqual(failures, ["TimeoutError: probe timed out"])
        for content in [b"[]", b"<html>other service</html>", b"x" * (64 * 1024 + 1)]:
            with self.subTest(content=content[:20]), mock.patch.object(workbench.urllib.request, "urlopen") as request:
                request.return_value.__enter__.return_value.read.return_value = content
                failures = []
                self.assertIsNone(workbench.health(4399, failures=failures))
                self.assertTrue(failures)

    def test_utf8_and_oversized_exceptions_stay_within_file_and_backup_limits(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(workbench.BoundedRotatingFileHandler(
            Path(tmp) / "workbench.log", maxBytes=1024, backupCount=2, encoding="utf-8",
        )) as handler:
            logger = workbench.logging.Logger("bounded-test")
            logger.addHandler(handler)
            for _ in range(20):
                try:
                    raise ValueError("错误" * 4000 + "END-OF-ERROR")
                except ValueError:
                    logger.exception("BEGIN-OF-ERROR")
            paths = list(Path(tmp).glob("workbench.log*"))
            self.assertEqual(len(paths), 3)
            for path in paths:
                self.assertLessEqual(path.stat().st_size, 1024)
                text = path.read_text(encoding="utf-8")
                self.assertIn("BEGIN-OF-ERROR", text)
                self.assertIn("END-OF-ERROR", text)
                self.assertIn("[truncated]", text)

    def test_rotation_denied_by_windows_file_lock_backs_off_and_reports_loss(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(workbench.BoundedRotatingFileHandler(
            Path(tmp) / "workbench.log", maxBytes=256, backupCount=2, encoding="utf-8",
        )) as handler:
            logger = workbench.logging.Logger("locked-test")
            logger.addHandler(handler)
            logger.error("x" * 240)
            before = Path(handler.baseFilename).stat().st_size
            with mock.patch.object(handler, "doRollover", side_effect=PermissionError("WinError 32 file in use")) as rotate, \
                 mock.patch.object(workbench, "_logger", logger), contextlib.redirect_stderr(io.StringIO()) as stderr:
                for _ in range(100):
                    logger.error("x" * 240)
                self.assertEqual(rotate.call_count, 1)
                status = workbench.logging_status()
                self.assertEqual(status["droppedRecords"], 100)
                self.assertIn("WinError 32", status["error"])
                self.assertEqual(stderr.getvalue().count("log_write_failed"), 1)
                self.assertEqual(Path(handler.baseFilename).stat().st_size, before)
                handler.retry_at = 0
            logger.error("recovered")
            self.assertIsNone(handler.last_error)


class DetachedStartTests(unittest.TestCase):
    """`open` spawns `serve`; an uncapturable console must not block the spawn."""

    def spawn(self, log_dir):
        spawned = {}

        def fake_popen(command, **kwargs):
            spawned["command"] = command
            spawned.update(kwargs)
            return mock.Mock(pid=4242)

        with mock.patch.object(workbench.subprocess, "Popen", fake_popen):
            pid, log_file = workbench.start_detached(
                Path(__file__), 4399, Path.cwd(), None,
                Path(log_dir) / "vendor", Path(log_dir) / "logs",
            )
        return pid, log_file, spawned

    def test_captures_output_when_a_directory_accepts_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid, log_file, spawned = self.spawn(tmp)

        self.assertEqual(pid, 4242)
        self.assertIsNotNone(log_file)
        self.assertEqual(log_file.name, "html-workbench-4399.log")
        self.assertIn("--log-dir", spawned["command"])
        self.assertIn("--bounded-output", spawned["command"])

    def test_relaunch_bounds_historical_output_and_retains_previous_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "logs"
            logs.mkdir()
            output = logs / "html-workbench-4399.log"
            output.write_bytes(("错误" * workbench.BOOTSTRAP_MAX_BYTES).encode("utf-8") + b"previous failure")
            self.spawn(tmp)
            self.assertEqual(output.stat().st_size, 0)
            previous = logs / "html-workbench-4399.log.1"
            self.assertLessEqual(previous.stat().st_size, workbench.BOOTSTRAP_MAX_BYTES)
            self.assertTrue(previous.read_bytes().endswith(b"previous failure"))
            previous.read_bytes().decode("utf-8")

    def test_bounded_child_reports_unicode_startup_failure_as_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bootstrap.log"
            with output.open("wb") as stream:
                result = subprocess.run(
                    [sys.executable, str(MODULE_PATH), "serve", "--bounded-output", "--port", "4399",
                     "--log-dir", tmp, "--asset", str(Path(tmp) / "中文 路径.html")],
                    stdout=stream, stderr=subprocess.STDOUT, timeout=10,
                )
            self.assertEqual(result.returncode, 1)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["error"], "FILE_NOT_FOUND")
            self.assertIn("中文 路径.html", report["message"])
            self.assertLessEqual(output.stat().st_size, workbench.BOOTSTRAP_MAX_BYTES)

    def test_windows_detached_flags_remain_compatible_with_output_capture(self):
        windows_os = SimpleNamespace(**{**vars(workbench.os), "name": "nt"})
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(workbench, "os", windows_os), \
             mock.patch.object(workbench.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True), \
             mock.patch.object(workbench.subprocess, "DETACHED_PROCESS", 8, create=True):
            _, _, spawned = self.spawn(tmp)
            self.assertEqual(spawned["creationflags"], 520)
            self.assertNotIn("start_new_session", spawned)
            self.assertIn("--bounded-output", spawned["command"])

    def test_combined_output_is_utf8_and_stops_at_its_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bootstrap.log"
            with output.open("wb") as raw:
                stream = workbench.BoundedOutput(raw)
                stream.write("中文 Windows 路径\n")
                stream.write("错误" * workbench.BOOTSTRAP_MAX_BYTES)
                for _ in range(100):
                    stream.write("further output")
                self.assertLessEqual(output.stat().st_size, workbench.BOOTSTRAP_MAX_BYTES)
                text = output.read_bytes().decode("utf-8")
                self.assertIn("中文 Windows 路径", text)
                self.assertIn("[bootstrap output limit reached]", text)
                self.assertNotIn("further output", text)

    def test_starts_without_a_log_when_the_file_cannot_be_opened(self):
        with mock.patch.object(workbench, "make_temp_file", side_effect=PermissionError(13, "denied")), \
             mock.patch.object(workbench.Path, "mkdir"):
            pid, log_file, spawned = self.spawn("/definitely/not/writable")

        self.assertEqual(pid, 4242)
        # No path to report, and the child's output goes nowhere — but it RUNS.
        self.assertIsNone(log_file)
        self.assertEqual(spawned["stdout"], workbench.subprocess.DEVNULL)


class WritableDirectoryTests(unittest.TestCase):
    """Runtime directories must be probed, and a refused probe must fail fast.

    DSH runs the service as a sandboxed child whose restricted token may write
    only the session workspace and a private temp directory: a folder whose DACL
    looks writable to `os.access` (the ambient %TEMP% root on Windows) rejects
    every create with EACCES / WinError 5. `tempfile.mkstemp` misreads that as a
    taken name and retries 10 000 times, which turned a one-second error into a
    service that never became healthy while pinning a CPU core — so these tests
    pin down both the fallback and the fact that nothing retries.

    They stub the file-system calls rather than creating files: a test asserting
    "this directory refuses writes" must not itself need a writable directory.
    """

    def test_make_temp_file_raises_immediately_instead_of_retrying(self):
        attempted = []

        def deny(path, flags, mode=0o777):
            attempted.append(path)
            raise PermissionError(13, "Permission denied", str(path))

        with mock.patch.object(workbench.os, "open", deny):
            with self.assertRaises(PermissionError):
                workbench.make_temp_file(Path("denied-dir"), prefix=".probe.")
        # Exactly one attempt: a retry loop here is the bug being prevented.
        self.assertEqual(len(attempted), 1)

    def test_make_temp_file_retries_only_when_the_name_is_taken(self):
        attempted = []

        def collide_once(path, flags, mode=0o777):
            attempted.append(path)
            if len(attempted) == 1:
                raise FileExistsError(17, "File exists", str(path))
            return 7

        with mock.patch.object(workbench.os, "open", collide_once), \
             mock.patch.object(workbench.os, "close"):
            descriptor, path = workbench.make_temp_file(Path("probe-dir"), prefix=".probe.")

        # The caller owns the descriptor (pick_writable_dir closes it), so the
        # function must hand back the one it opened.
        self.assertEqual(descriptor, 7)
        self.assertEqual(len(attempted), 2)
        self.assertEqual(Path(path).parent, Path("probe-dir"))
        self.assertTrue(Path(path).name.startswith(".probe."))

    def test_pick_writable_dir_skips_a_folder_that_denies_writes(self):
        denied = Path("denied-dir")
        allowed = Path("allowed-dir")

        def probe(directory, prefix, suffix=""):
            if Path(directory) == denied:
                raise PermissionError(13, "Permission denied", str(directory))
            return 8, Path(directory) / ".wb-write-probe.fake"

        with mock.patch.object(workbench, "make_temp_file", probe), \
             mock.patch.object(workbench.Path, "mkdir"), \
             mock.patch.object(workbench.os, "close"):
            self.assertEqual(workbench.pick_writable_dir(denied, allowed), allowed)

    def test_pick_writable_dir_falls_back_to_the_first_candidate(self):
        denied = Path("denied-dir")
        with mock.patch.object(workbench, "make_temp_file", side_effect=PermissionError(13, "denied")), \
             mock.patch.object(workbench.Path, "mkdir"):
            # Nothing is writable: return a deterministic path so the real write
            # raises something the caller can explain.
            self.assertEqual(workbench.pick_writable_dir(denied), denied)

    def test_log_candidates_try_the_request_then_the_workspace(self):
        candidates = workbench.log_candidates("/requested/logs")
        self.assertEqual(candidates[0], Path("/requested/logs"))
        self.assertEqual(candidates[1], workbench.runtime_directory() / "logs")

    def test_denied_system_temp_does_not_block_explicit_log_directory(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as cleanup:
            with mock.patch.object(workbench.tempfile, "gettempdir", side_effect=PermissionError("TEMP denied")):
                logger, directory = workbench.setup_logging(tmp, 4399)
            for handler in list(logger.handlers):
                if isinstance(handler, workbench.RotatingFileHandler):
                    cleanup.callback(handler.close)
                    cleanup.callback(logger.removeHandler, handler)
            self.assertEqual(directory, Path(tmp))
            logger.info("workspace still writable")
            self.assertIn("workspace still writable", (directory / "workbench-4399.log").read_text(encoding="utf-8"))

    def test_vendor_cache_follows_the_log_directory_that_won(self):
        candidates = workbench.vendor_candidates("/requested/vendor", Path("/granted") / workbench.RUNTIME_DIR_NAME / "logs")
        self.assertEqual(candidates[0], Path("/requested/vendor"))
        # Beside the directory that accepted the log, whose parent is proven writable.
        self.assertEqual(candidates[1], Path("/granted") / workbench.RUNTIME_DIR_NAME / "vendor")


class SelfIgnoreTests(unittest.TestCase):
    """The runtime root hides itself from git.

    It normally lands inside the session workspace, which is usually the USER's
    repository — not ours. Starting the service must not dirty their `git status`
    with logs and a re-downloadable cache, and it cannot rely on them having
    added an ignore rule for a directory our plugin chose.
    """

    def test_marks_the_runtime_root_it_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / workbench.RUNTIME_DIR_NAME / "logs"
            chosen = workbench.pick_writable_dir(logs)

            self.assertEqual(chosen, logs)
            # On the ROOT, not the leaf: one marker covers logs/ and vendor/ both.
            marker = Path(tmp) / workbench.RUNTIME_DIR_NAME / ".gitignore"
            self.assertTrue(marker.is_file(), "the runtime root must ignore itself")
            # `*` also excludes the marker itself, so nothing shows up at all.
            self.assertIn("*", marker.read_text(encoding="utf-8").split())
            self.assertFalse((logs / ".gitignore").exists(), "the leaf needs no marker")

    def test_never_marks_a_directory_outside_the_runtime_root(self):
        # `--log-dir .` points straight at a source tree. Writing a `.gitignore`
        # containing `*` there would make git ignore the user's entire project.
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "not-runtime-state"
            workbench.pick_writable_dir(plain)

            self.assertFalse((plain / ".gitignore").exists())
            self.assertFalse((Path(tmp) / ".gitignore").exists())

    def test_keeps_an_existing_marker_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / workbench.RUNTIME_DIR_NAME
            root.mkdir()
            marker = root / ".gitignore"
            marker.write_text("hand-written\n", encoding="utf-8")

            workbench.pick_writable_dir(root / "logs")

            self.assertEqual(marker.read_text(encoding="utf-8"), "hand-written\n")

    def test_an_unwritable_marker_does_not_fail_the_start(self):
        # Losing the ignore rule is cosmetic; the repository-level `.gitignore`
        # still covers our own checkout. Refusing to serve would not be cosmetic.
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / workbench.RUNTIME_DIR_NAME / "logs"
            with mock.patch.object(workbench.Path, "write_text", side_effect=PermissionError(13, "denied")):
                self.assertEqual(workbench.pick_writable_dir(logs), logs)


if __name__ == "__main__":
    unittest.main()
