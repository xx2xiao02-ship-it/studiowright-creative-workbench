"""Check delayed Flow outputs without acquiring a generation or resubmission path."""
import asyncio
from contextlib import closing, suppress
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
import uuid

DELAYS = (60, 120, 300, 600)
TTL = 3600
log = logging.getLogger(__name__)


def evidence(task, source, raw):
    """Only an exact, post-submit source receipt created by the new worker qualifies."""
    p = json.loads(source.get('params') or '{}')
    t = task['params']
    count = t.get('count')
    submitted = raw.get('submit_checkpoint_at')
    before = raw.get('before_media_ids')
    accepted = raw.get('verified_media_ids') or []
    visible = raw.get('visible_before_media_ids')
    check_rendered = task['kind'] == 'image' and isinstance(visible, list)
    if (source['status'] != 'failed' or source['kind'] not in ('image', 'video')
            or (source['profile'], source['project_id'], source['kind']) != (task['profile'], task['project'], task['kind'])
            or p.get('origin_console_task') != task['id']
            or p.get('origin_console_attempt', 0) != task.get('attempt_ordinal', 0)
            or not t.get('prompt') or p.get('prompt') != t['prompt'] or p.get('count') != count
            or type(count) is not int or not 1 <= count <= 4
            or raw.get('stage') not in ('submitting', 'submitted', 'generated')
            or raw.get('retry_evidence') != 'not_safe_to_repeat' or raw.get('provider_rejection')
            or raw.get('generation_refused') or raw.get('files') or type(submitted) not in (int, float)
            or not source['started'] <= submitted <= source['finished']
            or (before is not None and not isinstance(before, list))
            or not isinstance(accepted, list) or not (accepted or before is not None or check_rendered)
            or (accepted and (len(accepted) != count or len(set(accepted)) != count))
            or set(accepted).intersection(before or visible or [])
            or (raw.get('media_ids') and set(raw['media_ids']) != set(accepted))):
        return False
    return True


def lookup_marker(task, source, raw, account):
    if not account or not account.get('email') or not evidence(task, source, raw):
        return None
    return dict(job=source['id'], owner=hashlib.sha256(account['email'].lower().encode()).hexdigest(),
                due=time.time() + DELAYS[0], attempts=0)


def pending(row):
    return (row['status'] == 'failed' and (row.get('result') or {}).get('lookup', {}).get('due')
            and (row.get('finished') or 0) > time.time() - TTL)


def next_candidates(store):
    # The opt-in marker excludes all historical tasks, even those with identical errors.
    now = time.time()
    return store.rows("""SELECT e.* FROM flow_task_execution_rows e
        LEFT JOIN flow_retry_roots r ON r.root_id=e.root_id
        JOIN accounts a ON a.profile=e.profile AND a.state='verified'
        WHERE e.status='failed' AND e.finished>? AND e.kind IN ('image','video')
        AND (r.state IS NULL OR r.state='needs_review')
        AND NOT EXISTS (SELECT 1 FROM flow_removed_accounts x WHERE x.profile=e.profile)
        AND json_valid(e.result) AND json_extract(e.result,'$.lookup.due')<=?
        ORDER BY json_extract(e.result,'$.lookup.due') LIMIT 16""", (now - TTL, now))


def held_image_candidate(store, ident):
    """One explicitly selected unresolved image, even after scheduled lookups ended."""
    if not isinstance(ident, str) or not re.fullmatch(r'[0-9a-f]{16}', ident):
        raise ValueError('invalid_task_id')
    return store.rows("""SELECT e.* FROM flow_task_execution_rows e
        JOIN flow_retry_roots r ON r.root_id=e.root_id AND r.state='needs_review'
        JOIN accounts a ON a.profile=e.profile AND a.state='verified'
        WHERE e.id=? AND e.kind='image' AND e.status='failed'
        AND NOT EXISTS (SELECT 1 FROM flow_removed_accounts x WHERE x.profile=e.profile)
        AND NOT EXISTS (SELECT 1 FROM flow_task_execution_rows x WHERE x.root_id=e.root_id AND x.ordinal>e.ordinal)
        AND json_valid(e.result) AND json_extract(e.result,'$.lookup.job') IS NOT NULL
        AND json_extract(e.result,'$.lookup.due') IS NULL""", (ident,))


