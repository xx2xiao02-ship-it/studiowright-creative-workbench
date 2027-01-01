"""Recover idle Flow task pages without typing or generating."""
import asyncio
from contextlib import closing
from functools import partial
import json
import logging
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from flow_browser_state import _pages, desktop_has_window, desktop_keyring_locked, focus_call, maximize_flow_window
from flow_memory import MIN_IDLE_SECONDS, browser_memory, host_memory
from flow_check_readiness import FLOW_HOME_URLS, composer_expression, flow_project_redirect, google_login_page, inspect_page, page_verdict
from flow_task_window import registration
from task_window_registry import TaskWindowRegistry, canonical_project_url, process_identity

STATE = Path.home()/'.local/state/creative-unified-workbench'
CONFLICTS = {'preparing','submitting','submitted','generated','downloading','result_unknown'}
ACTIVE = {'running','dispatching'}
RESULT_REVIEW_TTL = 24 * 60 * 60
READINESS_REPAIR_WORKERS = 3
DISMISS_UPDATE = r"""(() => {
  if (location.origin!=='https://flow.google.com') return false;
  const visible=e=>!!e.getClientRects().length && getComputedStyle(e).visibility==='visible';
  const dialogs=[...document.querySelectorAll('[role=dialog],[aria-modal=true]')].filter(visible);
  if(dialogs.length!==1) return false;
  const frames=dialogs[0].querySelectorAll('flow-change-log-modal iframe');
  if(frames.length!==1) return false;
  const u=new URL(frames[0].src);
  if(u.origin!=='https://www.gstatic.com'||!u.pathname.startsWith('/aitestkitchen/website/flow/changelogs/')) return false;
  const buttons=[...dialogs[0].querySelectorAll('button')].filter(b=>visible(b)&&!b.disabled&&/^(?:开始使用|Get started)$/i.test(b.innerText.trim()));
  if(buttons.length!==1) return false;
  buttons[0].click();
  return true;
})()"""
DISMISS_ACCOUNT_PANEL = r"""((state, path) => {
  if (!state.origin || !state.account || !state.overlay || state.busy || state.draft ||
      location.origin !== 'https://flow.google.com' || location.pathname.replace(/\/$/, '') !== path) return false;
  const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const dialogs = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')].filter(visible);
  if (dialogs.length !== 1) return false;
  const controls = [...dialogs[0].querySelectorAll('button[aria-label]')].filter(button =>
    visible(button) && !button.disabled && button.getAttribute('aria-disabled') !== 'true' &&
    /^(?:关闭账号面板|Close account panel)$/i.test(button.getAttribute('aria-label').trim()));
  if (controls.length !== 1) return false;
  controls[0].click();
  return true;
})"""


def generation_evidence(tasks, windows, now):
    """Running locally (or queued) is not evidence of provider acceptance."""
    evidence = {}
    for task in tasks:
        p = task.get('effective_profile') or task.get('profile')
        if not p or task.get('kind') not in ('image','video'):
            continue
        w = windows.get(p,{})
        attempt = ((task.get('retry') or {}).get('attempts') or [{}])[-1]
        if (task.get('status') == 'running' and w.get('task_id') and
                w['task_id'] in (task.get('id'),attempt.get('id')) and w.get('state') in ('submitted','generated','downloading')):
            evidence[p] = 'generating'
        elif evidence.get(p) != 'generating' and successful_output(task):
            finished = task.get('finished')
            if type(finished) in (int,float) and 0 <= now-finished <= 600:
                evidence[p] = 'recent_success'
    return evidence


def successful_output(task):
    if task.get('status') != 'succeeded' or task.get('kind') not in ('image','video'):
        return False
    result = task.get('result') or {}
    return bool(task.get('downloads') or any(j.get('stage') == 'generated' and j.get('media_ids')
                for j in result.get('source_jobs',[]) if isinstance(j,dict)))


def failed_without_result(task):
    """A bounded reply wait AND project lookup found no image; never authorizes replay."""
    if not task or task.get('status') != 'failed':
        return False
    if not re.search(r'no image reply within \d+ s, and no new image is in the project',str(task.get('error') or '')):
        return False
    result = task.get('result') or {}
    jobs = result.get('source_jobs') or []
    return bool(jobs) and not result.get('files') and all(
        j.get('status') == 'failed' and not j.get('media_ids') and not j.get('files') for j in jobs)


