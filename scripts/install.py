#!/usr/bin/python3
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import secrets
import tempfile

def install_files(home, source):
    target = home / '.local/share/codex-tools'
    guard = home / '.local/share/codex-browser-guard'
    backups = target / 'backups' / datetime.datetime.now().strftime('%Y%m%dT%H%M%S%f')
    for directory in [target, guard, backups, home / '.local/bin', home / '.codex', home / '.config/codex-tools', home / 'Library/LaunchAgents']:
        directory.mkdir(parents=True, exist_ok=True)
    target.chmod(0o700)
    backups.chmod(0o700)

    def write(path, data, mode=0o600):
        if path.is_symlink():
            raise RuntimeError('Refusing to overwrite a symlink: ' + str(path))
        if path.exists() and path.read_bytes() == data:
            return
        if path.exists():
            backup = backups / str(path.relative_to(home)).replace('/', '__')
            backup.write_bytes(path.read_bytes())
            backup.chmod(0o600)
        path.write_bytes(data)
        path.chmod(mode)

    scripts = target / 'scripts'
    scripts.mkdir(exist_ok=True)
    for path in (source / 'scripts').glob('*.py'):
        write(scripts / path.name, path.read_bytes(), 0o700)
    write(guard / 'codex-browser-guard.py', (source / 'scripts/codex-browser-guard.py').read_bytes(), 0o700)
    for name, destination in [('codex-tools', scripts / 'codex-tools.py'), ('codex-browser-guard', guard / 'codex-browser-guard.py')]:
        command = home / '.local/bin' / name
        if command.exists() or command.is_symlink():
            if not command.is_symlink() or command.resolve() != destination.resolve():
                raise RuntimeError('Existing command belongs to another installation: ' + str(command))
        else:
            command.symlink_to(destination)
    shell = b'''codex() {
  "$HOME/.local/bin/codex-browser-guard" --quiet || print -u2 'Codex: browser guard failed; see ~/.local/share/codex-browser-guard/state/status.json'
  command "$HOME/.local/bin/codex" "$@"
}
alias cx='"$HOME/.local/bin/codex-tools" run'
'''
    write(guard / 'shell.zsh', shell)
    block = '\n# Codex browser configuration guard\n[[ ! -r "$HOME/.local/share/codex-browser-guard/shell.zsh" ]] || source "$HOME/.local/share/codex-browser-guard/shell.zsh"\n'
    for name in ['.zprofile', '.zshrc']:
        path = home / name
        content = path.read_text() if path.exists() else ''
        if 'source "$HOME/.local/share/codex-browser-guard/shell.zsh"' not in content:
            write(path, (content + block).encode())
    hooks_path = home / '.codex/hooks.json'
    hooks = json.loads(hooks_path.read_text()) if hooks_path.exists() else {'description': 'codex-tools session identity', 'hooks': {}}
    command = '/usr/bin/python3 "$HOME/.local/share/codex-tools/scripts/session-hook.py"'
    for event in ['SessionStart', 'UserPromptSubmit']:
        groups = hooks.setdefault('hooks', {}).setdefault(event, [])
        if not any(handler.get('command') == command for group in groups for handler in group.get('hooks', [])):
            groups.append({'hooks': [{'type': 'command', 'command': command, 'timeout': 3}]})
    phone_command = '/usr/bin/python3 "$HOME/.local/share/codex-tools/scripts/notify-phone.py"'
    for event in ['SessionStart', 'UserPromptSubmit', 'Stop', 'PermissionRequest',
                  'PreToolUse', 'PostToolUse', 'Interrupt', 'SessionEnd']:
        groups = hooks.setdefault('hooks', {}).setdefault(event, [])
        if not any(handler.get('command') == phone_command for group in groups for handler in group.get('hooks', [])):
            groups.append({'hooks': [{'type': 'command', 'command': phone_command, 'timeout': 3}]})
    write(hooks_path, (json.dumps(hooks, ensure_ascii=False, indent=2) + '\n').encode())
    # Reuse Claude's delivery config rather than create another phone subscription.
    notify = home / '.codex/notify.env'
    if not notify.exists() and not (home / '.claude/notify.env').exists():
        write(notify, ('# Subscribe to this topic in the ntfy phone app.\n'
                       'NTFY_TOPIC=codex-' + secrets.token_hex(16) + '\n'
                       'IDLE_NOTIFY_SECONDS=30\nBACKGROUND_WAIT_LIMIT_SECONDS=900\n').encode())
    options = home / '.config/codex-tools/status.json'
    if not options.exists():
        write(options, (source / 'examples/status.json').read_bytes())
    agent = {
        'Label': 'com.dima.codex-browser-guard',
        'ProgramArguments': ['/usr/bin/python3', str(guard / 'codex-browser-guard.py'), '--quiet'],
        'RunAtLoad': True, 'StartInterval': 30, 'ThrottleInterval': 5,
        'WatchPaths': [str(home / '.codex/config.toml'), str(home / '.codex/plugins/cache/openai-bundled'), str(home / '.codex/packages/standalone')],
        'StandardOutPath': str(guard / 'launchagent.stdout.log'),
        'StandardErrorPath': str(guard / 'launchagent.stderr.log'),
    }
    write(home / 'Library/LaunchAgents/com.dima.codex-browser-guard.plist', plistlib.dumps(agent))


