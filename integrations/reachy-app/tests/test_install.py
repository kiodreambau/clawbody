"""Installer structure checks only; compiler/signing/launchctl are fixtures, no audio."""

import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kiohermes.install import LABEL, install


class InstallerTest(unittest.TestCase):
    def test_plist_and_desktop_host_have_no_secrets_or_boot_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            interpreter = home / "venv/bin/python"
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
            calls = []

            def run(args, **kwargs):
                calls.append(args)
                if "swiftc" in str(args[0]):
                    Path(args[-1]).write_bytes(b"UNIT TEST COMPILER FIXTURE - NOT AN EXECUTABLE")

                class Result:
                    returncode = 0
                    stdout = b'{"version":"0.2.0rc1"}'

                return Result()

            with (
                patch("kiohermes.install.sys.platform", "darwin"),
                patch("kiohermes.install.os.geteuid", return_value=501),
                patch("kiohermes.install.Path.home", return_value=home),
                patch("kiohermes.install.subprocess.run", side_effect=run),
            ):
                result = install(interpreter, activate=False)
            self.assertFalse(result["audio_started"])
            plist = plistlib.loads((home / "Library/LaunchAgents" / f"{LABEL}.plist").read_bytes())
            self.assertTrue(plist["RunAtLoad"])
            self.assertNotIn("OPENAI_API_KEY", plist["EnvironmentVariables"])
            self.assertNotIn("on", plist["ProgramArguments"])
            info = plistlib.loads((home / "Applications/kiohermes.app/Contents/Info.plist").read_bytes())
            self.assertIn("NSMicrophoneUsageDescription", info)
            self.assertTrue(info["LSUIElement"])
            self.assertFalse(any(args[0] == "launchctl" for args in calls))
            saved = json.loads((home / ".config/kiohermes/desktop.json").read_text())
            self.assertEqual(saved["runtime_python"], str(interpreter))

    def test_robot_and_desktop_jobs_preserve_policy_backups_and_build_order(self):
        import subprocess

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            python = home / "runtime-python"
            robot = home / "robot-python"
            serial = home / "fixture-serial"
            for path in (python, robot, serial):
                path.touch()
            calls = []

            def run(args, **kwargs):
                calls.append(args)
                if "swiftc" in str(args[0]):
                    Path(args[-1]).write_bytes(b"UNIT TEST COMPILER FIXTURE")
                return subprocess.CompletedProcess(args, 0, stdout=b"{}")

            with (
                patch("kiohermes.install.sys.platform", "darwin"),
                patch("kiohermes.install.os.geteuid", return_value=501),
                patch("kiohermes.install.Path.home", return_value=home),
                patch("kiohermes.install.subprocess.run", side_effect=run),
            ):
                install(python, robot_python=robot, serial=str(serial))
                config = home / ".config/kiohermes/desktop.json"
                agents = home / "Library/LaunchAgents"
                before = {path: path.read_bytes() for path in [config, *agents.glob("*.plist")]}
                result = install(python, robot_python=robot, serial=str(serial), replace=True)
            for path, content in before.items():
                backups = list(path.parent.glob(path.name + ".backup-*"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_bytes(), content)
            self.assertEqual(
                [Path(args[0]).name for args in calls], [python.name, "swiftc", "codesign", "codesign"] * 2
            )
            self.assertFalse(result["activated"])
            self.assertEqual(len(result["launch_agents"]), 2)
            jobs = [plistlib.loads(Path(path).read_bytes()) for path in result["launch_agents"]]
            for job in jobs:
                self.assertTrue(job["RunAtLoad"])
                self.assertEqual(job["KeepAlive"], {"SuccessfulExit": False})
                self.assertEqual(job["ThrottleInterval"], 30)
                self.assertEqual(job["Umask"], 0o077)
                self.assertEqual(job["EnvironmentVariables"]["HF_HUB_OFFLINE"], "1")
            robot_args = jobs[1]["ProgramArguments"]
            self.assertEqual(robot_args[:4], [str(robot), "-I", "-m", "reachy_mini.daemon.app.main"])
            for flag in ("--no-media", "--no-wake-up-on-start", "--no-goto-sleep-on-stop", "--no-preload-datasets"):
                self.assertIn(flag, robot_args)
            self.assertEqual(robot_args[robot_args.index("--serialport") + 1], str(serial))
            self.assertEqual(robot_args[robot_args.index("--fastapi-host") + 1], "127.0.0.1")

    def test_cli_activation_failure_is_nonzero_and_never_activated(self):
        import contextlib
        import io

        from kiohermes.cli import main
        from kiohermes.install import ActivationError

        stderr, stdout = io.StringIO(), io.StringIO()
        with (
            patch("kiohermes.install.install", side_effect=ActivationError("Use an external owner shell")),
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(stdout),
        ):
            code = main(["install-autostart", "--activate"])
        self.assertNotEqual(code, 0)
        result = json.loads(stderr.getvalue())
        self.assertEqual(result["error"], "autostart_activation_failed")
        self.assertFalse(result["activated"])
        self.assertIn("external owner shell", result["hint"])
        self.assertEqual(stdout.getvalue(), "")

    def test_rejected_activation_is_actionable_and_never_reported_as_success(self):
        import subprocess

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            interpreter = home / "venv/bin/python"
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
            calls = []

            def run(args, **kwargs):
                calls.append(args)
                if "swiftc" in str(args[0]):
                    Path(args[-1]).write_bytes(b"UNIT TEST COMPILER FIXTURE")
                if args[:2] == ["launchctl", "bootstrap"]:
                    raise subprocess.CalledProcessError(1, args, stderr=b"private fixture diagnostic")
                return subprocess.CompletedProcess(args, 0, stdout=b"{}")

            with (
                patch("kiohermes.install.sys.platform", "darwin"),
                patch("kiohermes.install.os.geteuid", return_value=501),
                patch("kiohermes.install.Path.home", return_value=home),
                patch("kiohermes.install.subprocess.run", side_effect=run),
            ):
                with self.assertRaisesRegex(RuntimeError, "external.*shell") as caught:
                    install(interpreter, activate=True)
            self.assertNotIn("private fixture diagnostic", str(caught.exception))
            self.assertEqual([args[1] for args in calls if args[0] == "launchctl"], ["bootout", "enable", "bootstrap"])


if __name__ == "__main__":
    unittest.main()
