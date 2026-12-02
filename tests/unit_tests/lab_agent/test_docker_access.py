import json
import stat
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from jiuwenswarm.lab_agent import docker_access


class DockerAccessTests(unittest.TestCase):
    def test_missing_identity_names_preserve_socket_metadata_and_daemon_check(self):
        socket = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=10002, st_gid=10003)
        for owner_known, group_known in ((False, True), (True, False), (False, False)):
            users = {10002: SimpleNamespace(pw_name="socket-owner")} if owner_known else {}
            groups = {10003: SimpleNamespace(gr_name="socket-group")} if group_known else {}
            with (
                self.subTest(owner_known=owner_known, group_known=group_known),
                patch.object(docker_access.os, "geteuid", return_value=10001),
                patch.object(docker_access.os, "stat", return_value=socket),
                patch.object(docker_access.pwd, "getpwuid", side_effect=users.__getitem__),
                patch.object(docker_access.pwd, "getpwnam", side_effect=KeyError),
                patch.object(docker_access.grp, "getgrgid", side_effect=groups.__getitem__),
                patch.object(docker_access, "_command", return_value=b"client"),
                patch.object(docker_access, "_docker", side_effect=PermissionError("socket denied")),
            ):
                result = docker_access.inspect_access()
                self.assertEqual(result["uid"], 10001)
                self.assertEqual(result["invoking_user"], "10001")
                self.assertFalse(result["service_user_exists"])
                self.assertFalse(result["invoking_uid_matches_service_user"])
                self.assertEqual(result["socket"], {
                    "is_socket": True,
                    "owner": "socket-owner" if owner_known else "10002",
                    "group": "socket-group" if group_known else "10003",
                    "mode": "0660",
                })
                self.assertEqual(result["errors"], ["socket denied"])
                self.assertFalse(result["daemon_access"])

    def test_permission_denied_leaves_server_and_images_unknown(self):
        with (
            patch.object(docker_access, "_command", return_value=b"client"),
            patch.object(
                docker_access, "_docker", side_effect=PermissionError("socket denied")
            ) as cli,
        ):
            result = docker_access.inspect_access("absent-spark-probe-user")
        self.assertFalse(result["daemon_access"])
        self.assertIsNone(result["negotiated_api"])
        self.assertIsNone(result["local_image_count"])
        self.assertFalse(result["service_user_exists"])
        self.assertIn("socket denied", result["errors"])
        self.assertEqual(cli.call_count, 1)

    def test_image_inventory_and_pin_use_only_read_operations(self):
        image = "sha256:" + "a" * 64
        metadata = {"Id": image, "Architecture": "arm64", "Os": "linux", "Config": {}}
        commands = {
            ("version", "--format", "{{json .}}"): json.dumps(
                {
                    "Client": {"ApiVersion": "1.48"},
                    "Server": {"ApiVersion": "1.50", "MinAPIVersion": "1.40"},
                }
            ).encode(),
            ("image", "ls", "--all", "--quiet", "--no-trunc"): (
                image + "\n" + image
            ).encode(),
            ("image", "inspect", image): json.dumps([metadata]).encode(),
        }
        with (
            patch.object(docker_access, "_command", return_value=b"client"),
            patch.object(
                docker_access, "_docker", side_effect=lambda *args: commands[args]
            ),
        ):
            result = docker_access.inspect_access(image=image)
        self.assertTrue(result["daemon_access"])
        self.assertEqual(result["local_image_count"], 1)
        self.assertEqual(result["image"]["local_id"], image)
        self.assertEqual(result["negotiated_api"]["minimum_server_api"], "1.40")

    def test_tag_is_rejected_before_contacting_daemon(self):
        with (
            patch.object(docker_access, "_docker") as cli,
            self.assertRaises(ValueError),
        ):
            docker_access.inspect_access(image="ubuntu:latest")
        cli.assert_not_called()
