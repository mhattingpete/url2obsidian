from dataclasses import replace
from datetime import UTC, datetime

import httpx
import structlog

from url2obsidian.extractor import ExtractorError
from url2obsidian.models import Item, ItemMeta
from url2obsidian.protocols import Extractor, Fetcher, Inbox, VaultWriter
from url2obsidian.renderer import render

log = structlog.get_logger("url2obsidian")

_MIN_CONTENT_CHARS = 200


def run_once(
    inbox: Inbox,
    fetcher: Fetcher,
    extractor: Extractor,
    vault: VaultWriter,
) -> None:
    try:
        pending = list(inbox.list_pending())
    except OSError as e:
        log.warning("inbox_read_failed", errno=e.errno, error=str(e))
        return
    for item in pending:
        _process_one(item, inbox, fetcher, extractor, vault)


def _process_one(
    item: Item,
    inbox: Inbox,
    fetcher: Fetcher,
    extractor: Extractor,
    vault: VaultWriter,
) -> None:
    try:
        fetched = fetcher.fetch(item.url)
    except httpx.HTTPStatusError as e:
        reason = f"http-{e.response.status_code}"
        log.warning("fetch_http_error", url=item.url, status=e.response.status_code)
        inbox.mark_failed(item, reason)
        return
    except httpx.HTTPError:
        log.warning("fetch_error", url=item.url)
        inbox.mark_failed(item, "fetch")
        return
    except Exception as e:
        # Playwright raises its own Error type on e.g. PDF URLs ("Page.goto:
        # Download is starting"). Without this catch, the exception bubbles
        # through run_once, kills the launchd tick, and the same URL re-crashes
        # every interval — stranding the whole inbox.
        log.warning("fetch_unexpected_error", url=item.url, error=str(e))
        inbox.mark_failed(item, "fetch-unexpected")
        return

    try:
        article = extractor.extract(fetched.html, item.url)
    except ExtractorError:
        log.warning("extractor_error", url=item.url)
        inbox.mark_failed(item, "extractor")
        return

    if len(article.content_markdown.strip()) < _MIN_CONTENT_CHARS:
        log.warning("empty_content", url=item.url)
        inbox.mark_failed(item, "empty")
        return

    meta = ItemMeta.from_item(item)
    final_md = render(article, meta, clipped_at=datetime.now(UTC))
    article_with_fm = replace(article, content_markdown=final_md)

    try:
        path = vault.write(article_with_fm, meta)
    except Exception as e:
        log.warning("vault_error", url=item.url, error=str(e))
        inbox.mark_failed(item, "vault")
        return

    inbox.mark_clipped(item, path)
    log.info("clipped", url=item.url, path=str(path))