def review_hold(account, task_id, manual=False, *, expired=False):
    import time
    from task_coordinator import Coordinator
    from shared_session_controller import state
    p = account['profile']
    s = state()
    if (any((t.get('effective_profile') or t.get('profile')) == p and t.get('status') in ACTIVE for t in s['tasks'])
            or any(t.get('profile') == p for t in s.get('remote_logins', []))):
        return False
    task = next((t for t in s['tasks'] if t.get('id') == task_id),None)
    if task and (task.get('effective_profile') or task.get('profile')) != p:
        return False
    closed_without_result = not expired and failed_without_result(task)
    if not expired and not closed_without_result and task:
        database = Path.home()/'.local/share/studiowright-evaluation/console-data/console.db'
        with sqlite3.connect(database.as_uri()+'?mode=ro',uri=True,timeout=2) as source:
            source.row_factory = sqlite3.Row
            row = source.execute('SELECT profile,status,error,result FROM flow_task_execution_rows WHERE root_id=? ORDER BY ordinal DESC LIMIT 1',
                                 (task_id,)).fetchone()
        if row and row['profile'] == p:
            raw = dict(row)
            raw['result'] = json.loads(raw['result'] or '{}')
            closed_without_result = failed_without_result(raw)
    if not (manual or expired or (task and (successful_output(task) or closed_without_result))):
        return False
    maintenance = STATE/'maintenance'
    if maintenance.exists() or maintenance.is_symlink():
        return False
    now = time.time()
    with closing(Coordinator().connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute("""UPDATE windows SET state='idle',stage='reviewed',updated=?
            WHERE profile=? AND task_id=? AND state='result_unknown'
              AND (? IS NULL OR updated BETWEEN 0 AND ?)""",
                             (now,p,task_id,now-RESULT_REVIEW_TTL if expired else None,
                              now-RESULT_REVIEW_TTL)).rowcount
        if changed:
            db.execute('INSERT INTO events(profile,task_id,action,detail,created) VALUES(?,?,?,?,?)',
                       (p,task_id,'readiness_review_expired' if expired else 'readiness_hold_reviewed_by_operator' if manual else
                        'readiness_no_result_closed' if closed_without_result else 'readiness_output_verified','{}',now))
    return changed == 1


def operator_dispatch_paused():
    marker = STATE / 'maintenance'
    try:
        return (not marker.is_symlink() and marker.is_file()
                and marker.read_bytes() == b'operator-dispatch-pause\n')
    except OSError:
        return False


def balance_fault(state, profile):
    insights = state.get('account_insights') or {}
    rows = [r for r in insights.get('accounts', []) if r.get('profile') == profile]
    if len(rows) != 1 or rows[0].get('balance_fresh') is not False:
        return None
    row = rows[0]
    if not (row.get('balance_error') or '').startswith((
            'Flow 账号详情暂未打开', 'Flow 账号详情打开超时', 'Flow 积分暂未显示')):
        return None
    checked = row.get('balance_checked')
    if isinstance(checked, (float, int)) and 0 <= time.time() - checked <= 900:
        return checked, row.get('balance_observed') or 0
    return None


def balance_step(coordinator, profile, fault, now):
    """Only a new failure after an acknowledged reload permits one restart."""
    if not fault:
        return None
    checked, observed = fault
    with closing(coordinator.connect()) as db:
        last = db.execute("""SELECT action,created FROM events WHERE profile=?
            AND action IN ('balance_reload','balance_restart') ORDER BY id DESC LIMIT 1""",
            (profile,)).fetchone()
    if not last or observed > last[1] or now-last[1] >= 3600:
        return 'reload'
    if last[0] == 'balance_reload' and checked > last[1] and now-last[1] >= 30:
        return 'restart'
    return None


def guard_live(account):
    from shared_session_controller import state
    profile = account['profile']
    marker = STATE / 'maintenance'
    if account.get('operator_dispatch_paused'):
        if not operator_dispatch_paused():
            raise ValueError('maintenance')
    elif marker.exists() or marker.is_symlink():
        raise ValueError('maintenance')
    s = state()
    rows = [a for a in s['accounts'] if a.get('profile') == profile]
    if (len(rows) != 1 or rows[0].get('email','').lower() != account['email'].lower()
            or rows[0].get('state') != 'verified' or rows[0].get('risk_paused') is not False
            or rows[0].get('generation_state') != 'not_cooling_down'):
        raise ValueError('account_controls_changed')
    if (any((t.get('effective_profile') or t.get('profile')) == profile and t.get('status') in ACTIVE
            for t in s['tasks']) or any(x.get('profile') == profile for x in s.get('remote_logins', []))):
        raise ValueError('account_busy')
    coord = s.get('coordination') or {}
    if account.get('balance_repair'):
        fault = balance_fault(s, profile)
        if (not fault or fault[1] != account.get('balance_observed')
                or (s.get('account_insights') or {}).get('refreshing')):
            raise ValueError('account_busy')
    if account.get('network_binding'):
        fixed = account['network_binding']
        idle = [w for w in coord['windows'] if w.get('profile') == profile]
        active = [b for b in coord.get('window_bindings', []) if b.get('profile') == profile]
        if (rows[0].get('flow_page_incident') or rows[0].get('flow_removed')
                or rows[0].get('operator_paused') or rows[0].get('risk_review_required')
                or rows[0].get('dispatch_preflight_reasons')
                or len(active) != 1 or any(active[0].get(k) != v for k, v in fixed.items())
                or len(idle) != 1 or idle[0].get('state') != 'idle'
                or idle[0].get('target_id') != fixed['page_target']
                or any(t.get('status') == 'queued' and (t.get('retry') or {}).get('state') != 'pending_switch'
                       and profile == (t.get('effective_profile') or t.get('profile')) for t in s['tasks'])):
            raise ValueError('account_busy')
    if account.get('memory_refresh'):
        idle = [w for w in coord.get('windows', []) if w.get('profile') == profile]
        current = [b for b in coord.get('window_bindings', []) if b.get('profile') == profile]
        if (rows[0].get('flow_page_incident') or rows[0].get('flow_removed') or rows[0].get('operator_paused')
                or rows[0].get('risk_review_required') or rows[0].get('dispatch_preflight_reasons')
                or len(current) != 1 or current[0] != account.get('memory_binding')
                or len(idle) != 1 or idle[0].get('state') != 'idle'
                or any(profile in (t.get('profile'), t.get('effective_profile'))
                       and (t.get('status') in ACTIVE | {'queued'}
                            or (t.get('finished') or 0) > time.time() - MIN_IDLE_SECONDS) for t in s['tasks'])):
            raise ValueError('account_busy')
        # The HTTP snapshot only contains recent tasks. Include old queued tasks and retries.
        database = Path.home()/'.local/share/studiowright-evaluation/console-data/console.db'
        if not memory_queue_idle(database, profile, time.time()):
            raise ValueError('account_busy')
    if any(w.get('profile') == profile and w.get('state') in CONFLICTS for w in coord['windows']):
        raise ValueError('account_busy_or_review')
    with sqlite3.connect((STATE/'real-pool.sqlite3').as_uri()+'?mode=ro',uri=True,timeout=2) as db:
        if (account.get('memory_refresh') or account.get('balance_repair')) and db.execute(
                "SELECT 1 FROM requests WHERE account_key=? AND status IN ('queued','dispatching') LIMIT 1",
                ((account.get('memory_binding') or account['network_binding'])['account_key'],)).fetchone():
            raise ValueError('account_busy')
        if (db.execute("SELECT 1 FROM flow_requests WHERE profile=? AND status IN ('dispatching','unknown')",(profile,)).fetchone()
                or db.execute("SELECT 1 FROM flow_auto_projects WHERE profile=? AND status IN ('creating','unknown')",(profile,)).fetchone()):
            raise ValueError('account_busy_or_review')
    expected = 'FLOW+'+account['email'].split('@',1)[0].lower()
    rows = {x['id']:x.get('title','') for x in s['projects'] if x.get('profile') == profile}
    projects = set(rows)
    standard = {ident for ident,title in rows.items() if title.strip().lower() == expected.lower()}
    # Flow's legacy registry may still call a valid project “untitled”. The
    # workbench already keeps observed names, keyed by exact account and UUID.
    # Names never give access to an unregistered project or another account.
    names = STATE/'project-names.sqlite3'
    if names.is_file() and not names.is_symlink():
        with sqlite3.connect(names.as_uri()+'?mode=ro',uri=True,timeout=2) as db:
            for ident,title in db.execute("SELECT project,title FROM names WHERE profile=? AND source IN ('open_flow_tab','browser_history')",(profile,)):
                if rows.get(ident) in ('','未命名项目') and title.strip().lower()==expected.lower():
                    standard.add(ident)
    return projects, standard


def memory_queue_idle(database, profile, now):
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True, timeout=2)) as source:
        return source.execute("""SELECT 1 FROM flow_task_execution_rows WHERE profile=?
            AND (status IN ('queued','running','dispatching') OR finished>?) LIMIT 1""",
            (profile, now - MIN_IDLE_SECONDS)).fetchone() is None


def _discover_chrome(profile):
    """Dynamic window discovery: scan /proc for this profile's main chrome with a
    debugging port, replacing a stale or missing registry binding."""
    import shlex
    best = None
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = [a.decode(errors='replace') for a in proc.read_bytes().split(b'\0') if a]
        except OSError:
            continue
        if len(args) == 1:
            try: args = shlex.split(args[0])
            except ValueError: continue
        if any(x.startswith('--type=') for x in args):
            continue
        profiles = [x.split('=', 1)[1] for x in args if x.startswith('--user-data-dir=')]
        ports = [x.split('=', 1)[1] for x in args if x.startswith('--remote-debugging-port=')]
        if len(profiles) != 1 or len(ports) != 1 or Path(profiles[0]).name != profile:
            continue
        best = (int(proc.parts[-2]), int(ports[0]))
    return best


