"""Installer structure checks only; compiler/signing/launchctl are fixtures, no audio."""
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from kiohermes.install import install, LABEL


class InstallerTest(unittest.TestCase):
    def test_plist_and_desktop_host_have_no_secrets_or_boot_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory)
            interpreter=home/'venv/bin/python'
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
            calls=[]
            def run(args,**kwargs):
                calls.append(args)
                if 'swiftc' in str(args[0]):
                    Path(args[-1]).write_bytes(b'UNIT TEST COMPILER FIXTURE - NOT AN EXECUTABLE')
                class Result:
                    returncode=0
                    stdout=b'{"version":"0.2.0rc1"}'
                return Result()
            with patch('kiohermes.install.sys.platform','darwin'), \
                    patch('kiohermes.install.os.geteuid',return_value=501), \
                    patch('kiohermes.install.Path.home',return_value=home), \
                    patch('kiohermes.install.subprocess.run',side_effect=run):
                result=install(interpreter,activate=False)
            self.assertFalse(result['audio_started'])
            plist=plistlib.loads((home/'Library/LaunchAgents'/f'{LABEL}.plist').read_bytes())
            self.assertTrue(plist['RunAtLoad'])
            self.assertNotIn('OPENAI_API_KEY',plist['EnvironmentVariables'])
            self.assertNotIn('on',plist['ProgramArguments'])
            info=plistlib.loads((home/'Applications/kiohermes.app/Contents/Info.plist').read_bytes())
            self.assertIn('NSMicrophoneUsageDescription',info)
            self.assertTrue(info['LSUIElement'])
            self.assertFalse(any(args[0]=='launchctl' for args in calls))
            saved=json.loads((home/'.config/kiohermes/desktop.json').read_text())
            self.assertEqual(saved['runtime_python'],str(interpreter))


if __name__=='__main__': unittest.main()
