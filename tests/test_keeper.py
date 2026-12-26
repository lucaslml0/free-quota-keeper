import sys
import unittest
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


if __name__ == "__main__":
    unittest.main()
