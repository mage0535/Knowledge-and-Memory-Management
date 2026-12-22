"""Cloud Sync Engine — rclone unified cloud sync with allowlist guardrails and cached availability."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Any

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
        extra = list(flags or ())
        flag_str = " ".join(extra)
        if "--transfers" not in flag_str:
            transfers = max(1, min(int(os.environ.get("KMM_RCLONE_TRANSFERS", "6") or 6), 16))
            extra.extend(["--transfers", str(transfers)])
        if "--checkers" not in flag_str:
            checkers = max(1, min(int(os.environ.get("KMM_RCLONE_CHECKERS", "8") or 8), 16))
            extra.extend(["--checkers", str(checkers)])
        return self._run(["rclone", "copy", str(local_path), self._remote_target(remote, remote_path, enforce_allowlist=True), "--update", "--create-empty-src-dirs", *extra])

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


def join_remote_path(remote_prefix: str, *parts: str) -> str:
    """Validate remote_prefix and safely append relative POSIX segments."""
    validated = validate_remote_target(remote_prefix)
    base = validated if validated.endswith(":") else validated.rstrip("/")
    clean_parts = [p.strip("/") for p in parts if p and p.strip("/") not in {"", "."}]
    if not clean_parts:
        return base
    suffix = "/".join(clean_parts)
    return f"{base}{suffix}" if base.endswith(":") else f"{base}/{suffix}"


def verify_remote_file(remote_dir: str, filename: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """Read back a single file's metadata from cloud storage via rclone lsjson."""
    validated_dir = validate_remote_target(remote_dir)
    clean_name = (filename or "").strip()
    full_remote = join_remote_path(validated_dir, clean_name) if clean_name else validated_dir
    if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in {".", ".."} or ".." in Path(clean_name).parts:
        return {"verified": False, "remote": full_remote, "error": f"invalid filename: {filename!r}"}
    try:
        proc = subprocess.run(["rclone", "lsjson", validated_dir], capture_output=True, text=True, env=os.environ.copy(), timeout=timeout)
        if proc.returncode != 0:
            return {"verified": False, "remote": full_remote, "error": (proc.stderr or proc.stdout or f"rclone exited {proc.returncode}").strip()[:240]}
        items = json.loads(proc.stdout or "[]")
        if not isinstance(items, list):
            return {"verified": False, "remote": full_remote, "error": "unexpected lsjson output"}
        for item in items:
            if isinstance(item, dict) and item.get("Name") == clean_name and not item.get("IsDir"):
                return {
                    "verified": True,
                    "name": clean_name,
                    "size": item.get("Size"),
                    "mod_time": item.get("ModTime"),
                    "id": item.get("ID"),
                    "remote": full_remote,
                }
        return {"verified": False, "remote": full_remote, "error": "not found in remote directory"}
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError, ValueError) as exc:
        return {"verified": False, "remote": full_remote, "error": str(exc)[:240]}


__all__ = ["CloudSyncEngine", "DRIVERS", "bidirectional_sync", "join_remote_path", "list_cloud_drives", "on_pre_sync", "sync_from_cloud", "sync_to_cloud", "verify_remote_file"]