async def candidate(account):
    key = account['key'].removeprefix('flow-account-')
    profile = account['profile']
    r = await asyncio.to_thread(registration,key)
    pid = port = stamp = None
    if r:
        pid,port = r['pid'],r['port']
        try:
            profile_check,stamp = process_identity(pid,key,port)
        except ValueError:
            profile_check = None
        if profile_check != profile:
            r = None
    if not r:
        # Stale or missing registry binding (window stopped/reopened): discover
        # the account's current window dynamically. The user-data-dir basename
        # is the account identity, so no registry entry is needed to re-attach.
        found = await asyncio.to_thread(_discover_chrome, profile)
        if not found:
            raise ValueError('binding')
        pid,port = found
        profile_check,stamp = process_identity(pid,key,port)
        if profile_check != profile:
            raise ValueError('binding')
    tabs = await asyncio.to_thread(_pages, key, pid, port, include_non_flow=True)
    pages = [page for page in tabs if page.get('url', '').startswith('https://flow.google.com/')]
    windows = await asyncio.to_thread(focus_call,'List',pid)
    if len(tabs) != 1 or len(pages) != 1 or len(windows) != 1:
        known = TaskWindowRegistry().get(key)
        if (known and known.get('browser_pid') == pid and known.get('process_start') == stamp
                and known.get('port') == port):
            fixed = [tab for tab in tabs if tab['id'] == known.get('page_target')]
            native = [win for win in windows if win['id'] == known.get('window_id')
                      and win['workspace'] == known.get('workspace')]
            if len(fixed) == len(native) == 1:
                pages, windows = fixed, native
        if len(windows) != 1:
            raise ValueError('unique')
        if len(pages) > 1 and len(pages) == len(tabs):
            homes = [tab for tab in tabs if tab.get('url') in FLOW_HOME_URLS]
            if len(homes) == len(tabs):
                selected = min(homes, key=lambda tab: tab['id'])
            elif len(homes) == len(tabs) - 1 and known and known.get('binding_state') == 'verified':
                selected = next(tab for tab in tabs if tab not in homes)
                if not tab_is_project(selected, known.get('project_url')):
                    raise ValueError('unique')
            else:
                raise ValueError('unique')
            # Recover in one home and keep the others until the project is verified.
            pages = [dict(selected, recovery_home=True)]
        if len(pages) != 1:
            raise ValueError('unique')
    page,win = pages[0],windows[0]
    return {'account_key':key,'profile':profile,'browser_pid':pid,'process_start':stamp,'port':port,
            'page_target':page['id'],'window_id':win['id'],'workspace':win['workspace']},page,page_endpoint(page, port)


def page_endpoint(page, port):
    endpoint = f"ws://127.0.0.1:{port}/devtools/page/{page['id']}"
    if page.get('webSocketDebuggerUrl') != endpoint:
        raise ValueError('binding')
    return endpoint


def tab_is_project(tab, project):
    try:
        return canonical_project_url(tab.get('url')) == project
    except ValueError:
        return False


def gemini_tab(url):
    location = urlsplit(url)
    return location.scheme == 'https' and location.netloc == 'gemini.google.com'


async def command(ws, method, params=None):
    await ws.send(json.dumps({'id':1,'method':method,'params':params or {}}))
    while True:
        msg = json.loads(await ws.recv())
        if msg.get('id') == 1:
            if 'error' in msg or 'result' not in msg:
                raise ValueError('browser_command_failed')
            return msg['result']


async def evaluate(ws, expression):
    raw = await command(ws,'Runtime.evaluate',{'expression':expression,'returnByValue':True})
    return raw.get('result',{}).get('value',{})


async def check_duplicate(account, binding, page, remaining=None, *, recovered_home=False):
    """Close only a proven empty copy or unused Flow home, after fresh guards."""
    import websockets

    port = binding['port']
    target = page['id']
    endpoint = f'ws://127.0.0.1:{port}/devtools/page/{target}'
    if page.get('webSocketDebuggerUrl') != endpoint or target == binding['page_target']:
        return False
    async with websockets.connect(endpoint, open_timeout=2, close_timeout=1, max_size=65536) as ws:
        if recovered_home:
            window = await command(ws, 'Browser.getWindowForTarget', {'targetId': target})
            if window.get('windowId') != binding['chrome_window']:
                return False
        if remaining is not None:
            await asyncio.to_thread(guard_live, account)
            if TaskWindowRegistry().get(binding['account_key']) != binding:
                return False
            tabs = await asyncio.to_thread(_pages, binding['account_key'], binding['browser_pid'], port)
            if {p['id']: p['url'] for p in tabs} != remaining:
                return False
            if await inspect_page(account, binding) != 'unique':
                return False
        state = await evaluate(ws, composer_expression(account['email']))
        if not state or not state.get('origin'):
            return False
        verdict = page_verdict(state)
        if page['url'] in FLOW_HOME_URLS:
            empty = (state.get('account') is True and verdict == 'editor'
                     and state.get('emptyHome') is True and state.get('path') == '/')
            if recovered_home:
                empty = idle_flow_home(state)
        else:
            empty = verdict == 'ok' and state.get('path', '').rstrip('/') == urlsplit(binding['project_url']).path
        if not empty:
            return False
        if remaining is not None:
            await command(ws, 'Page.close')
    return True


async def reconcile_fixed_window(account, binding, actions, *, recovered_home=False):
    """Keep the verified binding, remove empty copies, and record a fresh count."""
    from flow_window_policy import Lifecycle
    from task_coordinator import Coordinator

    await asyncio.to_thread(guard_live, account)
    if TaskWindowRegistry().get(binding['account_key']) != binding:
        return 'binding'
    verdict = await inspect_page(account, binding)
    if verdict not in ('ok', 'unique'):
        return verdict
    key, pid, port = binding['account_key'], binding['browser_pid'], binding['port']
    tabs = await asyncio.to_thread(_pages, key, pid, port)
    fixed = binding['page_target']
    if fixed not in {p['id'] for p in tabs}:
        return 'binding'
    try:
        if any(p['url'] not in FLOW_HOME_URLS and
               canonical_project_url(p['url']) != binding['project_url'] for p in tabs):
            return 'unique'
    except ValueError:
        return 'unique'
    duplicates = [page for page in tabs if page['id'] != fixed]
    for page in duplicates:
        if not await check_duplicate(account, binding, page, recovered_home=recovered_home):
            return 'unique'

    remaining = {page['id']: page['url'] for page in tabs}
    for page in duplicates:
        if not await check_duplicate(account, binding, page, remaining, recovered_home=recovered_home):
            return 'unique'
        remaining.pop(page['id'])
        for _ in range(15):
            current = await asyncio.to_thread(_pages, key, pid, port)
            if {p['id']: p['url'] for p in current} == remaining:
                break
            await asyncio.sleep(.1)
        else:
            return 'unique'
        if 'close_duplicate' not in actions:
            actions.append('close_duplicate')

    verdict = await inspect_page(account, binding)
    if verdict != 'ok':
        return verdict
    await asyncio.to_thread(guard_live, account)
    if TaskWindowRegistry().get(key) != binding:
        return 'binding'
    if not duplicates:
        actions.append('recheck_window')
    if not recovered_home:
        Lifecycle().observe(account['profile'], 1, 1)
        Coordinator().event(account['profile'], None, 'readiness_recovered', actions=actions)
    return 'ok'


async def close_account_panel(ws, account, expected, project, before, actions):
    await asyncio.to_thread(guard_live, account)
    project_path = json.dumps(urlsplit(project).path)
    if await evaluate(ws, f'{DISMISS_ACCOUNT_PANEL}({expected}, {project_path})') is not True:
        return before
    actions.append('dismiss_account_panel')
    await asyncio.sleep(.3)
    return await evaluate(ws, expected)


async def reload_overlay(ws, account, expected, project, actions):
    """Refresh the same idle project once before reporting its overlay."""
    await asyncio.to_thread(guard_live, account)
    frame = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
    before = await evaluate(ws, expected)
    if (canonical_project_url(frame['url']) != project
            or 'https://flow.google.com' + before.get('path', '').rstrip('/') != project
            or not before.get('origin') or not before.get('account')
            or before.get('busy') or before.get('draft') or not before.get('overlay')):
        return before
    await asyncio.wait_for(command(ws, 'Page.reload', {'loaderId': frame['loaderId']}), timeout=3)
    actions.append('reload')
    for _ in range(16):
        await asyncio.sleep(.35)
        loaded = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
        if loaded['loaderId'] == frame['loaderId']:
            continue
        if canonical_project_url(loaded['url']) != project:
            return {}
        status = await evaluate(ws, expected)
        if status.get('account') and (status.get('editor') or status.get('overlay')):
            return status
    return {}


