import unittest
from .core import Desktop, Element

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.d = Desktop()
        self.retry = Element("retry", "button", "Retry", (0, 0, 100, 30))
        self.d.update([self.retry])

    def test_denied(self):
        self.assertEqual(self.d.click("a", "retry", 1)["reason"], "not_authorized")

    def test_verified(self):
        self.d.authorize_mock()
        self.assertEqual(self.d.click("a", "retry", 1)["status"], "succeeded")
        self.assertEqual(self.d.observe()["elements"][0]["label"], "Connected")
        self.assertEqual(self.d.click("a", "retry", 2)["reason"], "duplicate_command")

    def test_stale(self):
        self.d.authorize_mock()
        self.assertEqual(self.d.click("a", "retry", 0)["reason"], "refresh_required")

    def test_stop(self):
        self.d.authorize_mock()
        self.d.stop()
        self.d.authorize_mock()
        self.assertEqual(self.d.click("a", "retry", 1)["reason"], "not_authorized")

    def test_unchanged(self):
        self.d.update([self.retry])
        self.assertEqual(self.d.revision, 1)

    def test_gap(self):
        for i in range(150):
            self.d.emit("test")
        self.assertTrue(self.d.since(0)["resync_required"])

    def test_unknown(self):
        self.d.authorize_mock()
        self.d.update([Element("other", "button", "Other", (0, 0, 5, 5))])
        self.assertEqual(self.d.click("a", "other", 2)["status"], "unknown")

if __name__ == "__main__":
    unittest.main()
