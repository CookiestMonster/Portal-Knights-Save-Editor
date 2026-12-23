#!/usr/bin/env python3
"""
apply_icon_patch.py - wire icons into pk_save_editor.py (run once, by the maintainer).

    python apply_icon_patch.py                       # patches ./pk_save_editor.py
    python apply_icon_patch.py path/to/pk_save_editor.py

Two small edits, with a backup (pk_save_editor.py.bak-icons):

  1. Item picker. The existing _item_picker is renamed _item_picker_plain (left
     untouched). A new _item_picker shows a thumbnail next to each item when
     pk_icons.py, an icons/ folder with icons in it, and Pillow are all present;
     otherwise it calls the old plain picker, so nothing changes without them.

  2. Startup. main() gains a few lines that put the Icons/ folder (next to
     pk_save_editor.py) on the import path and call setup_icons.start(app), which
     offers to download the icons in the background when they are missing. Wrapped
     in try/except: if the Icons/ folder or setup_icons.py is missing, the editor
     starts normally. All icon files (scripts, csv files, downloaded images) live
     inside that one Icons/ folder; nothing icon-related goes in the repo root.

Safe to run again. If you applied an earlier version of this patch, running it
again upgrades it. To undo: copy the .bak-icons file back over pk_save_editor.py.
Users of the editor do NOT need this file; you only run it on your own copy.
"""
import os
import shutil
import sys

PICKER_ANCHOR = "    def _item_picker(self, title, categories, on_pick, bind_crc=None):\n"
MAIN_OLD = "def main():\n    app = App()\n    app.mainloop()\n"
MAIN_V2 = '''def main():
    app = App()
    try:                                  # first-run icon download (optional module)
        import setup_icons
        setup_icons.start(app)
    except Exception:
        pass
    app.mainloop()
'''

MAIN_NEW = '''def main():
    app = App()
    try:            # icon support lives in the Icons/ folder next to this file (optional)
        here = os.path.dirname(os.path.abspath(__file__))
        icons = next((os.path.join(here, d) for d in os.listdir(here)
                      if d.lower() == "icons" and os.path.isdir(os.path.join(here, d))), None)
        if icons:
            sys.path.insert(0, icons)
            import setup_icons
            setup_icons.start(app)
    except Exception:
        pass
    app.mainloop()
'''

ICON_STORE_V1 = '''    def _icon_store(self):
        """Shared IconStore from pk_icons.py, or None when icons are unavailable."""
        cls = type(self)
        if not hasattr(cls, "_pk_icon_store_cache"):
            store = None
            try:
                from pk_icons import IconStore
                store = IconStore()
                if not store.enabled:
                    store = None
            except Exception:
                store = None
            cls._pk_icon_store_cache = store
        return cls._pk_icon_store_cache
'''

ICON_STORE_V2 = '''    def _icon_store(self):
        """Shared IconStore from pk_icons.py, or None while there are no icons.
        Only a working store is cached, and it is refreshed on every call, so
        icons that finish downloading later show up the next time a picker opens."""
        cls = type(self)
        store = getattr(cls, "_pk_icon_store_cache", None)
        if store is None:
            try:
                from pk_icons import IconStore
                s = IconStore()
                if s.enabled and s.count("Items") > 0:
                    cls._pk_icon_store_cache = store = s
            except Exception:
                store = None
        if store is not None:
            try:
                store.refresh_missing()
                if store.count("Items") == 0:      # icons were removed while running
                    return None
            except Exception:
                pass
        return store
'''