def finish_lookup(store, row, account, *, delivery=None, reason=None):
    """Compare-and-set exactly one execution, including switched attempts."""
    now = time.time()
    result = json.loads(row['result'])
    lookup = result['lookup']
    lookup['attempts'] += 1
    lookup['due'] = None
    error, finished, status = row['error'], row['finished'], 'failed'
    if delivery:
        result.update(delivery, stage='delivered', recovered=True, job_id=lookup['job'],
                      project_id=row['project'], original_error=error, original_finished=finished)
        lookup.pop('last_error', None)
        error, finished, status = None, now, 'succeeded'
    else:
        lookup['last_error'] = reason
        if lookup['attempts'] < len(DELAYS):
            lookup['due'] = now + DELAYS[lookup['attempts']]
    with closing(store.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("""SELECT e.*,r.state FROM flow_task_execution_rows e
            JOIN accounts a ON a.profile=e.profile AND a.state='verified' AND a.email=?
            LEFT JOIN flow_retry_roots r ON e.root_id=r.root_id
            WHERE e.root_id=? AND NOT EXISTS (SELECT 1 FROM flow_removed_accounts WHERE profile=e.profile)
            ORDER BY e.ordinal DESC LIMIT 1""", (account['email'], row['root_id'])).fetchone()
        if (not current or current['state'] not in (None, 'needs_review')
                or any(current[k] != v for k, v in row.items())):
            return False
        fields = (status, json.dumps(result, ensure_ascii=False), error, finished, row['id'])
        if row['attempt_ordinal']:
            db.execute("""UPDATE flow_retry_executions SET status=?,result=?,error=?,finished=?
                          WHERE root_id=? AND ordinal=?""", (*fields, row['attempt_ordinal']))
        else:
            db.execute("UPDATE tasks SET status=?,result=?,error=?,finished=? WHERE id=?", fields)
        if delivery:
            db.execute("UPDATE flow_retry_roots SET state='succeeded',updated=? WHERE root_id=?",
                       (now, row['root_id']))
        return True


def original_receipt(console, task, account):
    marker = task['result']['lookup']
    linked = console.source_receipts(task)
    if len(linked) != 1 or not account['email'] or marker['owner'] != hashlib.sha256(account['email'].lower().encode()).hexdigest():
        raise ValueError('receipt_identity')
    src = dict(linked[0])
    raw = json.loads(src['result'])
    if src['id'] != marker['job'] or not evidence(task, src, raw):
        raise ValueError('receipt_changed')
    # A second submission of the same prompt makes a match by time alone unsafe.
    database = (console.root / 'data/studiowright.db').resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(database, uri=True)) as db:
        if db.execute("SELECT 1 FROM jobs WHERE profile=? AND status IN ('queued','running') LIMIT 1",
                      (task['profile'],)).fetchone():
            raise ValueError('account_busy')
        if not raw.get('verified_media_ids') and db.execute("""SELECT 1 FROM jobs
                WHERE profile=? AND project_id=? AND kind=? AND id<>? AND finished>=?
                AND json_valid(params) AND json_extract(params,'$.prompt')=?
                AND (status IN ('done','succeeded') OR (json_valid(result)
                AND json_extract(result,'$.submit_checkpoint_at') IS NOT NULL)) LIMIT 1""",
                (src['profile'], src['project_id'], src['kind'], src['id'], src['started'] - 120, task['params']['prompt'])).fetchone():
            raise ValueError('ambiguous_submission')
    return raw


