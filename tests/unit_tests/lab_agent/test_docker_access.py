import json
import unittest
from unittest.mock import patch

from jiuwenswarm.lab_agent import docker_access


class DockerAccessTests(unittest.TestCase):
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
