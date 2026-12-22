"""Cloud Sync Engine — rclone unified cloud sync with allowlist guardrails and cached availability."""

from __future__ import annotations

import os
import subprocess
import threading

from knowledge_collector.taxonomy import validate_remote_target
from runtime_support import resolve_notes_root

DRIVERS = {
    "onedrive": {"type": "onedrive", "auth": "oauth"}, "googledrive": {"type": "drive", "auth": "oauth"},
    "aliyundrive": {"type": "aliyundrive", "auth": "token"}, "baidu": {"type": "baidunetdisk", "auth": "oauth"},
    "dropbox": {"type": "dropbox", "auth": "oauth"}, "mega": {"type": "mega", "auth": "password"},
    "jianguo": {"type": "webdav", "auth": "password"}, "nextcloud": {"type": "webdav", "auth": "password"},
    "icloud": {"type": "iclouddrive", "auth": "oauth+2fa"}, "tianyi": {"type": "cloud189", "auth": "password"},
    "p115": {"type": "115", "auth": "cookie"}, "quark": {"type": "webdav", "auth": "token"},
}
_RCLONE_LOCK, _RCLONE_CHECKED = threading.Lock(), False


class CloudSyncEngine:
    def __init__(self):
        self._check_rclone()

    def _check_rclone(self):
        global _RCLONE_CHECKED
        with _RCLONE_LOCK:
            if _RCLONE_CHECKED:
                return
            if subprocess.run(["rclone", "version"], capture_output=True, text=True).returncode != 0:
                raise RuntimeError("rclone 未安装")
            _RCLONE_CHECKED = True

    def list_remotes(self):
        return [r.strip().rstrip(":") for r in subprocess.run(["rclone", "listremotes"], capture_output=True, text=True).stdout.splitlines() if r.strip()]

    def has_remote(self, remote: str) -> bool:
        return remote.rstrip(":") in self.list_remotes()

    @staticmethod
    def _remote_target(remote: str, remote_path: str = "", *, enforce_allowlist: bool = True) -> str:
        raw = f"{remote.rstrip(':')}:{remote_path}" if remote_path else f"{remote.rstrip(':')}:"
        return validate_remote_target(raw) if enforce_allowlist else validate_remote_target(raw, allowed_prefixes=())

    def _run(self, cmd: list[str]):
        return subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())

    def sync_to(self, local_path, remote, remote_path, flags=None):
        return self._run(["rclone", "copy", str(local_path), self._remote_target(remote, remote_path, enforce_allowlist=True), "--update", "--create-empty-src-dirs", *(flags or ())])

    def sync_from(self, remote, remote_path, local_path):
        return self._run(["rclone", "copy", self._remote_target(remote, remote_path, enforce_allowlist=False), str(local_path), "--update"])

    def bisync(self, local_path: str, remote: str, remote_path: str = "", *, resync: bool = False, flags=None):
        cmd = ["rclone", "bisync", str(local_path), self._remote_target(remote, remote_path, enforce_allowlist=True)]
        return self._run([*cmd, *(["--resync"] if resync else ()), *(flags or ())])

    def bidirectional_sync(self, local_path, remote_path, resync=False):
        name, path = _split_remote(remote_path)
        return self.bisync(local_path, name, path, resync=resync)

    def available_drivers(self):
        return self.list_remotes()


def _split_remote(remote: str) -> tuple[str, str]:
    name, sep, path = (remote or "").partition(":")
    if not sep or not name:
        raise ValueError("remote must be formatted like 'remote:path'")
    return name, path


def list_cloud_drives():
    return CloudSyncEngine().list_remotes()


def sync_to_cloud(local: str, remote: str):
    return CloudSyncEngine().sync_to(local, *_split_remote(remote))


def sync_from_cloud(remote: str, local: str):
    n, p = _split_remote(remote)
    return CloudSyncEngine().sync_from(n, p, local)


def bidirectional_sync(remote: str, local: str | None = None, *, resync: bool = False, flags=None):
    n, p = _split_remote(remote)
    return CloudSyncEngine().bisync(local or str(resolve_notes_root()), n, p, resync=resync, flags=flags)


def on_pre_sync(payload: dict | None = None) -> dict:
    return {"status": "ready", "module": "cloud_sync", **dict(payload or {})}


__all__ = ["CloudSyncEngine", "DRIVERS", "bidirectional_sync", "list_cloud_drives", "on_pre_sync", "sync_from_cloud", "sync_to_cloud"]
