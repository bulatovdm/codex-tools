import pathlib
import plistlib
import subprocess
import sys
import unittest


SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / 'scripts'


class ChromeProfileTests(unittest.TestCase):
    def test_profile_is_deterministic_and_targets_only_chatgpt(self):
        standalone = subprocess.check_output([
            sys.executable,
            str(SCRIPTS / 'chrome-profile.py'),
            '--print',
        ])
        cli = subprocess.check_output([
            sys.executable,
            str(SCRIPTS / 'codex-tools.py'),
            'chrome-profile',
            '--print',
        ])
        self.assertEqual(cli, standalone)

        profile = plistlib.loads(cli)
        self.assertEqual(profile['PayloadScope'], 'User')
        payload, = profile['PayloadContent']
        self.assertEqual(payload['PayloadType'], 'com.apple.ManagedClient.preferences')
        self.assertEqual(payload['PayloadContent'], {
            'com.google.Chrome': {
                'Forced': [{
                    'mcx_preference_settings': {
                        'ExtensionInstallForcelist': ['hehggadaopoacecdllhhajmbjkdcmajg'],
                    },
                }],
            },
        })


if __name__ == '__main__':
    unittest.main()
