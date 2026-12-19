"""Drive one Flow project tab through its own UI and read the replies it receives.

Everything here is something a person could do in the page: click, type, choose a file.
Requests are never intercepted or changed; replies are only read, through passive
listeners, to learn ids, signed URLs and status.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import CDPSession, FileChooser, Locator, Page, expect
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from studiowright.browser import ChromeSession, DownloadCatcher, ensure_rendering
from studiowright.flow import batchexecute as be
from studiowright.flow import replies
from studiowright.flow import selectors as s
from studiowright.flow.options import ImageOptions, VideoOptions, count_pattern, duration_pattern
from studiowright.pacing import env_seconds

log = logging.getLogger("studiowright.flow")


class DownloadAddressExpired(RuntimeError):
    """Refresh the existing media's address; never regenerate the media."""


def record_recovery(action, **detail):
    # Direct CLI downloads can run without the workbench's orchestration module.
    try:
        from task_coordinator import record
    except ModuleNotFoundError as exc:
        if exc.name=='task_coordinator':
            return
        raise
    record(action,**detail)

FLOW_ROOT = "https://flow.google.com/"
IMAGE_RPC = "ogiZ0b"
#: The project's media list, loaded with the project page.
LIST_RPC = "Zzl0ze"
#: Server and local clocks may differ a little when telling new media from old.
CLOCK_SLACK_S = 120
UPLOAD_RPC = "maseQ"
VIDEO_SUBMIT_RPCS = ("YhhmEf", "eb1hJf", "MZZa6b", "nprQif")
VIDEO_STATUS_RPCS = ("jwpduf", "as29s")
UNUSUAL = "UNUSUAL_ACTIVITY"


def _server_offset_upper(response) -> float | None:
    """Conservative upper bound on Flow time minus local time for this list fetch."""
    if (response.status != 200 or urlsplit(response.url).netloc != "flow.google.com"
            or urlsplit(response.url).scheme != "https" or LIST_RPC not in _rpcs(response.url)):
        return None
    try:
        if response.from_service_worker or int(response.headers.get("age", 0)) > 0:
            return None
        sent = response.request.timing["startTime"] / 1000
        # Date is truncated to whole seconds. Using request start, not response
        # arrival, prevents round-trip latency from admitting an older image.
        upper = parsedate_to_datetime(response.headers["date"]).timestamp() + 1 - sent
        return upper if abs(upper) <= CLOCK_SLACK_S else None
    except (AttributeError, KeyError, OSError, ValueError, TypeError, OverflowError):
        return None


class FlowError(RuntimeError):
    """Flow did not do what was asked."""


class FlowModelUnavailable(FlowError):
    """The requested model was absent from this account's menu before submission."""


def offered_model_pattern(label):
    return re.compile(r"(?<!\w)" + re.escape(label) + r"(?=\s*(?:$|将于|將於|Retir|Discontinu|Deprecat))", re.I)


class UnusualActivity(FlowError):
    """Flow refused with an unusual-activity error; the profile must cool down."""

    def __init__(
        self, message: str, *, reply: be.RpcError | None = None, http_status: int | None = None
    ) -> None:
        super().__init__(message)
        self.reply_diagnostics = None
        if reply is not None:
            known_reasons = ("PUBLIC_ERROR_UNUSUAL_ACTIVITY", "PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC")
            reason = next((reason for reason in reply.reasons if reason in known_reasons), UNUSUAL)
            self.reply_diagnostics = {
                "http_status": http_status,
                "flow_code": reply.code,
                "reason": reason,
                "observed_at": time.time(),
            }


class SubmissionRejectedUnusual(UnusualActivity):
    """A generation submit was explicitly rejected before any accepted item was observed."""


class InsufficientCredits(FlowError):
    """Confirmed account balance warning before clicking Generate."""


class GenerationRefused(FlowError):
    """Flow refused the generation, e.g. for its content policy."""


class UpscaleRefused(FlowError):
    """Flow refused to upscale a download; ``unusual`` when it was an unusual-activity
    refusal, after which upscales must pause."""

    def __init__(self, message: str, unusual: bool) -> None:
        super().__init__(message)
        self.unusual = unusual


class ReferenceUploadBlocked(FlowError):
    """A dialog stopped reference upload before generation was submitted."""


class FrameSelectionError(FlowError):
    """The requested frame could not be confirmed before generation."""


class PartialUpload(FlowError):
    """Some files of an upload finished and some did not; ``results`` are the finished ones,
    so they can be recorded and not uploaded again."""

    def __init__(self, message: str, results: list[replies.UploadResult]) -> None:
        super().__init__(message)
        self.results = results


class AssetNotFound(FlowError):
    """The media id is not on this project's grid."""


@dataclass(frozen=True)
class VideoClip:
    media_id: str
    url: str | None
    poster_url: str | None
    workflow_id: str | None = None


#: How long Flow may upscale before the sized download begins.
UPSCALE_START_S = 420
#: The RPC behind a sized (upscaled) download.
UPSCALE_RPC = "SPrCad"

#: The text of failed tiles (Flow writes its reason there), newest first.
SCROLL_TOP_JS = "(sel) => { const g = document.querySelector(sel); if (g) g.scrollTop = 0; }"
FAILED_TILES_JS = r"""
() => [...document.querySelectorAll('mat-icon')]
  .filter((icon) => ['warning', 'warning_amber', 'error', 'error_outline', 'report']
    .includes(icon.textContent.trim()))
  .map((icon) => {
    let card = icon.closest('flow-video-tile, flow-image-tile') || icon.parentElement;
    for (let i = 0; i < 4 && card && card.textContent.trim().length < 40; i++) {
      card = card.parentElement;
    }
    const copy = card.cloneNode(true);
    copy.querySelectorAll('mat-icon, button').forEach((e) => e.remove());
    return copy.textContent.replace(/\s+/g, ' ').trim();
  })
  .filter(Boolean)
"""


def _rpcs(url: str) -> list[str]:
    """The RPC ids a batchexecute request carries; one request can carry several."""
    if "batchexecute" not in url:
        return []
    ids = parse_qs(urlsplit(url).query).get("rpcids", [""])[0]
    return [rpc for rpc in ids.split(",") if rpc]


#: Scroll the grid's own container until ``img[data-media-id=…]`` exists. The grid lists
#: newest first, so ``hint`` (the share of the project's media newer than the target) says
#: where to start; the scan then runs to the end and, if needed, from the top. The mouse
#: wheel stops long before the end of a large project.
SCAN_JS = r"""
async ([selector, scrollerSelector, hint]) => {
  const scroller = document.querySelector(scrollerSelector) || [...document.querySelectorAll('*')]
    .filter((e) => /(auto|scroll)/.test(getComputedStyle(e).overflowY)
      && e.scrollHeight > e.clientHeight + 50)
    .sort((a, b) => b.scrollHeight - a.scrollHeight)[0];
  if (!scroller) return false;
  const pause = (ms) => new Promise((r) => setTimeout(r, ms));
  const look = async () => {
    for (let wait = 0; wait < 6; wait++) {
      const img = document.querySelector(selector);
      if (img) { img.scrollIntoView({block: 'center'}); await pause(200); return true; }
      await pause(60);
    }
    return false;
  };
  const sweep = async (from, until) => {
    scroller.scrollTop = from;
    await pause(250);
    let still = 0;
    for (let step = 0; step < 2000; step++) {
      if (await look()) return true;
      const before = scroller.scrollTop;
      if (until !== null && before >= until) return false;
      scroller.scrollTop = before + scroller.clientHeight * 0.85;
      await pause(120);
      still = scroller.scrollTop === before ? still + 1 : 0;
      if (still >= 2) return false;
    }
    return false;
  };
  const start = hint === null ? 0
    : Math.max(0, hint * scroller.scrollHeight
        - Math.max(4 * scroller.clientHeight, 0.1 * scroller.scrollHeight));
  if (await sweep(start, null)) return true;
  return start > 0 ? sweep(0, start + scroller.clientHeight) : false;
}
"""


#: A grid tile's title (Flow names each medium), without icon ligatures or the ellipsis.
TILE_TITLE_JS = r"""
(img) => {
  const tile = img.closest('flow-image-tile, flow-video-tile');
  if (!tile) return null;
  const copy = tile.cloneNode(true);
  copy.querySelectorAll('mat-icon, img').forEach((e) => e.remove());
  const text = copy.textContent.replace(/\s+/g, ' ').replace(/…$/, '').trim();
  return text || null;
}
"""


#: The grid's rendered tiles, top first: ``[media_id, "image" | "video", title]``.
GRID_TILES_JS = r"""
() => {
  const seen = new Set();
  return [...document.querySelectorAll('flow-image-tile, flow-video-tile')].flatMap((tile) => {
    const holder = tile.querySelector('[data-media-id]');
    const id = holder && holder.getAttribute('data-media-id');
    if (!id || seen.has(id)) return [];
    seen.add(id);
    const copy = tile.cloneNode(true);
    copy.querySelectorAll('mat-icon, img').forEach((e) => e.remove());
    const title = copy.textContent.replace(/\s+/g, ' ').replace(/…$/, '').trim() || null;
    return [[id, tile.tagName.toLowerCase() === 'flow-video-tile' ? 'video' : 'image', title]];
  });
}
"""


def _asb_token(src: str) -> str | None:
    match = re.search(r"/asb/([^=?]+)", src)
    return match.group(1) if match else None


@dataclass
class _Reply:
    rpcs: list[str]
    status: int
    chunks: list[bytes] = field(default_factory=list)
    streaming: bool = False
    stream: asyncio.Future[None] | None = None