NEW_CODE = '''    # ------------------------------------------------------------------
    # Icon support (added by apply_icon_patch.py). Needs pk_icons.py + icons/
    # + Pillow; if any is missing the plain text picker below is used.
    # ------------------------------------------------------------------
''' + ICON_STORE_V2 + '''
    def _item_picker(self, title, categories, on_pick, bind_crc=None):
        """Searchable item list; shows icons when they are available."""
        store = self._icon_store()
        if store is None:
            return self._item_picker_plain(title, categories, on_pick, bind_crc)
        return self._item_picker_icons(store, title, categories, on_pick, bind_crc)

    def _item_picker_icons(self, store, title, categories, on_pick, bind_crc=None):
        """Same behaviour as _item_picker_plain, with a thumbnail per row."""
        size = 32
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.geometry("660x520")
        ttk.Label(
            dlg,
            text="Select an item (hash is fixed in the item table). "
                 "Double-click or Use selected.",
        ).pack(anchor="w", padx=8, pady=6)
        qvar = tk.StringVar()
        entry = ttk.Entry(dlg, textvariable=qvar)
        entry.pack(fill="x", padx=8, pady=4)
        ttk.Style(dlg).configure("PKIcon.Treeview", rowheight=size + 6)
        frame = ttk.Frame(dlg)
        frame.pack(fill="both", expand=True, padx=8, pady=4)
        tree = ttk.Treeview(frame, columns=("cat", "hash"), show="tree headings",
                            style="PKIcon.Treeview", selectmode="browse")
        tree.heading("#0", text="Item")
        tree.heading("cat", text="Category")
        tree.heading("hash", text="Hash")
        tree.column("#0", width=320, anchor="w")
        tree.column("cat", width=130, anchor="w")
        tree.column("hash", width=100, anchor="w")
        ysb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        rows = []

        def refresh(*_a):
            tree.delete(*tree.get_children())
            del rows[:]
            q = (qvar.get() or "").strip().lower()
            n = 0
            cat_filter = None
            if categories and categories != ("*",):
                try:
                    cat_filter = set(categories)
                except TypeError:
                    cat_filter = None
            for rec in item_table():
                if not isinstance(rec, dict):
                    continue
                h = _as_u32(rec.get("hash"))
                if h is None:
                    continue
                name = str(rec.get("name") or "")
                cat = str(rec.get("category") or "")
                if cat_filter is not None and cat not in cat_filter:
                    continue
                blob = ("%s %s %s %08x" % (name, cat, h, h)).lower()
                if q and q not in blob:
                    continue
                rows.append(rec)
                tree.insert("", "end", iid=str(len(rows) - 1), text=" " + name[:48],
                            image=store.item_or_blank(rec, size),
                            values=(cat[:18], "0x%08X" % h))
                n += 1
                if n >= 500:
                    break

        def pick(_evt=None):
            sel = tree.selection()
            if not sel:
                return
            rec = rows[int(sel[0])]
            h = _as_u32(rec.get("hash"))
            if h is None:
                messagebox.showerror(
                    "No hash",
                    "This table row has no hash.",
                    parent=dlg)
                return
            dlg.destroy()
            try:
                on_pick(rec)
            except Exception as ex:
                messagebox.showerror("Place failed", str(ex), parent=self)

        qvar.trace_add("write", refresh)
        tree.bind("<Double-1>", pick)
        tree.bind("<Return>", pick)
        ttk.Button(dlg, text="Use selected", command=pick).pack(pady=8)
        dlg._pk_pick = pick            # (handy for tests)
        dlg._pk_tree = tree
        refresh()
        entry.focus_set()

'''

RENAMED = "    def _item_picker_plain(self, title, categories, on_pick, bind_crc=None):\n"


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "pk_save_editor.py"
    if not os.path.exists(path):
        sys.exit("can't find %s - run this next to pk_save_editor.py or pass its path" % path)
    src = open(path, encoding="utf-8").read()
    out, notes = src, []

    # ---- edit 1: item picker ----
    if "_item_picker_icons" in out:
        if ICON_STORE_V1 in out:
            out = out.replace(ICON_STORE_V1, ICON_STORE_V2)
            notes.append("upgraded the earlier icon patch (_icon_store)")
        elif ICON_STORE_V2 in out:
            notes.append("item picker: already patched")
        else:
            notes.append("item picker: already patched (custom _icon_store left alone)")
    else:
        if out.count(PICKER_ANCHOR) != 1:
            sys.exit("couldn't find the _item_picker definition exactly once (found %d). Your "
                     "pk_save_editor.py differs from the version I patched; send me that method "
                     "and I'll adapt this." % out.count(PICKER_ANCHOR))
        out = out.replace(PICKER_ANCHOR, NEW_CODE + RENAMED)
        notes.append("added the icon item picker")

    # ---- edit 2: startup hook ----
    if MAIN_NEW in out:
        notes.append("startup hook: already present")
    elif MAIN_V2 in out:
        out = out.replace(MAIN_V2, MAIN_NEW)
        notes.append("upgraded the startup hook to use the Icons/ folder")
    elif out.count(MAIN_OLD) == 1:
        out = out.replace(MAIN_OLD, MAIN_NEW)
        notes.append("added the first-run icon download hook to main()")
    else:
        notes.append("WARNING: main() looks different from what I expected, so the startup "
                     "hook was NOT added. Replace it with the version in MAIN_NEW of this file.")

    if out == src:
        print("nothing to change.\n  " + "\n  ".join(notes))
        return
    shutil.copyfile(path, path + ".bak-icons")
    compile(out, path, "exec")                       # refuse to write something that doesn't parse
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(out)
    print("patched %s (backup: %s.bak-icons)" % (path, path))
    for n in notes:
        print("  - " + n)


if __name__ == "__main__":
    main()
