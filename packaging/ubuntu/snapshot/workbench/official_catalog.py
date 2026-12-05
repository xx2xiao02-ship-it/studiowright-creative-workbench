"""Discover account capabilities through the official ACP session, without prompts."""
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import time

from gemini_effort import ADVANCED_FAMILIES, ADVANCED_MODELS
from gemini_execution import cli_identity_matches, isolated_cli_home

OFFICIAL_GEMINI_SUBSCRIPTIONS = {
    'g1-plus-tier': 'Google AI Plus',
    'g1-pro-tier': 'Google AI Pro',
    'g1-ultra-tier': 'Google AI Ultra',
}


def tier_display_name(tier_id, name=None):
    if isinstance(name, str) and re.fullmatch(r'[\w .()\-]{1,64}', name):
        return name
    return OFFICIAL_GEMINI_SUBSCRIPTIONS.get(tier_id) if isinstance(tier_id, str) else None


CATALOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS official_model_catalog(
    account_key TEXT PRIMARY KEY, email TEXT NOT NULL, checked REAL NOT NULL,
    tier_id TEXT, tier_name TEXT, models TEXT NOT NULL, complete INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS official_verified_models(
    account_key TEXT NOT NULL, email TEXT NOT NULL, model TEXT NOT NULL, verified REAL NOT NULL,
    request_id TEXT NOT NULL, PRIMARY KEY(account_key,email,model));
"""


def enabled_options(option):
    for group in option.get('options', []):
        if not isinstance(group, dict):
            continue
        for item in group.get('options', [group]):
            if (isinstance(item, dict) and item.get('disabled') is not True
                    and item.get('available') is not False and item.get('isAvailable') is not False
                    and isinstance(item.get('value'), str)):
                yield item['value']


def collect_catalog(call, cwd):
    from material_vision import _session_options

    call('initialize', {'protocolVersion':1,'clientCapabilities':{}})
    session = call('session/new', {'cwd': str(cwd), 'mcpServers': []})
    session_id = session.get('sessionId')
    model = _session_options(session).get('model')
    if not isinstance(session_id, str) or not model or not isinstance(model.get('id'), str):
        raise ValueError('catalog_unavailable')
    values = set(enabled_options(model))
    models = values & ADVANCED_MODELS
    incomplete = False
    for family in sorted(values & ADVANCED_FAMILIES.keys()):
        try:
            if family == model.get('currentValue'):
                options = _session_options(session)
            else:
                settings = call('session/set_config_option', {'sessionId':session_id,'configId':model['id'],'value':family})
                options = _session_options(settings)
        except ValueError:
            incomplete = True
            continue
        if options.get('model', {}).get('currentValue') != family:
            incomplete = True
            continue
        levels = set(enabled_options(options.get('thought_level', {}))) & set(ADVANCED_FAMILIES[family][2])
        models.update(f'{family}-{level}' for level in levels)
    tier = (session.get('_meta') or {}).get('antigravity', {}).get('tier') or {}
    if not isinstance(tier, dict):
        tier = {}
    name, ident = tier.get('name'), tier.get('id')
    return {'models': sorted(models), 'incomplete': incomplete or not models,
            'tier_id': ident if isinstance(ident, str) and re.fullmatch(r'[a-zA-Z0-9._-]{1,64}', ident) else None,
            'tier_name': tier_display_name(ident,name)}


def read_catalog(account, network_env):
    source = account['root'] / 'home/.gemini/antigravity-cli'
    with tempfile.TemporaryDirectory(prefix='workbench-catalog-', dir='/dev/shm') as folder:
        root = Path(folder)
        profile = root / 'home'
        config = profile / '.gemini/antigravity-cli'
        workspace = root / 'workspace'
        config.mkdir(parents=True, mode=0o700)
        workspace.mkdir(mode=0o700)
        for name in ('antigravity-oauth-token','settings.json','jetski_state.pbtxt','cache/onboarding.json'):
            original = source / name
            if name in ('jetski_state.pbtxt','cache/onboarding.json') and not original.exists():
                continue
            if original.is_symlink() or not original.is_file() or original.stat().st_size > 1024*1024:
                raise ValueError('authorization_not_ready')
            data = original.read_bytes()
            if name=='antigravity-oauth-token' and json.loads(data).get('id_token_email','').casefold()!=account['email'].casefold():
                raise ValueError('authorization_not_ready')
            target = config / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open('xb') as f:
                os.fchmod(f.fileno(),0o600)
                f.write(data)
        env = {**isolated_cli_home(profile),
               'PATH':'/usr/bin:/bin', 'LANG':'C.UTF-8', 'SSH_TTY':'catalog',
               'SSH_CONNECTION':'catalog', 'AGY_CLI_DISABLE_AUTO_UPDATE':'true', **network_env}
        result = read_acp_catalog(account['binary'], workspace, env)
        if not cli_identity_matches(profile,account['email']):
            raise ValueError('authorization_not_ready')
        return result


def read_acp_catalog(binary, workspace, env):
    with subprocess.Popen([str(binary),'acp'], cwd=workspace, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                          start_new_session=True) as proc, selectors.DefaultSelector() as io:
        io.register(proc.stdout,selectors.EVENT_READ)
        buffer = b''
        next_id = 0
        deadline = time.monotonic() + 24

        def call(method, params):
            nonlocal buffer, next_id
            next_id += 1
            request = {'jsonrpc':'2.0','id':next_id,'method':method,'params':params}
            proc.stdin.write((json.dumps(request)+'\n').encode())
            while time.monotonic()<deadline:
                if not io.select(min(.2, max(0,deadline-time.monotonic()))):
                    continue
                packet = os.read(proc.stdout.fileno(),65536)
                if not packet:
                    break
                buffer += packet
                if len(buffer)>1024*1024:
                    raise ValueError('catalog_response_too_large')
                while b'\n' in buffer:
                    line,buffer = buffer.split(b'\n',1)
                    try:
                        response = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(response,dict):
                        continue
                    if 'method' in response and 'id' in response:
                        raise ValueError('unexpected_tool_request')
                    if response.get('id')==next_id:
                        if not isinstance(response.get('result'),dict):
                            raise ValueError('catalog_request_rejected')
                        return response['result']
            raise ValueError('catalog_request_timeout')

        try:
            return collect_catalog(call,workspace)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid,signal.SIGTERM)
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid,signal.SIGKILL)
                    proc.wait(timeout=2)
                except ProcessLookupError:
                    pass
