"""One-time migration of an existing, running user timer. Run from a reviewed checkout."""
import argparse
import dataclasses
import getpass
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import warnings

if __name__ == '__main__':
    # Allow isolated Python (-I) to import only the sibling reviewed agent.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pull_cd as cd
else:
    from deploy import pull_cd as cd

TIMER = 'slack-auto-mention-cd.timer'
SERVICE = 'slack-auto-mention-cd.service'
PREVIOUS = '262e81ec71c226d84ff1a44b6d8eb80f6920ce44c5c0ae2c9a51353e326fff66'


def system(*args):
    proc = subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=30)
    cd.require(proc.returncode == 0, 'user_unit_operation_failed')
    return proc.stdout.strip()


def state(unit):
    return system('show', unit, '--property=ActiveState', '--value')


def put(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def provision(path):
    if not path.exists() and not path.is_symlink():
        cd.require(sys.stdin.isatty(), 'interactive_terminal_required')
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            value = getpass.getpass('Repository-only read token (hidden): ')
        cd.require(re.fullmatch(r'github_pat_[A-Za-z0-9_]{20,500}', value), 'invalid_delivery_credential')
        with open(path, 'xb') as stream:
            stream.write(value.encode('ascii'))
    return cd.PrivateHTTP(path)


def cutover(action, actors):
    config = Path.home() / '.config/slack-auto-mention/cd.json'
    cd.private_path(config.parent, directory=True)
    settings = cd.Settings.load(config)
    cd.require(settings.enabled, 'existing_delivery_must_be_enabled')
    agent = settings.root / 'agent/pull_cd.py'
    cd.private_path(agent.parent, directory=True)
    cd.require(agent.is_file() and agent.resolve() == agent and agent.stat().st_uid == os.getuid()
               and not agent.stat().st_mode & 0o022, 'check_installed_agent')
    command = system('show', SERVICE, '--property=ExecStart', '--value')
    paths = re.findall(r'\{\s*path=([^;}]+)', command)
    commands = re.findall(r'argv\[\]=([^;}]+)', command)
    expected = f'/usr/bin/python3 -B {agent} --config {config} --apply'
    cd.require([p.strip() for p in paths] == ['/usr/bin/python3']
               and [c.strip() for c in commands] == [expected], 'review_existing_service_command')
    candidate = Path(__file__).with_name('pull_cd.py').read_bytes()
    token = config.with_name('delivery-token')
    if action == 'credential':
        cd.require(not actors and not token.exists() and not token.is_symlink(), 'preserve_existing_token')
        provision(token)
        return {'status': 'credential_saved_not_yet_verified'}
    if action == 'resume':
        cd.require(not actors and settings.private_pushers and agent.read_bytes() == candidate,
                   'review_private_installation')
        cd.require(state(TIMER) == 'inactive' and state(SERVICE) == 'inactive', 'delivery_not_idle')
        gate = cd.PrivateGate(provision(token), settings.private_pushers)
        result = cd.preflight(settings, gate, cd.DockerRuntime(settings))
        system('start', TIMER)
        cd.require(state(TIMER) == 'active', 'check_timer_state')
        return dict(result, timer='active')

    cd.require(actors and not settings.private_pushers and state(TIMER) == 'active'
               and state(SERVICE) == 'inactive', 'expected_active_public_timer_and_idle_service')
    old_agent = agent.read_bytes()
    old_config = config.read_bytes()
    cd.require(hashlib.sha256(old_agent).hexdigest() == PREVIOUS, 'review_existing_agent_hash')
    backup = settings.root / 'before-private'
    cd.require(not backup.exists() and not backup.is_symlink(), 'preserve_previous_backup')
    proposed = dataclasses.replace(settings, private_pushers=actors)
    gate = cd.PrivateGate(provision(token), actors, preview=True)
    runtime = cd.DockerRuntime(proposed)
    result = cd.preflight(proposed, gate, runtime)
    cd.require(result['running'] == result['revision'], 'wait_for_current_public_delivery')
    system('stop', TIMER)
    try:
        cd.require(state(TIMER) == 'inactive' and state(SERVICE) == 'inactive', 'delivery_not_idle')
        with cd.delivery_lock(settings):
            cd.require(agent.read_bytes() == old_agent and config.read_bytes() == old_config,
                       'installation_changed')
            cd.require(gate.head() == result['revision'] == runtime.snapshot()['revision'], 'main_or_runtime_changed')
            backup.mkdir(mode=0o700)
            put(backup / agent.name, old_agent)
            put(backup / config.name, old_config)
            try:
                put(agent, candidate)
                cd.write_metadata(config, dict(json.loads(old_config), private_pushers=actors))
                cd.require(cd.Settings.load(config) == proposed and agent.read_bytes() == candidate,
                           'installation_mismatch')
            except BaseException:
                put(config, old_config)
                put(agent, old_agent)
                raise
    except BaseException:
        if agent.read_bytes() == old_agent and config.read_bytes() == old_config:
            system('start', TIMER)
        raise
    return dict(result, timer='paused', agent='installed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'resume', 'credential'])
    parser.add_argument('--pusher', action='append', type=int, help='approved numeric GitHub user ID, repeat if needed')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        cd.require(os.getuid() != 0, 'run_as_existing_timer_owner')
        print(json.dumps(cutover(args.action, args.pusher)))
        return 0
    except cd.Hold as exc:
        print(json.dumps({'status': 'held', 'reason': str(exc)}))
    except Exception:
        print(json.dumps({'status': 'held', 'reason': 'inspect_user_timer_and_files_locally'}))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
