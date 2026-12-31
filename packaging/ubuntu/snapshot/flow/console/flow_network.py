"""Correlate Flow preparation errors and check only configured, account-bound routes."""
import asyncio
import json
import re
import subprocess
import time

from flow_proxy_guard import mapped_ports


_NAVIGATION = re.compile(
    r'Error: Page\.(?:reload|goto): net::ERR_(?:CONNECTION_(?:CLOSED|RESET|REFUSED|TIMED_OUT|ABORTED)'
    r'|NETWORK_CHANGED|INTERNET_DISCONNECTED|NAME_NOT_RESOLVED|TIMED_OUT|PROXY_CONNECTION_FAILED'
    r'|SOCKS_CONNECTION_FAILED|TUNNEL_CONNECTION_FAILED|EMPTY_RESPONSE|ADDRESS_UNREACHABLE)'
    r'(?: at https://flow\.google\.com/\S*)?')
_BROWSER = re.compile(
    r'(?:TargetClosedError|Error): Page\.(?:reload|goto|evaluate|wait_for_selector|wait_for_load_state): '
    r'(?:Target page, context or browser has been closed|Page crashed|Target crashed)')


def clean_preparation(result):
    return (result.get('stage') == 'preparing' and result.get('submit_checkpoint_at') is None
            and all(result.get(k) in (None, []) for k in ('media_ids', 'verified_media_ids', 'files'))
            and all(result.get(k) is None for k in ('provider_rejection', 'before_media_ids',
                                                      'visible_before_media_ids', 'submission', 'lookup')))


def preparation_fault(task, source, result):
    """Recognize the exact persisted Playwright failure, never text from the user or a later log line."""
    if (not clean_preparation(result) or result.get('media_ids') != []
            or result.get('retry_evidence') not in ('not_safe_to_repeat', 'transient_before_submit')
            or source.get('status') != 'failed' or not source.get('id')
            or source.get('profile') != task['profile'] or source.get('project_id') != task['project']
            or source.get('kind') != task['kind'] or task['kind'] not in ('image', 'video')):
        return None
    params = json.loads(source.get('params') or '{}')
    if (params.get('origin_console_task') != task['id']
            or params.get('origin_console_attempt') != task.get('attempt_ordinal', 0)
            or params.get('count') != 1 or task['params'].get('count') != 1
            or not params.get('prompt') or params['prompt'] != task['params'].get('prompt')):
        return None
    return playwright_fault(source.get('error') or '')


def playwright_fault(error):
    line = error.partition('\n')[0].rstrip()
    line = re.sub(r' \(screenshot: [^\r\n]+\)$', '', line)
    if _NAVIGATION.fullmatch(line):
        return 'network'
    if _BROWSER.fullmatch(line):
        return 'browser'
    return None


def probe(port):
    """An unauthenticated GET, no redirects, no payment, no fallback to a different route."""
    try:
        r = subprocess.run(
            ['curl', '--disable', '--silent', '--output', '/dev/null', '--write-out', '%{http_code}',
             '--noproxy', '', '--socks5-hostname', f'127.0.0.1:{port}', '--connect-timeout', '6',
             '--max-time', '9', 'https://flow.google.com/'],
            capture_output=True, text=True, timeout=10, check=False)
        return r.returncode == 0 and r.stdout.strip() in {'200', '301', '302', '303', '307', '308'}
    except (OSError, subprocess.SubprocessError):
        return False


class FlowNetwork:
    """One in-flight probe per profile/port. All mutations run on the scheduler's loop."""
    def __init__(self, root):
        self.mapping = root / 'bin/exit-map.txt'
        self.cache = {}
        self.pending = {}
        self.limit = asyncio.Semaphore(4)

    def ports(self):
        try:
            return mapped_ports(self.mapping)
        except (ValueError, OSError):
            return {}

    def unavailable(self, profile):
        return self.cache.get(profile, (None, 0, 0))[1] > 0

    def failed(self, profile):
        # An actual navigation failure takes precedence over a concurrent stale success.
        pending = self.pending.pop(profile, None)
        if pending:
            pending.cancel()
        self._record(profile, self.ports().get(profile), False)

    def held(self):
        return {p for p in self.cache if self.unavailable(p)}

    def _record(self, profile, port, ok):
        old_port, count, _ = self.cache.get(profile, (None, 0, 0))
        failures = 0 if ok else min(4, 1 + (count if old_port == port else 0))
        ttl = 30 if ok else 15 * 2 ** (failures - 1)
        self.cache[profile] = (port, failures, time.monotonic() + ttl)

    async def _check(self, profile, port):
        try:
            async with self.limit:
                ok = await asyncio.to_thread(probe, port)
            self._record(profile, port, ok)
        finally:
            if self.pending.get(profile) is asyncio.current_task():
                self.pending.pop(profile)

    def ready(self, profiles):
        """Schedule checks without occupying a dispatch slot or waiting on a slow account."""
        if not profiles:
            return set()
        ports, now = self.ports(), time.monotonic()
        ready = set()
        for profile in profiles:
            port = ports.get(profile)
            old, failures, until = self.cache.get(profile, (None, 0, 0))
            if not port:
                continue
            if old == port and now < until:
                if not failures:
                    ready.add(profile)
            elif profile not in self.pending:
                self.pending[profile] = asyncio.create_task(self._check(profile, port))
        return ready
