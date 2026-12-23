#!/usr/bin/env python3
"""
pk_icons.py - optional icon support for pk_save_editor.py.

Keep this file in the Icons/ folder next to pk_save_editor.py, together with the
downloaded pictures:

    Icons/
      pk_icons.py  setup_icons.py  icon_urls.csv  icon_manifest_extra.csv
      Items/             9.png  848.png  1841.png ...      named by item_id
      Elemental/         fire.png water.png nature.png electro.png dark.png light.png
      Talents/
        Ranger/          bow_specialization.png sentry_stance.png ...
        Warrior/  Mage/  Druid/  Rogue/

Everything here is OPTIONAL. If Pillow is not installed, or the folder is
missing, or a single icon is missing, every call returns None / a blank
placeholder and the editor behaves exactly as it did before.

File names are matched loosely: case, spaces, dashes and punctuation are
ignored, so "Bow Specialization", "bow-specialization" and "bow_specialization"
all find bow_specialization.png.

Override the location with the environment variable PK_ICON_DIR.
(The editor puts the Icons/ folder on its import path at startup; see apply_icon_patch.py.)

Usage inside the editor (after the Tk root exists):
    store = IconStore()
    img = store.item(rec, 32)                 # rec = a row of item_table_merged.json
    img = store.element("Poison", 24)         # alias of nature
    img = store.talent("Ranger", "Fading", 32)
    img = store.blank(32)                     # transparent spacer, keeps rows aligned
Keep the returned objects alive (the store does this for you).
"""
import os
import re

try:                                   # Pillow is optional
    from PIL import Image, ImageTk
except Exception:                      # pragma: no cover
    Image = ImageTk = None

DEFAULT_SIZE = 32

# Names people use for the same element. Left = what you may call it, right = file name.
ELEMENT_ALIASES = {
    "poison": "nature", "earth": "nature", "nature_earth": "nature", "nature": "nature",
    "electro": "electro", "electric": "electro", "lightning": "electro",
    "fire": "fire", "flame": "fire",
    "water": "water", "frost": "water", "water_frost": "water", "ice": "water",
    "dark": "dark", "shadow": "dark",
    "light": "light", "holy": "light",
}

_IMG_EXT = (".png", ".webp", ".gif", ".jpg", ".jpeg")


def _norm(text):
    """'Bow Specialization' / 'bow-specialization' / 'Bow_Specialization' -> 'bow_specialization'."""
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def default_root():
    env = os.environ.get("PK_ICON_DIR")
    if env:
        return env
    return os.path.dirname(os.path.abspath(__file__))        # the Icons/ folder itself


class IconStore:
    def __init__(self, root=None):
        self.root = root or default_root()
        self._index = {}      # folder -> {normalised stem: full path}
        self._cache = {}      # (folder, key, size) -> PhotoImage  (also keeps them alive)
        self._blank = {}      # size -> PhotoImage

    # ----------------------------------------------------------------- status
    @property
    def enabled(self):
        """True when icons can actually be shown (Pillow present and folder exists)."""
        return ImageTk is not None and os.path.isdir(self.root)

    # ------------------------------------------------------------------ files
    def _folder_index(self, folder):
        idx = self._index.get(folder)
        if idx is None:
            idx = {}
            path = os.path.join(self.root, *folder.split("/"))
            if os.path.isdir(path):
                for name in os.listdir(path):
                    stem, ext = os.path.splitext(name)
                    if ext.lower() in _IMG_EXT and not name.startswith("_"):
                        idx.setdefault(_norm(stem), os.path.join(path, name))
            self._index[folder] = idx
        return idx

    def find(self, folder, key):
        """Path of the icon, or None."""
        return self._folder_index(folder).get(_norm(key))

    def rescan(self):
        """Forget everything (call after replacing icons while the editor is running)."""
        self._index.clear()
        self._cache.clear()

    def refresh_missing(self):
        """Cheap refresh: re-read the folders and retry icons that were missing before,
        but keep the images already loaded. Used when icons are still downloading."""
        self._index.clear()
        self._cache = {k: v for k, v in self._cache.items() if v is not None}

    def count(self, folder):
        return len(self._folder_index(folder))

    # ----------------------------------------------------------------- images
    def get(self, folder, key, size=DEFAULT_SIZE):
        """PhotoImage scaled to fit size x size (aspect kept, centred), or None."""
        if not self.enabled:
            return None
        ck = (folder, _norm(key), size)
        if ck in self._cache:
            return self._cache[ck]
        path = self.find(folder, key)
        img = None
        if path:
            try:
                im = Image.open(path).convert("RGBA")
                im.thumbnail((size, size), Image.LANCZOS)
                canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
                canvas.paste(im, ((size - im.width) // 2, (size - im.height) // 2))
                img = ImageTk.PhotoImage(canvas)
            except Exception:
                img = None                       # unreadable file -> behave as "no icon"
        self._cache[ck] = img                     # cache misses too, so we never retry per row
        return img

    def blank(self, size=DEFAULT_SIZE):
        """Transparent placeholder so rows without an icon keep their text aligned."""
        if not self.enabled:
            return None
        b = self._blank.get(size)
        if b is None:
            b = ImageTk.PhotoImage(Image.new("RGBA", (size, size), (0, 0, 0, 0)))
            self._blank[size] = b
        return b

    # ------------------------------------------------------------ conveniences
    def item(self, rec, size=DEFAULT_SIZE):
        """Icon for a row of item_table_merged.json (file is named by item_id)."""
        try:
            iid = rec.get("item_id")
        except AttributeError:
            return None
        if iid is None:
            return None
        return self.get("Items", str(iid), size)

    def element(self, name, size=DEFAULT_SIZE):
        key = ELEMENT_ALIASES.get(_norm(name), _norm(name))
        return self.get("Elemental", key, size)

    def talent(self, cls, name, size=DEFAULT_SIZE):
        return self.get("Talents/" + str(cls).strip().title(), name, size)

    def item_or_blank(self, rec, size=DEFAULT_SIZE):
        return self.item(rec, size) or self.blank(size)