def restart_managed(binding, allow_responsive=False):
    """Never stop a process just because its port stopped answering."""
    p = binding['profile']
    unit = 'studiowright-browser-'+p+'.service'
    systemctl = ['systemctl','--user']
    pid = subprocess.check_output(systemctl+['show',unit,'-p','MainPID','--value'],text=True,timeout=3).strip()
    if pid != str(binding['browser_pid']) or process_identity(int(pid),binding['account_key'],binding['port']) != (p,binding['process_start']):
        raise ValueError('restart_not_safe')
    try:
        with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{binding['port']}/json/version",timeout=2):
            pass
    except (OSError,TimeoutError):
        pass
    else:
        if not allow_responsive:
            raise ValueError('browser_still_responding')
        with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{binding['port']}/json/list",timeout=2) as response:
            tabs = [x for x in json.load(response) if x.get('type') == 'page']
        windows = focus_call('List',binding['browser_pid'])
        if (len(tabs)!=1 or tabs[0].get('id')!=binding['page_target'] or len(windows)!=1
                or windows[0].get('id')!=binding['window_id']):
            raise ValueError('restart_not_safe')
    subprocess.run(systemctl+['restart',unit],check=True,capture_output=True,timeout=12)


async def reload_fixed_project(ws, account, expected, project, actions, issue):
    if issue == 'busy':
        # A progress indicator may belong to a generation started directly in Flow.
        for _ in range(4):
            if page_verdict(await evaluate(ws, expected)) != 'busy':
                break
            await asyncio.sleep(.5)
    await asyncio.to_thread(guard_live, account)
    frame = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
    if account.get('memory_refresh'):
        foreground = await asyncio.to_thread(focus_call, 'Status')
        if not foreground.get('pid') or foreground['pid'] == account['memory_pid']:
            return {}
    # Check drafts after potentially slow native-window queries, immediately before reload.
    state = await evaluate(ws, expected)
    project_path = urlsplit(project).path
    if (canonical_project_url(frame['url']) != project or not state.get('origin')
            or state.get('path', '').rstrip('/') != project_path):
        return {}
    if (state.get('overlay') or page_verdict(state) != ('ok' if issue == 'busy' else issue)
            or state.get('editing') or (issue == 'draft' and not state.get('account'))):
        return state
    if account.get('memory_refresh') and (not state.get('account') or state.get('otherAccount')):
        return state
    await asyncio.wait_for(command(ws, 'Page.reload', {'loaderId': frame['loaderId']}), timeout=3)
    actions.append('memory_refresh' if account.get('memory_refresh') else
                   'reset_draft' if issue == 'draft' else 'reload')
    for _ in range(20):
        await asyncio.sleep(.4)
        loaded = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
        login = google_login_page(loaded['url'])
        if login:
            return {'login': True, 'verification': login == 'verification_required'}
        if flow_project_redirect(loaded['url'], project):
            return {'flow_landing': True}
        if canonical_project_url(loaded['url']) != project:
            return {}
        if loaded['loaderId'] == frame['loaderId']:
            continue
        state = await evaluate(ws, expected)
        if not state.get('origin') or state.get('path', '').rstrip('/') != project_path:
            return {}
        if page_verdict(state) not in ('load_failed', 'unconfirmed', 'editor'):
            return state
    return state


def idle_flow_home(state):
    return (state.get('origin') and state.get('path') == '/' and state.get('emptyHome')
            and not any(state.get(key) for key in ('login', 'otherAccount', 'overlay', 'busy', 'draft', 'editing', 'loadFailed')))


async def reopen_redirected_project(ws, account, expected, project, actions, *, home_url=None):
    live = await asyncio.to_thread(guard_live, account)
    frame = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
    if home_url:
        if (home_url not in FLOW_HOME_URLS or frame['url'] != home_url
                or project.rsplit('/', 1)[-1] not in live[0]):
            return {}
    elif not flow_project_redirect(frame['url'], project):
        return {}
    state = await evaluate(ws, expected)
    if not state.get('origin') or state.get('busy') or state.get('draft'):
        return state
    if home_url and not idle_flow_home(state):
        return state
    current = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
    if current.get('loaderId') != frame.get('loaderId') or current['url'] != frame['url']:
        return {}
    result = await command(ws, 'Page.navigate', {'url': project, 'frameId': frame['id']})
    actions.append('return_to_project')
    if result.get('errorText'):
        return {'loadFailed': True}
    for _ in range(32):
        await asyncio.sleep(.5)
        loaded = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
        if loaded.get('loaderId') == frame.get('loaderId'):
            continue
        login = google_login_page(loaded['url'])
        if login:
            return {'login': True, 'verification': login == 'verification_required'}
        if flow_project_redirect(loaded['url'], project):
            return {'flow_landing': True}
        try:
            if canonical_project_url(loaded['url']) != project:
                return {}
        except ValueError:
            return {}
        state = await evaluate(ws, expected)
        if state.get('origin') and state.get('path', '').rstrip('/') == urlsplit(project).path:
            if page_verdict(state) not in ('unconfirmed', 'editor'):
                return state
    return state


async def reopen_alongside_gemini(account, current, page, endpoint, binding, actions):
    """Restore the owned project while leaving the Gemini document and its draft open."""
    import websockets

    key, pid, port = current['account_key'], current['browser_pid'], current['port']
    async with websockets.connect(endpoint, open_timeout=2, close_timeout=1, max_size=65536) as ws:
        projects, _ = await asyncio.to_thread(guard_live, account)
        if binding['project_url'].rsplit('/', 1)[-1] not in projects:
            raise ValueError('project')
        chrome = await command(ws, 'Browser.getWindowForTarget', {'targetId': current['page_target']})
        if (any(binding.get(name) != value for name, value in current.items())
                or chrome.get('windowId') != binding['chrome_window']
                or TaskWindowRegistry().get(key) != binding):
            raise ValueError('binding')
        windows = await asyncio.to_thread(focus_call, 'List', pid)
        tabs = await asyncio.to_thread(_pages, key, pid, port, include_non_flow=True)
        original = [win for win in windows if (win['id'], win['workspace']) ==
                    (current['window_id'], current['workspace'])]
        if len(original) != 1 or not any((tab['id'], tab['url']) == (page['id'], page['url']) for tab in tabs):
            raise ValueError('unique')
        project = binding['project_url']
        destination = original[0]
        if len(tabs) == len(windows) == 1:
            created = await command(ws, 'Target.createTarget', {'url': project, 'background': True})
            target_id = created['targetId']
            actions.append('reopen_project_in_new_tab')
            chrome = await command(ws, 'Browser.getWindowForTarget', {'targetId': target_id})
            chrome_id = chrome.get('windowId')
            if chrome_id != binding['chrome_window']:
                raise ValueError('binding')
        elif len(tabs) == 2 and len(windows) <= 2:
            spare = next(tab for tab in tabs if tab['id'] != page['id'])
            target_id = spare['id']
            chrome = await command(ws, 'Browser.getWindowForTarget', {'targetId': target_id})
            chrome_id = chrome.get('windowId')
            if type(chrome_id) is not int or (chrome_id == binding['chrome_window']) != (len(windows) == 1):
                raise ValueError('binding')
            if len(windows) == 2:
                destination = next(win for win in windows if win != original[0])
            if spare['url'] == 'about:blank':
                await open_project_in_blank_tab(account, current, spare, project, actions)
            elif not (tab_is_project(spare, project) or flow_project_redirect(spare['url'], project)
                      or google_login_page(spare['url'])):
                raise ValueError('unique')
        else:
            raise ValueError('unique')

    current = dict(current, page_target=target_id, window_id=destination['id'], workspace=destination['workspace'])
    for _ in range(16):
        tabs = await asyncio.to_thread(_pages, key, pid, port, include_non_flow=True)
        opened = next((tab for tab in tabs if tab['id'] == target_id), None)
        if opened and (tab_is_project(opened, project)
                       or google_login_page(opened['url']) or flow_project_redirect(opened['url'], project)):
            return current, dict(opened, recovery_chrome_window=chrome_id), page_endpoint(opened, port)
        await asyncio.sleep(.5)
    raise ValueError('project')


