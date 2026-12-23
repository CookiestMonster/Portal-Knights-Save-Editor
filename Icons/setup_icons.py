#!/usr/bin/env python3
"""
setup_icons.py - downloads the item icons the first time the editor runs.

All of the logic:
  0. This file lives in the Icons/ folder next to pk_save_editor.py, together with
     pk_icons.py, the two csv files and the downloaded Items/ Elemental/ Talents/.
  1. icon_urls.csv says where every item icon comes from (item id -> picture url).
     icon_manifest_extra.csv does the same for other folders (columns: folder,key,url).
  2. An icon is "missing" if <this folder>/<folder>/<key>.png does not exist, e.g.
     Icons/Items/9.png. That is the only state there is: no marker files, nothing
     to reset. Everything icon-related stays inside this one folder.
  3. When the editor starts, if many icons are missing it asks the user whether to
     download them. If only a few are missing (e.g. dead links from last time) it
     quietly tries them again.
  4. Downloads run in a background thread (3 at a time, with a short pause between
     requests, to be kind to the wiki). Anything that fails is simply left missing,
     so the next launch tries it again.
  5. No Pillow, no icon_urls.csv, no internet? Nothing happens and the editor works
     without icons.

You can also run it by hand (no questions asked):   python setup_icons.py
"""
import csv
import io
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from PIL import Image
except Exception:
    Image = None

HERE = os.path.dirname(os.path.abspath(__file__))
ICON_DIR = os.environ.get("PK_ICON_DIR") or HERE      # images go into Items/, Elemental/, Talents/ right here
FOLDERS = ["Items", "Elemental"] + ["Talents/" + c for c in
                                    ("Ranger", "Warrior", "Mage", "Druid", "Rogue")]
WIKI_IMAGES = "https://portalknights.wiki.gg/images/"
ASK_ABOVE = 50        # more than this many missing -> ask first; fewer -> just retry quietly
WORKERS = 3
DELAY = 0.3           # seconds between request starts (shared by all workers)
GIVE_UP_AFTER = 5     # this many network errors in a row -> assume we are offline
UA = "PK-Save-Editor-icons/1.0 (personal use; github.com/CookiestMonster)"


# ------------------------------------------------------------- what we want
def icon_path(folder, key):
    return os.path.join(ICON_DIR, *folder.split("/"), str(key) + ".png")


def real_url(url):
    """The old Fandom image host refuses scripts (HTTP 403), but the same file name
    exists on portalknights.wiki.gg, so fetch it from there instead."""
    url = (url or "").strip()
    if "wikia" in url or "fandom" in url:
        m = re.search(r"/images/(?:[0-9a-f]/[0-9a-f]{2}/)?([^/?]+?\.(?:png|jpe?g|webp|gif))",
                      url, re.I)
        return WIKI_IMAGES + urllib.parse.quote(urllib.parse.unquote(m.group(1))) if m else ""
    return url


def _rows(filename):
    path = os.path.join(HERE, filename)
    return list(csv.DictReader(open(path, encoding="utf-8-sig"))) if os.path.exists(path) else []


def wanted():
    """Every icon we know a source for, as (folder, key, url)."""
    found = [("Items", r["id"], r["url"]) for r in _rows("icon_urls.csv")]
    found += [(r["folder"].strip("/\\ ").replace("\\", "/"), r["key"], r["url"])
              for r in _rows("icon_manifest_extra.csv")]
    return [(f, str(k), real_url(u)) for f, k, u in found if real_url(u)]


def missing():
    return [w for w in wanted() if not os.path.exists(icon_path(w[0], w[1]))]


# --------------------------------------------------------------- downloading
_lock = threading.Lock()
_next_request = [0.0]


def _pace():
    """One shared clock so all workers together make at most 1 request per DELAY."""
    with _lock:
        start = max(time.time(), _next_request[0])
        _next_request[0] = start + DELAY
    time.sleep(max(0.0, start - time.time()))


def fetch(url):
    for attempt in (1, 2):                       # one retry for a busy server, no more
        _pace()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if attempt == 1 and e.code in (429, 500, 502, 503, 504):
                time.sleep(5 if e.code == 429 else 2)
                continue
            raise