class ReplyWatch:
    """Collect the bodies of selected batchexecute replies while it is attached to a page.

    Replies are read through a DevTools session of its own that streams each reply's data
    as it arrives. Flow's page cancels some replies once it has read them (a project's media
    list, at times an image reply), and Chrome keeps no body for a cancelled request; read
    the usual way, such a reply looks as if it never came. Requests are never intercepted
    or changed. ``unreadable`` lists wanted replies whose body was lost all the same.
    """

    def __init__(self, page: Page, rpcs: Sequence[str] | None, *, after_navigation_to: str | None = None) -> None:
        self.page = page
        self._expected_document = after_navigation_to
        self._loader_id: str | None = None
        #: None means every batchexecute reply.
        self.rpcs = set(rpcs) if rpcs is not None else None
        self.bodies: list[tuple[str, int, str]] = []
        self.unreadable: list[str] = []
        self.changed = asyncio.Event()
        self._cdp: CDPSession | None = None
        self._replies: dict[str, _Reply] = {}
        self._tasks: list[asyncio.Future[None]] = []
        self._submit_mark_wall: float | None = None
        self._submission_requests: dict[str, set[str]] = {}
        self._body_request_ids: list[str] = []

    def mark_submit(self) -> None:
        self._submit_mark_wall = time.time()

    def _on_request(self, event: dict[str, Any]) -> None:
        if self._expected_document and event.get("type") == "Document":
            url = event.get("request", {}).get("url", "")
            if url.split("?")[0].split("#")[0].rstrip("/") == self._expected_document:
                self._loader_id = event.get("loaderId")
        # An old in-flight reply can arrive after a new click. Only a request
        # actually started after the click boundary can establish rejection.
        started = event.get('wallTime')
        if (self._submit_mark_wall is None or not isinstance(started, (int, float))
                or started < self._submit_mark_wall):
            return
        ids = set(_rpcs(event.get('request', {}).get('url', '')))
        ids &= {IMAGE_RPC, *VIDEO_SUBMIT_RPCS}
        if ids and isinstance(event.get('requestId'), str):
            self._submission_requests[event['requestId']] = ids

    def verified_submit(self, index: int, rpc: str) -> bool:
        if not 0 <= index < len(self._body_request_ids) or len(self._submission_requests) != 1:
            return False
        ident = self._body_request_ids[index]
        return rpc in self._submission_requests.get(ident, set())

    def _wanted(self, rpc: str) -> bool:
        return self.rpcs is None or rpc in self.rpcs

    def _on_response(self, event: dict[str, Any]) -> None:
        # The old document can finish (or lose) its list request during a
        # refresh. Neither kind of reply says anything about the new grid.
        if self._expected_document and (not self._loader_id or event.get("loaderId") != self._loader_id):
            return
        rpcs = [rpc for rpc in _rpcs(event["response"]["url"]) if self._wanted(rpc)]
        if not rpcs:
            return
        reply = _Reply(rpcs, event["response"]["status"])
        reply.stream = asyncio.ensure_future(self._stream(event["requestId"], reply))
        self._replies[event["requestId"]] = reply

    async def _stream(self, request_id: str, reply: _Reply) -> None:
        assert self._cdp is not None
        try:
            started = await self._cdp.send(
                "Network.streamResourceContent", {"requestId": request_id}
            )
        except Exception:  # already finished (its body is kept), or an older Chrome
            return
        reply.chunks.insert(0, base64.b64decode(started.get("bufferedData", "")))
        reply.streaming = True

    def _on_data(self, event: dict[str, Any]) -> None:
        reply = self._replies.get(event["requestId"])
        if reply is not None and event.get("data"):
            reply.chunks.append(base64.b64decode(event["data"]))

    def _on_end(self, event: dict[str, Any], finished: bool) -> None:
        reply = self._replies.pop(event["requestId"], None)
        if reply is not None:
            read = self._read(event["requestId"], reply, finished)
            self._tasks.append(asyncio.ensure_future(read))

    async def _read(self, request_id: str, reply: _Reply, finished: bool) -> None:
        assert self._cdp is not None
        if reply.stream is not None:
            await reply.stream
        text: str | None = None
        if reply.streaming:
            text = b"".join(reply.chunks).decode("utf-8", "replace")
        elif finished:
            try:
                body = await self._cdp.send("Network.getResponseBody", {"requestId": request_id})
                text = body["body"]
                if body["base64Encoded"]:
                    text = base64.b64decode(text).decode("utf-8", "replace")
            except Exception as exc:
                log.info("reply %s could not be read: %s", ",".join(reply.rpcs), exc)
        if text is None:
            self.unreadable.extend(reply.rpcs)
        else:
            self.bodies.extend((rpc, reply.status, text) for rpc in reply.rpcs)
            self._body_request_ids.extend(request_id for _ in reply.rpcs)
        self.changed.set()

    async def __aenter__(self) -> ReplyWatch:
        self._cdp = await self.page.context.new_cdp_session(self.page)
        self._cdp.on("Network.requestWillBeSent", self._on_request)
        self._cdp.on("Network.responseReceived", self._on_response)
        self._cdp.on("Network.dataReceived", self._on_data)
        self._cdp.on("Network.loadingFinished", lambda event: self._on_end(event, True))
        self._cdp.on("Network.loadingFailed", lambda event: self._on_end(event, False))
        await self._cdp.send("Network.enable")
        return self

    async def __aexit__(self, *_: object) -> None:
        # Replies that already ended are read before the session goes.
        pending = [task for task in self._tasks if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=5)
        if self._cdp is not None:
            with contextlib.suppress(Exception):
                await self._cdp.detach()

    async def wait(self, timeout_s: float) -> bool:
        """Wait for the next reply; False on timeout."""
        self.changed.clear()
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=timeout_s)
        except TimeoutError:
            return False
        return True


def _raise_for_refusal(exc: be.RpcError, http_status: int) -> None:
    if any(UNUSUAL in reason for reason in exc.reasons):
        raise UnusualActivity(str(exc), reply=exc, http_status=http_status) from exc
    raise GenerationRefused(str(exc)) from exc