async def open_project_in_blank_tab(account, current, page, project, actions):
    import websockets

    endpoint = page_endpoint(page, current['port'])
    async with websockets.connect(endpoint, open_timeout=2, close_timeout=1, max_size=65536) as ws:
        frame = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
        empty = await evaluate(ws, "location.href === 'about:blank' && document.body?.innerHTML.trim() === ''")
        projects, _ = await asyncio.to_thread(guard_live, account)
        latest = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
        if (empty is not True or frame['url'] != 'about:blank' or latest != frame
                or project.rsplit('/', 1)[-1] not in projects):
            raise ValueError('unique')
        result = await command(ws, 'Page.navigate', {'url': project, 'frameId': frame['id']})
        actions.append('reopen_project_in_blank_tab')
        if result.get('errorText'):
            raise ValueError('project')


def restart_after_refresh(verdict, actions):
    return (verdict in {'editor', 'project', 'binding', 'unconfirmed', 'load_failed'}
            and 'restart' not in actions and ('reload' in actions or 'open_project' in actions))


async def restart_checked_page(account, current, endpoint, expected, desired, actions,
                               browser_start, safe_only, verdict):
    import websockets
    # Recheck the live account and page before escalating beyond a refresh.
    async with browser_start:
        await asyncio.to_thread(guard_live,account)
        async with websockets.connect(endpoint,open_timeout=2,close_timeout=1,max_size=65536) as ws:
            last = await evaluate(ws,expected)
        if (not last.get('account') or not last.get('origin') or last.get('busy') or last.get('draft')
                or last.get('editing') or last.get('overlay') or last.get('login')
                or last.get('path', '').rstrip('/') != urlsplit(desired).path):
            return verdict,None
        if await asyncio.to_thread(desktop_keyring_locked):
            return 'keyring_locked', None
        if account.get('balance_repair'):
            await asyncio.to_thread(guard_live, account)
            from task_coordinator import Coordinator
            Coordinator().event(account['profile'], None, 'balance_restart')
            # The old binding becomes invalid when the managed browser restarts.
            account = {k:v for k,v in account.items() if k not in ('network_binding','balance_repair','balance_observed')}
        actions.append('restart')
        await asyncio.to_thread(restart_managed,current,allow_responsive=True)
    for _ in range(12):
        await asyncio.sleep(.5)
        try:
            await candidate(account)
            return await repair(account,'after_restart',actions,safe_only=safe_only,browser_start=browser_start)
        except (OSError,ValueError):
            continue
    return 'binding',None


async def reload_network_error(ws, account, current, old, project, frame, actions):
    """Chrome may retain a project's visible URL while showing a native network error."""
    from flow_network import probe
    from flow_proxy_guard import mapped_ports
    if (not old or old.get('binding_state') not in ('verified', 'unconfirmed')
            or old.get('project_url') != project or any(old.get(k) != v for k, v in current.items())
            or frame.get('unreachableUrl') != project or frame.get('url') != 'chrome-error://chromewebdata/'
            or not frame.get('loaderId') or not frame.get('id')):
        return False
    code = await evaluate(ws, "document.documentURI.startsWith('chrome-error:') && "
                              "location.origin === 'null' && document.querySelector('.error-code')?.textContent")
    if code not in ('ERR_CONNECTION_CLOSED', 'ERR_CONNECTION_RESET', 'ERR_CONNECTION_TIMED_OUT',
                    'ERR_CONNECTION_REFUSED', 'ERR_TIMED_OUT', 'ERR_NETWORK_CHANGED', 'ERR_EMPTY_RESPONSE',
                    'ERR_INTERNET_DISCONNECTED', 'ERR_NAME_NOT_RESOLVED', 'ERR_PROXY_CONNECTION_FAILED',
                    'ERR_SOCKS_CONNECTION_FAILED', 'ERR_TUNNEL_CONNECTION_FAILED', 'ERR_ADDRESS_UNREACHABLE'):
        return False
    mapping = Path.home()/'.local/share/studiowright-evaluation/bin/exit-map.txt'
    port = mapped_ports(mapping).get(account['profile'])
    if not port or not await asyncio.to_thread(probe, port):
        actions.append('wait_network')
        return False
    projects, _ = await asyncio.to_thread(guard_live, dict(account, network_binding=current))
    if (project.rsplit('/', 1)[-1] not in projects or mapped_ports(mapping).get(account['profile']) != port
            or TaskWindowRegistry().get(current['account_key']) != old):
        return False
    latest, page, _ = await candidate(account)
    latest['chrome_window'] = (await command(ws, 'Browser.getWindowForTarget',
                                            {'targetId': current['page_target']}))['windowId']
    if latest != current or page.get('url') != project:
        return False
    check = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
    if any(frame.get(k) != check.get(k) for k in ('id', 'url', 'unreachableUrl', 'loaderId')):
        return False
    # Loader ID protects a tab that navigates after the last identity check.
    await command(ws, 'Page.reload', {'loaderId': frame['loaderId']})
    actions.append('reload_network_error')
    return True


async def maximize_recovered_window(old, current, endpoint):
    """A managed restart can reuse a systemd command from before the upgrade."""
    import websockets
    identity = ('browser_pid', 'process_start', 'chrome_window')
    if old and all(old.get(k) == current[k] for k in identity):
        return
    if desktop_has_window(current['account_key'], current['browser_pid'], current['port'],
                          current['chrome_window']) is not False:
        return
    try:
        async with websockets.connect(endpoint, open_timeout=2, close_timeout=1, max_size=65536) as ws:
            await maximize_flow_window(partial(command, ws), current['page_target'], current['chrome_window'])
    except (OSError, ValueError, TimeoutError, websockets.WebSocketException) as exc:
        logging.warning('Flow restored window size unavailable (%s)', type(exc).__name__)