def download(todo, stats, stop):
    """Download the pictures for `todo` [(folder, key, url)].
    stats = {"done": 0, "total": n} is updated as it goes; set `stop` to cancel.
    Failures are not recorded anywhere: the file just stays missing."""
    by_url = {}
    for folder, key, url in todo:                # several items may share one picture
        by_url.setdefault(url, []).append((folder, key))
    stats["total"], stats["done"], stats["offline"] = len(by_url), 0, False
    net_errors = [0]

    def one(url, targets):
        if stop.is_set():
            return
        try:
            im = Image.open(io.BytesIO(fetch(url)))
            im.load()                            # also rejects HTML error pages
            im = im.convert("RGBA")
            for folder, key in targets:
                path = icon_path(folder, key)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                im.save(path)
            net_errors[0] = 0
        except urllib.error.HTTPError:
            net_errors[0] = 0                    # the server answered, so we are online
        except OSError:                          # no connection / timeout
            net_errors[0] += 1
            if net_errors[0] >= GIVE_UP_AFTER:
                stats["offline"] = True
                stop.set()
        except Exception:
            pass                                 # not an image etc.: leave it missing
        stats["done"] += 1

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for url, targets in by_url.items():
            pool.submit(one, url, targets)


def make_folders():
    for f in FOLDERS:
        os.makedirs(os.path.join(ICON_DIR, *f.split("/")), exist_ok=True)


# ----------------------------------------------------------------- the editor
def start(app):
    """Called by the editor once its window is open. Never raises, never blocks."""
    try:
        app.after(800, lambda: _check(app))
    except Exception:
        pass


def _check(app):
    try:
        if Image is None:
            return
        todo = missing()
        if not todo:
            return
        few = len(todo) <= ASK_ABOVE
        if not few:
            from tkinter import messagebox
            if not messagebox.askyesno(
                    "Item icons",
                    "The item list can show a picture next to each item.\n\n"
                    "Download about %s icons from the Portal Knights wiki now?\n"
                    "It takes roughly 20-30 minutes in the background (one time) and you "
                    "can keep using the editor. If you close the editor it simply continues "
                    "next time.\n\nWithout icons everything still works, as plain text."
                    % format(len({u for _, _, u in todo}), ","), parent=app):
                return
        _run(app, todo, show_progress=not few)
    except Exception:
        pass


def _run(app, todo, show_progress):
    import tkinter as tk
    from tkinter import messagebox, ttk
    make_folders()
    stats, stop = {"done": 0, "total": 1, "offline": False}, threading.Event()
    worker = threading.Thread(target=download, args=(todo, stats, stop), daemon=True)
    worker.start()

    win = None
    if show_progress:
        win = tk.Toplevel(app)
        win.title("Downloading icons")
        win.resizable(False, False)
        label = ttk.Label(win, text="Starting...", width=44)
        label.pack(padx=14, pady=(12, 4))
        bar = ttk.Progressbar(win, length=340)
        bar.pack(padx=14, pady=4)
        ttk.Button(win, text="Stop (continues next launch)", command=stop.set).pack(pady=(4, 12))
        win.protocol("WM_DELETE_WINDOW", stop.set)

    def poll():
        if worker.is_alive():
            if win is not None:
                bar.configure(maximum=max(1, stats["total"]), value=stats["done"])
                label.config(text="%d of %d icons" % (stats["done"], stats["total"]))
            app.after(300, poll)
            return
        if win is not None:
            win.destroy()
            if stats["offline"]:
                messagebox.showinfo("Item icons", "Couldn't reach the wiki (offline?). "
                                    "It will try again next launch.", parent=app)
            elif not stop.is_set():
                left = len(missing())
                messagebox.showinfo("Item icons", "Icons downloaded." + (
                    "\n%d couldn't be fetched; they'll be tried again next launch." % left
                    if left else ""), parent=app)
    app.after(300, poll)


# ------------------------------------------------------------------ by hand
if __name__ == "__main__":
    if Image is None:
        raise SystemExit("Pillow is required: pip install pillow")
    todo = missing()
    print("%d icons missing" % len(todo))
    if todo:
        make_folders()
        stats, stop = {}, threading.Event()
        t = threading.Thread(target=download, args=(todo, stats, stop), daemon=True)
        t.start()
        try:
            while t.is_alive():
                time.sleep(5)
                print("  %s / %s" % (stats.get("done", 0), stats.get("total", "?")), flush=True)
        except KeyboardInterrupt:
            stop.set()
            t.join()
        print("Done. Still missing: %d (run again to retry)" % len(missing()))
