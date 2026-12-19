"""Application wiring used by CLI and MCP entry points."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from info_desk.config import Settings, load_settings
from info_desk.contracts import SaveRequest
from info_desk.http_client import SafeHttpClient
from info_desk.platform_utils import ensure_app_private_directory
from info_desk.service import InformationService
from info_desk.sources.registry import create_default_registry
from info_desk.storage.repository import Repository
from info_desk.storage.sqlite import Database
from info_desk.workbench.profile import load_subscriptions
from info_desk.workbench.service import WorkbenchService

logger = logging.getLogger(__name__)


def _register_subscription_hosts(client: SafeHttpClient, settings: Settings) -> None:
    """Register explicit HTTPS hostnames from user subscriptions.toml (no wildcards)."""
    try:
        subs = load_subscriptions(settings.home)
    except (OSError, ValueError, TypeError) as error:
        logger.warning("Skipping host registration from invalid subscriptions.toml: %s", error)
        return
    seen: set[str] = set()
    for entry in (*subs.by_kind("rss"), *subs.by_kind("podcast")):
        if not entry.url:
            continue
        parsed = urlparse(entry.url)
        if parsed.scheme != "https" or not parsed.hostname:
            continue
        host = parsed.hostname.lower()
        if host in {"localhost", "127.0.0.1"} or host in seen:
            continue
        try:
            client.register_source_policy(request_hosts=(host,), min_interval_seconds=0.5)
            seen.add(host)
        except ValueError:
            logger.warning("Skipping invalid subscription host: %r", host)


class _WorkbenchInformationService(InformationService):
    """InformationService wired with WorkbenchService and best-effort L1 artifact storage."""

    def __init__(self, *args: Any, workbench: WorkbenchService, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.workbench = workbench

    async def save_item(self, request: SaveRequest) -> dict[str, Any]:
        result = await super().save_item(request)
        if request.source is not None and result.get("item_id") is not None:
            try:
                self.workbench.persist_item_source_artifacts(int(result["item_id"]))
            except Exception:
                logger.warning(
                    "Best-effort L1 artifact persistence failed for item %s",
                    result.get("item_id"),
                    exc_info=True,
                )
        return result


def create_application(
    *,
    settings: Settings | None = None,
    readonly: bool = False,
    initialize: bool = False,
) -> tuple[InformationService, Repository, SafeHttpClient]:
    resolved = settings or load_settings()
    if not readonly:
        ensure_app_private_directory(resolved.home)
    database = Database(resolved.database_path(), readonly=readonly)
    repository = Repository(database)
    if initialize or readonly:
        repository.initialize()

    client = SafeHttpClient(
        max_response_bytes=resolved.max_response_bytes,
        max_retries=resolved.max_retries,
        github_token=resolved.github_token,
        hf_token=resolved.hf_token,
        timeout=httpx.Timeout(
            connect=resolved.connect_timeout_sec,
            read=resolved.read_timeout_sec,
            write=10,
            pool=5,
        ),
    )
    adapters = create_default_registry(
        client,
        github_token=resolved.github_token,
        bilibili_sessdata=resolved.bilibili_sessdata,
    )
    _register_subscription_hosts(client, resolved)
    workbench = WorkbenchService(resolved, repository, http_client=client, adapters=adapters)
    service = _WorkbenchInformationService(
        resolved, repository, client, adapters=adapters, workbench=workbench
    )
    return service, repository, client
