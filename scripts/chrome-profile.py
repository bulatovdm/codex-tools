#!/usr/bin/python3
import argparse
import pathlib
import plistlib
import subprocess
import sys
import tempfile


PROFILE_NAME = 'ChatGPT в Chrome'
PROFILE_IDENTIFIER = 'local.chatgpt.chrome.extension'
EXTENSION_ID = 'hehggadaopoacecdllhhajmbjkdcmajg'


def profile_bytes():
    settings = {'ExtensionInstallForcelist': [EXTENSION_ID]}
    preferences = {
        'com.google.Chrome': {
            'Forced': [{'mcx_preference_settings': settings}],
        },
    }
    payload = {
        'PayloadType': 'com.apple.ManagedClient.preferences',
        'PayloadVersion': 1,
        'PayloadIdentifier': f'{PROFILE_IDENTIFIER}.preferences',
        'PayloadUUID': '9D0211C0-366B-4DBC-8BAC-DBD1E3FEE0AC',
        'PayloadDisplayName': 'Google Chrome',
        'PayloadContent': preferences,
    }
    profile = {
        'PayloadType': 'Configuration',
        'PayloadVersion': 1,
        'PayloadIdentifier': PROFILE_IDENTIFIER,
        'PayloadUUID': 'C679EA70-1964-4723-AB64-14194B203832',
        'PayloadDisplayName': PROFILE_NAME,
        'PayloadDescription': 'Устанавливает расширение ChatGPT из Chrome Web Store через политику Google Chrome.',
        'PayloadScope': 'User',
        'PayloadContent': [payload],
    }
    return plistlib.dumps(profile, sort_keys=False)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Открыть профиль macOS для установки управляемого расширения ChatGPT.',
    )
    parser.add_argument(
        '--print',
        dest='print_profile',
        action='store_true',
        help='Вывести XML профиля в stdout.',
    )
    args = parser.parse_args(argv)
    if args.print_profile:
        sys.stdout.buffer.write(profile_bytes())
        return 0
    if sys.platform != 'darwin':
        parser.error('Открыть профиль можно только на macOS. Для просмотра XML используйте --print.')

    try:
        directory = pathlib.Path(tempfile.mkdtemp(prefix='codex-tools-chrome-profile-'))
        path = directory / 'ChatGPT-in-Chrome.mobileconfig'
        path.write_bytes(profile_bytes())
    except OSError as error:
        parser.exit(1, f'Не удалось сохранить профиль. {error}\n')

    print(f'Файл профиля {path}', flush=True)
    try:
        subprocess.run(['/usr/bin/open', str(path)], check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Не удалось открыть профиль. Откройте указанный файл в Finder. {error}\n')

    print(f'Подтвердите установку «{PROFILE_NAME}» в системных настройках macOS.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
