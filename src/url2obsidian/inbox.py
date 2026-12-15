import errno
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import structlog

from url2obsidian.models import Item

log = structlog.get_logger("url2obsidian")

# iCloud Drive's `bird` daemon holds NSFileCoordinator locks on synced files.
# Plain Path.read_text()/stat() don't participate in coordination, so they
# surface those locks as OSError(EDEADLK). The contention windows are usually
# sub-second, but bird occasionally holds a file for tens of seconds during
# uploads/downloads. The backoff sums to ~18.5s so a single launchd tick has
# a fighting chance; on exhaustion the exception re-raises and the next
# launchd tick is the outer retry.
_READ_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0, 10.0)

# Persistent-failure threshold: first notify after this many consecutive read
# failures across launchd ticks (5 ticks x 5min ~= 25min stuck), then re-notify
# every threshold failures so a long stall keeps reminding instead of going
# silent after the first toast.
_PERSISTENT_FAILURE_THRESHOLD = 5


def _copy_via_cp(src: Path, dst: Path) -> None:
    """Copy via /bin/cp, then read the copy (the iCloud read strategy carried
    over from the prior fix). Raises OSError(EDEADLK) if cp itself hits a lock
    so the caller's retry loop can handle it uniformly with direct-read errors.
    """
    result = subprocess.run(
        ["/bin/cp", "-p", str(src), str(dst)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 0:
        return
    stderr = result.stderr.strip() or "cp failed"
    lowered = stderr.lower()
    if "deadlock" in lowered or "resource busy" in lowered:
        raise OSError(errno.EDEADLK, stderr)
    raise OSError(errno.EIO, stderr)


def _notify_persistent_failure(path: Path, count: int) -> None:
    """Fire a macOS Notification Center toast. Best-effort; failures swallowed."""
    title = "url2obsidian: inbox stuck"
    msg = f"{count} consecutive read failures on {path.name}"
    script = f'display notification "{msg}" with title "{title}"'
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("notify_failed", error=str(e))


class FileInbox:
    """File-backed inbox queued via iCloud Drive.

    The iOS Shortcut appends URLs (one per line) to ``inbox.txt``. On each
    run, the worker atomically renames ``inbox.txt`` → ``inbox.processing``
    to claim the current snapshot; URLs added by iOS during processing land
    in a fresh ``inbox.txt`` and are picked up the next interval. Outcomes
    are appended to ``processed.log`` (success) or ``failed.log`` (failure)
    as ``<iso-timestamp>\\t<url>\\t<extra>``.
    """

    def __init__(self, inbox_dir: Path) -> None:
        self._dir = inbox_dir
        self._inbox = inbox_dir / "inbox.txt"
        self._processing = inbox_dir / "inbox.processing"
        self._processed = inbox_dir / "processed.log"
        self._failed = inbox_dir / "failed.log"
        self._failure_count = inbox_dir / ".read_failure_count"
        self._pending: set[str] = set()

    def list_pending(self) -> list[Item]:
        if not self._processing.exists():
            if not self._inbox.exists():
                self._reset_failure_count()
                return []
            self._dir.mkdir(parents=True, exist_ok=True)
            self._inbox.rename(self._processing)

        try:
            mtime, text = self._read_processing_with_retry()
        except OSError:
            self._bump_failure_count()
            raise
        self._reset_failure_count()

        received_at = datetime.fromtimestamp(mtime, tz=UTC)
        items: list[Item] = []
        seen: set[str] = set()
        for line in text.splitlines():
            url = line.strip()
            if not url or url.startswith("#") or url in seen:
                continue
            seen.add(url)
            items.append(Item(url=url, received_at=received_at))
            self._pending.add(url)
        return items

    def mark_clipped(self, item: Item, clipped_path: Path) -> None:
        self._append_log(self._processed, item.url, str(clipped_path))
        self._pending.discard(item.url)
        self._maybe_drain()

    def mark_failed(self, item: Item, reason: str) -> None:
        self._append_log(self._failed, item.url, reason)
        self._pending.discard(item.url)
        self._maybe_drain()

    def enqueue(self, url: str) -> None:
        """Manually append a URL to inbox.txt (testing/CLI convenience)."""
        self._dir.mkdir(parents=True, exist_ok=True)
        with self._inbox.open("a") as f:
            f.write(url.strip() + "\n")

    @property
    def consecutive_read_failures(self) -> int:
        try:
            return int(self._failure_count.read_text().strip())
        except (FileNotFoundError, ValueError):
            return 0

    def _append_log(self, path: Path, url: str, extra: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).isoformat()
        with path.open("a") as f:
            f.write(f"{ts}\t{url}\t{extra}\n")

    def _maybe_drain(self) -> None:
        if not self._pending and self._processing.exists():
            self._processing.unlink()

    def _read_processing_with_retry(self) -> tuple[float, str]:
        last_err: OSError | None = None
        for attempt, backoff in enumerate((0.0, *_READ_BACKOFF_SECONDS)):
            if backoff:
                time.sleep(backoff)
            try:
                return self._read_processing_once()
            except OSError as e:
                if e.errno != errno.EDEADLK:
                    raise
                last_err = e
                log.warning(
                    "inbox_read_deadlock",
                    attempt=attempt + 1,
                    max_attempts=len(_READ_BACKOFF_SECONDS) + 1,
                    path=str(self._processing),
                )
        assert last_err is not None
        raise last_err

    def _read_processing_once(self) -> tuple[float, str]:
        """One read attempt: copy out of iCloud via /bin/cp, then read the copy.

        The copy lands in the system temp dir, NOT inside ``self._dir``. Writing
        the probe into the synced folder made iCloud's `bird` daemon upload each
        probe, and that coordination churn is what surfaced as EDEADLK on nearly
        every cp. Falls back to a direct read if cp itself isn't usable (e.g.
        binary missing in a stripped container). EDEADLK from cp is preserved so
        the retry loop can react.
        """
        fd, tmp_name = tempfile.mkstemp(prefix="url2obsidian.read.")
        tmp_path = Path(tmp_name)
        try:
            import os

            os.close(fd)
            try:
                _copy_via_cp(self._processing, tmp_path)
            except FileNotFoundError:
                # /bin/cp missing — fall back to direct read.
                return self._processing.stat().st_mtime, self._processing.read_text()
            return tmp_path.stat().st_mtime, tmp_path.read_text()
        finally:
            tmp_path.unlink(missing_ok=True)

    def _bump_failure_count(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        n = self.consecutive_read_failures + 1
        self._failure_count.write_text(str(n))
        if n >= _PERSISTENT_FAILURE_THRESHOLD and n % _PERSISTENT_FAILURE_THRESHOLD == 0:
            log.error(
                "inbox_read_persistent_failure",
                count=n,
                path=str(self._processing),
            )
            _notify_persistent_failure(self._processing, n)

    def _reset_failure_count(self) -> None:
        self._failure_count.unlink(missing_ok=True)
