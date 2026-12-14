"""Unit tests for the pure logic in bds_release_watch (no network)."""

import unittest
from typing import Any

import bds_release_watch as w


class FakeNotifier:
    """Records messages; can be told to fail."""

    def __init__(self, ok: bool = True) -> None:
        """Set whether send() succeeds."""
        self.ok = ok
        self.sent: list[str] = []

    def send(self, text: str) -> bool:
        """Record the message and return the configured result."""
        self.sent.append(text)
        return self.ok


class FakeIssues:
    """In-memory stand-in for w.Issues."""

    def __init__(self, fail_close: bool = False) -> None:
        """Start empty; optionally make close() fail."""
        self.created: list[str] = []
        self.closed: list[int] = []
        self.fail_close = fail_close

    def create(self, title: str, body: str) -> dict[str, Any]:
        """Record and return a bot-authored open issue."""
        self.created.append(title)
        return {"number": len(self.created), "title": title, "state": "open",
                "user": {"login": w.BOT_LOGIN}}

    def close(self, number: int, comment: str) -> None:
        """Record the close, or raise if configured to fail."""
        if self.fail_close:
            raise OSError("boom")
        self.closed.append(number)


def issue(number: int, title: str, state: str = "open", login: str = w.BOT_LOGIN) -> dict[str, Any]:
    """Build an issue dict as the GitHub API would return it."""
    return {"number": number, "title": title, "state": state, "user": {"login": login}}


class VersionTests(unittest.TestCase):
    """Version parsing and comparison."""

    def test_parse_and_format_roundtrip(self) -> None:
        """Three- and four-part versions parse and format back unchanged."""
        self.assertEqual(w.parse_version("1.26.70.3"), (1, 26, 70, 3))
        self.assertEqual(w.fmt_version(w.parse_version("1.26.66")), "1.26.66")

    def test_parse_rejects_junk(self) -> None:
        """Non-version strings raise ValueError."""
        for bad in ("", "1.26", "1.26.x", "v1.26.66", "1.26.66.1.2"):
            with self.assertRaises(ValueError):
                w.parse_version(bad)

    def test_numeric_not_lexicographic_ordering(self) -> None:
        """1.26.100 is newer than 1.26.70.3."""
        self.assertGreater(w.parse_version("1.26.100.0"), w.parse_version("1.26.70.3"))

    def test_caught_up(self) -> None:
        """Prod is behind, equal-line, or ahead, using only 3 components."""
        self.assertFalse(w.caught_up((1, 26, 66), (1, 26, 70, 3)))
        self.assertTrue(w.caught_up((1, 26, 70), (1, 26, 70, 3)))  # 4th part unknowable
        self.assertTrue(w.caught_up((1, 26, 71), (1, 26, 70, 3)))

    def test_describe_prod(self) -> None:
        """The prod line names the state."""
        latest = (1, 26, 70, 3)
        self.assertIn("BEHIND", w.describe_prod(latest, (1, 26, 66)))
        self.assertIn("same release line", w.describe_prod(latest, (1, 26, 70)))
        self.assertIn("ahead", w.describe_prod(latest, (1, 26, 71)))
        self.assertIn("unknown", w.describe_prod(latest, None))


class PatternTests(unittest.TestCase):
    """Title and download-URL patterns."""

    def test_release_title_roundtrip(self) -> None:
        """A formatted title matches the release regex and yields the version."""
        title = w.RELEASE_TITLE.format(version="1.26.70.3")
        match = w.RELEASE_RE.match(title)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "1.26.70.3")

    def test_release_regex_ignores_other_titles(self) -> None:
        """The unreachable-issue title and free text do not match."""
        self.assertIsNone(w.RELEASE_RE.match(w.DOWN_TITLE))
        self.assertIsNone(w.RELEASE_RE.match("BDS 1.26 released"))

    def test_zip_pattern(self) -> None:
        """The version is extracted from Mojang's download URL."""
        url = "https://www.minecraft.net/bedrockdedicatedserver/bin-linux/bedrock-server-1.26.70.3.zip"
        self.assertEqual(w.ZIP_RE.search(url).group(1), "1.26.70.3")