async def download_original(console, task, flow, raw, *, observed=()):
    image = task['kind'] == 'image'
    p = task['params']
    before = raw.get('before_media_ids')
    accepted = raw.get('verified_media_ids') or []
    method = flow.recover_project_images if image else flow.recover_project_videos
    extra = {}
    if before is None and not accepted:
        if not image or len(observed) < p['count'] or not isinstance(raw.get('visible_before_media_ids'), list):
            raise ValueError('missing_new_image_evidence')
        extra['observed'] = observed
    items = await method(p['prompt'], set(before) if before is not None else None,
                         raw['submit_checkpoint_at'], time.time(), p['count'], 'late result', media_ids=accepted, **extra)
    ids = [r.media_id for r in items]
    excluded = before if before is not None else raw.get('visible_before_media_ids', [])
    if (len(ids) != p['count'] or len(set(ids)) != len(ids) or set(ids).intersection(excluded)
            or (extra and not set(ids).issubset(observed))
            or (accepted and set(ids) != set(accepted)) or flow.project_id != task['project']):
        raise ValueError('media_identity')
    out = console.root / 'output' / task['id']
    if out.is_symlink() or not re.fullmatch(r'[0-9a-f]{16}', task['id']):
        raise ValueError('invalid_destination')
    out.mkdir(parents=True, exist_ok=True)
    studio = console.adapter.Studio(task['profile'])
    files = await studio._download_all(flow, [(r.media_id, r.url, r.workflow_id) for r in items],
                                       out, 'recovered-' + uuid.uuid4().hex, '.jpg' if image else '.mp4')
    if len(files) != len(ids):
        raise ValueError('incomplete_download')
    hashes, dimensions = [], []
    for name, item in zip(files, items):
        path = Path(name)
        if path.is_symlink() or path.resolve().parent != out.resolve() or not path.is_file():
            raise ValueError('invalid_file')
        if image:
            from PIL import Image
            if path.stat().st_size > 30 * 1024 * 1024:
                raise ValueError('invalid_image_size')
            with Image.open(path) as saved:
                expected = (item.width, item.height)
                if (saved.format not in ('PNG','JPEG','WEBP') or getattr(saved,'is_animated',False)
                        or saved.width * saved.height > 40000000
                        or (all(expected) and saved.size != expected)
                        or (p.get('resolution') == '2K' and (not all(expected) or max(saved.size) < 2048))):
                    raise ValueError('original_image_size_mismatch')
                saved.load()
                dimensions.append(list(saved.size))
        with path.open('rb') as stream:
            header = stream.read(12)
            valid = (header.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n'))
                     or (header[:4] == b'RIFF' and header[8:] == b'WEBP')) if image else header[4:8] == b'ftyp'
            if not valid or path.stat().st_size <= 12:
                raise ValueError('invalid_media')
            stream.seek(0)
            hashes.append(await asyncio.to_thread(hashlib.file_digest, stream, 'sha256'))
    digests = [h.hexdigest() for h in hashes]
    if len(set(digests)) != len(ids):
        raise ValueError('duplicate_file')
    return dict(media_ids=ids, files=files, file_sha256=digests,
                **({'image_dimensions': dimensions} if image else {}))