async def repair(account, initial, actions, safe_only=False, reset_draft=False,
                 browser_start=None):
    if browser_start is None:
        browser_start = asyncio.Lock()
    import websockets
    from flow_window_policy import Lifecycle
    from task_coordinator import Coordinator
    projects, standard = await asyncio.to_thread(guard_live,account)
    current, page, endpoint = await candidate(account)
    old = TaskWindowRegistry().get(current['account_key'])
    owned_binding = (old and old.get('binding_state') == 'verified'
                     and old.get('project_url', '').rsplit('/', 1)[-1] in projects)
    if gemini_tab(page['url']):
        if reset_draft or not owned_binding:
            return 'binding', None
        current, page, endpoint = await reopen_alongside_gemini(account, current, page, endpoint, old, actions)
    if login := google_login_page(page['url']):
        return login, None
    if not page['url'].startswith('https://flow.google.com/'):
        return 'project', None
    recovered_home = page.get('recovery_home') is True
    expected = composer_expression(account['email'])
    try:
        project = canonical_project_url(page['url'])
    except ValueError:
        project = None
    if reset_draft and (not owned_binding or project != old['project_url']):
        return 'binding', None
    home_url = page['url'] if page['url'] in FLOW_HOME_URLS else None
    redirected = bool(owned_binding and flow_project_redirect(page['url'], old['project_url']))
    if redirected and 'recovery_chrome_window' in page:
        return 'flow_landing', None
    if redirected or (home_url and owned_binding):
        project = old['project_url']
    same = project and project.rsplit('/',1)[1] in projects
    if not same and len(standard) != 1:
        return 'project',None
    desired = project if same else canonical_project_url('https://flow.google.com/project/'+next(iter(standard)))
    restart_safe = False
    navigated_once = False
    try:
        async with websockets.connect(endpoint,open_timeout=2,close_timeout=1,max_size=65536) as ws:
            current['chrome_window'] = (await command(ws,'Browser.getWindowForTarget',{'targetId':current['page_target']}))['windowId']
            if 'recovery_chrome_window' in page and current['chrome_window'] != page['recovery_chrome_window']:
                return 'binding', None
            if redirected or home_url:
                if redirected and any(old.get(key) != value for key, value in current.items()):
                    return 'binding', None
                before = await reopen_redirected_project(ws, account, expected, desired, actions, home_url=home_url)
                navigated_once = 'return_to_project' in actions
                if navigated_once and before.get('path', '').rstrip('/') == urlsplit(desired).path:
                    same = True
                    project = desired
            else:
                before = await evaluate(ws,expected)
            verdict = page_verdict(before)
            if (same and not reset_draft and not navigated_once and not before.get('origin')
                    and verdict in ('unconfirmed', 'load_failed')
                    and not any(before.get(k) for k in ('account', 'editor', 'editing', 'draft', 'busy', 'overlay'))):
                frame = (await command(ws, 'Page.getFrameTree'))['frameTree']['frame']
                if frame.get('url', '').startswith('chrome-error:'):
                    if not await reload_network_error(ws, account, current, old, project, frame, actions):
                        return 'binding', None
                    navigated_once = True
                    for _ in range(20):
                        await asyncio.sleep(.4)
                        before = await evaluate(ws, expected)
                        verdict = page_verdict(before)
                        if verdict != 'unconfirmed' and verdict != 'editor':
                            break
                    if verdict != 'ok' or before.get('path', '').rstrip('/') != urlsplit(project).path:
                        return verdict if verdict != 'ok' else 'binding', None
            if verdict in ('login', 'verification_required', 'flow_landing') or (
                    (redirected or home_url) and (not navigated_once or verdict != 'ok')):
                return verdict,None
            if reset_draft and verdict != 'draft':
                return verdict, None
            # A draft may belong to the operator even after the tab loses focus.
            if verdict == 'load_failed' and initial == 'after_restart':
                return verdict, None
            if verdict == 'load_failed' or (verdict == 'draft' and initial == 'draft' and reset_draft) or (
                    initial == 'busy' and verdict in ('busy', 'ok')):
                if (not same or not old or old.get('binding_state') != 'verified'
                        or old.get('project_url') != project or any(old.get(k)!=v for k,v in current.items())):
                    return 'binding',None
                issue = 'busy' if initial == 'busy' and verdict in ('busy','ok') else verdict
                before = await reload_fixed_project(ws, account, expected, project, actions, issue)
                verdict = page_verdict(before)
                if restart_after_refresh(verdict, actions):
                    return await restart_checked_page(account, current, endpoint, expected, desired, actions,
                                                      browser_start, safe_only, verdict)
                if verdict != 'ok':
                    return verdict,None
                navigated_once = True
            if safe_only and (not before.get('origin') or not before.get('account') or before.get('busy')):
                return page_verdict(before),None
            if before.get('draft'):
                return 'draft',None
            if (not before.get('origin') or not before.get('account')) and not navigated_once:
                # Auto-navigation: a stray interstitial (Google bar, account picker)
                # is brought back to the canonical project once per pass.
                navigated_once = True
                await asyncio.to_thread(guard_live,account)
                frame = (await command(ws,'Page.getFrameTree'))['frameTree']['frame']
                await command(ws,'Page.navigate',{'url':desired,'frameId':frame['id']})
                await asyncio.sleep(3)
                for _ in range(10):
                    await asyncio.sleep(.5)
                    frame = (await command(ws,'Page.getFrameTree'))['frameTree']['frame']
                    if urlsplit(frame['url']).path == urlsplit(desired).path:
                        break
                before = await evaluate(ws,expected)
            if not before.get('origin') or not before.get('account'):
                return page_verdict(before),None
            if before.get('draft'):
                return 'draft',None
            if (before.get('overlay') and not before.get('busy')
                    and same and old and old.get('binding_state') == 'verified'
                    and old.get('project_url') == project and all(old.get(k) == v for k,v in current.items())):
                before = await close_account_panel(ws, account, expected, project, before, actions)
            if same and before.get('overlay') and not before.get('busy') and 'reload' not in actions:
                before = await reload_overlay(ws, account, expected, project, actions)
                navigated_once = navigated_once or 'reload' in actions
                if not before:
                    return 'unconfirmed',None
            if before.get('overlay') and not before.get('busy'):
                await asyncio.to_thread(guard_live,account)
                latest = await evaluate(ws,expected)
                if (latest.get('account') and latest.get('path')==before.get('path') and not latest.get('draft')
                        and not latest.get('busy') and await evaluate(ws,DISMISS_UPDATE) is True):
                    actions.append('dismiss_update')
                    await asyncio.sleep(.3)
                    before = await evaluate(ws,expected)
            if before.get('draft'):
                return 'draft',None
            if before.get('busy'):
                return 'busy',None
            if before.get('overlay'):
                if not navigated_once:
                    navigated_once = True
                    await asyncio.to_thread(guard_live,account)
                    frame = (await command(ws,'Page.getFrameTree'))['frameTree']['frame']
                    await command(ws,'Page.navigate',{'url':desired,'frameId':frame['id']})
                    await asyncio.sleep(3)
                    before = await evaluate(ws,expected)
                if before.get('overlay') or before.get('busy'):
                    return ('overlay' if before.get('overlay') else 'busy'),None
            if not before.get('account') or before.get('draft') or before.get('busy'):
                return page_verdict(before),None
            if not same or not before.get('editor'):
                if same and (initial == 'after_restart' or 'reload' in actions):
                    return 'editor',None
                await asyncio.to_thread(guard_live,account)
                frame = (await command(ws,'Page.getFrameTree'))['frameTree']['frame']
                # Match the same document before navigating or refreshing it.
                if urlsplit(frame['url']).path != before['path'] or urlsplit(frame['url']).netloc != 'flow.google.com':
                    return 'binding',None
                before = await evaluate(ws,expected)
                if (not before.get('account') or before.get('draft') or before.get('editing') or before.get('overlay') or before.get('busy')
                        or before.get('path') != urlsplit(frame['url']).path):
                    return 'unconfirmed',None
                if same:
                    port = current['port']
                    with build_opener(ProxyHandler({})).open(f'http://127.0.0.1:{port}/json/list',timeout=2) as response:
                        tabs = [x for x in json.load(response) if x.get('type') == 'page']
                    restart_safe = (len(tabs)==1 and tabs[0].get('id')==current['page_target'])
                    actions.append('reload')
                    await asyncio.wait_for(command(ws,'Page.reload',{'loaderId':frame['loaderId']}),timeout=3)
                    restart_safe = False  # Acknowledged navigation must finish; do not restart it.
                else:
                    actions.append('open_project')
                    result = await command(ws,'Page.navigate',{'url':desired,'frameId':frame['id']})
                    if result.get('errorText'):
                        return 'project',None
    except (OSError,TimeoutError,websockets.WebSocketException):
        if not restart_safe or 'restart' in actions:
            return 'unconfirmed',None
        async with browser_start:
            await asyncio.to_thread(guard_live,account)
            if await asyncio.to_thread(desktop_keyring_locked):
                return 'keyring_locked', None
            actions.append('restart')
            await asyncio.to_thread(restart_managed,current)
        for _ in range(12):
            await asyncio.sleep(.5)
            try:
                current,page,_ = await candidate(account)
                break
            except (OSError,ValueError):
                continue
        else:
            return 'binding',None
        # The restarted browser may reopen the homepage. Reuse the same safety
        # checks in a second round; never perform a second reload or restart.
        return await repair(account,'after_restart',actions,safe_only=safe_only,browser_start=browser_start)
    provisional = dict(current,project_url=desired,binding_state='verified')
    account = dict(account,projects=projects)
    verdict = 'unconfirmed'
    checked_overlay = 'dismiss_update' in actions
    probes = 12 if actions else 1
    if account.get('project_prepared') and 'open_project' in actions:
        probes = 32
    for _ in range(probes):
        if actions:
            await asyncio.sleep(.35)
        try:
            verdict = await inspect_page(account,provisional)
        except (OSError,ValueError,websockets.WebSocketException):
            continue
        if verdict == 'ok' or (recovered_home and verdict == 'unique'):
            break
        if verdict == 'overlay' and not checked_overlay:
            checked_overlay = True
            await asyncio.to_thread(guard_live,account)
            async with websockets.connect(endpoint,open_timeout=2,close_timeout=1,max_size=65536) as ws:
                now = await evaluate(ws,expected)
                if (now.get('account') and 'https://flow.google.com'+now.get('path','').rstrip('/')==desired
                        and not now.get('draft') and not now.get('busy') and await evaluate(ws,DISMISS_UPDATE) is True):
                    actions.append('dismiss_update')
    if restart_after_refresh(verdict, actions):
        return await restart_checked_page(account, current, endpoint, expected, desired, actions,
                                          browser_start, safe_only, verdict)
    if verdict != 'ok' and not (recovered_home and verdict == 'unique'):
        return verdict,None
    await asyncio.to_thread(guard_live,account)
    TaskWindowRegistry().bind(**current,project_url=desired)
    if old is None or any(old.get(k)!=v for k,v in provisional.items()):
        actions.append('rebind')
    if verdict == 'unique':
        # The selected project and its account passed inspection. Clean up only confirmed idle homes.
        binding = TaskWindowRegistry().get(current['account_key'])
        if binding is None:
            return 'binding', None
        verdict = await reconcile_fixed_window(account, binding, actions, recovered_home=True)
        if verdict != 'ok':
            return verdict, None
    await maximize_recovered_window(old, current, endpoint)
    life = Lifecycle()
    life.observe(account['profile'],1,1)
    coordinator = Coordinator()
    coordinator.release_verified(account['profile'])
    # Clear only the stale draft hold for the exact page that passed inspection.
    # Keep its previous task identifier and never release an unknown result.
    import time
    with closing(coordinator.connect()) as db, db:
        db.execute("""UPDATE windows SET state='idle',updated=?
            WHERE profile=? AND target_id=? AND state='blocked_draft' AND stage='preparing'""",
                   (time.time(),account['profile'],current['page_target']))
    coordinator.event(account['profile'],None,'readiness_recovered',actions=actions)
    return 'ok',provisional


