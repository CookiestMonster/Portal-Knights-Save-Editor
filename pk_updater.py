#!/usr/bin/env python3
"""Self-update helper for pk_save_editor.py

Checks GitHub for a newer version of the script and offers to replace it.
Call check_for_update() at startup (e.g. from App.__init__ or main).
"""
import os
import sys
import json
import urllib.request
from pathlib import Path

REPO = "CookiestMonster/Portal-Knights-Save-Editor"
SCRIPT_NAME = "pk_save_editor.py"
RAW_URL = f"https://raw.githubusercontent.com/{REPO}/main/{SCRIPT_NAME}"
API_URL = f"https://api.github.com/repos/{REPO}/commits/main"

def _here():
    return Path(__file__).resolve().parent

def get_local_mtime():
    p = _here() / SCRIPT_NAME
    if p.exists():
        return p.stat().st_mtime
    return 0

def check_for_update(silent=False):
    """Return (has_update, message). If has_update, message contains the new content info."""
    try:
        req = urllib.request.Request(API_URL, headers={"User-Agent": "pk_save_editor-updater"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode())
        remote_sha = data.get("sha", "")[:7]
        remote_date = data.get("commit", {}).get("committer", {}).get("date", "")
    except Exception as e:
        if not silent:
            print("Update check failed:", e)
        return False, str(e)

    local = _here() / SCRIPT_NAME
    if not local.exists():
        return True, f"No local {SCRIPT_NAME} found. Remote: {remote_sha} ({remote_date})"

    # Simple heuristic: if remote commit date is newer than local file mtime
    try:
        from datetime import datetime
        remote_dt = datetime.fromisoformat(remote_date.replace("Z", "+00:00"))
        local_mtime = datetime.fromtimestamp(local.stat().st_mtime)
        if remote_dt.timestamp() > local.stat().st_mtime + 60:  # 1 min skew tolerance
            return True, f"Newer version available ({remote_sha}, {remote_date})"
    except Exception:
        pass

    return False, f"Up to date (remote {remote_sha})"


def download_and_replace():
    """Download the latest pk_save_editor.py and replace the local one.
    Returns (success, message).
    """
    local = _here() / SCRIPT_NAME
    backup = local.with_suffix(".py.bak")
    try:
        req = urllib.request.Request(RAW_URL, headers={"User-Agent": "pk_save_editor-updater"})
        with urllib.request.urlopen(req, timeout=15) as r:
            new_content = r.read()
        if len(new_content) < 1000:
            return False, "Downloaded file looks too small"
        # backup
        if local.exists():
            local.rename(backup)
        local.write_bytes(new_content)
        return True, f"Updated. Backup saved as {backup.name}"
    except Exception as e:
        # restore backup if we moved it
        if backup.exists() and not local.exists():
            backup.rename(local)
        return False, str(e)


def prompt_update_if_available(root=None):
    """If a Tk root is given, show a dialog. Otherwise print."""
    has, msg = check_for_update()
    if not has:
        return
    if root is None:
        print("Update available:", msg)
        ans = input("Download and replace? [y/N] ").strip().lower()
        if ans == "y":
            ok, info = download_and_replace()
            print(info)
        return
    # Tk dialog
    try:
        from tkinter import messagebox
        if messagebox.askyesno("Update available", msg + "\n\nDownload and replace now?"):
            ok, info = download_and_replace()
            messagebox.showinfo("Update", info)
            if ok:
                messagebox.showinfo("Restart", "Please restart the editor to use the new version.")
    except Exception:
        print(msg)


if __name__ == "__main__":
    has, msg = check_for_update()
    print(msg)
    if has:
        ok, info = download_and_replace()
        print(info)