GIT_HOOK = 'hook.codex-tools-strip-signature'
GIT_COMMAND = '"$HOME/.local/share/codex-tools/git-hooks/commit-msg"'
GIT_EVENTS = ('prepare-commit-msg', 'commit-msg')


def install_git_hook(home, source):
    """Register alongside hookdir hooks, without changing core.hooksPath."""
    help_text = subprocess.run(
        ['git', 'hook', '-h'],
        capture_output=True,
        text=True,
        env={**os.environ, 'LC_ALL': 'C'},
    )
    if 'hook list' not in help_text.stdout + help_text.stderr:
        print('Git lacks configurable hooks. Skipping Codex signature cleanup.')
        return False

    def values(field):
        result = subprocess.run(
            ['git', 'config', '--global', '--get-all', GIT_HOOK + '.' + field],
            capture_output=True,
            text=True,
        )
        if result.returncode not in (0, 1):
            result.check_returncode()
        return result.stdout.splitlines()

    commands = values('command')
    events = values('event')
    if (commands and commands != [GIT_COMMAND]) or set(events).difference(GIT_EVENTS):
        raise RuntimeError('Conflicting global Git hook: ' + GIT_HOOK)
    target = home / '.local/share/codex-tools/git-hooks/commit-msg'
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise RuntimeError('Refusing to overwrite a symlink: ' + str(target))
    data = (source / 'scripts/git-hooks/commit-msg').read_bytes()
    if not target.exists() or target.read_bytes() != data or not os.access(target, os.X_OK):
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            output.write(data)
            os.fchmod(output.fileno(), 0o700)
        os.replace(output.name, target)
    if not commands:
        subprocess.run(['git', 'config', '--global', GIT_HOOK + '.command', GIT_COMMAND], check=True)
    for event in GIT_EVENTS:
        if event not in events:
            subprocess.run(['git', 'config', '--global', '--add', GIT_HOOK + '.event', event], check=True)
    return True


RESTORE_VERSION = '1.1.11'
RESTORE_ORIGINAL = '71e211f93c5707254b3e33e381afe166399f53e1816006dbb9076eced28307dd'
RESTORE_PREVIOUS = 'befbf599e3aced00e0e7abfa5c874a3947fa125ca669604d537b50668f068094'
RESTORE_FIRST_PATCH = 'da8e01629ab4d692cf6b9aa994bb2927d3a0c67a9d83b093743e292abd0c1847'
RESTORE_PATCHED = 'b3d06ed25509be99f344d447048c6d72ae286d1cb299f3dd03e5081c41ac6550'
RESTORE_MODULES = {
    'terminalCwd.js': '5a4f0867633a87c31501e6603276b43b18c1fb086a5cc180848dada3ad5b21c6',
    'restoreTerminals.js': '1a4949a0f5e725e1e5325bfac489a6dc559720b40d1d0fb268898dd3a38d1498',
}