RECOVERY_ATTEMPTS = 3
RETRYABLE_PAGE_STATES = frozenset({
    'binding', 'project', 'unique', 'load_failed', 'editor', 'overlay', 'unconfirmed', 'flow_landing',
})


async def refresh_idle_window(account, binding, actions):
    """Never open, close or rebind a window to reclaim memory."""
    import websockets
    profile = account['profile']
    pid, port = binding.get('browser_pid'), binding.get('port')
    memory = host_memory()
    if (not memory or memory[1] < 1024 or binding.get('binding_state') != 'verified'
            or browser_memory(profile, pid) < 1536 or account.get('automatic_recovery_blocked')
            or account.get('review_task') or not account['repairable']):
        return None
    if await inspect_page(account, binding) != 'ok':
        return None
    account = dict(account, memory_pid=pid, memory_binding=binding)
    project = canonical_project_url(binding['project_url'])
    if project.rsplit('/', 1)[1] not in (await asyncio.to_thread(guard_live, account))[0]:
        return None
    tabs = await asyncio.to_thread(_pages, binding['account_key'], pid, port, include_non_flow=True)
    if (len(tabs) != 1 or tabs[0]['id'] != binding['page_target']
            or canonical_project_url(tabs[0]['url']) != project):
        return None
    async with websockets.connect(page_endpoint(tabs[0], port), open_timeout=2, close_timeout=1) as ws:
        await reload_fixed_project(ws, account, composer_expression(account['email']), project, actions, 'ok')
    if actions:
        return await inspect_page(account, binding)
    return None


async def repair_balance(account, binding, actions, browser_start):
    from shared_session_controller import state
    from task_coordinator import Coordinator
    import websockets
    p = account['profile']
    if (not account['repairable'] or account.get('automatic_recovery_blocked') or account.get('review_task')
            or binding.get('binding_state') != 'verified' or binding.get('profile') != p):
        return None
    coordinator = Coordinator()
    fault = balance_fault(await asyncio.to_thread(state), p)
    step = balance_step(coordinator, p, fault, time.time())
    if not step or await inspect_page(account, binding) != 'ok':
        return None
    account = dict(account, network_binding=binding, balance_observed=fault[1])
    project = canonical_project_url(binding['project_url'])
    if project.rsplit('/', 1)[1] not in (await asyncio.to_thread(guard_live, account))[0]:
        return None
    tabs = await asyncio.to_thread(_pages, binding['account_key'], binding['browser_pid'],
                                  binding['port'], include_non_flow=True)
    if len(tabs) != 1 or tabs[0]['id'] != binding['page_target'] or not tab_is_project(tabs[0], project):
        return None
    endpoint = page_endpoint(tabs[0], binding['port'])
    expected = composer_expression(account['email'])
    if step == 'reload':
        async with websockets.connect(endpoint, open_timeout=2, close_timeout=1) as ws:
            try:
                await reload_fixed_project(ws, account, expected, project, actions, 'ok')
            finally:
                if 'reload' in actions:
                    coordinator.event(p, None, 'balance_reload')
        if 'reload' not in actions:
            return None
        verdict = await inspect_page(account, binding)
    else:
        verdict, _ = await restart_checked_page(account, binding, endpoint, expected, project,
                                                 actions, browser_start, True, 'unconfirmed')
    if verdict == 'ok':
        actions.append('balance_recheck')
    return verdict


