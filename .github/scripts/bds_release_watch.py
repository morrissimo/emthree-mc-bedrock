#!/usr/bin/env python3
"""Watch for new stable Bedrock Dedicated Server (BDS) releases.

Runs from a scheduled GitHub Actions workflow. Standard library only.

What it does on each run:
  1. Reads the newest stable Linux BDS version from Mojang's download API and the
     Bedrock-OSS archive, and takes the higher one.
  2. Reads the hosted server's version from its NetherNet signaling endpoint
     (GET <base>/v1/join). That endpoint reports only three version components.
  3. If no issue titled "BDS <version> released" exists yet, sends a Telegram message
     and then opens that issue. State therefore lives in GitHub issues, with no
     hardcoded version anywhere. An issue stays open while the hosted server is behind
     and is closed automatically once the server reports that release line.
  4. If the hosted server's /v1/join cannot be reached, opens a single "unreachable"
     issue and sends one message. It closes the issue, with a message, on recovery.

Ordering is deliberate: notify first, record second. A failure between the two causes
a repeat message on the next run, never a missed release.

Environment:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   required unless --dry-run
  PROD_BASE_URL                          base URL of the hosted server's signaling port
  GITHUB_TOKEN, GITHUB_REPOSITORY        required unless --dry-run (reads work without a token)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MOJANG_LINKS = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"
ARCHIVE = "https://raw.githubusercontent.com/Bedrock-OSS/BDS-Versions/main/versions.json"
CHANGELOGS = "https://feedback.minecraft.net/hc/en-us/sections/360001186971-Release-Changelogs"
USER_AGENT = "Mozilla/5.0 (bds-release-watch; +https://github.com/morrissimo/emthree-mc-bedrock)"

RELEASE_TITLE = "BDS {version} released"
RELEASE_RE = re.compile(r"^BDS (\d+(?:\.\d+){2,3}) released$")
DOWN_TITLE = "Hosted server: signaling endpoint unreachable"
# Only issues created by the workflow count as state. The repo is public, so anyone can open
# an issue with a matching title; trusting titles alone would let a stranger suppress a notice.
BOT_LOGIN = "github-actions[bot]"
VERSION_RE = re.compile(r"^\d+(?:\.\d+){2,3}$")
ZIP_RE = re.compile(r"bedrock-server-(\d+(?:\.\d+){2,3})\.zip")

Version = tuple[int, ...]


# --------------------------------------------------------------------------- versions


def parse_version(text: str) -> Version:
    """Parse '1.26.70.3' into (1, 26, 70, 3); raise ValueError on anything else."""
    if not VERSION_RE.match(text):
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(part) for part in text.split("."))


def fmt_version(version: Version) -> str:
    """Format a version tuple back into dotted text."""
    return ".".join(str(part) for part in version)


def caught_up(prod: Version, release: Version) -> bool:
    """Return True if prod's 3-component version is at or past the release's first 3 components.

    The hosted server reports only three components, so a release that differs
    from prod only in the 4th component is treated as caught up (it cannot be
    told apart).
    """
    return prod[:3] >= release[:3]


def describe_prod(latest: Version, prod: Version | None, monitored: bool = True) -> str:
    """One-line description of the hosted server's state relative to the newest stable."""
    if not monitored:
        return "Hosted server version: not monitored (PROD_BASE_URL is not set)."
    if prod is None:
        return "Hosted server version: unknown (signaling endpoint unreachable)."
    if caught_up(prod, latest):
        if prod[:3] == latest[:3]:
            return (
                f"Hosted server reports {fmt_version(prod)}: same release line. It reports "
                "only 3 components, so a 4th-component hotfix cannot be confirmed."
            )
        return f"Hosted server reports {fmt_version(prod)}: ahead of this release."
    return f"Hosted server reports {fmt_version(prod)}: BEHIND."


# --------------------------------------------------------------------------- HTTP


