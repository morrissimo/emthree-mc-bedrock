"""Unit tests for the pure logic in bds_release_watch (no network)."""

import unittest

import bds_release_watch as w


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


if __name__ == "__main__":
    unittest.main()