async def recover_account(account, paths, binding, unique, actions, payload, timeout, browser_start, deadline):
    from filelock import FileLock, Timeout
    from task_coordinator import Coordinator
    from websockets.exceptions import WebSocketException

    profile = account['profile']
    reset_draft = payload.get('reset_draft') is True
    try:
        if account.get('balance_repair'):
            if (not unique or reset_draft or payload.get('operator_dispatch_paused')
                    or payload.get('manual_review') or not payload.get('safe_only')):
                return None
            with FileLock(str(paths.locks_dir() / (profile + '.lock')), thread_local=False).acquire(timeout=0):
                return await asyncio.wait_for(repair_balance(account, binding, actions, browser_start), timeout=timeout)
        if account.get('memory_refresh'):
            if not unique or reset_draft or payload.get('operator_dispatch_paused') or not payload.get('safe_only'):
                return None
            with FileLock(str(paths.locks_dir() / (profile + '.lock')), thread_local=False).acquire(timeout=0):
                return await asyncio.wait_for(refresh_idle_window(account, binding, actions), timeout=timeout)
        if not account.get('sync_draft_only') and not reset_draft and account['repairable'] and not account.get('review_task') and not payload.get('manual_review'):
            unit = 'studiowright-browser-' + profile + '.service'
            status = await asyncio.to_thread(subprocess.check_output, ['systemctl', '--user', 'show', unit,
                '-p', 'ActiveState', '--value'], text=True, timeout=3)
            if status.strip() in {'inactive', 'failed'} and await asyncio.to_thread(_discover_chrome, profile) is None:
                # Launching a browser can take the shared desktop foreground.
                async with browser_start:
                    if asyncio.get_running_loop().time() >= deadline - 2:
                        return None
                    # The keyring may have re-locked while waiting for the previous launch.
                    if await asyncio.to_thread(desktop_keyring_locked):
                        return 'keyring_locked'
                    await asyncio.to_thread(guard_live, account)
                    from activation_browser import main as open_flow
                    try:
                        await asyncio.to_thread(open_flow, account['key'].removeprefix('flow-account-'), flow_only_start=True)
                        actions.append('open_browser')
                    except ValueError as exc:
                        if str(exc) != 'flow_browser_already_running':
                            raise
        with FileLock(str(paths.locks_dir() / (profile + '.lock')), thread_local=False).acquire(timeout=0):
            if account.get('review_task'):
                if account.get('review_expired') and not payload.get('manual_review'):
                    if review_hold(account, account['review_task'], expired=True):
                        actions.append('release_expired_review')
                    return 'unconfirmed'
                released = review_hold(account, account['review_task'], manual=payload.get('manual_review') is True)
                if released:
                    actions.append('release_review')
                if payload.get('manual_review') or not released:
                    return 'unconfirmed'
            if not account['repairable']:
                return None
            try:
                before = await asyncio.wait_for(inspect_page(account, binding), timeout=min(5, timeout))
            except (OSError, ValueError, TimeoutError, WebSocketException):
                before = 'binding'
            if account.get('sync_draft_only'):
                if before in ('ok', 'draft') and binding.get('binding_state') == 'verified':
                    await asyncio.to_thread(guard_live, account)
                    if Coordinator().reconcile_draft(profile, binding.get('page_target'), before):
                        actions.append('draft_blocked' if before == 'draft' else 'draft_released')
                return before
            if reset_draft and before != 'draft':
                return before
            old_draft = before == 'ok' and (Coordinator().window(profile) or {}).get('state') == 'blocked_draft'
            if before == 'busy' or (before == 'ok' and account.get('refresh_after_busy')):
                verdict, _ = await asyncio.wait_for(
                    repair(account, 'busy', actions, safe_only=True, browser_start=browser_start), timeout=timeout)
            elif before == 'unique' or (before == 'ok' and not old_draft and not unique):
                verdict = await asyncio.wait_for(reconcile_fixed_window(account, binding, actions), timeout=timeout)
            elif before in RETRYABLE_PAGE_STATES or old_draft or (before == 'draft' and reset_draft):
                verdict, _ = await asyncio.wait_for(
                    repair(account, before, actions, safe_only=payload.get('safe_only') is True,
                           reset_draft=reset_draft,
                           browser_start=browser_start), timeout=timeout)
            else:
                verdict = before
            return verdict
    except Timeout:
        return 'busy'
    except ValueError as exc:
        if str(exc) in {'gemini_pending', 'gemini_busy', 'memory_pressure'}:
            return 'memory_pressure' if str(exc) == 'memory_pressure' else 'gemini_pending'
        if str(exc) in {'maintenance', 'account_controls_changed', 'account_busy', 'account_busy_or_review'}:
            return 'busy'
        return str(exc) if str(exc) in RETRYABLE_PAGE_STATES else 'unconfirmed'
    except (OSError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError, WebSocketException):
        return 'unconfirmed'


async def recover(payload):
    from shared_session_controller import flow_runtime
    from flow_window_policy import Lifecycle
    from task_coordinator import Coordinator
    _, paths = flow_runtime()
    busy = set(payload['busy'])
    bindings = {b['profile']:b for b in payload['bindings']}
    lifecycle = {w['profile']:w for w in Lifecycle().status()}
    clock = asyncio.get_running_loop().time
    deadline = clock() + 140
    parallel_repairs = asyncio.Semaphore(READINESS_REPAIR_WORKERS)
    browser_start = asyncio.Lock()

    async def check_account(account):
        async with parallel_repairs:
            return await repair_account(account)

    async def repair_account(account):
        if payload.get('operator_dispatch_paused'):
            account = dict(account, operator_dispatch_paused=True)
        profile = account['profile']
        limit = 1 if (account.get('balance_repair') or account.get('review_task') or account.get('memory_refresh') or
                      payload.get('operator_dispatch_paused') or payload.get('reset_draft')) else RECOVERY_ATTEMPTS
        if deadline - clock() < limit * 3:
            return None
        binding = bindings.get(profile, {})
        unique = lifecycle.get(profile, {}).get('unique_ok') == 1
        verdict, actions, attempts = None, [], 0
        while attempts < limit:
            remaining = deadline - clock()
            if remaining <= 1:
                break
            # Leave time for each remaining attempt and a fresh connection.
            timeout = min(30, (remaining - 1) / (limit - attempts))
            attempts += 1
            attempt_actions = []
            verdict = await recover_account(account, paths, binding, unique, attempt_actions, payload,
                                            timeout, browser_start, deadline)
            actions.extend(attempt_actions)
            if ('restart' in actions or 'wait_network' in actions or 'reload_network_error' in actions
                    or account.get('sync_draft_only')
                    or verdict not in RETRYABLE_PAGE_STATES or attempts == limit):
                break
            await asyncio.sleep(.4)
        if verdict is None:
            return None
        if verdict in RETRYABLE_PAGE_STATES and (attempts == RECOVERY_ATTEMPTS or 'restart' in actions):
            Coordinator().event(profile, None, 'readiness_recovery_needs_review', actions=actions,
                                verdict=verdict, attempts=attempts)
        return {'page': verdict, 'actions': actions, 'attempts': attempts}

    accounts = {a['profile']: a for a in payload['accounts']
                if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', a['profile']) and a['profile'] not in busy
                and (not payload.get('safe_only') or a.get('repairable') or a.get('review_expired'))}
    async with asyncio.TaskGroup() as group:
        repairs = {profile: group.create_task(check_account(account)) for profile, account in accounts.items()}
    out = {profile: result for profile, task in repairs.items() if (result := task.result()) is not None}
    if payload.get('operator_dispatch_paused') and operator_dispatch_paused():
        from account_insights import Insights
        from balance_reader import read_balance
        from console_store import Store
        from playwright.async_api import async_playwright
        root = Path.home() / '.local/share/studiowright-evaluation'
        store = Store(root / 'console-data')
        insights = Insights(store, root / 'data/studiowright.db')
        async with async_playwright() as pw:
            async def refresh(account):
                profile = account['profile']
                if out.get(profile, {}).get('page') != 'ok' or not operator_dispatch_paused():
                    return
                try:
                    await asyncio.to_thread(guard_live, account)
                    balance = await asyncio.wait_for(read_balance(store.account(profile), pw, include_details=True), timeout=20)
                    insights.record(profile, balance['balance'], next_credit_date=balance.get('next_credit_date'),
                                    daily_credits_remaining=balance.get('daily_credits_remaining'))
                except (OSError, ValueError, TimeoutError, sqlite3.Error, subprocess.SubprocessError):
                    pass
            await asyncio.gather(*(refresh(dict(a, operator_dispatch_paused=True)) for a in accounts.values()))
    return out


if __name__ == '__main__':
    print(json.dumps(asyncio.run(recover(json.load(sys.stdin)))))