def http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 20,
    attempts: int = 3,
) -> bytes:
    """Perform an HTTP request, retrying network errors and 5xx responses.

    Raises the last exception on failure. Callers must not print exception text
    for requests whose URL contains a secret.
    """
    req = urllib.request.Request(
        url, data=data, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                raise
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if attempt < attempts:
            time.sleep(2 * attempt)
    assert last is not None
    raise last


# --------------------------------------------------------------------------- sources


def mojang_stable() -> Version | None:
    """Newest stable Linux BDS version from Mojang's download-links API, or None."""
    try:
        links = json.loads(http(MOJANG_LINKS))["result"]["links"]
        for link in links:
            if link.get("downloadType") == "serverBedrockLinux":
                match = ZIP_RE.search(link["downloadUrl"])
                if match:
                    return parse_version(match.group(1))
    except Exception as exc:  # noqa: BLE001 - report and fall back to the other source
        print(f"mojang source failed: {type(exc).__name__}")
    return None


def archive_stable() -> Version | None:
    """Newest stable Linux BDS version from the Bedrock-OSS archive, or None."""
    try:
        return parse_version(str(json.loads(http(ARCHIVE))["linux"]["stable"]))
    except Exception as exc:  # noqa: BLE001 - report and fall back to the other source
        print(f"archive source failed: {type(exc).__name__}")
    return None


def prod_version(base_url: str) -> Version | None:
    """Hosted server's version from GET <base>/v1/join, or None if unreachable or unparseable."""
    try:
        body = http(base_url.rstrip("/") + "/v1/join", attempts=3, timeout=15)
        return parse_version(str(json.loads(body)["version"]))
    except Exception as exc:  # noqa: BLE001 - the URL is secret, so print only the type
        print(f"prod /v1/join failed: {type(exc).__name__}")
        return None


# --------------------------------------------------------------------------- Telegram


class Notifier:
    """Sends Telegram messages, or prints them in dry-run mode."""

    def __init__(self, dry_run: bool) -> None:
        """Remember whether to actually send."""
        self.dry_run = dry_run

    def send(self, text: str) -> bool:
        """Send one message; return True on success. Never prints the token or URL."""
        if self.dry_run:
            print("[dry-run] would send Telegram message:\n" + indent(text))
            return True
        try:
            body = urllib.parse.urlencode(
                {
                    "chat_id": os.environ["TELEGRAM_CHAT_ID"],
                    "text": text,
                    "disable_web_page_preview": "true",
                }
            ).encode()
            url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
            ok = json.loads(http(url, method="POST", data=body, attempts=2)).get("ok") is True
        except Exception as exc:  # noqa: BLE001 - the URL embeds the token
            print(f"telegram send failed: {type(exc).__name__}")
            return False
        print("telegram: sent" if ok else "telegram: API said not ok")
        return ok


def indent(text: str) -> str:
    """Indent text for readable dry-run output."""
    return "\n".join("    " + line for line in text.splitlines())


# --------------------------------------------------------------------------- GitHub issues


class Issues:
    """Minimal GitHub issues client. Reads always run; writes are skipped in dry-run mode."""

    def __init__(self, repo: str, token: str | None, dry_run: bool) -> None:
        """Store the repo slug, optional token and dry-run flag."""
        self.repo = repo
        self.token = token
        self.dry_run = dry_run

    def _call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        """Call the GitHub REST API and return the decoded JSON body."""
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        # A write that times out may still have landed, so do not auto-retry writes.
        attempts = 3 if method == "GET" else 1
        body = http(
            f"https://api.github.com/repos/{self.repo}{path}",
            method=method,
            headers=headers,
            data=data,
            attempts=attempts,
        )
        return json.loads(body)

    def list_all(self) -> list[dict[str, Any]]:
        """Return every issue (open and closed), excluding pull requests."""
        found: list[dict[str, Any]] = []
        for page in range(1, 11):
            batch = self._call("GET", f"/issues?state=all&per_page=100&page={page}")
            found += [item for item in batch if "pull_request" not in item]
            if len(batch) < 100:
                break
        return found

    def create(self, title: str, body: str) -> dict[str, Any]:
        """Open an issue and return it (a stub in dry-run mode)."""
        if self.dry_run:
            print(f"[dry-run] would create issue: {title}")
            return {"number": 0, "title": title, "state": "open", "user": {"login": BOT_LOGIN}}
        issue = self._call("POST", "/issues", {"title": title, "body": body})
        print(f"created issue #{issue['number']}: {title}")
        return issue

    def close(self, number: int, comment: str) -> None:
        """Close an issue, then comment on it. Closing first means a failure cannot repeat work."""
        if self.dry_run:
            print(f"[dry-run] would close issue #{number} with comment: {comment}")
            return
        self._call("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"})
        print(f"closed issue #{number}")
        try:
            self._call("POST", f"/issues/{number}/comments", {"body": comment})
        except Exception as exc:  # noqa: BLE001 - the issue is already closed; the comment is cosmetic
            print(f"comment on #{number} failed: {type(exc).__name__}")


# --------------------------------------------------------------------------- main logic


def own(item: dict[str, Any]) -> bool:
    """True if the issue was created by this workflow (ignores look-alike titles from others)."""
    return (item.get("user") or {}).get("login") == BOT_LOGIN


def release_body(latest: Version) -> str:
    """Issue body for a release. Kept generic: no hostnames or server details."""
    version = fmt_version(latest)
    return (
        f"Newest stable Linux Bedrock Dedicated Server: **{version}**.\n\n"
        f"- Download: https://www.minecraft.net/bedrockdedicatedserver/bin-linux/"
        f"bedrock-server-{version}.zip\n"
        f"- Changelogs: {CHANGELOGS}\n\n"
        "Opened by the `bds-release-watch` workflow. It stays open while the hosted server "
        "reports an older version and closes itself once the server catches up."
    )