def patch_restore_startup(original, helper):
    start = original.index(b'        if (config.runOnStartup')
    end = original.index(b'exports.activate = activate;', start)
    startup = b"""        if (config.runOnStartup && config.terminalWindows?.length) {
            yield restoreMissing(
                config,
                vscode,
                require("./terminalCwd").resolveTerminalCwd,
                require("./utils").delay,
            );
        }
    });
}

"""
    return original[:start] + startup + helper + original[end:]


def install_restore_terminals(home, source):
    extensions = home / '.vscode/extensions'
    name = 'ethansk.restore-terminals-' + RESTORE_VERSION
    candidates = list(extensions.glob('ethansk.restore-terminals-*'))
    root = extensions / name
    if candidates != [root] or root.is_symlink():
        print(f'Restore Terminals skipped. Expected a single installation of {RESTORE_VERSION}.')
        return False
    out = root / 'out'
    target = out / 'extension.js'
    if out.is_symlink() or target.is_symlink() or not target.is_file():
        print('Restore Terminals skipped. Unexpected extension layout.')
        return False
    for module, expected in RESTORE_MODULES.items():
        path = out / module
        if not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            print(f'Restore Terminals skipped. Unexpected {module}.')
            return False

    original = target.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    if digest == RESTORE_PATCHED:
        print('Restore Terminals already patched.')
        return True
    if digest not in (RESTORE_ORIGINAL, RESTORE_PREVIOUS, RESTORE_FIRST_PATCH):
        print('Restore Terminals skipped. Unknown changes in extension.js.')
        return False

    helper = source / 'scripts/patches/restore-terminals.js'
    updated = patch_restore_startup(original, helper.read_bytes())
    if hashlib.sha256(updated).hexdigest() != RESTORE_PATCHED:
        raise RuntimeError('Unexpected Restore Terminals patch result')
    with tempfile.TemporaryDirectory(dir=out) as directory:
        staged = pathlib.Path(directory) / target.name
        staged.write_bytes(updated)
        stamp = datetime.datetime.now().strftime('%Y%m%dT%H%M%S%f')
        backup = home / '.local/share/codex-tools/backups' / (stamp + '-restore-terminals')
        backup.mkdir(mode=0o700, parents=True)
        shutil.copy2(target, backup / target.name)
        staged.chmod(target.stat().st_mode & 0o777)
        if target.is_symlink() or target.read_bytes() != original:
            raise RuntimeError('Restore Terminals changed during installation')
        staged.replace(target)
    print(f'Patched Restore Terminals. Backup: {backup}')
    return True


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--git-hook-only', action='store_true', help='Install only the global Git signature cleaner')
    modes.add_argument('--restore-terminals-only', action='store_true', help='Patch only VS Code Restore Terminals')
    args = parser.parse_args()
    source = pathlib.Path(__file__).resolve().parents[1]
    home = pathlib.Path.home()
    if args.restore_terminals_only:
        if not install_restore_terminals(home, source):
            raise SystemExit(1)
        return
    if args.git_hook_only:
        if install_git_hook(home, source):
            print('Installed Codex signature cleanup for Git.')
        return
    subprocess.run(['/usr/bin/python3', '-m', 'unittest', 'discover', '-s', str(source / 'tests')], check=True)
    install_files(home, source)
    install_git_hook(home, source)
    install_restore_terminals(home, source)
    subprocess.run([str(home / '.local/bin/codex-browser-guard')], check=True)
    subprocess.run(['/bin/zsh', '-n', str(home / '.local/share/codex-browser-guard/shell.zsh')], check=True)
    label = 'gui/' + str(os.getuid()) + '/com.dima.codex-browser-guard'
    if subprocess.run(['/bin/launchctl', 'print', label], capture_output=True).returncode == 0:
        subprocess.run(['/bin/launchctl', 'bootout', label], check=True)
    subprocess.run(['/bin/launchctl', 'bootstrap', 'gui/' + str(os.getuid()), str(home / 'Library/LaunchAgents/com.dima.codex-browser-guard.plist')], check=True)
    print('Installed. New terminal: cx. Review codex-tools hooks in /hooks.')

if __name__ == '__main__':
    main()
