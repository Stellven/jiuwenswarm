"""Read-only Docker diagnostics for the Unix identity invoking the host Agent."""

import grp
import json
import os
import platform
import pwd
import re
import stat

from .docker_backend import DOCKER, IMAGE, _command, _docker


def _user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _group_name(gid):
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def inspect_access(service_user="spark-lab", image=None):
    if image is not None and not (
        IMAGE.fullmatch(image) or re.fullmatch(r"sha256:[0-9a-f]{64}", image)
    ):
        raise ValueError(
            "Supply an immutable repository digest or full sha256 local image ID"
        )
    uid = os.geteuid()
    try:
        service_uid = pwd.getpwnam(service_user).pw_uid
    except KeyError:
        service_uid = None
    result = {
        "endpoint": DOCKER[-1],
        "architecture": platform.machine(),
        "invoking_user": _user_name(uid),
        "uid": uid,
        "effective_group_ids": sorted({os.getegid(), *os.getgroups()}),
        "service_user": service_user,
        "service_user_exists": service_uid is not None,
        "invoking_uid_matches_service_user": uid == service_uid,
        "socket": None,
        "client_version": None,
        "client_context": None,
        "negotiated_api": None,
        "daemon_access": False,
        "local_image_count": None,
        "image": None,
        "errors": [],
    }
    try:
        sock = os.stat(DOCKER[-1].removeprefix("unix://"))
        result["socket"] = {
            "is_socket": stat.S_ISSOCK(sock.st_mode),
            "owner": _user_name(sock.st_uid),
            "group": _group_name(sock.st_gid),
            "mode": format(stat.S_IMODE(sock.st_mode), "04o"),
        }
    except OSError as exc:
        result["errors"].append(str(exc)[:300])
    try:
        result["client_version"] = _command(["docker", "--version"]).decode().strip()
        # The Agent's command wrapper uses a clean environment and an explicit socket.
        result["client_context"] = (
            _command(["docker", "context", "show"]).decode().strip()
        )
        versions = json.loads(_docker("version", "--format", "{{json .}}"))
        server = versions["Server"]
        if not server:
            raise ValueError("Docker returned no server version")
        result["negotiated_api"] = {
            "client": versions["Client"]["ApiVersion"],
            "server": server["ApiVersion"],
            "minimum_server_api": server.get("MinAPIVersion"),
        }
        result["daemon_access"] = True
        ids = _docker("image", "ls", "--all", "--quiet", "--no-trunc").splitlines()
        result["local_image_count"] = len(set(ids))
        if image:
            metadata = json.loads(_docker("image", "inspect", image))[0]
            if image != metadata["Id"] and image not in (
                metadata.get("RepoDigests") or []
            ):
                raise ValueError("Inspected image does not match its supplied pin")
            result["image"] = {
                "pin": image,
                "local_id": metadata["Id"],
                "os": metadata["Os"],
                "architecture": metadata["Architecture"],
                "declares_volumes": bool(metadata["Config"].get("Volumes")),
            }
    except (OSError, RuntimeError, ValueError, IndexError, KeyError, TypeError) as exc:
        result["errors"].append(str(exc).strip()[:300])
    return result