def check_release(
    latest: Version,
    prod: Version | None,
    monitored: bool,
    issues: Issues,
    notifier: Notifier,
    existing: list[dict],
) -> list[dict]:
    """Notify and open a release issue if the workflow has none for `latest`.

    Returns the updated issue list. Raises if the notification fails, so the release
    is retried on the next run.
    """
    title = RELEASE_TITLE.format(version=fmt_version(latest))
    if any(own(item) and item["title"] == title for item in existing):
        print(f"release {fmt_version(latest)}: already recorded")
        return existing
    text = (
        f"[Bedrock Dedicated Server] new stable release: {fmt_version(latest)}\n\n"
        f"{describe_prod(latest, prod, monitored)}\n\n"
        f"Changelogs: {CHANGELOGS}"
    )
    if not notifier.send(text):
        raise RuntimeError("notification failed; the release will be retried on the next run")
    created = issues.create(title, release_body(latest))
    return existing + [created]


def reconcile_releases(prod: Version | None, issues: Issues, existing: list[dict]) -> None:
    """Close open release issues once the hosted server has caught up to them.

    One failed close does not stop the others; failures raise at the end.
    """
    if prod is None:
        return
    failures = 0
    for item in existing:
        match = RELEASE_RE.match(item["title"])
        if not (own(item) and match and item["state"] == "open"):
            continue
        if not caught_up(prod, parse_version(match.group(1))):
            continue
        try:
            issues.close(item["number"], f"Hosted server now reports {fmt_version(prod)}.")
        except Exception as exc:  # noqa: BLE001
            print(f"close of #{item['number']} failed: {type(exc).__name__}")
            failures += 1
    if failures:
        raise RuntimeError(f"{failures} issue close(s) failed; they will be retried")


def check_prod_reachable(
    prod: Version | None, issues: Issues, notifier: Notifier, existing: list[dict]
) -> None:
    """Keep a single 'unreachable' issue in step with the signaling endpoint's state."""
    open_down = [
        i for i in existing if own(i) and i["title"] == DOWN_TITLE and i["state"] == "open"
    ]
    if prod is None and not open_down:
        if not notifier.send("[Bedrock] the hosted server's signaling endpoint is unreachable."):
            raise RuntimeError("notification failed; will retry on the next run")
        issues.create(
            DOWN_TITLE,
            "The `bds-release-watch` workflow could not read the hosted server's version "
            "after 3 tries. Closes itself when the endpoint answers again.",
        )
    elif prod is not None and open_down:
        # Close first and notify second: if a close fails, the issue stays open and the
        # whole recovery (including the message) is retried next run, with no repeat spam.
        for item in open_down:
            issues.close(item["number"], "Endpoint is answering again.")
        notifier.send(
            f"[Bedrock] the hosted server's signaling endpoint is back (reports {fmt_version(prod)})."
        )


def attempt(label: str, action: Any) -> bool:
    """Run `action`; on failure print a safe description and return False."""
    try:
        action()
        return True
    except Exception as exc:  # noqa: BLE001 - keep going so one failure cannot hide the others
        detail = f": {exc}" if isinstance(exc, RuntimeError) else ""  # RuntimeError text is ours
        print(f"{label} failed: {type(exc).__name__}{detail}")
        return False


def run(dry_run: bool) -> int:
    """Run one watcher pass. Return a process exit code (non-zero makes the workflow fail)."""
    notifier = Notifier(dry_run)
    sources = {"mojang": mojang_stable(), "archive": archive_stable()}
    found = {name: ver for name, ver in sources.items() if ver}
    print("sources: " + (", ".join(f"{n}={fmt_version(v)}" for n, v in found.items()) or "none"))
    if not found:
        notifier.send("[BDS watcher] BROKEN: could not read the newest stable BDS version from either source.")
        return 1
    # Check every distinct version the sources report, oldest first. Taking only the max would
    # let one source's wrong high value hide a real release from the other.
    versions = sorted(set(found.values()))

    issues = Issues(
        os.environ.get("GITHUB_REPOSITORY", "morrissimo/emthree-mc-bedrock"),
        os.environ.get("GITHUB_TOKEN"),
        dry_run,
    )
    base_url = os.environ.get("PROD_BASE_URL", "")
    monitored = bool(base_url)
    prod = prod_version(base_url) if monitored else None
    if not monitored:
        print("PROD_BASE_URL not set: skipping the hosted-server checks")

    try:
        existing = issues.list_all()
    except Exception as exc:  # noqa: BLE001
        print(f"could not list issues: {type(exc).__name__}")
        # Without state we cannot dedupe, so say so rather than stay silent.
        notifier.send(
            "[BDS watcher] BROKEN: could not read GitHub issues. Newest stable seen: "
            + ", ".join(fmt_version(v) for v in versions)
        )
        return 1

    ok = True
    for version in versions:
        def release_step(version: Version = version) -> None:
            nonlocal existing
            existing = check_release(version, prod, monitored, issues, notifier, existing)

        ok &= attempt(f"release {fmt_version(version)}", release_step)
    if monitored:
        ok &= attempt("prod reachability", lambda: check_prod_reachable(prod, issues, notifier, existing))
    ok &= attempt("reconcile", lambda: reconcile_releases(prod, issues, existing))
    return 0 if ok else 1


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="read everything, but do not send messages or write issues")
    sys.exit(run(parser.parse_args().dry_run))


if __name__ == "__main__":
    main()