async def read_project(console, task, account, raw):
    from adapter import READ_STATE
    from browser_rendering import RenderingSession
    from flow_task_window import registration, verified_task_binding
    from playwright.async_api import async_playwright
    from studiowright.flow.page import FlowPage
    from task_window_registry import canonical_project_url

    profile = task['profile']
    key = hashlib.sha256(profile.encode()).hexdigest()
    reg = await asyncio.to_thread(registration, key)
    binding = verified_task_binding(key, reg) if reg else None
    expected = 'https://flow.google.com/project/' + task['project']
    if not binding or binding['profile'] != profile or binding['project_url'] != expected:
        raise ValueError('original_window_not_bound')
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp('http://127.0.0.1:' + str(reg['port']))
        if len(browser.contexts) != 1:
            raise ValueError('ambiguous_context')
        ctx = browser.contexts[0]
        session = RenderingSession(browser, ctx, reg['port'])
        session._profile = profile
        pages = [p for p in ctx.pages if await session._target_id(p) == binding['page_target']]
        if len(pages) != 1 or canonical_project_url(pages[0].url) != expected:
            raise ValueError('original_page_changed')
        state = await pages[0].evaluate(READ_STATE)
        if not state.get('signed_in') or state.get('emails') != [account['email'].lower()]:
            raise ValueError('account_mismatch')
        if console.remote.for_profile(profile) or console.dispatch_limit.paused():
            raise ValueError('lookup_deferred')
        observed = set()
        if raw.get('before_media_ids') is None and not raw.get('verified_media_ids'):
            # Missing list evidence is recoverable only while the original document
            # still proves that a new, complete image loaded after this submission.
            visible = raw.get('visible_before_media_ids')
            if task['kind'] != 'image' or not isinstance(visible, list):
                raise ValueError('missing_snapshot')
            original = FlowPage(pages[0], task['project'], session)
            observed = await original.ready_image_ids(raw['submit_checkpoint_at'], require_load=True) - set(visible)
            if len(observed) < task['params']['count']:
                raise ValueError('missing_new_image_evidence')
        # Never refresh, edit or close the user's tab. Only our temporary page navigates.
        page = await ctx.new_page()
        try:
            return await download_original(console, task, FlowPage(page, task['project'], session), raw,
                                           observed=observed)
        finally:
            await page.close()


async def check_candidate(console, row, account, *, require_ids=False):
    task = console.store.decode(dict(row))
    try:
        raw = original_receipt(console, task, account)
        if require_ids and not raw.get('verified_media_ids'):
            raise ValueError('missing_verified_media_ids')
        delivery = await asyncio.wait_for(read_project(console, task, account, raw), timeout=100)
        if raw != original_receipt(console, task, account):
            raise ValueError('receipt_changed')
    except Exception as exc:
        if require_ids:
            raise
        finish_lookup(console.store, row, account, reason=type(exc).__name__)
        return False
    return finish_lookup(console.store, row, account, delivery=delivery)


async def tick(console, *, held_image_id=None):
    from account_pacing import account_status
    from filelock import FileLock, Timeout
    from studiowright import paths
    from task_coordinator import Coordinator

    if console.dispatch_limit.paused() or console.busy or console.store.rows(
            "SELECT 1 FROM flow_task_execution_rows WHERE status IN ('queued','running') LIMIT 1"):
        return
    targeted = held_image_id is not None
    candidates = held_image_candidate(console.store, held_image_id) if targeted else next_candidates(console.store)
    for row in candidates:
        profile = row['profile']
        if (profile in console.balance_busy or console.remote.for_profile(profile)
                or profile in console.store.page_incidents()):
            continue
        account = console.store.account(profile)
        status = account_status([account], console.root / 'data/studiowright.db')[0]
        if status['risk_paused'] is not False or status['generation_state'] != 'not_cooling_down':
            continue
        coordinator = Coordinator()
        window = coordinator.window(profile)
        if targeted and (not window or window['state'] != 'result_unknown' or window['task_id'] != row['id']):
            continue
        if window and window['state'] != 'idle' and (
                window['state'] != 'result_unknown' or window['task_id'] != row['id']):
            continue
        slot = console.dispatch_limit.try_acquire()
        if slot is None:
            return
        console.busy.add(profile)
        try:
            lock = FileLock(str(paths.locks_dir() / (profile + '.lock')), thread_local=False)
            with lock.acquire(timeout=0):
                if await check_candidate(console, row, account, require_ids=targeted):
                    with closing(coordinator.connect()) as db, db:
                        released = db.execute("""UPDATE windows SET state='idle',updated=?
                              WHERE profile=? AND task_id=? AND state='result_unknown'""",
                                   (time.time(), profile, row['id']))
                        return released.rowcount == 1
                return
        except Timeout:
            continue
        finally:
            console.busy.discard(profile)
            slot.close()


async def worker(console):
    while True:
        await asyncio.sleep(15)
        try:
            await tick(console)
        except Exception as exc:
            log.warning('Flow result lookup deferred (%s)', type(exc).__name__)