class FlowPage:
    def __init__(self, page: Page, project_id: str, session: ChromeSession | None = None) -> None:
        self.page = page
        self.project_id = project_id
        self._session = session
        #: Flow's display names of media, where known (uploads keep their file name), so
        #: the prompt box's picker can find them by search instead of scrolling the grid.
        self.names: dict[str, str] = {}
        self.recovered_images: dict[str, bytes] = {}
        self.before_media_ids: set[str] | None = None
        self.visible_before_media_ids: set[str] | None = None
        #: Where media sit in the newest-first grid (0 top, 1 bottom), where known.
        self.positions: dict[str, float] = {}
        #: Flow's credit balance after the last video submit, when its reply says.
        self.credits_left: int | None = None
        self._foreground_lease = None
        self._foreground_driver = None
        self._foreground_target = None

    @property
    def session(self) -> ChromeSession:
        if self._session is None:
            raise RuntimeError("this FlowPage was created without a Chrome session")
        return self._session

    @property
    def url(self) -> str:
        return f"{FLOW_ROOT}project/{self.project_id}"

    @classmethod
    async def open(cls, session: ChromeSession, project_id: str, role: str = "") -> FlowPage:
        """The project page in its own tab; ``role`` gives a second tab (e.g. downloads)."""
        page = await session.page_for(f"{FLOW_ROOT}project/{project_id}", role)
        flow = cls(page, project_id, session)
        await ensure_rendering(session, flow.page)
        # Anything but the project page itself (an edit view left by an interrupted job,
        # say) does not show the grid and prompt box StudioWright works with.
        if flow.page.url.split("?")[0].split("#")[0].rstrip("/") != flow.url:
            await flow.page.goto(flow.url, wait_until="domcontentloaded")
        await flow.ready()
        return flow

    @classmethod
    async def open_foreground(cls, session: ChromeSession, project_id: str, profile: str, lease) -> FlowPage:
        """Use the task's own page when present; leave normal user tabs intact."""
        import hashlib
        import sys
        shared = str(Path.home() / '.local/share/creative-unified-workbench')
        if shared not in sys.path:
            sys.path.insert(0, shared)
        from desktop_layout import call, gui_env
        from wayland_desktop_driver import WaylandDesktopDriver
        from flow_task_window import find_flow_page
        from task_coordinator import recover_preparation, record
        url = f'{FLOW_ROOT}project/{project_id}'
        preferred_page = None
        if hasattr(session, '_task_pages'):
            preferred_page = await session.page_for(FLOW_ROOT)
            if preferred_page not in session._task_pages:
                raise FlowError('flow_task_page_unconfirmed')
            if preferred_page.url.split('?')[0].split('#')[0].rstrip('/') != url:
                async def navigate_project():
                    if hasattr(session,'_safe_editor'):
                        await session._safe_editor(preferred_page)
                    try:
                        await preferred_page.goto(url, wait_until='domcontentloaded', timeout=30000)
                    except PlaywrightTimeout as exc:
                        raise TimeoutError('project_page_not_ready') from exc
                await recover_preparation(navigate_project,reason='project_navigation')
        async def require_empty_editor(page):
            if hasattr(session, '_safe_editor'):
                await session._safe_editor(page)
                return
            boxes = page.locator(s.COMPOSER)
            for index in range(await boxes.count()):
                if (await boxes.nth(index).inner_text()).strip():
                    raise FlowError('existing_flow_draft')
            for selector in (s.BOUND_CHIP, s.MENTION_CHIP):
                if await page.locator(selector).count():
                    raise FlowError('existing_flow_attachments')

        baseline = None
        async def refresh_before_activation(page):
            async def refresh():
                nonlocal baseline
                await require_empty_editor(page)
                if page.url.split('?')[0].split('#')[0].rstrip('/') != url:
                    raise FlowError('task_window_project_unconfirmed')
                try:
                    response, baseline = await cls._reload_baseline(page, project_id)
                except PlaywrightTimeout as exc:
                    raise TimeoutError('project_page_not_ready') from exc
                if hasattr(type(session), 'check_page_activity'):
                    await session.check_page_activity(page)
                if response is not None and not response.ok:
                    raise FlowError('project_page_not_ready')
                if page.url.split('?')[0].split('#')[0].rstrip('/') != url:
                    raise FlowError('task_window_project_unconfirmed')
                record('project_page_reload', reason='before_activation')
            await recover_preparation(refresh, reason='refresh_before_activation', attempts=1)

        page, target = await find_flow_page(context=session.context,
            account_key=hashlib.sha256(profile.encode()).hexdigest(),
            desired_url=url, layout_call=call, preferred_page=preferred_page,
            before_activation=refresh_before_activation)
        driver = WaylandDesktopDriver(gui_env())
        if not await driver.activate_and_confirm(target):
            raise FlowError('desktop_focus_unconfirmed')
        await page.bring_to_front()
        if not await driver._os_focus_confirmed(target):
            raise FlowError('desktop_focus_unconfirmed')
        if page.url.split('?')[0].split('#')[0].rstrip('/') != url:
            raise FlowError('task_window_project_unconfirmed')
        record('flow_page_activated')
        await require_empty_editor(page)
        flow = cls(page, project_id, session)
        flow.before_media_ids = baseline
        flow._foreground_lease, flow._foreground_driver, flow._foreground_target = lease, driver, target
        async def ready_once():
            try:
                await flow.ready()
            except FlowError as exc:
                raise TimeoutError('project_page_not_ready') from exc
        async def restore_page():
            # Recheck the retained window; never erase a draft while repairing navigation.
            await require_empty_editor(page)
            record('project_page_reload')
            await page.goto(flow.url,wait_until='domcontentloaded',timeout=30000)
        await recover_preparation(ready_once,reason='project_page_ready',repair=restore_page)
        return flow

    @contextlib.asynccontextmanager
    async def foreground_interaction(self):
        """Queue later UI recovery work; passive result waits do not use it."""
        if self._foreground_lease is None:
            yield
            return
        async with self._foreground_lease.interaction(
                self._foreground_driver, self._foreground_target, self.page):
            yield

    # --- page state -------------------------------------------------------------------
    async def ready(self, timeout_s: float = 30) -> None:
        if hasattr(type(self._session), 'check_page_activity'):
            await self._session.check_page_activity(self.page)
        try:
            if self._foreground_lease and self._foreground_lease.active:
                await self.dismiss_flow_changelog()
            await self._leave_agent_mode(timeout_s)
            await self.page.locator(s.READY).first.wait_for(
                state="visible", timeout=timeout_s * 1000
            )
        except Exception as exc:
            raise FlowError(
                f"the Flow project did not become ready ({self.page.url}); "
                "is the profile signed in?"
            ) from exc
        await self.clear_blockers()

    async def dismiss_flow_changelog(self) -> bool:
        """Dismiss only Flow's identified update notice, never an arbitrary dialog."""
        from urllib.parse import urlparse
        if urlparse(self.page.url).hostname != 'flow.google.com':
            return False
        dialogs = self.page.locator("[role='dialog']:has(flow-change-log-modal)")
        visible = [dialogs.nth(i) for i in range(await dialogs.count())
                   if await dialogs.nth(i).is_visible()]
        if len(visible) != 1:
            return False
        dialog = visible[0]
        frame = dialog.locator('flow-change-log-modal iframe')
        if await frame.count() != 1:
            return False
        src = urlparse((await frame.get_attribute('src')) or '')
        if (src.scheme != 'https' or src.hostname != 'www.gstatic.com'
                or not src.path.startswith('/aitestkitchen/website/flow/changelogs/')):
            return False
        buttons = dialog.get_by_role('button', name=re.compile(r'^(?:开始使用|Get started)$', re.I))
        if await buttons.count() != 1 or not await buttons.first.is_visible():
            return False
        await buttons.first.click(timeout=5000)
        await dialog.wait_for(state='hidden', timeout=5000)
        return True

    async def _leave_agent_mode(self, timeout_s: float) -> None:
        """Close the agent panel and leave agent mode, where the account has them."""
        ready = self.page.locator(s.READY).first
        for _ in range(int(timeout_s * 2)):
            if self._foreground_lease and self._foreground_lease.active:
                await self.dismiss_flow_changelog()
            if await ready.is_visible():
                return
            for selector in (s.AGENT_PANEL_CLOSE, s.AGENT_CHIP_ON):
                button = self.page.locator(selector).first
                if await button.count() and await button.is_visible():
                    await button.click()
                    await self.page.wait_for_timeout(500)
            await self.page.wait_for_timeout(500)

    async def clear_blockers(self) -> None:
        # During a managed task, close only identified notices, never arbitrary dialogs.
        selectors = (s.COOKIE_REJECT,) if self._foreground_lease else (s.COOKIE_REJECT, s.DIALOG_CLOSE)
        for selector in selectors:
            button = self.page.locator(selector).first
            if await button.count() and await button.is_visible():
                await button.click()
                await self.page.wait_for_timeout(300)

    async def reload(self) -> None:
        await self.page.goto(self.url, wait_until="domcontentloaded")
        await self.ready()

    async def attachments(self) -> int:
        return (
            await self.page.locator(s.BOUND_CHIP).count()
            + await self.page.locator(s.MENTION_CHIP).count()
        )

    async def reset(self) -> None:
        """Close popups and empty the prompt box: text and every attached reference."""
        await self.page.keyboard.press("Escape")
        clear = self.page.locator(s.BOX_CLEAR).first
        if await clear.count() and await clear.is_visible():
            await clear.click()
        deadline = time.monotonic() + 3
        while await self.attachments() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if await self.attachments():
            await self.reload()

    # --- settings ---------------------------------------------------------------------
    async def _settings_pane(self) -> Locator:
        pane = self.page.locator(s.SETTINGS_PANE)
        for _ in range(4):
            if await pane.count():
                return pane.first
            await self.page.locator(s.READY).first.click()
            try:
                await pane.first.wait_for(state="visible", timeout=1500)
            except Exception:
                await self.page.wait_for_timeout(300)
        await pane.first.wait_for(state="visible", timeout=3000)
        return pane.first

    async def _radio(
        self, pane: Locator, *, icon: str | None = None, text: str | re.Pattern[str] | None = None
    ) -> None:
        radios = pane.locator(s.RADIO)
        target = (
            radios.filter(has=self.page.locator(f"mat-icon:text-is('{icon}')"))
            if icon
            else radios.filter(has_text=text)
        )
        if await target.count() != 1 or not await target.is_enabled():
            raise FlowError(f"Flow offers no option {icon or text!r} here")
        if await target.get_attribute("aria-checked") != "true":
            await target.click(timeout=5000)
            await expect(target).to_have_attribute('aria-checked', 'true', timeout=3000)

    async def _open_menu(self, button: Locator) -> Locator:
        await button.click(timeout=5000)
        menu_id = await button.get_attribute('aria-controls')
        overlay = self.page.locator(s.OVERLAY)
        if menu_id and re.fullmatch(r'[A-Za-z0-9_-]+', menu_id):
            overlay = overlay.locator(f'[id="{menu_id}"]')
        return overlay

    async def _menu_choice(self, button: Locator, role: str, pattern: re.Pattern[str], *,
                           label_selector: str | None = None) -> bool:
        menu = await self._open_menu(button)
        items = menu.get_by_role(role)
        item = (items.filter(has=self.page.locator(label_selector).filter(has_text=pattern))
                if label_selector else items.filter(has_text=pattern))
        try:
            await item.first.wait_for(state='visible', timeout=5000)
            if await item.count() == 1 and await item.is_enabled():
                await item.click(timeout=5000)
                return True
        except PlaywrightTimeout:
            pass
        await self.page.keyboard.press('Escape')
        return False

    async def _model_button(self, pane: Locator) -> Locator:
        button = pane.locator(s.MODEL_FAMILY_BUTTON)
        if not await button.count():
            button = pane.locator(s.MODEL_MENU_BUTTON).filter(has_not=self.page.locator(s.ASPECT_MENU_LABEL))
        if await button.count() != 1:
            raise FlowError('the Flow model menu could not be uniquely identified')
        return button

    async def _model(self, pane: Locator, label: str) -> None:
        button = await self._model_button(pane)
        selected = re.compile(r'(?<!\w)' + re.escape(label) + r'\s*(?:arrow_drop_down\s*)?$')
        if selected.search(await button.inner_text()):
            return
        if not await self._menu_choice(button, 'menuitem', offered_model_pattern(label)):
            raise FlowModelUnavailable(f"the model {label!r} is not offered on this account")
        await expect(button).to_have_text(selected, timeout=4000)

    async def _aspect(self, pane: Locator, aspect) -> None:
        button = pane.locator(s.ASPECT_MENU_BUTTON)
        if not await button.count() and aspect.icon:
            await self._radio(pane, icon=aspect.icon)
            return
        if await button.count() != 1:
            raise FlowError('the Flow aspect ratio menu could not be uniquely identified')
        label = button.locator(s.ASPECT_MENU_LABEL)
        if await label.inner_text() == aspect.value:
            return
        pattern = re.compile(r'^\s*' + re.escape(aspect.value) + r'\s*$')
        if not await self._menu_choice(button, 'menuitemradio', pattern, label_selector='.label'):
            raise FlowError(f'Flow does not offer the {aspect.value} aspect ratio')
        await expect(label).to_have_text(aspect.value, timeout=4000)

    async def _close_image_settings(self, pane: Locator) -> None:
        # After choosing a nested option the first Escape can close its menu only.
        for _ in range(2):
            if not await pane.count():
                return
            await self.page.keyboard.press('Escape')
            try:
                await pane.wait_for(state='hidden', timeout=800)
                return
            except PlaywrightTimeout:
                continue
        await pane.wait_for(state='hidden', timeout=3000)

    async def apply_image_options(self, options: ImageOptions) -> None:
        pane = await self._settings_pane()
        try:
            await self._radio(pane, icon=s.MODE_IMAGE)
            await self._model(pane, options.model.label)
            await self._aspect(pane, options.aspect)
            if options.resolution:
                await self._radio(pane, text=re.compile(r'^\s*' + options.resolution + r'\s*$'))
            if options.effort:
                label = {'low': '低', 'medium': '中', 'high': '高'}[options.effort]
                await self._radio(pane, text=re.compile(rf'^\s*(?:{options.effort}|{label})\s*$', re.I))
            await self._radio(pane, text=count_pattern(options.count))
        except Exception:
            with contextlib.suppress(PlaywrightError):
                await self._close_image_settings(pane)
            raise
        await self._close_image_settings(pane)

    async def apply_video_options(self, options: VideoOptions) -> int | None:
        """Set every video option; returns the credit price the pane shows, if readable."""
        pane = await self._settings_pane()
        await self._radio(pane, icon=s.MODE_VIDEO)
        await self._radio(pane, icon=options.mode.icon)
        await self._model(pane, options.model.label)
        await self._aspect(pane, options.aspect)
        if options.resolution:
            await self._radio(pane, text=options.resolution)
        if options.duration:
            if options.model.duration_control == 'slider':
                await self._duration_slider(pane, options.duration)
            else:
                await self._radio(pane, text=duration_pattern(options.duration))
        await self._radio(pane, text=count_pattern(options.count))
        await self.page.wait_for_timeout(200)
        price = credit_price(await pane.inner_text())
        await self.page.keyboard.press("Escape")
        await self.page.wait_for_timeout(250)
        return price

    async def _duration_slider(self, pane, seconds: int) -> None:
        """Omni 1.2 exposes duration as an ARIA slider (3-15 s): focus it, step with
        arrow keys, and confirm the value the control reports."""
        try:
            dump = await pane.evaluate('(el) => el.outerHTML')
            (Path.home() / '.local/state/creative-unified-workbench/duration-pane-dump.html').write_text(dump, encoding='utf-8')
        except Exception:
            pass
        handle = pane.locator('input[type=range]').first
        try:
            await handle.wait_for(state='visible', timeout=4000)
        except Exception as exc:
            raise FlowError('the duration slider was not found for this model') from exc
        lo = int(await handle.get_attribute('min') or 0)
        hi = int(await handle.get_attribute('max') or 12)
        value = int(await handle.input_value() or lo)
        match = re.search(r'(\d+)\s*秒', await pane.inner_text())
        offset = (int(match.group(1)) - value) if match else 3
        target = max(lo, min(hi, seconds - offset))
        await handle.evaluate('(el, v) => { el.value = v; el.dispatchEvent(new Event("input", {bubbles: true})); el.dispatchEvent(new Event("change", {bubbles: true})); }', target)
        await self.page.wait_for_timeout(250)
        match = re.search(r'(\d+)\s*秒', await pane.inner_text())
        if not match or int(match.group(1)) != seconds:
            raise FlowError(f'the duration slider shows {(match.group(1) if match else "?")!r}, wanted {seconds} s')

    # --- media ------------------------------------------------------------------------
    async def _open_file_chooser(self) -> FileChooser:
        """Ctrl+U opens the upload chooser, but not while the prompt box has focus (there it
        means underline). Leave the box first; fall back to the toolbar's add menu."""
        await self.page.keyboard.press("Escape")
        await self.page.evaluate("() => document.activeElement && document.activeElement.blur()")
        try:
            async with self.page.expect_file_chooser(timeout=2500) as chooser_info:
                await self.page.keyboard.press("Control+U")
            return await chooser_info.value
        except Exception:
            pass
        await self.page.locator(s.TOOLBAR_ADD).first.click()
        item = self.page.locator(s.MENU_UPLOAD).first
        await item.wait_for(state="visible", timeout=5000)
        async with self.page.expect_file_chooser(timeout=8000) as chooser_info:
            await item.click()
        return await chooser_info.value

    async def upload(
        self, files: Sequence[Path], timeout_s: float = 90, *, dialog_handler=None
    ) -> list[replies.UploadResult]:
        """Upload files through one file chooser, in the order given."""
        log.info("upload %d file(s)", len(files))
        async with ReplyWatch(self.page, [UPLOAD_RPC]) as watch:
            chooser = await self._open_file_chooser()
            await chooser.set_files([str(f) for f in files])
            deadline = time.monotonic() + timeout_s
            dialog_handled = False
            while len(watch.bodies) < len(files) and time.monotonic() < deadline:
                dialogs = self.page.get_by_role('dialog').filter(visible=True)
                if await dialogs.count():
                    if dialog_handler is None or dialog_handled or not await dialog_handler(dialogs):
                        raise ReferenceUploadBlocked("Flow 上传被弹窗拦截，请在原账号窗口核对。")
                    dialog_handled = True
                await watch.wait(1.0)
        results: list[replies.UploadResult] = []
        for _rpc_id, status, text in watch.bodies:
            try:
                results.append(replies.upload_result(be.parse_reply(text, UPLOAD_RPC)))
            except be.RpcError as exc:
                _raise_for_refusal(exc, status)
        if len(results) < len(files):
            raise PartialUpload(f"only {len(results)} of {len(files)} uploads finished", results)
        await self._wait_for_tiles([r.media_id for r in results])
        by_name = {r.name: r for r in results}
        ordered = [by_name.get(Path(f).name) for f in files]
        return [r for r in ordered if r] if all(ordered) else results

    async def _wait_for_tiles(self, media_ids: Sequence[str], timeout_s: float = 60) -> None:
        """Wait until new uploads have their own grid tiles.

        Flow first shows an upload as a "100%" placeholder without its media id, so the
        tile menus (start frame, add to prompt) cannot reach it yet. In a new project the
        placeholder stayed for over 10 s. New tiles appear at the top of the grid.
        """
        started = time.monotonic()
        waiting = list(media_ids)
        while True:
            waiting = [m for m in waiting if not await self.page.locator(s.media_image(m)).count()]
            if not waiting:
                break
            if time.monotonic() - started > timeout_s:
                log.warning("uploads still without a tile after %.0f s: %s", timeout_s, waiting)
                return
            await self.page.evaluate(SCROLL_TOP_JS, s.GRID_SCROLLER)
            await asyncio.sleep(0.5)
        log.info("uploads on the grid after %.1f s", time.monotonic() - started)

    async def _media_img(self, media_id: str) -> Locator:
        """The grid image of ``media_id``, scrolling the grid until it is rendered."""
        img = self.page.locator(s.media_image(media_id)).first
        if await img.count():
            return img
        started = time.monotonic()
        hint = self.positions.get(media_id)
        found = await self.page.evaluate(SCAN_JS, [s.media_image(media_id), s.GRID_SCROLLER, hint])
        if found:
            log.info("found %s on the grid in %.1f s", media_id, time.monotonic() - started)
            if await img.count():
                return img
        raise AssetNotFound(f"media {media_id} is not on the project grid")

    async def _pick_by_name(self, media_id: str) -> bool:
        """Attach ``media_id`` from the prompt box's picker by searching its display name.

        Only used when the name is known and unique (uploads are named after their
        content hash), which avoids scrolling a large grid. False when the picker does
        not offer exactly one match; nothing is attached then.
        """
        name = self.names.get(media_id)
        if not name:
            return False
        await self.page.locator(s.PICKER_OPEN).first.click()
        search = self.page.locator(s.PICKER_SEARCH).first
        try:
            await search.wait_for(state="visible", timeout=5000)
        except Exception:
            await self.page.keyboard.press("Escape")
            return False
        await search.fill(name)
        items = self.page.locator(s.PICKER_ITEM).filter(has_text=name)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and await items.count() != 1:
            await asyncio.sleep(0.2)
        if await items.count() != 1:
            await self.page.keyboard.press("Escape")
            return False
        before = await self.attachments()
        await items.first.click(timeout=5000)
        add = self.page.locator(s.PICKER_ADD).filter(visible=True)
        deadline = time.monotonic() + 8
        confirmed = False
        while time.monotonic() < deadline:
            if await self.attachments() == before + 1:
                log.info("attached %s (%s) from the picker", media_id, name)
                return True
            if not confirmed and await add.count() == 1:
                try:
                    if await add.is_enabled(timeout=500):
                        await add.click(timeout=900)
                        confirmed = True
                except PlaywrightTimeout:
                    # A direct bind can close the picker during the click.
                    pass
            await asyncio.sleep(0.12)
        await self.page.keyboard.press("Escape")
        raise FrameSelectionError('未确认参考素材已绑定，未提交生成。')

    async def _tile_menu(self, media_id: str, item_selector: str) -> None:
        img = await self._media_img(media_id)
        tile = img.locator(f"xpath=ancestor::{s.IMAGE_TILE}[1]")
        await img.hover()
        await tile.locator(s.TILE_MENU).first.click()
        item = self.page.locator(item_selector).first
        await item.wait_for(state="visible", timeout=5000)
        await item.click()

    async def _wait_attachments(self, at_least: int, timeout_s: float = 6) -> None:
        deadline = time.monotonic() + timeout_s
        while await self.attachments() < at_least:
            if time.monotonic() > deadline:
                raise FlowError("the reference did not attach to the prompt box")
            await asyncio.sleep(0.05)

    async def attach_reference(self, media_id: str) -> None:
        log.info("attach reference %s", media_id)
        before = await self.attachments()
        visible = await self.page.locator(s.media_image(media_id)).count()
        if not visible and await self._pick_by_name(media_id):
            await self._wait_attachments(before + 1)
            return
        await self._tile_menu(media_id, s.MENU_ADD_TO_PROMPT)
        await self._wait_attachments(before + 1)

    async def set_start_frame(self, media_id: str) -> None:
        """Animate from this image: switches to video / Frames with it as the start frame."""
        log.info("start frame %s", media_id)
        await self._tile_menu(media_id, s.MENU_ANIMATE)
        await self._wait_attachments(1)

    async def set_end_frame(self, media_id: str) -> None:
        log.info("end frame %s", media_id)
        frames = self.page.locator(s.FRAME_SLOTS)
        if await frames.count() != 2 or await frames.first.locator(s.FRAME_IMAGE).count() != 1:
            raise FrameSelectionError('未确认首帧和尾帧槽位，未提交生成。')
        slot = frames.nth(1)
        empty = slot.locator('button.empty-chip')
        if await empty.count() != 1:
            raise FrameSelectionError('尾帧槽已有素材，无法安全替换，未提交生成。')

        grid_image = self.page.locator(s.media_image(media_id))
        title = self.names.get(media_id)
        token = None
        if await grid_image.count() or not title:
            img = await self._media_img(media_id)
            token = _asb_token(await img.get_attribute('src', timeout=2500) or '')
            title = title or await img.evaluate(TILE_TITLE_JS)
        if token is None and not title:
            raise FrameSelectionError('尾帧素材缺少可核对的缩略图和名称，未提交生成。')

        try:
            await empty.click(timeout=5000)
            items = self.page.locator(s.PICKER_ITEM).filter(visible=True)
            if token:
                thumbnail = self.page.locator(f'img[src*={json.dumps(f"/asb/{token}")}]')
                match = items.filter(has=thumbnail)
            else:
                match = items.filter(has_text=title)
            if not await match.count() and title:
                await self.page.locator(s.PICKER_SEARCH).first.fill(title, timeout=5000)
            await match.first.wait_for(state='visible', timeout=6000)
            if await match.count() != 1:
                raise FrameSelectionError('素材选择器找到了多个尾帧候选，未提交生成。')
            preview = match.locator('img')
            if await preview.count() != 1:
                raise FrameSelectionError('无法确认候选尾帧的缩略图，未提交生成。')
            preview_id, preview_src = await preview.evaluate('(img) => [img.dataset.mediaId, img.src]', timeout=2500)
            preview_token = _asb_token(preview_src or '')
            if ((preview_id and preview_id != media_id) or (token and preview_token != token)
                    or not (preview_id or preview_token)):
                raise FrameSelectionError('素材选择器中的图片与指定尾帧不一致，未提交生成。')
            await match.click(timeout=5000)
            await self._confirm_end_frame(slot, media_id, preview_token)
        except PlaywrightTimeout as exc:
            await self.page.keyboard.press('Escape')
            raise FrameSelectionError('尾帧选择器等待超时，未提交生成。') from exc
        except FlowError:
            await self.page.keyboard.press('Escape')
            raise

    async def _confirm_end_frame(self, slot: Locator, media_id: str, token: str | None) -> None:
        # Some picker entries bind immediately, others keep the Add to prompt button.
        # The new chip can appear before its thumbnail or validation has finished.
        bound = slot.locator(s.FRAME_IMAGE)
        invalid = slot.locator("button.chip-container-disabled mat-icon:text-is('error')")
        confirm = self.page.locator(s.PICKER_ADD).filter(visible=True)
        empty = slot.locator('button.empty-chip')
        deadline = time.monotonic() + 8
        clicked = False
        while time.monotonic() < deadline:
            try:
                if await invalid.count():
                    raise FlowError('Flow 标记所选尾帧不可用，未提交生成。')
                if await bound.count() == 1:
                    bound_id, bound_src = await bound.evaluate('(img) => [img.dataset.mediaId, img.src]', timeout=500)
                    if bound_id == media_id or (not bound_id and token and _asb_token(bound_src or '') == token):
                        return
                if not clicked and await empty.count() == 1 and await confirm.count() == 1:
                    if await confirm.is_enabled(timeout=500):
                        await confirm.click(timeout=900)
                        clicked = True
            except PlaywrightTimeout:
                # Re-read the slot if the picker disappeared mid-click.
                pass
            await asyncio.sleep(0.12)
        raise FrameSelectionError('尾帧槽未确认已绑定指定素材，未提交生成。')

    # --- generate ---------------------------------------------------------------------
    async def _type_and_submit(
        self, prompt: str, on_submit: Callable[[], None] | None = None
    ) -> None:
        lease = self._foreground_lease
        reserved = bool(lease and lease.active)
        if reserved:
            await self.dismiss_flow_changelog()
        warning = self.page.locator(s.CREDITS_WARNING).first
        if await warning.is_visible():
            raise InsufficientCredits("flow_insufficient_credits")
        # Opt in explicitly; without this local marker the original path is unchanged.
        from pathlib import Path
        marker = Path.home() / '.local/state/creative-unified-workbench/foreground-input-enabled'
        if not marker.is_file() or marker.is_symlink():
            composer = self.page.locator(s.COMPOSER).first
            await composer.click()
            await self.page.keyboard.press("Control+End")
            await self.page.keyboard.insert_text(prompt)
            submit = self.page.locator(s.SUBMIT).first
            deadline = time.monotonic() + 5
            while True:
                if await warning.is_visible():
                    raise InsufficientCredits("flow_insufficient_credits")
                if await submit.is_visible() and not await submit.is_disabled(timeout=500):
                    break
                if time.monotonic() > deadline:
                    raise FlowError("the generate button stayed disabled")
                await asyncio.sleep(0.05)
            # Persist the ambiguity boundary *before* the click; if the write fails,
            # do not submit anything. A lost reply after this point is not a failure.
            if on_submit is not None:
                on_submit()
            if reserved:
                lease.mark_submit_click()
            await submit.click()
            return
        # This function runs only inside the existing account/profile lock.
        # The queue serializes foreground focus and clipboard access across both businesses.
        import sys
        from pathlib import Path
        shared = str(Path.home() / '.local/share/creative-unified-workbench')
        if shared not in sys.path:
            sys.path.insert(0, shared)
        from desktop_layout import call, gui_env
        from foreground_queue import ForegroundQueue
        from flow_window_binding import find_flow_target
        from provider_paste_hooks import flow_submit
        from wayland_desktop_driver import WaylandDesktopDriver
        queue = ForegroundQueue(Path.home() / '.local/state/creative-unified-workbench/foreground-input')
        target = self._foreground_target if reserved else await find_flow_target(self.session, self.page, call)
        composer = self.page.locator(s.COMPOSER).first
        await flow_submit(page=self.page, composer=composer,
            submit_button=self.page.locator(s.SUBMIT).first,
            credits_warning=self.page.locator(s.CREDITS_WARNING),
            target=target, prompt=prompt, queue=queue,
            driver=WaylandDesktopDriver(gui_env()), on_submit=on_submit, reserved=reserved,
            on_click=lease.mark_submit_click if reserved else None)
        if reserved:
            await lease.release()

    async def ready_image_ids(self, submitted: float, *, require_load: bool = False) -> set[str]:
        """A rendered tile is a signal to verify, never a receipt by itself."""
        if self.page.url.split('?')[0].split('#')[0].rstrip('/') != self.url:
            return set()
        ids = await self.page.evaluate("""({selector, since, requireLoad}) => {
          const origin = performance.timeOrigin;
          if (requireLoad && origin > since) return [];
          return [...document.querySelectorAll(selector)].filter(img => {
            if (!img.complete || !img.naturalWidth || !img.naturalHeight) return false;
            if (!requireLoad) return true;
            const src = new URL(img.currentSrc, location.href);
            return src.origin === location.origin && src.pathname.startsWith('/asb/') &&
              performance.getEntriesByName(img.currentSrc, 'resource').some(r =>
                origin + r.startTime >= since && r.responseEnd > 0 && r.responseStatus === 200);
          }).map(img => img.getAttribute('data-media-id'));
        }""", {"selector": s.IMAGE_TILE + " img[data-media-id]", "since": submitted * 1000,
               "requireLoad": require_load})
        return {mid for mid in ids if replies.is_uuid(mid)}

    async def _probe_image_project(self, prompt, submitted, count, observed, on_ids, *, media_ids=(), why="checking project"):
        """Read the same project in a disposable tab. Never reload the generating tab."""
        if self.page.url.split('?')[0].split('#')[0].rstrip('/') != self.url:
            raise FlowError("task_window_project_unconfirmed")
        async with self.foreground_interaction():
            tab = await self.page.context.new_page()
            try:
                other = FlowPage(tab, self.project_id, self._session)
                items = await other.recover_project_images(
                    prompt, self.before_media_ids, submitted, time.time(), count, why,
                    media_ids=media_ids, observed=observed, on_ids=on_ids,
                )
                self.recovered_images.update(other.recovered_images)
                return items
            finally:
                with contextlib.suppress(PlaywrightError):
                    await tab.close()

    async def _wait_for_images(self, watch, prompt, count, submitted, before, timeout_s, on_ids):
        """Race the old direct reply against evidence in the current Flow project."""
        start = time.monotonic()
        deadline = start + timeout_s
        next_probe = start
        failures = 0
        # A hidden or virtualized grid may not render a new tile at all.
        next_list = start + 40
        # A cancelled response can precede the first rendered tile. Continue
        # watching the original project even if the old RPC body was lost.
        while time.monotonic() < deadline:
            if self._verified_image_reply(watch) is not None:
                break
            now = time.monotonic()
            if now >= next_probe:
                next_probe = now + 1
                observed = set()
                with contextlib.suppress(PlaywrightError, asyncio.TimeoutError):
                    async with asyncio.timeout(2):
                        observed = await self.ready_image_ids(
                            submitted, require_load=self.before_media_ids is None) - before
                if len(observed) >= count or (now >= next_list and self.before_media_ids is not None):
                    next_list = now + 60
                    if self._verified_image_reply(watch) is not None:
                        break
                    try:
                        async with asyncio.timeout(min(25, max(0, deadline - time.monotonic()))):
                            items = await self._probe_image_project(
                                prompt, submitted, count, observed, on_ids)
                        if self._verified_image_reply(watch) is not None:
                            break
                        record_recovery("original_image_early_delivery", count=len(items))
                        return items
                    except (FlowError, PlaywrightError, OSError, ValueError, asyncio.TimeoutError) as exc:
                        # Project updates can lag the first thumbnail. Keep waiting on
                        # this one submission; never interpret a failed read as refusal.
                        failures += 1
                        next_probe = time.monotonic() + min(8 * failures, 45)
                        log.info("image verification deferred (%s)", type(exc).__name__)
            await watch.wait(min(1.0, max(0, deadline - time.monotonic())))
        return None

    @staticmethod
    def _verified_image_reply(watch):
        return next((i for i, (rpc, _, _) in enumerate(watch.bodies)
                     if rpc == IMAGE_RPC and watch.verified_submit(i, rpc)), None)

    async def generate_images(
        self, prompt: str, count: int = 1, timeout_s: float | None = None,
        *, on_submit: Callable[[], None] | None = None,
        on_ids: Callable[[list[str]], None] | None = None,
    ) -> list[replies.ImageResult]:
        """Submit once. Accept a verified reply or a checked result in the same project."""
        if timeout_s is None:
            timeout_s = env_seconds("STUDIOWRIGHT_IMAGE_TIMEOUT_S", 240)
        before = await self._before_generation()
        self.visible_before_media_ids = set(before)
        accepted = set()
        submitted = time.time()

        def remember(ids):
            if accepted and set(ids) != accepted:
                raise FlowError("conflicting image receipts, do not resubmit")
            if not accepted:
                accepted.update(ids)
                if on_ids:
                    on_ids(sorted(accepted))

        async with ReplyWatch(self.page, [IMAGE_RPC]) as watch:
            def before_submit() -> None:
                nonlocal submitted
                submitted = time.time()
                if on_submit is not None:
                    on_submit()
                watch.mark_submit()
            await self._type_and_submit(prompt, before_submit)
            log.info("image submitted; waiting for Flow's reply or verified project output")
            early = await self._wait_for_images(watch, prompt, count, submitted, before, timeout_s, remember)
            if early is not None:
                return early
        index = self._verified_image_reply(watch)
        if index is not None:
            _rpc_id, status, text = watch.bodies[index]
            try:
                payload = be.parse_reply(text, IMAGE_RPC)
            except be.RpcError as exc:
                if count == 1 and any(UNUSUAL in reason for reason in exc.reasons):
                    raise SubmissionRejectedUnusual(str(exc), reply=exc, http_status=status) from exc
                _raise_for_refusal(exc, status)
                raise
            except be.MissingReply:
                watch.unreadable.append(IMAGE_RPC)
            else:
                results = [item for item in replies.image_results(payload)
                           if item.media_id not in before and replies.is_uuid(item.media_id)]
                if 200 <= status < 300 and results:
                    remember({item.media_id for item in results})
                    if len(accepted) == count:
                        return results
                if not payload:
                    raise GenerationRefused("Flow answered without any image")
                # Response format changed. Look up the original, never submit again.
                watch.unreadable.append(IMAGE_RPC)
        why = (
            "Flow's image reply could not be read"
            if watch.unreadable
            else f"no image reply within {timeout_s:.0f} s"
        )
        log.warning("%s; looking for the new image in the project", why)
        record_recovery('original_image_result_lookup')
        observed = set()
        if self.before_media_ids is None and not accepted:
            observed = await self.ready_image_ids(submitted, require_load=True) - before
            if len(observed) < count:
                raise FlowError(f"{why}, missing project baseline, do not resubmit")
        # Retain the original document even on timeout. A late load on that
        # document is evidence for the background lookup.
        return await self._probe_image_project(prompt, submitted, count, observed, remember,
                                               media_ids=accepted, why=why)

    async def recover_project_images(self, prompt, before, submitted, until, count, why, *,
                                     media_ids=(), observed=(), on_ids=None):
        """Read an existing result only. No prompt input, generation or retry here."""
        accepted = set(media_ids)
        require_load = before is None and not accepted
        if (accepted and len(accepted) != count) or (require_load and len(observed) < count):
            raise FlowError(f"{why}, missing project baseline or incomplete IDs, do not resubmit")
        captured = {}
        offsets = []

        def observe(response):
            if response.request.resource_type == "image" and response.status == 200:
                captured[response.url] = response
            elif require_load and LIST_RPC in response.url:
                offset = _server_offset_upper(response)
                if offset is not None:
                    offsets.append(offset)

        self.page.on("response", observe)
        try:
            async with ReplyWatch(self.page, [LIST_RPC], after_navigation_to=self.url) as watch:
                await self.page.goto(self.url, wait_until="domcontentloaded")
                await self.page.locator(s.READY).first.wait_for(timeout=20000)
                deadline = time.monotonic() + 15
                while not watch.bodies and not watch.unreadable and time.monotonic() < deadline:
                    await watch.wait(.5)
            if self.page.url.split('?')[0].split('#')[0].rstrip('/') != self.url:
                raise FlowError("task_window_project_unconfirmed")
            if require_load and not offsets:
                raise FlowError(f"{why}, server time unconfirmed, do not resubmit")
            # With a full inventory or verified IDs, a slow list request must
            # not move the lower bound past an already identified image.
            since = submitted + max(offsets) if require_load else submitted - CLOCK_SLACK_S
            matches = {}
            for _, status, text in watch.bodies:
                if not 200 <= status < 300:
                    continue
                try:
                    payload = be.parse_reply(text, LIST_RPC)
                except (be.RpcError, be.MissingReply):
                    continue
                matches.update(replies.matching_images(payload, self.project_id, prompt, before or set(),
                                                      since, until + CLOCK_SLACK_S))
            if accepted:
                matches = {mid: item for mid, item in matches.items() if mid in accepted}
            if (not matches or len(matches) != count or (accepted and set(matches) != accepted)
                    or (require_load and not set(matches).issubset(observed))):
                raise FlowError(f"{why}, cannot uniquely match project images, do not resubmit")
            if on_ids:
                on_ids(sorted(matches))
            # Capture every native grid image before navigating to any legacy edit view.
            for item in matches.values():
                try:
                    data = await self._grid_image_bytes(item, captured)
                except (PlaywrightError, OSError, ValueError, asyncio.TimeoutError):
                    data = None
                if data:
                    self.recovered_images[item.media_id] = data
            for item in matches.values():
                if item.media_id not in self.recovered_images and self._session is not None:
                    try:
                        data = await self._grid_original_image_bytes(item)
                    except (PlaywrightError, OSError, ValueError, RuntimeError, asyncio.TimeoutError):
                        data = None
                    if data:
                        self.recovered_images[item.media_id] = data
                        record_recovery("original_image_grid_download", width=item.width, height=item.height)
            results = []
            for item in matches.values():
                if item.media_id in self.recovered_images:
                    results.append(item)
                    continue
                urls = await self.edit_view_urls(item.media_id, workflow_id=item.workflow_id)
                if not urls.get("image"):
                    raise FlowError(f"{why}, matched image {item.media_id} but download unavailable, do not resubmit")
                results.append(replies.ImageResult(item.media_id, urls["image"], item.width, item.height,
                                                   item.workflow_id, recovered=True))
            record_recovery("original_image_result_matched", count=len(results))
            return results
        finally:
            self.page.remove_listener("response", observe)
            if self.page.url != self.url:
                with contextlib.suppress(FlowError, PlaywrightError):
                    await self.reload()

    async def _grid_image_bytes(self, item, captured):
        if not item.width or not item.height or item.width * item.height > 40000000:
            return None
        tile = self.page.locator(f"{s.IMAGE_TILE} {s.media_image(item.media_id)}")
        await tile.first.wait_for(state="visible", timeout=6000)
        if await tile.count() != 1:
            return None
        src, width, height = await asyncio.wait_for(tile.evaluate(
            "async e=>{await e.decode();return [e.currentSrc,e.naturalWidth,e.naturalHeight]}"), 8)
        url = urlsplit(src)
        if ((width, height) != (item.width, item.height) or url.scheme != "https"
                or url.netloc != "flow.google.com" or not url.path.startswith("/asb/")):
            return None
        response = captured.get(src)
        if response:
            data = await asyncio.wait_for(response.body(), 12)
        else:
            response = await self.page.context.request.get(src, timeout=12000, max_redirects=0)
            try:
                if response.status != 200:
                    return None
                data = await response.body()
            finally:
                await response.dispose()
        return self._validated_image(item, data)

    @staticmethod
    def _validated_image(item, data):
        from io import BytesIO
        from PIL import Image

        if not data or len(data) > 30 * 1024 * 1024:
            return None
        with Image.open(BytesIO(data)) as image:
            if (image.format not in ("PNG", "JPEG", "WEBP") or image.size != (item.width, item.height)
                    or getattr(image, "is_animated", False)):
                return None
            image.load()
        return data

    async def _grid_original_image_bytes(self, item):
        """Read the original from the matched tile when the grid serves a thumbnail."""
        if (not replies.is_uuid(item.media_id) or not item.width or not item.height
                or item.width * item.height > 40000000 or self.page.url.split("?")[0].rstrip("/") != self.url):
            return None
        image = self.page.locator(s.media_image(item.media_id))
        tile = self.page.locator(s.IMAGE_TILE).filter(has=image)
        if await tile.count() != 1 or not await tile.is_visible():
            return None
        trigger = tile.locator(s.TILE_MENU)

        async def panel(button):
            # An unrelated open overlay must never supply the download action.
            try:
                await expect(button).to_have_attribute("aria-expanded", "true", timeout=4000)
            except AssertionError as exc:
                raise ValueError("download menu not open") from exc
            name = await button.get_attribute("aria-controls", timeout=2000)
            if not name or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
                raise ValueError("unbound download menu")
            return self.page.locator(f'{s.OVERLAY} [role="menu"][id="{name}"]')

        await tile.hover(timeout=5000)
        await trigger.click(timeout=5000)
        menu = await panel(trigger)
        download = menu.locator(s.MENU_ITEM + s.icon("download"))
        await download.hover(timeout=5000)
        submenu = await panel(download)
        # The size prefix alone also matches paid upscales. Accept only the explicit original.
        original = submenu.locator(s.MENU_ITEM).filter(has_text=re.compile(
            r"^\s*(?:\d+K\s*)?(?:原始大小|original size|original)(?:\s*\(\d+K\))?\s*$", re.I))
        await original.first.wait_for(state="visible", timeout=4000)
        if await original.count() != 1 or not await original.is_enabled():
            return None
        frame = await self.page.context.new_cdp_session(self.page)
        try:
            frame_id = (await frame.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        finally:
            await frame.detach()
        with tempfile.TemporaryDirectory(prefix=".flow-original-", dir=os.getenv("STUDIOWRIGHT_OUTPUT")) as folder:
            async with DownloadCatcher(self.session, Path(folder), frame_id=frame_id) as catcher:
                if (self.page.url.split("?")[0].rstrip("/") != self.url or await tile.count() != 1
                        or await trigger.get_attribute("aria-expanded", timeout=2000) != "true"
                        or await download.get_attribute("aria-expanded", timeout=2000) != "true"):
                    return None
                await original.click(timeout=5000)
                if not await catcher.started(10):
                    return None
                saved = await catcher.saved(30)
                if (len(catcher.names) != 1 or saved.is_symlink() or saved.resolve().parent != Path(folder).resolve()
                        or not saved.is_file() or not 0 < saved.stat().st_size <= 30 * 1024 * 1024):
                    return None
                return self._validated_image(item, saved.read_bytes())

    @staticmethod
    async def _reload_baseline(page: Page, project_id: str):
        """Observe the normal pre-submit refresh. A visible grid alone is incomplete."""
        url = f"{FLOW_ROOT}project/{project_id}"
        async with ReplyWatch(page, [LIST_RPC], after_navigation_to=url) as watch:
            response = await page.reload(wait_until="domcontentloaded", timeout=15000)
            if response is not None and not response.ok:
                return response, None
            # The grid shell may finish loading well before large inventories.
            # Stop immediately on a response and bound the wait for slow projects.
            deadline = time.monotonic() + 15
            while not watch.bodies and not watch.unreadable and time.monotonic() < deadline:
                await watch.wait(.5)
        if watch.unreadable:
            return response, None
        payloads = []
        for _, status, text in watch.bodies:
            if not 200 <= status < 300:
                return response, None
            try:
                payloads.append(be.parse_reply(text, LIST_RPC))
            except (be.RpcError, be.MissingReply):
                return response, None
        return response, replies.project_snapshot_ids(payloads, project_id)

    async def _before_generation(self) -> set[str]:
        visible = await self.grid_media_ids()
        if self.before_media_ids is not None:
            self.before_media_ids.update(visible)
            return self.before_media_ids
        return visible

    async def grid_media_ids(self) -> set[str]:
        """The media ids of the tiles the grid shows now (the newest, near the top)."""
        return {media_id for media_id, _kind, _title in await self.page.evaluate(GRID_TILES_JS)}

    async def list_media(self) -> list[replies.MediaItem]:
        """The project's media, newest first.

        Read from the list Flow loads with the project page (the page is reloaded for it);
        when that reply is missing, from the grid's tiles near the top instead.
        """
        async with ReplyWatch(self.page, [LIST_RPC]) as watch:
            await self.page.goto(self.url, wait_until="domcontentloaded")
            await self.ready()
            deadline = time.monotonic() + 20
            while not watch.bodies and not watch.unreadable and time.monotonic() < deadline:
                await watch.wait(0.5)
        for _rpc_id, _status, text in watch.bodies:
            try:
                items = replies.project_media(be.parse_reply(text, LIST_RPC), self.project_id)
            except (be.RpcError, be.MissingReply):
                continue
            if items:
                return items
        log.info("no readable media list; reading the grid's tiles instead")
        await self.page.evaluate(SCROLL_TOP_JS, s.GRID_SCROLLER)
        await asyncio.sleep(0.5)
        return [
            replies.MediaItem(media_id, kind, title)
            for media_id, kind, title in await self.page.evaluate(GRID_TILES_JS)
        ]

    async def generate_video(
        self,
        prompt: str,
        timeout_s: float = 600,
        *,
        on_ids: Callable[[list[str]], None] | None = None,
        on_submit: Callable[[], None] | None = None,
        on_accepted: Callable[[list[str]], None] | None = None,
        expected_count: int = 1,
    ) -> list[VideoClip]:
        """Submit and follow the clips until Flow offers the files or reports completion.

        Only this click's verified submit response can establish clip identity. Polls
        may update those IDs, but must never introduce a second task's media.
        ``on_ids`` receives a snapshot whenever a new media id is accepted, before URLs
        arrive. ``on_accepted`` requires a verified reply to this click. Observer
        errors are logged without interrupting the generation.
        """
        before = await self._before_generation()
        submitted = time.time()
        async with ReplyWatch(self.page, None) as watch:
            def before_submit() -> None:
                if on_submit is not None:
                    on_submit()
                marker = getattr(watch, 'mark_submit', None)
                if marker is not None:
                    marker()
            await self._type_and_submit(prompt, before_submit)
            log.info("video submitted; following the project's replies")
            deadline = time.monotonic() + timeout_s
            new_ids: set[str] = set()
            records: dict[str, replies.VideoRecord] = {}
            urls: dict[str, dict[str, str]] = {}
            seen = 0
            while time.monotonic() < deadline:
                await watch.wait(2.0)
                for rpc_id, http_status, text in watch.bodies[seen:]:
                    seen += 1
                    submission = rpc_id in VIDEO_SUBMIT_RPCS
                    if submission and not watch.verified_submit(seen - 1, rpc_id):
                        continue
                    if not submission and not new_ids:
                        continue
                    try:
                        payload = be.parse_reply(text, rpc_id)
                    except be.RpcError as exc:
                        if submission:
                            log.info("refusal in %s: %s", rpc_id, exc)
                            if any(UNUSUAL in reason for reason in exc.reasons):
                                if not new_ids:
                                    raise SubmissionRejectedUnusual(str(exc), reply=exc, http_status=http_status) from exc
                                raise UnusualActivity(str(exc), reply=exc, http_status=http_status) from exc
                            raise GenerationRefused(str(exc)) from exc
                        continue
                    except be.MissingReply:
                        continue
                    if not 200 <= http_status < 300:
                        continue
                    if submission:
                        balance = replies.credit_balance(payload)
                        if balance is not None:
                            self.credits_left = balance
                            log.info("credits left: %s", balance)
                    video_records = [record for record in replies.video_records(payload, self.project_id)
                                     if record.media_id not in before]
                    for record in video_records:
                        if submission and record.media_id not in new_ids and record.status in (
                                replies.STATUS_QUEUED, replies.STATUS_RUNNING, replies.STATUS_DONE):
                            new_ids.add(record.media_id)
                            log.info("clip %s accepted via %s", record.media_id, rpc_id)
                            if on_ids is not None:
                                try:
                                    on_ids(sorted(new_ids))
                                except Exception:
                                    log.exception("could not report accepted clip ids")
                        if record.media_id in new_ids:
                            previous = records.get(record.media_id)
                            if previous is None or previous.status != record.status:
                                log.info("clip %s status %s", record.media_id, record.status)
                            records[record.media_id] = record
                    if on_accepted is not None and submission and len(new_ids) == expected_count:
                        try:
                            on_accepted(sorted(new_ids))
                        except Exception:
                            log.exception("could not hand off accepted video")
                        else:
                            on_accepted = None
                    for media_id, found in replies.media_urls(payload).items():
                        urls.setdefault(media_id, {}).update(found)
                if len(new_ids) > expected_count:
                    raise FlowError("More clips than requested, do not resubmit")
                if len(new_ids) == expected_count and all(
                    records[i].status == replies.STATUS_DONE or (
                        records[i].status in (None, replies.STATUS_QUEUED, replies.STATUS_RUNNING)
                        and "video" in urls.get(i, {})
                    ) for i in new_ids
                ):
                    return [
                        VideoClip(
                            i,
                            urls.get(i, {}).get("video"),
                            urls.get(i, {}).get("image"),
                            records[i].workflow_id,
                        )
                        for i in sorted(new_ids)
                    ]
                failed = [
                    r
                    for r in records.values()
                    if r.status
                    not in (
                        None,
                        replies.STATUS_QUEUED,
                        replies.STATUS_RUNNING,
                        replies.STATUS_DONE,
                    )
                ]
                if failed:
                    # Flow writes its reason (a policy refusal, say) on the failed tile.
                    await asyncio.sleep(2)
                    with contextlib.suppress(Exception):
                        await self.page.evaluate(SCROLL_TOP_JS, s.GRID_SCROLLER)
                    reasons: list[str] = []
                    with contextlib.suppress(Exception):
                        reasons = await self.page.evaluate(FAILED_TILES_JS)
                    reason = f": {reasons[0]}" if reasons else ""
                    raise GenerationRefused(
                        f"Flow reported the clip failed (status {failed[0].status}){reason}"
                    )
        pending = " ".join(sorted(new_ids))
        hint = f"; it may still finish: sw download {pending}" if pending else ""
        why = f"the clip was not ready within {timeout_s:.0f} s{hint}"
        record_recovery("original_video_result_lookup")
        async with self.foreground_interaction():
            return await self.recover_project_videos(prompt, self.before_media_ids, submitted, time.time(),
                                                     expected_count, why, media_ids=new_ids)

    async def recover_project_videos(self, prompt, before, submitted, until, count, why, *, media_ids=()):
        """Read existing clips only, retaining the caller's account and project."""
        accepted = set(media_ids)
        if (accepted and len(accepted) != count) or (not accepted and before is None):
            raise FlowError(f"{why}, missing project baseline or incomplete IDs, do not resubmit")
        async with ReplyWatch(self.page, [LIST_RPC]) as watch:
            await self.page.goto(self.url, wait_until="domcontentloaded", timeout=20000)
            await self.page.locator(s.READY).first.wait_for(timeout=20000)
            deadline = time.monotonic() + 15
            while not watch.bodies and not watch.unreadable and time.monotonic() < deadline:
                await watch.wait(.5)
        matches = {}
        for _, status, text in watch.bodies:
            if 200 <= status < 300:
                with contextlib.suppress(be.RpcError, be.MissingReply):
                    payload = be.parse_reply(text, LIST_RPC)
                    matches.update(replies.matching_videos(payload, self.project_id, prompt, before or set(),
                                                           submitted - CLOCK_SLACK_S, until + CLOCK_SLACK_S, accepted))
        if not matches or len(matches) != count or (accepted and set(matches) != accepted):
            raise FlowError(f"{why}, cannot uniquely match project videos, do not resubmit")
        record_recovery("original_video_result_matched", count=count)
        return [VideoClip(mid, replies.media_urls([record.video_url]).get(mid, {}).get("video"),
                          record.poster_url, record.workflow_id) for mid, record in matches.items()]

    async def project_video_posters(self, media_ids: set[str]) -> dict[str, str]:
        """Read the project's normal list reply, without bringing its window forward."""
        if re.split(r"[?#]", self.page.url, maxsplit=1)[0].rstrip("/") != self.url:
            return {}
        posters: dict[str, set[str]] = {}
        owners: dict[str, set[str]] = {}
        try:
            async with ReplyWatch(self.page, [LIST_RPC]) as watch:
                await self.page.reload(wait_until="domcontentloaded", timeout=12_000)
                deadline = time.monotonic() + 6
                while not watch.bodies and not watch.unreadable and time.monotonic() < deadline:
                    await watch.wait(0.5)
        except PlaywrightError:
            return {}
        for rpc_id, _status, text in watch.bodies:
            try:
                payload = be.parse_reply(text, rpc_id)
            except (be.RpcError, be.MissingReply):
                continue
            for media_id, path in replies.video_grid_posters(payload, self.project_id):
                owners.setdefault(path, set()).add(media_id)
                if media_id in media_ids:
                    posters.setdefault(media_id, set()).add(path)
        matched = {}
        for media_id, paths in posters.items():
            if len(paths) == 1:
                path = next(iter(paths))
                if owners[path] == {media_id}:
                    matched[media_id] = path
        return matched

    async def download_grid_original(self, poster_path: str, target: Path) -> bool:
        """Download from the exact card in the existing tab, without activating its window."""
        if not replies.GRID_POSTER_PATH.fullmatch(poster_path):
            return False
        poster_url = FLOW_ROOT.rstrip("/") + poster_path
        image = self.page.locator(f'img:is([src="{poster_url}"], [src="{poster_path}"])')
        tile = self.page.locator(s.VIDEO_TILE).filter(has=image)
        original = self.page.locator(f"{s.OVERLAY} {s.MENU_ITEM}").filter(
            has_text=re.compile(r"\boriginal\b|原始", re.IGNORECASE)
        )
        try:
            await tile.wait_for(state="visible", timeout=3500)
            frame = await self.page.context.new_cdp_session(self.page)
            try:
                tree = await frame.send("Page.getFrameTree")
                frame_id = tree["frameTree"]["frame"]["id"]
            finally:
                await frame.detach()
            if (re.split(r"[?#]", self.page.url, maxsplit=1)[0].rstrip("/") != self.url
                    or await tile.count() != 1):
                return False
            await tile.hover(timeout=4000)
            await tile.locator(s.TILE_MENU).click(timeout=4000)
            await self.page.locator(s.MENU_DOWNLOAD).click(timeout=4000)
            await original.wait_for(state="visible", timeout=4000)
            with tempfile.TemporaryDirectory(prefix=".flow-download-", dir=target.parent) as folder:
                async with DownloadCatcher(self.session, Path(folder), frame_id=frame_id) as catcher:
                    await original.click(timeout=4000)
                    if not await catcher.started(8):
                        return False
                    saved = await catcher.saved(30)
                    with saved.open("rb") as stream:
                        if stream.read(12)[4:8] != b"ftyp":
                            return False
                    os.link(saved, target)
        except (PlaywrightError, TimeoutError, RuntimeError):
            return False
        record_recovery('original_video_grid_download')
        return True

    async def fresh_media_urls(self) -> dict[str, dict[str, str]]:
        """Signed URLs for every medium in the project, keyed by media id.

        Opening any tile's edit view makes the page fetch fresh URLs for the whole project
        (``as29s``); they are read from that reply, then the page returns to the grid.
        """
        tile = self.page.locator(f"{s.VIDEO_TILE}, {s.IMAGE_TILE}").first
        if not await tile.count():
            raise AssetNotFound("the project has no media yet")
        urls: dict[str, dict[str, str]] = {}
        async with ReplyWatch(self.page, ["as29s"]) as watch:
            await tile.click()
            await self.page.wait_for_url(re.compile(r".*/edit/.*"), timeout=10_000)
            # The page answers in several batches; wait until the replies go quiet.
            started = last = time.monotonic()
            while time.monotonic() - started < 20:
                if await watch.wait(0.5):
                    last = time.monotonic()
                elif watch.bodies and time.monotonic() - last > 2.5:
                    break
        for rpc_id, _status, text in watch.bodies:
            try:
                payload = be.parse_reply(text, rpc_id)
            except (be.RpcError, be.MissingReply):
                continue
            for media_id, found in replies.media_urls(payload).items():
                urls.setdefault(media_id, {}).update(found)
            for media_id, workflow_id in replies.workflow_ids(payload).items():
                urls.setdefault(media_id, {}).setdefault("workflow", workflow_id)
        await self.page.goto(self.url, wait_until="domcontentloaded")
        await self.ready()
        return urls

    async def edit_view_urls(self, media_id: str, *, workflow_id: str | None = None) -> dict[str, str]:
        """Fresh signed URLs of one medium, from its own edit view (no grid needed)."""
        found: dict[str, str] = {}
        edit_id = workflow_id if replies.is_uuid(workflow_id) else media_id
        async with ReplyWatch(self.page, ["as29s"]) as watch:
            await self.page.goto(f"{self.url}/edit/{edit_id}", wait_until="domcontentloaded")
            started = last = time.monotonic()
            while time.monotonic() - started < 20:
                if await watch.wait(0.5):
                    last = time.monotonic()
                elif watch.bodies and time.monotonic() - last > 2.0:
                    break
        for rpc_id, _status, text in watch.bodies:
            try:
                payload = be.parse_reply(text, rpc_id)
            except (be.RpcError, be.MissingReply):
                continue
            found.update(replies.media_urls(payload).get(media_id, {}))
        return found

    async def rename(self, media_id: str, title: str) -> None:
        """Set one medium's display name through its edit view's title field.

        Flow saves the name on Enter (the grid and the media list show it); the edit view itself
        can keep showing the old name until the project is opened again (seen 2026-10-26).
        """
        await self.page.goto(f"{self.url}/edit/{media_id}", wait_until="domcontentloaded")
        box = self.page.locator(s.EDIT_TITLE).first
        try:
            await box.wait_for(timeout=30_000)
        except PlaywrightTimeout as exc:
            raise AssetNotFound(f"no title field in the edit view of {media_id}") from exc
        await box.click()
        await box.fill(title)
        await box.press("Enter")
        # Give the save request time to leave before the next navigation (the last of a run
        # was lost once when the tab left after 1.5 s), then blur the field as a second save.
        await self.page.wait_for_timeout(2500)
        with contextlib.suppress(Exception):
            await box.blur()
        await self.page.wait_for_timeout(1000)

    async def download_size(
        self, item_id: str, size: str, folder: Path, timeout_s: float = 900, *, back: bool = True
    ) -> Path:
        """Download through the edit view's own menu, e.g. ``2K`` or ``1080p`` (upscaled).

        The size token is the start of the menu entry, which Flow does not translate.
        Upscaling happens in Flow and can take a while before the file arrives.
        """
        # The edit view opens by media id or by workflow id alike.
        await self.page.goto(f"{self.url}/edit/{item_id}", wait_until="domcontentloaded")
        button = self.page.locator(s.EDIT_DOWNLOAD).first
        try:
            await button.wait_for(state="visible", timeout=15_000)
            # The button stays disabled until the edit view has loaded the medium.
            deadline = time.monotonic() + 45
            while await button.is_disabled():
                if time.monotonic() > deadline:
                    raise FlowError("the download button stayed disabled in the edit view")
                await asyncio.sleep(0.25)
            async with DownloadCatcher(self.session, folder) as catcher:
                await button.click()
                # Uploads have no size menu: the button saves the original straight away.
                if await catcher.started(2.5):
                    saved = await catcher.saved(timeout_s)
                    if size.upper() in ("1K", "ORIGINAL"):
                        return saved
                    saved.unlink(missing_ok=True)
                    raise FlowError(
                        f"Flow offers no {size} for {item_id}: it downloads only at its own "
                        "size (uploaded images are not upscaled)"
                    )
                entries = self.page.locator(f"{s.OVERLAY} {s.MENU_ITEM}, {s.OVERLAY} button")
                await entries.first.wait_for(state="visible", timeout=5000)
                entry = entries.filter(
                    has_text=re.compile(rf"^\s*{re.escape(size)}(?![0-9A-Za-z])", re.IGNORECASE)
                )
                if not await entry.count():
                    offered = [" ".join(t.split()) for t in await entries.all_inner_texts()]
                    raise FlowError(f"size {size!r} is not offered; Flow offers: {offered}")
                if await entry.first.is_disabled():
                    raise FlowError(f"size {size!r} is not available on this account")
                async with ReplyWatch(self.page, [UPSCALE_RPC]) as upscale:
                    await entry.first.click()
                    # Upscaling runs in Flow first: seconds for an image, minutes for a 4K
                    # clip. Flow can also refuse it, which shows only in the RPC's reply.
                    deadline = time.monotonic() + UPSCALE_START_S
                    while not await catcher.started(1.0):
                        for rpc_id, _status, text in upscale.bodies:
                            try:
                                be.parse_reply(text, rpc_id)
                            except be.RpcError as exc:
                                unusual = any(UNUSUAL in r for r in exc.reasons)
                                why = "unusual activity" if unusual else str(exc)
                                raise UpscaleRefused(
                                    f"Flow refused the {size} upscale of {item_id}: {why}",
                                    unusual,
                                ) from exc
                            except be.MissingReply:
                                continue
                        if time.monotonic() > deadline:
                            raise FlowError(
                                f"Flow did not start the {size} download within {UPSCALE_START_S} s"
                            )
                return await catcher.saved(timeout_s)
        finally:
            # Several downloads in a row skip the (slow, in a large project) grid between them.
            if back:
                await self.page.goto(self.url, wait_until="domcontentloaded")
                await self.ready()

    async def download(self, url: str, target: Path) -> Path:
        for attempt in range(3):
            response = None
            try:
                response = await self.page.context.request.get(url,timeout=30000)
                if response.status in (401,403,410):
                    raise DownloadAddressExpired('original_download_address_expired')
                if response.status in (408,429,500,502,503,504):
                    retry_after=response.headers.get('retry-after')
                    # A long provider cooldown must not be shortened by local retries.
                    if retry_after and (not retry_after.isdigit() or int(retry_after)>5):
                        raise FlowError('download_cooldown_required')
                    raise ConnectionError('download_temporarily_unavailable')
                if response.status != 200:
                    raise FlowError(f'download failed with HTTP {response.status}')
                body=await response.body()
                declared=response.headers.get('content-length')
                if not body or (declared and declared.isdigit() and len(body)!=int(declared)):
                    raise ConnectionError('download_incomplete')
                if 'text/html' in response.headers.get('content-type','').lower():
                    raise FlowError('download_returned_webpage')
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    raise FlowError('download_target_already_exists')
                fd,temporary=tempfile.mkstemp(prefix='.flow-download-',dir=target.parent)
                try:
                    with os.fdopen(fd,'wb') as stream:
                        stream.write(body);stream.flush();os.fsync(stream.fileno())
                    # link is atomic and fails if another task has already saved this name.
                    os.link(temporary,target)
                finally:
                    Path(temporary).unlink(missing_ok=True)
                if attempt:
                    record_recovery('original_download_recovered',attempt=attempt+1)
                return target
            except (ConnectionError,TimeoutError,PlaywrightTimeout):
                record_recovery('original_download_retry',attempt=attempt+1)
                if attempt==2:
                    raise
                delay=float(response.headers.get('retry-after','0')) if response else 0
                await asyncio.sleep(max(delay,.3*(attempt+1)))
            finally:
                if response is not None:
                    with contextlib.suppress(Exception):
                        await response.dispose()
        raise FlowError('download_recovery_exhausted')


_PRICE = re.compile(
    r"(\d+)\s*(?:kredi|credits?|crédits?|créditos?|Credits?|Kredite?)", re.IGNORECASE
)


def credit_price(pane_text: str) -> int | None:
    """The credit cost the settings pane states, e.g. "uses 12 credits" / "12 kredi"."""
    matches = _PRICE.findall(pane_text)
    matches += re.findall(r"(?:生成将消耗|将消耗|消耗)\s*(\d+)\s*(?:个)?(?:点数|积分)", pane_text)
    return int(matches[-1]) if matches else None


def suffix_for(body_start: bytes, default: str) -> str:
    if body_start[:4] == b"\x89PNG":
        return ".png"
    if body_start[:2] == b"\xff\xd8":
        return ".jpg"
    if body_start[:4] == b"RIFF" and body_start[8:12] == b"WEBP":
        return ".webp"
    if body_start[4:8] == b"ftyp":
        return ".mp4"
    return default
