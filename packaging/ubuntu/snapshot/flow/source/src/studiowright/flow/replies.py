"""Read Flow's own RPC replies, which StudioWright observes but never sends or alters.

Replies are matched by shape, never by position alone, and every lookup tolerates
missing pieces: Flow's payloads change without notice.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

IMAGE_URL_PREFIX = "https://flow-content.google/image/"
VIDEO_URL_PREFIX = "https://flow-content.google/video/"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_URL_UUID = re.compile(r"/(?:image|video)/([0-9a-f-]{36})")
GRID_POSTER_PATH = re.compile(r"/asb/[A-Za-z0-9_-]+={0,2}")

#: Video record status codes seen on the wire.
STATUS_QUEUED = 6
STATUS_RUNNING = 2
STATUS_DONE = 3


def is_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID.match(value))


def walk(value: Any) -> Iterator[Any]:
    """Every node of a nested list payload, depth first."""
    yield value
    if isinstance(value, list):
        for item in value:
            yield from walk(item)


def strings(value: Any) -> list[str]:
    return [node for node in walk(value) if isinstance(node, str)]


def url_media_id(url: str) -> str | None:
    match = _URL_UUID.search(url)
    return match.group(1) if match else None


@dataclass(frozen=True)
class ImageResult:
    media_id: str
    url: str
    width: int | None = None
    height: int | None = None
    workflow_id: str | None = None
    #: Taken from the project's media list because Flow's own reply could not be read.
    recovered: bool = False


def credit_balance(payload: Any) -> int | None:
    """The credit balance a video submit reply reports after charging:
    ``[null, <balance>, [[media, …]], [[record]]]``. None for any other shape."""
    if (
        isinstance(payload, list)
        and len(payload) >= 3
        and payload[0] is None
        and isinstance(payload[1], int | float)
        and not isinstance(payload[1], bool)
        and isinstance(payload[2], list)
    ):
        return int(payload[1])
    return None


def workflow_ids(payload: Any) -> dict[str, str]:
    """Media id → workflow id (the id of its edit view), from image tuples
    ``[media_id, null, workflow_id, …]`` and records ``[media_id, project_id, workflow_id, …]``."""
    found: dict[str, str] = {}
    for node in walk(payload):
        if (
            isinstance(node, list)
            and len(node) >= 3
            and is_uuid(node[0])
            and is_uuid(node[2])
            and (node[1] is None or is_uuid(node[1]))
        ):
            found.setdefault(node[0], node[2])
    return found


def image_results(payload: Any) -> list[ImageResult]:
    """Generated images in an ``ogiZ0b`` reply: id, signed URL and size."""
    # An image tuple holds a details list with the signed URL and, later in the same
    # tuple, a bare [width, height] pair.
    sizes: dict[str, tuple[int, int]] = {}
    for node in walk(payload):
        if not isinstance(node, list):
            continue
        pairs = [
            child
            for child in node
            if isinstance(child, list)
            and len(child) == 2
            and all(isinstance(n, int) for n in child)
        ]
        if not pairs:
            continue
        for child in node:
            if not isinstance(child, list):
                continue
            for url in (s for s in child if isinstance(s, str)):
                media_id = url_media_id(url) if url.startswith(IMAGE_URL_PREFIX) else None
                if media_id:
                    sizes[media_id] = (pairs[-1][0], pairs[-1][1])
    workflows = workflow_ids(payload)
    results: dict[str, ImageResult] = {}
    for url in strings(payload):
        if url.startswith(IMAGE_URL_PREFIX):
            media_id = url_media_id(url)
            if media_id and media_id not in results:
                width, height = sizes.get(media_id, (None, None))
                results[media_id] = ImageResult(
                    media_id, url, width, height, workflows.get(media_id)
                )
    return list(results.values())


@dataclass(frozen=True)
class UploadResult:
    media_id: str
    name: str | None


def upload_result(payload: Any) -> UploadResult:
    """The new asset in a ``maseQ`` reply: its media id comes first."""
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
        raise ValueError("unexpected maseQ reply shape")
    media_id = payload[0][0]
    if not is_uuid(media_id):
        raise ValueError("maseQ reply carries no media id")
    name = None
    with contextlib.suppress(IndexError, TypeError):
        name = payload[1][3][0]
    return UploadResult(media_id, name if isinstance(name, str) else None)


@dataclass(frozen=True)
class VideoRecord:
    workflow_id: str
    media_id: str
    status: int | None
    video_url: str | None
    poster_url: str | None


def video_records(payload: Any, project_id: str | None = None) -> list[VideoRecord]:
    """Records ``[media_id, project_id, workflow_id, …]`` in submit, poll or result replies.

    ``media_id`` is the id inside signed URLs; ``workflow_id`` is the id of the clip's edit
    route (measured 2026-10-10).
    """
    found: dict[str, VideoRecord] = {}
    for node in walk(payload):
        if not (
            isinstance(node, list)
            and len(node) >= 6
            and is_uuid(node[0])
            and is_uuid(node[1])
            and is_uuid(node[2])
        ):
            continue
        if project_id and node[1] != project_id:
            continue
        status = None
        details = node[5] if isinstance(node[5], list) else []
        if len(details) > 8 and isinstance(details[8], list) and details[8]:
            status = details[8][0] if isinstance(details[8][0], int) else None
        video_url = next((s for s in strings(node) if s.startswith(VIDEO_URL_PREFIX)), None)
        poster_url = next((s for s in strings(node) if s.startswith(IMAGE_URL_PREFIX)), None)
        found[node[0]] = VideoRecord(node[2], node[0], status, video_url, poster_url)
    return list(found.values())


def video_grid_posters(payload: Any, project_id: str) -> Iterator[tuple[str, str]]:
    """The exact poster paths Flow uses for this project's video cards."""
    for node in walk(payload):
        if not (isinstance(node, list) and len(node) > 7 and is_uuid(node[0])
                and node[1] == project_id and is_uuid(node[2])
                and isinstance(node[7], list) and isinstance(node[5], list) and len(node[5]) > 5):
            continue
        # The media record's own poster travels under the same path on the grid's host.
        poster = node[5][5]
        if not isinstance(poster, str) or not poster.startswith("https://lh3.googleusercontent.com/"):
            continue
        address = urlsplit(poster)
        if not address.query and not address.fragment and GRID_POSTER_PATH.fullmatch(address.path):
            yield node[0], address.path


