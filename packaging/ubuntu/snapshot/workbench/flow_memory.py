"""Linux pressure checks for the workbench's own idle Flow windows."""
from pathlib import Path
import os
import re
import subprocess

MIB = 1024 * 1024
MIN_START_MIB = 1536
MIN_IDLE_SECONDS = 600
ACCOUNT_INTERVAL = 3600
HOST_INTERVAL = 120


def host_memory():
    try:
        rows = Path('/proc/meminfo').read_text().splitlines()
        info = {line.split(':')[0]: int(line.split()[1]) // 1024 for line in rows
                if line.startswith(('MemTotal:', 'MemAvailable:'))}
        total, available = info['MemTotal'], info['MemAvailable']
        if 0 <= available <= total and total > 0:
            return total, available
    except (KeyError, IndexError, OSError, ValueError):
        pass
    return None


def low_memory():
    memory = host_memory()
    return memory is not None and memory[1] < MIN_START_MIB


def managed_groups():
    """Read systemd ownership once per scan, even when GNOME moved the main process."""
    try:
        output = subprocess.check_output(
            ['systemctl', '--user', 'show', '-p', 'ControlGroup', '-p', 'MainPID',
             'studiowright-browser-*.service'], text=True, timeout=3)
        groups = {}
        for block in output.strip().split('\n\n'):
            unit = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
            if unit.get('ControlGroup') and unit.get('MainPID', '').isdigit():
                groups[unit['ControlGroup']] = int(unit['MainPID'])
        return groups
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def browser_memory(profile, pid, groups=None):
    """Count an owned service and, if split, just its main process's Chrome scope."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', profile) or type(pid) is not int or pid <= 0:
        return 0
    try:
        uid = os.getuid()
        root = f'/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/'
        service = root + f'studiowright-browser-{profile}.service'
        scope = root + f'app-com.google.Chrome-{pid}.scope'
        membership = Path(f'/proc/{pid}/cgroup').read_text().splitlines()
        paths = [service]
        if '0::' + service not in membership:
            if '0::' + scope not in membership:
                return 0
            if groups is None:
                groups = managed_groups()
            if groups.get(service) != pid:
                return 0
            paths.append(scope)
        return sum(int((Path('/sys/fs/cgroup' + path) / name).read_text()) for path in paths
                   for name in ('memory.current', 'memory.swap.current')) // MIB
    except (OSError, ValueError, AttributeError):
        return 0


def choose_refresh(payload, checks, windows, tasks, now, cooldowns):
    """Select at most one over-budget window. The helper rechecks it under its lock."""
    memory = host_memory()
    if not memory or memory[1] < 1024 or payload.get('operator_dispatch_paused'):
        return None
    total, available = memory
    groups = managed_groups()
    sizes = {w['profile']: browser_memory(w['profile'], w.get('browser_pid'), groups)
             for w in payload['bindings'] if w.get('binding_state') == 'verified'}
    # Target 60% of host RAM for managed browsers. Allow small spikes on a healthy host.
    count = sum(size > 0 for size in sizes.values())
    budget = max(1536, min(3072, int(total * .60 / max(1, count))))
    threshold = budget if available < total * .20 else max(2048, int(budget * 1.25))
    excluded = set(payload['busy'])
    for task in tasks:
        if task.get('status') in ('queued', 'running', 'dispatching') or (task.get('finished') or 0) > now - MIN_IDLE_SECONDS:
            excluded.update((task.get('profile'), task.get('effective_profile')))
    candidates = []
    for account in payload['accounts']:
        profile = account['profile']
        window = windows.get(profile, {})
        if (sizes.get(profile, 0) < threshold or profile in excluded or profile in cooldowns
                or checks.get(profile) != 'ok' or window.get('state') != 'idle'
                or not account['repairable'] or account.get('automatic_recovery_blocked')
                or account.get('review_task') or not account['projects']):
            continue
        candidates.append(account)
    return max(candidates, key=lambda a: sizes[a['profile']], default=None)
