import io
import json
import sys
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import keeper  # noqa: E402

TODAY = date(2026, 12, 26)


def entry(**kw):
    base = dict(id="x", platform="Example", kind="expiry", quota="free tier",
                expires="2027-01-13", remind_days=14)
    base.update(kw)
    return keeper.Entry(**base)


class EvaluateTests(unittest.TestCase):
    def test_ok_when_far(self):
        v = keeper.evaluate(entry(expires="2027-03-14", remind_days=30), TODAY)
        self.assertEqual(v.status, "ok")
        self.assertFalse(v.needs_issue)

    def test_due_soon_inside_window(self):
        v = keeper.evaluate(entry(), TODAY)  # 18 days left, remind 14 -> ok
        self.assertEqual(v.status, "ok")
        v = keeper.evaluate(entry(), date(2027, 1, 1))  # 12 days left
        self.assertEqual(v.status, "due_soon")
        self.assertTrue(v.needs_issue)

    def test_expired(self):
        v = keeper.evaluate(entry(), date(2027, 1, 20))
        self.assertEqual(v.status, "expired")
        self.assertIn("7 day(s) ago", v.headline)

    def test_keepalive_due(self):
        e = entry(kind="keepalive", expires="", interval_days=10,
                  last_done="2026-12-17", remind_days=2)
        self.assertEqual(keeper.evaluate(e, date(2026, 12, 20)).status, "ok")
        self.assertEqual(keeper.evaluate(e, TODAY).status, "due_soon")  # due 12-27
        self.assertEqual(keeper.evaluate(e, date(2026, 12, 27)).status, "chore_due")
        self.assertEqual(keeper.evaluate(e, date(2026, 12, 30)).status, "chore_due")


class DedupTests(unittest.TestCase):
    def test_create_then_skip_then_update_then_close(self):
        e = entry()
        v1 = keeper.evaluate(e, date(2027, 1, 1))          # due_soon
        [a] = keeper.plan_actions([v1], {})
        self.assertEqual(a["action"], "create")

        state = {"x": {"fingerprint": v1.fingerprint, "issue": 7}}
        [a] = keeper.plan_actions([v1], state)             # unchanged
        self.assertEqual(a["action"], "skip")

        v2 = keeper.evaluate(e, date(2027, 1, 20))         # now expired
        [a] = keeper.plan_actions([v2], state)
        self.assertEqual((a["action"], a["issue"]), ("update", 7))

        e2 = entry(expires="2027-06-01")                   # renewed
        v3 = keeper.evaluate(e2, date(2027, 1, 20))
        [a] = keeper.plan_actions([v3], state)
        self.assertEqual((a["action"], a["issue"]), ("close", 7))

    def test_quota_change_updates(self):
        v1 = keeper.evaluate(entry(quota="$10 credit"), date(2027, 1, 1))
        state = {"x": {"fingerprint": v1.fingerprint, "issue": 3}}
        v2 = keeper.evaluate(entry(quota="$4 credit left"), date(2027, 1, 1))
        [a] = keeper.plan_actions([v2], state)
        self.assertEqual(a["action"], "update")


class RenderTests(unittest.TestCase):
    def test_html_escapes_and_lists(self):
        v = keeper.evaluate(entry(platform="<script>"), date(2027, 1, 1))
        page = keeper.render_html([v], date(2027, 1, 1))
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("Free Quota Keeper", page)

    def test_issue_body_has_marker_no_secrets(self):
        v = keeper.evaluate(entry(), date(2027, 1, 1))
        body = keeper.issue_body(v, date(2027, 1, 1))
        self.assertIn("free-quota-keeper:x", body)


class BoxSnapshotTests(unittest.TestCase):
    def verdicts(self):
        e = entry(note="secret-note-do-not-share")
        return [keeper.evaluate(e, date(2027, 1, 1))]

    def test_snapshot_is_desensitized(self):
        data = keeper.snapshot_dict(self.verdicts(), date(2027, 1, 1))
        blob = json.dumps(data) + keeper.snapshot_markdown(
            self.verdicts(), date(2027, 1, 1))
        self.assertNotIn("secret-note-do-not-share", blob)
        self.assertEqual(data["entries"][0]["platform"], "Example")
        self.assertEqual(data["entries"][0]["status"], "due_soon")
        self.assertIn("Example", blob)

    def test_snapshot_files_named_by_date(self):
        files = keeper.snapshot_files(self.verdicts(), date(2027, 1, 1))
        self.assertEqual([f[0] for f in files],
                         ["free-quota-keeper-2027-01-01.json",
                          "free-quota-keeper-2027-01-01.md"])

    def test_multipart_attributes_before_file(self):
        body = keeper.build_multipart("a.json", "42", b"{}", "application/json",
                                      "BOUNDARY")
        self.assertLess(body.index(b'name="attributes"'),
                        body.index(b'name="file"'))
        self.assertIn(b'"parent": {"id": "42"}', body)
        self.assertTrue(body.endswith(b"--BOUNDARY--\r\n"))

    def test_disabled_by_default_skips(self):
        self.assertFalse(keeper.box_snapshot_enabled({}))
        out = io.StringIO()
        with redirect_stdout(out):
            ran = keeper.maybe_box_snapshot(self.verdicts(), TODAY,
                                            dry_run=True, env={})
        self.assertFalse(ran)
        self.assertEqual(out.getvalue(), "")

    def test_dry_run_prints_snapshot_when_enabled(self):
        out = io.StringIO()
        with redirect_stdout(out):
            ran = keeper.maybe_box_snapshot(
                self.verdicts(), date(2027, 1, 1), dry_run=True,
                env={"FQK_BOX_SNAPSHOT": "1"})
        self.assertTrue(ran)
        self.assertIn("DRY RUN Box upload free-quota-keeper-2027-01-01.json",
                      out.getvalue())
        self.assertIn("nothing sent", out.getvalue())

    def test_upload_uses_gateway_upload_path_and_versions_on_conflict(self):
        calls = []

        class Resp:
            def __init__(self, payload):
                self.payload = payload
            def read(self):
                return json.dumps(self.payload).encode()
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def opener(req, timeout=None):
            calls.append((req.method, req.full_url, req.data))
            if req.full_url.endswith("/upload/files/content"):
                raise urllib.error.HTTPError(
                    req.full_url, 409, "conflict", {},
                    io.BytesIO(json.dumps(
                        {"context_info": {"conflicts": {"id": "99"}}}).encode()))
            return Resp({"entries": [{"id": "99"}]})

        box = keeper.BoxGateway("http://sprite.internal/v1/gateway/box/conn_x",
                                opener=opener)
        file_id = box.upload("a.json", b"{}", "application/json", "42")
        self.assertEqual(file_id, "99")
        self.assertTrue(calls[0][1].endswith("/upload/files/content"))
        self.assertTrue(calls[1][1].endswith("/upload/files/99/content"))
        self.assertNotIn(b"Authorization", calls[0][2] or b"")

    def test_ensure_folder_finds_existing(self):
        class Resp:
            def read(self):
                return json.dumps({"entries": [
                    {"type": "folder", "name": "free-quota-keeper",
                     "id": "123"}]}).encode()
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        box = keeper.BoxGateway("http://x/box/conn", opener=lambda req, timeout=None: Resp())
        self.assertEqual(box.ensure_folder("free-quota-keeper"), "123")


if __name__ == "__main__":
    unittest.main()