class WorkflowLogicTests(unittest.TestCase):
    """check_release / reconcile_releases / check_prod_reachable with fakes."""

    latest = (1, 26, 70, 3)

    def test_new_release_notifies_then_records(self) -> None:
        """A release with no issue sends one message and opens one issue."""
        n, i = FakeNotifier(), FakeIssues()
        out = w.check_release(self.latest, (1, 26, 66), True, i, n, [])
        self.assertEqual(len(n.sent), 1)
        self.assertEqual(i.created, ["BDS 1.26.70.3 released"])
        self.assertEqual(len(out), 1)

    def test_recorded_release_is_silent(self) -> None:
        """An existing bot-authored issue suppresses the message."""
        n, i = FakeNotifier(), FakeIssues()
        w.check_release(self.latest, None, True, i, n, [issue(1, "BDS 1.26.70.3 released", "closed")])
        self.assertEqual((n.sent, i.created), ([], []))

    def test_lookalike_issue_from_stranger_is_ignored(self) -> None:
        """A squatted title by another user must not suppress the notice."""
        n, i = FakeNotifier(), FakeIssues()
        w.check_release(self.latest, None, True, i, n,
                        [issue(1, "BDS 1.26.70.3 released", login="someone-else")])
        self.assertEqual(len(n.sent), 1)

    def test_failed_notification_records_nothing(self) -> None:
        """If the send fails, no issue is opened and the step raises (retried next run)."""
        n, i = FakeNotifier(ok=False), FakeIssues()
        with self.assertRaises(RuntimeError):
            w.check_release(self.latest, None, True, i, n, [])
        self.assertEqual(i.created, [])

    def test_reconcile_closes_only_caught_up_own_issues(self) -> None:
        """Prod 1.26.70 closes the 70.3 issue, not a newer one, nor a stranger's."""
        existing = [
            issue(1, "BDS 1.26.70.3 released"),
            issue(2, "BDS 1.26.80.1 released"),
            issue(3, "BDS 1.26.70.3 released", login="someone-else"),
            issue(4, "BDS 1.26.60.1 released", "closed"),
        ]
        i = FakeIssues()
        w.reconcile_releases((1, 26, 70), i, existing)
        self.assertEqual(i.closed, [1])

    def test_reconcile_with_unknown_prod_does_nothing(self) -> None:
        """No prod version means no closes."""
        i = FakeIssues()
        w.reconcile_releases(None, i, [issue(1, "BDS 1.26.70.3 released")])
        self.assertEqual(i.closed, [])

    def test_reconcile_continues_after_a_failed_close(self) -> None:
        """A failing close raises at the end instead of aborting the loop silently."""
        i = FakeIssues(fail_close=True)
        with self.assertRaises(RuntimeError):
            w.reconcile_releases((1, 26, 99), i,
                                 [issue(1, "BDS 1.26.70.3 released"), issue(2, "BDS 1.26.71.1 released")])

    def test_unreachable_opens_one_issue_once(self) -> None:
        """First failure messages and opens an issue; the next run stays quiet."""
        n, i = FakeNotifier(), FakeIssues()
        w.check_prod_reachable(None, i, n, [])
        self.assertEqual((len(n.sent), i.created), (1, [w.DOWN_TITLE]))
        n2, i2 = FakeNotifier(), FakeIssues()
        w.check_prod_reachable(None, i2, n2, [issue(1, w.DOWN_TITLE)])
        self.assertEqual((n2.sent, i2.created), ([], []))

    def test_recovery_closes_then_messages(self) -> None:
        """Recovery closes the issue and sends one message."""
        n, i = FakeNotifier(), FakeIssues()
        w.check_prod_reachable((1, 26, 70), i, n, [issue(7, w.DOWN_TITLE)])
        self.assertEqual((i.closed, len(n.sent)), ([7], 1))

    def test_failed_close_sends_no_recovery_message(self) -> None:
        """If the close fails, no message goes out (the whole recovery retries)."""
        n, i = FakeNotifier(), FakeIssues(fail_close=True)
        with self.assertRaises(OSError):
            w.check_prod_reachable((1, 26, 70), i, n, [issue(7, w.DOWN_TITLE)])
        self.assertEqual(n.sent, [])

    def test_unmonitored_prod_text(self) -> None:
        """With no PROD_BASE_URL the message does not claim the endpoint is unreachable."""
        self.assertIn("not monitored", w.describe_prod(self.latest, None, monitored=False))


if __name__ == "__main__":
    unittest.main()