def media_urls(payload: Any) -> dict[str, dict[str, str]]:
    """Every signed URL in a reply, keyed by media id: ``{"video": url, "image": url}``."""
    urls: dict[str, dict[str, str]] = {}
    for text in strings(payload):
        for prefix, kind in ((VIDEO_URL_PREFIX, "video"), (IMAGE_URL_PREFIX, "image")):
            if text.startswith(prefix):
                media_id = url_media_id(text)
                if media_id:
                    urls.setdefault(media_id, {}).setdefault(kind, text)
    return urls


@dataclass(frozen=True)
class MediaItem:
    media_id: str
    #: "image", "video" or "upload".
    kind: str
    title: str | None
    #: Seconds since the epoch, as Flow stamped it; None when only the grid was read.
    created: float | None = None


def _stamp(value: Any) -> float | None:
    if (
        isinstance(value, list)
        and len(value) == 2
        and all(isinstance(n, int) and not isinstance(n, bool) for n in value)
    ):
        return value[0] + value[1] / 1e9
    return None


def project_media(payload: Any, project_id: str) -> list[MediaItem]:
    """A project's media, newest first, from the list its page loads (``Zzl0ze``).

    Workflow records ``[workflow_id, null, null, [title, [s, ns], null, null, media_id,
    generation_id, …], project_id]`` name each medium; uploads have no generation id. Media
    records ``[media_id, project_id, workflow_id, null, null, details, image, video]`` tell
    clips (a video block) from images (measured 2026-10-25). Records of other projects in the
    same reply are skipped.
    """
    clips: set[str] = set()
    for node in walk(payload):
        if (
            isinstance(node, list)
            and len(node) > 7
            and is_uuid(node[0])
            and node[1] == project_id
            and is_uuid(node[2])
            and isinstance(node[7], list)
        ):
            clips.add(node[0])
    items: dict[str, MediaItem] = {}
    for node in walk(payload):
        if not (
            isinstance(node, list)
            and len(node) >= 5
            and is_uuid(node[0])
            and node[4] == project_id
            and isinstance(node[3], list)
            and len(node[3]) >= 6
            and is_uuid(node[3][4])
        ):
            continue
        info = node[3]
        media_id = info[4]
        kind = "upload" if info[5] is None else "video" if media_id in clips else "image"
        title = info[0] if isinstance(info[0], str) else None
        items.setdefault(media_id, MediaItem(media_id, kind, title, _stamp(info[1])))
    return sorted(items.values(), key=lambda item: item.created or 0.0, reverse=True)


