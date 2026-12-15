import errno
from datetime import UTC, datetime
from pathlib import Path

import pytest

from url2obsidian.inbox import FileInbox
from url2obsidian.models import Item


def _make_item(url: str) -> Item:
    return Item(url=url, received_at=datetime(2026, 5, 12, tzinfo=UTC))


def test_list_pending_empty_when_no_files(tmp_path: Path):
    inbox = FileInbox(tmp_path)
    assert inbox.list_pending() == []


def test_list_pending_claims_inbox_via_atomic_rename(tmp_path: Path):
    (tmp_path / "inbox.txt").write_text("https://example.com/a\nhttps://example.com/b\n")
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()
    assert [i.url for i in items] == ["https://example.com/a", "https://example.com/b"]
    assert not (tmp_path / "inbox.txt").exists()
    assert (tmp_path / "inbox.processing").exists()


def test_list_pending_ignores_blank_and_comment_lines(tmp_path: Path):
    (tmp_path / "inbox.txt").write_text(
        "https://example.com/a\n\n# a comment\nhttps://example.com/b\n"
    )
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()
    assert [i.url for i in items] == ["https://example.com/a", "https://example.com/b"]


def test_list_pending_deduplicates(tmp_path: Path):
    (tmp_path / "inbox.txt").write_text(
        "https://example.com/a\nhttps://example.com/a\nhttps://example.com/b\n"
    )
    items = FileInbox(tmp_path).list_pending()
    assert [i.url for i in items] == ["https://example.com/a", "https://example.com/b"]


def test_list_pending_resumes_from_processing_file(tmp_path: Path):
    """Crash recovery: if a previous run left inbox.processing, use it."""
    (tmp_path / "inbox.processing").write_text("https://example.com/leftover\n")
    items = FileInbox(tmp_path).list_pending()
    assert [i.url for i in items] == ["https://example.com/leftover"]


def test_mark_clipped_writes_processed_log(tmp_path: Path):
    (tmp_path / "inbox.txt").write_text("https://example.com/a\n")
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()
    inbox.mark_clipped(items[0], Path("/vault/Clippings/a.md"))

    log = (tmp_path / "processed.log").read_text()
    assert "https://example.com/a" in log
    assert "/vault/Clippings/a.md" in log
    assert "\t" in log  # tab-separated


def test_mark_failed_writes_failed_log(tmp_path: Path):
    (tmp_path / "inbox.txt").write_text("https://example.com/bad\n")
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()
    inbox.mark_failed(items[0], "http-404")

    log = (tmp_path / "failed.log").read_text()
    assert "https://example.com/bad" in log
    assert "http-404" in log


def test_processing_file_deleted_when_all_items_resolved(tmp_path: Path):
    (tmp_path / "inbox.txt").write_text("https://example.com/a\nhttps://example.com/b\n")
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()
    inbox.mark_clipped(items[0], Path("/vault/a.md"))
    assert (tmp_path / "inbox.processing").exists()  # still has b pending
    inbox.mark_failed(items[1], "extractor")
    assert not (tmp_path / "inbox.processing").exists()


def test_processing_file_remains_if_some_items_unresolved(tmp_path: Path):
    """If the worker crashes mid-loop, inbox.processing stays for retry."""
    (tmp_path / "inbox.txt").write_text("https://example.com/a\nhttps://example.com/b\n")
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()
    inbox.mark_clipped(items[0], Path("/vault/a.md"))
    assert (tmp_path / "inbox.processing").exists()


def test_new_urls_added_during_processing_survive(tmp_path: Path):
    """iOS adds a URL while the worker is processing; the new URL must persist."""
    (tmp_path / "inbox.txt").write_text("https://example.com/old\n")
    inbox = FileInbox(tmp_path)
    items = inbox.list_pending()  # renames inbox.txt -> inbox.processing
    # Simulate iOS Shortcut appending while the worker runs.
    (tmp_path / "inbox.txt").write_text("https://example.com/new\n")
    inbox.mark_clipped(items[0], Path("/vault/old.md"))
    # processing file gets cleaned up; the new inbox.txt is preserved
    assert not (tmp_path / "inbox.processing").exists()
    assert (tmp_path / "inbox.txt").read_text().strip() == "https://example.com/new"


def test_list_pending_retries_on_edeadlk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Transient EDEADLK from iCloud sync should not abort the read."""
    from url2obsidian import inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "_READ_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")

    real_copy = inbox_mod._copy_via_cp
    calls = {"n": 0}

    def flaky_copy(src: Path, dst: Path) -> None:
        if calls["n"] < 2:
            calls["n"] += 1
            raise OSError(errno.EDEADLK, "simulated bird lock")
        real_copy(src, dst)

    monkeypatch.setattr(inbox_mod, "_copy_via_cp", flaky_copy)
    items = FileInbox(tmp_path).list_pending()
    assert [i.url for i in items] == ["https://example.com/a"]
    assert calls["n"] == 2


def test_list_pending_reraises_after_exhausted_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from url2obsidian import inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "_READ_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")

    def always_deadlock(src: Path, dst: Path) -> None:
        raise OSError(errno.EDEADLK, "always locked")

    monkeypatch.setattr(inbox_mod, "_copy_via_cp", always_deadlock)
    with pytest.raises(OSError) as exc_info:
        FileInbox(tmp_path).list_pending()
    assert exc_info.value.errno == errno.EDEADLK


def test_list_pending_does_not_retry_non_edeadlk_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Other OSErrors (e.g. permission denied) should propagate immediately."""
    from url2obsidian import inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "_READ_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")
    calls = {"n": 0}

    def always_eacces(src: Path, dst: Path) -> None:
        calls["n"] += 1
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(inbox_mod, "_copy_via_cp", always_eacces)
    with pytest.raises(OSError) as exc_info:
        FileInbox(tmp_path).list_pending()
    assert exc_info.value.errno == errno.EACCES
    assert calls["n"] == 1


