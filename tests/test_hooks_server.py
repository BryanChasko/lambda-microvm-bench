"""Unit tests for image/hooks_server.py.

No test mounts anything or starts a process. run_cmd and the child starter are
replaced with stubs, and state goes to a temp directory.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

IMAGE_DIR = Path(__file__).resolve().parent.parent / "image"
sys.path.insert(0, str(IMAGE_DIR))

import hooks_server as hs  # noqa: E402

FS_ID = "fs-0123456789abcdef0"
AP_BARE = "fsap-0123456789abcdef0"
AP_ARN = f"arn:aws:s3files:us-west-2:example-account:file-system/{FS_ID}/access-point/{AP_BARE}"


class StateTestCase(unittest.TestCase):
    """Point the module at a temp state dir and a temp mount point, and stub side effects."""

    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.state_dir = tmp / "state"
        self.mount_point = tmp / "home-coder"
        self.ttyd = mock.Mock()
        patches = [
            mock.patch.object(hs, "STATE_DIR", self.state_dir),
            mock.patch.object(
                hs, "MOUNT_STATE_FILE", self.state_dir / "mount_state.json"
            ),
            mock.patch.object(
                hs, "PROJECT_STATE_FILE", self.state_dir / "project.json"
            ),
            mock.patch.object(hs, "VALIDATE_MARKER", self.state_dir / "validate.done"),
            mock.patch.object(hs, "MOUNT_POINT", str(self.mount_point)),
            mock.patch.object(hs, "FS_ID_ENV", ""),
            mock.patch.object(hs, "start_ttyd", self.ttyd),
            mock.patch.object(hs, "_start_child", mock.Mock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.run_cmd = mock.Mock(return_value=(0, "", ""))
        p = mock.patch.object(hs, "run_cmd", self.run_cmd)
        p.start()
        self.addCleanup(p.stop)


class ParsingTests(unittest.TestCase):
    def test_empty_body_is_empty_payload(self) -> None:
        self.assertEqual(hs.parse_payload(b""), {})

    def test_non_object_body_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            hs.parse_payload(b"[1, 2]")

    def test_invalid_json_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            hs.parse_payload(b"{not json")

    def test_bare_access_point_is_kept(self) -> None:
        self.assertEqual(hs.access_point_id(AP_BARE), AP_BARE)

    def test_access_point_arn_is_reduced_to_bare_id(self) -> None:
        self.assertEqual(hs.access_point_id(AP_ARN), AP_BARE)

    def test_access_point_with_shell_characters_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            hs.access_point_id("fsap-abc; rm -rf /")

    def test_missing_access_point_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            hs.access_point_id(None)

    def test_file_system_id_falls_back_to_environment(self) -> None:
        with mock.patch.object(hs, "FS_ID_ENV", FS_ID):
            self.assertEqual(hs.file_system_id(None), FS_ID)

    def test_file_system_id_rejects_non_fs_value(self) -> None:
        with self.assertRaises(ValueError):
            hs.file_system_id("bucket-name")


class RunHookTests(StateTestCase):
    def test_successful_run_mounts_and_saves_state(self) -> None:
        result = hs.handle_run({"filesystemId": FS_ID, "accessPointArn": AP_ARN})

        self.assertEqual(result, {"status": "ok", "mounted": str(self.mount_point)})
        argv = self.run_cmd.call_args.args[0]
        self.assertEqual(argv[:4], ["mount", "-t", "s3files", "-o"])
        self.assertEqual(argv[4], f"accesspoint={AP_BARE}")
        saved = json.loads((self.state_dir / "mount_state.json").read_text())
        self.assertEqual(saved, {"accessPoint": AP_BARE, "fsId": FS_ID})
        self.ttyd.assert_called_once()

    def test_failed_mount_does_not_raise_and_still_starts_shell(self) -> None:
        self.run_cmd.return_value = (1, "", "boom")

        result = hs.handle_run({"filesystemId": FS_ID, "accessPointArn": AP_ARN})

        self.assertEqual(result, {"status": "ok", "mounted": None})
        self.assertFalse((self.state_dir / "mount_state.json").exists())
        self.ttyd.assert_called_once()

    def test_timed_out_mount_does_not_raise(self) -> None:
        import subprocess

        self.run_cmd.side_effect = subprocess.TimeoutExpired(["mount"], 50)

        result = hs.handle_run({"filesystemId": FS_ID, "accessPointArn": AP_ARN})

        self.assertIsNone(result["mounted"])
        self.ttyd.assert_called_once()

    def test_run_saves_project_state_before_mount(self) -> None:
        hs.handle_run({"filesystemId": FS_ID, "accessPointArn": AP_ARN, "prompt": "x"})

        project = json.loads((self.state_dir / "project.json").read_text())
        self.assertEqual(project, {"filesystemId": FS_ID, "accessPointArn": AP_ARN})


class ResumeHookTests(StateTestCase):
    def test_resume_uses_saved_mount_state_when_payload_is_empty(self) -> None:
        hs.handle_run({"filesystemId": FS_ID, "accessPointArn": AP_ARN})
        self.run_cmd.reset_mock()

        result = hs.handle_resume({})

        self.assertEqual(result["mounted"], str(self.mount_point))
        self.assertIn(f"accesspoint={AP_BARE}", self.run_cmd.call_args.args[0])

    def test_resume_without_any_mount_state_still_succeeds(self) -> None:
        result = hs.handle_resume({})

        self.assertIsNone(result["mounted"])
        self.run_cmd.assert_not_called()
        self.ttyd.assert_called_once()


class ValidateAndReadyTests(StateTestCase):
    def test_validate_reports_validating_then_validated(self) -> None:
        self.assertEqual(hs.handle_validate({}), {"status": "validating"})
        hs._validate_thread.join(timeout=5)

        self.assertEqual(hs.handle_validate({}), {"status": "validated"})
        self.assertTrue((self.state_dir / "validate.done").exists())

    def test_ready_reports_missing_binary(self) -> None:
        with mock.patch.object(hs.shutil, "which", return_value=None):
            result = hs.handle_ready({})

        self.assertEqual(result["status"], "unhealthy")
        self.assertEqual(result["missing"], hs.REQUIRED_BINARIES)

    def test_ready_self_heals_marker_when_validate_was_skipped(self) -> None:
        with mock.patch.object(hs.shutil, "which", return_value="/usr/bin/x"):
            result = hs.handle_ready({})

        self.assertEqual(result, {"status": "healthy"})
        self.assertTrue((self.state_dir / "validate.done").exists())


class SuspendTerminateTests(StateTestCase):
    def test_suspend_unmounts_and_does_not_raise_on_failure(self) -> None:
        self.run_cmd.return_value = (32, "", "not mounted")

        self.assertEqual(hs.HOOKS["suspend"]({})["status"], "ok")
        self.assertEqual(self.run_cmd.call_args.args[0][:2], ["umount", "-l"])

    def test_terminate_unmounts(self) -> None:
        self.assertEqual(hs.HOOKS["terminate"]({})["status"], "ok")
        self.run_cmd.assert_called_once()


if __name__ == "__main__":
    unittest.main()