def project_snapshot_ids(payload: Any, project_id: str) -> set[str] | None:
    """Only a joined project listing can exclude pre-existing, off-screen media.

    A workflow names its primary item. Older uploads can also have sibling
    media pointing to that workflow. Exclude all of them from future matches.
    An orphan workflow or an unknown parent still makes the listing incomplete.
    """
    workflows: set[tuple[str, str]] = set()
    records: set[tuple[str, str]] = set()
    for row in walk(payload):
        if not isinstance(row, list) or len(row) < 2 or not is_uuid(row[0]):
            continue
        if row[1] == project_id:
            if len(row) < 6 or not is_uuid(row[2]):
                return None
            records.add((row[0], row[2]))
        elif len(row) >= 5 and row[4] == project_id:
            info = row[3]
            if not isinstance(info, list) or len(info) < 5 or not is_uuid(info[4]):
                return None
            workflows.add((info[4], row[0]))
    ids = {mid for mid, _ in records}
    parents = {wid for _, wid in workflows}
    if (not ids or not workflows.issubset(records) or len(parents) != len(workflows)
            or len(ids) != len(records) or any(wid not in parents for _, wid in records)):
        return None
    return ids


def matching_images(payload: Any, project: str, prompt: str, before: set[str],
                    since: float, until: float) -> dict[str, ImageResult]:
    """Only trust the prompt on the same media record, never a project-wide text hit."""
    candidates = {item.media_id for item in project_media(payload, project)
                  if item.kind == "image" and item.media_id not in before
                  and item.created is not None and since <= item.created <= until}
    # Only the primary generated image may match. A sibling with a reused
    # workflow, a conflicting parent or an uploaded reference is not an output.
    owners: dict[str, set[str]] = {}
    for row in walk(payload):
        if (isinstance(row, list) and len(row) >= 5 and is_uuid(row[0]) and row[4] == project
                and isinstance(row[3], list) and len(row[3]) >= 6 and is_uuid(row[3][4])):
            owners.setdefault(row[3][4], set()).add(row[0])
    matches = {}
    for row in walk(payload):
        if not (isinstance(row, list) and len(row) >= 7 and is_uuid(row[0])
                and row[0] in candidates and row[1] == project and is_uuid(row[2])
                and owners.get(row[0]) == {row[2]}
                and isinstance(row[6], list) and row[6] and isinstance(row[6][0], list)
                and len(row[6][0]) > 7 and row[6][0][7] == prompt and prompt):
            continue
        sizes = {(v[0], v[1]) for v in walk(row[6]) if isinstance(v, list) and len(v) == 2
                 and all(type(n) is int and 128 <= n <= 16384 for n in v)}
        width, height = next(iter(sizes)) if len(sizes) == 1 else (None, None)
        matches[row[0]] = ImageResult(row[0], "", width, height, row[2], recovered=True)
    return matches


def matching_videos(payload: Any, project: str, prompt: str, before: set[str],
                    since: float, until: float, media_ids: set[str]) -> dict[str, VideoRecord]:
    """Join a completed video to its own project record, never to unrelated polling traffic."""
    candidates = {item.media_id for item in project_media(payload, project)
                  if item.kind == "video" and item.media_id not in before
                  and item.created is not None and since <= item.created <= until}
    result = {}
    for row in walk(payload):
        if not (isinstance(row, list) and len(row) > 7 and is_uuid(row[0])
                and row[0] in candidates and row[1] == project and is_uuid(row[2])
                and isinstance(row[7], list)):
            continue
        if media_ids:
            if row[0] not in media_ids:
                continue
        elif not prompt or prompt not in strings([row[5], row[7]]):
            continue
        for record in video_records(row, project):
            if record.media_id == row[0] and record.status == STATUS_DONE:
                result[record.media_id] = record
    return result


def new_media(
    before: set[str],
    listed: Sequence[MediaItem],
    since: float | None,
    count: int,
    kind: str = "image",
) -> list[MediaItem]:
    """The newest ``count`` media of ``kind`` that were not on the grid before a job.

    ``listed`` is newest first. The grid shows only the tiles near the top, so a medium
    missing from ``before`` is not new by itself; when the list carries creation times, it
    must also be created after ``since``.
    """
    fresh = [
        item
        for item in listed
        if item.media_id not in before
        and item.kind == kind
        and (since is None or item.created is None or item.created >= since)
    ]
    return fresh[:count]