def test_failure_count_increments_on_edeadlk_and_resets_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from url2obsidian import inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "_READ_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")
    inbox = FileInbox(tmp_path)
    assert inbox.consecutive_read_failures == 0

    monkeypatch.setattr(
        inbox_mod,
        "_copy_via_cp",
        lambda src, dst: (_ for _ in ()).throw(OSError(errno.EDEADLK, "locked")),
    )
    for expected in (1, 2, 3):
        with pytest.raises(OSError):
            inbox.list_pending()
        assert inbox.consecutive_read_failures == expected

    # Real cp restored; next read succeeds and clears the counter.
    monkeypatch.undo()
    items = inbox.list_pending()
    assert [i.url for i in items] == ["https://example.com/a"]
    assert inbox.consecutive_read_failures == 0


def test_notify_fires_when_threshold_crossed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from url2obsidian import inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "_READ_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(inbox_mod, "_PERSISTENT_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(
        inbox_mod,
        "_copy_via_cp",
        lambda src, dst: (_ for _ in ()).throw(OSError(errno.EDEADLK, "locked")),
    )
    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")

    notifications: list[tuple[Path, int]] = []
    monkeypatch.setattr(
        inbox_mod,
        "_notify_persistent_failure",
        lambda path, count: notifications.append((path, count)),
    )

    inbox = FileInbox(tmp_path)
    for _ in range(5):
        with pytest.raises(OSError):
            inbox.list_pending()

    # Exactly one notification, fired when count hit the threshold.
    assert len(notifications) == 1
    assert notifications[0][1] == 3


def test_copy_via_cp_actually_copies(tmp_path: Path):
    from url2obsidian.inbox import _copy_via_cp

    src = tmp_path / "src.txt"
    src.write_text("hello world\n")
    dst = tmp_path / "dst.txt"
    _copy_via_cp(src, dst)
    assert dst.read_text() == "hello world\n"


def test_copy_via_cp_raises_oserror_on_missing_source(tmp_path: Path):
    from url2obsidian.inbox import _copy_via_cp

    with pytest.raises(OSError):
        _copy_via_cp(tmp_path / "does-not-exist", tmp_path / "dst")


def test_read_probe_is_not_written_inside_inbox_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression: the read probe must be copied to a temp dir OUTSIDE the
    iCloud-synced folder. Writing it inside the synced dir made `bird` upload
    each probe, and that coordination churn surfaced as EDEADLK on nearly every
    cp — stranding the inbox indefinitely.
    """
    from url2obsidian import inbox as inbox_mod

    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")

    seen_dst: list[Path] = []
    real_copy = inbox_mod._copy_via_cp

    def spy_copy(src: Path, dst: Path) -> None:
        seen_dst.append(Path(dst))
        real_copy(src, dst)

    monkeypatch.setattr(inbox_mod, "_copy_via_cp", spy_copy)

    items = FileInbox(tmp_path).list_pending()
    assert [i.url for i in items] == ["https://example.com/a"]
    assert seen_dst, "cp was never invoked"
    for dst in seen_dst:
        assert tmp_path not in dst.parents, f"read probe written inside the synced inbox dir: {dst}"


def test_read_preserves_source_mtime_for_received_at(tmp_path: Path):
    """received_at is derived from the mtime the read returns. Now that the cp
    probe lives in a different dir, `cp -p` must still carry the source mtime
    across; if the -p flag were ever dropped the copy would stamp 'now' and
    received_at would silently drift.
    """
    import os

    processing = tmp_path / "inbox.processing"
    processing.write_text("https://example.com/a\n")
    known = datetime(2026, 5, 1, 12, 0, tzinfo=UTC).timestamp()
    os.utime(processing, (known, known))

    items = FileInbox(tmp_path).list_pending()
    assert [i.url for i in items] == ["https://example.com/a"]
    assert items[0].received_at == datetime.fromtimestamp(known, tz=UTC)


def test_notify_refires_periodically_while_stuck(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Regression: a persistently stuck inbox must keep alerting, not fire once
    and then go silent forever. The old `if n == threshold` check left a real
    1095-consecutive-failure inbox unreported after the first toast.
    """
    from url2obsidian import inbox as inbox_mod

    monkeypatch.setattr(inbox_mod, "_READ_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(inbox_mod, "_PERSISTENT_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(
        inbox_mod,
        "_copy_via_cp",
        lambda src, dst: (_ for _ in ()).throw(OSError(errno.EDEADLK, "locked")),
    )
    (tmp_path / "inbox.processing").write_text("https://example.com/a\n")

    counts: list[int] = []
    monkeypatch.setattr(
        inbox_mod,
        "_notify_persistent_failure",
        lambda path, count: counts.append(count),
    )

    inbox = FileInbox(tmp_path)
    for _ in range(6):
        with pytest.raises(OSError):
            inbox.list_pending()

    # Fires at the threshold and again one threshold-window later.
    assert counts == [3, 6]


def test_enqueue_appends_to_inbox(tmp_path: Path):
    inbox = FileInbox(tmp_path)
    inbox.enqueue("https://example.com/a")
    inbox.enqueue("https://example.com/b")
    content = (tmp_path / "inbox.txt").read_text()
    assert content == "https://example.com/a\nhttps://example.com/b\n"
