#!/usr/bin/env python3
r"""
pk_save_editor.py - Portal Knights Save Editor (GUI)

One self-contained program that:
  - finds every save file in Steam Cloud / local / Guest folders
    (characters, universes, and worlds — not just character slots)
  - backs them up before touching anything
  - Characters tab:
      list every character, rename safely, multi-tab Character Editor
      (Armor / Vanity / Pets / Stats / Backpack / Hotbar / Recipes / Quests)
  - Universes tab:
      list universe slots, show names from UniverseHeaderData (USHD),
      island counts from ILHD entries
  - Worlds tab:
      decode location codes (Squire's Knoll, Vacant islands, DLC rifts…),
      show which universe each world belongs to, browse chest inventories
      stored in BKCK chunks (Server Inventory Component)
  - searchable item picker backed by item_table.json

File naming (16 hex digits):
  0000000000000000  — options / system (NOT characters)
  0100000000000000  — character file (all 9 slots; always this name)
  0200000000000000  — game backup of the character file
  03……………N          — universe; N = slot (cannot be remapped by rename)
  04……U0…LOC        — world; U = universe id, LOC = location code
  0600000000000000  — misc system blob

Needs: pip install zstandard
       optional: pip install python-snappy  (much faster load/save)
       tkinter: included with Python on Windows; on Linux it's usually a
       separate package (Fedora/Nobara: sudo dnf install python3-tkinter,
       Debian/Ubuntu: sudo apt install python3-tk, Arch: sudo pacman -S tk)

Linux (Steam + Proton): saves are found automatically in
  ~/.local/share/Steam/userdata/<steamid>/374040/remote
(also Flatpak/Snap Steam, extra Steam library drives, and the Proton
prefix for local saves). Close the game before editing.

Run it with:   python pk_save_editor.py      (Linux: python3 pk_save_editor.py)

Keep item_table.json and (optionally) pk_dict.bin next to this
script, or let the tool auto-find / extract the dictionary from the game.
"""

import glob
import json
import os
import queue
import re
import shutil
import stat
import struct
import sys
import threading
import time
from datetime import datetime

def _ensure_item_table_module():
    """Download pk_item_table.py if only this script was downloaded."""
    if getattr(sys, "frozen", False):
        return  # a built .exe already contains the module
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "pk_item_table.py")
    try:
        with open(path, encoding="utf-8") as fh:
            if "def recipe_names_by_id(" in fh.read():
                return
    except OSError:
        pass  # not there yet
    url = ("https://raw.githubusercontent.com/CookiestMonster/"
           "Portal-Knights-Save-Editor/refs/heads/main/pk_item_table.py")
    try:
        import urllib.request
        with urllib.request.urlopen(url, timeout=60) as resp:
            data = resp.read()
        compile(data, "pk_item_table.py", "exec")  # reject a broken download
        with open(path + ".download", "wb") as fh:
            fh.write(data)
        os.replace(path + ".download", path)
    except Exception as ex:
        sys.exit("Could not download pk_item_table.py (%s).\n"
                 "Put it next to pk_save_editor.py:\n%s" % (ex, url))


_ensure_item_table_module()

import pk_item_table
from pk_item_table import (
    item_table, item_table_path, item_name_for_crc,
    item_record_for_crc, item_records_for_crc,
    item_by_hash, item_by_hash_all, chest_context_categories,
    recipe_item_table_names, invalidate_item_cache, search_name,
    recipe_names_by_id,
    _as_u32, _s, _table_index_of, _prefer_item_record,
)

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:
    sys.stderr.write(
        "\nThis program needs tkinter (Python's built-in GUI toolkit), "
        "which isn't installed.\n\n"
        "  Fedora / Nobara :  sudo dnf install python3-tkinter\n"
        "  Debian / Ubuntu :  sudo apt install python3-tk\n"
        "  Arch / SteamOS  :  sudo pacman -S tk\n"
        "  Windows         :  re-run the Python installer and tick "
        "'tcl/tk and IDLE'\n\n")
    sys.exit(1)


def load_mackinac_fonts():
    """Load P22 Mackinac fonts if the TTF files sit next to the script."""
    import tkinter.font as tkfont
    here = os.path.dirname(os.path.abspath(__file__))
    bold_path = os.path.join(here, "P22 Mackinac Extra Bold.ttf")
    med_path = os.path.join(here, "P22 Mackinac Medium.ttf")
    title = body = None
    try:
        if os.path.isfile(bold_path):
            title = tkfont.Font(family="P22 Mackinac Extra Bold", size=11,
                                file=bold_path)
        if os.path.isfile(med_path):
            body = tkfont.Font(family="P22 Mackinac Medium", size=9,
                               file=med_path)
    except Exception:
        pass
    return title, body

MACKINAC_TITLE, MACKINAC_BODY = load_mackinac_fonts()

def load_mackinac_fonts():
    """Load P22 Mackinac fonts if the TTF files sit next to the script."""
    import tkinter.font as tkfont
    here = os.path.dirname(os.path.abspath(__file__))
    bold_path = os.path.join(here, "P22 Mackinac Extra Bold.ttf")
    med_path = os.path.join(here, "P22 Mackinac Medium.ttf")
    title = body = None
    try:
        if os.path.isfile(bold_path):
            title = tkfont.Font(family="P22 Mackinac Extra Bold", size=11,
                                file=bold_path)
        if os.path.isfile(med_path):
            body = tkfont.Font(family="P22 Mackinac Medium", size=9,
                               file=med_path)
    except Exception:
        pass
    return title, body

MACKINAC_TITLE, MACKINAC_BODY = load_mackinac_fonts()



def pip_install_hint(package):
    """Install instructions that make sense on the OS we're running on."""
    if sys.platform.startswith("linux"):
        return ("pip install --user %s\n"
                "(Fedora / Nobara: sudo dnf install python3-%s)"
                % (package, package))
    return "pip install %s" % package

# ----------------------------------------------------------------------
# Snappy (raw format) codec.
# Prefer python-snappy (C) when installed; pure-Python fallback otherwise.
# Both use the same raw Snappy block format (not framed).

_snappy_c = None
try:
    import snappy as _snappy_mod
    # Real python-snappy exposes compress/decompress. The unrelated
    # "SnapPy" topology package also occupies the name "snappy".
    if hasattr(_snappy_mod, "compress") and hasattr(_snappy_mod, "decompress"):
        _probe = _snappy_mod.compress(b"pk")
        if _snappy_mod.decompress(_probe) == b"pk":
            _snappy_c = _snappy_mod
except Exception:
    _snappy_c = None
if _snappy_c is None:
    try:
        import cramjam
        class _CramjamSnappyRaw(object):
            @staticmethod
            def compress(data):
                return bytes(cramjam.snappy.compress_raw(data))
            @staticmethod
            def decompress(data):
                return bytes(cramjam.snappy.decompress_raw(data))
        _probe = _CramjamSnappyRaw.compress(b"pk")
        if _CramjamSnappyRaw.decompress(_probe) == b"pk":
            _snappy_c = _CramjamSnappyRaw
    except Exception:
        _snappy_c = None


def snappy_decompress(buf):
    """Decompress a raw Snappy block (no framing)."""
    if _snappy_c is not None:
        try:
            return _snappy_c.decompress(buf)
        except Exception:
            pass
    return _snappy_decompress_pure(buf)


def snappy_compress(data):
    """Compress to a raw Snappy block (no framing)."""
    if _snappy_c is not None:
        try:
            return _snappy_c.compress(data)
        except Exception:
            pass
    return _snappy_compress_pure(data)


def _snappy_decompress_pure(buf):
    p = 0
    shift = 0
    ulen = 0
    while True:
        if p >= len(buf):
            raise ValueError("truncated snappy length varint")
        b = buf[p]
        p += 1
        ulen |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            break
    out = bytearray()
    n = len(buf)
    # Stop once the declared length is reached, not when the buffer runs
    # out. A well-formed snappy stream is self-terminating at ulen bytes
    # of output; anything after that (e.g. the zero-padding a fixed-size
    # BSON binary field gets when a shorter recompressed blob is written
    # back into it) is not part of the stream and must NOT be fed to the
    # decoder - a stray 0x00 byte is a valid 1-byte-literal tag, so
    # padding silently produced extra garbage output and a length
    # mismatch instead of stopping cleanly.
    while p < n and len(out) < ulen:
        tag = buf[p]
        p += 1
        t = tag & 3
        if t == 0:
            ln = tag >> 2
            if ln < 60:
                ln += 1
            else:
                extra = ln - 59
                ln = int.from_bytes(buf[p:p + extra], "little") + 1
                p += extra
            out += buf[p:p + ln]
            p += ln
        else:
            if t == 1:
                ln = 4 + ((tag >> 2) & 7)
                off = ((tag >> 5) << 8) | buf[p]
                p += 1
            elif t == 2:
                ln = (tag >> 2) + 1
                off = int.from_bytes(buf[p:p + 2], "little")
                p += 2
            else:
                ln = (tag >> 2) + 1
                off = int.from_bytes(buf[p:p + 4], "little")
                p += 4
            if off == 0 or off > len(out):
                raise ValueError("bad snappy copy offset %d" % off)
            start = len(out) - off
            for i in range(ln):
                out.append(out[start + i])
    if len(out) != ulen:
        raise ValueError("snappy length mismatch: got %d, header said %d"
                          % (len(out), ulen))
    return bytes(out)


def _put_varint(out, v):
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | (0x80 if v else 0))
        if not v:
            return


def _emit_literal(out, data, s, ln):
    n = ln - 1
    if n < 60:
        out.append(n << 2)
    elif n < 256:
        out.append(60 << 2)
        out.append(n)
    elif n < 65536:
        out.append(61 << 2)
        out += n.to_bytes(2, "little")
    elif n < 1 << 24:
        out.append(62 << 2)
        out += n.to_bytes(3, "little")
    else:
        out.append(63 << 2)
        out += n.to_bytes(4, "little")
    out += data[s:s + ln]


def _emit_copy(out, off, ln):
    while ln >= 68:
        out.append(2 | (63 << 2))
        out += off.to_bytes(2, "little")
        ln -= 64
    if ln > 64:
        out.append(2 | (59 << 2))
        out += off.to_bytes(2, "little")
        ln -= 60
    if 4 <= ln <= 11 and off < 2048:
        out.append(1 | ((ln - 4) << 2) | ((off >> 8) << 5))
        out.append(off & 0xFF)
    elif ln > 0:
        out.append(2 | ((ln - 1) << 2))
        out += off.to_bytes(2, "little")


def _snappy_compress_pure(data):
    out = bytearray()
    _put_varint(out, len(data))
    for bstart in range(0, len(data), 65536):
        _compress_block(out, data, bstart, min(bstart + 65536, len(data)))
    return bytes(out)


def _compress_block(out, data, lo, hi):
    n = hi - lo
    if n == 0:
        return
    if n < 16:
        _emit_literal(out, data, lo, n)
        return
    table = {}
    ip = lo
    next_emit = lo
    limit = hi - 4
    while ip <= limit:
        key = data[ip:ip + 4]
        cand = table.get(key, -1)
        table[key] = ip
        if cand < 0 or ip - cand >= 65536 or data[cand:cand + 4] != key:
            ip += 1
            continue
        if next_emit < ip:
            _emit_literal(out, data, next_emit, ip - next_emit)
        mlen = 4
        while (ip + mlen < hi and mlen < 64
               and data[cand + mlen] == data[ip + mlen]):
            mlen += 1
        _emit_copy(out, ip - cand, mlen)
        ip += mlen
        next_emit = ip
    if next_emit < hi:
        _emit_literal(out, data, next_emit, hi - next_emit)


# ----------------------------------------------------------------------
# save file format (KSC1 container -> zstd -> SNPY/snappy -> BSON)

MAGIC = b"KSC1"
HEADER_SIZE = 24
ENTRY_SIZE = 12
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
SNPY_MAGIC = b"SNPY"
NAME_FIELD_SIZE = 128
GAME_NAME_LIMIT = 32
STEAM_APPID = "374040"
SLOT_FILES = ["0%d00000000000000" % n for n in range(1, 10)]

# Save-file type prefixes (first byte of the 16-hex-digit filename)
#   00  small system / options blob (not characters — do not treat as CHAR)
#   01  characters container (always 0100000000000000 — all 9 slots)
#   02  game backup of the character file
#   03  universe (last hex digit = universe slot 1..9; cannot be freely remapped)
#   04  world / island (digit 9 / byte 4 = universe id; trailing hex = location code)
#   06  additional system blob seen in some installs (treat as misc)
FILE_TYPE_OPTIONS = 0x00
FILE_TYPE_CHAR = 0x01
FILE_TYPE_CHAR_BAK = 0x02
FILE_TYPE_UNIVERSE = 0x03
FILE_TYPE_WORLD = 0x04
FILE_TYPE_SERVER_SESSION = 0x05  # dedicated server session; auto-generated
FILE_TYPE_MISC = 0x06

# Island / world location codes (last 3–5 hex digits of a 04xxxxxxxxxxxxxxxx file).
# Sourced from community spreadsheet:
# https://docs.google.com/spreadsheets/d/1tAr_RdffZ8KrWMcAhmt4W4tay5ArjAxdX5kTEnaxYCk
WORLD_LOCATIONS = {
    # Area 1
    0x100: "Squire's Knoll (1-01)",
    0x101: "Dusty Junction (1-02)",
    0x102: "Fort Finch (1-03)",
    0x103: "Shrieking Sands (1-04)",
    0x104: "Garnet Peaks (1-05)",
    0x105: "Autumn Springs (1-06)",
    0x106: "Port Of Caul (1-07)",
    0x107: "Orson Orchards (1-08)",
    0x108: "Callum's Claim (1-09)",
    0x109: "Plains Of Passage (1-10)",
    0x163: "Worm Pit (2-01)",
    # Area 2
    0x200: "Landlubber's Leap (2-02)",
    0x201: "Brackenburg (2-03)",
    0x202: "Hintertown (2-04)",
    0x203: "Witchwater (2-05)",
    0x204: "Joren's Outpost (2-06)",
    0x205: "Angler's Wharf (2-07)",
    0x206: "North Point (2-08)",
    0x207: "Ghostlight Mire (2-09)",
    0x208: "Mosakola Harbor (2-10)",
    0x209: "Addermoor (2-11)",
    0x20a: "Broadside Bay (2-12)",
    0x20b: "Mount Meridian (2-13)",
    0x20c: "Mayyan Delta (2-14)",
    0x20d: "Deepest Mosakola (2-15)",
    0x20e: "Morello Marshes (2-16)",
    0x263: "Dragon's Lair (Fire Queen Boss)",
    # Area 3
    0x300: "The Great Scar (3-01)",
    0x301: "Pockmark Plains (3-02)",
    0x302: "Facetta (3-03)",
    0x303: "Glimmerglen (3-04)",
    0x304: "Lunar Landing (3-05)",
    0x305: "Sea of Stalks (3-06)",
    0x306: "Farpoint (3-07)",
    0x307: "Filia's Folly (3-08)",
    0x308: "New Caul (3-09)",
    0x309: "Pillars of Parun (3-11)",
    0x30a: "The Bone Wastes (3-12)",
    0x30b: "Starspires (3-13)",
    0x30c: "The Motherlode (3-14)",
    0x30d: "Old Hintertown (3-15)",
    0x30e: "Great Frontier (3-16)",
    0x363: "World's End (Hollow King Boss)",
    # Hub / special
    0x400: "The Gate",
    0x401: "Portal Knight's Sanctuary",
    0x407: "Rainbow Island (DLC)",
    0x40e: "Field of Balance (Spring Event)",
    0x40f: "Isle of Toblis (Bell Event)",
    # Vacant / title-deed islands
    0x50b: "Vacant Grassland Island",
    0x50c: "Vacant Forest Island",
    0x50d: "Vacant Fairy Forest Island",
    0x50e: "Vacant Dry Desert Island",
    0x50f: "Vacant Oasis Desert Island",
    0x515: "Vacant Coastal Island",
    0x516: "Vacant Toxic Island",
    0x517: "Vacant Swamp Island",
    0x518: "Vacant Polar Island",
    0x519: "Vacant Tropical Island",
    0x51f: "Vacant Crystal Island",
    0x520: "Vacant Volcano Island",
    0x521: "Vacant Hollow Island",
    0x522: "Vacant Asteroid Island",
    0x523: "Vacant Red Planet Island",
    # Events / bosses / seasonal
    0x004: "All Hallow's Land (Halloween)",
    0x005: "All Hallow's Land (Halloween)",
    0x006: "All Hallow's Land (Halloween)",
    0x00b: "Peach Tree Fields (Spring Event)",
    0x00c: "Mountain Temple (Spring Event)",
    0xa01: "Ancient Lair (Electro Worm)",
    0xa02: "Ancient Glacier (Ice Queen)",
    0xa03: "Ancient Refuge (King of Light)",
    0xa0b: "Tomb Of C'Thiris (Tesseract)",
    0xa0c: "Kolemis Temple (Bell Trials)",
    0xc01: "Morteheim Guildhall (Ghost Event)",
    # DLC / 5-digit location codes (full trailing value)
    0x20100: "Raven's Den (Elves/Rogues DLC)",
    0x20101: "Farran-Enore (Elves/Rogues DLC)",
    0x20102: "Low Rift Haven (Elves/Rogues DLC)",
    0x20103: "Middle Rift Haven (Elves/Rogues DLC)",
    0x20104: "High Rift Haven (Elves/Rogues DLC)",
    0x2020a: "Low Rift (Elves/Rogues DLC)",
    0x2020b: "Middle Rift (Elves/Rogues DLC)",
    0x2020c: "High Rift (Elves/Rogues DLC)",
    0x20401: "Bitter Root Battlefield (Druids DLC)",
    0x20402: "Fallentown Square (Druids DLC)",
    0x20500: "Vacant Lunar Furfolk Island (DLC)",
    0x20501: "Vacant Lunar Elf Island (DLC)",
    0x20600: "Bitter Root Battlefield Hard Mode",
    0x20601: "Fallentown Square Hard Mode",
    0x20602: "Temple Mines Hard Mode",
    0x20700: "Stoutheart Landing (Druids DLC)",
}

# Only structural world objects stay built-in. NPCs, enemies, props, blocks
# live in pk_templates.json (edit there or via Templates… in the UI).
# Chests are not a TemplateCRC list — they are detected by inventory components.
_BUILTIN_NPC_TEMPLATES = {}

_BUILTIN_WORLD_TEMPLATES = {
    0xF0653E24: "Sign",
    0x0BCB9932: "Landing Pad",
    # Placeable "block" props (entity mesh, not BKCK voxel id)
    0x0E8731F4: "Sunstone Block",
    0x6890383A: "Moonstone Block",
    0xEF57979B: "Electro Core Block",
    0xE9C11116: "Asteroid Core Block",
}

# World-portal activation pairs (TemplateCRC swap). Confirmed by diffing
# pre/post activation world saves — activation is NOT a bool on the entity;
# the game replaces the "not activated" prop with the "activated" prop
# (sometimes also shifting Y / dropping Discover Component).
# inactive_crc -> activated_crc
PORTAL_ACTIVATION_PAIRS = {
    # Desert tutorial portal (Squire's Knoll tutorial island)
    #   not activated: prop_portal_desert01_tutorial
    #   activated:     Portal Activated Desert01 Tutorial
    #                  (prop_portal_activated_desert01_tutorial)
    0xCB6F1C24: 0xB514E43F,
    # Desert (non-tutorial)
    #   not activated: prop_portal_desert01
    #   activated:     Portal Activated Desert01
    0xFA07B791: 0x2C536E6A,
    # Grassland
    #   not activated: prop_portal_grassland01 / prop_portal01_grassland
    #   activated:     Activated Portal (prop_portal_activated_grassland01)
    # Note: some islands simply omit the inactive prop until activation;
    # 0x8627360F then appears at the portal pad (e.g. 34.5, 25.0, 72.5).
    0x3506F2E8: 0x8627360F,
    0x85B32490: 0x8627360F,
    # Volcano
    #   not activated: prop_portal_volcano01
    #   activated:     prop_portal_activated_volcano01
    0x9E4A4A34: 0x092AA07C,
}

# Reverse map + set of all portal CRCs involved in activation
PORTAL_ACTIVATED_TO_INACTIVE = {
    act: ina for ina, act in PORTAL_ACTIVATION_PAIRS.items()
}
# When multiple inactives share one activated CRC, keep first; list all:
PORTAL_ACTIVATED_INACTIVES = {}
for ina, act in PORTAL_ACTIVATION_PAIRS.items():
    PORTAL_ACTIVATED_INACTIVES.setdefault(act, []).append(ina)

PORTAL_ACTIVATION_CRCS = set(PORTAL_ACTIVATION_PAIRS.keys()) | set(
    PORTAL_ACTIVATION_PAIRS.values())


def portal_activation_state(crc):
    """Return 'activated', 'not_activated', or None for a TemplateCRC."""
    if crc is None:
        return None
    crc = int(crc) & 0xFFFFFFFF
    if crc in PORTAL_ACTIVATION_PAIRS:
        return "not_activated"
    if crc in PORTAL_ACTIVATED_TO_INACTIVE or crc in PORTAL_ACTIVATED_INACTIVES:
        return "activated"
    return None


def portal_activation_partner(crc):
    """Other TemplateCRC in the activation pair, or None."""
    if crc is None:
        return None
    crc = int(crc) & 0xFFFFFFFF
    if crc in PORTAL_ACTIVATION_PAIRS:
        return PORTAL_ACTIVATION_PAIRS[crc]
    if crc in PORTAL_ACTIVATED_TO_INACTIVE:
        return PORTAL_ACTIVATED_TO_INACTIVE[crc]
    return None


def portal_map_color(crc):
    """Distinct map colour for a portal TemplateCRC (stable per hash).

    Activated vs not-activated share a hue family so pairs read as related,
    but every unique CRC still gets its own shade.
    """
    if crc is None:
        return "#1abc9c"
    crc = int(crc) & 0xFFFFFFFF
    # Golden-angle hue walk so nearby hashes still look different
    h = ((crc * 0.6180339887) % 1.0)
    state = portal_activation_state(crc)
    # Activated portals: brighter / more saturated; inactive: darker
    if state == "activated":
        s, v = 0.85, 0.95
    elif state == "not_activated":
        s, v = 0.55, 0.70
    else:
        s, v = 0.70, 0.85
    # HSV -> RGB
    import colorsys
    r, g, b = colorsys.hsv_to_rgb(h, s, v)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


def is_portal_template(crc, label=""):
    """True if this TemplateCRC / label is a world portal pad."""
    if crc is not None:
        c = int(crc) & 0xFFFFFFFF
        if c in PORTAL_ACTIVATION_CRCS:
            return True
        # Broader: any template we named with "portal" (activated or not)
        try:
            nm = (template_label(c) or "").lower()
            if "portal" in nm and "torch" not in nm:
                return True
        except Exception:
            pass
    if label and "portal" in label.lower() and "torch" not in label.lower():
        return True
    return False


# TemplateCRC → map color for block-like props (drawn as terrain-colored tiles)
BLOCK_PROP_COLORS = {
    0x0E8731F4: "#FFFF2F",  # sunstone
    0x6890383A: "#40FFFF",  # moonstone
    0xEF57979B: "#57FFFF",  # electro core
    0xE9C11116: "#FF41FF",  # asteroid core
}

# Known player / island quest QIDs (from community / save dumps).
# "Dress the Part" and the class "station quest" turned out to be five
# separate per-class QIDs each, not one shared node repeated - a couple
# of entries below used to be guessed as "same quest, different step" or
# left as "Locked (unknown)" before that was confirmed.
QUEST_QID_NAMES = {
    0x5DA68595: "Basics",
    0xD47403AA: "Cast the First Stone (Elise)",
    0xDCE51FE3: "Mine a Stone Block by holding on it (Elise)",
    0x115C8A76: "Craft a Stone Pickaxe",
    0x8420F542: "Dress the Part",
    0x23D1356B: "Dress the Part (base/Warrior)",
    0xC748C0C3: "Dress the Part (Mage)",
    0xD814FD29: "Dress the Part (Ranger)",
    0xA7403339: "Dress the Part (Druid)",
    0x67F5233D: "Dress the Part (Rogue)",
    0x39B6B872: "Warrior station quest",
    0xC1BE53E4: "Mage station quest",
    0x7B1DA5F2: "Ranger station quest",
    0xAD786B29: "Druid station quest",
    0x339CAB6C: "Rogue station quest",
    0xDAEFA916: "Portals (Rupert)",
    0xDBAC80C0: "Into the Unknown (Rupert)",
    0x6396F57C: "Leveling Up",
}

_BUILTIN_ENEMY_CRCS = set()

TEMPLATE_JSON_FILE = "pk_templates.json"

# Optional TemplateCRC -> internal prop name dictionary, extracted from
# core_game_small.kfc_dir's furniture/prop entries (see format doc §16/§22
# on why TemplateCRC has no shipped name dictionary otherwise). This is a
# completely different CRC namespace from item_table.json's item
# hashes - confirmed by zero overlap on an 808-entry sample - so it's
# additive, not a replacement for the item table. Loaded once, merged into
# WORLD_TEMPLATES as a layer *under* pk_templates.json, so a user's own
# rename via the Templates UI always wins on conflict.
FURNITURE_CATALOG_FILE = "pk_furniture_catalog.json"

_FURNITURE_CATALOG_CACHE = None


def _prettify_prop_name(raw_names):
    """'prop_furniture_flag_hollowknights' -> 'Furniture Flag Hollowknights'.

    Drops a leading prop_/deco_ category tag (redundant with the fact
    it's in this dictionary at all) and title-cases what's left. This is
    a mechanical cleanup of an internal asset name, not a curated
    display name - good enough to beat a raw hex CRC, not meant to be
    perfect (numbers/suffixes like "04"/"noinventory" stay attached).
    """
    if not raw_names:
        return None
    name = raw_names[0]
    parts = name.split("_")
    if len(parts) > 1 and parts[0] in ("prop", "deco"):
        parts = parts[1:]
    pretty = " ".join(p.capitalize() for p in parts if p)
    return pretty or name


def _load_furniture_catalog_templates():
    """crc -> display name from pk_furniture_catalog.json, if present.

    Resolves its own path inline (same pattern as _template_json_path)
    rather than calling _here() - this function runs at import time via
    _reload_template_maps(), before _here() is defined later in this
    file. Calling it here previously raised NameError, which the
    surrounding try/except at import time silently swallowed - breaking
    not just this furniture lookup but the *entire* initial template
    load, including the user's own pk_templates.json. Worth remembering
    next time something new gets called from this early init path.
    """
    global _FURNITURE_CATALOG_CACHE
    if _FURNITURE_CATALOG_CACHE is not None:
        return _FURNITURE_CATALOG_CACHE
    out = {}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         FURNITURE_CATALOG_FILE)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            entries = data.get("entries") if isinstance(data, dict) else data
            for rec in entries or []:
                tcrc = rec.get("template_crc")
                if not tcrc:
                    continue
                try:
                    crc = int(tcrc, 0) & 0xFFFFFFFF
                except (TypeError, ValueError):
                    continue
                pretty = _prettify_prop_name(rec.get("names"))
                if pretty:
                    out[crc] = pretty
        except Exception:
            out = {}
    _FURNITURE_CATALOG_CACHE = out
    return out


def _invalidate_furniture_catalog_cache():
    global _FURNITURE_CATALOG_CACHE
    _FURNITURE_CATALOG_CACHE = None

# Live merged maps (builtins + user JSON). Mutated by load/save helpers.
NPC_TEMPLATES = dict(_BUILTIN_NPC_TEMPLATES)
WORLD_TEMPLATES = dict(_BUILTIN_WORLD_TEMPLATES)
ENEMY_TEMPLATE_CRCS = set(_BUILTIN_ENEMY_CRCS)
TRADER_TEMPLATE_CRCS = {
    crc for crc, name in NPC_TEMPLATES.items()
    if "(trader)" in name.lower()
}
# kind per user entry: "npc" | "world" | "enemy" | "trader"
_USER_TEMPLATE_META = {}  # crc -> {"name", "kind"}


def _template_json_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        TEMPLATE_JSON_FILE)


def _reload_template_maps():
    """Rebuild NPC/WORLD/ENEMY maps from builtins + pk_templates.json."""
    global NPC_TEMPLATES, WORLD_TEMPLATES, ENEMY_TEMPLATE_CRCS
    global TRADER_TEMPLATE_CRCS, _USER_TEMPLATE_META
    NPC_TEMPLATES = dict(_BUILTIN_NPC_TEMPLATES)
    # Furniture/prop TemplateCRC dictionary, if the file's present, as
    # the base layer - then the hand-curated builtins on top, since a
    # curated name ("Sign") beats a mechanically-derived one
    # ("Signpost Editable") for the same CRC when both exist (confirmed
    # this collision is real, not hypothetical, for both current
    # builtin entries). pk_templates.json is applied further below and
    # wins over everything, since that's the user's own explicit choice.
    WORLD_TEMPLATES = dict(_load_furniture_catalog_templates())
    WORLD_TEMPLATES.update(_BUILTIN_WORLD_TEMPLATES)
    ENEMY_TEMPLATE_CRCS = set(_BUILTIN_ENEMY_CRCS)
    _USER_TEMPLATE_META = {}
    path = _template_json_path()
    if not os.path.isfile(path):
        fetch_remote_data_file(TEMPLATE_JSON_FILE)
        path = _template_json_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = {}
    entries = data.get("templates") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        # also accept flat { "0x..": "Name" } or { "123": {"name", "kind"} }
        if isinstance(data, dict) and "templates" not in data:
            entries = []
            for k, v in data.items():
                if k.startswith("_"):
                    continue
                try:
                    crc = int(k, 0) & 0xFFFFFFFF
                except (TypeError, ValueError):
                    continue
                if isinstance(v, dict):
                    entries.append({"hash": crc, "name": v.get("name"),
                                    "kind": v.get("kind") or "world"})
                else:
                    entries.append({"hash": crc, "name": str(v),
                                    "kind": "world"})
        else:
            entries = entries or []
    for rec in entries:
        if not isinstance(rec, dict):
            continue
        h = rec.get("hash", rec.get("crc", rec.get("template")))
        name = rec.get("name") or rec.get("label")
        if h is None or not name:
            continue
        try:
            crc = int(h, 0) if isinstance(h, str) else int(h)
            crc &= 0xFFFFFFFF
        except (TypeError, ValueError):
            continue
        kind = (rec.get("kind") or "world").lower().strip()
        # Prefer single "island" string (user format); also accept islands[]
        islands = []
        if rec.get("island"):
            islands = [str(rec.get("island"))]
        elif rec.get("islands"):
            raw = rec.get("islands")
            if isinstance(raw, str):
                islands = [raw]
            else:
                islands = list(raw)
        _USER_TEMPLATE_META[crc] = {
            "name": str(name), "kind": kind,
            "islands": islands,
            "island": islands[0] if islands else ""}
        if kind in ("npc", "trader", "quest"):
            NPC_TEMPLATES[crc] = str(name)
        elif kind == "enemy":
            WORLD_TEMPLATES[crc] = str(name)
            ENEMY_TEMPLATE_CRCS.add(crc)
        else:
            WORLD_TEMPLATES[crc] = str(name)
            # Spawners are stored as kind=world but should still count as
            # enemies for map colouring / filters.
            low = str(name).lower()
            if (crc == 0x4AF2B7C8 or "spawner" in low
                    or low.startswith("enemy")):
                ENEMY_TEMPLATE_CRCS.add(crc)
    TRADER_TEMPLATE_CRCS = {
        crc for crc, name in NPC_TEMPLATES.items()
        if "(trader)" in name.lower() or
        _USER_TEMPLATE_META.get(crc, {}).get("kind") == "trader"
    }


def save_user_template(crc, name, kind="world", island=None):
    """Add/update one TemplateCRC in pk_templates.json and live maps.

    kind: npc | trader | enemy | world | quest
    island: optional location string (stored as "island" field).
    Returns the path written.
    """
    crc = int(crc) & 0xFFFFFFFF
    name = (name or "").strip() or ("0x%08X" % crc)
    kind = (kind or "world").lower().strip()
    if kind not in ("npc", "trader", "enemy", "world", "quest"):
        kind = "world"
    path = _here(TEMPLATE_JSON_FILE)
    data = {"templates": []}
    try:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict) and isinstance(loaded.get("templates"), list):
            data = loaded
        elif isinstance(loaded, dict):
            for k, v in loaded.items():
                if k in ("templates",) or str(k).startswith("_"):
                    continue
                try:
                    c = int(k, 0) & 0xFFFFFFFF
                except (TypeError, ValueError):
                    continue
                if isinstance(v, dict):
                    data["templates"].append({
                        "hash": c, "name": v.get("name"),
                        "kind": v.get("kind") or "world",
                        "island": v.get("island") or ""})
                else:
                    data["templates"].append({
                        "hash": c, "name": str(v), "kind": "world"})
    except Exception:
        pass
    found = False
    for rec in data["templates"]:
        try:
            h = rec.get("hash", rec.get("crc"))
            c = int(h, 0) if isinstance(h, str) else int(h)
            c &= 0xFFFFFFFF
        except (TypeError, ValueError):
            continue
        if c == crc:
            rec["hash"] = crc
            rec["name"] = name
            rec["kind"] = kind
            rec["hash_hex"] = "0x%08X" % crc
            if island:
                # Merge into slash-separated island string if already set
                prev = (rec.get("island") or "").strip()
                if not prev:
                    rec["island"] = island
                elif island not in prev:
                    rec["island"] = prev + " / " + island
            # drop legacy islands[] if present
            rec.pop("islands", None)
            found = True
            break
    if not found:
        rec = {
            "hash": crc,
            "hash_hex": "0x%08X" % crc,
            "name": name,
            "kind": kind,
        }
        if island:
            rec["island"] = island
        data["templates"].append(rec)
    if "_comment" not in data:
        data["_comment"] = (
            "TemplateCRC names for pk_save_editor. "
            "kind: world|enemy|npc|trader|quest. "
            "island: home island(s) for this template.")
    ordered = {
        "_comment": data.get("_comment", ""),
        "templates": data["templates"],
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(ordered, fh, indent=2, sort_keys=False)
        fh.write("\n")
    _reload_template_maps()
    return path


def template_islands(crc):
    """Island/world name(s) recorded for this TemplateCRC."""
    if crc is None:
        return []
    crc = int(crc) & 0xFFFFFFFF
    meta = _USER_TEMPLATE_META.get(crc) or {}
    out = []
    if meta.get("island"):
        out.append(meta["island"])
    for name in meta.get("islands") or []:
        if name and name not in out:
            out.append(name)
    return out



def all_known_templates():
    """crc -> name for every known template (npc + world)."""
    out = dict(WORLD_TEMPLATES)
    out.update(NPC_TEMPLATES)
    return out


def npc_name_for_template(crc):
    if crc is None:
        return None
    crc = int(crc) & 0xFFFFFFFF
    return NPC_TEMPLATES.get(crc) or WORLD_TEMPLATES.get(crc)


def template_label(crc, with_island=False):
    """Display name for any TemplateCRC, or a hex fallback.

    Portal activation pairs get a clear suffix so the map/hover shows
    \"Activated\" vs \"Not activated\" instead of only the internal prop name.
    """
    if crc is None:
        return "?"
    crc = int(crc) & 0xFFFFFFFF
    name = npc_name_for_template(crc)
    if not name:
        name = "0x%08X" % crc
    state = portal_activation_state(crc)
    if state == "activated":
        if "activated" not in name.lower():
            name = "%s (Activated)" % name
    elif state == "not_activated":
        if "not activated" not in name.lower() and "inactive" not in name.lower():
            name = "%s (Not activated)" % name
    if with_island:
        islands = template_islands(crc)
        if islands:
            name = "%s  [%s]" % (name, ", ".join(islands[:3]))
    return name



# Populate live maps once at import (pk_templates.json if present)
try:
    _reload_template_maps()
except Exception:
    TRADER_TEMPLATE_CRCS = {
        crc for crc, name in NPC_TEMPLATES.items()
        if "(trader)" in name.lower()
    }


_POLY_REFLECTED = 0xC96C5795D7870F42
_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ (_POLY_REFLECTED if _c & 1 else 0)
    _TABLE.append(_c)


def crc64(data):
    """ECMA-182 reflected CRC-64 (byte table; matches game header digests)."""
    c = 0xFFFFFFFFFFFFFFFF
    for b in data:
        c = _TABLE[(b ^ c) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFFFFFFFFFF


def load_dict(path):
    import zstandard as zstd
    with open(path, "rb") as fh:
        raw = fh.read()
    zdict = zstd.ZstdCompressionDict(raw)
    dctx = zstd.ZstdDecompressor(dict_data=zdict)
    cctx = zstd.ZstdCompressor(dict_data=zdict, level=19,
                                write_content_size=True)
    return dctx, cctx


def unwrap(chunk, dctx):
    if chunk[:4] == ZSTD_MAGIC:
        if dctx is None:
            return None, "need-dict"
        inner = dctx.decompress(chunk)
        if inner[:4] == SNPY_MAGIC:
            return snappy_decompress(inner[4:]), "zstd+snpy"
        return inner, "zstd"
    if chunk[:4] == SNPY_MAGIC:
        return snappy_decompress(chunk[4:]), "snpy"
    if len(chunk) >= 5:
        declared_len = struct.unpack_from("<i", chunk, 0)[0]
        if declared_len == len(chunk) and chunk[-1] == 0:
            return chunk, "raw"
    return None, None


def wrap(doc, kind, cctx):
    if kind == "zstd+snpy":
        return cctx.compress(SNPY_MAGIC + snappy_compress(doc))
    if kind == "snpy":
        return SNPY_MAGIC + snappy_compress(doc)
    if kind == "zstd":
        return cctx.compress(doc)
    if kind == "raw":
        return doc
    raise ValueError("cannot re-wrap kind %r" % kind)


def find_name_fields(doc):
    out = []
    pos = 0
    pat = b"\x05name\x00"
    while True:
        i = doc.find(pat, pos)
        if i == -1:
            return out
        pos = i + 1
        if i + 11 > len(doc):
            continue
        length, subtype = struct.unpack_from("<IB", doc, i + 6)
        if subtype != 0 or not 0 < length <= 4096:
            continue
        start = i + 11
        if start + length > len(doc):
            continue
        raw = doc[start:start + length]
        text = raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
        out.append((start, length, text))


def set_name(doc, start, length, new):
    enc = new.encode("utf-8")
    if len(enc) > length:
        raise ValueError("name needs %d bytes, field holds %d"
                          % (len(enc), length))
    doc[start:start + length] = enc + b"\x00" * (length - len(enc))


# ----------------------------------------------------------------------
# generic BSON tree walk - lets us find and edit ANY scalar field, not
# just the one "name" pattern above. Each node records:
#   key, type, value, path (tuple of keys from the document root),
#   vstart/vend (byte range of the value, for patching),
#   chain (byte offsets of every enclosing document/array's own int32
#   length prefix, root-first) so a size-changing edit (e.g. a longer
#   string) can bump every ancestor's length field, not just the
#   immediate parent's.
#
# Unsupported BSON types raise rather than guess a length, since a wrong
# guess would silently corrupt everything after it in the buffer.

# NOTE ON TYPE 0x01 - it is a 4-byte FLOAT32, *not* BSON's 8-byte double.
#
# This is the single most important deviation from standard BSON and it
# was the cause of the "custom BSON type 0x00, key '\xf0A\x01z'" error.
# There was never an unknown type there: reading 'x' as 8 bytes swallowed
# 'y', so the parser resumed mid-field and read garbage as a type byte.
#
# Proof from a real save (Position, declared length 26):
#     01 78 00 <4 bytes>   x
#     01 79 00 <4 bytes>   y
#     01 7A 00 <4 bytes>   z
#     00                   terminator
#     4 + 7 + 7 + 7 + 1 = 26   <- matches exactly
# As doubles it would need 4 + 11 + 11 + 11 + 1 = 38.
# Orientation (x,y,z,w) declares 33 = 4 + 4*7 + 1. Same conclusion.
#
# Other non-standard types, all confirmed by making a whole real 4534-byte
# document parse to exactly its declared length with zero bytes left over:
#     0x13  8-byte uint64   (ItemIndex)
#     0x14  4-byte uint32   (a CRC-32 hash - see CRC_NAMES below)
#     0x16  1-byte uint8    (level, gender, selection, effectPackageIndex)
#     0x18  2-byte uint16   (SI/SC inventory slot index and stack count)
TYPE_NAMES = {
    0x01: "float32", 0x02: "string", 0x03: "document", 0x04: "array",
    0x05: "binary", 0x07: "objectid", 0x08: "bool", 0x09: "datetime(ms)",
    0x0A: "null", 0x10: "int32", 0x11: "timestamp(u64)", 0x12: "int64",
    0x13: "uint64", 0x14: "crc32 (hash)", 0x16: "uint8",
    0x18: "uint16",
}
# Only scalar types we know how to re-encode safely. Binary (0x05) can
# grow/shrink when the caller passes real bytes (knownRecipeIds add/
# remove); string-typed writes into a binary field still refuse to grow.
#
# 0x14 is DUAL-USE, which is why it needs a key check rather than a blanket
# rule. In one real save it carries both:
#     plain counters   playtime 647, price 0, slotId 0, C 0, AC 0
#     name hashes      dCRC, TemplateCRC, raceCRC, classCRC, N, II, type
# Editing a counter is fine. Editing a hash to an arbitrary number points
# the game at an asset that does not exist, so those keys are blocked.
EDITABLE_TYPES = {0x01, 0x02, 0x05, 0x08, 0x09, 0x10, 0x11, 0x12, 0x13,
                  0x14, 0x16, 0x18}

# 0x14 keys that are hashes, not numbers - refuse to edit these.
HASH_KEYS = {"dCRC", "TemplateCRC", "templateCRC", "raceCRC", "classCRC",
             "effectPackageCRC", "N", "type"}
# II (item hash) is editable so equipment/inventory can be changed.
# Other name-hashes stay blocked - wrong values hard-crash asset lookup.


def is_editable(node):
    """Whether this specific node may be edited (type AND key)."""
    if node["type"] not in EDITABLE_TYPES:
        return False
    if node["type"] == 0x14 and node["key"] in HASH_KEYS:
        return False
    return True

# CRC-32 (zlib, standard) of a plain ASCII name. Recovered by brute force
# against a real save: crc32("health") == 0xCEDA2313 exactly, which also
# finally explains the "CEDA2313" marker used by the Cheat Engine tables -
# it was never a magic constant, it is just the hashed string "health".


# Binary fields are mostly NOT text. Decoding them as UTF-8 produced rows of
# mojibake in the tree ("{\ufffd\ufffdld..") which looked like corrupt save
# data but was purely a display artifact - the bytes were always fine.
#
# Worse, that same mojibake string was pre-filled into the edit box, so
# opening a binary field and pressing Apply re-encoded U+FFFD as 3 bytes
# each and destroyed the field. Verified on real modelCRCs bytes:
#     original   28 bytes  01 fd 01 57 c4 ed 4a ...
#     round-trip 42 bytes  01 ef bf bd 01 57 ef bf bd ...
# So text is only used where the field really is text.

TEXT_BINARY_KEYS = {"name"}

# Fields that are arrays of fixed-width little-endian integers, shown and
# edited as comma-separated numbers instead of raw hex.
UINT8_ARRAY_KEYS = {"modelIds", "textureIds", "colorIds"}
UINT32_ARRAY_KEYS = {"modelCRCs", "textureCRCs", "colorCRCs"}


def binary_preview(key, value):
    """Readable one-line preview of a binary field."""
    if key in TEXT_BINARY_KEYS:
        return value.split(b"\x00", 1)[0].decode("utf-8", "replace")
    if not value:
        return "(empty)"
    if key in UINT8_ARRAY_KEYS:
        return ", ".join(str(b) for b in value)
    if key in UINT32_ARRAY_KEYS and len(value) % 4 == 0:
        return ", ".join("%08X" % v for v in
                         struct.unpack("<%dI" % (len(value) // 4), value))
    if value[:4] == SNPY_MAGIC:
        return "SNPY nested blob, %d bytes" % len(value)
    head = value[:16].hex(" ")
    return "%s%s  (%d bytes)" % (head, " ..." if len(value) > 16 else "",
                                 len(value))


def binary_edit_text(key, value):
    """What to pre-fill the edit box with - must round-trip exactly."""
    if key in TEXT_BINARY_KEYS:
        return value.split(b"\x00", 1)[0].decode("utf-8", "replace")
    if key in UINT8_ARRAY_KEYS:
        return ", ".join(str(b) for b in value)
    if key in UINT32_ARRAY_KEYS and len(value) % 4 == 0:
        return ", ".join("%08X" % v for v in
                         struct.unpack("<%dI" % (len(value) // 4), value))
    return value.hex(" ")


def parse_binary_edit(key, raw, old_len):
    """Turn edit-box text back into bytes for a binary field."""
    if key in TEXT_BINARY_KEYS:
        return raw.encode("utf-8")
    parts = [p for p in raw.replace(",", " ").split() if p]
    if key in UINT8_ARRAY_KEYS:
        out = bytearray()
        for p in parts:
            v = int(p, 0)
            if not 0 <= v <= 255:
                raise ValueError("%s takes values 0-255, got %d" % (key, v))
            out.append(v)
        if len(out) != old_len:
            raise ValueError(
                "%s has %d entries and the count can't change here - "
                "you gave %d" % (key, old_len, len(out)))
        return bytes(out)
    if key in UINT32_ARRAY_KEYS:
        out = bytearray()
        for p in parts:
            out += struct.pack("<I", int(p, 16) & 0xFFFFFFFF)
        if len(out) != old_len:
            raise ValueError(
                "%s holds %d CRCs and the count can't change here - "
                "you gave %d" % (key, old_len // 4, len(out) // 4))
        return bytes(out)
    # generic: raw hex
    try:
        return bytes.fromhex(raw.replace(",", " "))
    except ValueError:
        raise ValueError(
            "this is a raw binary field - enter it as hex bytes, e.g. "
            "\"01 fd 01 57\". Got %r" % raw)


def binary_hint(key, value):
    """One-line instruction shown above the edit box for binary fields."""
    if key in TEXT_BINARY_KEYS:
        return "plain text, up to %d bytes" % len(value)
    if key in UINT8_ARRAY_KEYS:
        return ("%d comma-separated numbers, 0-255 (255 = none). "
                "The count can't change." % len(value))
    if key in UINT32_ARRAY_KEYS:
        return ("%d comma-separated hex CRCs. The count can't change."
                % (len(value) // 4))
    return "raw hex bytes, e.g. 01 fd 01 57 (max %d bytes)" % len(value)


# ----------------------------------------------------------------------
# Human-readable names
#
# The game hashes names with plain zlib CRC-32. Recovered by brute force
# against a real save - these are exact matches, not guesses:
#     crc32("health")     == 0xCEDA2313
#     crc32("mana")       == 0x60D64632
#     crc32("experience") == 0x0590C103
#     crc32("durability") == 0xC764ED49
# That also finally explains the "CEDA2313" constant in the Cheat Engine
# tables: it was never magic, it is just the hashed string "health".
#
# The remaining AV keys did not fall to a ~13,000-word brute force, so they
# are left as raw hex rather than mislabelled with a plausible guess.

def _c(name):
    return __import__("zlib").crc32(name.encode()) & 0xFFFFFFFF


CRC_NAMES = {_c(n): n for n in ("health", "mana", "experience",
                                 "durability")}

# Equipment slot order, matching the in-game Armor/Vanity panels top to
# bottom. IEQ is the Armor tab, VEQ is the Vanity tab; both use the same
# slot indices. Confirmed against the in-game UI:
#     Helmet, Chest, Arms, Legs, Cape, Ring
# PET is a separate array the current game build no longer surfaces.
#
# Slot 6, "Extra Head", is a confirmed real slot, not a guess: this save's
# IEQ[6] holds II=333644537, which item_table.json resolves to
# "Halo" (category Vanity) - a cosmetic overlay worn on top of the
# helmet, exactly matching the "2nd hat" behaviour described for it. It
# sits inside the *Armor* array (IEQ) even though the item itself is a
# Vanity-category item - the slot is cosmetic-only regardless of which
# array carries it, so the picker for it always searches Vanity items.
EQUIP_SLOT_NAMES = ["Helmet", "Chest", "Arms", "Legs", "Cape", "Ring",
                     "Extra Head"]

# Which container arrays hold equipment (SI is a slot index into the list
# above) versus plain storage (SI is just a bag position).
EQUIP_ARRAYS = {"IEQ": "Armor", "VEQ": "Vanity"}
BAG_ARRAYS = {"IBP": "Backpack", "IAB": "Action bar", "ITP": "ITP",
              "ICO": "ICO", "ICS": "ICS", "PET": "Pets"}

# Game rules worth enforcing so an edit doesn't get silently rejected on
# load. Character level cap is 30 - corroborated two ways: the community
# has documented a hard cap of 30 since launch, and this save's own
# talentLineSelection array stops at level 30 (2,5,10,15,20,25,30).
# Soft / hard limits for stats the game actually rejects.
# WIS and mana values above ~10000 hide the character UI and can crash;
# other numeric fields tolerate up to ~2^32.
# Experience past level 30 is allowed but causes on-load level-up spam.
FIELD_LIMITS = {}
FIELD_ADVISORIES = {}

# Labels (Character Editor) that must stay at or below this soft cap.
# Hard-refuse above this so the in-game UI does not vanish.
SAFE_STAT_CAP = 10000.0
SAFE_STAT_LABELS = {
    "WIS", "PlayerIncreasedWisdom",
    "mana", "Mana", "mana.max", "mana.max.base",
    "Mana.max", "Mana.max.base", "max", "max.base",
}
# Everything else: BSON / uint32-ish ceiling that still works in-game.
GENERAL_STAT_MAX = 4294967296.0
# Experience warning when already level 30
EXP_SPAM_WARN_AT = 100.0

PLAYTIME_SENTINEL = 0xFFFFFFFF
PLAYTIME_MAX_SEC = 0xFFFFFFFE  # FFFFFFFF is "never set"; usable max is one less


def field_limit(node):
    """(lo, hi, why) for a hard range - values outside are refused."""
    return FIELD_LIMITS.get(node["key"])


def field_advisory(node, value):
    """Warning text if value is outside a soft range, else None."""
    adv = FIELD_ADVISORIES.get(node["key"])
    if not adv:
        return None
    lo, hi, why = adv
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if lo <= v <= hi else why


def stat_edit_guard(label, value, level_hint=None):
    """Return (ok, message) before writing a Character Editor numeric field.

    ok=False → refuse the write. ok=True with message → warn but allow.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return True, None
    lab = (label or "").strip()
    low = lab.lower()
    # Mana sub-fields and WIS must stay <= 10000
    if lab in SAFE_STAT_LABELS or low in ("wis", "mana") or low.startswith("mana"):
        if v > SAFE_STAT_CAP:
            return False, (
                "%s cannot exceed %.0f.\n\n"
                "Values above that hide the in-game character UI and can "
                "crash the game." % (lab, SAFE_STAT_CAP)
            )
    # Experience spam warning at level 30
    if "experience" in low or lab == "Experience":
        if level_hint is not None:
            try:
                lv = int(level_hint)
            except (TypeError, ValueError):
                lv = None
            if lv is not None and lv >= 30 and v > EXP_SPAM_WARN_AT:
                return True, (
                    "Character is already level 30. Experience above ~%.0f "
                    "makes the game spam level-up popups on load. The value "
                    "will still be written if you continue." % EXP_SPAM_WARN_AT
                )
    # General ceiling advisory (game still accepts these)
    if v > GENERAL_STAT_MAX:
        return False, (
            "%s is above %.0f, which is past what the game can store "
            "reliably." % (lab, GENERAL_STAT_MAX)
        )
    return True, None


def slot_label(array_key, slot_index):
    """Name for an SI value inside a known array, or None."""
    if array_key in EQUIP_ARRAYS and 0 <= slot_index < len(EQUIP_SLOT_NAMES):
        return EQUIP_SLOT_NAMES[slot_index]
    return None


def crc_label(value):
    """Human name for a 0x14 hash, if we know it."""
    return CRC_NAMES.get(value)

# ----------------------------------------------------------------------
# Item database
#
# item_table.json replaces the old pk_items.json / pk_item_crcs.json
# pair entirely. It's entry 1230 of the game's own server_core.kfc_data -
# the authoritative 4,112-item table - and critically its "hash" field IS
# the II value saves actually use. That is a direct CRC32 -> item lookup:
# no more "teach the tool a pairing by equipping it in game first" step,
# and nothing persisted next to the script anymore.
#
# Every row also carries a "confidence" flag for how its name/category
# were recovered: exact/high (trustworthy), medium/low (best-effort,
# shown with a "?" so a shaky guess is never mistaken for a fact), gap-
# filled (interpolated, no direct evidence), or unmatched (977 rows - no
# reliable identity at all, category is None). Unmatched rows are cut
# content, dev/debug entries, or hashes over things the table's
# rank-interpolation just couldn't reach. They're excluded from every
# item picker so nothing gets placed that isn't really an obtainable
# item - but if a save happens to already reference one, it still shows
# up (tagged "(unidentified)") rather than looking unexplained.
ITEM_TABLE_FILE = "item_table.json"

_ITEM_TABLE_PATH = None    # absolute path last successfully read/written


def _here(filename):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)


# GitHub raw data (cached next to the script after first download)
GITHUB_RAW_BASE = (
    "https://raw.githubusercontent.com/CookiestMonster/"
    "Portal-Knights-Save-Editor/refs/heads/main/"
)
REMOTE_DATA_FILES = (
    "item_table.json",
    "pk_templates.json",
)


def fetch_remote_data_file(filename, force=False, log_fn=None):
    """Download a data file from GitHub into the script directory.

    If the local file already exists and force is False, leave it alone
    (fast startup). Returns (path, status) where status is
    'cached' | 'downloaded' | 'failed'.
    """
    def _log(msg):
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    filename = os.path.basename(filename)
    if filename not in REMOTE_DATA_FILES:
        return _here(filename), "skipped"
    path = _here(filename)
    if os.path.isfile(path) and not force:
        return path, "cached"
    url = GITHUB_RAW_BASE + filename
    try:
        import urllib.request
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "pk_save_editor/1.0"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        if not data or len(data) < 2:
            raise ValueError("empty response")
        # Basic sanity: JSON should start with { or [
        head = data.lstrip()[:1]
        if head not in (b"{", b"["):
            raise ValueError("response is not JSON")
        tmp = path + ".download"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        _log("Downloaded %s (%d bytes) from GitHub" % (filename, len(data)))
        return path, "downloaded"
    except Exception as ex:
        _log("GitHub fetch failed for %s: %s" % (filename, ex))
        if os.path.isfile(path):
            return path, "cached"
        return path, "failed"


pk_item_table.remote_fetcher = fetch_remote_data_file


def ensure_remote_data(force=False, log_fn=None):
    """Ensure item table + templates are present (download if missing)."""
    results = {}
    for name in REMOTE_DATA_FILES:
        _path, status = fetch_remote_data_file(
            name, force=force, log_fn=log_fn)
        results[name] = status
    return results


# ----------------------------------------------------------------------
# Item / elemental / talent icons
#
# icons.zip from:
#   https://github.com/CookiestMonster/Portal-Knights-Save-Editor/releases/tag/icons
# Layout after extract next to this script:
#   icons/Items/<item_id>.png     — item art (item_id field in item table)
#   icons/Elemental/Poison.png    — Type Earth / Earth Damage
#   icons/Elemental/Water.png
#   icons/Elemental/Fire.png
#   icons/Elemental/Light.png
#   icons/Elemental/Electro.png
#   icons/Elemental/Dark.png
#   icons/Talents/<Class>/<name>.png
#       e.g. icons/Talents/Ranger/bow_specialization.png
#       Name matching is loose (spaces/dashes/case ignored).
# ~2587 item PNGs; ~579 table rows still have no picture.
# Talent icons come from icons.zip: Talents/<Class>/Level N/<name>.png

ICONS_REPO = "CookiestMonster/Portal-Knights-Save-Editor"
ICONS_RELEASE_TAG = "icons"  # preferred tag when present
ICONS_ASSET_NAME = "icons.zip"
ICONS_ZIP_URL = (  # fallback if GitHub API is unreachable
    "https://github.com/%s/releases/download/%s/%s"
    % (ICONS_REPO, ICONS_RELEASE_TAG, ICONS_ASSET_NAME)
)
ICONS_RELEASES_API = (
    "https://api.github.com/repos/%s/releases" % ICONS_REPO
)
ICONS_META_FILE = "icons_release.json"  # under icons/
ICONS_DIR_NAME = "icons"
ICONS_ITEMS_SUBDIR = "Items"
ICONS_ELEMENTAL_SUBDIR = "Elemental"
ICONS_TALENTS_SUBDIR = "Talents"
TALENT_ICON_CLASSES = ("Ranger", "Warrior", "Mage", "Rogue", "Druid")

# description text → elemental icon basename (no path)
# Earth maps to Poison.png per release assets / in-game element colouring.
ELEMENT_FROM_DESCRIPTION = (
    # (substring match, case-insensitive), icon file under Elemental/
    ("type earth", "Poison.png"),
    ("earth damage", "Poison.png"),
    ("type water", "Water.png"),
    ("water damage", "Water.png"),
    ("type fire", "Fire.png"),
    ("fire damage", "Fire.png"),
    ("type light", "Light.png"),
    ("light damage", "Light.png"),
    ("type electro", "Electro.png"),
    ("electro damage", "Electro.png"),
    ("type dark", "Dark.png"),
    ("dark damage", "Dark.png"),
)

_ICON_PHOTO_CACHE = {}  # (path, size) -> PhotoImage
_ICONS_READY = None     # None = not checked, True/False after probe


def icons_root():
    return _here(ICONS_DIR_NAME)


def icons_items_dir():
    return os.path.join(icons_root(), ICONS_ITEMS_SUBDIR)


def icons_elemental_dir():
    return os.path.join(icons_root(), ICONS_ELEMENTAL_SUBDIR)


def icons_available():
    """True if at least a few item icons are on disk."""
    global _ICONS_READY
    if _ICONS_READY is not None:
        return _ICONS_READY
    d = icons_items_dir()
    if not os.path.isdir(d):
        _ICONS_READY = False
        return False
    # cheap probe: look for a known low id rather than listing 2.5k files
    for probe in ("1.png", "0.png", "100.png"):
        if os.path.isfile(os.path.join(d, probe)):
            _ICONS_READY = True
            return True
    try:
        _ICONS_READY = any(name.endswith(".png") for name in os.listdir(d))
    except OSError:
        _ICONS_READY = False
    return _ICONS_READY


def invalidate_icons_cache():
    global _ICON_PHOTO_CACHE, _ICONS_READY
    _ICON_PHOTO_CACHE = {}
    _ICONS_READY = None


# Recipe / NPC rows share one art asset each — map every id in the set
# onto a single canonical PNG so the picker does not chase missing files.
SHARED_RECIPE_ITEM_IDS = frozenset([23, 57, 67, 81, 126, 137, 146, 152, 156, 168, 189, 197, 206, 212, 239, 258, 259, 261, 273, 296, 361, 379, 390, 420, 421, 422, 436, 437, 450, 506, 523, 524, 536, 590, 613, 621, 637, 640, 643, 730, 741, 756, 787, 790, 813, 817, 829, 832, 861, 868, 870, 897, 917, 951, 974, 984, 993, 1024, 1031, 1044, 1046, 1053, 1057, 1062, 1073, 1103, 1104, 1113, 1135, 1136, 1143, 1153, 1173, 1195, 1229, 1237, 1254, 1288, 1291, 1314, 1324, 1327, 1329, 1340, 1353, 1364, 1378, 1399, 1415, 1440, 1444, 1471, 1487, 1489, 1509, 1524, 1533, 1587, 1599, 1613, 1614, 1622, 1637, 1682, 1685, 1688, 1698, 1702, 1709, 1745, 1756, 1759, 1773, 1798, 1814, 1836, 1850, 1893, 1905, 1910, 1911, 1924, 1926, 1933, 1937, 1950, 1952, 1957, 1970, 1976, 1993, 2003, 2026, 2038, 2043, 2059, 2064, 2122, 2125, 2163, 2177, 2188, 2196, 2241, 2242, 2247, 2267, 2280, 2299, 2331, 2346, 2363, 2373, 2390, 2391, 2395, 2402, 2448, 2452, 2473, 2480, 2481, 2488, 2497, 2508, 2511, 2526, 2527, 2548, 2557, 2563, 2568, 2584, 2586, 2587, 2598, 2614, 2646, 2649, 2666, 2675, 2679, 2689, 2728, 2737, 2747, 2768, 2769, 2792, 2805, 2817, 2834, 2840, 2867, 2874, 2882, 2910, 2912, 2926, 2934, 2936, 2937, 2967, 2974, 3007, 3018, 3033, 3059, 3077, 3081, 3090, 3096, 3116, 3123, 3126, 3141])
SHARED_NPC_ITEM_IDS = frozenset([1, 15, 50, 51, 71, 178, 336, 355, 410, 482, 560, 647, 671, 712, 752, 774, 873, 929, 981, 1045, 1049, 1157, 1185, 1339, 1424, 1430, 1577, 1660, 1753, 1807, 1946, 2007, 2046, 2195, 2366, 2435, 2647, 2722, 2726, 2844, 2976, 3097, 3160])
SHARED_RECIPE_ICON_ID = 23   # Recipe for Cat Paws Flask (representative)
SHARED_NPC_ICON_ID = 1      # first NPC id in the shared set


def item_icon_path(item_id):
    """Path to Items/<item_id>.png, or None if missing / invalid id.

    Recipes and NPCs share one PNG each on disk:
      - every id in SHARED_RECIPE_ITEM_IDS → only Items/23.png
      - every id in SHARED_NPC_ITEM_IDS    → only Items/1.png
    Lookup never opens any other recipe/NPC id file.
    """
    if item_id is None:
        return None
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return None
    if iid in SHARED_RECIPE_ITEM_IDS:
        iid = SHARED_RECIPE_ICON_ID
    elif iid in SHARED_NPC_ITEM_IDS:
        iid = SHARED_NPC_ICON_ID
    path = os.path.join(icons_items_dir(), "%d.png" % iid)
    return path if os.path.isfile(path) else None


def elemental_type_from_description(description):
    """Return elemental icon basename (e.g. 'Fire.png') or None."""
    if not description:
        return None
    low = str(description).lower()
    for needle, icon_name in ELEMENT_FROM_DESCRIPTION:
        if needle in low:
            return icon_name
    return None


def elemental_icon_path(description):
    """Full path to Elemental/<Type>.png for a description, or None."""
    name = elemental_type_from_description(description)
    if not name:
        return None
    path = os.path.join(icons_elemental_dir(), name)
    return path if os.path.isfile(path) else None


# Bump when extraction keeps new folders, so existing installs re-download.
ICONS_LAYOUT = 2

# Island name -> file in icons/Worlds/
WORLD_ICONS = {
    "Field of Balance": "Cherry Blossom",
    "Vacant Hollow Island": "Hollow Lands",
    "Squire's Knoll": "Grassland",
    "Port of Caul": "Grassland",
    "Plains of Passage": "Grassland",
    "Dusty Junction": "Dry Desert",
    "Callum's Claim": "Dry Desert",
    "Fort Finch": "Fort Finch",
    "Shrieking Sands": "Oasis Desert",
    "Garnet Peaks": "Fairy Forest",
    "Autumn Springs": "Fairy Forest",
    "Orson Orchards": "Fairy Forest",
    "Worm Pit": "Toxic",
    "Brackenburg": "Toxic",
    "Ghostlight Mire": "Toxic",
    "Addermoor": "Toxic",
    "Landlubber's Leap": "Landlubbers Leap",
    "Hintertown": "Hintertown",
    "Witchwater": "Swamp",
    "Morello Marshes": "Swamp",
    "Joren's Outpost": "Polar",
    "North Point": "Polar",
    "Mount Meridian": "Polar",
    "Angler's Wharf": "Tropical",
    "Mosakola Harbor": "Tropical",
    "Deepest Mosakola": "Tropical",
    "Broadside Bay": "Coastal",
    "Mayyan Delta": "Coastal",
    "Dragon's Lair": "Volcano",
    "The Great Scar": "Volcano",
    "Pockmark Plains": "Volcano",
    "Filia's Folly": "Volcano",
    "The Bone Wastes": "Volcano",
    "Old Hintertown": "Volcano",
    "Facetta": "Hollow Lands",
    "New Caul": "Hollow Lands",
    "Glimmerglen": "Glimmerglen",
    "Lunar Landing": "Asteroid",
    "Farpoint": "Asteroid",
    "Starspires": "Asteroid",
    "World's End": "Asteroid",
    "The Gate": "Asteroid",
    "Sea of Stalks": "Red Planet",
    "Great Frontier": "Red Planet",
    "Pillars of Parun": "Crystal",
    "The Motherlode": "Crystal",
    "Portal Knight's Sanctuary": "Portal Knight's Sanctuary",
    "Tombs of the Order": "Haunted",
    "Morteheim Guildhall": "Haunted",
    "All Hallows' Land": "Halloween Islands",
    "Winter Wonder Mountains": "Winter Magic",
    "Peach Tree Fields": "Cherry Blossom",
    "Fields of Balance": "Cherry Blossom",
    "Mountain Temple": "Bamboo Forest",
    "Tomb of C'Thiris": "Badlands",
    "Ancient Lair": "Boss",
    "Ancient Glacier": "Boss",
    "Ancient Refuge": "Boss",
    "Kolemis Temple": "Grove",
    "Isle of Toblis": "Grove",
    "Rainbow Island": "Rainbow",
    "Farran-Enore": "Farran-Enore",
    "Raven's Den": "Lunar Elf",
    "Low Rift Landing": "Lunar Elf",
    "Middle Rift Mantle": "Lunar Elf",
    "High Rift Haven": "Lunar Elf",
    "Vacant Lunar Elf Island": "Lunar Elf",
    "Low Rift": "Rifts",
    "Middle Rift": "Rifts",
    "High Rift": "Rifts",
    "Stoutheart Landing": "Stoutheart Landing",
    "Bitter Root Battlefield": "Relic Defence",
    "Fallentown Square": "Relic Defence",
    "Temple Mines": "Relic Defence",
    "Vacant Lunar Furfolk Island": "Lunar Furfolk",
    "Vacant Grassland Island": "Grassland",
    "Vacant Forest Island": "Forest",
    "Vacant Dry Desert Island": "Dry Desert",
    "Vacant Oasis Desert Island": "Oasis Desert",
    "Vacant Fairy Forest Island": "Fairy Forest",
    "Vacant Toxic Island": "Toxic",
    "Vacant Swamp Island": "Swamp",
    "Vacant Coastal Island": "Coastal",
    "Vacant Tropical Island": "Tropical",
    "Vacant Polar Island": "Polar",
    "Vacant Crystal Island": "Crystal",
    "Vacant Hollow Lands Island": "Hollow Lands",
    "Vacant Volcano Island": "Volcano",
    "Vacant Red Planet Island": "Red Planet",
    "Vacant Asteroid Island": "Asteroid",
}

ITEM_TALENT_NAMES = (
    "Absorber", "Adaption", "Aggressor", "Alchemist", "Boiling Blood",
    "Brewery", "Cold Hearted", "Cursed", "Dark Signal", "Emergency Healing",
    "Emergency Illusion", "Encore", "Entangle", "Evasionist", "Everfade",
    "Extraction", "Gold Rush", "Golden Fist", "Golden Touch", "Knockback",
    "Life Force", "Loot Boost", "Mana Strike", "Manaddict", "Many Faced",
    "Piggy Bank", "Refresh", "Rush", "Schadenfreude", "Scrap Master",
    "Speedcaster", "Spell Slinger", "Spiritualist", "Trick or Treat",
    "Volatile", "Waylay Mana", "Wispful",
)


def named_icon_path(folder, name):
    """icons/<folder>/<name>.png, ignoring case, or None."""
    d = os.path.join(icons_root(), folder)
    want = (name + ".png").lower()
    try:
        for fname in os.listdir(d):
            if fname.lower() == want:
                return os.path.join(d, fname)
    except OSError:
        pass
    return None


def world_icon_path(world_name):
    def plain(text):
        return str(text or "").lower().replace("'", "").replace("\u2019", "")

    low = plain(world_name)
    if "[creative]" in low:
        return named_icon_path("Worlds", "Blueprints")
    # longest first: "Low Rift Landing" before "Low Rift"
    for island in sorted(WORLD_ICONS, key=len, reverse=True):
        if plain(island) in low:
            return named_icon_path("Worlds", WORLD_ICONS[island])
    return None


def item_talents_in(description):
    """Item talent names mentioned in a description, in table order."""
    import re as _re
    text = str(description or "")
    found = []
    # longest first, so "Gold Rush" is not also counted as "Rush"
    for name in sorted(ITEM_TALENT_NAMES, key=len, reverse=True):
        pat = r"\b%s\b" % _re.escape(name)
        if _re.search(pat, text, _re.I):
            found.append(name)
            text = _re.sub(pat, " ", text, flags=_re.I)
    return sorted(found, key=ITEM_TALENT_NAMES.index)


def icons_talents_dir(cls=None):
    """icons/Talents or icons/Talents/<Class>."""
    root = os.path.join(icons_root(), ICONS_TALENTS_SUBDIR)
    if cls:
        return os.path.join(root, str(cls).strip().title())
    return root


def _norm_icon_key(text):
    """'Bow Specialization' / 'bow-specialization' -> 'bow_specialization'."""
    import re as _re
    return _re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def _talent_key(text):
    """Comparable talent name, from a talent or an icon file name."""
    import re as _re
    text = _re.sub(r"^\s*\d+\s*[.,]\s*", "", str(text))  # "1. ", "3,"
    key = _norm_icon_key(text).replace("_specialization", "_expert")
    # file names in the release that are spelled short
    return {"unmerciful_tid": "unmerciful_tide",
            "critical_perceptio": "critical_perception"}.get(key, key)


def _talent_icon_files(cls):
    """Every release icon under icons/Talents/<Class>/Level N/."""
    root = icons_talents_dir(cls)
    out = []
    try:
        for sub in sorted(os.listdir(root)):
            folder = os.path.join(root, sub)
            if not os.path.isdir(folder):
                continue
            out += [os.path.join(folder, n) for n in sorted(os.listdir(folder))
                    if n.lower().endswith(".png")]
    except OSError:
        pass
    return out


def talent_icon_path(cls, talent_name):
    """Path to a talent's icon, or None. Spaces, dashes, case ignored."""
    if not cls or not talent_name:
        return None
    key = _talent_key(talent_name)
    for path in _talent_icon_files(cls):
        stem = os.path.splitext(os.path.basename(path))[0]
        if _talent_key(stem) == key:
            return path
    return None


def talent_icons_available(cls=None):
    """True if at least one talent icon exists (optionally for one class)."""
    classes = [cls] if cls else TALENT_ICON_CLASSES
    return any(_talent_icon_files(c) for c in classes)


def remove_old_talent_icons(log_fn=None):
    """Delete the wiki slices that older versions put in Talents/<Class>/."""
    removed = 0
    for cls in TALENT_ICON_CLASSES:
        d = icons_talents_dir(cls)
        try:
            for name in os.listdir(d):
                path = os.path.join(d, name)
                if name.lower().endswith(".png") and os.path.isfile(path):
                    os.remove(path)
                    removed += 1
        except OSError:
            pass
    if removed and log_fn:
        log_fn("Removed %d old wiki talent icon(s)." % removed)
    return removed


def item_id_for_rec(rec):
    """item_id from an item_table row (preferred for icon lookup)."""
    if not isinstance(rec, dict):
        return None
    v = rec.get("item_id")
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def item_id_for_crc(crc):
    """Resolve item_id from a save II / hash via the item table."""
    rec = item_record_for_crc(crc) if crc is not None else None
    return item_id_for_rec(rec)


def load_icon_photo(path, size=48, master=None):
    """Load a PNG as tk.PhotoImage, scaled to fit size×size without stretch.

    Aspect ratio is preserved; transparent padding centres the image in a
    square canvas (talent strips are wide, item icons are square).
    Returns None if path missing or load fails. Caches by (path, size).
    Caller must keep a reference (e.g. on a widget) or the image is GC'd.
    """
    if not path or not os.path.isfile(path):
        return None
    key = (os.path.abspath(path), int(size))
    cached = _ICON_PHOTO_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        from PIL import Image, ImageTk
        im = Image.open(path).convert("RGBA")
        if size and (im.width != size or im.height != size):
            # Fit inside size×size, keep aspect, centre on transparent pad
            im.thumbnail((size, size), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            canvas.paste(
                im,
                ((size - im.width) // 2, (size - im.height) // 2),
                im)
            im = canvas
        photo = ImageTk.PhotoImage(im, master=master)
    except Exception:
        try:
            # Fallback: raw PhotoImage (no resize; needs system PNG support)
            photo = tk.PhotoImage(file=path, master=master)
            if size and photo.width() > 0:
                factor = max(1, photo.width() // size)
                if factor > 1:
                    photo = photo.subsample(factor, factor)
        except Exception:
            return None
    _ICON_PHOTO_CACHE[key] = photo
    return photo


def icon_photo_for_crc(crc, size=28, master=None):
    """Item icon PhotoImage for a save II / item hash, or None."""
    if crc is None:
        return None
    iid = item_id_for_crc(crc)
    path = item_icon_path(iid)
    return load_icon_photo(path, size=size, master=master)



def icons_meta_path():
    return os.path.join(icons_root(), ICONS_META_FILE)


def load_icons_meta():
    path = icons_meta_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def save_icons_meta(meta):
    try:
        os.makedirs(icons_root(), exist_ok=True)
        with open(icons_meta_path(), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2, sort_keys=True)
    except Exception:
        pass


def resolve_icons_release(log_fn=None):
    """Query GitHub Releases for the newest icons.zip asset.

    Prefers the dedicated tag "icons" when that release still has the
    asset; otherwise uses the newest release that includes icons.zip.
    Falls back to the hardcoded ICONS_ZIP_URL offline.

    Returns dict: url, tag, name, size, updated_at, asset_id, source
    """
    def _log(msg):
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    try:
        import urllib.request
        req = urllib.request.Request(
            ICONS_RELEASES_API + "?per_page=20",
            headers={
                "User-Agent": "pk_save_editor/1.0",
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
        releases = json.loads(raw.decode("utf-8"))
        if not isinstance(releases, list):
            raise ValueError("unexpected releases payload")

        def asset_from(rel):
            for a in (rel.get("assets") or []):
                if (a.get("name") or "").lower() == ICONS_ASSET_NAME.lower():
                    return a
            return None

        preferred = None
        newest = None
        for rel in releases:
            asset = asset_from(rel)
            if not asset:
                continue
            entry = {
                "url": asset.get("browser_download_url") or ICONS_ZIP_URL,
                "tag": rel.get("tag_name") or "",
                "name": asset.get("name") or ICONS_ASSET_NAME,
                "size": int(asset.get("size") or 0),
                "updated_at": (asset.get("updated_at")
                               or rel.get("published_at") or ""),
                "asset_id": asset.get("id"),
                "source": "github-api",
            }
            if entry["tag"] == ICONS_RELEASE_TAG and preferred is None:
                preferred = entry
            if newest is None:
                newest = entry
        chosen = preferred or newest
        if chosen:
            _log("Icons release: tag=%s updated=%s size=%s"
                 % (chosen["tag"], chosen["updated_at"], chosen["size"]))
            return chosen
        _log("No icons.zip in recent releases; using fallback URL")
    except Exception as ex:
        _log("Icons release check failed (%s); using fallback URL" % ex)

    return {
        "url": ICONS_ZIP_URL,
        "tag": ICONS_RELEASE_TAG,
        "name": ICONS_ASSET_NAME,
        "size": 0,
        "updated_at": "",
        "asset_id": None,
        "source": "fallback",
    }


def icons_need_update(remote_meta, log_fn=None):
    """True if local icons are missing or older than remote_meta."""
    if not icons_available():
        return True
    local = load_icons_meta()
    if not local or local.get("layout") != ICONS_LAYOUT:
        return True
    rid = remote_meta.get("asset_id")
    lid = local.get("asset_id")
    if rid is not None and lid is not None and rid == lid:
        return False
    if (remote_meta.get("updated_at")
            and remote_meta.get("updated_at") == local.get("updated_at")
            and remote_meta.get("size")
            and remote_meta.get("size") == local.get("size")):
        return False
    if (remote_meta.get("tag")
            and remote_meta.get("tag") == local.get("tag")
            and remote_meta.get("size")
            and remote_meta.get("size") == local.get("size")
            and not remote_meta.get("updated_at")):
        return False
    return True



def cleanup_unneeded_icons(log_fn=None):
    """Delete recipe/NPC duplicate PNGs and the cached icons.zip.

    Recipes all use Items/23.png; NPCs all use Items/1.png. Any other id
    in SHARED_RECIPE_ITEM_IDS / SHARED_NPC_ITEM_IDS is removed from disk.
    The full icons.zip (~110 MB) is also deleted after a successful extract
    so it does not sit next to the script forever.
    """
    def _log(msg):
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    items = icons_items_dir()
    removed = 0
    freed = 0
    if os.path.isdir(items):
        victims = set()
        for iid in SHARED_RECIPE_ITEM_IDS:
            if iid != SHARED_RECIPE_ICON_ID:
                victims.add(iid)
        for iid in SHARED_NPC_ITEM_IDS:
            if iid != SHARED_NPC_ICON_ID:
                victims.add(iid)
        for iid in victims:
            path = os.path.join(items, "%d.png" % iid)
            if not os.path.isfile(path):
                continue
            try:
                freed += os.path.getsize(path)
                os.remove(path)
                removed += 1
            except OSError:
                pass
    zip_path = _here("icons.zip")
    zip_removed = False
    if os.path.isfile(zip_path):
        try:
            freed += os.path.getsize(zip_path)
            os.remove(zip_path)
            zip_removed = True
        except OSError:
            pass
    # also drop a leftover .download temp
    tmp = zip_path + ".download"
    if os.path.isfile(tmp):
        try:
            freed += os.path.getsize(tmp)
            os.remove(tmp)
        except OSError:
            pass
    if removed or zip_removed:
        _log("Cleaned unneeded icons: removed %d shared recipe/NPC PNG(s)%s "
             "(~%.1f MB freed)"
             % (removed,
                ", deleted icons.zip" if zip_removed else "",
                freed / (1024.0 * 1024.0)))
    return removed, freed


def fetch_icons_zip(force=False, log_fn=None, progress_fn=None):
    """Download icons.zip from the latest GitHub release and extract.

    Checks GitHub Releases for icons.zip (prefers tag "icons"). If local
    icons match the remote asset (id / updated_at), skips download unless
    force=True.

    Returns (icons_root_path, status) with status in
    'cached' | 'downloaded' | 'up_to_date' | 'failed'.
    """
    def _log(msg):
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    root = icons_root()
    items = icons_items_dir()
    remote = resolve_icons_release(log_fn=log_fn)

    if icons_available() and not force:
        if not icons_need_update(remote, log_fn=log_fn):
            _log("Item icons up to date (%s, tag=%s): %s"
                 % (remote.get("updated_at") or "local",
                    remote.get("tag"), items))
            cleanup_unneeded_icons(log_fn=log_fn)
            return root, "up_to_date"
        _log("Newer icons release available (tag=%s, updated=%s) — updating…"
             % (remote.get("tag"), remote.get("updated_at")))

    zip_path = _here("icons.zip")
    try:
        import urllib.request
        url = remote.get("url") or ICONS_ZIP_URL
        _log("Downloading icons.zip from %s (tag=%s)…"
             % (url, remote.get("tag")))
        if progress_fn:
            try:
                progress_fn("Downloading icons.zip (≈110 MB, tag %s)…"
                            % (remote.get("tag") or "?"))
            except Exception:
                pass
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "pk_save_editor/1.0"},
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = resp.read()
        if not data or len(data) < 1000:
            raise ValueError("empty or tiny response (%s bytes)" % len(data or b""))
        if data[:2] != b"PK":
            raise ValueError("response is not a ZIP archive")
        tmp = zip_path + ".download"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, zip_path)
        _log("Downloaded icons.zip (%d bytes)" % len(data))
        if not remote.get("size"):
            remote = dict(remote)
            remote["size"] = len(data)
    except Exception as ex:
        _log("Icons download failed: %s" % ex)
        if icons_available():
            return root, "cached"
        return root, "failed"

    try:
        import zipfile
        if progress_fn:
            try:
                progress_fn("Extracting icons…")
            except Exception:
                pass
        # Extract into script dir; zip already has Items/ and Elemental/
        # under the top-level paths used by the release.
        os.makedirs(root, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            # Support both zip layouts:
            #   legacy:  Items/N.png, Elemental/*.png, Talents/...
            #   current: icons/N.png, icons/Elemental/*.png, icons/Talents/...
            # On disk we always normalize to icons/Items|Elemental|Talents.
            # Recipes share 23.png; NPCs share 1.png — skip other shared ids.
            skipped_shared = 0
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                if name.endswith("/") or ".." in name.split("/"):
                    continue
                parts = [p for p in name.split("/") if p]
                if not parts:
                    continue
                base = parts[-1]
                rel = None

                # Elemental (any depth)
                if "Elemental" in parts:
                    idx = parts.index("Elemental")
                    rel = "/".join(parts[idx:])
                # Worlds / Item Talents (any depth)
                elif "Worlds" in parts or "Item Talents" in parts:
                    idx = parts.index("Worlds" if "Worlds" in parts
                                      else "Item Talents")
                    rel = "/".join(parts[idx:])
                # Talents (any depth)
                elif "Talents" in parts:
                    idx = parts.index("Talents")
                    rel = "/".join(parts[idx:])
                # Explicit Items/ folder (legacy zip)
                elif "Items" in parts:
                    idx = parts.index("Items")
                    rest = parts[idx + 1:]
                    if not rest:
                        continue
                    leaf = rest[-1]
                    if leaf.endswith(".png"):
                        try:
                            iid = int(leaf[:-4])
                        except ValueError:
                            iid = None
                        if iid is not None:
                            if (iid in SHARED_RECIPE_ITEM_IDS
                                    and iid != SHARED_RECIPE_ICON_ID):
                                skipped_shared += 1
                                continue
                            if (iid in SHARED_NPC_ITEM_IDS
                                    and iid != SHARED_NPC_ICON_ID):
                                skipped_shared += 1
                                continue
                    rel = "Items/" + "/".join(rest)
                # Current release: icons/<id>.png (flat under icons/)
                elif base.endswith(".png"):
                    try:
                        iid = int(base[:-4])
                    except ValueError:
                        iid = None
                    if iid is not None:
                        if (iid in SHARED_RECIPE_ITEM_IDS
                                and iid != SHARED_RECIPE_ICON_ID):
                            skipped_shared += 1
                            continue
                        if (iid in SHARED_NPC_ITEM_IDS
                                and iid != SHARED_NPC_ICON_ID):
                            skipped_shared += 1
                            continue
                        rel = "Items/%d.png" % iid

                if not rel:
                    continue
                dest = os.path.join(root, rel)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        invalidate_icons_cache()
        # Drop shared recipe/NPC duplicates left from older extracts, and
        # delete the ~110 MB icons.zip cache — lookup only needs 23.png /
        # 1.png for those groups.
        cleanup_unneeded_icons(log_fn=log_fn)
        invalidate_icons_cache()
        n_items = 0
        if os.path.isdir(items):
            n_items = sum(1 for f in os.listdir(items) if f.endswith(".png"))
        _log("Extracted icons: %d item PNGs under %s "
             "(skipped %d shared recipe/NPC duplicates during extract — "
             "recipes use 23.png, NPCs use 1.png; icons.zip removed)"
             % (n_items, items, skipped_shared))
        save_icons_meta({
            "tag": remote.get("tag"),
            "name": remote.get("name"),
            "size": remote.get("size"),
            "updated_at": remote.get("updated_at"),
            "asset_id": remote.get("asset_id"),
            "url": remote.get("url"),
            "source": remote.get("source"),
            "item_pngs": n_items,
            "layout": ICONS_LAYOUT,
        })
        return root, "downloaded"
    except Exception as ex:
        _log("Icons extract failed: %s" % ex)
        if icons_available():
            return root, "cached"
        return root, "failed"


def ensure_icons(force=False, log_fn=None, progress_fn=None):
    """Ensure icons/ is populated (download+extract if needed)."""
    return fetch_icons_zip(force=force, log_fn=log_fn, progress_fn=progress_fn)


# Race / class CRCs confirmed against CharacterSetup.raceCRC / classCRC.
RACE_NAMES = {
    3491209201: "Elf",
    2958828689: "Human",
    2533362399: "Furfolk",
}
CLASS_NAMES = {
    1360421256: "Ranger",
    3531629805: "Warrior",
    978865954: "Mage",
    866883432: "Rogue",
    2313804472: "Druid",
}
RACE_BY_NAME = {v: k for k, v in RACE_NAMES.items()}
# effectPackageIndex often tracks race (Human/Furfolk≈4, Elf≈5)
RACE_EFFECT_PACKAGE = {
    2958828689: 4,  # Human
    3491209201: 5,  # Elf
    2533362399: 4,  # Furfolk (same band as Human in samples)
}
CLASS_BY_NAME = {v: k for k, v in CLASS_NAMES.items()}

# Custom saves hosted on the project GitHub (World Files folder).
# download_url uses raw.githubusercontent.com
GITHUB_CUSTOM_SAVES = [
    # (label, relative path under World Files/, suggested local filename)
    ("CookiestMonster All Items World",
     "CookiestMonster All Items World", "0400000000000F01"),
    ("Large Flat World",
     "Large Flat World", "0400000000000F02"),
    ("Normal Flat World",
     "Normal Flat World", "0400000000000F03"),
    ("No spawnpoint one block",
     "No spawnpoint one block", "0400000000000F04"),
    ("Only All Armor and Vanity World 04",
     "Only All Armor and Vanity World 04", "0400000000000F05"),
    ("Only Weapons World 04",
     "Only Weapons World 04", "0400000000000F06"),
    ("RANDOM GAMMA BOY All Items World",
     "RANDOM GAMMA BOY All Items World", "0400000000000F07"),
    # Universes — install into slots 0..3 (filename 03………N)
    ("100% Large Universe",
     "Large Universe 031", "0300000000000001"),
    ("100% Normal Universe",
     "Normal Universe 030", "0300000000000000"),
    # Multi-character pack — installed per-slot via Characters tab
    ("Modded Characters (all 10 slots)",
     "01 Modded Characters", "0100000000000000"),
]
GITHUB_WORLDS_BASE = (
    "https://raw.githubusercontent.com/CookiestMonster/"
    "Portal-Knights-Save-Editor/main/World%20Files/"
)



def character_class_name(nodes):
    """Best-effort class name from CharacterSetup.customization.classCRC."""
    # Prefer the nested CharacterSetup path over any other classCRC
    best = None
    for n in _walk(nodes):
        if n.get("key") != "classCRC" or n.get("children") is not None:
            continue
        try:
            crc = int(n.get("value")) & 0xFFFFFFFF
        except (TypeError, ValueError):
            continue
        name = CLASS_NAMES.get(crc)
        if not name:
            continue
        path = str(n.get("path") or "")
        if "CharacterSetup" in path or "customization" in path:
            return name
        if best is None:
            best = name
    return best or ""


GENDER_NAMES = {0: "Male", 1: "Female"}
GENDER_BY_NAME = {"Male": 0, "Female": 1}

# customization.modelIds bytes 0-3: the gender-linked half of the 8-byte
# model selector. Confirmed by diffing matched Male/Female character
# pairs across two races (Human, Elf): this 4-byte prefix was
# byte-identical for every male sample tested and byte-identical (but
# different) for every female sample tested, and did not vary with
# race. Bytes 4-7 (hair/race) are independent and must be left alone by
# a gender change - see _apply_gender_change.
GENDER_MODEL_PREFIX = {
    0: bytes.fromhex("41022734"),  # Male
    1: bytes.fromhex("91029365"),  # Female
}

# PlayerCustomizationSelectorCRCs.modelCRCs, viewed as eight 4-byte
# chunks, mirrors the same 8-byte modelIds selection as CRC hashes
# instead of raw index bytes. Chunks 0, 2 and 3 (0-based) were confirmed
# to move with gender the same way modelIds bytes 0-3 do; the rest do
# not. There's no known universal constant for these CRC chunks (unlike
# the modelIds prefix above), so a gender change always sources them
# from a real donor character rather than a hardcoded guess.
GENDER_SELECTOR_CHUNKS = (0, 2, 3)


def _model_prefix_gender(modelids_bytes):
    """Best-effort gender (0/1) from a modelIds blob's first 4 bytes.

    Returns None if the prefix matches neither confirmed pattern - that
    does happen on real characters (a body/face preset outside the
    sample this was confirmed against), so callers must treat None as
    genuinely unknown rather than assuming male.
    """
    if not modelids_bytes or len(modelids_bytes) < 4:
        return None
    prefix = bytes(modelids_bytes[:4])
    for g, pat in GENDER_MODEL_PREFIX.items():
        if prefix == pat:
            return g
    return None

# Category groups offered by each placement picker. Ring and Capes are
# not class- or panel-specific in game - the same item works in either
# the Armor or Vanity copy of that slot - so both the Armor and Vanity
# pickers include them.
ARMOR_CATEGORIES = ["Warrior Armor", "Archer Armor", "Mage Armor",
                     "Rogue Armor", "Druid Armor", "Other Armor"]
CAPE_CATEGORIES = ["Capes"]
RING_CATEGORIES = ["Ring"]
VANITY_CATEGORIES = ["Vanity", "Vanity DLC"]
PET_CATEGORIES = ["Pets"]
MOUNT_CATEGORIES = ["Mounts"]
RECIPE_CATEGORIES = ["Recipes"]

# Per Armor/Vanity slot index (0-6, see EQUIP_SLOT_NAMES): which
# categories that slot's picker searches by default. Slot 6 (Extra Head)
# is cosmetic-only in both arrays - confirmed against this save's IEQ[6].
SLOT_DEFAULT_CATEGORIES = {
    0: ARMOR_CATEGORIES, 1: ARMOR_CATEGORIES,
    2: ARMOR_CATEGORIES, 3: ARMOR_CATEGORIES,
    4: CAPE_CATEGORIES, 5: RING_CATEGORIES,
    6: VANITY_CATEGORIES,
}


    # keep _ITEM_TABLE_PATH so we rewrite the same file


def _item_table_write_report(path, crc, name):
    """Human-readable proof a JSON write landed on disk."""
    try:
        mtime = os.path.getmtime(path)
        import time as _time
        mt = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(mtime))
        sz = os.path.getsize(path)
    except Exception as ex:
        return "Wrote %s\n(could not stat: %s)" % (path, ex)
    return (
        "ITEM TABLE JSON UPDATED (not the save file)\n\n"
        "File:\n  %s\n\n"
        "Modified: %s\nSize: %d bytes\n\n"
        "0x%08X = %s\n\n"
        "A stamp file was also written next to it:\n"
        "  pk_item_table_last_write.txt"
        % (path, mt, sz, crc, name)
    )


def update_item_table_entry(crc, name=None, category=None,
                            confidence="exact", table_index=None,
                            log_fn=None):
    """Correct name/category for a hash in item_table.json.

    Returns the absolute path written. Progress goes to log_fn when given.
    """
    global _ITEM_TABLE_PATH
    lines = []

    def L(msg):
        lines.append(msg)
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    try:
        crc = _as_u32(crc)
        L("=== update_item_table_entry ===")
        L("__file__ = %s" % globals().get("__file__", "?"))
        L("script dir = %s" % os.path.dirname(os.path.abspath(
            globals().get("__file__", ".") or ".")))
        L("cwd = %s" % os.getcwd())
        L("crc arg raw processed = %s" % (None if crc is None
                                          else "0x%08X (%d)" % (crc, crc)))
        L("name=%r category=%r confidence=%r" % (name, category, confidence))
        if crc is None:
            raise ValueError("No item hash to update (II is empty/null)")
        name = (str(name).strip() if name is not None else None)
        if name is not None and not name:
            raise ValueError("Name is empty")

        item_table()
        path = item_table_path()
        L("item_table_path() = %s" % path)
        L("exists before = %s" % os.path.isfile(path))
        if os.path.isfile(path):
            st = os.stat(path)
            L("size before = %d  mtime before = %s" % (
                st.st_size, __import__("time").ctime(st.st_mtime)))

        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            raise ValueError("Cannot read %s: %s" % (path, exc))
        if not isinstance(data, list):
            raise ValueError("item_table.json is not a list (got %s)"
                             % type(data).__name__)
        if not data:
            raise ValueError("item_table.json is empty at %s" % path)
        L("rows loaded = %d" % len(data))

        want_idx = None
        if table_index is not None:
            try:
                want_idx = int(table_index)
            except (TypeError, ValueError):
                want_idx = None

        target = None
        how = None
        if name is not None:
            for rec in data:
                names = rec.get("name") or ""
                if not isinstance(names, list):
                    names = [names]
                if name.lower() not in [_s(n).strip().lower() for n in names]:
                    continue
                target = rec
                how = "matched existing name row (hash was %r)" % rec.get("hash")
                break
        if target is None:
            for rec in data:
                if _as_u32(rec.get("hash")) != crc:
                    continue
                if want_idx is not None and _table_index_of(rec) != want_idx:
                    continue
                target = rec
                how = "matched existing hash row name=%r" % rec.get("name")
                break
        if target is None:
            if name is None:
                raise ValueError("No table row for hash 0x%08X" % crc)
            idxs = [i for i in (_table_index_of(r) for r in data)
                    if i is not None]
            new_idx = (max(idxs) + 1) if idxs else len(data)
            target = {
                "table_index": new_idx,
                "hash": crc,
                "hash_hex": "%08x" % crc,
                "price": 0,
                "flag1": 0,
                "flag2": 0,
                "name": name,
                "category": (str(category).strip() if category else None),
                "description": "",
                "item_id": None,
                "max_stack": 1,
                "stackable": False,
                "confidence": confidence or "exact",
            }
            data.append(target)
            how = "appended new row table_index=%d" % new_idx
        L("target: %s" % how)

        old_name = target.get("name")
        if name is not None:
            # keep a list of spellings if the new name is one of them
            if not (isinstance(old_name, list) and name in old_name):
                target["name"] = name
        if category is not None:
            target["category"] = str(category).strip() or None
        if confidence is not None:
            target["confidence"] = confidence
        target["hash"] = crc
        target["hash_hex"] = "%08x" % crc
        L("target name %r -> %r  hash=0x%08X" % (old_name, target.get("name"), crc))

        cleared = 0
        for rec in data:
            if rec is target:
                continue
            if _as_u32(rec.get("hash")) == crc:
                L("clearing hash from other row name=%r idx=%s" % (
                    rec.get("name"), _table_index_of(rec)))
                rec["hash"] = None
                rec["hash_hex"] = None
                cleared += 1
        L("cleared other rows = %d" % cleared)

        tmp = path + ".tmp"
        L("writing tmp = %s" % tmp)
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            tmp_size = os.path.getsize(tmp)
            L("tmp size = %d" % tmp_size)
            os.replace(tmp, path)
            L("os.replace OK")
        except Exception as exc:
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:
                pass
            L("WRITE FAILED: %s: %s" % (type(exc).__name__, exc))
            raise ValueError("Cannot write %s: %s" % (path, exc))

        if not os.path.isfile(path):
            raise ValueError("After replace, file missing: %s" % path)
        st = os.stat(path)
        L("size after = %d  mtime after = %s" % (
            st.st_size, __import__("time").ctime(st.st_mtime)))

        _ITEM_TABLE_PATH = os.path.abspath(path)
        invalidate_item_cache()
        check = item_record_for_crc(crc)
        L("lookup after reload: name=%r hash=%r" % (
            (check or {}).get("name"), (check or {}).get("hash")))
        if not check or (name and name.lower() not in search_name(check)):
            raise ValueError(
                "Write appeared to succeed but lookup still wrong for 0x%08X "
                "(got %r). File: %s"
                % (crc, (check or {}).get("name"), path))

        L("SUCCESS")
        # Log trail stays in the app Log panel only (no sidecar files).
        if log_fn:
            for line in lines:
                try:
                    log_fn(line)
                except Exception:
                    pass
        return _ITEM_TABLE_PATH
    except Exception:
        # Re-raise after optional log; L() already captured context
        if log_fn:
            for line in lines:
                try:
                    log_fn(line)
                except Exception:
                    pass
        raise


def parse_item_description(desc):
    """Split the jammed item-table description into defence/damage + affixes.

    Example source text:
      'Defence 53 +12% Mining Damage Workbench II 6x Copper Bar Class - None'
      'Damage 40 Type Phys …'

    Returns dict with keys:
      defence, damage (int|None), affixes, notes, raw
    """
    raw = (desc or "").strip()
    out = {"defence": None, "damage": None, "affixes": [], "notes": [],
           "raw": raw}
    if not raw:
        return out

    text = raw
    # Defence 53 / Defence None
    m = re.match(r"^Defence\s+(None|\d+)\s*", text, re.I)
    if m:
        out["defence"] = None if m.group(1).lower() == "none" else int(m.group(1))
        text = text[m.end():]
    # Damage 40 (weapons often lead with this)
    m = re.match(r"^Damage\s+(\d+)\s*", text, re.I)
    if m:
        out["damage"] = int(m.group(1))
        text = text[m.end():]
    else:
        # Sometimes buried: "Damage 40 Type Phys"
        m = re.search(r"\bDamage\s+(\d+)\b", text, re.I)
        if m:
            out["damage"] = int(m.group(1))

    # Pull class requirement off the end
    cm = re.search(r"\s*Class\s*-\s*(\S+)\s*$", text, re.I)
    if cm:
        cls = cm.group(1)
        if cls.lower() != "none":
            out["notes"].append("Class %s" % cls)
        text = text[:cm.start()]

    text = re.sub(r"\s*Class\s*-\s*None\b", " ", text, flags=re.I)

    # Affixes: +N% Name / +N Name (greedy name until next + or end)
    for am in re.finditer(
            r"\+(\d+%?)\s+([A-Za-z][A-Za-z0-9/' \-]*?)"
            r"(?=\s*\+\d|\s*Found\s|\s*Dropped\s|\s*Workbench|\s*Requirements|\s*$)",
            text):
        out["affixes"].append("+%s %s" % (am.group(1), am.group(2).strip()))

    # Leftover source / craft notes
    leftover = text
    for a in out["affixes"]:
        leftover = leftover.replace(a, " ", 1)
    leftover = re.sub(r"\s+", " ", leftover).strip(" -")
    if leftover:
        # split common noise phrases into notes
        for part in re.split(r"\s{2,}|\s+(?=Found |\s*Dropped |\s*Workbench |\s*Requirements )", leftover):
            part = part.strip(" -")
            if part and part not in out["affixes"]:
                out["notes"].append(part)

    return out


def item_stats_for_crc(crc):
    """Parsed combat stats from the item table description, if any."""
    rec = item_record_for_crc(crc)
    if not rec:
        return None, parse_item_description("")
    return rec, parse_item_description(rec.get("description") or "")


# Stack cap
#
# SC is a uint16 (BSON type 0x18), so 65535 is the hard encodable
# ceiling - but it is not the real cap for any given item. The table's
# per-item max_stack (observed in-game caps: 10/16/20/32/50/99/...) is
# what "max stacks" should actually fill to; a flat 65535 just produces
# a stack the game clamps back down on load. DEFAULT_MAX_STACK is only
# the fallback for a hash the table doesn't cover.
DEFAULT_MAX_STACK = 999


def item_max_stack(crc, default=DEFAULT_MAX_STACK):
    rec = item_record_for_crc(crc)
    if rec and rec.get("max_stack"):
        try:
            return int(rec["max_stack"])
        except (TypeError, ValueError):
            pass
    return default


def item_is_placeable(rec):
    """False for unmatched / no-category / no-hash rows.

    Rows with hash null cannot be written into a save (II needs a real
    CRC), so they must not appear in item pickers.
    """
    if rec is None:
        return False
    if rec.get("category") is None:
        return False
    if rec.get("confidence") == "unmatched":
        return False
    if _as_u32(rec.get("hash")) is None:
        return False
    return True


def item_search(query="", categories=None, limit=200):
    """Search the item table by name, category, or hash (decimal or hex).

    categories, if given, restricts results to that set of category
    strings (e.g. ARMOR_CATEGORIES). An empty query with categories set
    lists every item in those categories - used to populate a picker
    before the user types anything. Unmatched/no-category rows are
    always excluded (see item_is_placeable).
    """
    q = (query or "").strip().lower()
    out = []
    for rec in item_table():
        if not item_is_placeable(rec):
            continue
        if categories and rec.get("category") not in categories:
            continue
        if q:
            name = search_name(rec)
            cat = _s(rec.get("category")).lower()
            hh = _s(rec.get("hash_hex")).lower()
            if hh in ("null", "none", "nan", "inf"):
                hh = ""
            if q not in name and q not in cat and \
                    q != str(rec.get("hash") or "") and \
                    q != hh and q != hh.lstrip("0"):
                continue
        out.append(rec)

    def sort_key(rec):
        name = _s(rec.get("name")).lower()
        rank = 0 if name == q else (1 if q and name.startswith(q) else 2)
        # Prefer table_index 0 when several rows share a hash/name
        ti = _table_index_of(rec)
        ti_key = 0 if ti == 0 else (1 if ti is None else 2, ti or 0)
        return (rank, rec.get("category") or "", name, ti_key)
    out.sort(key=sort_key)
    return out[:limit]


# ----------------------------------------------------------------------
# Inventory / character navigation helpers for the multi-tab editor
# ----------------------------------------------------------------------

def _walk(nodes):
    """Yield every node in a tree depth-first.

    Accepts either a list of node dicts (the usual bson_parse root) or a
    single node dict (e.g. a component returned by find_component). A bare
    dict must not be iterated as a sequence of keys - that produced the
    TypeError: string indices must be integers when opening Character Editor.
    """
    if nodes is None:
        return
    if isinstance(nodes, dict):
        yield nodes
        children = nodes.get("children")
        if children:
            yield from _walk(children)
        return
    for n in nodes:
        if not isinstance(n, dict):
            continue
        yield n
        if n.get("children"):
            yield from _walk(n["children"])


def find_named_array(nodes, array_key):
    """Return the array node whose key is array_key, or None.

    When several copies exist (Player Inventory AV/CV mirrors, Server
    Inventory, etc.), prefer the first match in walk order. Callers that
    need the "best" filled bag should use find_normal_bag_array().
    """
    for n in _walk(nodes):
        if n.get("key") == array_key and n.get("children") is not None:
            return n
    return None


def _collect_named_arrays(root, array_key):
    """All array nodes named array_key under root (walk order)."""
    out = []
    if root is None:
        return out
    seen = set()
    for n in _walk(root):
        if n.get("key") != array_key or n.get("children") is None:
            continue
        if id(n) in seen:
            continue
        seen.add(id(n))
        out.append(n)
    return out


def _array_has_real_stacking(arr):
    """True if any filled slot's actual stack count (SC) is > 1.

    The creative block/item bar always hands you a sample of each item
    at a stack of exactly 1, even for materials capped much higher (a
    block capped at 200 still shows 1 there). A real survival hotbar or
    backpack that has genuinely picked up or crafted stackable items
    (recipes, resources, consumables) will show some slot's stack above
    1. This only needs `inventory_slot_map`/`item_entry_fields`, which
    are defined later in the file - fine, since this is only called at
    runtime after the whole module has loaded, same as every other
    early helper here that already calls them (see find_normal_bag_array
    below).
    """
    for _si, entry in inventory_slot_map(arr).items():
        f = item_entry_fields(entry)
        sc = f.get("SC")
        try:
            stack = int(sc["value"]) if sc is not None else 1
        except (TypeError, ValueError):
            stack = 1
        if stack > 1:
            return True
    return False


def find_normal_bag_array(nodes, array_key, inv_root=None):
    """Player-facing backpack/hotbar (adventure mirror under Player Inventory).

    Prefer Player Inventory / CV / {IAB,IBP} over AV. On characters that have
    used Creative mode, AV (and Server Inventory) hold the creative block bar
    while CV holds the normal adventure weapons/tools. Picking the first filled
    array under Player Inventory used to return AV and swap the two tabs.
    """
    roots = []
    if inv_root is not None:
        roots.append(inv_root)
    pl = find_component(nodes, "Player Inventory Component")
    if pl is not None and pl is not inv_root:
        roots.append(pl)
    roots.append(nodes)

    def _path_str(n):
        p = n.get("path")
        if isinstance(p, (list, tuple)):
            return "/".join(str(x) for x in p)
        return str(p or "")

    def _rank(n):
        # Lower is better. For IAB specifically, path is authoritative:
        # adventure weapons live under Player Inventory / CV / IAB;
        # creative block bar under AV or Server Inventory. Content
        # stacking is only a tie-breaker — modded bars can have SC>1
        # on either mirror and used to invert the two tabs.
        ps = _path_str(n)
        stacked = 0 if _array_has_real_stacking(n) else 1
        if array_key == "IAB":
            if "Player Inventory" in ps or "PlayerInventory" in ps:
                if "/CV" in ps or "[CV" in ps or "CV[" in ps:
                    return 0 + stacked
                if "/AV" in ps or "[AV" in ps or "AV[" in ps:
                    return 20 + stacked
                return 5 + stacked
            if "Server Inventory" in ps or "ServerInventory" in ps:
                return 30 + stacked
            return 10 + stacked
        # Backpack / other: stacking still a strong signal
        base = 0 if not stacked else 10
        if "Player Inventory" in ps or "PlayerInventory" in ps:
            if "/CV" in ps or "[CV" in ps or "CV[" in ps:
                return base + 0
            if "/AV" in ps or "[AV" in ps or "AV[" in ps:
                return base + 2
            return base + 1
        if "Server Inventory" in ps or "ServerInventory" in ps:
            return base + 5
        return base + 3

    candidates = []
    seen = set()
    for root in roots:
        for n in _collect_named_arrays(root, array_key):
            if id(n) in seen:
                continue
            seen.add(id(n))
            candidates.append(n)

    filled = [n for n in candidates if inventory_slot_map(n)]
    pool = filled if filled else candidates
    if not pool:
        return None
    pool.sort(key=_rank)
    return pool[0]


def _iab_signature(arr):
    """Sorted (si, ii) pairs for comparing inventory mirrors."""
    sig = []
    for si, entry in sorted(inventory_slot_map(arr).items()):
        f = item_entry_fields(entry)
        ii = f.get("II")
        crc = (int(ii["value"]) & 0xFFFFFFFF) if ii is not None else None
        sig.append((si, crc))
    return tuple(sig)


def find_creative_hotbar_arrays(nodes, normal_iab=None):
    """All IAB mirrors that look like the creative block bar (not normal hotbar).

    The game keeps the creative bar in at least two places:
      - Server Inventory Component / IAB
      - Player Inventory Component / AV / IAB
    Adventure weapons live under Player Inventory / CV / IAB. Editing only one
    creative mirror is why changes appear in the editor then revert in-game.
    """
    normal_id = id(normal_iab) if normal_iab is not None else None
    normal_sig = _iab_signature(normal_iab) if normal_iab is not None else None
    out = []
    seen = set()
    for n in _collect_named_arrays(nodes, "IAB"):
        if id(n) == normal_id:
            continue
        filled = len(inventory_slot_map(n))
        if filled <= 0:
            continue
        sig = _iab_signature(n)
        if normal_sig is not None and sig == normal_sig:
            continue
        if id(n) in seen:
            continue
        seen.add(id(n))
        out.append(n)
    # Prefer fuller bars; among equals prefer Server/AV (creative mirrors).
    # A genuinely stacked slot (SC>1) proves an array is NOT the creative
    # sampler bar - see _array_has_real_stacking - so push those to the
    # back regardless of fill count or path, same signal used to pick
    # the normal array above, just inverted.
    def _cre_rank(a):
        ps = str(a.get("path") or "")
        score = -len(inventory_slot_map(a))
        if "Server Inventory" in ps:
            score -= 10
        elif "/AV" in ps or "AV[" in ps:
            score -= 5
        if _array_has_real_stacking(a):
            score += 1000
        return score
    out.sort(key=_cre_rank)
    return out


def find_creative_hotbar_array(nodes, normal_iab=None):
    """Primary creative IAB for display (fullest non-normal mirror)."""
    arrs = find_creative_hotbar_arrays(nodes, normal_iab)
    return arrs[0] if arrs else None


def find_component(nodes, component_name):
    """Return the document node for a named component, or None."""
    for n in _walk(nodes):
        if n.get("key") == component_name and n.get("children") is not None:
            return n
    return None


def _entity_position(entity_node):
    """Return (x,y,z) floats from Entity/CreationParameter/Position, or None."""
    if not entity_node or not entity_node.get("children"):
        return None
    cp = None
    for ch in entity_node["children"]:
        if ch["key"] == "CreationParameter" and ch.get("children") is not None:
            cp = ch
            break
    if cp is None:
        return None
    pos = None
    for ch in cp["children"]:
        if ch["key"] == "Position" and ch.get("children") is not None:
            pos = ch
            break
    if pos is None:
        return None
    xyz = {}
    for ch in pos["children"]:
        if ch["key"] in ("x", "y", "z") and ch.get("value") is not None:
            xyz[ch["key"]] = float(ch["value"])
    if len(xyz) == 3:
        return (xyz["x"], xyz["y"], xyz["z"])
    return None


def _entity_template_crc(entity_node):
    if not entity_node or not entity_node.get("children"):
        return None
    for ch in entity_node["children"]:
        if ch["key"] == "TemplateCRC" and ch.get("value") is not None:
            return int(ch["value"]) & 0xFFFFFFFF
    return None


def _entity_induced_template(entity_node):
    """InducedSpawnTemplate value (the actual spawned enemy group), if present.
    Spawner entities (TemplateCRC 0x4AF2B7C8) store the enemy type here -
    e.g. 0x56A5537D = green slime group, 0x8E6D2E6A = orange slime group."""
    if not entity_node or not entity_node.get("children"):
        return None
    for ch in entity_node["children"]:
        if ch["key"] == "InducedSpawnTemplate" and ch.get("value") is not None:
            return int(ch["value"]) & 0xFFFFFFFF
    return None


def _strip_spawn_group(name):
    """'Green Slime (spawn group)' -> 'Green Slime'; '(spawn)' -> ''."""
    s = str(name).strip()
    for suf in (" (spawn group)", "(spawn group)", " (spawn)", "(spawn)"):
        if s.endswith(suf):
            return s[: -len(suf)].rstrip()
    return s


def _is_enemy_map_marker(tcrc, entity_info=None, label=None):
    """True for enemies AND enemy spawners (red dots on the map).

    Covers: ENEMY_TEMPLATE_CRCS, InducedSpawnTemplate, the known Enemy
    Spawner CRC 0x4AF2B7C8, and display names that start with enemy/spawner.
    """
    if tcrc is not None:
        tc = int(tcrc) & 0xFFFFFFFF
        if tc in ENEMY_TEMPLATE_CRCS or tc == 0x4AF2B7C8:
            return True
    if entity_info is not None and entity_info.get("induced") is not None:
        return True
    name = (label or "")
    if not name and tcrc is not None:
        name = template_label(int(tcrc) & 0xFFFFFFFF) or ""
    low = name.lower()
    if low.startswith("enemy") or "spawner" in low or "(spawn)" in low:
        return True
    return False


def _entity_display_name(entity_node, template_crc=None):
    """Best display name for an entity.

    * Enemy Spawner entities (TemplateCRC 0x4AF2B7C8) get a combined label:
      'Enemy Spawner (Green Slime)' using their InducedSpawnTemplate name.
    * Any other entity with an InducedSpawnTemplate shows that entry's name
      (the enemy it spawns), so 'Slime Silmey' style internals never leak.
    * Otherwise the TemplateCRC name from pk_templates.json.
    """
    if template_crc is None:
        template_crc = _entity_template_crc(entity_node)
    ind = _entity_induced_template(entity_node)
    base = template_label(template_crc) if template_crc is not None else None
    if ind is not None:
        nm = template_label(ind)
        if nm and not nm.startswith("0x"):
            clean = _strip_spawn_group(nm)
            if base and (template_crc == 0x4AF2B7C8
                         or base.lower().startswith("enemy spawner")
                         or base.lower().startswith("spawner ")):
                return "%s (%s)" % (base, clean)
            return clean
    return base or "?"


def iter_entities(nodes):
    """Yield Entity document nodes under any EntityArray."""
    for n in _walk(nodes):
        if n["key"] == "EntityArray" and n.get("children") is not None:
            for ent in n["children"]:
                if ent.get("children") is not None:
                    yield ent


def extract_world_chests(nodes):
    """List chests: dicts with pos, inv arrays, entity node, item_count."""
    out = []
    for ent in iter_entities(nodes):
        inv_comp = None
        for ch in ent.get("children") or []:
            if (ch["key"] == "ComponentData" and ch.get("children") is not None):
                # Inventory may be nested under ComponentData or deeper
                inv_comp = find_component(ch["children"],
                                          "Server Inventory Component")
                if inv_comp:
                    break
            if ch["key"] == "Server Inventory Component" and ch.get("children") is not None:
                inv_comp = ch
                break
        if inv_comp is None:
            # broader search under this entity only
            for n in _walk([ent]):
                if n["key"] == "Server Inventory Component" and n.get("children") is not None:
                    inv_comp = n
                    break
        if inv_comp is None:
            continue
        invs = []
        item_count = 0
        for n in _walk([inv_comp]):
            if n["key"] in ("IBP", "IAB", "IEQ", "VEQ", "PET") and n.get("children") is not None:
                invs.append(n)
                item_count += len(inventory_slot_map(n))
        if not invs:
            continue
        out.append({
            "entity": ent,
            "pos": _entity_position(ent),
            "template": _entity_template_crc(ent),
            "invs": invs,
            "item_count": item_count,
        })
    return out



def _decode_ues_text(value):
    """Decode User Editable String payload (BSON string or binary)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        # binary field may include a trailing NUL
        if b"\x00" in raw:
            raw = raw.split(b"\x00")[0]
        return raw.decode("utf-8", "replace")
    return str(value)


def _ues_from_entity(ent):
    """Return (comp_node, text, text_node, was_edited) or (None, "", None, None)."""
    sign_comp = None
    for n in _walk([ent]):
        if n.get("key") == "User Editable String Component" and n.get("children") is not None:
            sign_comp = n
            break
    if sign_comp is None:
        return None, "", None, None
    text_node = None
    was_edited = None
    text = ""
    for ch in sign_comp.get("children") or []:
        k = ch.get("key")
        if k == "wasEdited":
            was_edited = ch.get("value")
        if k in ("string", "text", "Text", "value") and ch.get("value") is not None:
            text_node = ch
            text = _decode_ues_text(ch.get("value"))
    # Fallback: any string/binary child under the component
    if text_node is None:
        for ch in sign_comp.get("children") or []:
            if ch.get("type") in (0x02, 0x05) and ch.get("value") is not None:
                text_node = ch
                text = _decode_ues_text(ch.get("value"))
                break
    return sign_comp, text, text_node, was_edited


def extract_world_signs(nodes):
    """List sign-like entities (User Editable String Component).

    When wasEdited is False the save often stores no string — the game shows
    default text for that TemplateCRC. Those signs are still listed so you
    can find them; text may be empty until edited in-game or here.
    NPCs that also carry the component are skipped (see extract_world_npcs).
    """
    out = []
    for ent in iter_entities(nodes):
        has_npc = False
        for n in _walk([ent]):
            if n.get("key") == "NPC Control Component":
                has_npc = True
                break
        if has_npc:
            continue
        sign_comp, text, text_node, was_edited = _ues_from_entity(ent)
        if sign_comp is None:
            continue
        out.append({
            "entity": ent,
            "pos": _entity_position(ent),
            "template": _entity_template_crc(ent),
            "text": text or "",
            "text_node": text_node,
            "was_edited": was_edited,
            "component": sign_comp,
        })
    return out


def extract_world_npcs(nodes):
    """Entities with NPC Control Component: pos, template, optional custom text."""
    out = []
    for ent in iter_entities(nodes):
        has_npc = False
        for n in _walk([ent]):
            if n.get("key") == "NPC Control Component":
                has_npc = True
                break
        if not has_npc:
            continue
        _comp, text, text_node, was_edited = _ues_from_entity(ent)
        out.append({
            "entity": ent,
            "pos": _entity_position(ent),
            "template": _entity_template_crc(ent),
            "text": text or "",
            "text_node": text_node,
            "was_edited": was_edited,
        })
    return out



def extract_world_all_templates(nodes):
    """Every entity that has a TemplateCRC (props, enemies, pads, …)."""
    out = []
    for ent in iter_entities(nodes):
        tmpl = _entity_template_crc(ent)
        induced = _entity_induced_template(ent)
        if tmpl is None and induced is None:
            continue
        out.append({
            "entity": ent,
            "pos": _entity_position(ent),
            "template": int(tmpl) & 0xFFFFFFFF if tmpl is not None else None,
            "induced": int(induced) & 0xFFFFFFFF if induced is not None else None,
        })
    return out



# Fallback safe XZ range, used only when a target island's real
# width/depth can't be determined (e.g. no matching universe/ILHD found).
# Positions in real 128-size saves cluster roughly 30-100; 20-110 is
# conservative for that specific island size.
_NPC_SAFE_XZ_MIN = 20.5
_NPC_SAFE_XZ_MAX = 110.5
_NPC_GRID_SPACING = 3.0
_NPC_LAYER_DY = 4.0  # stack layers upward when the grid is full

# When real width/height/depth ARE known (from the island's ILHD header),
# inset this many blocks from each edge/ceiling rather than using the
# fixed band above. Islands are generally void/water near their bounding
# box edges, so a fixed inset scales better across 128 / 256 / non-cube
# island sizes than a fixed absolute band tuned for one size.
_NPC_EDGE_MARGIN = 20.0
_NPC_CEILING_MARGIN = 12.0


def npc_safe_xz_band(width=None, depth=None):
    """Safe (x_min, x_max, z_min, z_max) for NPC placement.

    Uses an edge inset of the island's real width/depth when both are
    known; otherwise falls back to the fixed band tuned for 128 islands.
    """
    if width and width > 2 * _NPC_EDGE_MARGIN:
        x_min, x_max = _NPC_EDGE_MARGIN, width - _NPC_EDGE_MARGIN
    else:
        x_min, x_max = _NPC_SAFE_XZ_MIN, _NPC_SAFE_XZ_MAX
    if depth and depth > 2 * _NPC_EDGE_MARGIN:
        z_min, z_max = _NPC_EDGE_MARGIN, depth - _NPC_EDGE_MARGIN
    else:
        z_min, z_max = _NPC_SAFE_XZ_MIN, _NPC_SAFE_XZ_MAX
    return x_min, x_max, z_min, z_max


def npc_max_layers(origin_y, height=None):
    """How many +Y layers fit before hitting the island's ceiling.

    Returns None (no cap) when height isn't known.
    """
    if not height:
        return None
    headroom = height - _NPC_CEILING_MARGIN - float(origin_y)
    return max(1, int(headroom // _NPC_LAYER_DY) + 1)


def _clamp_xz(x, z, x_min=_NPC_SAFE_XZ_MIN, x_max=_NPC_SAFE_XZ_MAX,
              z_min=_NPC_SAFE_XZ_MIN, z_max=_NPC_SAFE_XZ_MAX):
    return (min(x_max, max(x_min, float(x))),
            min(z_max, max(z_min, float(z))))


def _npc_grid_positions(n, origin_x, origin_y, origin_z,
                         x_min=_NPC_SAFE_XZ_MIN, x_max=_NPC_SAFE_XZ_MAX,
                         z_min=_NPC_SAFE_XZ_MIN, z_max=_NPC_SAFE_XZ_MAX,
                         max_layers=None):
    """Lay out n points with unique (x,z) — never stack two on the same cell.

    Fills a compact grid around origin inside the safe band, then +Y layers.
    If the island height caps layers before all NPCs fit, spacing is tightened
    so every index still gets a distinct XZ (game + map both collapse
    identical positions into one visible NPC).
    """
    ox, oz = _clamp_xz(origin_x, origin_z, x_min, x_max, z_min, z_max)
    oy = float(origin_y)
    x_span = max(1.0, float(x_max) - float(x_min))
    z_span = max(1.0, float(z_max) - float(z_min))
    layers = max_layers if (max_layers and max_layers > 0) else 256
    layers = max(1, int(layers))

    # Start with preferred spacing; shrink until n fits with unique XZ cells.
    spacing = float(_NPC_GRID_SPACING)
    positions = []
    for _attempt in range(12):
        max_cols = max(1, int(x_span / spacing) + 1)
        max_rows = max(1, int(z_span / spacing) + 1)
        per_layer = max_cols * max_rows
        capacity = per_layer * layers
        if capacity >= n or spacing <= 1.0:
            cols = min(max_cols, max(1, int((min(n, per_layer)) ** 0.5) + 1))
            rows = max(1, min(max_rows, (min(n, per_layer) + cols - 1) // cols))
            per_layer = cols * rows
            positions = []
            used = set()
            for i in range(n):
                layer = min(i // per_layer, layers - 1)
                rem = i % per_layer
                # If past capacity, walk unique slots with a linear probe
                if i >= per_layer * layers:
                    rem = i % (cols * rows)
                    layer = layers - 1
                col = rem % cols
                row = rem // cols
                gx = ox + (col - (cols - 1) / 2.0) * spacing
                gz = oz + (row - (rows - 1) / 2.0) * spacing
                gx, gz = _clamp_xz(gx, gz, x_min, x_max, z_min, z_max)
                gy = oy + layer * _NPC_LAYER_DY
                key = (round(gx, 2), round(gz, 2), round(gy, 2))
                # Probe along +X then +Z for a free cell inside the band
                probe = 0
                while key in used and probe < 10000:
                    probe += 1
                    gx2 = gx + (probe % max_cols) * max(1.0, spacing * 0.5)
                    gz2 = gz + (probe // max_cols) * max(1.0, spacing * 0.5)
                    gx2, gz2 = _clamp_xz(gx2, gz2, x_min, x_max, z_min, z_max)
                    key = (round(gx2, 2), round(gz2, 2), round(gy, 2))
                    if key not in used:
                        gx, gz = gx2, gz2
                        break
                if key in used:
                    # last resort: nudge Y slightly so the triple is unique
                    gy = oy + layer * _NPC_LAYER_DY + (probe * 0.05)
                    key = (round(gx, 2), round(gz, 2), round(gy, 2))
                used.add(key)
                positions.append((gx, gy, gz))
            break
        spacing = max(1.0, spacing * 0.75)

    if len(positions) != n:
        # Absolute fallback: line along X at origin Z
        positions = []
        for i in range(n):
            gx = x_min + (i % max(1, int(x_span))) * 1.0
            gz = z_min + (i // max(1, int(x_span))) * 1.0
            gx, gz = _clamp_xz(gx, gz, x_min, x_max, z_min, z_max)
            gy = oy + (i // max(1, int(x_span * z_span))) * _NPC_LAYER_DY
            positions.append((gx, gy, gz))
    return positions



def _patch_entity_position_bytes(entity_doc_bytes, x, y, z):
    """Return a copy of an Entity document with Position x/y/z set."""
    buf = bytearray(entity_doc_bytes)
    nodes, _ = bson_parse(buf, 0)
    pos_node = None
    for n in _walk(nodes):
        if n.get("key") == "Position" and n.get("children"):
            pos_node = n
            break
    if pos_node is None:
        return bytes(entity_doc_bytes)
    for ch in pos_node.get("children") or []:
        if ch.get("key") in ("x", "y", "z") and ch.get("type") == 0x01:
            val = {"x": x, "y": y, "z": z}[ch["key"]]
            struct.pack_into("<f", buf, ch["vstart"], float(val))
    return bytes(buf)


def _encode_array_entity_element(index, entity_doc_bytes):
    """BSON array element: type 0x03 + key + 0 + document."""
    key = str(index).encode("utf-8")
    return bytes([0x03]) + key + b"\x00" + entity_doc_bytes


def landing_pad_template_crcs():
    """Known Landing Pad TemplateCRC values."""
    return {0x0BCB9932}


def extract_world_landing_pads(nodes):
    """List landing pads: Server LandingPad Component OR Landing Pad template.

    Many adventure islands only store TemplateCRC 0x0BCB9932 (no
    Server LandingPad Component string in the BKCK), so component-only
    detection misses them and the map looks empty of pads.
    """
    out = []
    seen = set()
    pad_crcs = landing_pad_template_crcs()
    for ent in iter_entities(nodes):
        has = False
        for n in _walk([ent]):
            if n["key"] == "Server LandingPad Component":
                has = True
                break
        tmpl = _entity_template_crc(ent)
        tcrc = (int(tmpl) & 0xFFFFFFFF) if tmpl is not None else None
        if not has and tcrc not in pad_crcs:
            continue
        pos = _entity_position(ent)
        key = (round(pos[0], 1), round(pos[2], 1)) if pos else id(ent)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "entity": ent,
            "pos": pos,
            "template": tmpl,
        })
    return out



def extract_bkck_voxels(nodes, chunk_entry_id=None):
    """Parse BKCK Chunk.voxelData (32^3 = 32768 bytes).

    Returns list of dicts:
      chunk_id, entry_id, voxel (bytes|None), non_zero (list of (index, value)),
      hist (Counter-like dict of value->count for non-air).
    Index heuristic: i = x + 32*y + 1024*z (local 0..31); not fully proven.
    """
    out = []
    # Prefer top-level Chunk document shape
    for n in nodes:
        if n.get("key") != "Chunk" or not n.get("children"):
            continue
        chunk_id = chunk_entry_id
        voxel = None
        for ch in n["children"]:
            if ch.get("key") == "id" and ch.get("children") is None:
                try:
                    chunk_id = int(ch.get("value"))
                except (TypeError, ValueError):
                    pass
            if ch.get("key") == "voxelData" and isinstance(ch.get("value"), (bytes, bytearray)):
                voxel = bytes(ch.get("value"))
        if voxel is None:
            continue
        nz = [(i, b) for i, b in enumerate(voxel) if b != 0]
        hist = {}
        for _, b in nz:
            hist[b] = hist.get(b, 0) + 1
        out.append({
            "chunk_id": chunk_id,
            "entry_id": chunk_entry_id,
            "voxel": voxel,
            "non_zero": nz,
            "hist": hist,
            "size": len(voxel),
        })
    return out


def extract_flck_columns(nodes, chunk_entry_id=None):
    """Best-effort FLCK columnSet → solid columns for map silhouette.

    FLCK holds simple/flat ground: columnCount=1024 (32×32), each column
    10 bytes. A solid dirt slab is observed as mostly zeros with a block
    id byte (often 1). We treat any column with a non-zero byte as solid
    block id 1 at local (x,z) with y=0 — enough for a top-down outline.

    Returns list of dicts: chunk_id, cells=[(lx,0,lz,block_id), ...]
    """
    out = []
    for n in _walk(nodes):
        if n.get("children") is None:
            continue
        # Look for columnSet binary or a 10240-byte binary field
        col_blob = None
        chunk_id = chunk_entry_id
        for ch in n.get("children") or []:
            if ch.get("key") == "id" and ch.get("children") is None:
                try:
                    chunk_id = int(ch.get("value"))
                except (TypeError, ValueError):
                    pass
            key = (ch.get("key") or "").lower()
            val = ch.get("value")
            if not isinstance(val, (bytes, bytearray)):
                continue
            if key in ("columnset", "column_set", "columns"):
                col_blob = bytes(val)
            elif col_blob is None and len(val) in (10240, 1024 * 10):
                col_blob = bytes(val)
        if col_blob is None:
            # Some FLCK roots are the Chunk itself
            if (n.get("key") or "").lower() in ("chunk", "columnset"):
                for ch in n.get("children") or []:
                    val = ch.get("value")
                    if isinstance(val, (bytes, bytearray)) and len(val) >= 10240:
                        col_blob = bytes(val[:10240])
                        break
        if not col_blob or len(col_blob) < 10:
            continue
        col_size = 10
        n_cols = min(1024, len(col_blob) // col_size)
        cells = []
        for i in range(n_cols):
            col = col_blob[i * col_size:(i + 1) * col_size]
            if not any(col):
                continue
            # Prefer a small non-zero byte as block id; default dirt=1
            bid = 1
            for b in col:
                if 0 < b < 250:
                    bid = b
                    break
            lx = i % 32
            lz = i // 32
            cells.append((lx, 0, lz, bid))
        if cells:
            out.append({
                "chunk_id": chunk_id,
                "entry_id": chunk_entry_id,
                "cells": cells,
                "n_solid": len(cells),
            })
    return out


def voxel_index_xyz(i):
    """Local coords from Morton (Z-order) 3D index in a 32³ chunk.

    Bits of the linear index are interleaved: bit 3k→x, 3k+1→y, 3k+2→z.
    Verified against:
      - landing-pad surface (251): 4×4 at fixed y
      - vertical stack of 3: consecutive y, fixed x/z
    y is the vertical axis within the chunk.
    """
    x = y = z = 0
    for b in range(5):  # 0..31
        x |= ((i >> (3 * b)) & 1) << b
        y |= ((i >> (3 * b + 1)) & 1) << b
        z |= ((i >> (3 * b + 2)) & 1) << b
    return (x, y, z)


def voxel_xyz_index(x, y, z):
    """Inverse of voxel_index_xyz — Morton encode (x,y,z) → linear index."""
    i = 0
    for b in range(5):
        i |= ((x >> b) & 1) << (3 * b)
        i |= ((y >> b) & 1) << (3 * b + 1)
        i |= ((z >> b) & 1) << (3 * b + 2)
    return i


def chunk_id_to_grid_linear(cid):
    """Dense sequential ids 0..63 → 8×8 grid (format reference §12)."""
    ci = int(cid)
    return (ci % 8), (ci // 8)


def chunk_id_to_grid_bitfield(cid):
    """Sparse / creative chunk ids → packed XZ cell.

    Low 6 bits hold the classic bit-field XZ (bits 0+3 → gx, 2+5 → gz).
    Higher bits are extra vertical / sub-chunk layers used when builds grow
    tall — they must NOT expand world X/Z or the map blows up to thousands
    of units (entry ids like 2572). Always mask to low 6 for XZ.
    """
    ci = int(cid) & 63
    gx = (ci & 1) | (((ci >> 3) & 1) << 1)
    gz = ((ci >> 2) & 1) | (((ci >> 5) & 1) << 1)
    return gx, gz


def chunk_ids_are_sparse_bitfield(ids):
    """True when ids look like the sparse bit-field packing (creative/superflat).

    Classic set is 0,1,4,5,8,9,12,13,32,… High ids (64+) are the same XZ
    cells with extra vertical layers — mask to low 6 before testing.
    """
    int_ids = []
    for i in ids:
        try:
            ci = int(i) & 63
        except (TypeError, ValueError):
            return False
        int_ids.append(ci)
    if not int_ids:
        return False
    # Compare uniqueness on the masked XZ set
    cells = {chunk_id_to_grid_bitfield(ci) for ci in int_ids}
    unique_ids = set(int_ids)
    if len(cells) == len(unique_ids):
        return True
    span = max(unique_ids) + 1
    density = len(unique_ids) / float(span)
    unique_ratio = len(cells) / float(len(unique_ids))
    if density <= 0.55 and unique_ratio >= 0.7 and len(unique_ids) >= 8:
        return True
    # Creative builds with many vertical-layer duplicates still prefer bitfield
    if len(unique_ids) >= 8 and unique_ratio >= 0.5:
        return True
    return False


def chunk_id_to_grid(cid):
    """Default linear map (callers that need auto-detect should check sparse)."""
    return chunk_id_to_grid_linear(cid)


def local_to_world_xz(ox, oz, lx, lz, swap_axes=False):
    """Chunk origin + local Morton (lx,lz) → game world (x,z).

    swap_axes=True  (dense linear islands): world_x=ox+lz, world_z=oz+lx
    swap_axes=False (sparse bit-field islands): world_x=ox+lx, world_z=oz+lz
    """
    if swap_axes:
        return (ox + lz, oz + lx)
    return (ox + lx, oz + lz)


def world_to_local_xz(wx, wz, ox, oz, swap_axes=False):
    """Inverse of local_to_world_xz → integer local (lx, lz)."""
    if swap_axes:
        lz = int(round(wx - ox))
        lx = int(round(wz - oz))
    else:
        lx = int(round(wx - ox))
        lz = int(round(wz - oz))
    return lx, lz


def find_chunk_for_world_xz(wx, wz, terrain_origin, swap_axes=False):
    """Return (chunk_id, ox, oz, lx, lz) covering world (wx,wz), or None."""
    ix = int(round(wx))
    iz = int(round(wz))
    for cid, (ox, oz) in terrain_origin.items():
        lx, lz = world_to_local_xz(ix, iz, ox, oz, swap_axes)
        if 0 <= lx < 32 and 0 <= lz < 32:
            return cid, ox, oz, lx, lz
    return None



# Voxel id → display name.
KNOWN_VOXEL_BLOCKS = {
    0: "air",
    1: "dirt",
    2: "soil",
    7: "dark parquet",
    8: "parquet",
    10: "coal",
    13: "polished gray wood",
    14: "polished dark wood",
    15: "polished wood",
    16: "wood",
    18: "polished bamboo",
    49: "sand",
    50: "straw",
    51: "snowblock",
    244: "pad-detail",
    251: "landing-pad",
    252: "pad-extra?",
    254: "unknown-254",
    255: "water",
}

# Voxel id -> (name, color)
BLOCK_INFO = [
    (41,  "stone",                          "#8F8F93"),
    (28,  "large faynore stone",            "#67B7D4"),
    (113, "large white stone bricks",       "#8A9296"),
    (103, "large stone bricks",             "#4A5458"),
    (112, "small stone bricks",             "#6E767A"),
    (102, "small bright stone bricks",      "#7A8286"),
    (43,  "basalt stone",                   "#435455"),
    (45,  "obsidian stone",                 "#4B6085"),
    (110, "polished obsidian",              "#7186AA"),
    (47,  "celestial stone",                "#5D89B9"),
    (109, "stone bricks",                   "#5C666A"),
    (33,  "red stone bricks",               "#AE5342"),
    (35,  "dark stone bricks",              "#595045"),
    (34,  "yellow stone bricks",            "#3E484B"),
    (37,  "ruinstone",                      "#3E484B"),
    (36,  "studded ruinstone",              "#28323A"),
    (68,  "studded ruinstone",              "#28323A"),
    (64,  "ruinstone",                      "#3E484B"),
    (31,  "raw jade stone",                 "#41A453"),
    (29,  "polished jade stone",            "#83BF93"),
    (99,  "grey hard stone",                "#938E8C"),
    (32,  "polished grey hard stone",       "#59595E"),
    (100, "dark hard stone",                "#2E2924"),
    (46,  "polished dark hard stone",       "#2B2722"),
    (101, "light grey hard stone",          "#8A9296"),
    (111, "polished light grey hard stone", "#7A8286"),
    (40,  "yellow hard stone",              "#C4AE73"),
    (39,  "polished yellow hard stone",     "#B7A169"),
    (30,  "red hard stone",                 "#683F33"),
    (38,  "polished red hard stone",        "#683F33"),
    (42,  "rooftile",                       "#A25438"),
    (56,  "green rooftile",                 "#345136"),
    (48,  "polished celestial",             "#699FFB"),
    (57,  "blue rooftile",                  "#345A80"),
    (27,  "dark rooftile",                  "#5A5B5E"),
    (76,  "green ruinstone",                "#2EE66A"),
    (77,  "pink ruinstone",                 "#E050FF"),
    (78,  "blue ruinstone",                 "#3DB8FF"),
    (79,  "purple ruinstone",               "#6B4CFF"),
    (80,  "orange ruinstone",               "#FFFF18"),
    (81,  "red ruinstone",                  "#FF0000"),
    (62,  "sunstone",                       "#FFFF2F"),
    (75,  "moonstone",                      "#40FFFF"),
    (70,  "electro core",                   "#57FFFF"),
    (73,  "asteroid core",                  "#FF41FF"),
    (71,  "glowing sandstone",              "#FFB04F"),
    (74,  "purple crystal",                 "#FF3DFF"),
    (72,  "dark blue crystal",              "#323AD0"),
    (3,   "light blue crystal",             "#5ED2E5"),
    (4,   "green crystal",                  "#36BA5F"),
    (5,   "yellow crystal",                 "#FFFF8C"),
    (6,   "red crystal",                    "#FF2A19"),
    (53,  "copper-plate",                   "#F7CBA6"),
    (54,  "iron-plate",                     "#D3FFFF"),
    (55,  "gold-plate",                     "#FFFF85"),
    (52,  "titanium-plate",                 "#FFFFFF"),
    (26,  "blue carpet",                    "#6F82FC"),
    (21,  "green carpet",                   "#54AB59"),
    (23,  "gold carpet",                    "#B29E52"),
    (22,  "red carpet",                     "#630C09"),
    (24,  "grey concrete",                  "#EEE0CA"),
    (25,  "white concrete",                 "#F0F3FA"),
    (20,  "orange concrete",                "#C4A37C"),
    (58,  "red concrete",                   "#A50505"),
    (59,  "green concrete",                 "#BAE9C5"),
    (60,  "blue concrete",                  "#A3D7FF"),
    (61,  "deep blue concrete",             "#0B85FF"),
]

BLOCK_COLORS = {
    0: "#1a1a22",
    1: "#254D23",   # dirt
    2: "#98644B",   # soil
    7: "#83533A",   # dark parquet
    8: "#FFE1BE",   # parquet
    10: "#5E6165",  # coal
    13: "#96969C",  # polished gray wood
    14: "#504843",  # polished dark wood
    15: "#B18E6C",  # polished wood
    16: "#E5D2A3",  # wood
    18: "#FED586",  # polished bamboo
    49: "#F4C478",  # sand
    50: "#FFDA7B",  # straw
    51: "#FFFFFF",  # snowblock
    244: "#3D5A80",
    251: "#5B8DEF",
    252: "#7CB342",
    254: "#888888",
    255: "#16578F", # water
}
for _id, _name, _col in BLOCK_INFO:
    KNOWN_VOXEL_BLOCKS[int(_id)] = _name
    BLOCK_COLORS[int(_id)] = _col

def count_inventory_entities_in_doc(doc):
    """How many Entity nodes under this BKCK doc have Server Inventory."""
    if not doc or b"Server Inventory Component" not in doc:
        return 0
    # Fast path: count occurrences of the component name; each chest entity
    # has one. Over-counts slightly if the string appears outside entities,
    # but matches what the chest browser lists far better than "1 per BKCK".
    return doc.count(b"Server Inventory Component")


def classify_inventory_entity(chest):
    """Guess entity role from filled arrays + item categories.

    Returns (kind_label, counts_dict).
    Labels: mannequin, pet/mount box, pet stand, chest, trader stock,
    container, empty.

    Note: weapon stands and single-item IBP display props are both called
    "mannequin" — the game treats them the same way visually.
    """
    counts = {}
    cats = []
    for arr in chest.get("invs") or []:
        slots = inventory_slot_map(arr)
        counts[arr["key"]] = len(slots)
        for _si, entry in slots.items():
            fields = item_entry_fields(entry)
            ii = fields.get("II")
            if not ii:
                continue
            crc = ii["value"] if isinstance(ii, dict) else ii
            rec = item_record_for_crc(crc)
            cat = (rec or {}).get("category") or ""
            if cat:
                cats.append(cat)

    ibp = counts.get("IBP", 0)
    ieq = counts.get("IEQ", 0)
    veq = counts.get("VEQ", 0)
    pet_n = counts.get("PET", 0)
    total = sum(counts.values())

    n_mount = sum(1 for c in cats if c in ("Mounts", "Pets"))
    n_weapon = sum(1 for c in cats
                   if "Weapon" in c or c in ("Tools", "Spells/Skills"))
    n_armor = sum(1 for c in cats
                  if "Armor" in c or c in ("Vanity", "Vanity DLC", "Capes",
                                           "Ring"))

    # Inventory attached to a trader NPC entity → always trader stock
    tmpl = chest.get("template")
    if tmpl is not None and (int(tmpl) & 0xFFFFFFFF) in TRADER_TEMPLATE_CRCS:
        return "trader stock", counts

    # Armor/vanity display mannequin (multi-slot equip / vanity)
    if ieq >= 2 or veq >= 2 or (ieq >= 1 and n_armor >= 1):
        return "mannequin", counts
    # Single weapon / tool / small display prop (was "weapon stand") —
    # treat as mannequin. Also covers 1× IBP props that aren't real chests.
    if total <= 2 and n_weapon >= 1 and n_mount == 0:
        return "mannequin", counts
    if total == 1 and ibp == 1 and n_mount == 0 and ieq == 0:
        # Lone IBP(1) is almost always a display stand, not a player chest
        return "mannequin", counts
    if pet_n >= 1 and ibp == 0 and ieq == 0:
        return "pet stand", counts
    # Only call it pet/mount box when items are actually mounts/pets
    if n_mount >= 1 and ieq == 0 and ibp <= 8:
        return "pet/mount box", counts
    # Player chests ~40 IBP max; larger stacks are NPC trader stock
    if ibp > 40:
        return "trader stock", counts
    if ibp >= 5:
        return "chest", counts
    if ibp >= 1 and n_mount == 0 and ieq == 0:
        return "chest", counts
    if total == 0:
        return "empty", counts
    return "container", counts


def treeview_enable_sort(tree, numeric_cols=None):
    """Click a heading to toggle ascending/descending sort.

    numeric_cols: set of column ids to sort as numbers (not text).
    """
    numeric_cols = set(numeric_cols or ())
    state = {"col": None, "desc": False}

    def sort_by(col):
        rows = [(tree.set(k, col), k) for k in tree.get_children("")]
        if state["col"] == col:
            state["desc"] = not state["desc"]
        else:
            state["col"] = col
            state["desc"] = False
        desc = state["desc"]

        def key_fn(item):
            val = item[0]
            if col in numeric_cols:
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return float("inf") if not desc else float("-inf")
            return _s(val).lower()

        rows.sort(key=key_fn, reverse=desc)
        for i, (_v, k) in enumerate(rows):
            tree.move(k, "", i)
        # Arrow in heading
        for c in tree["columns"]:
            base = tree.heading(c, "text")
            base = base.replace(" ▲", "").replace(" ▼", "")
            if c == col:
                base = base + (" ▼" if desc else " ▲")
            tree.heading(c, text=base)

    for col in tree["columns"]:
        tree.heading(col, command=lambda c=col: sort_by(c))


def inventory_slot_map(array_node):
    """Map SI -> item-entry node for an IBP/IAB/IEQ/VEQ/PET array."""
    out = {}
    if not array_node or not array_node.get("children"):
        return out
    for entry in array_node["children"]:
        if not entry.get("children"):
            continue
        si = None
        for ch in entry["children"]:
            if ch["key"] == "SI":
                si = ch["value"]
                break
        if si is not None:
            out[int(si)] = entry
    return out


def item_entry_fields(entry_node):
    """Return dict with keys II, SC, PI, SI nodes (present ones only)."""
    fields = {}
    if not entry_node or not entry_node.get("children"):
        return fields
    for ch in entry_node["children"]:
        if ch["key"] in ("II", "SC", "PI", "SI"):
            fields[ch["key"]] = ch
    return fields


# knownRecipeIds uses a *recipe ID* CRC space, NOT the item-table hash of
# "Recipe for X" - so a pairing can never be derived automatically, only
# confirmed by a player (unlock it in-game, note the new serial, compare
# against the "Recipe for X" name they actually received). This is the
# seed set confirmed so far:
RECIPE_ID_NAMES = {
    0x0ECA6336: "Recipe for Crystal Executioner",
    0x128676DF: "Recipe for Blades of Dissolution",
    0x14005C9A: "Recipe for Regular Flavor Sucker Punch",
    0x3344924A: "Recipe for Meera's Staff of Life",
    0x4B13DE3A: "Recipe for Joren's Pyre",
    0x527CB4FE: "Recipe for Pumpkin Head",
    0x53061AA4: "Recipe for Target",
    0x56BF20C6: "Recipe for Bamboo Window",
    0x56C2BFB8: "Recipe for Fluffy's Strength",
    0x6CA461EB: "Recipe for Regular Flavor Cupid Corn Axe",
    0x71163AA4: "Recipe for Helm of the Crystal Storm",
    0x72E7F9A9: "Recipe for Pumpkin Spice Cupid Corn Axe",
    0x79231AEE: "Recipe for Sugar-Free Sucker Punch",
    0x7CF382B9: "Recipe for Sugar Free Cupid Corn Axe",
    0x96A3BE68: "Recipe for King's Archer Cap",
    0xA91512C6: "Recipe for Sickle of Wild Fire",
}

# ----------------------------------------------------------------------
# User-confirmed recipe-ID -> name pairings
#
# Anything confirmed beyond the seed set above is layered on top from
# pk_recipe_id_names.json (next to this script, same directory as
# item_table.json), so new pairings survive across sessions
# without editing this file by hand. User entries win over the seed set
# on conflict, since a later confirmation should be able to correct one.
RECIPE_ID_NAMES_FILE = "pk_recipe_id_names.json"

_USER_RECIPE_NAMES = None
_RECIPE_NAMES_MERGED = None


def user_recipe_names_path():
    return _here(RECIPE_ID_NAMES_FILE)


def user_recipe_names():
    """User-confirmed recipe-ID -> name pairings from disk (cached)."""
    global _USER_RECIPE_NAMES
    if _USER_RECIPE_NAMES is None:
        _USER_RECIPE_NAMES = {}
        path = user_recipe_names_path()
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        crc = _as_u32(k)
                        name = (str(v).strip() if v is not None else "")
                        if crc is not None and name:
                            _USER_RECIPE_NAMES[crc] = name
            except Exception:
                _USER_RECIPE_NAMES = {}
    return _USER_RECIPE_NAMES


def recipe_id_names():
    """Merged recipe-ID -> name map: built-in seed + user file."""
    global _RECIPE_NAMES_MERGED
    if _RECIPE_NAMES_MERGED is None:
        merged = dict(RECIPE_ID_NAMES)
        merged.update(recipe_names_by_id())   # item_table.json
        merged.update(user_recipe_names())    # your own names win
        _RECIPE_NAMES_MERGED = merged
    return _RECIPE_NAMES_MERGED


def invalidate_recipe_name_cache():
    """Drop cached recipe-name maps so the next lookup reloads from disk."""
    global _USER_RECIPE_NAMES, _RECIPE_NAMES_MERGED
    _USER_RECIPE_NAMES = None
    _RECIPE_NAMES_MERGED = None


def add_recipe_id_name(crc, name, log_fn=None):
    """Persist a user-confirmed recipe-ID -> name pairing.

    Writes pk_recipe_id_names.json next to the script (same tmp+fsync+
    os.replace pattern as update_item_table_entry) and invalidates the
    in-memory cache so the new pairing is picked up immediately.
    Returns the absolute path written.
    """
    def L(msg):
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    crc = _as_u32(crc)
    if crc is None:
        raise ValueError("No recipe serial to name")
    name = (str(name).strip() if name is not None else "")
    if not name:
        raise ValueError("Name is empty")

    path = user_recipe_names_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}

    key = "0x%08X" % crc
    old = raw.get(key)
    raw[key] = name
    L("recipe id %s: %r -> %r" % (key, old, name))

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(raw, fh, indent=2, ensure_ascii=False, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)

    invalidate_recipe_name_cache()
    L("wrote %s (%d pairing(s) total)" % (path, len(raw)))
    return path


def recipe_label_for_id(rid):
    """Best name for a knownRecipeIds entry."""
    rid = int(rid) & 0xFFFFFFFF
    names = recipe_id_names()
    if rid in names:
        return names[rid]
    # Sometimes the blob stores the item-table hash of the Recipe item
    rec = item_record_for_crc(rid)
    if rec and (rec.get("category") or "") == "Recipes":
        return rec.get("name") or ("0x%08X" % rid)
    # Or the crafted item itself
    if rec:
        return "(%s)" % (rec.get("name") or "?")
    return "0x%08X" % rid


def parse_recipe_ids(binary_value):
    """knownRecipeIds is a packed sequence of little-endian CRC32s.

    Order is storage order in the save (not necessarily the in-game book
    order). The game may prepend or reshuffle when unlocking new recipes.
    """
    if not binary_value:
        return []
    data = bytes(binary_value)
    ids = []
    for i in range(0, len(data) - 3, 4):
        ids.append(struct.unpack_from("<I", data, i)[0])
    return ids


def _snappy_try(raw):
    """Return (decompressed_bytes, offset_used) or raise."""
    if raw[:4] == b"SNPY":
        payload = raw[4:]
        last_err = None
        for off in (0, 4, 8, 12):
            if off >= len(payload):
                break
            try:
                return snappy_decompress(payload[off:]), off
            except Exception as ex:
                last_err = ex
        if last_err:
            raise last_err
    return snappy_decompress(raw), 0


def _collect_quest_entries(nodes, out, path=""):
    """Walk a parsed QB BSON tree and collect quest-like records.

    Looks for documents that carry a QID (quest id hash) and optional
    QS / QuestState, location strings, and any human-readable strings.
    """
    if not nodes:
        return
    for n in nodes:
        key = n.get("key")
        children = n.get("children")
        if children is not None:
            # Is this document itself a quest entry?
            fields = {c["key"]: c for c in children if isinstance(c, dict)}
            if "QID" in fields or (key in ("QA", "") and "QS" in fields):
                entry = {"path": path + "/" + (key or "")}
                qid = fields.get("QID")
                if qid is not None and qid.get("value") is not None:
                    entry["qid"] = int(qid["value"]) & 0xFFFFFFFF
                # Quest state: QS is often a doc {T, V} with V = "Finalized" etc.
                qs = fields.get("QS")
                if qs and qs.get("children"):
                    t = v = None
                    for ch in qs["children"]:
                        if ch["key"] == "T":
                            t = ch.get("value")
                        elif ch["key"] == "V":
                            v = ch.get("value")
                    if isinstance(v, (bytes, bytearray)):
                        v = bytes(v).split(b"\x00")[0].decode("utf-8", "replace")
                    entry["state"] = v or t
                # Flatten any string children as labels
                strings = []
                for ch in children:
                    val = ch.get("value")
                    if ch.get("type") == 0x02 and isinstance(val, str):
                        strings.append(val)
                    elif isinstance(val, (bytes, bytearray)):
                        try:
                            s = bytes(val).split(b"\x00")[0].decode("utf-8")
                            if s and s.isprintable():
                                strings.append(s)
                        except Exception:
                            pass
                if strings:
                    entry["strings"] = strings
                # location
                loc = fields.get("location")
                if loc is not None and isinstance(loc.get("value"), str):
                    entry["location"] = loc["value"]
                out.append(entry)
            _collect_quest_entries(children, out, path + "/" + (key or ""))


def decode_quest_blob(qb_binary):
    """Decompress and parse the Quest Component QB field (also used for
    the universe file's per-island s_qu quest-state buffers, which are
    the same format).

    Some small quest-state payloads are stored as raw, uncompressed BSON
    instead of SNPY-wrapped - confirmed on a real universe file where a
    173-byte buffer's first 4 bytes (as an int32 LE) equal its own total
    length, the signature of an unwrapped BSON document, and direct
    parsing (skipping decompression) recovers a real quest entry that
    _snappy_try otherwise fails on with "bad snappy copy offset".
    Checking for this first - before assuming compression - is what
    fixes that case without needing a separate code path per caller.

    Returns (ok, info_dict) where info_dict includes:
      raw_len, magic, decompressed_len, offset, quests (list of dicts),
      and on failure: error.
    """
    if not qb_binary:
        return False, {"error": "empty"}
    raw = bytes(qb_binary)
    info = {"raw_len": len(raw), "magic": raw[:4], "quests": []}
    try:
        if len(raw) >= 4 and struct.unpack_from("<i", raw, 0)[0] == len(raw):
            dec, off = raw, 0
            info["uncompressed"] = True
        else:
            dec, off = _snappy_try(raw)
        info["decompressed_len"] = len(dec)
        info["offset"] = off
        info["preview"] = dec[:64].hex()
        # Decompressed payload is a BSON document
        try:
            nodes, total = bson_parse(dec)
            info["bson_ok"] = True
            info["bson_total"] = total
            quests = []
            _collect_quest_entries(nodes, quests)
            info["quests"] = quests
            # Also collect every readable string as a fallback index
            strings = []
            for n in _walk(nodes):
                val = n.get("value")
                if n.get("type") == 0x02 and isinstance(val, str) and len(val) > 1:
                    strings.append(val)
            info["strings"] = strings
        except Exception as ex:
            info["bson_ok"] = False
            info["bson_error"] = str(ex)
        return True, info
    except Exception as ex:
        info["error"] = str(ex)
        return False, info


# Force-quest-state experiment removed: patching/inserting QS only works
# for nodes the save already knows; the game re-evaluates preconditions
# and island graph state on load, so unseen quests cannot be reliably
# unlocked from the character QB alone.


# Class-specific talent trees. selection index 0..n-1 matches the order
# listed here (same order the game presents them).
TALENT_TREES = {
    "Ranger": {
        2: ["Bow Expert", "Crossbow Expert", "Sling Expert"],
        5: ["Sentry Stance", "Fading"],
        10: ["Dodge Chance", "Evasive Maneuver"],
        15: ["Potion Mastery"],
        20: ["Orb Thief", "Dodger", "Unstable"],
        25: ["Sharp Shooter", "Cheat Death", "In the Face of Evil"],
        30: ["Combo Swing", "Exploit Weakness", "Survival Instincts"],
    },
    "Warrior": {
        2: ["Axe Expert", "Hammer Expert", "Sword Expert"],
        5: ["Eye for an Eye", "Fortification", "Commander"],
        10: ["Adrenaline Rush", "Last Stand"],
        15: ["Aggression", "Determination"],
        20: ["Chain Attacks", "Echo"],
        25: ["Finishing Blow", "Tank Mode", "Empowered Lung"],
        30: ["Combo Swing", "Hardened Armor", "Eternal Rage"],
    },
    "Mage": {
        2: ["Staff Expert", "Wand Expert", "Scythe Expert"],
        5: ["Mana Shield", "Frost Armor"],
        10: ["Master of Elements", "Trascendence"],
        15: ["Spell Rush", "Spell Crush"],
        20: ["Meditation", "Summoning of the Orbs", "Mana Thief"],
        25: ["Magic Armor", "Impact Armor", "Refreshment"],
        30: ["Arcane Concentration", "Illusion", "Blood Magic"],
    },
    "Rogue": {
        2: ["Dagger Expert", "Claws Expert", "Blade-staff Expert"],
        5: ["Stealth Master", "Covering Mist"],
        10: ["Poisoned Blades", "Blood Magic", "Void Magic"],
        15: ["Envenom", "From the Shadows", "Sunder Armor"],
        20: ["Critical Perception", "Self-Care"],
        25: ["Cornered Prey", "Robust Constitution", "Cheat Death"],
        30: ["Fleet of Foot", "Wall of Knives", "Bushwhacker"],
    },
    "Druid": {
        2: ["Sickle Expert", "Staff Expert", "Scythe Expert"],
        5: ["Beast of Prey", "Warden of the Woods", "Unleash the Beast"],
        10: ["Ferocity", "Predatory Bite", "Pact With Nature"],
        15: ["Prowl", "Thick Hide", "Pack Heal"],
        20: ["Feline Focus", "Fang of Elysia", "Unmerciful Tide"],
        25: ["Animal Frenzy", "Agile Predator", "Entangle"],
        30: ["Apex Predator", "Threat Display", "Spiritual Calm"],
    },
}

# hover text for the talent buttons
TALENT_INFO = {
    'Axe Expert': '+25% damage with axes.',
    'Hammer Expert': '+25% damage with hammers.',
    'Sword Expert': '+25% damage with swords and sabers.',
    'Eye for an Eye': 'When hit, 30% chance your next attack does 30% more damage.',
    'Fortification': 'Much faster health regeneration after standing still for 5 s.',
    'Commander': 'You and players within 5 m deal 15% more damage.',
    'Adrenaline Rush': 'Defeating an enemy heals 5% of maximum health.',
    'Last Stand': 'At low health, +1000 armor for 10 s (once per 90 s).',
    'Aggression': 'Warrior Shout and Crushing Leap cooldowns are 25% shorter.',
    'Determination': '+5% armor for each enemy in range.',
    'Chain Attacks': 'After damaging 3 times in a row, the next attack does 50% more.',
    'Echo': 'Warrior Shouts cost 25% less mana.',
    'Finishing Blow': '+80% damage to enemies on low health.',
    'Tank Mode': '+30% healing received.',
    'Empowered Lung': 'Warrior Shouts are 50% more effective.',
    'Combo Swing': '+10% Multi Strike chance (hit twice).',
    'Hardened Armor': '+25% armor.',
    'Eternal Rage': '+50% melee damage for 10 s after defeating an enemy.',
    'Bow Expert': '+25% damage with bows.',
    'Crossbow Expert': '+25% damage with crossbows.',
    'Sling Expert': '+25% damage with slingshots.',
    'Sentry Stance': '+25% damage if you have not moved for 5 s.',
    'Fading': 'At low health, +50% dodge chance for 10 s (once per 90 s).',
    'Dodge Chance': '10% chance that attacks against you miss.',
    'Evasive Maneuver': 'When hit, +30% movement speed for 2 s.',
    'Potion Mastery': 'Potion cooldowns are 25% shorter.',
    'Orb Thief': '5% chance for ranged damage to spawn a Health Orb at your feet.',
    'Dodger': '+20% dodge chance for 2 s after an evade roll.',
    'Unstable': '+50% bomb damage.',
    'Sharp Shooter': '+20% damage when no enemy is within 10 m.',
    'Cheat Death': 'Prevents a killing blow (once per 90 s).',
    'In the Face of Evil': '+5% damage for each enemy within 10 m.',
    'Exploit Weakness': '+15% ranged damage for 3 s after a critical strike.',
    'Survival Instincts': 'Being healed also restores 10% of maximum health over 3 s.',
    'Staff Expert': '+25% damage with staffs.',
    'Wand Expert': '+25% damage with wands.',
    'Scythe Expert': '+25% damage with scythes.',
    'Mana Shield': '30% chance that damage drains mana instead of health.',
    'Frost Armor': 'Melee attackers are slowed 50% for 3 s.',
    'Master of Elements': "+25% to the bonus damage against an enemy's weakness.",
    'Trascendence': 'At low mana, restores 20% of maximum mana (once per 90 s).',
    'Spell Rush': 'Spell cooldowns are 25% shorter.',
    'Spell Crush': 'After casting a Mage spell, your next attack is a critical hit.',
    'Meditation': '+300% mana regeneration after standing still for 5 s.',
    'Summoning of the Orbs': '50% chance for a defeated enemy to spawn a Mana Orb.',
    'Mana Thief': '10% chance on hit to restore mana worth 25% of damage dealt.',
    'Magic Armor': '30% less spell damage taken.',
    'Impact Armor': '+30% armor for 5 s after defeating an enemy.',
    'Refreshment': '+30% mana received.',
    'Arcane Concentration': '+30% spell damage (and staff/wand attacks) if no enemy is within 10 m.',
    'Illusion': 'At low health, spawns a decoy that draws enemies (once per 90 s).',
    'Blood Magic': '10% chance to heal for 25% of damage dealt.',
    'Dagger Expert': '+25% damage with daggers.',
    'Claws Expert': '+25% damage with claws.',
    'Blade-staff Expert': '+25% damage with blade-staffs.',
    'Stealth Master': 'Stealth lasts 10 s longer.',
    'Covering Mist': 'Your stealth also covers nearby friends.',
    'Poisoned Blades': 'Damage over time lasts twice as long.',
    'Void Magic': 'Element damage becomes void damage, matching any weakness.',
    'Envenom': 'Damage over time can critically hit.',
    'From the Shadows': '+10% damage from behind.',
    'Sunder Armor': "Every third blade-staff attack destroys the enemy's armor.",
    'Critical Perception': '+15% critical chance after standing still for 5 s.',
    'Self-Care': '+35% healing on yourself.',
    'Cornered Prey': '+30% damage when only one enemy is in range.',
    'Robust Constitution': 'Defeated enemies give +3% maximum health for 20 s.',
    'Fleet of Foot': '+30% movement speed while stealthed.',
    'Wall of Knives': 'When hit, 10% chance to throw knives at all enemies at medium range.',
    'Bushwhacker': 'Pounce makes your next attack an Ambush.',
    'Sickle Expert': '+25% damage with sickles.',
    'Beast of Prey': '+10% critical chance while shapeshifted.',
    'Warden of the Woods': '+15% health, doubled while shapeshifted.',
    'Unleash the Beast': 'Shapeshifting lasts 50% longer.',
    'Ferocity': 'When hit, 30% chance your next attack does 30% more damage.',
    'Predatory Bite': '10% chance to heal for 25% of damage; chance doubles shapeshifted.',
    'Pact With Nature': 'Shapeshifting costs 40% less mana.',
    'Prowl': '+25% damage from behind while shapeshifted.',
    'Thick Hide': 'At low health, more armor for 10 s (once per 90 s).',
    'Pack Heal': 'Defeating an enemy heals you and your party.',
    'Feline Focus': '+15% critical damage after standing still for 2 s.',
    'Fang of Elysia': 'Attackers take earth damage.',
    'Unmerciful Tide': 'Every fifth shapeshifted attack weakens enemy armor.',
    'Animal Frenzy': '+20% melee damage for 10 s after shapeshifting ends.',
    'Agile Predator': '+10% armor; +10% dodge chance while shapeshifted.',
    'Entangle': '10% chance for attacks to root the target.',
    'Apex Predator': '+10% melee damage at full health.',
    'Threat Display': '20% less damage taken while shapeshifted.',
    'Spiritual Calm': 'Shapeshifting cooldown is 30% shorter.',
}


def add_hover_text(widget, text):
    """Show text in a small popup while the mouse is over widget."""
    tip = []

    def hide(_evt=None):
        while tip:
            tip.pop().destroy()

    def show(evt):
        hide()
        win = tk.Toplevel(widget)
        win.wm_overrideredirect(True)
        win.wm_geometry("+%d+%d" % (evt.x_root + 12, evt.y_root + 14))
        tk.Label(win, text=text, wraplength=260, justify="left",
                 bg="#ffffe0", fg="#000000", relief="solid", bd=1,
                 padx=6, pady=3).pack()
        tip.append(win)

    widget.bind("<Enter>", show, add="+")
    widget.bind("<Leave>", hide, add="+")
    widget.bind("<ButtonPress>", hide, add="+")
    widget.bind("<Destroy>", hide, add="+")




# Preset character builds (reference + equip hints). Item hashes from
# item_table.json; wiki names kept for display.
# Preset builds. armor SI: 0 Head 1 Chest 2 Arms 3 Legs 4 Cape 5 Ring
# talents: level -> selection index in TALENT_TREES[class][level]
BUILD_LOADOUTS = {
    "Ranger": {
        "dlc": {
            "title": "Ranger Multi-Strike — DLC",
            "armor": {
                0: 3104953045, 1: 2672550848, 2: 913626198,
                3: 3106709378, 4: 2287096358, 5: 1930092240,
            },
            "weapons": [1810807307, 847762736, 2868413396, 668457895, 1864781231],
            "talents": {2: 0, 5: 0, 10: 1, 15: 0, 20: 0, 25: 2, 30: 0},
        },
        "no_dlc": {
            "title": "Ranger Multi-Strike — No DLC",
            "armor": {1: 2509061524},
            "weapons": [1810807307, 847762736, 2868413396, 668457895, 1864781231],
            "talents": {2: 0, 5: 0, 10: 1, 15: 0, 20: 0, 25: 2, 30: 0},
        },
    },
    "Warrior": {
        "dlc": {
            "title": "Warrior Multi-Strike — DLC",
            "armor": {
                0: 2136222787, 1: 2672550848, 2: 862976689,
                3: 219461321, 4: 3035393544, 5: 1930092240,
            },
            "weapons": [4140016689, 3026064853, 514333101, 3343746825,
                        3918858414, 1333976076],
            "talents": {2: 0, 5: 2, 10: 0, 15: 1, 20: 0, 25: 2, 30: 0},
        },
        "no_dlc": {
            "title": "Warrior — No DLC",
            "armor": {1: 2333163824},
            "weapons": [4140016689, 514333101, 3343746825, 3918858414, 1333976076],
            "talents": {2: 2, 5: 2, 10: 0, 15: 1, 20: 0, 25: 2, 30: 0},
        },
    },
    "Mage": {
        "dlc": {
            "title": "Mage Multi-Strike — DLC",
            "armor": {
                0: 2136222787, 1: 2672550848, 2: 3923490102,
                3: 219461321, 4: 3035393544, 5: 1930092240,
            },
            "weapons": [3390969908, 3771848935, 302461115],
            "talents": {2: 1, 5: 0, 10: 0, 15: 0, 20: 2, 25: 0, 30: 2},
        },
        "no_dlc": {
            "title": "Mage — No DLC",
            "armor": {1: 752769458},
            "weapons": [3390969908, 3771848935, 302461115],
            "talents": {2: 1, 5: 0, 10: 0, 15: 0, 20: 2, 25: 0, 30: 2},
        },
    },
    "Rogue": {
        "dlc": {
            "title": "Rogue Multi-Strike — DLC only",
            "armor": {
                0: 2136222787, 1: 1945070512, 2: 913626198,
                3: 219461321, 4: 3035393544, 5: 1930092240,
            },
            "weapons": [274627806],
            "talents": {2: 2, 5: 0, 10: 1, 15: 2, 20: 0, 25: 0, 30: 2},
        },
        "no_dlc": None,
    },
    "Druid": {
        "dlc": {
            "title": "Druid Multi-Strike — DLC only",
            "armor": {
                0: 2136222787, 1: 1393362436, 2: 862976689, 3: 219461321,
            },
            "weapons": [2520156474, 2858080753, 288842453, 2116938072],
            "talents": {2: 0, 5: 2, 10: 1, 15: 1, 20: 2, 25: 1, 30: 2},
        },
        "no_dlc": None,
    },
}


# Categories for vanity slot pickers (full set of cosmetic pieces).
VANITY_SLOT_CATEGORIES = {
    0: VANITY_CATEGORIES,  # Head
    1: VANITY_CATEGORIES,  # Torso
    2: VANITY_CATEGORIES,  # Gloves
    3: VANITY_CATEGORIES,  # Legs
    4: CAPE_CATEGORIES + VANITY_CATEGORIES,  # Cape
    5: RING_CATEGORIES + VANITY_CATEGORIES,  # Ring
    6: VANITY_CATEGORIES,  # Extra Head (cosmetic 2nd hat/hair)
}

# Armor slots 0–5 only. Extra Head is shown on the Vanity tab.
ARMOR_SLOT_CATEGORIES = {
    0: ARMOR_CATEGORIES,
    1: ARMOR_CATEGORIES,
    2: ARMOR_CATEGORIES,
    3: ARMOR_CATEGORIES,
    4: CAPE_CATEGORIES,
    5: RING_CATEGORIES,
}

# Placeable into backpack / hotbar / pets: almost everything identified
# that isn't pure recipe/unobtainable noise.
BAG_PLACE_CATEGORIES = None  # None = all placeable items
PET_PLACE_CATEGORIES = PET_CATEGORIES + MOUNT_CATEGORIES


# ----------------------------------------------------------------------
# Attribute names - SOLVED, from the game's own attribute dump
#
# The user supplied attr_log.txt: 217 name -> hash pairs straight out of
# the game. Every single one is reproducible, which proves the convention:
#
#     hash = crc32( lowercase( "Parent.Child" ) )
#
# Verified 218/218. Examples:
#     crc32(lower("Health"))               = 0xCEDA2313
#     crc32(lower("Health.Max"))           = 0x7C323E60
#     crc32(lower("Health.Max.Adder"))     = 0x6401BFE1
#     crc32(lower("PlayerIncreasedStrength")) = 0x901AAAEA
#
# That last one also explains why ~50,000 brute-force candidates failed
# earlier: the real key is "PlayerIncreasedStrength", not "Strength" or
# "STR" or any dotted variant of them. The prefix was unguessable.
#
# It independently confirms the user's in-game corrections (CON/STR/WIS/
# INT/AGI/DEX) and our arithmetic-derived roles for the stat arrays -
# what I called "factor" is really "Multiplier".
#
# pk_attr_names.json holds all 218. Loaded at runtime so the file can be
# extended without touching code.
#
# Two parsing traps, both hit while resolving the tree:
#   * The log repeats itself - 1303 lines, only 218 distinct hashes.
#   * '_' is part of a name component ("Mount_MovementSpeed"), NOT a
#     separator. Splitting on it left six entries unresolved.
# All 218 names are EMBEDDED below rather than loaded from a side file.
#
# They were previously read from pk_attr_names.json, which existed in the
# development workspace but was never shipped to the user - so every
# lookup silently fell back to the 12 hand-entered names and the other 206
# vanished with no error. A tool that degrades silently when a data file
# is missing is worse than one that fails loudly; embedding removes the
# failure mode entirely.
#
# An optional pk_attr_names.json is still honoured if present, so new
# names (e.g. an item-side dump) can be added without editing code.
ATTR_NAME_FILE = "pk_attr_names.json"

ATTR_NAMES_BUILTIN = {
    0x04F72BDC: "DamageSpell",
    0x055C0711: "Agility.Adder",
    0x0590C103: "Experience",
    0x0AC0EE58: "Incoming_Healingmultiplier",
    0x0EBC6C84: "Cooldown_CheatDeath",
    0x1155C7AA: "Incoming_ManaRestore_Multiplier",
    0x116A5CF3: "Cooldown_LowHealthIlluision",
    0x11C44C67: "Mana.Regeneration",
    0x11C8546C: "Damage",
    0x11F20F99: "Cooldown_LowHealthArmor",
    0x139E0EB6: "Armor.Adder",
    0x1475F38F: "Outgoing_Healingmultiplier",
    0x15674706: "GravityMod.Min",
    0x179646E7: "Mana.Max.Multiplier",
    0x17BFD33B: "Cooldown_Skill_Shapeshift_Modifier",
    0x1907AB1C: "Experience.Required",
    0x1A80FCDC: "Constitution.Adder",
    0x1B0DA612: "CharacterLevel.Max",
    0x1B2F9DF0: "DamageMelee",
    0x1E884FAB: "Cooldown_Spell_Astral",
    0x1F33EF0C: "FallDamage",
    0x20967DF3: "Mount_MovementSpeed.Adder",
    0x237B2D10: "Cooldown_Flask",
    0x23EC451C: "LowHealthHeal",
    0x240B263C: "DamageSchoolSusceptibility.DamageThunder",
    0x249B5A22: "Cooldown_Flask_Modifier",
    0x24D22962: "MaxFallSpeedMod",
    0x25AB9C28: "Health.Max.Multiplier",
    0x25B3DF63: "Shout_Manacost_Reduction",
    0x26A6833A: "Cooldown_Shapeshift_Ability2",
    0x27772F52: "Outgoing_DamageMultiplier",
    0x28159627: "DamageMultiplier",
    0x29F2DAC5: "Oxygen.Max",
    0x2C52E277: "Stealth_Duration.Multiplier",
    0x2C5BCC81: "Leech.Chance",
    0x2CEBB457: "DamageOverTime_CriticalStrike",
    0x2EE3FBE4: "Intelligence.Adder",
    0x2F306AC1: "Mount_State",
    0x2F55D9AA: "Cooldown_Mount",
    0x311901A6: "Cooldown_Rogue_Skills",
    0x31B6EA3A: "DamageRanged.Base",
    0x31E03C56: "MovementSpeed.Multiplier",
    0x31FCFDFF: "Armor_Enemy_Damage.Chance",
    0x3275DA8F: "Armor_Enemy_Damage",
    0x34217C49: "Multistrike.Chance",
    0x34E30709: "Cooldown_Spell_Modifier",
    0x3572D58D: "Manabarcontainer",
    0x3972D02A: "DamageMelee.Multiplier",
    0x39DD5800: "MovementSpeed_Percentage",
    0x39FCBE30: "LowManaRestore",
    0x3AFD70D3: "CheatDeath",
    0x3B2AC149: "Wisdom.Adder",
    0x3BB8DD4B: "DamageSchoolSusceptibility.DamageNormal",
    0x3C0D4867: "MovementSpeed.Base",
    0x3C58F6E2: "DamageSpell.Multiplier",
    0x3FBA3BEB: "Cooldown_LowHealthDodge",
    0x4036A4C9: "GravityMod",
    0x42C79B00: "Agility.Base",
    0x44105BF8: "Mount_MovementSpeed.Max",
    0x44BF38D3: "Constitution.Base",
    0x4961FCBA: "Intelligence.Base",
    0x49BCB141: "DamageRanged.Multiplier",
    0x4A36C689: "Cooldown_Rogue_Shadowstep",
    0x4BE05598: "Stealth",
    0x4D405C66: "PlayerIncreasedDexterity",
    0x4D6D1028: "DamageSchoolSusceptibility.DamageBlunt",
    0x4D787E5E: "ExperienceBonusMultiplier",
    0x4F847974: "DamageTypeSusceptibility.DamageMelee",
    0x4F8F4950: "Shapeshift_State",
    0x505CCF58: "DamageTypeSusceptibility.DamageSpell",
    0x5199DD12: "HealthRegenerationAbsolute",
    0x51A1B3AC: "Cooldown_Shapeshift_Ability3",
    0x52E440C9: "Cooldown_Spell_Fire",
    0x55A5FEA8: "DamageSchoolSusceptibility",
    0x587C995B: "DamageSusceptibility",
    0x59CD7F73: "Intelligence.Multiplier",
    0x5A7618E7: "Wisdom.Base",
    0x5ABC7540: "Stealth_MovementSpeed",
    0x5C319F5C: "Shapeshift_Duration.Display",
    0x5D89597E: "Shapeshift_DamageMultiplier",
    0x5DEFAE8C: "DamageSchoolSusceptibility.DamageAstral",
    0x5E7B0A62: "Ambush_DamageMultiplier",
    0x5F9086E6: "ManaSteal.Chance",
    0x5FF90C39: "DamageOverTime_Duration_Multiplier",
    0x60D64632: "Mana",
    0x612A63D6: "Shout_Multiplier",
    0x617771FB: "DamageTypeSusceptibility.DamageRanged",
    0x62100ADE: "Miss",
    0x6394EAB5: "ManaSteal",
    0x63B74BD5: "GravityMod.Adder",
    0x63F8BEE4: "WeaponType",
    0x6401BFE1: "Health.Max.Adder",
    0x65027F8F: "Agility",
    0x65BAABA5: "DamageSchoolSusceptibility.DamageSharp",
    0x66249156: "Mount_MovementSpeed",
    0x66AE3312: "Dexterity.Adder",
    0x68ED562C: "Oxygen",
    0x6A214C83: "MiningDamage.Adder",
    0x6CDEBE1A: "BombMultiplier",
    0x6DA2C7F9: "Dexterity.Multiplier",
    0x6E747F0C: "Shapeshift_Duration_Multiplier",
    0x72566DAA: "Health.Regeneration",
    0x73AEBB44: "Cooldown_Skill_Shapeshift",
    0x7480B8DE: "Health.Max.Base",
    0x76F628D8: "Cooldown_Spell_Holy",
    0x778A2FFD: "Strength.Adder",
    0x7B64715E: "Cooldown_Spell_Electric",
    0x7B99548C: "Stealth_Duration.Display",
    0x7C323E60: "Health.Max",
    0x7C725BB8: "JumpHeight",
    0x7E529719: "LowHealthIlluision",
    0x81211AC1: "DamageSchoolSusceptibility.DamageFire",
    0x814CA57E: "MiningSpeed",
    0x85D1AEAD: "Dexterity",
    0x865230D4: "Cooldown_HealingReceived",
    0x87C7DB12: "Stealth_Duration.Base",
    0x88883771: "DurabilityLossMultiplier",
    0x8A2DE1F7: "MovementSpeed",
    0x8A85E17C: "Multistrike.AdditionalStrikes",
    0x8BAC6AD2: "ElementMatch_Multiplier",
    0x8BF69D26: "DamageRanged",
    0x8DA4EF23: "Cooldown_Compass",
    0x8E302D99: "ElementMatch_Override",
    0x8F865A33: "Mount_MovementSpeed.Multiplier",
    0x8FFBE8D6: "MiningDamage.Base",
    0x901AAAEA: "PlayerIncreasedStrength",
    0x916FCA8E: "Dodge",
    0x9251AE98: "Mana.Max.Adder",
    0x9289E5A3: "DamageOverTime_Fire_DamageMultiplier",
    0x9388F2C6: "Strength.Base",
    0x938F2B5A: "Criticalstrike.Chance",
    0x939890C0: "Incoming_Damagemultiplier",
    0x945AD2A6: "Armor_Percentage",
    0x9630DD5B: "Cooldown_Rogue_Shadowstep_Modifier",
    0x9AC2E867: "LowHealthArmor",
    0x9B7CAA14: "PlayerIncreasedWisdom",
    0x9C67B6F0: "Armor.Multiplier",
    0x9CC8A62A: "RemainingPlayerIncreasedAttributes",
    0x9D478CCE: "DamageOverTime_Poison_DamageMultiplier",
    0x9D4858D2: "MovementSpeed.Max",
    0x9DB49BDD: "Constitution",
    0x9DB79A0B: "Mana.Max.Base",
    0xA10B1E03: "DamageMelee.Adder",
    0xA1CCC259: "PlayerIncreasedConstitution",
    0xA22B849C: "Stealth_Duration",
    0xA36E8B7F: "DamageMelee.BonusMod",
    0xA4E1FF1E: "Criticalstrike",
    0xA4F03203: "Constitution.Multiplier",
    0xA53372D0: "DamageSchoolSusceptibility.DamageHoly",
    0xADB35146: "Cooldown_LowHealthHeal",
    0xADDB4D05: "Agility.Multiplier",
    0xAFAD5348: "Fly_State",
    0xAFB095DA: "GravityMod.Base",
    0xAFF73420: "PlayerIncreasedAgility",
    0xB174B2FC: "Strength.Multiplier",
    0xB236C9AA: "Cooldown_Food",
    0xB2CC59CE: "Cooldown_LowManaRestore",
    0xB2F6D957: "ManaRegenerationAbsolute",
    0xB48ADC15: "LowHealthDodge",
    0xB6539797: "Heartcontainer",
    0xB6688613: "Shapeshift_Duration_Adder",
    0xB69F411D: "Dexterity.Base",
    0xB6F25D33: "DamageSpell.Base",
    0xB77B3E13: "Mana.Max",
    0xBA7853C1: "DamageSpell.Adder",
    0xBD0FA501: "DamageSchoolSusceptibility.DamageCutting",
    0xBD9ED884: "DamageSpell.BonusMod",
    0xBF27FEFC: "Armor",
    0xBFAFD280: "Cooldown_Shapeshift_Ability1",
    0xC323AFD2: "DamageRanged.Adder",
    0xC387368E: "Cooldown_Spell_Curse",
    0xC41AE466: "DamageMelee.Base",
    0xC47B3E9D: "Experience.Lifetime",
    0xC4F83765: "Cooldown_Totem",
    0xC583EE24: "Cooldown_Spell",
    0xCB7AF4C2: "ManaShield",
    0xCEDA2313: "Health",
    0xD033A890: "CharacterLevel",
    0xD0C14680: "Multistrike",
    0xD112A18D: "Cooldown_Shout_Modifier",
    0xD17982FA: "DamageSchoolSusceptibility.DamageCursed",
    0xD4F58FE5: "Wisdom",
    0xD5BDB2A5: "Leech",
    0xD5C63D33: "Shapeshift_Duration",
    0xD5D525CC: "Cooldown_Shout",
    0xD6B9E1D8: "Strength",
    0xD6F43939: "MovementSpeed.Adder",
    0xD7D8E6C3: "Intelligence",
    0xD8819F6E: "Cooldown_Trap",
    0xDB3BC80E: "Criticalstrike.DamageMultiplier",
    0xDE7DB7D3: "Shapeshift_Manacost_Reduction",
    0xDF4E6535: "AmbushOverride",
    0xE02CE52F: "Cooldown_RiftStability",
    0xE20656E7: "DamageSchoolSusceptibility.DamageIce",
    0xE30B6A70: "Cooldown_Rogue_Skills_Modifier",
    0xE349ACE6: "DamageSchoolSusceptibility.DamagePoison",
    0xE5A917C2: "Cooldown_Potion",
    0xE727774A: "Wisdom.Multiplier",
    0xE74EE319: "DamageRanged.BonusMod",
    0xE76FD9B2: "Mount_MovementSpeed.Base",
    0xE7AD2408: "WeaponSpecializationMultiplier",
    0xE882D62F: "Cooldown_Spell_Nature",
    0xE8D6AE27: "DoubleJump",
    0xEBA0BF47: "PlayerIncreasedIntelligence",
    0xEC0179DF: "Armor.Base",
    0xED186484: "BackstabMultiplier",
    0xEF2E32BC: "DamageTypeSusceptibility",
    0xF18A93ED: "Cooldown_Potion_Modifier",
    0xF1A8A580: "Cooldown_Spell_Ice",
    0xF2253525: "MiningDamage",
    0xF4446A22: "MiningDamage.Multiplier",
    0xF6207619: "Stealth_Duration.Adder",
    0xF69C17FB: "GravityMod.Multiplier",
    0xF6C50707: "DamageSchoolSusceptibility.DamageDaemonic",
    0xFB72BE86: "SelfInflicted_Healingmultiplier",
    0xFD64FB03: "WeaponSpecializationMultiplier.WeaponSpecialization_Type",
    0xFF0B7DCD: "JumpHeight.Max",
    0xFF6310DE: "Execute",
    0x0FB35231: "Armor_Enemy_DamageMultiplier",
    0x114E3F33: "DamageSharp",
    0x197F4704: "ExperienceScalingMultiplier",
    0x22A01FAE: "DamageNormal",
    0x390326F8: "SizeScalingMultiplier",
    0x399984BE: "DamageBlunt",
    0x44F76C69: "DamageAstral",
    0x50490F12: "Armor_Enemy",
    0x6D76AB34: "DamageCutting",
    0x7B56A0CA: "DamageIce",
    0x804FC7FB: "Armor_Enemy.Max",
    0x8839EE99: "Durability",
    0xA0A6BA2A: "DamageDaemonic",
    0xC0A60B47: "EnemyArmor_DamageMultiplier",
    0xC4671642: "DamageFire",
    0xC861401F: "DamageCursed",
    0xD9DAE4A8: "BonusMod",
    0xE0757E53: "DamageHoly",
    0xEC99EC53: "DamageScalingMultiplier",
    0xF4722809: "DamageThunder",
    0xFA516E03: "DamagePoison",
}

_ATTR_NAMES = None


def attr_names():
    """hash -> "Parent.Child" name, for all known attribute keys."""
    global _ATTR_NAMES
    if _ATTR_NAMES is None:
        _ATTR_NAMES = dict(ATTR_NAMES_BUILTIN)
        try:
            with open(_here(ATTR_NAME_FILE), "r", encoding="utf-8") as fh:
                _ATTR_NAMES.update({int(k): v
                                    for k, v in json.load(fh).items()})
        except Exception:
            pass
    return _ATTR_NAMES


# Names confirmed by other means, kept as a fallback when the JSON is
# missing. "durability" is corroborated by the dump's own vocabulary:
# crc32(lower("Durability")) == 0xC764ED49.
AV_KNOWN = {
    "ceda2313": "Health",
    "60d64632": "Mana",
    "0590c103": "Experience",
    "c764ed49": "Durability",
    "d033a890": "CharacterLevel",
    "a1ccc259": "PlayerIncreasedConstitution",
    "901aaaea": "PlayerIncreasedStrength",
    "9b7caa14": "PlayerIncreasedWisdom",
    "eba0bf47": "PlayerIncreasedIntelligence",
    "aff73420": "PlayerIncreasedAgility",
    "4d405c66": "PlayerIncreasedDexterity",
    "e02ce52f": "Cooldown_RiftStability",
}

# Short labels for the six attributes and the points pool, so the tree
# reads "STR" rather than "PlayerIncreasedStrength".
ATTR_SHORT = {
    "PlayerIncreasedConstitution": "CON",
    "PlayerIncreasedStrength": "STR",
    "PlayerIncreasedWisdom": "WIS",
    "PlayerIncreasedIntelligence": "INT",
    "PlayerIncreasedAgility": "AGI",
    "PlayerIncreasedDexterity": "DEX",
    "RemainingPlayerIncreasedAttributes": "attribute points",
    "CharacterLevel": "level",
}


def av_label(hexkey):
    """Readable label for a hashed attribute key, or None."""
    k = hexkey.lower()
    full = attr_names().get(int(k, 16)) or AV_KNOWN.get(k)
    if not full:
        return None
    short = ATTR_SHORT.get(full)
    return "%s  [%s]" % (short, full) if short else full


def stat_field_label(crc):
    """Name for an N field inside a stat array."""
    full = attr_names().get(int(crc))
    if full:
        return ATTR_SHORT.get(full, full)
    return AV_KNOWN.get("%08x" % int(crc))


# ----------------------------------------------------------------------
# Plain-English field names
#
# The format uses two- and three-letter keys everywhere. Confirmed
# meanings, with how each was established:
#
#   C   Coins           - the save read C = 1598 while the HUD showed
#                         1,598 gold. Direct observation.
#   AC  Defender Coins  - the second currency, confirmed by the user.
#   II  Item            - holds an item hash.
#   SC  Stack           - how many, a uint16 so 0-65535.
#   SI  Slot            - the slot index; hidden by default because the
#                         row label already says which slot it is.
#
# Both currencies are uint32 (BSON 0x14), so 99,986,140 and 99,999,999
# fit with room to spare. They were never missing - just unlabelled, and
# easy to scroll past as "C" and "AC".
FIELD_LABELS = {
    "C": "Coins",
    "AC": "Defender Coins",
    "II": "Item",
    "SC": "Stack",
    "SI": "Slot",
    "PI": "Item data",
    "N": "Stat",
    "V": "Value",
    "dCRC": "type id",
    "slotId": "character slot",
    "guid": "unique id",
    "TLSD": "Talents",
    "SUL": "Skills",
    "IBP": "Backpack",
    "IAB": "Action bar",
    "IEQ": "Armor",
    "VEQ": "Vanity",
    "PET": "Pets",
    "QB": "Quest data",
    "GG": "GG",
}


def field_label(key):
    """Plain-English name for a short engine key, or None."""
    return FIELD_LABELS.get(key)


# Sections that exist in the format but do nothing useful for a
# single-player save. Flagged in the tree so time isn't wasted on them.
SECTION_NOTES = {
    "Server Inventory Component":
        "mirror of Player Inventory, only used by a dedicated server",
    "Quest Component":
        "nested SNPY blob, not decoded",
    "price":
        "cosmetic cost record, editing it has no effect in game",
}

# Sections worth collapsing by default: bulky, rarely edited, or mirrors
# of data shown elsewhere.
COLLAPSE_BY_DEFAULT = {
    "Server Inventory Component",   # mirrors Player Inventory Component
    "CreationParameter",            # spawn position/orientation
    "PlayerCustomizationSelectorCRCs",
    "Quest Component",
    "Server Crafting Component",
    "RecipeKnowledgeList",
}
# NOT collapsed: "Impact Component" (shown as "Player Stats") holds the
# attributes. Collapsing it last turn hid the very labels that had just
# been decoded - they rendered correctly but were never on screen.

# Friendlier names for engine-internal component keys.
SECTION_RENAMES = {
    "Impact Component": "Player Stats",
    "AV": "Attributes",
}

# The six attributes in the order the game's own character sheet lists
# them. Anything not in this list keeps document order and sorts after.
ATTRIBUTE_ORDER = ["CON", "STR", "AGI", "DEX", "WIS", "INT"]

# Fields that carry no useful information in the tree.
HIDE_KEYS = {"SI"}          # slot index - already shown in the row label


ARRAY_LABELS = dict(EQUIP_ARRAYS)
ARRAY_LABELS.update(BAG_ARRAYS)

# AV stat blocks are stored in whatever order the engine serialised them,
# which reads as random noise in a tree view. Sorting by resolved name puts
# the ones we can name (health, mana, ...) first and alphabetises the rest,
# so the same stat is always in the same place between characters.
SORTED_CONTAINERS = {"AV"}


def display_order(nodes, array_key=None):
    """Row order for a container's children.

    Equipment and inventory arrays stay in SLOT order (SI), because slot
    number is meaningful - Helmet is always slot 0. Everything else in a
    stat block is sorted by name. Document order is preserved otherwise:
    reordering the file itself would change the bytes for no reason.
    """
    if array_key in EQUIP_ARRAYS or array_key in BAG_ARRAYS:
        def slot_of(n):
            if n["children"]:
                for ch in n["children"]:
                    if ch["key"] == "SI":
                        return ch["value"]
            return 1 << 30
        return sorted(nodes, key=slot_of)
    if nodes and all(is_hex_key(n["key"]) for n in nodes):
        # Attribute block order, requested explicitly:
        #   DEX, STR, WIS, CON, INT first, then everything else, with
        #   Cooldown_RiftStability pinned last because it is unrelated
        #   noise that happens to live in the same document.
        def rank(n):
            full = attr_names().get(int(n["key"], 16), "")
            short = ATTR_SHORT.get(full, "")
            if short in ATTRIBUTE_ORDER:
                return (0, ATTRIBUTE_ORDER.index(short), "")
            if full == "Cooldown_RiftStability":
                return (3, 0, "")
            label = crc_label(int(n["key"], 16)) or full
            return (1 if label else 2, 0, label or n["key"])
        return sorted(nodes, key=rank)
    return nodes


def is_hex_key(key):
    return (len(key) == 8
            and all(c in "0123456789abcdefABCDEF" for c in key))


def pretty_path(path):
    """Human-readable path. Internal paths carry a positional suffix so
    every node is unique (see bson_parse); strip it for display, keeping
    the index only where it carries meaning (array elements)."""
    out = []
    for step in path:
        m = re.match(r"^(.*)\[(\d+)\]$", step)
        if not m:
            out.append(step)
            continue
        key, idx = m.group(1), m.group(2)
        out.append(key if key else "[%s]" % idx)
    return ".".join(out)


def row_label(node, array_key=None):
    """Field-column text: resolve hashed keys and slot numbers to names."""
    key = node["key"]
    if is_hex_key(key):
        name = crc_label(int(key, 16)) or av_label(key)
        if name:
            return "%s  (%s)" % (name, key)
    # An array element. Real saves store these with an EMPTY key; some
    # arrays use "0","1",... instead. Handle both - checking only for the
    # empty case silently skipped slot naming on digit-keyed arrays.
    if node["children"] and (not key or key.isdigit()):
        si = ii = None
        for ch in node["children"]:
            if ch["key"] == "SI":
                si = ch["value"]
            elif ch["key"] == "II":
                ii = ch["value"]
        # A {N, V} pair inside a stat array - name it from N so the row
        # reads "health base = 680" instead of "(item) (2 fields)".
        nn = next((c["value"] for c in node["children"]
                   if c["key"] == "N"), None)
        vv = next((c["value"] for c in node["children"]
                   if c["key"] == "V"), None)
        if nn is not None:
            lbl = stat_field_label(nn)
            if lbl:
                return ("%s = %g" % (lbl, vv)) if vv is not None else lbl
        if si is not None:
            nm = slot_label(array_key, si)
            head = "[%d] %s" % (si, nm) if nm else "slot %d" % si
            item = item_name_for_crc(ii) if ii is not None else None
            return "%s - %s" % (head, item) if item else head
        return key or "(item)"
    if key in SECTION_RENAMES:
        return "%s  [%s]" % (SECTION_RENAMES[key], key)
    note = SECTION_NOTES.get(key)
    if note:
        return "%s  -- %s" % (key, note)
    plain = field_label(key)
    if plain:
        return "%s  [%s]" % (plain, key) if plain != key else key
    if key in ARRAY_LABELS:
        return "%s  (%s)" % (key, ARRAY_LABELS[key])
    return key



class BsonUnknownType(ValueError):
    def __init__(self, etype, key, offset):
        self.etype = etype
        self.key = key
        self.offset = offset
        super().__init__(
            "unsupported BSON type 0x%02X for key %r at offset %d - "
            "refusing to guess its length" % (etype, key, offset))


def bson_parse(buf, base=0, chain=None, path=()):
    """Parse one BSON document embedded in buf starting at offset base.
    Returns (nodes, total_len). Recurses into embedded documents/arrays."""
    if chain is None:
        chain = [base]
    total_len = struct.unpack_from("<i", buf, base)[0]
    pos = base + 4
    end_of_doc = base + total_len
    nodes = []
    while pos < end_of_doc - 1:
        etype = buf[pos]
        key_start = pos + 1
        nul = buf.index(b"\x00", key_start)
        key = buf[key_start:nul].decode("utf-8", "replace")
        vstart = nul + 1
        # Path component must be unique among siblings. Two things break
        # that: array elements have an EMPTY key, and some documents repeat
        # a key outright (a real save has "ICS" twice in the same parent).
        # Both get the element's position appended, so a path always
        # identifies exactly one node.
        seen_key = key if key else ""
        step = "%s[%d]" % (seen_key, len(nodes))
        # estart marks the type-byte of this element so it can be removed
        # whole from its parent array/document.
        node = {"key": key, "type": etype, "chain": list(chain),
                "index": len(nodes), "path": path + (step,),
                "estart": pos}

        if etype in (0x03, 0x04):  # embedded document / array
            sublen = struct.unpack_from("<i", buf, vstart)[0]
            vend = vstart + sublen
            # Array elements are stored with an EMPTY key, so every sibling
            # would otherwise share one path. That made "find this node
            # again" ambiguous: after an edit the tree restored selection to
            # the LAST path match, which is why clicking slot 3 threw you
            # down to slot 6. Disambiguate with the element's position.
            node["children"], _ = bson_parse(buf, vstart, chain + [vstart],
                                               path + (step,))
            node["value"] = None
        elif etype == 0x05:  # binary
            blen = struct.unpack_from("<i", buf, vstart)[0]
            node["subtype"] = buf[vstart + 4]
            vend = vstart + 5 + blen
            node["value"] = bytes(buf[vstart + 5:vend])
            node["children"] = None
        elif etype == 0x02:  # string
            slen = struct.unpack_from("<i", buf, vstart)[0]
            vend = vstart + 4 + slen
            node["value"] = bytes(buf[vstart + 4:vend - 1]).decode(
                "utf-8", "replace")
            node["children"] = None
        elif etype == 0x01:  # float32, NOT an 8-byte double - see notes
            vend = vstart + 4
            node["value"] = struct.unpack_from("<f", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x08:
            vend = vstart + 1
            node["value"] = bool(buf[vstart])
            node["children"] = None
        elif etype == 0x0A:  # null - no bytes to it
            vend = vstart
            node["value"] = None
            node["children"] = None
        elif etype == 0x09:
            vend = vstart + 8
            node["value"] = struct.unpack_from("<q", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x10:
            vend = vstart + 4
            node["value"] = struct.unpack_from("<i", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x12:
            vend = vstart + 8
            node["value"] = struct.unpack_from("<q", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x11:
            vend = vstart + 8
            node["value"] = struct.unpack_from("<Q", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x07:  # objectid, 12 raw bytes
            vend = vstart + 12
            node["value"] = bytes(buf[vstart:vend]).hex()
            node["children"] = None
        elif etype == 0x13:  # uint64 (ItemIndex)
            vend = vstart + 8
            node["value"] = struct.unpack_from("<Q", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x16:  # uint8 (level, gender, selection)
            vend = vstart + 1
            node["value"] = buf[vstart]
            node["children"] = None
        elif etype == 0x18:  # uint16 (SI slot index, SC stack count)
            vend = vstart + 2
            node["value"] = struct.unpack_from("<H", buf, vstart)[0]
            node["children"] = None
        elif etype == 0x14:  # confirmed via hex inspection: fixed 4 bytes,
            # looks like a CRC32 (key seen so far: "TemplateCRC"). Not in
            # EDITABLE_TYPES - the game likely validates this against the
            # data it covers, so changing it without recomputing the
            # correct checksum would probably fail that check.
            vend = vstart + 4
            node["value"] = struct.unpack_from("<I", buf, vstart)[0]
            node["children"] = None
        else:
            raise BsonUnknownType(etype, key, pos)

        node["vstart"], node["vend"] = vstart, vend
        nodes.append(node)
        pos = vend
    return nodes, total_len


def bson_find(nodes, path):
    """Find a node by its path tuple, searching recursively."""
    for n in nodes:
        if n["path"] == path:
            return n
        if n["children"]:
            hit = bson_find(n["children"], path)
            if hit:
                return hit
    return None


def bson_encode_scalar(node, new_value):
    etype = node["type"]
    if etype == 0x01:
        return struct.pack("<f", float(new_value))
    if etype == 0x02:
        enc = str(new_value).encode("utf-8") + b"\x00"
        return struct.pack("<i", len(enc)) + enc
    if etype == 0x05:
        # Binary: when the caller passes real bytes we allow the buffer to
        # grow or shrink (needed for knownRecipeIds add/remove). String
        # paths still refuse to grow so accidental text edits cannot
        # expand a fixed buffer the way the old mojibake bug did.
        if isinstance(new_value, (bytes, bytearray)):
            raw = bytes(new_value)
            return (struct.pack("<i", len(raw))
                    + bytes([node.get("subtype") or 0]) + raw)
        raw = str(new_value).encode("utf-8")
        old_len = node["vend"] - node["vstart"] - 5
        if len(raw) > old_len:
            raise ValueError(
                "this is a fixed-size buffer (%d bytes) - %r needs %d "
                "bytes and buffers can't grow, only strings can"
                % (old_len, new_value, len(raw)))
        return (struct.pack("<i", old_len) + bytes([node["subtype"]])
                + raw + b"\x00" * (old_len - len(raw)))
    if etype == 0x08:
        return bytes([1 if new_value else 0])
    if etype == 0x09:
        return struct.pack("<q", int(new_value))
    if etype == 0x10:
        v = int(new_value)
        if not -2**31 <= v < 2**31:
            raise ValueError("int32 out of range: %d" % v)
        return struct.pack("<i", v)
    if etype == 0x12:
        v = int(new_value)
        if not -2**63 <= v < 2**63:
            raise ValueError("int64 out of range: %d" % v)
        return struct.pack("<q", v)
    if etype == 0x11:
        v = int(new_value)
        if not 0 <= v < 2**64:
            raise ValueError("timestamp out of range: %d" % v)
        return struct.pack("<Q", v)
    if etype == 0x13:
        v = int(new_value)
        if not 0 <= v < 2**64:
            raise ValueError("uint64 out of range: %d" % v)
        return struct.pack("<Q", v)
    if etype == 0x14:
        # uint32: coins, playtime, slotId, price, and also II-style hashes
        # when written through the generic field editor. Full 0..2^32-1.
        v = int(new_value)
        if v < 0:
            raise ValueError("uint32 cannot be negative")
        if v > 0xFFFFFFFF:
            raise ValueError("this field is a 32-bit unsigned integer: "
                             "0–4294967295, got %d" % v)
        return struct.pack("<I", v)
    if etype == 0x16:
        v = int(new_value)
        if not 0 <= v <= 255:
            raise ValueError("this field is one byte: 0-255, got %d" % v)
        return bytes([v])
    if etype == 0x18:
        v = int(new_value)
        if not 0 <= v <= 65535:
            raise ValueError("this field is two bytes: 0-65535, got %d" % v)
        return struct.pack("<H", v)
    raise ValueError("editing BSON type 0x%02X isn't supported" % etype)


def node_expected_value(node, new_value):
    """What node["value"] should read back as after bson_patch() writes
    new_value into this node, mirroring bson_encode_scalar's encoding
    and bson_parse's decoding for each type.

    This is NOT the same as new_value itself: a float32 round-trip can
    change the exact bits, a fixed-size binary buffer gets zero-padded
    to its old length, and numeric fields get coerced to int/bool. A
    write-verification step that compared hit["value"] directly against
    the raw new_value would report false failures on any of those.
    """
    etype = node["type"]
    if etype == 0x01:  # float32 - round-trip through the same precision
        return struct.unpack("<f", struct.pack("<f", float(new_value)))[0]
    if etype == 0x02:  # string - encode_scalar just does str(new_value)
        return str(new_value)
    if etype == 0x05:  # binary
        # Bytes path may grow/shrink (knownRecipeIds); string path still
        # zero-pads to the original fixed buffer length.
        if isinstance(new_value, (bytes, bytearray)):
            return bytes(new_value)
        raw = str(new_value).encode("utf-8")
        old_len = node["vend"] - node["vstart"] - 5
        return bytes(raw) + b"\x00" * (old_len - len(raw))
    if etype == 0x08:  # bool
        return bool(new_value)
    if etype in (0x09, 0x10, 0x11, 0x12, 0x13, 0x14, 0x16, 0x18):
        return int(new_value)
    return new_value


def bson_patch(buf, node, new_value):
    """Mutate buf in place: write new_value into node's slot and, if the
    encoded size changed, bump every enclosing document/array's own
    length-prefix field so the whole tree stays internally consistent.
    Returns the size delta (0 for same-size edits like numbers)."""
    new_bytes = bson_encode_scalar(node, new_value)
    old_len = node["vend"] - node["vstart"]
    delta = len(new_bytes) - old_len
    buf[node["vstart"]:node["vend"]] = new_bytes
    if delta:
        for dstart in node["chain"]:
            cur = struct.unpack_from("<i", buf, dstart)[0]
            struct.pack_into("<i", buf, dstart, cur + delta)
    return delta


def bson_insert_float(buf, parent_node, hexkey, value):
    """Add a new float32 element to a document that doesn't have it yet.

    The save is SPARSE - it stores only the stats a character actually
    has. A level-3 character's AV document holds 11 of the 218 known
    fields; the rest are absent, meaning "default", not "zero". So there
    is no row to click for Armor or Leech until one is created.

    Inserts just before the parent document's terminating 0x00 and grows
    every enclosing length prefix, exactly as bson_patch does for a
    size-changing edit.
    """
    element = b"\x01" + hexkey.encode("ascii") + b"\x00" + \
        struct.pack("<f", float(value))
    # parent_node["vstart"] is the document's own int32 length prefix.
    doc_start = parent_node["vstart"]
    doc_len = struct.unpack_from("<i", buf, doc_start)[0]
    insert_at = doc_start + doc_len - 1        # before the 0x00 terminator
    buf[insert_at:insert_at] = element
    delta = len(element)
    # This document's own length, then every ancestor's.
    struct.pack_into("<i", buf, doc_start, doc_len + delta)
    for dstart in parent_node["chain"]:
        if dstart == doc_start:
            continue
        cur = struct.unpack_from("<i", buf, dstart)[0]
        struct.pack_into("<i", buf, dstart, cur + delta)
    return delta


def bson_insert_element(buf, parent_node, element_bytes):
    """Generalized version of bson_insert_float: splice a fully-encoded
    raw element (type byte + key + \\0 + value bytes) into parent_node (a
    document or array) just before its terminating 0x00, and grow every
    enclosing length prefix to match. Returns the size delta.

    Verified against a real save: inserting a new {SI,II,SC} array
    element this way, then re-parsing, re-wrapping (zstd+snappy) and
    rebuilding the container, produces byte-identical round-trips with
    valid header/data CRCs.
    """
    doc_start = parent_node["vstart"]
    doc_len = struct.unpack_from("<i", buf, doc_start)[0]
    insert_at = doc_start + doc_len - 1        # before the 0x00 terminator
    buf[insert_at:insert_at] = element_bytes
    delta = len(element_bytes)
    struct.pack_into("<i", buf, doc_start, doc_len + delta)
    for dstart in parent_node["chain"]:
        if dstart == doc_start:
            continue
        cur = struct.unpack_from("<i", buf, dstart)[0]
        struct.pack_into("<i", buf, dstart, cur + delta)
    return delta


def bson_remove_element(buf, parent_node, child_node):
    """Remove one child element from a document/array parent.

    Shrinks parent_node and every enclosing length prefix by the element's
    full byte span (type + key + value). child_node must carry estart/vend
    from bson_parse. Returns the (negative) size delta.
    """
    estart = child_node.get("estart")
    vend = child_node.get("vend")
    if estart is None or vend is None:
        raise ValueError("child node missing estart/vend — re-parse first")
    if not (parent_node["vstart"] <= estart < vend <= parent_node["vend"]):
        raise ValueError("child element is not inside parent document")
    delta = estart - vend  # negative
    del buf[estart:vend]
    doc_start = parent_node["vstart"]
    doc_len = struct.unpack_from("<i", buf, doc_start)[0]
    struct.pack_into("<i", buf, doc_start, doc_len + delta)
    for dstart in parent_node["chain"]:
        if dstart == doc_start:
            continue
        # Ancestors above the splice point need their length fixed; any
        # chain entry at/after estart has shifted — chain stores starts
        # from the pre-edit buffer, so only touch starts < estart.
        if dstart < estart:
            cur = struct.unpack_from("<i", buf, dstart)[0]
            struct.pack_into("<i", buf, dstart, cur + delta)
    return delta


def bson_encode_array_element(etype, key, value_bytes):
    """type byte + key + \\0 + value, ready to hand to bson_insert_element.
    Array elements use an empty key (key="")."""
    return bytes([etype]) + key.encode("ascii") + b"\x00" + value_bytes


def bson_encode_plain_item_body(si, ii_hash, sc_count):
    """The inner {SI,II,SC} document body for a plain (non-equipment,
    no PI sub-document) item entry - the shape every backpack/hotbar/
    pet slot uses when it just holds a stack of something, no unique
    per-instance state. Returns the full length-prefixed document bytes,
    ready to wrap with bson_encode_array_element(0x03, "", ...)."""
    inner = (b"\x18SI\x00" + struct.pack("<H", si & 0xFFFF)
             + b"\x14II\x00" + struct.pack("<I", ii_hash & 0xFFFFFFFF)
             + b"\x18SC\x00" + struct.pack("<H", sc_count & 0xFFFF))
    doclen = 4 + len(inner) + 1
    return struct.pack("<i", doclen) + inner + b"\x00"


def bson_insert_plain_item(buf, array_node, si, ii_hash, sc_count):
    """Insert a brand-new {SI,II,SC} entry into a bag-style array (IBP,
    IAB, PET, or an equip array missing a slot index outright) that
    doesn't have this slot yet. Not for slots that need a PI
    sub-document (unique-instance gear, pets with individual state) -
    that needs a TemplateCRC/ItemIndex this tool has no source for
    beyond copying an existing populated PI elsewhere in the same save.
    """
    body = bson_encode_plain_item_body(si, ii_hash, sc_count)
    element = bson_encode_array_element(0x03, "", body)
    return bson_insert_element(buf, array_node, element)


def bson_insert_document(buf, parent_node, key, field_bytes_list):
    """Insert a brand-new sub-document element (key + a document made of
    the given already-encoded child elements) into parent_node. Used for
    things like adding a QS {T,V} state document from scratch."""
    inner = b"".join(field_bytes_list)
    doclen = 4 + len(inner) + 1
    body = struct.pack("<i", doclen) + inner + b"\x00"
    element = bytes([0x03]) + key.encode("ascii") + b"\x00" + body
    return bson_insert_element(buf, parent_node, element)


def bson_try_parse(buf, base, guess_type, width_fn, chain=None):
    """Like bson_parse, but every occurrence of guess_type has its byte
    width decided by width_fn(buf, vstart) -> vend, instead of raising.
    width_fn may itself raise to reject an implausible guess (e.g. a
    length-prefix hypothesis reading a nonsense length). Used to test
    whether a candidate encoding for an unknown type is consistent with
    the document's own declared length. Returns count of fields guessed."""
    if chain is None:
        chain = [base]
    total_len = struct.unpack_from("<i", buf, base)[0]
    pos = base + 4
    end_of_doc = base + total_len
    guessed = 0
    while pos < end_of_doc - 1:
        etype = buf[pos]
        key_start = pos + 1
        nul = buf.index(b"\x00", key_start)
        key = buf[key_start:nul].decode("utf-8", "replace")
        vstart = nul + 1
        if etype == guess_type:
            vend = width_fn(buf, vstart)
            guessed += 1
        elif etype in (0x03, 0x04):
            sublen = struct.unpack_from("<i", buf, vstart)[0]
            vend = vstart + sublen
            guessed += bson_try_parse(buf, vstart, guess_type, width_fn,
                                       chain + [vstart])
        elif etype == 0x05:
            blen = struct.unpack_from("<i", buf, vstart)[0]
            vend = vstart + 5 + blen
        elif etype == 0x02:
            slen = struct.unpack_from("<i", buf, vstart)[0]
            vend = vstart + 4 + slen
        elif etype == 0x01:
            vend = vstart + 4
        elif etype == 0x08:
            vend = vstart + 1
        elif etype == 0x0A:
            vend = vstart
        elif etype == 0x09:
            vend = vstart + 8
        elif etype == 0x10:
            vend = vstart + 4
        elif etype == 0x12:
            vend = vstart + 8
        elif etype == 0x11:
            vend = vstart + 8
        elif etype == 0x07:
            vend = vstart + 12
        elif etype == 0x13:
            vend = vstart + 8
        elif etype == 0x14:
            vend = vstart + 4
        elif etype == 0x16:
            vend = vstart + 1
        elif etype == 0x18:
            vend = vstart + 2
        else:
            raise ValueError("hit a DIFFERENT unknown type 0x%02X for key "
                              "%r at offset %d while probing"
                              % (etype, key, pos))
        pos = vend
        if pos > end_of_doc - 1 or pos < vstart:
            raise ValueError("ran past the document terminator")
    if pos != end_of_doc - 1 or buf[pos] != 0:
        raise ValueError("did not land cleanly on the document terminator")
    return guessed


def bson_probe(buf, base, guess_type):
    """Try a spread of hypotheses for an unknown type's encoding and
    report which ones let the WHOLE document parse cleanly to its own
    declared end. Returns a list of (label, sample_bytes_or_None, count)."""
    hits = []

    for cand in range(1, 41):
        def f(b, v, w=cand):
            return v + w
        try:
            n = bson_try_parse(buf, base, guess_type, f)
            hits.append(("fixed %d bytes" % cand, cand, n))
        except Exception:
            continue

    # length-prefixed hypotheses: int32 length header (+ maybe 1 subtype
    # byte, like Binary) followed by that many bytes.
    for extra, label in ((0, "int32-length-prefixed (no subtype byte)"),
                          (1, "int32-length-prefixed + 1 subtype byte")):
        def f(b, v, extra=extra):
            L = struct.unpack_from("<i", b, v)[0]
            if not 0 <= L <= 8192:
                raise ValueError("implausible length %d" % L)
            return v + 4 + extra + L
        try:
            n = bson_try_parse(buf, base, guess_type, f)
            hits.append((label, None, n))
        except Exception:
            continue

    return hits


def hex_dump(data, base_offset=0):
    lines = []
    for row in range(0, len(data), 16):
        seg = data[row:row + 16]
        hexs = " ".join("%02X" % b for b in seg)
        asc = "".join(chr(b) if 32 <= b <= 126 else "." for b in seg)
        lines.append("  %06X  %-47s  %s" % (base_offset + row, hexs, asc))
    return "\n".join(lines)


class Container:
    def __init__(self, raw):
        if len(raw) < HEADER_SIZE or raw[:4] != MAGIC:
            raise ValueError("not a KSC1 save file")
        self.raw = raw
        self.count = struct.unpack_from("<I", raw, 4)[0]
        self.header_crc = struct.unpack_from("<Q", raw, 8)[0]
        self.data_crc = struct.unpack_from("<Q", raw, 16)[0]
        end = HEADER_SIZE + self.count * ENTRY_SIZE
        if end > len(raw):
            raise ValueError("entry table runs past the end of the file")
        self.table = raw[HEADER_SIZE:end]
        self.entries = []
        pos = end
        for i in range(self.count):
            o = i * ENTRY_SIZE
            ident, tag, size = struct.unpack_from("<I4sI", self.table, o)
            self.entries.append({"index": i, "id": ident, "tag": tag,
                                  "size": size, "offset": pos})
            pos += size
        self.blob = raw[end:]

    def chunk(self, e):
        return self.raw[e["offset"]:e["offset"] + e["size"]]

    def verify(self):
        return (crc64(self.table) == self.header_crc,
                crc64(self.blob) == self.data_crc)


def rebuild_container(entries):
    table = bytearray()
    blob = bytearray()
    for ident, tag, payload in entries:
        table += struct.pack("<I4sI", ident, tag, len(payload))
        blob += payload
    out = bytearray(MAGIC)
    out += struct.pack("<I", len(entries))
    out += struct.pack("<Q", crc64(bytes(table)))
    out += struct.pack("<Q", crc64(bytes(blob)))
    out += table
    out += blob
    return bytes(out)


def retarget_universe(data, slot):
    """Return universe-file bytes rewritten for another universe slot.

    The top byte of each entry id is the universe slot (PKSS is always 0),
    so renaming the file alone leaves the game unable to see it.
    """
    c = Container(data)
    entries = []
    for e in c.entries:
        ident = e["id"]
        if e["tag"] != b"PKSS":
            ident = (ident & 0x00FFFFFF) | (slot << 24)
        entries.append((ident, e["tag"], c.chunk(e)))
    return rebuild_container(entries)


def load_container(path):
    with open(path, "rb") as fh:
        return Container(fh.read())


def iter_docs(c, dctx):
    for e in c.entries:
        chunk = c.chunk(e)
        try:
            doc, kind = unwrap(chunk, dctx)
        except Exception as exc:
            yield e, None, None, str(exc)
            continue
        yield e, doc, kind, None


# ----------------------------------------------------------------------
# locating save files


def steam_roots():
    """Every Steam install folder found on this machine, de-duplicated.

    Windows: the registry entry Steam writes (so a Steam on D:\\ is found),
    plus the default Program Files location.
    Linux: native Steam (~/.local/share/Steam and the ~/.steam symlinks),
    the Flatpak build, and the Snap build - Nobara/Fedora/Ubuntu/Arch/
    SteamOS all end up in one of these.
    macOS: ~/Library/Application Support/Steam.
    """
    home = os.path.expanduser("~")
    cands = []
    if sys.platform == "win32":
        try:
            import winreg
            for hive, sub in (
                    (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                    (winreg.HKEY_LOCAL_MACHINE,
                     r"SOFTWARE\WOW6432Node\Valve\Steam")):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        for name in ("SteamPath", "InstallPath"):
                            try:
                                cands.append(winreg.QueryValueEx(key, name)[0])
                            except OSError:
                                pass
                except OSError:
                    pass
        except ImportError:
            pass
        for env in ("ProgramFiles(x86)", "ProgramFiles"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Steam"))
        cands.append(r"C:\Program Files (x86)\Steam")
    elif sys.platform == "darwin":
        cands.append(os.path.join(home, "Library", "Application Support",
                                  "Steam"))
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(
            home, ".local", "share")
        cands += [
            os.path.join(xdg, "Steam"),
            os.path.join(home, ".local", "share", "Steam"),
            os.path.join(home, ".steam", "steam"),
            os.path.join(home, ".steam", "root"),
            os.path.join(home, ".steam", "debian-installation"),
        ]
        flatpak = os.path.join(home, ".var", "app", "com.valvesoftware.Steam")
        cands += [
            os.path.join(flatpak, ".local", "share", "Steam"),
            os.path.join(flatpak, ".steam", "steam"),
        ]
        cands.append(os.path.join(home, "snap", "steam", "common",
                                  ".local", "share", "Steam"))
    out = []
    seen = set()
    for c in cands:
        if not c:
            continue
        c = os.path.normpath(c)
        if not os.path.isdir(c):
            continue
        # A real Steam folder has steamapps/ and/or userdata/ in it
        if not (os.path.isdir(os.path.join(c, "steamapps"))
                or os.path.isdir(os.path.join(c, "userdata"))):
            continue
        # ~/.steam/steam is normally a symlink to ~/.local/share/Steam -
        # compare real paths so the same folder isn't listed twice.
        key = os.path.normcase(os.path.realpath(c))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def steam_library_roots():
    """Every Steam *library* folder (Steam's own, plus any extra drives or
    partitions listed in libraryfolders.vdf). Games live in
    <library>/steamapps/common/ and Proton prefixes in
    <library>/steamapps/compatdata/."""
    libs = []
    seen = set()

    def add(p):
        if not p:
            return
        p = os.path.normpath(p)
        if not os.path.isdir(p):
            return
        key = os.path.normcase(os.path.realpath(p))
        if key not in seen:
            seen.add(key)
            libs.append(p)

    for root in steam_roots():
        add(root)
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        if not os.path.isfile(vdf):
            continue
        try:
            with open(vdf, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except OSError:
            continue
        # Modern Steam: "path" "<folder>". Old Steam: "1" "<folder>".
        # VDF escapes backslashes ("D:\\Games") - undo that on Windows;
        # it's a no-op on Linux paths.
        for m in re.finditer(r'"path"\s*"([^"]+)"', text):
            add(m.group(1).replace("\\\\", "\\"))
        for m in re.finditer(r'"\d+"\s*"((?:/|[A-Za-z]:)[^"]*)"', text):
            add(m.group(1).replace("\\\\", "\\"))
    return libs


def candidate_roots():
    userprofile = os.environ.get("USERPROFILE", "")
    seen_dirs = set()

    # Steam Cloud copies: <steam>/userdata/<steamid>/374040/remote.
    # Same layout on Windows and Linux. On Linux the game runs under
    # Proton, but Steam still keeps the cloud saves in this folder.
    for steam_root in steam_roots():
        pattern = os.path.join(steam_root, "userdata", "*", STEAM_APPID,
                               "remote")
        for path in sorted(glob.glob(pattern)):
            key = os.path.realpath(path)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            steam_id = os.path.basename(os.path.dirname(os.path.dirname(path)))
            yield ("Steam Cloud (id %s)" % steam_id, path)

    # Local saves (Steam Cloud off). Windows keeps these in
    # %USERPROFILE%\Saved Games\portal_knights; under Proton the same
    # folder lives inside the game's private Windows prefix.
    locals_ = []
    if userprofile:
        locals_.append(("Local (Steam Cloud off)",
                        os.path.join(userprofile, "Saved Games",
                                     "portal_knights")))
    for lib in steam_library_roots():
        locals_.append((
            "Local (Steam Cloud off, Proton)",
            os.path.join(lib, "steamapps", "compatdata", STEAM_APPID, "pfx",
                         "drive_c", "users", "steamuser", "Saved Games",
                         "portal_knights")))
    for label, local in locals_:
        if not os.path.isdir(local):
            continue
        key = os.path.realpath(local)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        yield (label, local)
        guest = os.path.join(local, "Guest")
        if os.path.isdir(guest):
            yield ("Guest / Player 2", guest)


def parse_save_filename(fname):
    """Classify a Portal Knights remote/save filename.

    Local saves are 16 hex digits (8 bytes). Steam community / shared
    universe+world files are often 32 hex digits (16 bytes), e.g.
      030000000000000061f77bab00000000
      0400000004000205287f3c7400000000
    with a Steam-id-like hash in the middle.

    Returns dict with keys:
      type, universe, location, location_name, label, community (bool)
    """
    base = os.path.basename(fname).lower()
    if "." in base:
        base = base.split(".")[0]
    if len(base) not in (16, 32) or any(c not in "0123456789abcdef" for c in base):
        return {"type": "unknown", "universe": None, "location": None,
                "location_name": None, "label": base, "community": False}
    try:
        raw = bytes.fromhex(base)
    except ValueError:
        return {"type": "unknown", "universe": None, "location": None,
                "location_name": None, "label": base, "community": False}
    community = len(raw) == 16  # 32 hex digits
    ftype = raw[0]
    if ftype == FILE_TYPE_OPTIONS and not community:
        return {"type": "options", "universe": None, "location": None,
                "location_name": None, "community": False,
                "label": "Options / system (0000…) — not characters"}
    if ftype == FILE_TYPE_CHAR and not community:
        return {"type": "character", "universe": None, "location": None,
                "location_name": None, "community": False,
                "label": "Characters (all 9 slots)"}
    if ftype == FILE_TYPE_CHAR_BAK and not community:
        return {"type": "character_backup", "universe": None, "location": None,
                "location_name": None, "community": False,
                "label": "Characters backup (0200…)"}
    if ftype == FILE_TYPE_UNIVERSE:
        # Local: last byte is slot. Community: slot still near the start;
        # trailing bytes are a share hash (e.g. 61f77bab).
        if community:
            slot = raw[7]  # same offset as local 8-byte layout for first half
            share = base[16:24] if len(base) >= 24 else ""
            return {"type": "universe", "universe": slot, "location": None,
                    "location_name": None, "community": True,
                    "label": "Community universe slot %d (%s)" % (slot, share)}
        slot = raw[7]
        return {"type": "universe", "universe": slot, "location": None,
                "location_name": None, "community": False,
                "label": "Universe slot %d" % slot}
    if ftype == FILE_TYPE_WORLD:
        # Byte 4 = universe id on local files. Community layout keeps that
        # in the first 8 bytes; location codes still trail.
        universe = raw[4]
        # Location: try trailing 5 then 3 hex digits of the *first* 16 chars
        # for local, or of the whole name for community.
        head = base[:16]
        trailing5 = int(head[-5:], 16)
        trailing3 = int(head[-3:], 16)
        if trailing5 in WORLD_LOCATIONS:
            loc = trailing5
        elif trailing3 in WORLD_LOCATIONS:
            loc = trailing3
        else:
            loc = trailing3
        name = WORLD_LOCATIONS.get(loc)
        tag = "Community world" if community else "World"
        label = "%s U%d · %s" % (tag, universe, name or ("0x%X" % loc))
        return {"type": "world", "universe": universe, "location": loc,
                "location_name": name, "label": label, "community": community}
    if ftype == FILE_TYPE_SERVER_SESSION and not community:
        return {"type": "server_session", "universe": None, "location": None,
                "location_name": None, "community": False,
                "label": "Dedicated server session (0500…) — auto-generated"}
    if ftype == FILE_TYPE_MISC and not community:
        return {"type": "misc", "universe": None, "location": None,
                "location_name": None, "community": False,
                "label": "Misc system file (0600…)"}
    return {"type": "unknown", "universe": None, "location": None,
            "location_name": None, "community": community,
            "label": "Unknown type 0x%02X (%s)" % (ftype, base)}


def find_saves():
    """Scan every file in known save roots (not just character slots).

    Returns list of (source_label, root, fname, full_path, info, mtime)
    where info is the dict from parse_save_filename and mtime is st_mtime
    (0 if unavailable).
    """
    found = []
    seen = set()
    for label, root in candidate_roots():
        if not os.path.isdir(root):
            continue
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for fname in names:
            full = os.path.join(root, fname)
            if not os.path.isfile(full):
                continue
            # Skip obvious non-saves
            if fname.startswith(".") or fname.endswith(
                    (".bak", ".json", ".txt", ".bin", ".py", ".md", ".png",
                     ".jpg", ".log")):
                continue
            # Local = 16 hex digits; community/shared = 32 hex digits
            base = fname.lower()
            if len(base) not in (16, 32) or any(
                    c not in "0123456789abcdef" for c in base):
                continue
            key = os.path.normcase(os.path.realpath(full))
            if key in seen:
                continue
            seen.add(key)
            info = parse_save_filename(fname)
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                mtime = 0.0
            found.append((label, root, fname, full, info, mtime))
    # Default order: newest first (helps Worlds tab and the combo)
    found.sort(key=lambda r: r[5], reverse=True)
    return found


def find_saves_of_type(type_name):
    """Convenience filter over find_saves()."""
    return [s for s in find_saves() if s[4]["type"] == type_name]


def extract_universe_name(doc):
    """Pull the display name out of a UniverseHeaderData (USHD) BSON doc.

    The binary name field is often packed as:
        short_code \\0 alt_path \\0 padding
    e.g. b'AIW\\x00y/Glitched Mannequin World\\x00…'

    The in-game list shows the *short* code (AIW, More Trophies, …), not the
    longer path-like segment. Prefer the first non-empty segment; if a later
    segment looks more like a title (spaces, no slash) use that instead.
    """
    if not doc:
        return None

    def pick_best(parts):
        if not parts:
            return None
        # Prefer first segment when it is a short display code
        first = parts[0]
        if len(first) <= 24 and "/" not in first:
            return first
        # Otherwise prefer a segment with spaces (human title) over path-like
        titled = [p for p in parts if " " in p and "/" not in p]
        if titled:
            titled.sort(key=len, reverse=True)
            return titled[0]
        # Fall back to longest
        parts = sorted(parts, key=len, reverse=True)
        return parts[0]

    for start, length, text in find_name_fields(doc):
        raw = doc[start:start + length]
        parts = [p.decode("utf-8", "replace").strip()
                 for p in raw.split(b"\x00") if p.strip()]
        best = pick_best(parts)
        if best:
            return best
    pos = 0
    while True:
        i = doc.find(b"\x02name\x00", pos)
        if i < 0:
            break
        pos = i + 1
        if i + 9 > len(doc):
            continue
        slen = struct.unpack_from("<I", doc, i + 6)[0]
        sstart = i + 10
        if sstart + slen > len(doc) or slen < 1:
            continue
        text = doc[sstart:sstart + slen - 1].decode("utf-8", "replace").strip()
        if text:
            return text
    return None


def extract_universe_gameplay_mode(doc):
    """Return USHD.gameplayMode string if present (e.g. 'Creative'), else None.

    Authoritative Creative vs Adventure flag for the whole universe.
    World filenames still use story location ids, so this must be read
    from the parent universe file — not inferred from the world path.
    """
    if not doc:
        return None
    try:
        nodes, _ = bson_parse(bytearray(doc))
    except Exception:
        return None
    for n in _walk(nodes):
        if n.get("key") == "gameplayMode" and n.get("children") is None:
            v = n.get("value")
            if isinstance(v, str) and v.strip():
                return v.strip()
    # Fallback: raw scan for BSON string field
    marker = b"\x02gameplayMode\x00"
    i = doc.find(marker)
    if i >= 0:
        try:
            slen = struct.unpack_from("<I", doc, i + len(marker))[0]
            sstart = i + len(marker) + 4
            text = doc[sstart:sstart + slen - 1].decode("utf-8", "replace").strip()
            if text:
                return text
        except Exception:
            pass
    return None


def extract_cipi_islands(doc):
    """Parse CIPI CustomIslandPlanetInfo → list of island slot dicts.

    Each dict: clusterId, islandId, name, templateId, themeCRC, location
    where location = (clusterId << 8) | islandId when both are ints
    (matches world filename trailing location code).
    """
    out = []
    if not doc:
        return out
    try:
        nodes, _ = bson_parse(bytearray(doc))
    except Exception:
        return out

    def _name_from_island(kids):
        name = ""
        template = ""
        theme = None
        iid = None
        for ch in kids or []:
            k = ch.get("key")
            if k == "islandId" and ch.get("children") is None:
                try:
                    iid = int(ch.get("value"))
                except (TypeError, ValueError):
                    pass
            elif k == "islandTemplateId" and ch.get("children") is None:
                v = ch.get("value")
                if isinstance(v, str):
                    template = v
            elif k == "islandThemeCRC" and ch.get("children") is None:
                try:
                    theme = int(ch.get("value"))
                except (TypeError, ValueError):
                    pass
            elif k == "islandName" and ch.get("children"):
                for sub in ch["children"]:
                    if sub.get("key") != "name":
                        continue
                    val = sub.get("value")
                    if isinstance(val, (bytes, bytearray)):
                        # Binary (0x05) is common — 64-byte padded name
                        name = val.split(b"\x00")[0].decode(
                            "utf-8", "replace").strip()
                    elif isinstance(val, str):
                        name = val.split("\x00")[0].strip()
                    # Some builds nest another {name: …} layer
                    if not name and sub.get("children"):
                        for sub2 in sub["children"]:
                            if sub2.get("key") == "name":
                                v2 = sub2.get("value")
                                if isinstance(v2, (bytes, bytearray)):
                                    name = v2.split(b"\x00")[0].decode(
                                        "utf-8", "replace").strip()
                                elif isinstance(v2, str):
                                    name = v2.split("\x00")[0].strip()
        return iid, name, template, theme

    # Walk cluster → islands arrays
    for n in _walk(nodes):
        if n.get("key") != "islandClusters" or not n.get("children"):
            continue
        for cl in n["children"]:
            if not cl.get("children"):
                continue
            cid = None
            islands_node = None
            for ch in cl["children"]:
                if ch.get("key") == "clusterId" and ch.get("children") is None:
                    try:
                        cid = int(ch.get("value"))
                    except (TypeError, ValueError):
                        pass
                elif ch.get("key") == "islands":
                    islands_node = ch
            if islands_node is None or not islands_node.get("children"):
                continue
            for isl in islands_node["children"]:
                if not isl.get("children"):
                    continue
                iid, name, template, theme = _name_from_island(isl["children"])
                if iid is None:
                    continue
                loc = None
                if cid is not None and iid is not None:
                    loc = ((cid & 0xFF) << 8) | (iid & 0xFF)
                out.append({
                    "clusterId": cid,
                    "islandId": iid,
                    "name": name,
                    "templateId": template,
                    "themeCRC": theme,
                    "location": loc,
                })
    return out


def resolve_world_display_name(info, universe_meta=None, dctx=None,
                               save_rows=None):
    """Best label for a world: CIPI custom name for Creative, else story loc.

    Creative world files still carry story location codes in the filename
    (e.g. 0xA0B → Tomb Of C'Thiris), but the player-visible name is
    CIPI.islandName on the parent universe (e.g. 'canyoufindthis' or
    'Blueprint'). Returns e.g. 'canyoufindthis [Creative]'.
    """
    loc = info.get("location") if info else None
    story = (info.get("location_name") if info else None) or None
    uslot = info.get("universe") if info else None
    umeta = None
    if universe_meta and uslot is not None:
        umeta = universe_meta.get(uslot)
    # Lazy-load universe meta when caller has saves + dctx but no cache yet
    if umeta is None and dctx is not None and save_rows and uslot is not None:
        for row in save_rows:
            ui = row[4]
            if ui.get("type") != "universe" or ui.get("universe") != uslot:
                continue
            if ui.get("community") and info.get("community"):
                pass  # allow
            elif ui.get("community") != info.get("community"):
                continue
            try:
                uc = load_container(row[3])
            except Exception:
                continue
            gameplay_mode = None
            cipi_by_loc = {}
            for e in uc.entries:
                if e.get("tag") == b"USHD":
                    try:
                        doc, _ = unwrap(uc.chunk(e), dctx)
                        gameplay_mode = extract_universe_gameplay_mode(doc)
                    except Exception:
                        pass
                elif e.get("tag") == b"CIPI":
                    try:
                        doc, _ = unwrap(uc.chunk(e), dctx)
                        for isl in extract_cipi_islands(doc):
                            lc = isl.get("location")
                            if lc is not None:
                                cipi_by_loc[lc] = isl
                    except Exception:
                        pass
            umeta = {"gameplay_mode": gameplay_mode, "cipi": cipi_by_loc,
                     "path": row[3]}
            if universe_meta is not None:
                universe_meta[uslot] = umeta
            break
    if umeta and umeta.get("gameplay_mode") == "Creative":
        cipi_map = umeta.get("cipi") or {}
        cipi = cipi_map.get(loc) or {}
        # Fuzzy match when exact location key differs (cluster packing)
        if loc is not None and not (cipi.get("name") or "").strip():
            candidates = []
            for k, v in cipi_map.items():
                if k is None:
                    continue
                score = 0
                if k == loc:
                    score = 100
                elif (k & 0xFFF) == (loc & 0xFFF):
                    score = 80
                elif (k & 0xFF) == (loc & 0xFF):
                    score = 40
                elif (v.get("islandId") is not None
                      and (v.get("islandId") & 0xFF) == (loc & 0xFF)):
                    score = 30
                if score:
                    # Prefer entries that actually have a player name
                    if (v.get("name") or "").strip():
                        score += 50
                    candidates.append((score, v))
            if candidates:
                candidates.sort(key=lambda t: -t[0])
                cipi = candidates[0][1]
        name = (cipi.get("name") or "").strip()
        if name:
            return "%s [Creative]" % name
        # templateId like Homeland/CreativeB is a slot class, not the
        # player-facing title — only use as last resort.
        tmpl = (cipi.get("templateId") or "").strip()
        if tmpl and tmpl.lower() not in ("homeland",):
            return "%s [Creative]" % tmpl
        if loc is not None:
            return "Blueprint [Creative] (0x%X)" % loc
        return "Blueprint [Creative]"
    if story:
        return story
    if loc is not None:
        return "0x%X" % loc
    return info.get("label") if info else "World"


def island_location_from_entry_id(entry_id):
    """Map an ILHD entry id to a WORLD_LOCATIONS name.

    Low 16 bits of the entry id are the location code
    (0x01000100 → 0x0100 Squire's Knoll). DLC may need low 20 bits.
    """
    lo16 = entry_id & 0xFFFF
    lo20 = entry_id & 0xFFFFF
    if lo20 in WORLD_LOCATIONS:
        return lo20, WORLD_LOCATIONS[lo20]
    if lo16 in WORLD_LOCATIONS:
        return lo16, WORLD_LOCATIONS[lo16]
    return lo16, None


def extract_universe_pthd_summary(nodes):
    """Summarize PlanetHeaderData (PTHD) style nodes if present.

    Returns a list of human-readable lines. Looks for common keys:
    island bitfields, day/night, home/lastVisited, event slots, GUID/name.
    0xFFFFFFFF / -1 treated as 'not set'.
    """
    lines = []
    events = []
    if not nodes:
        return lines

    def _fmt_val(v):
        if v is None:
            return "?"
        if isinstance(v, int):
            u = v & 0xFFFFFFFF if v >= 0 else v
            if v == 0xFFFFFFFF or v == -1 or u == 0xFFFFFFFF:
                return "not set (0xFFFFFFFF)"
            if 0 <= v <= 0xFFFFFFFF:
                return "%d (0x%X)" % (v, v & 0xFFFFFFFF)
            return str(v)
        if isinstance(v, float):
            return "%.4g" % v
        if isinstance(v, (bytes, bytearray)):
            raw = bytes(v)
            if len(raw) <= 32 and all(32 <= b < 127 or b == 0 for b in raw):
                return raw.split(b"\x00")[0].decode("utf-8", "replace") or raw.hex()
            return "<%d bytes>" % len(raw)
        return str(v)

    interesting = (
        "name", "guid", "GUID", "dayTime", "day", "night", "timeOfDay",
        "worldTime", "dayNight", "homeIsland", "lastVisitedIsland",
        "lastVisited", "islandId", "clusterId", "eventHistory",
        "gameplayMode", "seed", "eventId", "eventType", "eventTime",
        "worldEvent", "history",
    )
    for n in _walk(nodes):
        key = n.get("key") or ""
        low = key.lower()
        if key in interesting and n.get("children") is None:
            lines.append("%s = %s" % (key, _fmt_val(n.get("value"))))
        if low in ("islandstates", "islandstate", "activeislands",
                   "islandbits", "bitfield") and n.get("value") is not None:
            val = n.get("value")
            if isinstance(val, (bytes, bytearray)):
                lines.append("%s = <%d bytes bitfield>" % (key, len(val)))
            else:
                lines.append("%s = %s" % (key, _fmt_val(val)))
        if key in ("lastVisitedIsland", "homeIsland") and n.get("children"):
            parts = []
            for ch in n["children"]:
                if ch.get("children") is None:
                    parts.append("%s=%s" % (ch.get("key"), _fmt_val(ch.get("value"))))
            if parts:
                lines.append("%s { %s }" % (key, ", ".join(parts)))
        # World event history entries (array elements with event-ish fields)
        if n.get("children") and any(
                (c.get("key") or "").lower().find("event") >= 0
                for c in n["children"]):
            parts = []
            unused = True
            for ch in n["children"]:
                if ch.get("children") is not None:
                    continue
                k = ch.get("key") or ""
                v = ch.get("value")
                parts.append("%s=%s" % (k, _fmt_val(v)))
                if isinstance(v, int) and (v & 0xFFFFFFFF) not in (
                        0xFFFFFFFF, 0):
                    unused = False
                if isinstance(v, str) and v.strip():
                    unused = False
            if parts and not unused:
                events.append("{ %s }" % ", ".join(parts))
            elif parts and unused and "event" in low:
                events.append("{ %s }  [empty slot]" % ", ".join(parts[:4]))

    if events:
        lines.append("--- event history (%d non-empty-ish) ---" % sum(
            1 for e in events if "empty slot" not in e))
        for e in events[:40]:
            lines.append("  %s" % e)
        if len(events) > 40:
            lines.append("  … +%d more" % (len(events) - 40))

    seen = set()
    out = []
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            out.append(ln)
    return out


def extract_island_seed_and_size(doc):
    """Best-effort seed / size readout from IslandHeaderData (ILHD).

    Confirmed types from real saves:
      seed               0x13 uint64
      width/height/depth 0x14 uint32
      generationVersion  0x14 uint32
      islandSize         0x03 sub-document (use width instead)
    """
    out = {}
    if not doc:
        return out
    specs = (
        (b"seed", 0x13, "<Q"),
        (b"width", 0x14, "<I"),
        (b"height", 0x14, "<I"),
        (b"depth", 0x14, "<I"),
        (b"generationVersion", 0x14, "<I"),
        (b"seed", 0x12, "<q"),
        (b"seed", 0x10, "<i"),
        (b"width", 0x10, "<i"),
        (b"height", 0x10, "<i"),
        (b"depth", 0x10, "<i"),
    )
    for key, typ, fmt in specs:
        k = key.decode()
        if k in out:
            continue
        pat = bytes([typ]) + key + b"\x00"
        i = doc.find(pat)
        if i < 0:
            continue
        off = i + 1 + len(key) + 1
        try:
            val = struct.unpack_from(fmt, doc, off)[0]
        except struct.error:
            continue
        out[k] = val
    if "width" in out and "islandSize" not in out:
        out["islandSize"] = out["width"]
    return out


def program_dir():
    """Folder containing this script (where pk_dict.bin should live)."""
    return os.path.dirname(os.path.abspath(__file__))


def _dir_is_writable(folder):
    """True if we can create a file here (Program Files often is not)."""
    if not folder:
        return False
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return False
    test = os.path.join(folder, ".pk_write_test_%d" % os.getpid())
    try:
        with open(test, "wb") as fh:
            fh.write(b"0")
        os.remove(test)
        return True
    except OSError:
        try:
            if os.path.exists(test):
                os.remove(test)
        except OSError:
            pass
        return False


def user_data_dir():
    """Writable per-user folder when the install dir is locked."""
    if sys.platform == "win32":
        base = (os.environ.get("LOCALAPPDATA")
                or os.environ.get("APPDATA")
                or os.path.join(os.environ.get("USERPROFILE",
                                 os.path.expanduser("~")), "AppData", "Local"))
        path = os.path.join(base, "PortalKnightsSaveEditor")
    else:
        path = os.path.join(os.path.expanduser("~"),
                            ".portal_knights_save_editor")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        path = os.path.join(
            __import__("tempfile").gettempdir(), "PortalKnightsSaveEditor")
        os.makedirs(path, exist_ok=True)
    return path


def desktop_dir():
    r"""Resolve the real Desktop folder, including OneDrive redirects.

    %USERPROFILE%\Desktop is often a junction or missing when Desktop is
    moved under OneDrive. Try the shell known folder, then common OneDrive
    layouts, then the classic path.
    """
    candidates = []
    # Windows: SHGetKnownFolderPath(FOLDERID_Desktop)
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", wintypes.BYTE * 8),
                ]
            # FOLDERID_Desktop = {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
            fid = GUID(0xB4BFCC3A, 0xDB2C, 0x424C,
                       (wintypes.BYTE * 8)(0xB0, 0x29, 0x7F, 0xE9,
                                           0x9A, 0x87, 0xC6, 0x41))
            path_ptr = ctypes.c_wchar_p()
            hr = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(fid), 0, None, ctypes.byref(path_ptr))
            if hr == 0 and path_ptr.value:
                candidates.append(path_ptr.value)
            if path_ptr:
                try:
                    ctypes.windll.ole32.CoTaskMemFree(path_ptr)
                except Exception:
                    pass
        except Exception:
            pass
    userprofile = os.environ.get("USERPROFILE", "") or os.path.expanduser("~")
    onedrive = (os.environ.get("OneDrive")
                or os.environ.get("OneDriveConsumer")
                or os.environ.get("OneDriveCommercial")
                or "")
    if onedrive:
        candidates.append(os.path.join(onedrive, "Desktop"))
    if userprofile:
        candidates.append(os.path.join(userprofile, "OneDrive", "Desktop"))
        candidates.append(os.path.join(userprofile, "OneDrive - Personal", "Desktop"))
        candidates.append(os.path.join(userprofile, "Desktop"))
    seen = set()
    for c in candidates:
        if not c:
            continue
        key = os.path.normcase(os.path.abspath(c))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isdir(c):
            return c
    # Last resort even if missing (caller may still try write)
    return os.path.join(userprofile, "Desktop") if userprofile else os.path.expanduser("~/Desktop")


def default_dict_path():
    """Write pk_dict.bin next to the program if allowed, else user data."""
    prog = program_dir()
    if _dir_is_writable(prog):
        return os.path.join(prog, "pk_dict.bin")
    return os.path.join(user_data_dir(), "pk_dict.bin")


# Filename for an optional pre-extracted dictionary shipped alongside this
# script, used only when extracting fresh from the person's own exe fails
# outright (no exe found, locked-down machine, etc.). Deliberately a
# different filename from pk_dict.bin so it's never silently mistaken for
# someone's own extracted copy, and deliberately not created or filled in
# by this code - whether to actually ship a real file here is a separate,
# explicit decision for whoever distributes this tool, not something this
# script does on its own.
BUNDLED_DICT_FILENAME = "pk_dict_bundled.bin"


def bundled_dict_path():
    """Path to an optional bundled dictionary next to this script, or ""
    if none is there. See BUNDLED_DICT_FILENAME for why this is separate
    from pk_dict.bin."""
    p = os.path.join(program_dir(), BUNDLED_DICT_FILENAME)
    return p if os.path.isfile(p) else ""


def guess_dict_path():
    """Find an existing pk_dict.bin — script dir, user data, common spots."""
    userprofile = os.environ.get("USERPROFILE", "") or os.path.expanduser("~")
    desk = desktop_dir()
    candidates = [
        os.path.join(program_dir(), "pk_dict.bin"),
        os.path.join(user_data_dir(), "pk_dict.bin"),
        os.path.join(desk, "pk_dict.bin") if desk else "",
        os.path.join(userprofile, "Downloads", "pk_dict.bin"),
        os.path.join(userprofile, "Downloads", "PK Manager", "pk_dict.bin"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    # No one's own extracted copy anywhere - a bundled fallback is still
    # usable directly (unwrap() just needs to be able to read the bytes),
    # so offer it rather than forcing an extraction attempt first.
    return bundled_dict_path()


# The zstd dictionary lives inside the game's own executable - it isn't
# something the game "gives" you, it has to be cut out of the .exe once.
# This automates that so nobody has to do it by hand.
GAME_EXE_NAME = "portal_knights_x64.exe"
DICT_OFFSET = 0x8096C0
DICT_SIZE = 262144
ZSTD_DICT_MAGIC = b"\x37\xa4\x30\xec"


def find_game_exe():
    """Look for the game's exe in every Steam library on this machine.

    On Linux the game is the same Windows exe, run through Proton - it
    still sits in <library>/steamapps/common/Portal Knights/ on disk, so
    the dictionary can be cut out of it exactly as on Windows.
    """
    found = []
    for lib in steam_library_roots():
        # Steam records the real install folder name in the appmanifest.
        # That matters on Linux, where "Portal Knights" vs "portal knights"
        # are different folders.
        folders = []
        manifest = os.path.join(lib, "steamapps",
                                "appmanifest_%s.acf" % STEAM_APPID)
        if os.path.isfile(manifest):
            try:
                with open(manifest, "r", encoding="utf-8",
                          errors="ignore") as fh:
                    m = re.search(r'"installdir"\s*"([^"]+)"', fh.read())
                if m:
                    folders.append(m.group(1))
            except OSError:
                pass
        folders.append("Portal Knights")
        for folder in folders:
            candidate = os.path.join(lib, "steamapps", "common", folder,
                                     GAME_EXE_NAME)
            if os.path.isfile(candidate):
                found.append(candidate)

    # De-duplicate (same exe reachable through two routes, e.g. symlinks
    # or the installdir name matching "Portal Knights").
    seen = set()
    deduped = []
    for path in found:
        key = os.path.normcase(os.path.realpath(path))
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def _extract_dict_bytes(exe_path):
    """Read and validate the dictionary bytes out of the game exe.
    Raises on any problem; never touches the filesystem otherwise."""
    with open(exe_path, "rb") as fh:
        fh.seek(DICT_OFFSET)
        data = fh.read(DICT_SIZE)
    if len(data) != DICT_SIZE:
        raise ValueError(
            "only read %d of %d expected bytes at offset 0x%X - this exe "
            "may be a different version/build than the offset was taken "
            "from" % (len(data), DICT_SIZE, DICT_OFFSET))
    if data[:4] != ZSTD_DICT_MAGIC:
        raise ValueError(
            "bytes at offset 0x%X don't start with the zstd dictionary "
            "magic number (37 A4 30 EC) - got %s instead. This exe is "
            "probably a different version than the offset was taken from."
            % (DICT_OFFSET, data[:4].hex()))
    return data


def _write_dict_bytes(data, candidates):
    """Try writing `data` to the first writable path in `candidates`.
    Returns the path written to, or raises the last error if none work."""
    last_err = None
    for dest in candidates:
        dest = os.path.abspath(dest)
        dest_dir = os.path.dirname(dest) or "."
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as ex:
            last_err = ex
            continue
        if not _dir_is_writable(dest_dir):
            continue
        # A pre-existing pk_dict.bin at this exact path can be read-only
        # (common when it was first extracted by an admin account) even
        # though the folder itself accepts new files - _dir_is_writable
        # only ever tests a fresh throwaway filename, so it can't catch
        # this. Clear the flag before os.replace() would hit it; if we
        # can't, fall through and let the write attempt fail normally so
        # it still moves on to the next candidate.
        if os.path.isfile(dest):
            try:
                os.chmod(dest, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
        try:
            import tempfile
            fd, tmp_path = tempfile.mkstemp(
                prefix="pk_dict_", suffix=".bin", dir=dest_dir)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                os.replace(tmp_path, dest)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                raise
            return dest
        except Exception as ex:
            last_err = ex
            continue
    raise OSError("Could not write to any candidate location. "
                 "Last error: %s" % last_err)


def extract_dict_from_exe(exe_path, dest_path=None):
    """Cut the zstd dictionary out of the game exe and save it.

    Returns (dest_path, used_bundled_fallback). used_bundled_fallback is
    True only when reading/validating/writing the person's own exe failed
    outright and a bundled copy (see BUNDLED_DICT_FILENAME) was used
    instead - callers should tell the user plainly when that happens,
    since it means the dictionary didn't come from their own game.

    Writes via a temp file in a known-writable folder (never assumes
    Desktop exists — OneDrive / missing Desktop caused
    FileNotFoundError on pk_dict.bin.tmp-PID for some users).
    """
    candidates = []
    if dest_path:
        candidates.append(dest_path)
    candidates.append(default_dict_path())
    candidates.append(os.path.join(user_data_dir(), "pk_dict.bin"))
    candidates.append(os.path.join(
        __import__("tempfile").gettempdir(),
        "PortalKnightsSaveEditor", "pk_dict.bin"))

    try:
        data = _extract_dict_bytes(exe_path)
        dest = _write_dict_bytes(data, candidates)
        return dest, False
    except Exception as own_exc:
        # Extraction from their own exe failed somewhere - bad exe path,
        # wrong game version, or nowhere writable. Fall back to a copy
        # bundled alongside the program, if whoever built this install
        # chose to include one. This never runs when extraction from the
        # person's own exe succeeds.
        bundled = bundled_dict_path()
        if not bundled:
            raise
        try:
            with open(bundled, "rb") as fh:
                bundled_data = fh.read()
            dest = _write_dict_bytes(bundled_data, candidates)
            return dest, True
        except Exception:
            # Nowhere writable to copy it to either - just point straight
            # at the bundled file in place; reads don't need it to move.
            return bundled, True


# ----------------------------------------------------------------------
# GUI


def character_slot_id(doc):
    """The character's slotId, i.e. the order the game lists them in.

    Returns None when the field is absent, so callers can keep such rows
    at the end instead of pretending they are slot 0.
    """
    try:
        nodes, _ = bson_parse(doc)
    except Exception:
        return None

    def hunt(ns):
        for n in ns:
            if n["key"] == "slotId" and n["children"] is None:
                return n["value"]
            if n["children"]:
                got = hunt(n["children"])
                if got is not None:
                    return got
        return None

    return hunt(nodes)


def _iter_all(nodes):
    for n in nodes:
        yield n
        if n["children"]:
            for c in _iter_all(n["children"]):
                yield c


from collections import namedtuple

# Return type of App._scan_world_map_data() - the pure-data half of
# open_world_map, extracted out so the dense terrain/pad-alignment
# heuristics in it are a separately readable, callable unit instead of
# being inline in the middle of a 1700+ line GUI function.
WorldMapData = namedtuple("WorldMapData", [
    "chests", "signs", "npcs", "pads", "others", "scanned",
    "terrain_chunks", "terrain_origin", "terrain_heightmap",
    "swap_axes", "terrain_clip", "terrain_trusted",
    "min_x", "max_x", "min_z", "max_z", "world_w", "world_h",
])


def _enable_tk_hidden_files(root):
    """Linux only: Tk's file picker hides dot-folders (like ~/.local, where
    Steam keeps its files) and offers no way to show them unless this
    checkbox is switched on. Harmless if it fails - the Browse buttons
    also open straight into the detected save folder."""
    if not sys.platform.startswith("linux"):
        return
    try:
        try:
            # Any bad option makes Tk load its file-dialog code without
            # showing a window; that code defines the variables below.
            root.tk.call("tk_getOpenFile", "-foobarbaz")
        except tk.TclError:
            pass
        root.tk.call("set", "::tk::dialog::file::showHiddenBtn", "1")
        root.tk.call("set", "::tk::dialog::file::showHiddenVar", "0")
    except tk.TclError:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        _enable_tk_hidden_files(self)
        self.title("Portal Knights Save Editor")
        self.geometry("900x640")
        self.minsize(720, 520)

        self.dctx = None
        self.cctx = None
        self.container = None
        self.savefile_path = tk.StringVar()
        self.dictfile_path = tk.StringVar(value=guess_dict_path())
        self.entries_by_row = {}  # tree row id -> (entry, doc, kind, name_field)
        self._all_saves = []      # full find_saves() results
        self._save_lookup = {}
        self._current_info = None  # parse_save_filename result for loaded file

        # Heavy-scan (world list, quick=False) threading state. The scan
        # itself runs on a worker thread so decompressing every BKCK
        # chunk in a large save collection doesn't freeze the window;
        # results come back through this queue and are only ever
        # applied to widgets on the main thread via self.after().
        self._world_scan_thread = None
        self._world_scan_queue = queue.Queue()
        self._world_scan_cancel = threading.Event()
        # zstandard decompression contexts aren't safe to use from two
        # threads at once. The worker thread holds this while
        # decompressing; buttons that trigger decompression on the main
        # thread are disabled for the duration of a scan (see
        # _set_scanning_state) so the two can never overlap.
        self._dctx_lock = threading.Lock()

        self._build_widgets()
        self.refresh_saves()
        self.auto_extract_dict_if_needed()
        self.after(100, self._ensure_github_data)
        # Characters should appear without requiring a manual "Refresh list"
        # click. Defer slightly so the window is up and the dict is ready.
        self.after(200, self._autoload_characters)
        # Kick off an incremental chest-count scan in the background once
        # the dict is available — only worlds that are new or changed.
        self.after(400, self._autoload_world_scan)

        try:
            from pk_updater import prompt_update_if_available
            self.after(2000, lambda: prompt_update_if_available(self))
        except Exception:
            pass

    def report_callback_exception(self, exc, val, tb):
        """Backstop for anything that raises inside a Tkinter callback
        without being caught by a local except block. Without this,
        Tkinter's default behaviour is to print the traceback to stderr
        and otherwise say nothing - invisible to anyone running this as
        a bundled/double-clicked app. This does NOT replace the
        deliberate per-action try/except blocks elsewhere (those give
        better, action-specific messages); it only catches whatever
        isn't covered yet."""
        import traceback
        msg = "".join(traceback.format_exception(exc, val, tb))
        try:
            self.log("UNHANDLED ERROR:\n" + msg)
        except Exception:
            pass
        try:
            messagebox.showerror(
                "Unexpected error",
                "%s\n\nUse Copy log / Save log… at the bottom if you want "
                "to share the full log." % val)
        except Exception:
            pass

    def _ensure_github_data(self, force=False):
        """Pull item_table + templates from GitHub if missing (or force)."""
        def work():
            results = ensure_remote_data(force=force, log_fn=self.log)
            def done():
                if force or any(s == "downloaded" for s in results.values()):
                    invalidate_item_cache()
                    try:
                        _reload_template_maps()
                    except Exception:
                        pass
                parts = ["%s=%s" % (k, v) for k, v in results.items()]
                self.log("Data files: " + ", ".join(parts))
                if force:
                    messagebox.showinfo(
                        "Data refresh",
                        "GitHub data:\n  " + "\n  ".join(parts) +
                        "\n\nCached next to the script for offline use.",
                        parent=self)
            self.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def download_item_icons(self, force=False):
        """Download icons.zip and extract every icon folder."""
        have_items = icons_available()
        have_talents = talent_icons_available()
        if have_items and have_talents and not force:
            n = 0
            try:
                n = sum(1 for f in os.listdir(icons_items_dir())
                        if f.endswith(".png"))
            except OSError:
                pass
            nt = sum(len(_talent_icon_files(c)) for c in TALENT_ICON_CLASSES)
            local_meta = load_icons_meta() or {}
            local_tag = local_meta.get("tag") or "?"
            local_upd = local_meta.get("updated_at") or "unknown"
            if not messagebox.askyesno(
                    "Icons",
                    "Icons already installed:\n"
                    "  %d item PNG(s)\n"
                    "  %d talent PNG(s)\n"
                    "  release tag: %s\n"
                    "  updated: %s\n\n"
                    "Check GitHub for a newer icons.zip?\n"
                    "(Downloads only when a newer release is found.)"
                    % (n, nt, local_tag, local_upd),
                    parent=self):
                return
            # Let fetch_icons_zip compare remote asset id / updated_at.
            force = False
        else:
            msg = (
                "Download icons.zip from the latest GitHub release "
                "(about 110 MB)?\n\n"
                "It has the item, element, coin, talent, item talent "
                "and world icons."
            )
            if not messagebox.askyesno("Download icons", msg, parent=self):
                return

        status_var = tk.StringVar(value="Starting download…")
        dlg = tk.Toplevel(self)
        dlg.title("Downloading icons")
        dlg.geometry("440x130")
        dlg.transient(self)
        ttk.Label(dlg, textvariable=status_var, wraplength=420).pack(
            padx=12, pady=16)
        dlg.update_idletasks()

        def work():
            def progress(msg):
                self.after(0, lambda m=msg: status_var.set(m))

            # Always call ensure_icons so a newer GitHub release is applied.
            _path, item_status = ensure_icons(
                force=force, log_fn=self.log, progress_fn=progress)

            remove_old_talent_icons(log_fn=self.log)
            n_tal = sum(len(_talent_icon_files(c))
                        for c in TALENT_ICON_CLASSES)
            tal_status = item_status
            self.log("Talent icons from release: %d" % n_tal)

            def done():
                try:
                    dlg.destroy()
                except Exception:
                    pass
                n = 0
                try:
                    n = sum(1 for f in os.listdir(icons_items_dir())
                            if f.endswith(".png"))
                except OSError:
                    pass
                if item_status == "failed" and tal_status == "failed":
                    messagebox.showerror(
                        "Icons download failed",
                        "Could not download item or talent icons.\n"
                        "See the log for details.",
                        parent=self)
                else:
                    messagebox.showinfo(
                        "Icons",
                        "Items: %s (%d PNG(s) under %s)\n"
                        "Talents: %s (%d PNG(s) under %s)\n\n"
                        "Talent icons appear on the Talents tab."
                        % (item_status, n, icons_items_dir(),
                           tal_status, n_tal, icons_talents_dir()),
                        parent=self)

            self.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    def auto_extract_dict_if_needed(self):
        """If pk_dict.bin isn't already sitting somewhere we'd find it,
        try to pull it from the game exe automatically - no button click
        needed. Only falls back to asking the user if that doesn't work."""
        if self.dictfile_path.get():
            return
        if getattr(self, "_auto_dict_tried", False):
            return
        self._auto_dict_tried = True
        exes = find_game_exe()
        if not exes:
            self.log("No pk_dict.bin found, and couldn't find the game "
                      "exe automatically. Use 'Extract from game...' to "
                      "point at it manually.")
            return
        exe_path = exes[0]
        dest = default_dict_path()
        try:
            dest, used_bundled = extract_dict_from_exe(exe_path, dest)
        except Exception as exc:
            self.log("Auto-extraction from %s failed: %s" % (exe_path, exc))
            self.log("Tip: copy pk_dict.bin next to the program, or into "
                      "%s" % user_data_dir())
            return
        self.dictfile_path.set(dest)
        if used_bundled:
            self.log("Couldn't extract from your own exe, so using the "
                     "bundled dictionary instead: %s" % dest)
        else:
            self.log("Auto-extracted dictionary from %s -> %s" % (exe_path, dest))

    # -- layout --------------------------------------------------------

    def _build_widgets(self):
        pad = {"padx": 8, "pady": 6}

        # ---- save file row ----
        f1 = ttk.LabelFrame(self, text="Save folder / file")
        f1.pack(fill="x", **pad)

        filter_row = ttk.Frame(f1)
        filter_row.grid(row=0, column=0, columnspan=4, sticky="we", padx=6, pady=(6, 0))
        ttk.Label(filter_row, text="Show:").pack(side="left")
        self.filter_var = tk.StringVar(value="All")
        for text in ("All", "Characters", "Universes", "Worlds"):
            ttk.Radiobutton(
                filter_row, text=text, value=text,
                variable=self.filter_var, command=self._apply_save_filter
            ).pack(side="left", padx=4)

        self.save_combo = ttk.Combobox(f1, textvariable=self.savefile_path,
                                        state="readonly", width=80)
        self.save_combo.grid(row=1, column=0, columnspan=3, sticky="we",
                              padx=6, pady=6)
        f1.columnconfigure(0, weight=1)

        ttk.Button(f1, text="Refresh", command=self.refresh_saves)\
            .grid(row=2, column=0, padx=6, pady=(0, 6), sticky="w")
        ttk.Button(f1, text="Browse...", command=self.browse_savefile)\
            .grid(row=2, column=1, padx=6, pady=(0, 6), sticky="w")
        ttk.Button(f1, text="Backup this file", command=self.backup_current)\
            .grid(row=2, column=2, padx=6, pady=(0, 6), sticky="w")

        # ---- dict file row ----
        f2 = ttk.LabelFrame(self, text="Dictionary (pk_dict.bin, from the game exe)")
        f2.pack(fill="x", **pad)
        ttk.Entry(f2, textvariable=self.dictfile_path).grid(
            row=0, column=0, sticky="we", padx=6, pady=6)
        f2.columnconfigure(0, weight=1)
        ttk.Button(f2, text="Browse...", command=self.browse_dictfile)\
            .grid(row=0, column=1, padx=6, pady=6)
        ttk.Button(f2, text="Extract from game...", command=self.extract_dict)\
            .grid(row=0, column=2, padx=6, pady=6)

        # ---- load / actions ----
        f3 = ttk.Frame(self)
        f3.pack(fill="x", **pad)
        self.load_btn = ttk.Button(f3, text="Load selected",
                                   command=self.load_selected)
        self.load_btn.pack(side="left")
        ttk.Button(f3, text="File naming help", command=self.show_naming_help)\
            .pack(side="left", padx=8)
        ttk.Button(f3, text="Debug dump", command=self.debug_dump)\
            .pack(side="left", padx=8)
        ttk.Button(f3, text="Restore character backup",
                   command=self.restore_character_backup)\
            .pack(side="left", padx=8)
        self.file_info_var = tk.StringVar(value="")
        ttk.Label(f3, textvariable=self.file_info_var, foreground="#444")\
            .pack(side="left", padx=8)
        self._debug = False

        # ---- content notebook (characters / universe / world) ----
        self.content_nb = ttk.Notebook(self)
        self.content_nb.pack(fill="both", expand=True, **pad)

        # Characters tab — max 10 slots, keep the list compact and put
        # actions *under* it (pack bottom first so side=left tree can't
        # shove the buttons off to the right).
        self.tab_chars = ttk.Frame(self.content_nb)
        self.content_nb.add(self.tab_chars, text="Characters")

        char_actions = ttk.Frame(self.tab_chars)
        char_actions.pack(side="bottom", fill="x", padx=6, pady=(2, 2))
        ttk.Button(char_actions, text="Refresh list",
                   command=self.load_characters).pack(side="left", padx=(0, 8))
        ttk.Label(char_actions, text="New name:").pack(side="left")
        self.new_name = tk.StringVar()
        ttk.Entry(char_actions, textvariable=self.new_name, width=28)\
            .pack(side="left", padx=4)
        ttk.Button(char_actions, text="Rename",
                   command=self.rename_selected).pack(side="left", padx=4)

        char_actions2 = ttk.Frame(self.tab_chars)
        char_actions2.pack(side="bottom", fill="x", padx=6, pady=(0, 6))
        ttk.Button(char_actions2, text="Character Editor…",
                   command=self.open_character_editor).pack(side="left",
                                                           padx=(0, 6))
        ttk.Button(char_actions2, text="Edit fields…",
                   command=self.open_field_editor).pack(side="left", padx=4)
        ttk.Button(char_actions2, text="Install modded character…",
                   command=self.install_modded_character).pack(
            side="left", padx=4)
        ttk.Button(char_actions2, text="Download icons…",
                   command=self.download_item_icons).pack(side="left", padx=4)
        ttk.Label(char_actions2,
                  text="Select a character, then Character Editor…",
                  foreground="#555").pack(side="left", padx=8)

        list_frame = ttk.Frame(self.tab_chars)
        list_frame.pack(side="top", fill="both", expand=True, padx=6, pady=6)
        columns = ("slot", "class", "name", "index", "size", "modified")
        # height=11 shows all 10 slots + header without a giant empty box
        self.tree = ttk.Treeview(list_frame, columns=columns,
                                  show="headings", selectmode="browse",
                                  height=11)
        heads = {"slot": "Slot", "class": "Class", "name": "Name",
                 "index": "Entry", "size": "Size", "modified": "Modified"}
        for col, w in zip(columns, (50, 80, 200, 50, 80, 140)):
            self.tree.heading(col, text=heads[col])
            self.tree.column(col, width=w, anchor="w")
        vsb = ttk.Scrollbar(list_frame, orient="vertical",
                            command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        # Universes tab
        self.tab_univ = ttk.Frame(self.content_nb)
        self.content_nb.add(self.tab_univ, text="Universes")
        ucols = ("slot", "name", "mode", "islands", "size", "modified", "file")
        self.univ_tree = ttk.Treeview(self.tab_univ, columns=ucols,  # mode added below
                                       show="headings", selectmode="browse",
                                       height=10)
        for col, text, w in (("slot", "Slot", 50),
                             ("name", "Universe name", 180),
                             ("mode", "Mode", 90),
                             ("islands", "Islands", 70),
                             ("size", "Size", 90),
                             ("modified", "Modified", 130),
                             ("file", "File", 150)):
            self.univ_tree.heading(col, text=text)
            self.univ_tree.column(col, width=w, anchor="w")
        self.univ_tree.pack(fill="both", expand=True, padx=6, pady=6)
        univ_actions = ttk.Frame(self.tab_univ)
        univ_actions.pack(fill="x", padx=6, pady=(0, 6))
        self.univ_refresh_btn = ttk.Button(
            univ_actions, text="Refresh list",
            command=self._refresh_universes_from_disk)
        self.univ_refresh_btn.pack(side="left")
        ttk.Button(univ_actions, text="Open selected file",
                   command=self.open_selected_universe).pack(side="left", padx=6)
        ttk.Button(univ_actions, text="Install universe…",
                   command=self.install_github_universe).pack(side="left")
        ttk.Label(
            univ_actions,
            text="Warning: universe slot is baked into the filename — "
                 "do not rename 0300… files to change slots.",
            foreground="#a60",
        ).pack(side="left", padx=8)

        # Worlds tab
        self.tab_world = ttk.Frame(self.content_nb)
        self.content_nb.add(self.tab_world, text="Worlds")
        world_search_fr = ttk.Frame(self.tab_world)
        world_search_fr.pack(fill="x", padx=6, pady=(6, 0))
        ttk.Label(world_search_fr, text="Search:").pack(side="left")
        self.world_search_var = tk.StringVar()
        self.world_search_entry = ttk.Entry(
            world_search_fr, textvariable=self.world_search_var, width=36)
        self.world_search_entry.pack(side="left", padx=4)
        self.world_search_entry.bind("<KeyRelease>",
                                     lambda _e: self._filter_world_tree())
        ttk.Button(world_search_fr, text="Clear",
                   command=lambda: (self.world_search_var.set(""),
                                    self._filter_world_tree())
                   ).pack(side="left", padx=2)
        self.world_search_status = tk.StringVar(value="")
        ttk.Label(world_search_fr, textvariable=self.world_search_status,
                  foreground="#444").pack(side="left", padx=8)
        wcols = ("univ", "location", "name", "chunks", "chests", "size",
                 "modified", "file")
        self.world_tree = ttk.Treeview(self.tab_world, columns=wcols,
                                        show="tree headings",
                                        selectmode="browse", height=10)
        self.world_tree.column("#0", width=48, stretch=False)
        for col, text, w in (("univ", "U#", 40),
                             ("location", "Code", 60),
                             ("name", "Island / World", 200),
                             ("chunks", "Chunks", 60),
                             ("chests", "Inv*", 60),
                             ("size", "Size", 80),
                             ("modified", "Modified", 140),
                             ("file", "File", 150)):
            self.world_tree.heading(col, text=text)
            self.world_tree.column(col, width=w, anchor="w")
        self.world_tree.pack(fill="both", expand=True, padx=6, pady=6)
        world_actions = ttk.Frame(self.tab_world)
        world_actions.pack(fill="x", padx=6, pady=(0, 2))
        world_actions2 = ttk.Frame(self.tab_world)
        world_actions2.pack(fill="x", padx=6, pady=(0, 2))
        world_actions3 = ttk.Frame(self.tab_world)
        world_actions3.pack(fill="x", padx=6, pady=(0, 6))
        self.world_refresh_btn = ttk.Button(
            world_actions, text="Refresh list",
            command=self._refresh_worlds_from_disk)
        self.world_refresh_btn.pack(side="left")
        # Keep full-scan helpers available for programmatic use, but the
        # "Rescan chests" / "Cancel scan" buttons were removed — the list
        # refreshes from disk and background scans still run on load.
        self.world_full_scan_btn = None
        self.world_scan_cancel_btn = None
        self.world_show_all_btn = ttk.Button(
            world_actions, text="Show all universes",
            command=self.clear_world_universe_filter)
        self.world_show_all_btn.pack(side="left", padx=4)
        self.world_univ_filter_var = tk.StringVar(value="Filter: all universes")
        ttk.Label(
            world_actions, textvariable=self.world_univ_filter_var,
            foreground="#a60",
        ).pack(side="left", padx=8)
        self.world_open_btn = ttk.Button(
            world_actions, text="Open selected",
            command=self.open_selected_world)
        self.world_open_btn.pack(side="left", padx=6)
        self.world_inv_btn = ttk.Button(
            world_actions2, text="Inventories…",
            command=self.open_world_chests)
        self.world_inv_btn.pack(side="left")
        self.world_analysis_btn = ttk.Button(
            world_actions2, text="Analysis…",
            command=self.open_world_analysis)
        self.world_analysis_btn.pack(side="left", padx=4)
        self.world_signs_btn = ttk.Button(
            world_actions2, text="Signs…", command=self.open_world_signs)
        self.world_signs_btn.pack(side="left", padx=4)
        self.world_npcs_btn = ttk.Button(
            world_actions2, text="NPCs / spawns…",
            command=self.open_world_npcs)
        self.world_npcs_btn.pack(side="left", padx=4)
        self.world_map_btn = ttk.Button(
            world_actions2, text="Map…", command=self.open_world_map)
        self.world_map_btn.pack(side="left", padx=4)
        self.world_3d_btn = ttk.Button(
            world_actions2, text="3D…", command=self.open_world_3d_preview)
        self.world_3d_btn.pack(side="left", padx=4)
        self.world_voxels_btn = ttk.Button(
            world_actions2, text="Terrain / voxels…",
            command=self.open_world_voxels)
        self.world_voxels_btn.pack(side="left", padx=4)
        ttk.Button(
            world_actions3, text="Custom saves…",
            command=self.install_github_custom_save,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(world_actions3, text="Templates…",
                   command=self.open_template_editor).pack(side="left", padx=4)
        ttk.Button(
            world_actions3, text="Refresh data…",
            command=lambda: self._ensure_github_data(force=True),
        ).pack(side="left", padx=4)
        ttk.Button(
            world_actions3, text="Strip to pad…",
            command=self.strip_world_to_landing_pad,
        ).pack(side="left", padx=4)
        ttk.Label(
            world_actions3,
            text="*Chests = inventory entities. Map = top-down X/Z. "
                 "Custom saves download into the Steam remote folder (backup first).",
            foreground="#555",
        ).pack(side="left", padx=8)
        # Buttons that trigger decompression on the main thread - all
        # disabled for the duration of a background full scan so the
        # shared zstd dictionary context is never touched from two
        # threads at once (see _dctx_lock).
        self._scan_lock_widgets = [
            self.load_btn, self.world_refresh_btn, self.world_open_btn,
            self.world_inv_btn, self.world_signs_btn, self.world_npcs_btn,
            self.world_map_btn, self.univ_refresh_btn,
            self.world_show_all_btn,
        ]
        self.world_scan_status = tk.StringVar(value="")
        ttk.Label(self.tab_world, textvariable=self.world_scan_status,
                 foreground="#a60").pack(anchor="w", padx=6)

        # ---- log ----
        f6 = ttk.LabelFrame(self, text="Log")
        f6.pack(fill="both", **pad)
        log_btns = ttk.Frame(f6)
        log_btns.pack(fill="x", padx=6, pady=(4, 0))
        ttk.Button(log_btns, text="Copy log",
                   command=self.copy_log).pack(side="left")
        ttk.Button(log_btns, text="Save log…",
                   command=self.save_log).pack(side="left", padx=6)
        ttk.Button(log_btns, text="Clear log",
                   command=self.clear_log).pack(side="left")
        ttk.Label(
            log_btns,
            text="Only written to disk when you click Save log…",
            foreground="#666",
        ).pack(side="left", padx=10)
        self.log_text = tk.Text(f6, height=6, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)

    def log(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def get_log_text(self):
        """Full log contents (in-memory only until Save log…)."""
        try:
            return self.log_text.get("1.0", "end-1c")
        except Exception:
            return ""

    def copy_log(self):
        text = self.get_log_text()
        if not text.strip():
            messagebox.showinfo("Log", "Log is empty.")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            messagebox.showinfo("Log", "Log copied to clipboard.")
        except Exception as ex:
            messagebox.showerror("Clipboard", str(ex))

    def save_log(self):
        text = self.get_log_text()
        if not text.strip():
            messagebox.showinfo("Log", "Log is empty.")
            return
        path = filedialog.asksaveasfilename(
            title="Save log",
            defaultextension=".txt",
            initialfile="pk_save_editor_log.txt",
            filetypes=[("Text", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
                if not text.endswith("\n"):
                    fh.write("\n")
            messagebox.showinfo("Log", "Saved:\n%s" % path)
        except Exception as ex:
            messagebox.showerror("Save failed", str(ex))

    def clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    # -- save file discovery --------------------------------------------

    def refresh_saves(self):
        self._all_saves = find_saves()
        counts = {}
        for row in self._all_saves:
            info = row[4]
            counts[info["type"]] = counts.get(info["type"], 0) + 1
        self.log(
            "Found %d save file(s): %d character, %d universe, %d world, "
            "%d options/misc/other."
            % (len(self._all_saves),
               counts.get("character", 0) + counts.get("character_backup", 0),
               counts.get("universe", 0),
               counts.get("world", 0),
               counts.get("options", 0) + counts.get("misc", 0)
               + counts.get("unknown", 0)))
        try:
            n_items = len(item_table())
            self.log("Item table: %d rows from %s"
                     % (n_items, item_table_path()))
        except Exception as ex:
            self.log("Item table: not loaded (%s)" % ex)
        self._apply_save_filter()
        self.save_combo.bind("<<ComboboxSelected>>", self._on_save_selected)
        # Load the zstd dict now (silently) so universe/world names resolve
        # on first paint below, instead of showing "(need dict)" until
        # some unrelated action happens to trigger _ensure_dict() first.
        self._ensure_dict(silent=True)
        # Populate universe / world overview lists
        self.refresh_universe_list(quick=True)
        self.refresh_world_list(quick=True)

    def _apply_save_filter(self):
        filt = (self.filter_var.get() if hasattr(self, "filter_var")
                else "All")
        type_map = {
            "Characters": {"character", "character_backup"},
            "Universes": {"universe"},
            "Worlds": {"world"},
        }
        allowed = type_map.get(filt)
        values = []
        self._save_lookup = {}
        # Prefer newest first (already sorted in find_saves)
        for label, root, fname, full, info, mtime in self._all_saves:
            if allowed is not None and info["type"] not in allowed:
                continue
            display = "[%s] %s — %s" % (label, info["label"], fname)
            values.append(display)
            self._save_lookup[display] = full
        self.save_combo["values"] = values
        if values:
            # When filtering Characters, prefer the real 01… file over backup
            pick = 0
            if filt == "Characters":
                for i, v in enumerate(values):
                    if "0100000000000000" in v.lower() or "Characters (all 9" in v:
                        pick = i
                        break
                self.log("Characters filter: select 0100000000000000, then "
                         "Load selected. (0000… and 0300… are not characters.)")
            self.save_combo.current(pick)
            self.savefile_path.set(self._save_lookup[values[pick]])
            self._update_file_info_label()
        else:
            self.savefile_path.set("")
            self.file_info_var.set("No files match this filter.")

    def _on_save_selected(self, _event=None):
        sel = self.save_combo.get()
        full = self._save_lookup.get(sel)
        if full:
            self.savefile_path.set(full)
            self._update_file_info_label()

    def _update_file_info_label(self):
        path = self.savefile_path.get()
        if not path:
            self.file_info_var.set("")
            return
        info = parse_save_filename(path)
        self._current_info = info
        bits = [info["label"]]
        if info.get("universe") is not None and info["type"] == "world":
            bits.append("universe %d" % info["universe"])
        if info.get("location") is not None:
            bits.append("loc 0x%X" % info["location"])
        try:
            sz = os.path.getsize(path)
            bits.append("%s bytes" % "{:,}".format(sz))
        except OSError:
            pass
        self.file_info_var.set(" · ".join(bits))

    def show_naming_help(self):
        msg = (
            "Portal Knights save filename conventions\n"
            "========================================\n\n"
            "All files live in the Steam Cloud remote folder (or local\n"
            "Saved Games\\portal_knights) and are 16 hex digits long.\n\n"
            "00 000000 00000000\n"
            "  Options / system blob. Small file. NOT characters — loading\n"
            "  it on the Characters tab will correctly show no names.\n\n"
            "01 000000 00000000\n"
            "  Character file — ALWAYS this exact name. Holds all 9\n"
            "  character slots. Editing it affects every character.\n"
            "  Always backup before changing (use the Backup button).\n\n"
            "02 000000 00000000\n"
            "  Automatic backup of the character file created by the game.\n\n"
            "03 000000 0000000N\n"
            "  Universe file. N (last digit) is the universe SLOT (1–9).\n"
            "  The slot is part of the filename and cannot be changed by\n"
            "  renaming — the game will ignore a mismatched slot. Overwriting\n"
            "  a universe that already has the same name will wipe its worlds.\n\n"
            "04 000000 U0 LLLLLL\n"
            "  World / island file.\n"
            "  · Digit at position 10 (0-based index 9) / byte 4 = universe id\n"
            "  · Last 3 (or 5 for DLC) hex digits = location code\n"
            "  Examples: …0100 = Squire's Knoll, …050b = Vacant Grassland,\n"
            "  …040f = Isle of Toblis.\n"
            "  Full location list is built into this tool (WORLD_LOCATIONS).\n\n"
            "06 000000 00000000\n"
            "  Misc system file seen on some installs.\n\n"
            "Tip: use the filter radio buttons and the Universes / Worlds\n"
            "tabs to browse everything in the folder at once.\n"
            "Use Debug dump to inspect the currently selected file."
        )
        messagebox.showinfo("Save file naming", msg)

    def debug_dump(self):
        """Write a FULL inspection of the selected file to the log AND a .txt file.

        Every entry is listed (no 12-entry cap). The text file is written next
        to the save (or to Desktop) so large world dumps are easy to share.
        """
        path = self.savefile_path.get()
        if not path or not os.path.isfile(path):
            messagebox.showerror("No file", "Pick a file first.")
            return
        self._debug = True
        lines = []

        def emit(msg):
            lines.append(msg)
            self.log(msg)

        info = parse_save_filename(path)
        emit("=" * 60)
        emit("DEBUG DUMP: %s" % path)
        try:
            st = os.stat(path)
            emit("  size=%d  mtime=%s"
                 % (st.st_size,
                    datetime.fromtimestamp(st.st_mtime).isoformat(
                        sep=" ", timespec="seconds")))
        except OSError as ex:
            emit("  stat failed: %s" % ex)
        emit("  classified as: type=%s universe=%s location=%s (%s)"
             % (info.get("type"), info.get("universe"),
                ("0x%X" % info["location"]) if info.get("location") is not None
                else None,
                info.get("location_name")))
        emit("  label: %s" % info.get("label"))

        try:
            raw = open(path, "rb").read()
        except OSError as ex:
            emit("  read failed: %s" % ex)
            return
        emit("  head16: %s" % raw[:16].hex(" "))
        if raw[:4] != MAGIC:
            emit("  NOT a KSC1 container (magic=%r)" % raw[:4])
            emit("=" * 60)
            return
        try:
            c = Container(raw)
        except Exception as ex:
            emit("  Container parse failed: %s" % ex)
            emit("=" * 60)
            return
        hdr_ok, dat_ok = c.verify()
        emit("  entries=%d  header_crc=%s  data_crc=%s"
             % (c.count, "ok" if hdr_ok else "BAD",
                "ok" if dat_ok else "BAD"))
        tags = {}
        for e in c.entries:
            tags[e["tag"]] = tags.get(e["tag"], 0) + 1
        emit("  tags: " + ", ".join(
            "%s×%d" % (t.decode("ascii", "replace"), n)
            for t, n in sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))))

        has_dict = self.dctx is not None or self._ensure_dict()
        # ALL entries — no cap
        for e in c.entries:
            chunk = c.chunk(e)
            tag_s = e["tag"].decode("ascii", "replace")
            line = "  [%d] id=%08x tag=%s size=%d head=%s" % (
                e["index"], e["id"], tag_s, e["size"], chunk[:8].hex())
            if has_dict:
                try:
                    doc, kind = unwrap(chunk, self.dctx)
                except Exception as ex:
                    line += "  unwrap-ERR=%s" % ex
                    emit(line)
                    continue
                if doc is None:
                    line += "  kind=None"
                    emit(line)
                    continue
                line += "  kind=%s doclen=%d" % (kind, len(doc))
                names = find_name_fields(doc)
                if names:
                    # Show all name segments (short code + display name)
                    shown = []
                    for start, length, text in names:
                        rawn = doc[start:start + length]
                        parts = [p.decode("utf-8", "replace")
                                 for p in rawn.split(b"\x00") if p]
                        shown.append("/".join(parts) if parts else text)
                    line += "  names=%s" % repr(shown)
                strs = []
                for m in re.finditer(rb"[\x20-\x7e]{4,40}", doc[:600]):
                    strs.append(m.group().decode("ascii", "replace"))
                    if len(strs) >= 4:
                        break
                if strs:
                    line += "  strs=%s" % strs
                # For CHAR entries, also report slot if present
                if e["tag"] == b"CHAR":
                    slot = character_slot_id(doc)
                    if slot is not None:
                        line += "  slotId=%s" % slot
            emit(line)
        emit("=" * 60)

        # Write full dump to a text file the user can share
        base = os.path.basename(path)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_name = "pk_debug_%s_%s.txt" % (base, stamp)
        candidates = [
            os.path.join(os.path.dirname(path), out_name),
            os.path.join(desktop_dir(), out_name),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), out_name),
            os.path.join(user_data_dir(), out_name),
        ]
        out_path = None
        for cand in candidates:
            try:
                with open(cand, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(lines))
                    fh.write("\n")
                out_path = cand
                break
            except OSError:
                continue
        if out_path:
            self.log("Full debug written to: %s" % out_path)
            messagebox.showinfo(
                "Debug dump",
                "Full dump of all %d entries written to:\n\n%s\n\n"
                "(Also printed in the log panel.)"
                % (c.count, out_path))
        else:
            messagebox.showinfo(
                "Debug dump",
                "Dump printed to the log (could not write a file).")

    def _browse_start_dir(self):
        """Where file pickers should open: the first detected save folder,
        else the home folder (never an unrelated working directory)."""
        for _label, root in candidate_roots():
            if os.path.isdir(root):
                return root
        return os.path.expanduser("~")

    def browse_savefile(self):
        path = filedialog.askopenfilename(
            title="Select a Portal Knights save file",
            initialdir=self._browse_start_dir())
        if path:
            self.savefile_path.set(path)
            self.save_combo.set(path)

    def browse_dictfile(self):
        path = filedialog.askopenfilename(
            title="Select pk_dict.bin",
            initialdir=program_dir(),
            filetypes=[("Dictionary file", "*.bin"), ("All files", "*.*")])
        if path:
            self.dictfile_path.set(path)

    def extract_dict(self):
        exes = find_game_exe()
        exe_path = None
        if exes:
            exe_path = exes[0]
        else:
            self.log("Couldn't find %s automatically - pick it manually."
                      % GAME_EXE_NAME)
            libs = steam_library_roots()
            exe_path = filedialog.askopenfilename(
                title="Select portal_knights_x64.exe",
                initialdir=(os.path.join(libs[0], "steamapps", "common")
                            if libs and os.path.isdir(
                                os.path.join(libs[0], "steamapps", "common"))
                            else os.path.expanduser("~")),
                filetypes=[("Portal Knights exe", GAME_EXE_NAME),
                           ("All files", "*.*")])
            if not exe_path:
                return

        dest = default_dict_path()
        try:
            dest, used_bundled = extract_dict_from_exe(exe_path, dest)
        except Exception as exc:
            self.log("Dictionary extraction failed: %s" % exc)
            messagebox.showerror("Extraction failed", str(exc))
            return

        self.dictfile_path.set(dest)
        if used_bundled:
            self.log("Couldn't extract from your exe, used the bundled "
                     "dictionary instead -> %s" % dest)
            messagebox.showinfo(
                "Used bundled dictionary",
                "Couldn't extract a dictionary from your own copy of the "
                "game exe (see the log for why), so a dictionary bundled "
                "with this tool was used instead:\n%s" % dest)
        else:
            self.log("Extracted dictionary from %s -> %s" % (exe_path, dest))
            messagebox.showinfo("Extracted",
                                "Dictionary extracted to:\n%s" % dest)

    # -- backup -----------------------------------------------------------

    def backup_current(self):
        path = self.savefile_path.get()
        if not path or not os.path.isfile(path):
            messagebox.showerror("No file", "Pick a valid save file first.")
            return
        userprofile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest_dir = os.path.join(userprofile, "Downloads", "pk_backups", stamp)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(path))
        shutil.copy2(path, dest)
        self.log("Backed up to: %s" % dest)
        messagebox.showinfo("Backed up", "Saved a copy to:\n%s" % dest)

    # -- load / list --------------------------------------------------------

    def _find_char_backup(self, char_path):
        """Locate 0200000000000000 next to the character file, and any .bak."""
        folder = os.path.dirname(char_path)
        candidates = []
        game_bak = os.path.join(folder, "0200000000000000")
        if os.path.isfile(game_bak):
            candidates.append(("game backup 0200000000000000", game_bak))
        bak = char_path + ".bak"
        if os.path.isfile(bak):
            candidates.append(("tool .bak", bak))
        # Also any pk_backups copies
        return candidates

    def restore_character_backup(self):
        """Copy the game backup (0200…) or a .bak over 0100000000000000."""
        path = self.savefile_path.get()
        info = parse_save_filename(path) if path else {}
        # Always target the real character file in the same folder
        if info.get("type") in ("character", "character_backup") and path:
            folder = os.path.dirname(path)
        else:
            # Fall back to first known character save
            folder = None
            for row in self._all_saves:
                if row[4]["type"] == "character":
                    folder = row[1]
                    path = row[3]
                    break
        if not folder:
            messagebox.showerror("No folder", "Could not find the character save folder.")
            return
        target = os.path.join(folder, "0100000000000000")
        candidates = self._find_char_backup(target)
        if not candidates:
            messagebox.showerror(
                "No backup found",
                "Neither 0200000000000000 nor a .bak was found next to:\n%s"
                % target)
            return
        # Prefer the backup with more CHAR entries
        best = None
        best_count = -1
        details = []
        for label, bak_path in candidates:
            try:
                c = load_container(bak_path)
                n = sum(1 for e in c.entries if e["tag"] == b"CHAR")
                details.append("%s — %d CHAR entr(y/ies), %d bytes"
                               % (label, n, os.path.getsize(bak_path)))
                if n > best_count:
                    best_count = n
                    best = (label, bak_path, n)
            except Exception as ex:
                details.append("%s — unreadable (%s)" % (label, ex))
        if best is None:
            messagebox.showerror("Backup unreadable", "\n".join(details))
            return
        label, bak_path, n = best
        # Compare with current
        cur_n = 0
        if os.path.isfile(target):
            try:
                cur_n = sum(1 for e in load_container(target).entries
                            if e["tag"] == b"CHAR")
            except Exception:
                pass
        if not messagebox.askyesno(
                "Restore character backup?",
                "Current 0100000000000000 has %d CHAR entr(y/ies).\n"
                "Best backup: %s has %d CHAR entr(y/ies).\n\n"
                "%s\n\n"
                "This will OVERWRITE the current character file.\n"
                "A safety copy will be written first as .pre_restore.\n\n"
                "Continue?"
                % (cur_n, label, n, "\n".join(details))):
            return
        try:
            safety = target + ".pre_restore"
            if os.path.isfile(target):
                shutil.copy2(target, safety)
            shutil.copy2(bak_path, target)
            self.log("Restored characters from %s → %s (safety: %s)"
                     % (bak_path, target, safety))
            messagebox.showinfo(
                "Restored",
                "Character file restored from:\n%s\n\n"
                "Safety copy of the previous file:\n%s\n\n"
                "Click Refresh, then Characters filter, then Load selected."
                % (bak_path, safety))
            self.refresh_saves()
            self.savefile_path.set(target)
            self._update_file_info_label()
            self.content_nb.select(self.tab_chars)
            self.load_characters()
        except Exception as ex:
            messagebox.showerror("Restore failed", str(ex))

    def _warn_if_shrunk(self, path, count):
        """Optional shrink warning — no longer persists pk_seen_entries.json."""
        return


    def _ensure_dict(self, silent=False):
        dictpath = self.dictfile_path.get()
        if not dictpath or not os.path.isfile(dictpath):
            if not silent:
                messagebox.showerror(
                    "No dictionary",
                    "Pick pk_dict.bin first (the 262144-byte file extracted "
                    "from the game exe).")
            return False
        if self.dctx is not None and self.cctx is not None:
            return True
        try:
            self.dctx, self.cctx = load_dict(dictpath)
            return True
        except ImportError:
            if not silent:
                messagebox.showerror(
                    "Missing package",
                    "The 'zstandard' package isn't installed.\n\n"
                    "Run:  " + pip_install_hint("zstandard"))
            else:
                self.log("Dict not loaded yet: zstandard package missing")
            return False
        except Exception as exc:
            if not silent:
                messagebox.showerror("Dictionary error", str(exc))
            else:
                self.log("Dict not loaded yet: %s" % exc)
            return False

    def load_selected(self):
        """Load whatever is currently selected — character, universe, or world."""
        path = self.savefile_path.get()
        if not path or not os.path.isfile(path):
            messagebox.showerror("No file", "Pick a valid save file first.")
            return
        info = parse_save_filename(path)
        self._current_info = info
        if info["type"] in ("character", "character_backup"):
            self.content_nb.select(self.tab_chars)
            self.load_characters()
        elif info["type"] == "universe":
            self.content_nb.select(self.tab_univ)
            self.load_universe_file(path)
        elif info["type"] == "world":
            self.content_nb.select(self.tab_world)
            self.load_world_file(path)
        elif info["type"] in ("options", "misc", "unknown"):
            # Don't pretend these are characters — dump and explain
            self.log("Selected %s (%s). Use Debug dump for details."
                     % (os.path.basename(path), info["label"]))
            self.debug_dump()
            messagebox.showinfo(
                "Not a character / universe / world",
                "%s\n\nThis is not the character file.\n"
                "Character data is in 0100000000000000.\n"
                "A debug dump was written to the log."
                % info["label"])
        else:
            self.debug_dump()

    def _refresh_universes_from_disk(self):
        """Re-scan disk then rebuild the Universes tab (same issue as Worlds)."""
        self._all_saves = find_saves()
        self._apply_save_filter()
        self.refresh_universe_list(quick=False)
        n = sum(1 for r in self._all_saves if r[4].get("type") == "universe")
        self.log("Universes on disk: %d" % n)

    def refresh_universe_list(self, quick=False):
        """Fill the Universes tab from discovered 03… files."""
        # Opportunistic, silent: if the dict wasn't loaded yet (e.g. this
        # is the very first call, before anything else triggered
        # _ensure_dict()), try now so names resolve immediately instead
        # of showing "(need dict)" until a manual refresh.
        if self.dctx is None:
            self._ensure_dict(silent=True)
        for row in self.univ_tree.get_children():
            self.univ_tree.delete(row)
        self._univ_rows = {}
        # Newest first already from find_saves; keep that order
        for label, root, fname, full, info, mtime in self._all_saves:
            if info["type"] != "universe":
                continue
            name = "(not loaded)"
            mode = ""
            islands = "?"
            size = "?"
            mod_s = ""
            try:
                size = "{:,}".format(os.path.getsize(full))
            except OSError:
                pass
            try:
                if mtime:
                    mod_s = datetime.fromtimestamp(mtime).strftime(
                        "%Y-%m-%d %H:%M")
            except (OSError, ValueError, OverflowError, TypeError):
                mod_s = ""
            # Island count is available from the entry table without decompress
            try:
                c = load_container(full)
                islands = sum(1 for e in c.entries if e["tag"] == b"ILHD")
                # Always try USHD (snappy/raw work without dict; zstd needs it).
                # Previously quick=True skipped this and left "(not loaded)".
                for e in c.entries:
                    if e["tag"] != b"USHD":
                        continue
                    try:
                        doc, kind = unwrap(c.chunk(e), self.dctx)
                    except Exception:
                        doc, kind = None, None
                    if doc:
                        n = extract_universe_name(doc)
                        if n:
                            name = n
                        mode = extract_universe_gameplay_mode(doc) or mode
                    elif kind == "need-dict":
                        name = "(need dict)"
                    break
            except Exception as ex:
                name = "(error: %s)" % ex
            # universe 0 is valid — do not use `or "?"` (0 is falsy)
            slot_s = info.get("universe")
            if slot_s is None:
                slot_s = "?"
            mode_s = mode or "—"
            iid = self.univ_tree.insert(
                "", "end",
                values=(slot_s, name, mode_s, islands, size, mod_s, fname))
            self._univ_rows[iid] = full

    def open_selected_universe(self):
        sel = self.univ_tree.selection()
        if not sel:
            return
        path = self._univ_rows.get(sel[0])
        if path:
            self.savefile_path.set(path)
            self._update_file_info_label()
            self.load_universe_file(path)

    def _cache_universe_meta(self, upath, uslot):
        """Read USHD.gameplayMode + CIPI roster into self._universe_meta[slot]."""
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        gameplay_mode = None
        cipi_by_loc = {}
        try:
            if not self._ensure_dict():
                return
            uc = load_container(upath)
            for e in uc.entries:
                if e.get("tag") == b"USHD":
                    try:
                        doc, _ = unwrap(uc.chunk(e), self.dctx)
                        gameplay_mode = extract_universe_gameplay_mode(doc)
                    except Exception:
                        pass
                elif e.get("tag") == b"CIPI":
                    try:
                        doc, _ = unwrap(uc.chunk(e), self.dctx)
                        for isl in extract_cipi_islands(doc):
                            loc = isl.get("location")
                            if loc is not None:
                                cipi_by_loc[loc] = isl
                    except Exception:
                        pass
        except Exception:
            return
        self._universe_meta[uslot] = {
            "gameplay_mode": gameplay_mode,
            "cipi": cipi_by_loc,
            "path": upath,
        }

    def load_universe_file(self, path):

        if not self._ensure_dict():
            return
        try:
            self.container = load_container(path)
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return
        hdr_ok, dat_ok = self.container.verify()
        self.log("Loaded universe %s — %d entries, header %s, data %s"
                 % (path, self.container.count,
                    "ok" if hdr_ok else "BAD", "ok" if dat_ok else "BAD"))
        uinfo = parse_save_filename(path)
        uslot = uinfo.get("universe")
        gameplay_mode = None
        cipi_by_loc = {}
        # Universe display name + Creative flag
        for e in self.container.entries:
            if e["tag"] == b"USHD":
                try:
                    doc, _k = unwrap(self.container.chunk(e), self.dctx)
                except Exception:
                    doc = None
                if doc:
                    uname = extract_universe_name(doc)
                    if uname:
                        self.log("  universe name: %s" % uname)
                    gameplay_mode = extract_universe_gameplay_mode(doc)
                    if gameplay_mode:
                        self.log("  gameplay mode: %s" % gameplay_mode)
                break
        # CIPI creative island roster (custom names / templates)
        for e in self.container.entries:
            if e["tag"] != b"CIPI":
                continue
            try:
                doc, _k = unwrap(self.container.chunk(e), self.dctx)
            except Exception:
                doc = None
            if not doc:
                continue
            for isl in extract_cipi_islands(doc):
                loc = isl.get("location")
                if loc is None:
                    continue
                cipi_by_loc[loc] = isl
                if isl.get("name") or (isl.get("templateId") or "").startswith("Creative"):
                    self.log("  CIPI slot %s: %s  template=%s  themeCRC=%s"
                             % (("%X" % loc),
                                isl.get("name") or "(unnamed)",
                                isl.get("templateId") or "?",
                                isl.get("themeCRC")))
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        self._universe_meta[uslot] = {
            "gameplay_mode": gameplay_mode,
            "cipi": cipi_by_loc,
            "path": path,
        }
        # Recount with names
        self.refresh_universe_list(quick=False)
        # Log islands — prefer CIPI name when Creative
        n_named = 0
        for e in self.container.entries:
            if e["tag"] != b"ILHD":
                continue
            loc_code, loc_name = island_location_from_entry_id(e["id"])
            try:
                doc, kind = unwrap(self.container.chunk(e), self.dctx)
            except Exception:
                doc = None
            meta = extract_island_seed_and_size(doc) if doc else {}
            cipi = cipi_by_loc.get(loc_code) or cipi_by_loc.get(e["id"] & 0xFFFF)
            if gameplay_mode == "Creative" and cipi and cipi.get("name"):
                label = "%s [Creative]" % cipi["name"]
                n_named += 1
            elif gameplay_mode == "Creative":
                label = "Creative slot 0x%X" % (loc_code or 0)
                if cipi and cipi.get("templateId"):
                    label += " (%s)" % cipi["templateId"]
            else:
                label = loc_name or ("0x%X" % loc_code)
                if loc_name:
                    n_named += 1
            self.log("  island %-28s  id=%08x  seed=%s  size=%s"
                     % (label, e["id"], meta.get("seed"),
                        meta.get("islandSize")))
        if gameplay_mode == "Creative":
            self.log("  Creative universe — story location names not used")
        else:
            self.log("  %d / %d islands matched known location names"
                     % (n_named,
                        sum(1 for e in self.container.entries
                            if e["tag"] == b"ILHD")))
        # Filter Worlds tab to this universe's slot only
        info = parse_save_filename(path)
        slot = info.get("universe")
        self._world_universe_filter = slot
        self.refresh_world_list(quick=True)
        if slot is not None:
            self.log("  Worlds tab filtered to universe slot %s" % slot)
            if hasattr(self, "world_univ_filter_var"):
                self.world_univ_filter_var.set(
                    "Filter: universe slot %s" % slot)
            if self.world_tree.get_children():
                try:
                    self.content_nb.select(self.tab_world)
                except Exception:
                    pass
            else:
                messagebox.showinfo(
                    "No world files yet",
                    "Universe slot %s has no world files on this PC. The "
                    "game should create one when you visit an island." % slot)
        else:
            if hasattr(self, "world_univ_filter_var"):
                self.world_univ_filter_var.set("Filter: all universes")

    def clear_world_universe_filter(self):
        """Show worlds from every universe again."""
        self._world_universe_filter = None
        self.refresh_world_list(quick=True)
        self.log("Worlds tab: showing all universes")
        if hasattr(self, "world_univ_filter_var"):
            self.world_univ_filter_var.set("Filter: all universes")

    def _filter_world_tree(self):
        """Show/hide world rows by the Search box (name, code, file, univ)."""
        q = (self.world_search_var.get() if hasattr(self, "world_search_var")
             else "") or ""
        q = q.strip().lower()
        all_iids = list(getattr(self, "_world_rows", {}).keys())
        if not all_iids:
            if hasattr(self, "world_search_status"):
                self.world_search_status.set("")
            return
        # Allow matching "105", "0105", "0x105", "autumn", "1-06"
        q_hex = q[2:] if q.startswith("0x") else q
        shown = 0
        for iid in all_iids:
            vals = (self.world_tree.item(iid, "values")
                    if self.world_tree.exists(iid) else ())
            path = self._world_rows.get(iid) or ""
            blob = " ".join(str(v) for v in vals).lower() + " " + path.lower()
            # also expand location code forms: 105, 0105, 0x105
            if len(vals) >= 2:
                loc = str(vals[1]).lower()
                blob += " %s 0%s 0x%s" % (loc, loc, loc)
                # zero-stripped / padded variants
                try:
                    n = int(loc, 16)
                    blob += " %x %03x %04x" % (n, n, n)
                except ValueError:
                    pass
            ok = (not q) or (q in blob) or (q_hex and q_hex in blob)
            if ok:
                try:
                    if not self.world_tree.exists(iid):
                        self.world_tree.reattach(iid, "", "end")
                    shown += 1
                except Exception:
                    try:
                        self.world_tree.move(iid, "", "end")
                        shown += 1
                    except Exception:
                        pass
            else:
                try:
                    self.world_tree.detach(iid)
                except Exception:
                    pass
        if hasattr(self, "world_search_status"):
            if q:
                self.world_search_status.set(
                    "%d / %d shown" % (shown, len(all_iids)))
            else:
                self.world_search_status.set("")

    def _refresh_worlds_from_disk(self):
        """Re-scan save folders on disk, then rebuild the Worlds list.

        The old Refresh only re-drew from a cached _all_saves list, so new
        04… files never appeared. This always calls find_saves() first.
        """
        before = sum(1 for r in getattr(self, "_all_saves", [])
                     if r[4].get("type") == "world")
        self._all_saves = find_saves()
        after = sum(1 for r in self._all_saves if r[4].get("type") == "world")
        # Keep the top combo in sync too
        self._apply_save_filter()
        self.refresh_universe_list(quick=True)
        self.refresh_world_list(quick=True)
        added = after - before
        msg = "Worlds on disk: %d" % after
        if added > 0:
            msg += "  (+%d new)" % added
        elif added < 0:
            msg += "  (%d removed)" % (-added)
        else:
            msg += "  (no change)"
        self.log(msg)
        if hasattr(self, "world_search_status"):
            self.world_search_status.set(msg)
        # Optional background chest-count pass for new files only
        self.after(100, lambda: self.refresh_world_list_full(
            incremental=True, silent=True))

    def refresh_world_list(self, quick=True):
        """Fill the Worlds tab from discovered 04… files.

        Sorted by last-modified (newest first). Chunk counts come from the
        KSC1 entry table (no decompress). Chest counts need decompress and
        are only filled when quick=False (after Load / Refresh with dict).
        When _world_universe_filter is set, only that universe's worlds show.
        """
        # Same opportunistic, silent dict load as refresh_universe_list.
        if self.dctx is None:
            self._ensure_dict(silent=True)
        for row in self.world_tree.get_children():
            self.world_tree.delete(row)
        self._world_rows = {}
        # Collect then sort by mtime desc so newest worlds appear at top
        rows = []
        univ_filt = getattr(self, "_world_universe_filter", None)
        if hasattr(self, "world_univ_filter_var"):
            if univ_filt is not None:
                self.world_univ_filter_var.set(
                    "Filter: universe slot %s" % univ_filt)
            else:
                self.world_univ_filter_var.set("Filter: all universes")
        for label, root, fname, full, info, mtime in self._all_saves:
            if info["type"] != "world":
                continue
            if univ_filt is not None and info.get("universe") != univ_filt:
                continue
            rows.append((mtime, label, root, fname, full, info))
        rows.sort(key=lambda r: r[0], reverse=True)

        for mtime, label, root, fname, full, info in rows:
            chunks = "?"
            chests = "?"
            size = "?"
            try:
                size = "{:,}".format(os.path.getsize(full))
            except OSError:
                pass
            # Tag counts never need the zstd dictionary
            try:
                c = load_container(full)
                n_flck = sum(1 for e in c.entries if e["tag"] == b"FLCK")
                n_bkck = sum(1 for e in c.entries if e["tag"] == b"BKCK")
                n_ilas = sum(1 for e in c.entries if e["tag"] == b"ILAS")
                chunks = n_flck + n_bkck
                # BKCK entries large enough to possibly hold inventories
                # (shown even in quick mode as a lower-bound hint)
                big_bkck = sum(1 for e in c.entries
                               if e["tag"] == b"BKCK" and e["size"] >= 400)
                if quick:
                    # Lower-bound hint: BKCK large enough to hold inventory
                    chests = "~%d?" % big_bkck if big_bkck else "0"
                elif self.dctx is not None:
                    # Count inventory *entities*, not BKCK chunks
                    chest_n = 0
                    for e in c.entries:
                        if e["tag"] != b"BKCK":
                            continue
                        try:
                            doc, _k = unwrap(c.chunk(e), self.dctx)
                        except Exception:
                            continue
                        if doc:
                            chest_n += count_inventory_entities_in_doc(doc)
                    chests = chest_n
                if n_ilas and chunks == 0:
                    chunks = "ILAS×%d" % n_ilas
            except Exception as ex:
                chunks = "err"
                if getattr(self, "_debug", False):
                    self.log("world scan %s: %s" % (fname, ex))
            loc = info.get("location")
            loc_s = ("%X" % loc) if loc is not None else "?"
            # Prefer cached custom name from a previous Open / scan
            meta = getattr(self, "_world_meta", {}).get(full) or {}
            if not hasattr(self, "_universe_meta"):
                self._universe_meta = {}
            base_name = resolve_world_display_name(
                info,
                universe_meta=self._universe_meta,
                dctx=self.dctx,
                save_rows=getattr(self, "_all_saves", None),
            )
            if meta.get("display_name"):
                display_name = meta["display_name"]
            else:
                display_name = base_name
            if meta.get("chests") is not None and not quick:
                chests = meta["chests"]
            mod_s = ""
            try:
                if mtime:
                    mod_s = datetime.fromtimestamp(mtime).strftime(
                        "%Y-%m-%d %H:%M")
            except (OSError, ValueError, OverflowError, TypeError):
                mod_s = ""
            iid = self.world_tree.insert(
                "", "end",
                values=(info.get("universe") if info.get("universe") is not None
                        else "?",
                        loc_s,
                        display_name,
                        chunks, chests, size, mod_s, fname))
            self._world_rows[iid] = full
            photo = load_icon_photo(world_icon_path(display_name),
                                    size=18, master=self)
            if photo is not None:  # cached, so the reference stays alive
                self.world_tree.item(iid, image=photo)
        self._filter_world_tree()

    def open_template_editor(self, preset_crc=None, preset_name=None):
        """Browse / add TemplateCRC names (saved to pk_templates.json)."""
        dlg = tk.Toplevel(self)
        dlg.title("TemplateCRC dictionary")
        dlg.geometry("720x480")
        ttk.Label(
            dlg,
            text="Names come from pk_templates.json (NPCs, enemies, props…). "
                 "Only Sign + Landing Pad are hard-coded. Edit JSON or add below.",
        ).pack(anchor="w", padx=8, pady=6)

        search_fr = ttk.Frame(dlg)
        search_fr.pack(fill="x", padx=8)
        ttk.Label(search_fr, text="Filter:").pack(side="left")
        fvar = tk.StringVar()
        fentry = ttk.Entry(search_fr, textvariable=fvar, width=28)
        fentry.pack(side="left", padx=4)
        dlg.bind("<Control-f>", lambda _e: (
            fentry.focus_set(), fentry.selection_range(0, "end")))
        dlg.bind("<Control-F>", lambda _e: (
            fentry.focus_set(), fentry.selection_range(0, "end")))

        cols = ("hex", "dec", "name", "kind", "source")
        tree = ttk.Treeview(dlg, columns=cols, show="headings", height=14)
        for col, text, w in (("hex", "Hash (hex)", 110),
                             ("dec", "Hash (dec)", 110),
                             ("name", "Name", 240),
                             ("kind", "Kind", 70),
                             ("source", "Source", 70)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)

        def refill(_evt=None):
            q = (fvar.get() or "").strip().lower()
            tree.delete(*tree.get_children())
            rows = []
            for crc, name in sorted(all_known_templates().items(),
                                    key=lambda kv: (kv[1].lower(), kv[0])):
                kind = "npc"
                if crc in ENEMY_TEMPLATE_CRCS:
                    kind = "enemy"
                elif crc in WORLD_TEMPLATES and crc not in NPC_TEMPLATES:
                    kind = "world"
                if crc in NPC_TEMPLATES and "(trader)" in name.lower():
                    kind = "trader"
                meta = _USER_TEMPLATE_META.get(crc)
                source = "user" if meta else "built-in"
                if meta:
                    kind = meta.get("kind") or kind
                blob = ("%s %s %s %s" % (name, kind, crc, "0x%08X" % (int(crc) & 0xFFFFFFFF))).lower()
                if q and q not in blob:
                    continue
                rows.append((crc, name, kind, source))
            for crc, name, kind, source in rows:
                tree.insert("", "end", values=(
                    "0x%08X" % crc, crc, name, kind, source))

        fvar.trace_add("write", lambda *_: refill())
        refill()

        add_fr = ttk.LabelFrame(dlg, text="Add / update")
        add_fr.pack(fill="x", padx=8, pady=6)
        ttk.Label(add_fr, text="CRC (hex or dec):").grid(
            row=0, column=0, sticky="w", padx=4, pady=2)
        crc_var = tk.StringVar(
            value=("0x%08X" % (int(preset_crc) & 0xFFFFFFFF)
                   if preset_crc is not None else ""))
        ttk.Entry(add_fr, textvariable=crc_var, width=18).grid(
            row=0, column=1, sticky="w", padx=4, pady=2)
        ttk.Label(add_fr, text="Name:").grid(
            row=0, column=2, sticky="w", padx=4, pady=2)
        name_var = tk.StringVar(value=preset_name or "")
        ttk.Entry(add_fr, textvariable=name_var, width=28).grid(
            row=0, column=3, sticky="w", padx=4, pady=2)
        ttk.Label(add_fr, text="Kind:").grid(
            row=1, column=0, sticky="w", padx=4, pady=2)
        kind_var = tk.StringVar(value="world")
        ttk.Combobox(add_fr, textvariable=kind_var, width=12, state="readonly",
                     values=("world", "enemy", "npc", "trader", "quest")).grid(
            row=1, column=1, sticky="w", padx=4, pady=2)

        def do_add():
            raw = (crc_var.get() or "").strip()
            nm = (name_var.get() or "").strip()
            if not raw or not nm:
                messagebox.showerror("Missing", "CRC and name required.",
                                     parent=dlg)
                return
            try:
                crc = int(raw, 0) & 0xFFFFFFFF
            except ValueError:
                messagebox.showerror("Bad CRC", "Use hex (0x…) or decimal.",
                                     parent=dlg)
                return
            try:
                path = save_user_template(crc, nm, kind_var.get())
            except Exception as ex:
                messagebox.showerror("Save failed", str(ex), parent=dlg)
                return
            self.log("Template saved: 0x%08X → %s (%s) in %s"
                     % (crc, nm, kind_var.get(), path))
            refill()
            messagebox.showinfo(
                "Saved",
                "0x%08X = %s\n\nWritten to:\n%s" % (crc, nm, path),
                parent=dlg)

        ttk.Button(add_fr, text="Save to JSON", command=do_add).grid(
            row=1, column=3, sticky="e", padx=4, pady=4)

        def use_selected():
            sel = tree.selection()
            if not sel:
                return
            vals = tree.item(sel[0], "values")
            crc_var.set(vals[0])
            name_var.set(vals[2])
            kind_var.set(vals[3] if vals[3] in (
                "world", "enemy", "npc", "trader") else "world")

        tree.bind("<<TreeviewSelect>>", lambda _e: use_selected())
        bf = ttk.Frame(dlg)
        bf.pack(fill="x", padx=8, pady=6)
        ttk.Button(bf, text="Close", command=dlg.destroy).pack(side="right")

    def _autoload_world_scan(self):
        """Background chest-count scan after startup / refresh.

        Only scans worlds that have no cached count yet, or whose file
        mtime is newer than the last scan. Avoids re-decompressing every
        world on every launch.
        """
        if self.dctx is None:
            return
        if self._world_scan_thread is not None and \
                self._world_scan_thread.is_alive():
            return
        self.refresh_world_list_full(incremental=True, silent=True)

    def refresh_world_list_full(self, incremental=False, silent=False):
        """Full scan: populate the list immediately (quick pass, no
        decompression), then fill in accurate chest counts as they're
        computed on a background thread.

        This is the slow path - it decompresses every BKCK chunk in
        every world save - so it never runs on the UI thread. Results
        stream back through _world_scan_queue and are applied to the
        Treeview from _poll_world_scan_queue, which always runs on the
        main thread via self.after(); the worker thread itself never
        touches a Tkinter widget.

        incremental=True: only scan worlds missing a cached chest count
        or whose file mtime is newer than the last scan.
        silent=True: don't pop error dialogs (used by auto-start).
        """
        if self._world_scan_thread is not None and \
                self._world_scan_thread.is_alive():
            return  # a scan is already running
        if self.dctx is None:
            if not silent:
                messagebox.showerror(
                    "No dictionary",
                    "Load a zstd dictionary first (see the Dictionary row "
                    "above) - chest counts need it to decompress chunks.")
            return

        # Fast pass first so the list is populated immediately; the
        # quick lower-bound chest hint shows until the real count for
        # that row comes back from the worker.
        self.refresh_world_list(quick=True)
        all_targets = list(self._world_rows.items())  # [(iid, full_path), ...]
        if not all_targets:
            return

        if not hasattr(self, "_world_meta"):
            self._world_meta = {}

        if incremental:
            targets = []
            for iid, full in all_targets:
                meta = self._world_meta.get(full) or {}
                need = meta.get("chests") is None
                if not need:
                    try:
                        mtime = os.path.getmtime(full)
                        scanned_at = meta.get("scanned_mtime")
                        if scanned_at is None or mtime > scanned_at + 0.5:
                            need = True
                    except OSError:
                        need = True
                if need:
                    targets.append((iid, full))
            if not targets:
                # Everything already cached — just paint cached counts
                for iid, full in all_targets:
                    meta = self._world_meta.get(full) or {}
                    if meta.get("chests") is not None and \
                            self.world_tree.exists(iid):
                        self.world_tree.set(iid, "chests", meta["chests"])
                return
        else:
            targets = all_targets

        self._world_scan_cancel.clear()
        self._set_scanning_state(True, total=len(targets))
        dctx = self.dctx

        def worker():
            for i, (iid, full) in enumerate(targets):
                if self._world_scan_cancel.is_set():
                    self._world_scan_queue.put(("cancelled", None, None))
                    return
                chest_n = "err"
                scanned_mtime = None
                try:
                    # Only one thread may use the shared zstd context at
                    # a time; the main-thread buttons that could also
                    # decompress are disabled for the scan's duration
                    # (see _scan_lock_widgets), so this lock only ever
                    # guards against another scan, not real contention.
                    with self._dctx_lock:
                        try:
                            scanned_mtime = os.path.getmtime(full)
                        except OSError:
                            scanned_mtime = None
                        c = load_container(full)
                        n = 0
                        for e in c.entries:
                            if e["tag"] != b"BKCK":
                                continue
                            try:
                                doc, _k = unwrap(c.chunk(e), dctx)
                            except Exception:
                                continue
                            if doc:
                                n += count_inventory_entities_in_doc(doc)
                        chest_n = n
                except Exception:
                    chest_n = "err"
                self._world_scan_queue.put(
                    ("row", iid, (chest_n, full, scanned_mtime)))
                self._world_scan_queue.put(("progress", i + 1, len(targets)))
            self._world_scan_queue.put(("done", None, None))

        self._world_scan_thread = threading.Thread(target=worker,
                                                    daemon=True)
        self._world_scan_thread.start()
        self.after(50, self._poll_world_scan_queue)

    def cancel_world_scan(self):
        if self._world_scan_thread is not None and \
                self._world_scan_thread.is_alive():
            self._world_scan_cancel.set()
            self.world_scan_status.set("Cancelling…")

    def _set_scanning_state(self, scanning, total=None):
        state = "disabled" if scanning else "normal"
        # Rescan / Cancel buttons were removed; attributes may be None.
        btn = getattr(self, "world_full_scan_btn", None)
        if btn is not None:
            try:
                btn.configure(state=state)
            except Exception:
                pass
        cancel = getattr(self, "world_scan_cancel_btn", None)
        if cancel is not None:
            try:
                cancel.configure(
                    state=("normal" if scanning else "disabled"))
            except Exception:
                pass
        for w in getattr(self, "_scan_lock_widgets", []) or []:
            try:
                w.configure(state=state)
            except Exception:
                pass
        try:
            self.world_scan_status.set(
                "Scanning %d world(s) for chest counts…" % (total or 0)
                if scanning else "")
        except Exception:
            pass

    def _poll_world_scan_queue(self):
        """Runs on the main thread via self.after(). Drains whatever the
        worker thread has queued and applies it to the Treeview - the
        only place scan results ever touch a widget."""
        try:
            while True:
                kind, a, b = self._world_scan_queue.get_nowait()
                if kind == "row":
                    iid = a
                    # Worker may send plain chest_n or
                    # (chest_n, full_path, scanned_mtime) for caching.
                    if isinstance(b, tuple):
                        chest_n, full, scanned_mtime = b
                        if not hasattr(self, "_world_meta"):
                            self._world_meta = {}
                        meta = self._world_meta.get(full) or {}
                        meta["chests"] = chest_n
                        if scanned_mtime is not None:
                            meta["scanned_mtime"] = scanned_mtime
                        self._world_meta[full] = meta
                    else:
                        chest_n = b
                    if self.world_tree.exists(iid):
                        self.world_tree.set(iid, "chests", chest_n)
                elif kind == "progress":
                    done, total = a, b
                    self.world_scan_status.set(
                        "Scanning… %d / %d world(s)" % (done, total))
                elif kind in ("done", "cancelled"):
                    self._set_scanning_state(False)
                    self._world_scan_thread = None
                    self.log("World scan cancelled." if kind == "cancelled"
                             else "World scan complete.")
                    return
        except queue.Empty:
            pass
        self.after(50, self._poll_world_scan_queue)

    def open_selected_world(self):
        """Explicitly load the highlighted world (selection alone does nothing)."""
        sel = self.world_tree.selection()
        if not sel:
            messagebox.showinfo("No selection",
                                "Highlight a world row first.")
            return
        path = self._world_rows.get(sel[0])
        if path:
            self.savefile_path.set(path)
            self._update_file_info_label()
            self.load_world_file(path)

    def strip_world_to_landing_pad(self):
        """TEST tool: wipe all blocks + props, keep only the landing pad entity.

        - Zeros BKCK voxelData (dirt, water, pad surface, …)
        - Removes every non–landing-pad entity
        - Drops empty BKCK chunks from the container (no pad left)
        - Drops ALL FLCK (fluid columns) and ILAS (analysis blobs)
          — these are ~95% of a built-up creative world's size
        - Writes once with a rolling .bak backup

        Landing pad entity is enough to place blocks again in-game.
        """
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world in the Worlds tab first.")
            return
        if not self._ensure_dict():
            return
        if not messagebox.askyesno(
                "Strip world to landing pad?",
                "This will permanently clear ALL blocks, water, and props "
                "on:\n\n%s\n\n"
                "Also removes fluid chunks (FLCK) and analysis blobs (ILAS) "
                "so the file can shrink toward a fresh creative size.\n\n"
                "Only the landing-pad entity is kept. A .bak backup is "
                "written first.\n\nContinue?" % os.path.basename(path),
                parent=self):
            return
        try:
            container = load_container(path)
        except Exception as ex:
            messagebox.showerror("Load failed", str(ex))
            return
        self.container = container
        self.savefile_path.set(path)

        pad_crcs = landing_pad_template_crcs()
        n_vox_cleared = 0
        n_ents_removed = 0
        n_pads_kept = 0
        n_bkck_kept = 0
        n_bkck_dropped = 0
        n_flck_dropped = 0
        n_ilas_dropped = 0
        n_other_kept = 0
        new_entries = []
        size_before = 0
        try:
            size_before = os.path.getsize(path)
        except OSError:
            pass

        for e in container.entries:
            raw = container.chunk(e)
            tag = e.get("tag")

            # Drop fluid + analysis entirely (main size of built worlds)
            if tag == b"FLCK":
                n_flck_dropped += 1
                continue
            if tag == b"ILAS":
                n_ilas_dropped += 1
                continue

            if tag != b"BKCK":
                new_entries.append((e["id"], tag, raw))
                n_other_kept += 1
                continue

            try:
                doc, kind = unwrap(raw, self.dctx)
            except Exception as ex:
                self.log("  strip: skip BKCK id=%s unwrap: %s" % (e.get("id"), ex))
                new_entries.append((e["id"], tag, raw))
                n_bkck_kept += 1
                continue
            if not doc or kind is None:
                n_bkck_dropped += 1
                continue
            buf = bytearray(doc)
            try:
                nodes, _ = bson_parse(buf)
            except Exception as ex:
                self.log("  strip: skip BKCK id=%s parse: %s" % (e.get("id"), ex))
                new_entries.append((e["id"], tag, raw))
                n_bkck_kept += 1
                continue

            # --- zero voxelData ---
            for n in _walk(nodes):
                if n.get("key") != "voxelData" or n.get("type") != 0x05:
                    continue
                val = n.get("value")
                if not isinstance(val, (bytes, bytearray)) or not val:
                    continue
                nz = sum(1 for b in val if b)
                if nz:
                    try:
                        bson_patch(buf, n, bytes(len(val)))
                        n_vox_cleared += nz
                    except Exception as ex:
                        self.log("  strip: voxelData patch failed: %s" % ex)
                break

            try:
                nodes, _ = bson_parse(buf)
            except Exception:
                new_entries.append((e["id"], tag,
                                    wrap(bytes(buf), kind, self.cctx)))
                n_bkck_kept += 1
                continue

            # --- remove non-pad entities (high estart first) ---
            pads_here = 0
            for n in _walk(nodes):
                if n.get("key") != "EntityArray" or not n.get("children"):
                    continue
                keep = []
                drop = []
                for ch in n["children"]:
                    ent = ch
                    if ch.get("children"):
                        for sub in ch["children"]:
                            if sub.get("key") == "Entity":
                                ent = sub
                                break
                    is_pad = False
                    for wn in _walk([ent]):
                        if wn.get("key") == "Server LandingPad Component":
                            is_pad = True
                            break
                    if not is_pad:
                        tcrc = _entity_template_crc(ent)
                        if (tcrc is not None
                                and (int(tcrc) & 0xFFFFFFFF) in pad_crcs):
                            is_pad = True
                    if is_pad:
                        keep.append(ch)
                    else:
                        drop.append(ch)
                drop.sort(key=lambda c: c.get("estart") or 0, reverse=True)
                for ch in drop:
                    try:
                        bson_remove_element(buf, n, ch)
                        n_ents_removed += 1
                    except Exception as ex:
                        self.log("  strip: remove entity failed: %s" % ex)
                pads_here = len(keep)
                n_pads_kept += pads_here
                break

            # Drop BKCK that has no pad left (empty air chunk)
            if pads_here == 0:
                n_bkck_dropped += 1
                continue

            try:
                payload = wrap(bytes(buf), kind, self.cctx)
            except Exception as ex:
                self.log("  strip: re-wrap failed id=%s: %s" % (e.get("id"), ex))
                new_entries.append((e["id"], tag, raw))
                n_bkck_kept += 1
                continue
            new_entries.append((e["id"], tag, payload))
            n_bkck_kept += 1

        if n_pads_kept == 0:
            messagebox.showerror(
                "No landing pad",
                "No landing-pad entity found — refusing to write an empty "
                "world. File unchanged.")
            return

        out = rebuild_container(new_entries)
        try:
            max_bak = 5
            for i in range(max_bak - 1, 0, -1):
                src = path + (".bak" if i == 1 else (".bak.%d" % (i - 1)))
                dst = path + (".bak.%d" % i)
                if os.path.isfile(src):
                    try:
                        if os.path.isfile(dst):
                            os.remove(dst)
                        os.replace(src, dst)
                    except OSError:
                        pass
            if os.path.isfile(path):
                try:
                    import shutil
                    shutil.copy2(path, path + ".bak")
                except OSError as ex:
                    self.log("  strip: backup failed: %s" % ex)
            tmp = path + ".tmp_strip"
            with open(tmp, "wb") as fh:
                fh.write(out)
            os.replace(tmp, path)
        except Exception as ex:
            messagebox.showerror("Write failed", str(ex))
            return False

        size_after = 0
        try:
            size_after = os.path.getsize(path)
            self.container = load_container(path)
        except Exception:
            pass
        self.log(
            "Strip to pad: %s — voxels_cleared=%d ents_removed=%d "
            "pads_kept=%d  BKCK kept/dropped=%d/%d  FLCK dropped=%d  "
            "ILAS dropped=%d  size %s → %s"
            % (os.path.basename(path), n_vox_cleared, n_ents_removed,
               n_pads_kept, n_bkck_kept, n_bkck_dropped, n_flck_dropped,
               n_ilas_dropped,
               "{:,}".format(size_before), "{:,}".format(size_after)))
        messagebox.showinfo(
            "Strip complete",
            "Cleared %d voxel(s), removed %d entit(y/ies).\n"
            "Pads kept: %d\n"
            "Dropped: %d empty BKCK, %d FLCK, %d ILAS\n\n"
            "Size: %s → %s bytes\n"
            "Backup: %s.bak\n\n"
            "Reload the world in-game to verify."
            % (n_vox_cleared, n_ents_removed, n_pads_kept,
               n_bkck_dropped, n_flck_dropped, n_ilas_dropped,
               "{:,}".format(size_before), "{:,}".format(size_after),
               os.path.basename(path)))

    def _guess_custom_world_name(self, container):
        """Pick a human title from sign texts (e.g. All Items World banners).

        Prefers signs that look like welcome / version banners; strips Unity
        rich-text tags like <style=bold>.
        """
        if self.dctx is None:
            return None
        candidates = []
        for e in container.entries:
            if e["tag"] != b"BKCK":
                continue
            try:
                doc, _k = unwrap(container.chunk(e), self.dctx)
            except Exception:
                continue
            if not doc or b"User Editable String Component" not in doc:
                continue
            try:
                nodes, _ = bson_parse(bytearray(doc))
            except Exception:
                continue
            for s in extract_world_signs(nodes):
                text = (s.get("text") or "").strip()
                if not text or len(text) < 8:
                    continue
                # Strip simple rich-text tags
                clean = re.sub(r"<[^>]+>", "", text).strip()
                if not clean or len(clean) < 8:
                    continue
                score = 0
                low = clean.lower()
                if "welcome" in low:
                    score += 5
                if "all items" in low:
                    score += 8
                if "world" in low:
                    score += 3
                if re.search(r"v(?:ersion)?\s*\d", low) or re.search(
                        r"\d+\.\d+", low):
                    score += 4
                if "updated" in low:
                    score += 2
                # Prefer mid-length titles over huge instruction walls
                if 12 <= len(clean) <= 80:
                    score += 2
                elif len(clean) > 120:
                    score -= 3
                candidates.append((score, clean))
        if not candidates:
            return None
        candidates.sort(key=lambda t: (-t[0], len(t[1])))
        best_score, best = candidates[0]
        if best_score < 3:
            return None
        # Truncate for the list column
        if len(best) > 60:
            best = best[:57] + "..."
        return best

    def _update_world_row(self, path):
        """Refresh chest count + custom name for one world row only."""
        if not hasattr(self, "_world_meta"):
            self._world_meta = {}
        try:
            c = self.container if (
                self.container and self.savefile_path.get() == path
            ) else load_container(path)
        except Exception:
            return
        chest_n = 0
        if self.dctx is not None:
            for e in c.entries:
                if e["tag"] != b"BKCK":
                    continue
                try:
                    doc, _k = unwrap(c.chunk(e), self.dctx)
                except Exception:
                    continue
                if doc:
                    chest_n += count_inventory_entities_in_doc(doc)
        custom = self._guess_custom_world_name(c)
        info = parse_save_filename(path)
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        # Must use CIPI/Creative resolution — never raw WORLD_LOCATIONS alone,
        # or Open selected overwrites "canyoufindthis [Creative]" with the
        # story location code name (Tomb Of C'Thiris, Vacant Polar, …).
        base = resolve_world_display_name(
            info,
            universe_meta=self._universe_meta,
            dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None),
        )
        display = ("%s — %s" % (custom, base)) if custom else base
        try:
            scanned_mtime = os.path.getmtime(path)
        except OSError:
            scanned_mtime = None
        self._world_meta[path] = {
            "chests": chest_n,
            "custom_name": custom,
            "display_name": display,
            "scanned_mtime": scanned_mtime,
        }
        # Patch the tree row if present
        for iid, full in list(getattr(self, "_world_rows", {}).items()):
            if full != path:
                continue
            vals = list(self.world_tree.item(iid, "values"))
            # columns: univ, location, name, chunks, chests, size, file
            if len(vals) >= 5:
                vals[2] = display
                vals[4] = chest_n
                self.world_tree.item(iid, values=vals)
            break
        if custom:
            self.log("  custom name: %s" % custom)
        self.log("  chest entities: %d" % chest_n)

    def load_world_file(self, path):
        if not self._ensure_dict():
            return
        try:
            self.container = load_container(path)
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return
        hdr_ok, dat_ok = self.container.verify()
        info = parse_save_filename(path)
        # Resolve Creative display name from parent universe CIPI/USHD
        display = info.get("label") or path
        try:
            umeta = getattr(self, "_universe_meta", {}).get(
                info.get("universe"))
            if umeta is None:
                # Lazy-load parent universe metadata once
                rows = getattr(self, "_all_saves", None) or find_saves()
                wroot = os.path.dirname(path)
                for row in rows:
                    ui = row[4]
                    if (ui.get("type") == "universe"
                            and ui.get("universe") == info.get("universe")
                            and ui.get("community") == info.get("community")
                            and row[1] == wroot):
                        self._cache_universe_meta(row[3], ui.get("universe"))
                        umeta = getattr(self, "_universe_meta", {}).get(
                            info.get("universe"))
                        break
            display = resolve_world_display_name(
                info,
                universe_meta=getattr(self, "_universe_meta", {}),
                dctx=self.dctx,
                save_rows=getattr(self, "_all_saves", None),
            )
        except Exception:
            pass
        self.log("Loaded world %s — %s — %d entries, header %s, data %s"
                 % (path, display, self.container.count,
                    "ok" if hdr_ok else "BAD", "ok" if dat_ok else "BAD"))
        tags = {}
        for e in self.container.entries:
            tags[e["tag"]] = tags.get(e["tag"], 0) + 1
        self.log("  tags: " + ", ".join(
            "%s×%d" % (t.decode("ascii", "replace"), n)
            for t, n in sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))))
        # Only update THIS world's row (do NOT rescan every world — that was
        # the multi-second stall on Open selected world).
        self._update_world_row(path)

    def _resolve_world_path(self):
        """Return (path, info) for the currently targeted world file, or (None, {}).

        Prefer the Worlds-tab selection so Map/Inventories always match the
        highlighted row, even if the top combo still points at another file.
        """
        sel = ()
        try:
            sel = self.world_tree.selection()
        except Exception:
            sel = ()
        if sel:
            path = self._world_rows.get(sel[0])
            info = parse_save_filename(path) if path else {}
            if path and info.get("type") == "world":
                return path, info
        path = self.savefile_path.get()
        info = parse_save_filename(path) if path else {}
        if path and info.get("type") == "world":
            return path, info
        return None, {}

    def _scan_world_bkck(self, path):
        """Yield (entry, doc, kind, nodes, container) for every BKCK that parses."""
        container = load_container(path)
        for e in container.entries:
            if e["tag"] != b"BKCK":
                continue
            try:
                doc, kind = unwrap(container.chunk(e), self.dctx)
            except Exception:
                continue
            if not doc:
                continue
            try:
                nodes, _total = bson_parse(bytearray(doc))
            except Exception:
                continue
            yield e, doc, kind, nodes, container

    def open_world_analysis(self):
        """Stats for the selected world: chests, items, props, seed, universe."""
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (filter → Worlds, or the Worlds tab).")
            return
        if not self._ensure_dict():
            return
        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        from collections import Counter
        chest_count = 0
        inv_entity_count = 0
        prop_count = 0
        item_total = 0
        unique_crcs = set()
        non_max = []
        kind_counts = Counter()

        for e, doc, kind, nodes, container in scanned:
            if b"Server Inventory Component" in doc:
                for chest in extract_world_chests(nodes):
                    inv_entity_count += 1
                    kl, _c = classify_inventory_entity(chest)
                    kind_counts[kl] += 1
                    if kl == "chest":
                        chest_count += 1
                    for arr in chest.get("invs") or []:
                        for _si, entry in inventory_slot_map(arr).items():
                            fields = item_entry_fields(entry)
                            ii = fields.get("II")
                            sc = fields.get("SC")
                            if not ii:
                                continue
                            crc = int(ii["value"]) & 0xFFFFFFFF
                            stack = int(sc["value"]) if sc is not None else 1
                            unique_crcs.add(crc)
                            item_total += stack
                            cap = item_max_stack(crc)
                            if 0 < stack < cap:
                                nm = item_name_for_crc(crc) or ("0x%08X" % crc)
                                non_max.append((nm, crc, stack, cap))
            for o in extract_world_all_templates(nodes):
                if o.get("template") is not None:
                    prop_count += 1

        seed_info = {}
        univ_lines = []
        try:
            rows = getattr(self, "_all_saves", None) or find_saves()
            target_row = next((r for r in rows if r[3] == path), None)
            u_slot = info.get("universe")
            u_root = target_row[1] if target_row else None
            u_community = info.get("community")
            for row in rows:
                uinfo = row[4]
                if (uinfo.get("type") != "universe"
                        or uinfo.get("universe") != u_slot
                        or uinfo.get("community") != u_community
                        or (u_root is not None and row[1] != u_root)):
                    continue
                try:
                    uc = load_container(row[3])
                except Exception:
                    continue
                for e in uc.entries:
                    tag = e.get("tag")
                    if tag not in (b"USHD", b"PTHD", b"ILHD"):
                        continue
                    try:
                        docu, _k = unwrap(uc.chunk(e), self.dctx)
                    except Exception:
                        continue
                    if not docu:
                        continue
                    if tag == b"ILHD":
                        loc, _nm = island_location_from_entry_id(e["id"])
                        if info.get("location") is not None and loc == info["location"]:
                            seed_info = extract_island_seed_and_size(docu) or seed_info
                        continue
                    try:
                        nodes_u, _ = bson_parse(bytearray(docu))
                    except Exception:
                        nodes_u = []
                    if tag == b"USHD":
                        univ_lines.append("--- USHD ---")
                        nm = extract_universe_name(docu)
                        mode = extract_universe_gameplay_mode(docu)
                        if nm:
                            univ_lines.append("name = %s" % nm)
                        if mode:
                            univ_lines.append("gameplayMode = %s" % mode)
                        univ_lines.extend(extract_universe_pthd_summary(nodes_u))
                    elif tag == b"PTHD":
                        univ_lines.append("--- PTHD (id %s) ---" % e.get("id"))
                        univ_lines.extend(extract_universe_pthd_summary(nodes_u))
                break
        except Exception as ex:
            univ_lines.append("(universe read error: %s)" % ex)

        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        wname = resolve_world_display_name(
            info, universe_meta=self._universe_meta, dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None))

        dlg = tk.Toplevel(self)
        dlg.title("World analysis — %s" % wname)
        dlg.geometry("720x560")
        text = tk.Text(dlg, wrap="word", font=("Courier New", 10))
        text.pack(fill="both", expand=True, padx=8, pady=8)
        lines = []
        lines.append("World: %s" % wname)
        lines.append("File:  %s" % path)
        lines.append("")
        lines.append("=== Entities ===")
        lines.append("Inventory entities: %d" % inv_entity_count)
        lines.append("  of which kind=chest: %d" % chest_count)
        for k, n in sorted(kind_counts.items()):
            lines.append("  kind=%-14s %d" % (k, n))
        lines.append("Props / TemplateCRC entities: %d" % prop_count)
        lines.append("")
        # Missing = placeable table hashes not present in any chest/inv
        table_placeable = []
        for rec in item_table() or []:
            if not item_is_placeable(rec):
                continue
            h = _as_u32(rec.get("hash"))
            if h is None:
                continue
            table_placeable.append((h, rec.get("name") or "?",
                                    rec.get("category") or ""))
        missing = [(h, nm, cat) for h, nm, cat in table_placeable
                   if h not in unique_crcs]
        missing.sort(key=lambda t: (t[2], t[1]))

        lines.append("=== Items in inventories ===")
        lines.append("Total item count (sum of stacks): %d" % item_total)
        lines.append("Unique item CRCs in world: %d" % len(unique_crcs))
        lines.append("Placeable items in item_table: %d" % len(table_placeable))
        lines.append("Missing from world (in table, not in any inv): %d"
                     % len(missing))
        if missing:
            lines.append("  (sample of 40 missing — use List missing… for full)")
            for h, nm, cat in missing[:40]:
                lines.append("  %s  [%s]  0x%08X" % (nm, cat, h))
        lines.append("Stacks below max_stack: %d" % len(non_max))
        if non_max:
            lines.append("  (showing up to 40)")
            for nm, crc, stack, cap in sorted(non_max, key=lambda t: t[0])[:40]:
                lines.append("  %s  x%d / max %d  (0x%08X)" % (
                    nm, stack, cap, crc))
        lines.append("")
        lines.append("=== Island header (seed / size) ===")
        if seed_info:
            for k in ("seed", "width", "height", "depth", "generationVersion",
                      "islandSize"):
                if k in seed_info:
                    lines.append("%s = %s" % (k, seed_info[k]))
            for k, v in sorted(seed_info.items()):
                if k not in ("seed", "width", "height", "depth",
                             "generationVersion", "islandSize"):
                    lines.append("%s = %s" % (k, v))
        else:
            lines.append("(no seed/size found — need matching ILHD)")
        lines.append("")
        lines.append("=== Universe / PTHD ===")
        if univ_lines:
            lines.extend(univ_lines)
        else:
            lines.append("(no USHD/PTHD data found for parent universe)")
        lines.append("")
        lines.append("Note: lastVisitedIsland.islandId = 99 (0x63) is Worm Boss.")
        lines.append("0xFFFFFFFF in event slots means unused / not set.")
        text.insert("1.0", "\n".join(lines))
        text.configure(state="disabled")
        btn_row = ttk.Frame(dlg)
        btn_row.pack(fill="x", padx=8, pady=6)

        def list_missing():
            md = tk.Toplevel(dlg)
            md.title("Missing items — %d not in world" % len(missing))
            md.geometry("720x480")
            ttk.Label(
                md,
                text="Placeable hashes from item_table.json that do "
                     "not appear in any chest/mannequin/trader inventory "
                     "on this island (%d missing of %d table)."
                     % (len(missing), len(table_placeable)),
            ).pack(anchor="w", padx=8, pady=6)
            cols = ("name", "category", "hash")
            tv = ttk.Treeview(md, columns=cols, show="headings", height=18)
            for c, t, w in (("name", "Name", 280),
                            ("category", "Category", 140),
                            ("hash", "Hash", 110)):
                tv.heading(c, text=t)
                tv.column(c, width=w, anchor="w")
            tv.pack(fill="both", expand=True, padx=8, pady=4)
            for h, nm, cat in missing:
                tv.insert("", "end", values=(nm, cat, "0x%08X" % h))
            ttk.Button(md, text="Close", command=md.destroy).pack(pady=6)

        ttk.Button(btn_row, text="List missing…",
                   command=list_missing).pack(side="left")
        ttk.Button(btn_row, text="Close", command=dlg.destroy).pack(
            side="right")

    def open_world_chests(self):
        """List chests (Server Inventory) with positions; allow item/stack edits."""
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (filter → Worlds, or the Worlds tab).")
            return
        if not self._ensure_dict():
            return
        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        # Flatten to per-chest rows (entity-level)
        rows = []  # (e, doc, kind, chest_dict, container)
        for e, doc, kind, nodes, container in scanned:
            if b"Server Inventory Component" not in doc:
                continue
            for chest in extract_world_chests(nodes):
                rows.append((e, doc, kind, chest, container))

        dlg = tk.Toplevel(self)
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        _wname = resolve_world_display_name(
            info, universe_meta=self._universe_meta, dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None))
        dlg.title("Inventories — %s" % _wname)
        dlg.geometry("920x560")
        ttk.Label(
            dlg,
            text="%d inventory entity(ies) (chests, mannequins, pet boxes…). "
                 "Click column headers to sort. Double-click to edit. "
                 "Empty IBP is normal for mannequins (items live in IEQ)."
                 % len(rows),
        ).pack(anchor="w", padx=8, pady=6)

        # --- search bar: find which chests hold an item, show total count ---
        # Uses item_table.json for names + "not in world" checks.
        search_fr = ttk.Frame(dlg)
        search_fr.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(search_fr, text="Find item:").pack(side="left")
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_fr, textvariable=search_var, width=28)
        search_entry.pack(side="left", padx=4)
        search_status = tk.StringVar(value="")
        ttk.Label(search_fr, textvariable=search_status,
                  foreground="#444").pack(side="left", padx=6)

        cols = ("idx", "kind", "x", "y", "z", "items", "arrays", "chunk")
        tree = ttk.Treeview(dlg, columns=cols, show="headings", height=12,
                            selectmode="browse")
        for col, text, w in (("idx", "#", 40),
                             ("kind", "Kind", 100),
                             ("x", "X", 70), ("y", "Y", 70), ("z", "Z", 70),
                             ("items", "Items", 60),
                             ("arrays", "Arrays", 180),
                             ("chunk", "Chunk id", 90)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)
        treeview_enable_sort(tree, numeric_cols={"idx", "x", "y", "z", "items"})

        # Pre-index every (crc, stack, name) per chest for fast search
        row_data = {}
        chest_item_index = []  # parallel to rows: list of (crc, stack, name)

        def _chest_items(chest):
            out = []
            for arr in chest.get("invs") or []:
                for _si, entry in inventory_slot_map(arr).items():
                    fields = item_entry_fields(entry)
                    ii = fields.get("II")
                    sc = fields.get("SC")
                    if not ii:
                        continue
                    crc = ii["value"] if isinstance(ii, dict) else ii
                    stack = sc["value"] if sc is not None else 1
                    name = item_name_for_crc(crc) or ""
                    out.append((int(crc) & 0xFFFFFFFF, int(stack or 1), name))
            return out

        for i, (e, doc, kind, chest, container) in enumerate(rows):
            pos = chest.get("pos") or (None, None, None)
            kind_label, counts = classify_inventory_entity(chest)
            # Only show arrays that actually have items (less noise)
            arr_names = ["%s(%d)" % (k, n) for k, n in counts.items() if n]
            if not arr_names:
                arr_names = ["(empty)"]
            iid = tree.insert("", "end", values=(
                i + 1,
                kind_label,
                ("%.1f" % pos[0]) if pos[0] is not None else "?",
                ("%.1f" % pos[1]) if pos[1] is not None else "?",
                ("%.1f" % pos[2]) if pos[2] is not None else "?",
                chest["item_count"],
                ", ".join(arr_names),
                "%08X" % (int(e.get("id", 0)) & 0xFFFFFFFF),
            ))
            row_data[iid] = (e, doc, kind, chest, container)
            chest_item_index.append(_chest_items(chest))

        all_iids = list(tree.get_children(""))

        def apply_item_search(_evt=None):
            q = (search_var.get() or "").strip().lower()
            # Restore everything when the query is empty
            if not q:
                for iid in all_iids:
                    if not tree.exists(iid):
                        tree.reattach(iid, "", "end")
                search_status.set("")
                return
            # Match by name substring or hex/decimal crc
            q_crc = None
            try:
                q_crc = int(q, 0) & 0xFFFFFFFF
            except ValueError:
                pass
            match_iids = []
            total_stack = 0
            chests_with = 0
            for iid, items in zip(all_iids, chest_item_index):
                hit_stack = 0
                for crc, stack, name in items:
                    if q_crc is not None and crc == q_crc:
                        hit_stack += stack
                    elif q and q in search_name(name):
                        hit_stack += stack
                    elif q and q in ("%08x" % crc):
                        hit_stack += stack
                if hit_stack:
                    match_iids.append(iid)
                    total_stack += hit_stack
                    chests_with += 1
            # Detach non-matches, keep matches visible
            for iid in all_iids:
                if iid in match_iids:
                    if not tree.exists(iid):
                        tree.reattach(iid, "", "end")
                else:
                    try:
                        tree.detach(iid)
                    except Exception:
                        pass
            if match_iids:
                search_status.set(
                    "Found in %d chest(s) · total count %d"
                    % (chests_with, total_stack))
            else:
                # Cross-check item_table.json so "missing" is clear
                table_hits = item_search(q, limit=8) if q_crc is None else []
                if q_crc is not None:
                    nm = item_name_for_crc(q_crc)
                    if nm:
                        search_status.set(
                            "Missing in world · 0 in chests · "
                            "item_table: %s" % nm)
                    else:
                        search_status.set(
                            "Missing in world · unknown CRC 0x%08X "
                            "(not in item_table.json)" % q_crc)
                elif table_hits:
                    names = ", ".join(
                        (r.get("name") or "?") for r in table_hits[:3])
                    search_status.set(
                        "Missing in world · 0 in chests · "
                        "item_table matches: %s" % names)
                else:
                    search_status.set(
                        "No match in chests or item_table.json")

        def show_missing_from_table():
            """List items from item_table.json that match the query
            (or a broad category slice) but are not present in any chest
            in this world. Shows name + hash so you can add them."""
            q = (search_var.get() or "").strip()
            present = set()
            for items in chest_item_index:
                for crc, _stack, _name in items:
                    present.add(crc)
            # Query table: empty query → warn (table is huge)
            if not q:
                messagebox.showinfo(
                    "Missing in world",
                    "Type a name fragment or category keyword in "
                    "Find item first (e.g. 'sword', 'helm', 'rift'), "
                    "then click Missing…\n\n"
                    "That filters item_table.json and lists "
                    "matches that are not in any chest here.",
                    parent=dlg)
                return
            table_hits = item_search(q, limit=400)
            if not table_hits:
                messagebox.showinfo(
                    "Missing in world",
                    "No items in item_table.json match %r."
                    % q, parent=dlg)
                return
            missing = []
            for rec in table_hits:
                h = rec.get("hash")
                if h is None:
                    continue
                crc = int(h) & 0xFFFFFFFF
                if crc not in present:
                    missing.append(rec)
            md = tk.Toplevel(dlg)
            md.title("Missing in world — %r (%d of %d table hits)"
                     % (q, len(missing), len(table_hits)))
            md.geometry("720x420")
            ttk.Label(
                md,
                text="Items in item_table.json matching %r that "
                     "are NOT in any chest / mannequin in this world. "
                     "%d present, %d missing."
                     % (q, len(table_hits) - len(missing), len(missing)),
            ).pack(anchor="w", padx=8, pady=6)
            cols = ("name", "category", "idx", "hash", "hash_hex")
            mt = ttk.Treeview(md, columns=cols, show="headings", height=16)
            for col, text, w in (("name", "Name", 240),
                                 ("category", "Category", 120),
                                 ("idx", "table_index", 80),
                                 ("hash", "Hash (dec)", 100),
                                 ("hash_hex", "Hash (hex)", 100)):
                mt.heading(col, text=text)
                mt.column(col, width=w, anchor="w")
            mt.pack(fill="both", expand=True, padx=8, pady=4)
            for rec in missing:
                h = int(rec.get("hash") or 0) & 0xFFFFFFFF
                ti = _table_index_of(rec)
                mt.insert("", "end", values=(
                    rec.get("name") or "?",
                    rec.get("category") or "",
                    ti if ti is not None else "",
                    h,
                    "0x%08X" % h,
                ))
            if not missing:
                ttk.Label(md, text="All matching table items are present "
                                   "in this world.",
                          foreground="#060").pack(anchor="w", padx=8)
            bf = ttk.Frame(md)
            bf.pack(fill="x", padx=8, pady=6)

            def copy_missing():
                lines = ["name\tcategory\ttable_index\thash\thash_hex"]
                for rec in missing:
                    h = int(rec.get("hash") or 0) & 0xFFFFFFFF
                    ti = _table_index_of(rec)
                    lines.append("%s\t%s\t%s\t%d\t0x%08X" % (
                        rec.get("name") or "?",
                        rec.get("category") or "",
                        "" if ti is None else ti,
                        h, h))
                md.clipboard_clear()
                md.clipboard_append("\n".join(lines))
                messagebox.showinfo("Copied",
                                    "Copied %d missing item(s)." % len(missing),
                                    parent=md)

            ttk.Button(bf, text="Copy list", command=copy_missing).pack(
                side="left")
            ttk.Button(bf, text="Close", command=md.destroy).pack(
                side="right")

        search_entry.bind("<Return>", apply_item_search)
        dlg.bind("<Control-f>", lambda _e: (search_entry.focus_set(),
                                            search_entry.selection_range(0, "end")))
        dlg.bind("<Control-F>", lambda _e: (search_entry.focus_set(),
                                            search_entry.selection_range(0, "end")))
        search_entry.bind("<KeyRelease>", lambda e: (
            apply_item_search() if not search_var.get().strip()
            else None))
        ttk.Button(search_fr, text="Search",
                   command=apply_item_search).pack(side="left", padx=2)
        ttk.Button(search_fr, text="Missing…",
                   command=show_missing_from_table).pack(side="left", padx=2)
        ttk.Button(search_fr, text="Clear",
                   command=lambda: (search_var.set(""),
                                    apply_item_search())
                   ).pack(side="left")

        detail = tk.Text(dlg, height=12, wrap="word", font=("Courier New", 9))
        detail.pack(fill="both", expand=True, padx=8, pady=4)

        def show_detail(iid):
            detail.configure(state="normal")
            detail.delete("1.0", "end")
            if iid not in row_data:
                detail.configure(state="disabled")
                return
            e, doc, kind, chest, container = row_data[iid]
            pos = chest.get("pos")
            kind_label, _c = classify_inventory_entity(chest)
            detail.insert("end", "Chunk %08X  kind=%s  template=%s\n"
                          % (e["id"], kind_label,
                             ("0x%08X" % chest["template"])
                             if chest.get("template") else "?"))
            if pos:
                detail.insert("end", "Position  x=%.3f  y=%.3f  z=%.3f\n"
                              % pos)
            for arr in chest["invs"]:
                slots = inventory_slot_map(arr)
                detail.insert("end", "\n%s — %d item(s)\n"
                              % (arr["key"], len(slots)))
                for si in sorted(slots):
                    entry = slots[si]
                    fields = item_entry_fields(entry)
                    ii = fields.get("II")
                    sc = fields.get("SC")
                    crc = ii["value"] if ii else 0
                    stack = sc["value"] if sc is not None else 1
                    label = item_name_for_crc(crc) or (
                        "0x%08X" % (crc & 0xFFFFFFFF))
                    detail.insert("end", "  slot %2d  x%-4s  %s\n"
                                  % (si + 1, stack, label))
            detail.configure(state="disabled")

        def on_select(_evt=None):
            sel = tree.selection()
            if sel:
                show_detail(sel[0])

        def edit_selected(_evt=None):
            sel = tree.selection()
            if not sel or sel[0] not in row_data:
                return
            e, doc, kind, chest, container = row_data[sel[0]]
            self._edit_chest_inventory(path, e, doc, kind, chest, container,
                                       on_done=lambda: (
                                           dlg.destroy(),
                                           self.open_world_chests()))

        tree.bind("<<TreeviewSelect>>", on_select)
        tree.bind("<Double-1>", edit_selected)
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=8, pady=6)
        ttk.Button(btns, text="Edit selected chest…",
                   command=edit_selected).pack(side="left")
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")

    def _edit_chest_inventory(self, path, e, doc, kind, chest, container,
                              on_done=None):
        """Dialog to change item / stack in one chest's inventory arrays."""
        # Load this file as the active container so commit_bson_edit works
        self.savefile_path.set(path)
        self.container = container
        self._update_file_info_label()

        dlg = tk.Toplevel(self)
        pos = chest.get("pos")
        pos_s = (" @ %.1f, %.1f, %.1f" % pos) if pos else ""
        kind_label, _counts = classify_inventory_entity(chest)
        dlg.title("Edit %s%s" % (kind_label, pos_s))
        dlg.geometry("900x520")

        nb = ttk.Notebook(dlg)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        meta = {}  # iid -> (arr_key, si, entry, fields, arr_node)

        # Prefer opening a tab that actually has items (mannequins → IEQ)
        tab_index = 0
        best_tab = 0
        best_count = -1
        # Stable order: IBP, IAB, IEQ, VEQ, PET, then any others
        order = {"IBP": 0, "IAB": 1, "IEQ": 2, "VEQ": 3, "PET": 4}
        invs_sorted = sorted(
            chest["invs"],
            key=lambda a: order.get(a["key"], 50))

        trees = []
        trees_by_key = {}

        # Chest context: majority categories from unambiguous items, used
        # to pick among shared-hash rows (same hash_hex, different names).
        ctx_crcs = []
        for arr in invs_sorted:
            for _si, entry in inventory_slot_map(arr).items():
                fields = item_entry_fields(entry)
                ii = fields.get("II")
                if ii and ii.get("value") is not None:
                    c = _as_u32(ii.get("value"))
                    if c is not None:
                        ctx_crcs.append(c)
        chest_cats = chest_context_categories(ctx_crcs)

        for arr in invs_sorted:
            frame = ttk.Frame(nb)
            slots = inventory_slot_map(arr)
            nslots = len(slots)
            nb.add(frame, text="%s (%d)" % (arr["key"], nslots))
            if nslots > best_count:
                best_count = nslots
                best_tab = tab_index
            tab_index += 1
            cols = ("slot", "name", "category", "price", "stat", "hash",
                    "stack", "cap")
            tree = ttk.Treeview(frame, columns=cols, show="headings",
                                height=14, selectmode="browse")
            for col, text, w in (("slot", "Slot", 45),
                                 ("name", "Item", 200),
                                 ("category", "Category", 100),
                                 ("price", "Price", 50),
                                 ("stat", "Dmg/Def", 65),
                                 ("hash", "Hash (hex / dec)", 150),
                                 ("stack", "Stack", 50),
                                 ("cap", "Max", 45)):
                tree.heading(col, text=text)
                tree.column(col, width=w, anchor="w")
            tree.pack(fill="both", expand=True, padx=4, pady=4)
            trees.append(tree)
            trees_by_key[arr["key"]] = tree
            treeview_enable_sort(
                tree, numeric_cols={"slot", "price", "stack", "cap"})
            for si in sorted(slots):
                entry = slots[si]
                fields = item_entry_fields(entry)
                ii = fields.get("II")
                sc = fields.get("SC")
                crc = ii["value"] if ii else 0
                stack = sc["value"] if sc is not None else 1
                cap = item_max_stack(crc) if ii else ""
                label = item_name_for_crc(
                    crc, category_hint=chest_cats) or "(unknown)"
                if ii:
                    crc32 = int(crc) & 0xFFFFFFFF
                    hash_s = "0x%08X (%d)" % (crc32, crc32)
                else:
                    hash_s = ""
                rec = item_record_for_crc(
                    crc, category_hint=chest_cats) if ii else None
                cat = (rec or {}).get("category") or ""
                price = (rec or {}).get("price")
                price_s = "" if price in (None, 0) else str(price)
                stats = parse_item_description((rec or {}).get("description"))
                if stats.get("damage") is not None:
                    stat_s = "Dmg %d" % stats["damage"]
                elif stats.get("defence") is not None:
                    stat_s = "Def %d" % stats["defence"]
                else:
                    stat_s = ""
                iid = tree.insert("", "end", values=(
                    si + 1, label, cat, price_s, stat_s, hash_s, stack, cap))
                meta[iid] = (arr["key"], si, entry, fields, arr)

            def apply_slot_display(arr_key, si, crc, fields):
                """Update one tree row after an II change; no decompress."""
                if fields.get("II") is not None:
                    fields["II"]["value"] = crc
                label = item_name_for_crc(crc, category_hint=chest_cats) or "(unknown)"
                rec = item_record_for_crc(crc, category_hint=chest_cats)
                cat = (rec or {}).get("category") or ""
                price = (rec or {}).get("price")
                price_s = "" if price in (None, 0) else str(price)
                stats = parse_item_description(
                    (rec or {}).get("description"))
                if stats.get("damage") is not None:
                    stat_s = "Dmg %d" % stats["damage"]
                elif stats.get("defence") is not None:
                    stat_s = "Def %d" % stats["defence"]
                else:
                    stat_s = ""
                hash_s = "0x%08X (%d)" % (crc, crc)
                cap = item_max_stack(crc)
                for iid, (ak, s, entry, flds, arr) in list(meta.items()):
                    if ak != arr_key or s != si:
                        continue
                    for tw in trees:
                        if not tw.exists(iid):
                            continue
                        vals = list(tw.item(iid, "values"))
                        # slot, name, category, price, stat, hash, stack, cap
                        if len(vals) >= 8:
                            vals[1] = label
                            vals[2] = cat
                            vals[3] = price_s
                            vals[4] = stat_s
                            vals[5] = hash_s
                            vals[7] = cap
                            tw.item(iid, values=vals)
                        meta[iid] = (ak, s, entry, fields, arr)
                        return

            def refresh_labels():
                """Re-resolve names from item table without closing the dialog."""
                for iid, (ak, si, entry, fields, arr) in list(meta.items()):
                    # find which tree owns this iid
                    for tw in trees:
                        if tw.exists(iid):
                            vals = list(tw.item(iid, "values"))
                            ii = fields.get("II")
                            crc = _as_u32(ii.get("value")) if ii else None
                            if crc is None:
                                break
                            label = item_name_for_crc(
                                crc, category_hint=chest_cats) or "(unknown)"
                            rec = item_record_for_crc(
                                crc, category_hint=chest_cats)
                            cat = (rec or {}).get("category") or ""
                            if len(vals) >= 3:
                                vals[1] = label
                                vals[2] = cat
                                tw.item(iid, values=vals)
                            break

            def reload_from_disk():
                """Re-read entity from container and refresh all tree rows."""
                try:
                    fresh_doc, fresh_kind = unwrap(
                        self.container.chunk(e), self.dctx)
                    fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                except Exception as ex:
                    self.log("reload_from_disk parse failed: %s" % ex)
                    return
                # rebuild meta + tree contents
                for tw in trees:
                    for iid in tw.get_children():
                        tw.delete(iid)
                meta.clear()
                for arr_n in _walk(fresh_nodes):
                    if arr_n["key"] not in ("IBP", "IAB", "IEQ", "VEQ", "PET"):
                        continue
                    if not arr_n.get("children"):
                        continue
                    slots = inventory_slot_map(arr_n)
                    # find matching tree by tab text prefix
                    target_tree = None
                    for tw in trees:
                        # match by stored arr key on first meta... use notebook
                        pass
                    # simpler: match tree order to invs_sorted keys stored on trees
                # attach arr key to each tree via trees_by_key
                for key, tw in trees_by_key.items():
                    arr_node = None
                    for arr_n in _walk(fresh_nodes):
                        if arr_n["key"] == key and arr_n.get("children") is not None:
                            arr_node = arr_n
                            break
                    if arr_node is None:
                        continue
                    slots = inventory_slot_map(arr_node)
                    for si in sorted(slots):
                        entry = slots[si]
                        fields = item_entry_fields(entry)
                        ii = fields.get("II")
                        sc = fields.get("SC")
                        crc = _as_u32(ii.get("value")) if ii else None
                        stack = sc["value"] if sc is not None else 1
                        cap = item_max_stack(crc) if crc is not None else ""
                        label = (item_name_for_crc(
                            crc, category_hint=chest_cats) if crc is not None
                                 else None) or "(unknown)"
                        hash_s = ("0x%08X (%d)" % (crc, crc)) if crc is not None else ""
                        rec = item_record_for_crc(
                            crc, category_hint=chest_cats) if crc is not None else None
                        cat = (rec or {}).get("category") or ""
                        price = (rec or {}).get("price")
                        price_s = "" if price in (None, 0) else str(price)
                        stats = parse_item_description(
                            (rec or {}).get("description"))
                        if stats.get("damage") is not None:
                            stat_s = "Dmg %d" % stats["damage"]
                        elif stats.get("defence") is not None:
                            stat_s = "Def %d" % stats["defence"]
                        else:
                            stat_s = ""
                        iid = tw.insert("", "end", values=(
                            si + 1, label, cat, price_s, stat_s, hash_s,
                            stack, cap))
                        meta[iid] = (key, si, entry, fields, arr_node)

            def make_change(tree_w):
                def change_item():
                    sel = tree_w.selection()
                    if not sel or sel[0] not in meta:
                        return
                    _ak, si, entry, fields, _arr = meta[sel[0]]
                    ii = fields.get("II")
                    if ii is None:
                        messagebox.showinfo("No II", "No item hash on this slot.",
                                            parent=dlg)
                        return

                    # Current slot hash — used to bind null-hash names
                    cur_crc = _as_u32(ii.get("value"))

                    def on_pick(rec):
                        crc = _as_u32((rec or {}).get("hash"))
                        if crc is None:
                            messagebox.showerror(
                                "No hash",
                                "That table row has no item hash.",
                                parent=dlg)
                            return
                        # Re-parse fresh doc from container for safe edit
                        try:
                            fresh_doc, fresh_kind = unwrap(
                                self.container.chunk(e), self.dctx)
                            fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                        except Exception as ex:
                            messagebox.showerror("Reload failed", str(ex),
                                                 parent=dlg)
                            return
                        target_ii = None
                        for arr_n in _walk(fresh_nodes):
                            if arr_n["key"] != _ak or not arr_n.get("children"):
                                continue
                            sm = inventory_slot_map(arr_n)
                            if si not in sm:
                                continue
                            f2 = item_entry_fields(sm[si])
                            if "II" in f2:
                                target_ii = f2["II"]
                                break
                        if target_ii is None:
                            messagebox.showerror(
                                "Not found",
                                "Could not re-locate the slot after reload.",
                                parent=dlg)
                            return
                        # Same hash already in slot — nothing to write
                        if cur_crc is not None and crc == cur_crc:
                            self.log("Slot already has 0x%08X — no save write."
                                     % crc)
                            return
                        if self.commit_bson_edit(e, fresh_doc, fresh_kind,
                                                 target_ii, crc):
                            # Update this row in-place (avoid re-decompress;
                            # container can be mid-scan / dctx busy).
                            apply_slot_display(_ak, si, crc, fields)

                    # item picker
                    pick = tk.Toplevel(dlg)
                    pick.title("Pick item for slot %d" % (si + 1))
                    pick.geometry("640x420")
                    qvar = tk.StringVar()
                    ttk.Entry(pick, textvariable=qvar).pack(fill="x", padx=8,
                                                            pady=6)
                    ttk.Label(
                        pick,
                        text="Pick an item with a known hash. "
                             "to that name in the JSON (label fix).",
                        foreground="#555",
                    ).pack(anchor="w", padx=8)
                    lb = tk.Listbox(pick, font=("Courier New", 9))
                    lb.pack(fill="both", expand=True, padx=8, pady=4)
                    found_rows = []

                    def refresh(*_a):
                        lb.delete(0, "end")
                        del found_rows[:]
                        # Search without placeable filter so null-hash names show
                        q = (qvar.get() or "").strip().lower()
                        for rec in item_table():
                            if rec.get("category") is None:
                                continue
                            if rec.get("confidence") == "unmatched":
                                continue
                            name = (rec.get("name") or "")
                            cat = (rec.get("category") or "")
                            if q and q not in search_name(rec) and q not in _s(cat).lower():
                                hh = (rec.get("hash_hex") or "")
                                if q not in _s(hh).lower() and q not in str(rec.get("hash") or ""):
                                    continue
                            found_rows.append(rec)
                            h = _as_u32(rec.get("hash"))
                            if h is None:
                                lb.insert("end", "%-36s  %-12s  [no hash]" % (
                                    name[:36], cat[:12]))
                            else:
                                lb.insert("end", "%-36s  %-12s  0x%08X" % (
                                    name[:36], cat[:12], h))
                            if len(found_rows) >= 250:
                                break

                    def do_pick(_evt=None):
                        sel2 = lb.curselection()
                        if not sel2:
                            return
                        rec = found_rows[sel2[0]]
                        pick.destroy()
                        on_pick(rec)

                    qvar.trace_add("write", refresh)
                    lb.bind("<Double-1>", do_pick)
                    ttk.Button(pick, text="Use selected",
                               command=do_pick).pack(pady=6)
                    refresh()

                def edit_stack():
                    sel = tree_w.selection()
                    if not sel or sel[0] not in meta:
                        return
                    _ak, si, entry, fields, _arr = meta[sel[0]]
                    sc = fields.get("SC")
                    if sc is None:
                        messagebox.showinfo(
                            "No stack",
                            "This slot has no stack count field.",
                            parent=dlg)
                        return
                    ii = fields.get("II")
                    crc = ii["value"] if ii else 0
                    cap = item_max_stack(crc)
                    sd = tk.Toplevel(dlg)
                    sd.title("Stack slot %d (cap %d)" % (si + 1, cap))
                    var = tk.StringVar(value=str(sc["value"]))
                    ttk.Entry(sd, textvariable=var, width=12).pack(padx=10,
                                                                   pady=10)

                    def apply():
                        try:
                            v = int(var.get().strip(), 0)
                        except ValueError:
                            messagebox.showerror("Bad value",
                                                 "Enter an integer.",
                                                 parent=sd)
                            return
                        try:
                            fresh_doc, fresh_kind = unwrap(
                                self.container.chunk(e), self.dctx)
                            fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                        except Exception as ex:
                            messagebox.showerror("Reload failed", str(ex),
                                                 parent=sd)
                            return
                        target_sc = None
                        for arr_n in _walk(fresh_nodes):
                            if arr_n["key"] != _ak or not arr_n.get("children"):
                                continue
                            sm = inventory_slot_map(arr_n)
                            if si not in sm:
                                continue
                            f2 = item_entry_fields(sm[si])
                            if "SC" in f2:
                                target_sc = f2["SC"]
                                break
                        if target_sc is None:
                            messagebox.showerror("Not found",
                                                 "Slot lost after reload.",
                                                 parent=sd)
                            return
                        if self.commit_bson_edit(e, fresh_doc, fresh_kind,
                                                 target_sc, v):
                            sd.destroy()
                            dlg.destroy()
                            if on_done:
                                on_done()

                    ttk.Button(sd, text="Apply", command=apply).pack(pady=6)

                return change_item, edit_stack

            change_item, edit_stack = make_change(tree)

            def copy_hash(tree_w=tree, quiet=False):
                sel = tree_w.selection()
                if not sel or sel[0] not in meta:
                    return
                _ak, _si, _entry, fields, _arr = meta[sel[0]]
                ii = fields.get("II")
                if not ii:
                    if not quiet:
                        messagebox.showinfo("No hash", "No II on this slot.",
                                            parent=dlg)
                    return
                crc = int(ii["value"]) & 0xFFFFFFFF
                hex_s = "0x%08X" % crc
                dec_s = str(crc)
                # Both forms: hex + decimal (tab-separated for paste into sheets)
                text = "%s\t%s" % (hex_s, dec_s)
                try:
                    dlg.clipboard_clear()
                    dlg.clipboard_append(text)
                    dlg.update_idletasks()
                    if not quiet:
                        messagebox.showinfo(
                            "Hash copied",
                            "Copied:\n  %s\n  %s (decimal)" % (hex_s, dec_s),
                            parent=dlg)
                except Exception as ex:
                    if not quiet:
                        messagebox.showerror("Clipboard", str(ex), parent=dlg)

            def on_ctrl_c(evt, tree_w=tree):
                copy_hash(tree_w, quiet=True)
                return "break"

            tree.bind("<Control-c>", on_ctrl_c)
            tree.bind("<Control-C>", on_ctrl_c)
            # Double-click row also copies hash (quiet)
            tree.bind("<Double-Button-1>",
                      lambda e, tw=tree: copy_hash(tw, quiet=True))

            bf = ttk.Frame(frame)
            bf.pack(fill="x", padx=4, pady=4)
            ttk.Button(bf, text="Change item…",
                       command=change_item).pack(side="left")
            ttk.Button(bf, text="Edit stack…",
                       command=edit_stack).pack(side="left", padx=6)
            ttk.Button(bf, text="Copy hash",
                       command=copy_hash).pack(side="left", padx=6)

        # Jump to the array that actually has items (e.g. IEQ on mannequins)
        try:
            if best_count > 0:
                nb.select(best_tab)
        except Exception:
            pass

        ttk.Button(dlg, text="Close", command=dlg.destroy).pack(pady=6)


    def open_world_voxels(self):
        """Inspect BKCK voxelData — 1 cell = 1 block; pad surface = id 251 (16)."""
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (Worlds tab).")
            return
        if not self._ensure_dict():
            return
        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        rows = []
        chunk_summaries = []
        total_nz = 0
        for e, doc, kind, nodes, container in scanned:
            for vx in extract_bkck_voxels(nodes, e.get("id")):
                nz = vx["non_zero"]
                total_nz += len(nz)
                chunk_summaries.append(vx)
                by_val = {}
                for i, b in nz:
                    by_val.setdefault(b, []).append(i)
                for val, idxs in sorted(by_val.items()):
                    idxs = sorted(idxs)
                    x, y, z = voxel_index_xyz(idxs[0])
                    sample = "%d,%d,%d" % (x, y, z)
                    if len(idxs) > 1:
                        x2, y2, z2 = voxel_index_xyz(idxs[-1])
                        sample += " .. %d,%d,%d" % (x2, y2, z2)
                    note = ""
                    if val == 251 and len(idxs) == 16:
                        note = " (4x4 pad)"
                    rows.append({
                        "chunk_id": vx["chunk_id"],
                        "entry_id": e.get("id"),
                        "value": val,
                        "name": KNOWN_VOXEL_BLOCKS.get(val, "?") + note,
                        "count": len(idxs),
                        "sample": sample,
                        "indices": idxs,
                    })

        dlg = tk.Toplevel(self)
        dlg.title("Terrain / voxels — %s" % (
            info.get("location_name") or os.path.basename(path)))
        dlg.geometry("1100x600")
        ttk.Label(
            dlg,
            text=(
                "1 voxel byte = 1 block. Non-air: %d in %d chunk(s). "
                "Landing-pad surface = id 251 (expect 16 = 4×4×1). "
                "Id 244 = pad detail/glow (not counted as the 16). "
                "Dirt=1, coal=10. Slice: X/Z top-down at height Y (Morton 32³). y = up."
                % (total_nz, len(chunk_summaries))
            ),
            wraplength=1060,
        ).pack(anchor="w", padx=8, pady=4)

        body = ttk.Frame(dlg)
        body.pack(fill="both", expand=True, padx=6, pady=4)
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(body, width=360)
        right.pack(side="right", fill="y", padx=(8, 0))
        right.pack_propagate(False)

        cols = ("chunk", "value", "name", "count", "local_xyz")
        tree = ttk.Treeview(left, columns=cols, show="headings", height=20,
                            selectmode="browse")
        for col, text, w in (
            ("chunk", "Chunk", 70),
            ("value", "Block id", 70),
            ("name", "Name", 140),
            ("count", "Blocks", 60),
            ("local_xyz", "Local xyz", 220),
        ):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        ysb = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        row_data = {}
        for r in rows:
            iid = tree.insert("", "end", values=(
                r["chunk_id"], r["value"], r["name"], r["count"], r["sample"],
            ))
            row_data[iid] = r

        ttk.Label(right, text="2.5D slice (32×32 blocks)").pack(anchor="w")
        ctl = ttk.Frame(right)
        ctl.pack(fill="x", pady=4)
        chunk_ids = sorted({vx["chunk_id"] for vx in chunk_summaries}) or [0]
        # Prefer chunk with most non-air
        best_c = max(chunk_summaries, key=lambda v: len(v["non_zero"]))[
            "chunk_id"] if chunk_summaries else chunk_ids[0]
        chunk_var = tk.StringVar(value=str(best_c))
        ttk.Label(ctl, text="Chunk").grid(row=0, column=0, sticky="w")
        chunk_cb = ttk.Combobox(
            ctl, textvariable=chunk_var, width=8,
            values=[str(c) for c in chunk_ids], state="readonly")
        chunk_cb.grid(row=0, column=1, sticky="w", padx=4)

        # Default Z = layer with most solids in best chunk
        def _best_z(vx):
            from collections import Counter
            ys = Counter(voxel_index_xyz(i)[1] for i, _b in vx["non_zero"])
            return ys.most_common(1)[0][0] if ys else 0

        default_z = 0
        for vx in chunk_summaries:
            if vx["chunk_id"] == best_c:
                default_z = _best_z(vx)
                break
        layer_var = tk.IntVar(value=default_z)
        ttk.Label(ctl, text="Y height").grid(row=1, column=0, sticky="w")
        layer_scale = ttk.Scale(ctl, from_=0, to=31, orient="horizontal")
        layer_scale.set(default_z)
        layer_scale.grid(row=1, column=1, sticky="ew", padx=4)
        layer_lbl = ttk.Label(ctl, text=str(default_z))
        layer_lbl.grid(row=1, column=2, sticky="w")
        ctl.columnconfigure(1, weight=1)

        cell = 10
        canvas = tk.Canvas(right, width=32 * cell + 1, height=32 * cell + 1,
                           bg="#1a1a22", highlightthickness=0)
        canvas.pack(pady=6)
        legend = ttk.Label(right, text="", wraplength=340)
        legend.pack(anchor="w")

        def _color_for(val):
            if val in BLOCK_COLORS:
                return BLOCK_COLORS[val]
            h = (val * 37) & 0xFF
            return "#%02x%02x%02x" % (40 + (h % 180), 40 + ((h * 3) % 180),
                                       40 + ((h * 7) % 180))

        by_chunk = {vx["chunk_id"]: vx for vx in chunk_summaries}

        def redraw(*_a):
            try:
                cid = int(chunk_var.get())
            except ValueError:
                return
            y_layer = int(float(layer_scale.get()))
            layer_var.set(y_layer)
            layer_lbl.config(text=str(y_layer))
            canvas.delete("all")
            for g in range(33):
                canvas.create_line(g * cell, 0, g * cell, 32 * cell, fill="#2a2a33")
                canvas.create_line(0, g * cell, 32 * cell, g * cell, fill="#2a2a33")
            vx = by_chunk.get(cid)
            counts = {}
            if vx and vx.get("voxel"):
                vox = vx["voxel"]
                for x in range(32):
                    for z in range(32):
                        i = voxel_xyz_index(x, y_layer, z)
                        if i >= len(vox):
                            continue
                        b = vox[i]
                        if b == 0:
                            continue
                        counts[b] = counts.get(b, 0) + 1
                        canvas.create_rectangle(
                            x * cell + 1, z * cell + 1,
                            (x + 1) * cell, (z + 1) * cell,
                            fill=_color_for(b), outline="")
            parts = ["Y=%d chunk=%s" % (y_layer, cid)]
            for b, n in sorted(counts.items()):
                nm = KNOWN_VOXEL_BLOCKS.get(b, "?")
                parts.append("%s(%d)×%d" % (nm, b, n))
            legend.config(
                text="  |  ".join(parts) if counts else
                "Y=%d chunk=%s — empty" % (z, cid))

        layer_scale.configure(command=lambda v: redraw())
        chunk_cb.bind("<<ComboboxSelected>>", lambda e: redraw())

        def on_tree_select(_evt=None):
            sel = tree.selection()
            if not sel:
                return
            r = row_data.get(sel[0])
            if not r:
                return
            chunk_var.set(str(r["chunk_id"]))
            if r["indices"]:
                _x, y0, _z = voxel_index_xyz(r["indices"][0])
                layer_scale.set(y0)
            redraw()

        tree.bind("<<TreeviewSelect>>", on_tree_select)
        redraw()

        logf = ttk.Frame(dlg)
        logf.pack(fill="x", padx=8, pady=4)
        ttk.Button(
            logf, text="Log selected indices",
            command=lambda: self._voxel_log_selected(tree, row_data),
        ).pack(side="left")
        ttk.Button(
            logf, text="Log all non-air",
            command=lambda: self._voxel_log_all(rows),
        ).pack(side="left", padx=6)
        ttk.Button(logf, text="Close", command=dlg.destroy).pack(side="right")

        if not rows:
            messagebox.showinfo(
                "Terrain / voxels",
                "No non-air voxels in BKCK Chunk.voxelData.\n"
                "Empty creative ground may only use FLCK columnSet.",
                parent=dlg)

    def _voxel_log_selected(self, tree, row_data):
        sel = tree.selection()
        if not sel:
            return
        r = row_data.get(sel[0])
        if not r:
            return
        self.log(
            "Voxel chunk=%s id=%s blocks=%d indices=%s"
            % (r["chunk_id"], r["value"], r["count"],
               r["indices"][:40] if len(r["indices"]) > 40 else r["indices"]))

    def _voxel_log_all(self, rows):
        self.log("Voxel dump: %d group(s)" % len(rows))
        for r in rows:
            self.log(
                "  chunk=%s block=%s (%s) x%d local=%s"
                % (r["chunk_id"], r["value"], r["name"], r["count"], r["sample"]))

    def open_world_signs(self):
        """List and edit User Editable String Component texts (signs)."""
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (filter → Worlds, or the Worlds tab).")
            return
        if not self._ensure_dict():
            return
        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        rows = []
        for e, doc, kind, nodes, container in scanned:
            if b"User Editable String Component" not in doc:
                continue
            for sign in extract_world_signs(nodes):
                rows.append((e, doc, kind, sign, container))

        dlg = tk.Toplevel(self)
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        dlg.title("Signs — %s" % resolve_world_display_name(
            info, universe_meta=self._universe_meta, dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None)))
        dlg.geometry("780x480")
        ttk.Label(
            dlg,
            text="%d sign(s) with User Editable String Component. "
                 "Double-click to edit text (length-preserving)."
                 % len(rows),
        ).pack(anchor="w", padx=8, pady=6)

        cols = ("idx", "x", "y", "z", "text", "chunk")
        tree = ttk.Treeview(dlg, columns=cols, show="headings", height=16,
                            selectmode="browse")
        for col, text, w in (("idx", "#", 40),
                             ("x", "X", 70), ("y", "Y", 70), ("z", "Z", 70),
                             ("text", "Sign text", 360),
                             ("chunk", "Chunk id", 90)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)

        row_data = {}
        for i, (e, doc, kind, sign, container) in enumerate(rows):
            pos = sign.get("pos") or (None, None, None)
            tmpl = sign.get("template")
            tname = template_label(tmpl) if tmpl is not None else "Sign"
            raw = (sign.get("text") or "").strip()
            if raw:
                text = raw[:80]
            elif sign.get("was_edited") is False:
                text = "(default game text)"
            else:
                text = "(no text in save)"
            iid = tree.insert("", "end", values=(
                i + 1,
                tname,
                ("%.1f" % pos[0]) if pos[0] is not None else "?",
                ("%.1f" % pos[1]) if pos[1] is not None else "?",
                ("%.1f" % pos[2]) if pos[2] is not None else "?",
                text,
                "%08X" % (int(e.get("id", 0)) & 0xFFFFFFFF),
            ))
            row_data[iid] = (e, doc, kind, sign, container)

        def edit_sign(_evt=None):
            sel = tree.selection()
            if not sel or sel[0] not in row_data:
                return
            e, doc, kind, sign, container = row_data[sel[0]]
            node = sign.get("text_node")
            if node is None:
                messagebox.showerror("No text node",
                                     "Could not locate the string field.",
                                     parent=dlg)
                return
            self.savefile_path.set(path)
            self.container = container

            sd = tk.Toplevel(dlg)
            sd.title("Edit sign text")
            cur = sign.get("text") or ""
            # Max length: for string type use current encoded size;
            # for binary name-style, use field length if known.
            max_len = 128
            if node.get("type") == 0x02 and isinstance(node.get("value"), str):
                # BSON string can grow via commit_bson_edit
                max_len = max(len(cur.encode("utf-8")) + 64, 128)
            elif node.get("type") == 0x05:
                max_len = len(node.get("value") or b"") or 64

            ttk.Label(sd, text="Sign text (keep under ~%d bytes):"
                      % max_len).pack(anchor="w", padx=10, pady=(10, 2))
            var = tk.StringVar(value=cur)
            ent = ttk.Entry(sd, textvariable=var, width=64)
            ent.pack(padx=10, pady=4)
            ent.focus_set()

            def apply():
                new = var.get()
                # Reload fresh
                try:
                    fresh_doc, fresh_kind = unwrap(
                        self.container.chunk(e), self.dctx)
                    fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                except Exception as ex:
                    messagebox.showerror("Reload failed", str(ex), parent=sd)
                    return
                # Find matching sign by current text or position
                target = None
                for s in extract_world_signs(fresh_nodes):
                    if s.get("text") == cur or (
                            s.get("pos") == sign.get("pos") and
                            s.get("text_node") is not None):
                        target = s["text_node"]
                        if s.get("text") == cur:
                            break
                if target is None:
                    messagebox.showerror(
                        "Not found",
                        "Could not re-locate the sign after reload.",
                        parent=sd)
                    return
                # For binary fixed fields, pad/truncate
                if target.get("type") == 0x05:
                    old = target.get("value") or b""
                    enc = new.encode("utf-8")
                    if len(enc) > len(old):
                        messagebox.showerror(
                            "Too long",
                            "This sign field holds %d bytes; your text needs "
                            "%d. Shorten it." % (len(old), len(enc)),
                            parent=sd)
                        return
                    new_val = enc + b"\x00" * (len(old) - len(enc))
                    # commit as bytes
                    if self.commit_bson_edit(e, fresh_doc, fresh_kind,
                                             target, new_val):
                        sd.destroy()
                        dlg.destroy()
                        self.open_world_signs()
                else:
                    if self.commit_bson_edit(e, fresh_doc, fresh_kind,
                                             target, new):
                        sd.destroy()
                        dlg.destroy()
                        self.open_world_signs()

            ttk.Button(sd, text="Save", command=apply).pack(pady=8)

        tree.bind("<Double-1>", edit_sign)
        bf = ttk.Frame(dlg)
        bf.pack(fill="x", padx=8, pady=6)
        ttk.Button(bf, text="Edit selected…",
                   command=edit_sign).pack(side="left")
        ttk.Button(bf, text="Close", command=dlg.destroy).pack(side="right")


    def open_world_npcs(self):
        """List NPCs / spawns; allow replacing an NPC TemplateCRC (test)."""
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (filter → Worlds, or the Worlds tab).")
            return
        if not self._ensure_dict():
            return
        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        # (e, npc_dict, kind_tag, container, doc, kind)
        npc_rows = []
        seen_pos = set()
        for e, doc, kind, nodes, container in scanned:
            if b"NPC Control Component" in doc:
                for npc in extract_world_npcs(nodes):
                    pos = npc.get("pos")
                    key = (round(pos[0], 1), round(pos[2], 1)) if pos else None
                    if key:
                        seen_pos.add(key)
                    npc_rows.append((e, npc, "npc", container, doc, kind))
            # Every other entity with a TemplateCRC - props, pads, traps,
            # spawners, anything - not just ones already in a name table.
            # Previously this was gated behind ENEMY_TEMPLATE_CRCS/
            # WORLD_TEMPLATES membership, but those tables are mostly
            # empty right now, so almost nothing but true NPCs ever made
            # it into this list. Replace-template only works on rows
            # that show up here, so list everything and classify by
            # whatever we actually know, with "other" as an honest
            # fallback instead of silently dropping it.
            for o in extract_world_all_templates(nodes):
                tmpl = o.get("template")
                if tmpl is None:
                    continue
                tcrc = int(tmpl) & 0xFFFFFFFF
                # Cache body for Add template (same session)
                try:
                    ent = o.get("entity")
                    if ent is not None and ent.get("vstart") is not None:
                        if not isinstance(getattr(self, "_template_body_cache", None), dict):
                            self._template_body_cache = {}
                        b = bytes(doc[ent["vstart"]:ent["vend"]])
                        self._template_body_cache[tcrc] = (
                            b, os.path.basename(path))
                        ind = o.get("induced")
                        if ind is not None:
                            self._template_body_cache[int(ind) & 0xFFFFFFFF] = (
                                b, os.path.basename(path))
                except Exception:
                    pass
                pos = o.get("pos")
                key = (round(pos[0], 1), round(pos[2], 1)) if pos else None
                if key and key in seen_pos:
                    continue  # already listed as an NPC row
                if key:
                    seen_pos.add(key)
                if tcrc in NPC_TEMPLATES:
                    tag = "npc"
                elif tcrc in ENEMY_TEMPLATE_CRCS:
                    tag = "enemy"
                elif tcrc in WORLD_TEMPLATES or tcrc in landing_pad_template_crcs():
                    tag = "world"
                else:
                    tag = "other"
                npc_rows.append((e, o, tag, container, doc, kind))

        dlg = tk.Toplevel(self)
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        island_name = resolve_world_display_name(
            info, universe_meta=self._universe_meta, dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None))
        dlg.title("NPCs / spawns — %s" % island_name)
        dlg.geometry("900x520")
        ttk.Label(
            dlg,
            text="%d spawn(s) on this island - NPCs, enemies, props, "
                 "anything with a TemplateCRC. Replace works on any "
                 "selected row(s); copy/tag are NPC-focused. Ctrl+F to find."
                 % len(npc_rows),
        ).pack(anchor="w", padx=8, pady=6)
        search_fr = ttk.Frame(dlg)
        search_fr.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(search_fr, text="Find prop / NPC:").pack(side="left")
        npc_search_var = tk.StringVar()
        npc_search_entry = ttk.Entry(
            search_fr, textvariable=npc_search_var, width=28)
        npc_search_entry.pack(side="left", padx=4)
        npc_search_status = tk.StringVar(value="")
        ttk.Label(search_fr, textvariable=npc_search_status,
                  foreground="#444").pack(side="left", padx=6)
        cols = ("idx", "name", "kind", "islands", "x", "y", "z", "text", "template", "chunk")
        tree = ttk.Treeview(dlg, columns=cols, show="headings", height=16,
                            selectmode="extended")
        for col, text, w in (("idx", "#", 36),
                             ("name", "Name", 160),
                             ("kind", "Kind", 50),
                             ("islands", "Seen on", 110),
                             ("x", "X", 52), ("y", "Y", 48), ("z", "Z", 52),
                             ("text", "Custom text", 160),
                             ("template", "TemplateCRC", 100),
                             ("chunk", "Chunk id", 72)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)
        treeview_enable_sort(
            tree, numeric_cols={"idx", "x", "y", "z"})

        def _fmt_f(v):
            try:
                return "%.1f" % float(v)
            except (TypeError, ValueError):
                return "?"

        def _fmt_u32(v):
            try:
                return int(v) & 0xFFFFFFFF
            except (TypeError, ValueError):
                return None

        row_data = {}  # iid -> full row payload
        row_tmpl = {}
        for i, (e, npc, kind_tag, container, doc, kind) in enumerate(npc_rows):
            pos = npc.get("pos") if isinstance(npc, dict) else None
            if not (isinstance(pos, (tuple, list)) and len(pos) >= 3):
                pos = (None, None, None)
            tmpl = npc.get("template") if isinstance(npc, dict) else None
            tmpl_u = _fmt_u32(tmpl)
            tmpl_s = ("0x%08X" % tmpl_u) if tmpl_u is not None else "?"
            nname = str(template_label(tmpl_u if tmpl_u is not None else tmpl))
            islands = template_islands(tmpl_u)
            islands = [str(x) for x in islands if x is not None]
            seen_disp = ", ".join(islands) if islands else ""
            iname = str(island_name) if island_name else ""
            if iname and iname not in islands and iname not in seen_disp:
                seen_disp = iname if not seen_disp else (seen_disp + ", " + iname)
            eid_u = _fmt_u32(e.get("id") if isinstance(e, dict) else None)
            eid_s = ("%08X" % eid_u) if eid_u is not None else "?"
            raw_txt = ""
            if isinstance(npc, dict):
                raw_txt = (npc.get("text") or "").strip()
                if not raw_txt and npc.get("was_edited") is False:
                    raw_txt = ""  # default dialogue not in save
            text_disp = (raw_txt[:60] + ("…" if len(raw_txt) > 60 else "")) if raw_txt else ""
            iid = tree.insert("", "end", values=(
                i + 1,
                nname,
                str(kind_tag),
                seen_disp,
                _fmt_f(pos[0]) if pos[0] is not None else "?",
                _fmt_f(pos[1]) if pos[1] is not None else "?",
                _fmt_f(pos[2]) if pos[2] is not None else "?",
                text_disp,
                tmpl_s,
                eid_s,
            ))
            row_tmpl[iid] = "%s\t%s\t%s\t%s" % (
                tmpl_s, nname, str(kind_tag), iname)
            row_data[iid] = {
                "e": e, "npc": npc, "kind_tag": kind_tag,
                "container": container, "doc": doc, "kind": kind,
            }

        all_npc_iids = list(tree.get_children(""))

        def apply_npc_search(_evt=None):
            q = (npc_search_var.get() or "").strip().lower()
            if not q:
                for iid in all_npc_iids:
                    try:
                        tree.reattach(iid, "", "end")
                    except Exception:
                        pass
                npc_search_status.set("")
                return
            q_crc = None
            try:
                q_crc = int(q, 0) & 0xFFFFFFFF
            except ValueError:
                pass
            n = 0
            for iid in all_npc_iids:
                vals = tree.item(iid, "values") or ()
                blob = " ".join(str(v).lower() for v in vals)
                hit = q in blob
                if not hit and q_crc is not None:
                    for v in vals:
                        try:
                            if int(str(v), 0) & 0xFFFFFFFF == q_crc:
                                hit = True
                                break
                        except Exception:
                            if ("0x%08x" % q_crc) in str(v).lower():
                                hit = True
                                break
                if hit:
                    try:
                        tree.reattach(iid, "", "end")
                    except Exception:
                        pass
                    n += 1
                else:
                    try:
                        tree.detach(iid)
                    except Exception:
                        pass
            npc_search_status.set("%d match(es)" % n)

        npc_search_entry.bind("<KeyRelease>", apply_npc_search)
        npc_search_entry.bind("<Return>", apply_npc_search)
        dlg.bind("<Control-f>", lambda _e: (
            npc_search_entry.focus_set(),
            npc_search_entry.selection_range(0, "end")))
        dlg.bind("<Control-F>", lambda _e: (
            npc_search_entry.focus_set(),
            npc_search_entry.selection_range(0, "end")))

        def copy_selected():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("Nothing selected",
                                    "Select one or more NPC rows.",
                                    parent=dlg)
                return
            try:
                lines = [row_tmpl[i] for i in sel if i in row_tmpl]
                dlg.clipboard_clear()
                dlg.clipboard_append("\n".join(lines))
                dlg.update_idletasks()
                messagebox.showinfo(
                    "Copied",
                    "Copied %s template(s)." % len(lines), parent=dlg)
            except Exception as ex:
                import traceback
                self.log("copy_selected failed: %s\n%s" % (
                    ex, traceback.format_exc()))
                messagebox.showerror("Clipboard", str(ex), parent=dlg)

        def copy_all():
            # NPC Control only — props/paintings tagged "world" are excluded
            try:
                seen = []
                seen_set = set()
                total_npc = 0
                for iid in tree.get_children(""):
                    data = row_data.get(iid)
                    if not data or data.get("kind_tag") != "npc":
                        continue
                    total_npc += 1
                    line = row_tmpl.get(iid) or ""
                    parts = line.split("\t")
                    h = parts[0] if parts else ""
                    if not h or h in seen_set:
                        continue
                    seen_set.add(h)
                    name = parts[1] if len(parts) > 1 else ""
                    seen.append("%s\t%s" % (h, name))
                iname = str(island_name) if island_name else "?"
                lines = [
                    "# NPC templates only — %s" % iname,
                    "# island=%s" % iname,
                    "# unique=%s  total_npc_instances=%s" % (
                        len(seen), total_npc),
                    "# (world props / enemies excluded)",
                ]
                lines.extend(seen)
                dlg.clipboard_clear()
                dlg.clipboard_append("\n".join(lines))
                dlg.update_idletasks()
                messagebox.showinfo(
                    "Copied all",
                    "Copied %s unique NPC template(s)." % len(seen),
                    parent=dlg)
            except Exception as ex:
                import traceback
                self.log("copy_all failed: %s\n%s" % (
                    ex, traceback.format_exc()))
                messagebox.showerror("Copy failed", str(ex), parent=dlg)

        def replace_template():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("Select", "Select one or more NPC / "
                                    "spawn rows.", parent=dlg)
                return
            rows = []
            for iid in sel:
                data = row_data.get(iid)
                if data:
                    rows.append(data)
            if not rows:
                return
            # Header text: show the single row's current CRC, or a summary
            # of how many distinct current templates are selected.
            if len(rows) == 1:
                old_tmpl = rows[0]["npc"].get("template")
                old_s = ("0x%08X" % (int(old_tmpl) & 0xFFFFFFFF)
                         if old_tmpl is not None else "?")
                header = "Current: %s  (%s)" % (template_label(old_tmpl), old_s)
            else:
                distinct = {int(r["npc"].get("template")) & 0xFFFFFFFF
                           for r in rows if r["npc"].get("template") is not None}
                header = ("%d row(s) selected, %d distinct current "
                         "template(s)" % (len(rows), len(distinct)))

            # Picker of known NPC templates (+ allow raw hex)
            pd = tk.Toplevel(dlg)
            pd.title("Replace TemplateCRC" if len(rows) == 1
                     else "Replace TemplateCRC (%d rows)" % len(rows))
            pd.geometry("520x420")
            ttk.Label(
                pd,
                text="%s\nPick a known NPC template, or type hex/decimal. "
                     "Every selected row gets the same new template."
                     % header,
            ).pack(anchor="w", padx=8, pady=6)
            qvar = tk.StringVar()
            ttk.Entry(pd, textvariable=qvar).pack(fill="x", padx=8, pady=4)
            lb = tk.Listbox(pd, font=("Courier New", 9))
            lb.pack(fill="both", expand=True, padx=8, pady=4)
            choices = []  # list of (crc, label)

            def refresh(*_a):
                lb.delete(0, "end")
                del choices[:]
                q = (qvar.get() or "").strip().lower()
                # All known templates, not just NPC ones - a selected row
                # could be a prop, pad, or anything else with a CRC.
                items = sorted(all_known_templates().items(),
                               key=lambda kv: (kv[1] or "").lower())
                for crc, name in items:
                    crc = int(crc) & 0xFFFFFFFF
                    label = "%-40s  0x%08X" % ((name or "?")[:40], crc)
                    if q and q not in label.lower() and q not in (
                            "%d" % crc):
                        continue
                    choices.append((crc, name or "?"))
                    lb.insert("end", label)
                if not choices and q:
                    # allow typed hex as custom
                    try:
                        if q.startswith("0x"):
                            c = int(q, 16) & 0xFFFFFFFF
                        else:
                            c = int(q) & 0xFFFFFFFF
                        choices.append((c, "custom 0x%08X" % c))
                        lb.insert("end", "custom 0x%08X (%d)" % (c, c))
                    except ValueError:
                        pass

            def _replace_one(data, new_crc, new_name):
                """Re-locate this row's entity fresh and patch its
                TemplateCRC. Returns (ok, message)."""
                e = data["e"]
                container = data["container"]
                kind_tag = data["kind_tag"]
                target_pos = data["npc"].get("pos")
                try:
                    fresh_doc, fresh_kind = unwrap(
                        container.chunk(e), self.dctx)
                    fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                except Exception as ex:
                    return False, "reload failed: %s" % ex
                target = None
                for ent in iter_entities(fresh_nodes):
                    pos = _entity_position(ent)
                    if target_pos and pos:
                        if (abs(pos[0] - target_pos[0]) > 0.05 or
                                abs(pos[2] - target_pos[2]) > 0.05):
                            continue
                    elif target_pos:
                        continue
                    if kind_tag == "npc":
                        has_npc = any(
                            n["key"] == "NPC Control Component"
                            for n in _walk([ent]))
                        if not has_npc:
                            continue
                    for n in _walk([ent]):
                        if n["key"] == "TemplateCRC" and n.get("value") is not None:
                            target = n
                            break
                    if target is not None:
                        break
                if target is None:
                    return False, "could not re-locate TemplateCRC"
                ok = self.commit_bson_edit(
                    e, fresh_doc, fresh_kind, target, new_crc)
                if not ok:
                    return False, "write/verify failed"
                return True, "0x%08X -> 0x%08X (%s) at %s" % (
                    int(target["value"]) & 0xFFFFFFFF, new_crc, new_name,
                    ("(%.1f, %.1f, %.1f)" % target_pos) if target_pos else "?")

            def do_replace(_evt=None):
                sel2 = lb.curselection()
                if not sel2 and not (qvar.get() or "").strip():
                    return
                if sel2:
                    new_crc, new_name = choices[sel2[0]]
                else:
                    raw = (qvar.get() or "").strip()
                    try:
                        new_crc = int(raw, 0) & 0xFFFFFFFF
                    except ValueError:
                        messagebox.showerror(
                            "Bad CRC", "Enter hex (0x…) or decimal.",
                            parent=pd)
                        return
                    new_name = template_label(new_crc)
                if not messagebox.askyesno(
                        "Confirm replace",
                        "Replace TemplateCRC on %d row(s)?\n\n"
                        "  →  %s  (0x%08X)\n\n"
                        "A .bak of the world file is made before the "
                        "first write.\n\n"
                        "IMPORTANT: fully quit Portal Knights (not only\n"
                        "main menu) before loading this world, or the game\n"
                        "shows a save error until restart. Main menu still\n"
                        "keeps world data in memory."
                        % (len(rows), new_name, new_crc),
                        parent=pd):
                    return
                self.savefile_path.set(path)
                self._update_file_info_label()
                ok_n = 0
                fail = []
                for data in rows:
                    self.container = data["container"]
                    ok, msg = _replace_one(data, new_crc, new_name)
                    if ok:
                        ok_n += 1
                        self.log("NPC TemplateCRC replace: %s" % msg)
                    else:
                        fail.append((data, msg))
                        self.log("NPC TemplateCRC replace FAILED: %s" % msg)
                summary = "Replaced %d of %d row(s) -> 0x%08X (%s)." % (
                    ok_n, len(rows), new_crc, new_name)
                if fail:
                    summary += "\n\nFailed:\n" + "\n".join(
                        "  %s" % m for _d, m in fail[:8])
                    if len(fail) > 8:
                        summary += "\n  … and %d more" % (len(fail) - 8)
                messagebox.showinfo("Replace done", summary, parent=pd)
                pd.destroy()
                dlg.destroy()
                self.open_world_npcs()

            qvar.trace_add("write", refresh)
            lb.bind("<Double-1>", do_replace)
            bf2 = ttk.Frame(pd)
            bf2.pack(fill="x", padx=8, pady=6)
            ttk.Button(bf2, text="Replace", command=do_replace).pack(
                side="left")
            ttk.Button(bf2, text="Cancel", command=pd.destroy).pack(
                side="right")
            refresh()

        def parse_crc_list(text):
            """Parse hex/decimal CRCs from a pasted unique-template list."""
            skip = landing_pad_template_crcs()
            out = []
            seen = set()
            for line in (text or "").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # first token only
                tok = line.split()[0].split("\t")[0].strip().rstrip(",")
                try:
                    if tok.lower().startswith("0x"):
                        c = int(tok, 16) & 0xFFFFFFFF
                    else:
                        c = int(tok, 0) & 0xFFFFFFFF
                except ValueError:
                    continue
                if c in skip:
                    continue
                if c in seen:
                    continue
                seen.add(c)
                out.append(c)
            return out

        def bulk_assign():
            """Assign a pasted list of TemplateCRCs onto NPC slots in this world.

            Workflow: copy unique NPC templates from Sanctuary → open an
            empty/simple world → Bulk assign → walk the line in-game.
            Fully quit the game before loading the edited world.
            """
            npc_only = [
                (iid, row_data[iid]) for iid in tree.get_children("")
                if row_data.get(iid, {}).get("kind_tag") == "npc"
            ]
            if not npc_only:
                messagebox.showerror(
                    "No NPCs",
                    "This world has no NPC Control entities to replace.\n"
                    "Use a world that already has NPC slots (or copy one).",
                    parent=dlg)
                return

            bd = tk.Toplevel(dlg)
            bd.title("Bulk assign NPC templates")
            bd.geometry("560x420")
            ttk.Label(
                bd,
                text="Paste unique TemplateCRC list (one per line, hex ok).\n"
                     "Landing Pad CRCs are skipped. Assigns onto the %d NPC "
                     "slot(s) in this world (sorted by X then Z)."
                     % len(npc_only),
            ).pack(anchor="w", padx=8, pady=6)
            txt = tk.Text(bd, height=14, font=("Courier New", 9))
            txt.pack(fill="both", expand=True, padx=8, pady=4)
            # Prefill from clipboard if it looks like CRC list
            try:
                clip = bd.clipboard_get()
                if "0x" in clip or "unique=" in clip:
                    txt.insert("1.0", clip)
            except Exception:
                pass
            layout_var = tk.BooleanVar(value=False)
            ttk.Checkbutton(
                bd,
                text="Also lay out in a compact grid (optional — off = keep positions)",
                variable=layout_var,
            ).pack(anchor="w", padx=8)

            def run():
                try:
                    crcs = parse_crc_list(txt.get("1.0", "end"))
                    if not crcs:
                        messagebox.showerror(
                            "No CRCs",
                            "No TemplateCRC values found in the paste.",
                            parent=bd)
                        return
                    # Sort NPC slots by position for a stable walk order
                    def pos_key(item):
                        pos = item[1]["npc"].get("pos") or (0, 0, 0)
                        try:
                            return (float(pos[0]), float(pos[2]), float(pos[1]))
                        except Exception:
                            return (0.0, 0.0, 0.0)
                    slots = sorted(npc_only, key=pos_key)
                    n = min(len(slots), len(crcs))
                    if len(crcs) > len(slots):
                        extra = len(crcs) - len(slots)
                        if not messagebox.askyesno(
                                "Not enough NPC slots",
                                "List has %s templates, world has %s NPC slots.\n"
                                "Only the first %s will be assigned (%s left over).\n\n"
                                "Continue?" % (len(crcs), len(slots), n, extra),
                                parent=bd):
                            return
                    elif len(slots) > len(crcs):
                        if not messagebox.askyesno(
                                "Extra NPC slots",
                                "World has %s NPCs, list has %s templates.\n"
                                "First %s slots will be replaced; the rest stay."
                                % (len(slots), len(crcs), n),
                                parent=bd):
                            return
                    if not messagebox.askyesno(
                            "Confirm bulk assign",
                            "Assign %s TemplateCRC(s) onto NPC slots in\n  %s\n\n"
                            "A .bak is made on the first write.\n"
                            "Fully quit the game before loading this world."
                            % (n, os.path.basename(path)),
                            parent=bd):
                        return

                    # Grid origin: prefer landing pad, else median NPC pos.
                    # Never start from a lone outlier at the map edge.
                    def _median(vals):
                        s = sorted(vals)
                        return s[len(s) // 2]
                    pad_pos = None
                    try:
                        cont0 = load_container(path)
                        for ee in cont0.entries:
                            if ee.get("tag") != b"BKCK":
                                continue
                            try:
                                d0, _k0 = unwrap(cont0.chunk(ee), self.dctx)
                                n0, _ = bson_parse(bytearray(d0))
                            except Exception:
                                continue
                            pads = extract_world_landing_pads(n0)
                            if pads:
                                pad_pos = pads[0].get("pos")
                                break
                    except Exception:
                        pad_pos = None
                    xs, ys, zs = [], [], []
                    for _iid, _data in slots:
                        pp = (_data.get("npc") or {}).get("pos")
                        if not pp:
                            continue
                        try:
                            xs.append(float(pp[0])); ys.append(float(pp[1])); zs.append(float(pp[2]))
                        except Exception:
                            pass
                    if pad_pos:
                        try:
                            ox, oy, oz = float(pad_pos[0]), float(pad_pos[1]), float(pad_pos[2])
                        except Exception:
                            ox = _median(xs) if xs else 64.0
                            oy = _median(ys) if ys else 60.0
                            oz = _median(zs) if zs else 64.0
                    elif xs:
                        ox, oy, oz = _median(xs), _median(ys), _median(zs)
                    else:
                        ox, oy, oz = 64.0, 60.0, 64.0
                    # Compact grid near origin (not map edge)
                    cols = min(8, max(4, int(n ** 0.5) + 1))
                    spacing = 2.0
                    self.log(
                        "bulk grid origin=(%.1f, %.1f, %.1f) cols=%s spacing=%s"
                        % (ox, oy, oz, cols, spacing))

                    ok_n = 0
                    fail = []
                    # Always re-load container from disk so multi-NPC BKCK
                    # chunks see previous writes in this batch.
                    for i in range(n):
                        iid, data = slots[i]
                        e = data["e"]
                        new_crc = int(crcs[i]) & 0xFFFFFFFF
                        target_pos = data["npc"].get("pos")
                        try:
                            container = load_container(path)
                            self.savefile_path.set(path)
                            self.container = container
                            # re-find entry by id (offsets change after rewrite)
                            eid = e.get("id") if isinstance(e, dict) else None
                            entry = None
                            for ent in container.entries:
                                if ent.get("id") == eid:
                                    entry = ent
                                    break
                            if entry is None:
                                fail.append((i, "entry id %s not found after reload" % eid))
                                continue
                            fresh_doc, fresh_kind = unwrap(
                                container.chunk(entry), self.dctx)
                            fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                        except Exception as ex:
                            fail.append((i, "reload/parse: %s" % ex))
                            continue
                        target_crc_node = None
                        target_pos_nodes = None
                        for ent in iter_entities(fresh_nodes):
                            has_npc = any(
                                n["key"] == "NPC Control Component"
                                for n in _walk([ent]))
                            if not has_npc:
                                continue
                            pos = _entity_position(ent)
                            if target_pos and pos:
                                try:
                                    if (abs(float(pos[0]) - float(target_pos[0])) > 0.05 or
                                            abs(float(pos[2]) - float(target_pos[2])) > 0.05):
                                        continue
                                except Exception:
                                    continue
                            elif target_pos:
                                continue
                            for n in _walk([ent]):
                                if (n["key"] == "TemplateCRC"
                                        and n.get("value") is not None):
                                    target_crc_node = n
                            if layout_var.get():
                                for n in _walk([ent]):
                                    if n["key"] == "Position" and n.get("children"):
                                        xyz = {}
                                        for ch in n["children"]:
                                            if ch["key"] in ("x", "y", "z"):
                                                xyz[ch["key"]] = ch
                                        if len(xyz) == 3:
                                            target_pos_nodes = xyz
                                        break
                            break
                        if target_crc_node is None:
                            fail.append((i, "TemplateCRC not found"))
                            continue
                        edits = [(target_crc_node, new_crc)]
                        if layout_var.get() and target_pos_nodes:
                            col = i % cols
                            row = i // cols
                            nx = ox + col * spacing
                            nz = oz + row * spacing
                            # Keep everyone on the same surface height as origin
                            # so repeats cannot drift under the map.
                            ny = oy
                            try:
                                edits.append((target_pos_nodes["x"], float(nx)))
                                edits.append((target_pos_nodes["y"], float(ny)))
                                edits.append((target_pos_nodes["z"], float(nz)))
                            except Exception as ex:
                                fail.append((i, "pos nodes: %s" % ex))
                                continue
                            self.log(
                                "  layout slot %s -> (%.1f, %.1f, %.1f)"
                                % (i + 1, nx, ny, nz))
                        try:
                            ok = self.commit_bson_edits(
                                entry, fresh_doc, fresh_kind, edits,
                                verify_label="bulk NPC assign")
                        except Exception as ex:
                            fail.append((i, "commit: %s" % ex))
                            continue
                        if ok:
                            ok_n += 1
                            try:
                                label = str(template_label(new_crc))
                            except Exception:
                                label = "?"
                            self.log(
                                "Bulk NPC [%s] → 0x%08X (%s)"
                                % (i + 1, new_crc, label))
                        else:
                            fail.append((i, "write/verify failed"))

                    msg = "Assigned %s / %s templates." % (ok_n, n)
                    if fail:
                        msg += "\n\nFailures (%s):\n" % len(fail)
                        bits = []
                        for item in fail[:8]:
                            try:
                                idx, err = item
                                bits.append("  #%s: %s" % (idx + 1, err))
                            except Exception:
                                bits.append("  %s" % (item,))
                        msg += "\n".join(bits)
                    messagebox.showinfo("Bulk assign done", msg, parent=bd)
                    bd.destroy()
                    dlg.destroy()
                    self.open_world_npcs()
                except Exception as ex:
                    import traceback
                    self.log("bulk_assign failed: %s\n%s" % (
                        ex, traceback.format_exc()))
                    messagebox.showerror("Bulk assign failed", str(ex), parent=bd)

            bf3 = ttk.Frame(bd)
            bf3.pack(fill="x", padx=8, pady=6)
            ttk.Button(bf3, text="Assign to NPC slots", command=run).pack(
                side="left")
            ttk.Button(bf3, text="Cancel", command=bd.destroy).pack(
                side="right")


        def change_crates_to_npcs():
            """Replace every crate with a different npc/quest/trader template."""
            CRATE_CRC = 0x5B83845E

            # Collect the crates currently shown in the spawn list.
            crates = []
            for iid in tree.get_children(""):
                data = row_data.get(iid)
                if not data:
                    continue
                npc = data.get("npc") or {}
                tmpl = npc.get("template")
                if tmpl is None:
                    continue
                try:
                    crc = int(tmpl) & 0xFFFFFFFF
                except (TypeError, ValueError):
                    continue
                if crc == CRATE_CRC:
                    crates.append((iid, data))

            if not crates:
                messagebox.showinfo(
                    "No crates",
                    "No crates with TemplateCRC 0x%08X were found." % CRATE_CRC,
                    parent=dlg)
                return

            # Read pk_templates.json directly.  Only npc/quest/trader entries
            # are candidates.  Keep JSON order and remove duplicate CRCs.
            json_candidates = [
                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "pk_templates.json"),
                os.path.join(os.getcwd(), "pk_templates.json"),
                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "pk_templates(3).json"),
            ]
            json_path = next(
                (p for p in json_candidates if os.path.isfile(p)), None)
            if not json_path:
                messagebox.showerror(
                    "pk_templates.json not found",
                    "Put pk_templates.json beside the program.",
                    parent=dlg)
                return

            try:
                with open(json_path, "r", encoding="utf-8-sig") as fh:
                    raw = json.load(fh)
            except Exception as ex:
                messagebox.showerror(
                    "pk_templates.json",
                    "Could not read file:\n\n%s" % ex, parent=dlg)
                return

            records = raw.get("templates", []) if isinstance(raw, dict) else raw
            templates = []
            seen = set()
            counts = {"npc": 0, "quest": 0, "trader": 0}

            for rec in records or []:
                if not isinstance(rec, dict):
                    continue
                kind_name = str(rec.get("kind") or "").strip().lower()
                if kind_name not in ("npc", "quest", "trader"):
                    continue

                raw_crc = None
                for field in ("hash", "template_crc", "templateCRC",
                              "crc", "hash64"):
                    if rec.get(field) is not None:
                        raw_crc = rec.get(field)
                        break
                if raw_crc is None:
                    continue

                try:
                    crc = (int(raw_crc, 0) if isinstance(raw_crc, str)
                           else int(raw_crc)) & 0xFFFFFFFF
                except (TypeError, ValueError):
                    continue

                if crc in seen:
                    continue
                seen.add(crc)

                name = str(rec.get("name") or ("0x%08X" % crc))
                templates.append((crc, name, kind_name))
                counts[kind_name] += 1

            if not templates:
                messagebox.showerror(
                    "No NPC templates",
                    "pk_templates.json contains no kind=npc, quest, or trader "
                    "templates.",
                    parent=dlg)
                return

            # Assign templates without repeating one template until all
            # templates have been used.  If there are more crates than
            # templates, only then start the list again.
            assignments = [
                (crate, templates[i % len(templates)])
                for i, crate in enumerate(crates)
            ]

            preview = []
            for i, ((_iid, _data), (crc, name, kind_name)) in enumerate(
                    assignments[:15], 1):
                preview.append(
                    "%d. %s [%s] 0x%08X" %
                    (i, name, kind_name, crc))
            if len(assignments) > 15:
                preview.append(
                    "... plus %d more crate(s)" % (len(assignments) - 15))

            self.log(
                "Crates -> NPC: %d crates; %d templates "
                "(npc=%d quest=%d trader=%d)" %
                (len(crates), len(templates),
                 counts["npc"], counts["quest"], counts["trader"]))

            if not messagebox.askyesno(
                    "Crates → NPCs",
                    ("Found %d crate(s).\n\n"
                     "Loaded %d npc/quest/trader templates.\n\n"
                     "Every crate gets a different template until all "
                     "templates have been used; then the list repeats.\n\n"
                     "First assignments:\n%s\n\n"
                     "A .bak is made before writing.") %
                    (len(crates), len(templates), "\n".join(preview)),
                    parent=dlg):
                return

            self.savefile_path.set(path)
            self._update_file_info_label()

            # Group edits by BKCK entry.
            # IMPORTANT: TemplateCRC is fixed-width, so changing it does NOT
            # change the size or offsets of any BKCK entry.  Keep the original
            # parsed BSON for each BKCK instead of reloading/re-parsing it.
            # The previous versions were reloading the wrong/empty document
            # for two entries, which produced fresh entities=0.
            groups = {}
            for crate, assignment in assignments:
                _iid, data = crate
                e = data.get("e")
                if not e:
                    continue
                entry_id = e.get("id")
                groups.setdefault(entry_id, []).append((data, assignment))

            ok_n = 0
            fail = []

            # The original scan already proved that these entries parse and
            # contain the crate entities.  Save that exact parsed document.
            original_by_id = {}
            for e0, doc0, kind0, nodes0, container0 in scanned:
                original_by_id.setdefault(e0.get("id"),
                                           (e0, doc0, kind0, nodes0))

            for entry_id, group in groups.items():
                try:
                    original = original_by_id.get(entry_id)
                    if original is None:
                        raise RuntimeError("BKCK entry %s was not in initial scan" % entry_id)

                    e0, doc0, kind0, nodes0 = original
                    entities = list(iter_entities(nodes0))
                    fresh_crates = []
                    for idx, ent in enumerate(entities):
                        crc = _entity_template_crc(ent)
                        pos = _entity_position(ent)
                        if crc is not None and (int(crc) & 0xFFFFFFFF) == CRATE_CRC:
                            fresh_crates.append((idx, pos, ent))

                    self.log(
                        "RELOCATE DEBUG BKCK %s: using ORIGINAL parsed BSON; "
                        "entities=%d crates=%d entry_index=%s size=%s tag=%r" %
                        (entry_id, len(entities), len(fresh_crates),
                         e0.get("index"), e0.get("size"), e0.get("tag")))

                    if not fresh_crates:
                        raise RuntimeError(
                            "initial scan has no crate entities in BKCK %s" % entry_id)

                    # Because TemplateCRC is fixed-width, entity/node offsets
                    # remain valid across earlier BKCK writes.  No coordinate
                    # re-location is needed at all. Match each requested crate
                    # against the original crate rows by position, then patch
                    # that exact node.
                    used_targets = set()
                    edits = []
                    edit_info = []

                    for data, (new_crc, new_name, new_kind) in group:
                        target_pos = (data.get("npc") or {}).get("pos")
                        target = None
                        target_idx = None

                        # Exact XYZ, then XZ, then nearest crate within a small
                        # tolerance. All candidates must still be the crate CRC.
                        for mode in ("xyz", "xz"):
                            for idx, pos, ent in fresh_crates:
                                if idx in used_targets or not pos or not target_pos:
                                    continue
                                if mode == "xyz":
                                    good = all(abs(pos[j] - target_pos[j]) <= 0.05
                                               for j in range(3))
                                else:
                                    good = (abs(pos[0] - target_pos[0]) <= 0.05 and
                                            abs(pos[2] - target_pos[2]) <= 0.05)
                                if not good:
                                    continue
                                for n in _walk([ent]):
                                    if n.get("key") == "TemplateCRC":
                                        try:
                                            if (int(n.get("value")) & 0xFFFFFFFF) == CRATE_CRC:
                                                target = n
                                                target_idx = idx
                                                break
                                        except (TypeError, ValueError):
                                            pass
                                if target is not None:
                                    break
                            if target is not None:
                                break

                        # If position matching somehow fails, print useful
                        # information instead of silently guessing.
                        if target is None:
                            self.log(
                                "RELOCATE FAILURE BKCK %s target=%r; available crates:" %
                                (entry_id, target_pos))
                            for idx, pos, _ent in fresh_crates[:100]:
                                self.log("  crate entity[%d] pos=%r" % (idx, pos))
                            raise RuntimeError(
                                "could not locate original crate at %s" %
                                (target_pos,))

                        used_targets.add(target_idx)
                        edits.append((target, new_crc))
                        edit_info.append(
                            (target_pos, new_crc, new_name, new_kind, target_idx))

                    if not edits:
                        raise RuntimeError("no crate edits found")

                    # self.container is updated by commit_bson_edits after each
                    # successful BKCK. Since all edits are fixed-width, the
                    # original doc/node offsets for OTHER BKCKs remain valid.
                    # The NPC scan was performed from this exact container.
                    # Do not use the app's previously loaded self.container here:
                    # it may be a different save/container and therefore may not
                    # contain this BKCK entry at all (which caused the previous
                    # "target entry id not found" verification failure).
                    # Keep the successfully updated container between groups so
                    # earlier BKCK changes are not lost.
                    if not any(ee.get("id") == e0.get("id")
                               for ee in getattr(self.container, "entries", [])):
                        self.container = container0

                    if not self.commit_bson_edits(
                            e0, doc0, kind0, edits,
                            verify_label="Crates -> NPCs (%d edits)" % len(edits)):
                        raise RuntimeError("write/verify failed")

                    for target_pos, new_crc, new_name, new_kind, target_idx in edit_info:
                        ok_n += 1
                        self.log(
                            "Crate -> %s TemplateCRC: 0x%08X -> 0x%08X "
                            "(%s) entity[%d] at %s" %
                            (new_kind, CRATE_CRC, new_crc, new_name, target_idx,
                             ("(%.1f, %.1f, %.1f)" % target_pos)
                             if target_pos else "?"))

                except Exception as ex:
                    fail.append("BKCK %s: %s" % (entry_id, ex))
                    self.log(
                        "Crates -> NPC FAILED for BKCK %s: %s" %
                        (entry_id, ex))

            summary = (
                "Changed %d of %d crate(s) to NPC/quest/trader templates."
                % (ok_n, len(crates)))
            if fail:
                summary += "\n\nFailed BKCK entries: %d\n%s" % (
                    len(fail), "\n".join("  " + x for x in fail[:10]))
                if len(fail) > 10:
                    summary += "\n  ... and %d more" % (len(fail) - 10)

            messagebox.showinfo(
                "Crates → NPCs", summary, parent=dlg)
            dlg.destroy()
            self.open_world_npcs()

        def tag_island():
            """Record current island on selected (or all NPC) templates."""
            sel = tree.selection()
            targets = list(sel) if sel else [
                iid for iid in tree.get_children("")
                if row_data.get(iid, {}).get("kind_tag") == "npc"
            ]
            if not targets:
                messagebox.showinfo("Nothing", "No NPC rows to tag.", parent=dlg)
                return
            n = 0
            for iid in targets:
                data = row_data.get(iid)
                if not data:
                    continue
                tmpl = data["npc"].get("template")
                if tmpl is None:
                    continue
                crc = int(tmpl) & 0xFFFFFFFF
                name = template_label(crc)
                kind = "npc" if data.get("kind_tag") == "npc" else (
                    "enemy" if data.get("kind_tag") == "enemy" else "world")
                meta = _USER_TEMPLATE_META.get(crc) or {}
                # Preserve richer kinds already in the JSON
                if meta.get("kind") in ("trader", "quest"):
                    kind = meta["kind"]
                if meta.get("name") and not meta["name"].startswith("0x"):
                    name = meta["name"]
                try:
                    save_user_template(crc, name, kind=kind, island=island_name)
                    n += 1
                except Exception as ex:
                    self.log("tag island failed 0x%08X: %s" % (crc, ex))
            messagebox.showinfo(
                "Tagged",
                "Recorded island %r on %d template(s) in pk_templates.json."
                % (island_name, n),
                parent=dlg)
            dlg.destroy()
            self.open_world_npcs()

        bf = ttk.Frame(dlg)
        bf.pack(fill="x", padx=8, pady=6)
        ttk.Button(bf, text="Replace template…",
                   command=replace_template).pack(side="left")
        ttk.Button(bf, text="Bulk assign from list…",
                   command=bulk_assign).pack(side="left", padx=4)
        ttk.Button(bf, text="Crates → NPCs",
                   command=change_crates_to_npcs).pack(side="left", padx=4)
        ttk.Button(bf, text="Tag island on NPCs",
                   command=tag_island).pack(side="left", padx=4)
        ttk.Button(bf, text="Copy selected",
                   command=copy_selected).pack(side="left", padx=4)
        ttk.Button(bf, text="Copy NPC templates…",
                   command=copy_all).pack(side="left", padx=4)

        def show_on_map():
            sel = tree.selection()
            if not sel or sel[0] not in row_data:
                messagebox.showinfo(
                    "Nothing selected",
                    "Select a prop / NPC row first.", parent=dlg)
                return
            data = row_data[sel[0]]
            npc = data.get("npc") or {}
            pos = npc.get("pos") if isinstance(npc, dict) else None
            if not (isinstance(pos, (tuple, list)) and len(pos) >= 3):
                messagebox.showinfo(
                    "No position",
                    "Selected entity has no world position.", parent=dlg)
                return
            vals = tree.item(sel[0], "values") or ()
            label = vals[1] if len(vals) > 1 else "entity"
            self.open_world_map(focus_pos=pos, focus_label=str(label))

        ttk.Button(bf, text="Show on map…",
                   command=show_on_map).pack(side="left", padx=4)
        ttk.Button(bf, text="Collect all worlds → here…",
                   command=lambda: self.collect_npcs_into_world(path)).pack(
                       side="left", padx=4)
        def duplicate_selected():
            """Copy selected entity body to X/Y/Z (or near pad)."""
            sel = tree.selection()
            if not sel or sel[0] not in row_data:
                messagebox.showinfo(
                    "Nothing selected",
                    "Select a row in this list first.\n"
                    "That uses the real body from this world as the source.",
                    parent=dlg)
                return
            data = row_data[sel[0]]
            npc = data.get("npc") or {}
            ent = npc.get("entity") if isinstance(npc, dict) else None
            doc = data.get("doc")
            if not ent or doc is None or ent.get("vstart") is None:
                messagebox.showerror(
                    "No body",
                    "Selected row has no entity bytes to copy.",
                    parent=dlg)
                return
            try:
                body = bytes(doc[ent["vstart"]:ent["vend"]])
            except Exception as ex:
                messagebox.showerror("Body", str(ex), parent=dlg)
                return
            tcrc = None
            try:
                tcrc = int(npc.get("template")) & 0xFFFFFFFF
            except Exception:
                tcrc = 0
            label = template_label(tcrc) if tcrc else "selected"
            # Ask for coords
            cd = tk.Toplevel(dlg)
            cd.title("Duplicate to coordinates")
            ttk.Label(
                cd,
                text="Duplicate 0x%08X (%s) into this world at:"
                     % (tcrc or 0, label),
            ).pack(anchor="w", padx=8, pady=6)
            fr = ttk.Frame(cd)
            fr.pack(fill="x", padx=8)
            xv, yv, zv = tk.StringVar(), tk.StringVar(), tk.StringVar()
            pos0 = npc.get("pos") if isinstance(npc, dict) else None
            if pos0 and len(pos0) >= 3:
                xv.set("%.1f" % float(pos0[0]))
                yv.set("%.1f" % float(pos0[1]))
                zv.set("%.1f" % float(pos0[2]))
            ttk.Label(fr, text="X").pack(side="left")
            ttk.Entry(fr, textvariable=xv, width=8).pack(side="left", padx=2)
            ttk.Label(fr, text="Y").pack(side="left")
            ttk.Entry(fr, textvariable=yv, width=8).pack(side="left", padx=2)
            ttk.Label(fr, text="Z").pack(side="left")
            ttk.Entry(fr, textvariable=zv, width=8).pack(side="left", padx=2)

            def go():
                try:
                    pos = (float(xv.get()), float(yv.get()), float(zv.get()))
                except ValueError:
                    messagebox.showerror("Coords", "Need numeric X Y Z", parent=cd)
                    return
                cd.destroy()
                # seed cache so insert uses this exact body
                if not isinstance(getattr(self, "_template_body_cache", None), dict):
                    self._template_body_cache = {}
                self._template_body_cache[tcrc or 0] = (
                    body, os.path.basename(path) + " (selected)")
                ok = self._insert_template_into_world(
                    path, tcrc or 0, label or "selected", pos=pos)
                if ok:
                    try:
                        dlg.destroy()
                    except Exception:
                        pass
                    self.open_world_npcs()

            bf3 = ttk.Frame(cd)
            bf3.pack(fill="x", padx=8, pady=8)
            ttk.Button(bf3, text="Duplicate", command=go).pack(side="left")
            ttk.Button(bf3, text="Cancel", command=cd.destroy).pack(side="right")

        ttk.Button(bf, text="Duplicate selected…",
                   command=duplicate_selected).pack(side="left", padx=4)
        ttk.Button(bf, text="Add template…",
                   command=lambda: self._open_add_template_dialog(
                       dlg, path)).pack(side="left", padx=4)
        ttk.Button(bf, text="Close", command=dlg.destroy).pack(side="right")


    def _lookup_target_island_dims(self, target_path):
        """(width, height, depth) for target_path's island, or all-None.

        Matches the world file to its parent universe by save root +
        universe slot + community flag (siblings from find_saves()), then
        matches the island itself inside that universe by comparing
        location codes: the world file's own location (from its
        filename) against each ILHD entry's location (derived from its
        entry id via island_location_from_entry_id). On a match, reads
        real width/height/depth from that ILHD via
        extract_island_seed_and_size.

        Best-effort: returns (None, None, None) if the world's location
        can't be determined, no sibling universe file is found, or no
        ILHD entry in it matches - callers should fall back to the
        fixed safe band in that case, not treat this as an error.
        """
        rows = getattr(self, "_all_saves", None) or find_saves()
        target_row = next((r for r in rows if r[3] == target_path), None)
        if target_row is None:
            return None, None, None
        info = target_row[4]
        if info.get("type") != "world" or info.get("location") is None:
            return None, None, None
        target_root = target_row[1]
        target_slot = info.get("universe")
        target_community = info.get("community")

        for row in rows:
            uinfo = row[4]
            if (uinfo.get("type") != "universe"
                    or uinfo.get("universe") != target_slot
                    or uinfo.get("community") != target_community
                    or row[1] != target_root):
                continue
            try:
                ucontainer = load_container(row[3])
            except Exception:
                continue
            for e in ucontainer.entries:
                if e.get("tag") != b"ILHD":
                    continue
                loc, _name = island_location_from_entry_id(e["id"])
                if loc != info["location"]:
                    continue
                try:
                    doc, _kind = unwrap(ucontainer.chunk(e), self.dctx)
                except Exception:
                    continue
                dims = extract_island_seed_and_size(doc)
                w, h, d = dims.get("width"), dims.get("height"), dims.get("depth")
                if w and h and d:
                    return w, h, d
            # Right universe file, but no ILHD matched this location -
            # other rows can't be a better match, so stop here.
            break
        return None, None, None

    def collect_npcs_into_world(self, target_path=None):
        """TEST: copy unique NPC entities from every world into target.

        Dedupes by TemplateCRC (one of each type). Places them on a flat
        Y grid around the landing pad / existing NPCs, clamped to a safe
        XZ band so they don't walk off typical islands. Overflow stacks
        upward in +Y layers.
        """
        if not target_path:
            target_path, _info = self._resolve_world_path()
        if not target_path:
            messagebox.showinfo(
                "No world",
                "Select a target world first (Worlds tab / filter).")
            return
        if not self._ensure_dict():
            return

        if not messagebox.askyesno(
                "Collect NPCs",
                "Scan every world on disk, take one copy of each unique "
                "NPC TemplateCRC, and insert them into:\n\n%s\n\n"
                "Positions: flat grid at existing NPC/landing-pad height, "
                "XZ clamped to ~20–110 (safe band), extra layers go UP.\n\n"
                "Backup is made first. Continue?" % target_path):
            return

        # --- gather unique NPC bodies from all worlds ---
        by_crc = {}  # crc -> (entity_doc_bytes, src_name, label)
        world_rows = []
        for row in getattr(self, "_all_saves", None) or find_saves():
            info = row[4]
            if info.get("type") != "world":
                continue
            world_rows.append(row)

        self.log("Collect NPCs: scanning %d world file(s)…" % len(world_rows))
        for row in world_rows:
            wpath = row[3]
            wname = (row[4].get("location_name") or row[2] or wpath)
            try:
                for e, doc, kind, nodes, _container in self._scan_world_bkck(wpath):
                    for npc in extract_world_npcs(nodes):
                        tmpl = npc.get("template")
                        if tmpl is None:
                            continue
                        tcrc = int(tmpl) & 0xFFFFFFFF
                        if tcrc in by_crc:
                            continue
                        if tcrc in landing_pad_template_crcs():
                            continue
                        ent = npc.get("entity")
                        if not ent or ent.get("vstart") is None:
                            continue
                        body = bytes(doc[ent["vstart"]:ent["vend"]])
                        label = template_label(tcrc)
                        by_crc[tcrc] = (body, wname, label)
            except Exception as ex:
                self.log("  skip %s: %s" % (wname, ex))

        if not by_crc:
            messagebox.showinfo("Collect NPCs", "No NPCs found in any world.")
            return

        items = sorted(by_crc.items(), key=lambda kv: kv[0])
        self.log("Collect NPCs: %d unique TemplateCRC(s)" % len(items))

        # --- load target, find EntityArray to host copies ---
        try:
            container = load_container(target_path)
        except Exception as ex:
            messagebox.showerror("Load failed", str(ex))
            return
        self.savefile_path.set(target_path)
        self.container = container

        # All BKCK EntityArrays we can append to (entry, doc, kind, child_n)
        hosts = []
        origin = None
        pad_y = None
        for e in container.entries:
            if e.get("tag") != b"BKCK":
                continue
            try:
                doc, kind = unwrap(container.chunk(e), self.dctx)
                nodes, _ = bson_parse(bytearray(doc))
            except Exception:
                continue
            for pad in extract_world_landing_pads(nodes):
                if pad.get("pos"):
                    origin = pad["pos"]
                    pad_y = pad["pos"][1]
            npc_pos = []
            for npc in extract_world_npcs(nodes):
                if npc.get("pos"):
                    npc_pos.append(npc["pos"])
            if npc_pos and origin is None:
                xs = [p[0] for p in npc_pos]
                ys = [p[1] for p in npc_pos]
                zs = [p[2] for p in npc_pos]
                origin = (sorted(xs)[len(xs)//2],
                          sorted(ys)[len(ys)//2],
                          sorted(zs)[len(zs)//2])
            earr = None
            for n in _walk(nodes):
                if n.get("key") == "EntityArray" and n.get("children") is not None:
                    earr = n
                    break
            if earr is None:
                continue
            child_n = len(earr.get("children") or [])
            hosts.append((e, doc, kind, child_n))

        if not hosts:
            messagebox.showerror(
                "No EntityArray",
                "Target world has no EntityArray to insert into.\n"
                "Open a world that already has at least one entity.")
            return

        # Prefer emptier arrays first so we don't bloat one huge BKCK.
        hosts.sort(key=lambda h: h[3])

        if origin is None:
            origin = (64.5, 60.0, 64.5)
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
        if pad_y is not None:
            oy = float(pad_y)

        # Island-aware safe band when we can resolve dims
        width = height = depth = None
        try:
            width, height, depth = self._lookup_target_island_dims(target_path)
        except Exception:
            pass
        if width or depth:
            x_min, x_max, z_min, z_max = npc_safe_xz_band(width, depth)
        else:
            x_min = z_min = _NPC_SAFE_XZ_MIN
            x_max = z_max = _NPC_SAFE_XZ_MAX
        try:
            max_layers = npc_max_layers(oy, height)
        except Exception:
            max_layers = None

        positions = _npc_grid_positions(
            len(items), ox, oy, oz,
            x_min, x_max, z_min, z_max, max_layers)
        uniq = len(set((round(p[0], 2), round(p[1], 2), round(p[2], 2))
                       for p in positions))
        self.log(
            "Collect NPCs: origin=(%.1f, %.1f, %.1f)  "
            "XZ [%.0f..%.0f]×[%.0f..%.0f]  dims=%s×%s×%s  "
            "positions=%d unique=%d"
            % (ox, oy, oz, x_min, x_max, z_min, z_max,
               width, height, depth, len(positions), uniq))

        # Split across hosts: at most MAX_NEW per EntityArray
        MAX_NEW = 48
        remaining = list(enumerate(items))  # (pos_index, (tcrc, (body,wname,label)))
        total_inserted = 0
        host_i = 0
        # Reload container from disk before each write so offsets stay valid
        while remaining and host_i < len(hosts) * 4:
            host_entry, _doc0, kind, child_n = hosts[host_i % len(hosts)]
            host_i += 1
            try:
                container = load_container(target_path)
                self.container = container
            except Exception as ex:
                self.log("  reload failed: %s" % ex)
                break
            # re-find this entry by id
            e = None
            for ee in container.entries:
                if ee.get("id") == host_entry.get("id") and ee.get("tag") == b"BKCK":
                    e = ee
                    break
            if e is None:
                continue
            try:
                doc, kind = unwrap(container.chunk(e), self.dctx)
            except Exception as ex:
                self.log("  unwrap host: %s" % ex)
                continue
            batch = remaining[:MAX_NEW]
            remaining = remaining[MAX_NEW:]
            buf = bytearray(doc)
            try:
                nodes2, _ = bson_parse(buf)
            except Exception as ex:
                self.log("  parse host: %s" % ex)
                remaining = batch + remaining
                continue
            earr2 = None
            for n in _walk(nodes2):
                if n.get("key") == "EntityArray" and n.get("children") is not None:
                    earr2 = n
                    break
            if earr2 is None:
                remaining = batch + remaining
                continue
            next_idx = len(earr2.get("children") or [])
            blob = bytearray()
            for j, (pos_i, (tcrc, (body, wname, label))) in enumerate(batch):
                x, y, z = positions[pos_i]
                try:
                    body2 = _patch_entity_position_bytes(body, x, y, z)
                except Exception as ex:
                    self.log("  skip 0x%08X position patch: %s" % (tcrc, ex))
                    body2 = body
                blob += _encode_array_entity_element(next_idx + j, body2)
                self.log(
                    "  + 0x%08X %-28s from %s -> (%.1f, %.1f, %.1f)"
                    % (tcrc, (label or "")[:28], wname, x, y, z))
            if not blob:
                continue
            try:
                bson_insert_element(buf, earr2, bytes(blob))
                bson_parse(bytearray(buf))  # verify
            except Exception as ex:
                self.log("  insert failed: %s" % ex)
                remaining = batch + remaining
                continue
            try:
                self.write_container(
                    e["id"],
                    wrap(bytes(buf), kind, self.cctx),
                    verify_label="collect NPCs batch (%d)" % len(batch))
                total_inserted += len(batch)
            except Exception as ex:
                self.log("  write failed: %s" % ex)
                remaining = batch + remaining
                break

        # Count how many NPC Control entities are actually in the file now
        final_n = 0
        try:
            for _e, _d, _k, nodes, _c in self._scan_world_bkck(target_path):
                final_n += len(extract_world_npcs(nodes))
        except Exception:
            pass

        msg = (
            "Inserted %d unique NPC template(s) into:\n%s\n\n"
            "NPC Control entities now in file: %d\n"
            "Unique grid positions planned: %d\n\n"
            "If the map shows fewer, the game may still cull duplicates "
            "or NPCs outside loaded chunks — check the Log.\n"
            "Restart the game to see them."
            % (total_inserted, target_path, final_n, uniq))
        if remaining:
            msg += "\n\n%d left over (no host / write failed)." % len(remaining)
        messagebox.showinfo("Collect NPCs", msg)
        self.log("Collect NPCs: wrote %d unique NPCs into %s (file now has %d NPC Control)"
                 % (total_inserted, target_path, final_n))

    def _open_add_template_dialog(self, parent_dlg, target_path):
        """Picker over every known template (NPCs, props, pads, …) that
        inserts one copy into target_path at chosen or default coords.

        Body is copied from a world on disk that already has that CRC.
        """
        pd = tk.Toplevel(parent_dlg)
        pd.title("Add template to world")
        pd.geometry("580x520")
        ttk.Label(
            pd,
            text="Pick a known template (or type a raw hex CRC). A real "
                 "entity body is copied from another world on disk — "
                 "templates cannot be invented from a CRC alone.",
            wraplength=550,
        ).pack(anchor="w", padx=8, pady=6)
        qvar = tk.StringVar()
        ttk.Entry(pd, textvariable=qvar).pack(fill="x", padx=8, pady=4)
        lb = tk.Listbox(pd, font=("Courier New", 9), height=14)
        lb.pack(fill="both", expand=True, padx=8, pady=4)
        choices = []  # list of (crc, label)

        def refresh(*_a):
            lb.delete(0, "end")
            del choices[:]
            q = (qvar.get() or "").strip().lower()
            items = sorted(all_known_templates().items(),
                           key=lambda kv: (kv[1] or "").lower())
            for crc, name in items:
                crc = int(crc) & 0xFFFFFFFF
                label = "%-40s  0x%08X" % ((name or "?")[:40], crc)
                if q and q not in label.lower() and q not in ("%d" % crc) \
                        and q not in ("%08x" % crc):
                    continue
                choices.append((crc, name or "?"))
                lb.insert("end", label)
            if not choices and q:
                try:
                    c = int(q, 16 if q.lower().startswith("0x") else 10) & 0xFFFFFFFF
                    choices.append((c, "custom 0x%08X" % c))
                    lb.insert("end", "custom 0x%08X (%d)" % (c, c))
                except ValueError:
                    pass

        qvar.trace_add("write", refresh)
        refresh()

        # Spawn coordinates (blank = auto near landing pad)
        cf = ttk.Frame(pd)
        cf.pack(fill="x", padx=8, pady=4)
        ttk.Label(cf, text="Spawn X Y Z (blank = near pad):").pack(side="left")
        x_var = tk.StringVar()
        y_var = tk.StringVar()
        z_var = tk.StringVar()
        ttk.Entry(cf, textvariable=x_var, width=8).pack(side="left", padx=2)
        ttk.Entry(cf, textvariable=y_var, width=8).pack(side="left", padx=2)
        ttk.Entry(cf, textvariable=z_var, width=8).pack(side="left", padx=2)

        def do_add(_evt=None):
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo(
                    "Add template",
                    "Select a template in the list first.",
                    parent=pd)
                return
            if not choices:
                return
            idx = int(sel[0])
            if idx < 0 or idx >= len(choices):
                return
            crc, name = choices[idx]
            pos = None
            try:
                xs, ys, zs = x_var.get().strip(), y_var.get().strip(), z_var.get().strip()
                if xs or ys or zs:
                    if not (xs and ys and zs):
                        messagebox.showerror(
                            "Coords",
                            "Enter all three of X, Y, Z — or leave all blank.",
                            parent=pd)
                        return
                    pos = (float(xs), float(ys), float(zs))
            except ValueError:
                messagebox.showerror(
                    "Coords", "X Y Z must be numbers.", parent=pd)
                return
            # Keep dialog open until insert reports success/failure
            ok = self._insert_template_into_world(
                target_path, crc, name, pos=pos)
            if ok:
                pd.destroy()
                try:
                    parent_dlg.destroy()
                except Exception:
                    pass
                self.open_world_npcs()

        lb.bind("<Double-1>", do_add)
        bf2 = ttk.Frame(pd)
        bf2.pack(fill="x", padx=8, pady=6)
        ttk.Button(bf2, text="Add", command=do_add).pack(side="left")
        ttk.Button(bf2, text="Cancel", command=pd.destroy).pack(side="right")

    def _find_template_body(self, crc, prefer_paths=None):
        """Locate entity document bytes for TemplateCRC (or InducedSpawnTemplate).

        Search order: prefer_paths, then every world from find_saves().
        Returns (body_bytes, source_label) or (None, None).
        """
        crc = int(crc) & 0xFFFFFFFF
        # Session cache filled by previous scans / NPC list
        cache = getattr(self, "_template_body_cache", None)
        if isinstance(cache, dict) and crc in cache:
            body, src = cache[crc]
            if body:
                return body, src or "cache"

        paths = []
        seen = set()
        for pth in (prefer_paths or []):
            if pth and os.path.isfile(pth) and pth not in seen:
                paths.append(pth)
                seen.add(pth)
        try:
            rows = find_saves()
            self._all_saves = rows
        except Exception:
            rows = getattr(self, "_all_saves", None) or []
        for row in rows:
            try:
                info = row[4]
                wpath = row[3]
            except (TypeError, IndexError):
                continue
            if info.get("type") != "world":
                continue
            if not wpath or wpath in seen or not os.path.isfile(wpath):
                continue
            paths.append(wpath)
            seen.add(wpath)

        def _body_from_rec(doc, rec):
            ent = rec.get("entity")
            if not ent:
                return None
            vs, ve = ent.get("vstart"), ent.get("vend")
            if vs is None or ve is None:
                return None
            try:
                return bytes(doc[vs:ve])
            except Exception:
                return None

        def _rec_matches(rec):
            try:
                tcrc = rec.get("template")
                if tcrc is not None and (int(tcrc) & 0xFFFFFFFF) == crc:
                    return True
            except (TypeError, ValueError):
                pass
            try:
                ind = rec.get("induced")
                if ind is not None and (int(ind) & 0xFFFFFFFF) == crc:
                    return True
            except (TypeError, ValueError):
                pass
            return False

        scanned = 0
        for wpath in paths:
            scanned += 1
            wname = os.path.basename(wpath)
            try:
                for e, doc, kind, nodes, _c in self._scan_world_bkck(wpath):
                    for rec in extract_world_all_templates(nodes):
                        if not _rec_matches(rec):
                            continue
                        body = _body_from_rec(doc, rec)
                        if not body:
                            continue
                        # Cache under both TemplateCRC and induced
                        if not isinstance(getattr(self, "_template_body_cache", None), dict):
                            self._template_body_cache = {}
                        self._template_body_cache[crc] = (body, wname)
                        try:
                            t = rec.get("template")
                            if t is not None:
                                self._template_body_cache[int(t) & 0xFFFFFFFF] = (body, wname)
                        except Exception:
                            pass
                        self.log(
                            "Template source: 0x%08X found in %s "
                            "(scanned %d world file(s))"
                            % (crc, wname, scanned))
                        return body, wname
            except Exception as ex:
                self.log("Template search skip %s: %s" % (wname, ex))
                continue
        self.log(
            "Template source: 0x%08X not found after scanning %d world file(s)"
            % (crc, scanned))
        return None, None

    def _insert_template_into_world(self, target_path, crc, label, pos=None):
        """Find one real body for `crc` anywhere on disk, place it at
        `pos` (x,y,z) or near the landing pad, and insert it.
        Returns True on success."""
        crc = int(crc) & 0xFFFFFFFF
        if not self._ensure_dict():
            return False

        body, src_name = self._find_template_body(
            crc, prefer_paths=[target_path])

        if body is None:
            messagebox.showerror(
                "No source found",
                "0x%08X (%s) was not found as a real entity in any "
                "world file on disk.\n\n"
                "Checked every 04… world under your save folders.\n"
                "If it only exists as a name in the template list, "
                "place it once in-game on any island, save, quit the "
                "game fully, then try again.\n\n"
                "Tip: open that island in NPCs/spawns first — that "
                "also caches bodies for Add template."
                % (crc, label))
            return False

        if not messagebox.askyesno(
                "Add template",
                "Insert 1 copy of:\n\n  0x%08X  %s\n  (source: %s)\n\n"
                "into:\n  %s\n\n"
                "Position: near the landing pad, safe XZ band.\n"
                "A .bak is made first. Continue?"
                % (crc, label, src_name, target_path)):
            return False

        try:
            container = load_container(target_path)
        except Exception as ex:
            messagebox.showerror("Load failed", str(ex))
            return False
        self.savefile_path.set(target_path)
        self.container = container

        # --- origin: landing pad, else median of existing entities ---
        origin = None
        pad_y = None
        hosts = []
        for e in container.entries:
            if e.get("tag") != b"BKCK":
                continue
            try:
                doc, kind = unwrap(container.chunk(e), self.dctx)
                nodes, _ = bson_parse(bytearray(doc))
            except Exception:
                continue
            for pad in extract_world_landing_pads(nodes):
                if pad.get("pos"):
                    origin = pad["pos"]
                    pad_y = pad["pos"][1]
            positions = [rec["pos"] for rec in extract_world_all_templates(nodes)
                        if rec.get("pos")]
            if positions and origin is None:
                xs = sorted(p[0] for p in positions)
                ys = sorted(p[1] for p in positions)
                zs = sorted(p[2] for p in positions)
                origin = (xs[len(xs)//2], ys[len(ys)//2], zs[len(zs)//2])
            earr = None
            for n in _walk(nodes):
                if n.get("key") == "EntityArray" and n.get("children") is not None:
                    earr = n
                    break
            if earr is not None:
                hosts.append((e, len(earr.get("children") or [])))

        if not hosts:
            messagebox.showerror(
                "No EntityArray",
                "Target world has no EntityArray to insert into.")
            return False
        hosts.sort(key=lambda h: h[1])  # emptiest first

        if origin is None:
            origin = (64.5, 60.0, 64.5)
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
        if pad_y is not None:
            oy = float(pad_y)

        if pos is not None:
            x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
        else:
            width = height = depth = None
            try:
                width, height, depth = self._lookup_target_island_dims(target_path)
            except Exception:
                pass
            if width or depth:
                x_min, x_max, z_min, z_max = npc_safe_xz_band(width, depth)
            else:
                x_min = z_min = _NPC_SAFE_XZ_MIN
                x_max = z_max = _NPC_SAFE_XZ_MAX
            try:
                max_layers = npc_max_layers(oy, height)
            except Exception:
                max_layers = None
            (x, y, z), = _npc_grid_positions(
                1, ox, oy, oz, x_min, x_max, z_min, z_max, max_layers)

        host_entry, _n = hosts[0]
        try:
            doc, kind = unwrap(container.chunk(host_entry), self.dctx)
        except Exception as ex:
            messagebox.showerror("Unwrap failed", str(ex))
            return False
        buf = bytearray(doc)
        try:
            nodes2, _ = bson_parse(buf)
        except Exception as ex:
            messagebox.showerror("Parse failed", str(ex))
            return False
        earr2 = None
        for n in _walk(nodes2):
            if n.get("key") == "EntityArray" and n.get("children") is not None:
                earr2 = n
                break
        if earr2 is None:
            messagebox.showerror("No EntityArray", "Host chunk lost its "
                                 "EntityArray between scan and write.")
            return False
        next_idx = len(earr2.get("children") or [])
        try:
            body2 = _patch_entity_position_bytes(body, x, y, z)
        except Exception as ex:
            self.log("  position patch failed, using source position: %s" % ex)
            body2 = body
        blob = _encode_array_entity_element(next_idx, body2)
        try:
            bson_insert_element(buf, earr2, blob)
            bson_parse(bytearray(buf))  # verify structure before writing
        except Exception as ex:
            messagebox.showerror("Insert failed", str(ex))
            return False
        try:
            self.write_container(
                host_entry["id"], wrap(bytes(buf), kind, self.cctx),
                verify_label="add template 0x%08X" % crc)
        except Exception as ex:
            messagebox.showerror("Write failed", str(ex))
            return False
        self.log("Added template 0x%08X (%s) from %s -> (%.1f, %.1f, %.1f) "
                 "in %s" % (crc, label, src_name, x, y, z, target_path))
        messagebox.showinfo(
            "Added",
            "Inserted 0x%08X (%s) at (%.1f, %.1f, %.1f).\n\n"
            "Fully quit Portal Knights (not just main menu) before "
            "loading this world." % (crc, label, x, y, z))
        return True



    def _scan_world_map_data(self, path):
        """Scan a world file's BKCK chunks for everything open_world_map
        draws: chests/signs/NPCs/pads/other-templated entities, terrain
        voxels, and the view bounds/alignment heuristics (grid packing,
        landing-pad snap, story-vs-creative bounds strategy). Pure data -
        no widgets are created here. Returns None (having already shown
        the appropriate message) if there's no world to scan or nothing
        positioned was found - same behavior as before this was split
        out of open_world_map, just now callable and readable on its own.

        Extracted verbatim from open_world_map (no logic changes) so
        this dense, empirically-tuned alignment code is a separately
        readable/callable unit instead of being lines 15-550 of one
        1700-line function.
        """
        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        # Keep BKCK entry context so right-click can open editors
        chests, signs, npcs, pads, others = [], [], [], [], []
        # Positions already claimed by a specialized extractor (avoid dup markers)
        claimed = set()

        def _pos_key(pos):
            if not pos:
                return None
            return (round(pos[0], 1), round(pos[2], 1))

        for e, doc, kind, nodes, container in scanned:
            if b"Server Inventory Component" in doc:
                for c in extract_world_chests(nodes):
                    if c.get("pos"):
                        c = dict(c)
                        c["_e"] = e
                        c["_doc"] = doc
                        c["_kind"] = kind
                        c["_container"] = container
                        chests.append(c)
                        claimed.add(_pos_key(c["pos"]))
            if b"User Editable String Component" in doc:
                for s in extract_world_signs(nodes):
                    if s.get("pos"):
                        s = dict(s)
                        s["_e"] = e
                        s["_doc"] = doc
                        s["_kind"] = kind
                        s["_container"] = container
                        signs.append(s)
                        claimed.add(_pos_key(s["pos"]))
            if b"NPC Control Component" in doc:
                for n in extract_world_npcs(nodes):
                    if n.get("pos"):
                        npcs.append(n)
                        claimed.add(_pos_key(n["pos"]))
            # Landing pads: component and/or TemplateCRC (see extractor)
            for p in extract_world_landing_pads(nodes):
                if p.get("pos"):
                    pads.append(p)
                    claimed.add(_pos_key(p["pos"]))
            # Everything else with a TemplateCRC (enemies, blocks, props…)
            for o in extract_world_all_templates(nodes):
                pk = _pos_key(o.get("pos"))
                if pk is None or pk in claimed:
                    continue
                others.append(o)
                claimed.add(pk)

        # Terrain voxels (Morton 32³ per BKCK chunk)
        terrain_chunks = {}  # chunk_id -> list of (lx, ly, lz, block_id)
        for e, doc, kind, nodes, container in scanned:
            for vx in extract_bkck_voxels(nodes, e.get("id")):
                cid = vx["chunk_id"]
                cells = []
                for i, b in vx["non_zero"]:
                    lx, ly, lz = voxel_index_xyz(i)
                    cells.append((lx, ly, lz, b))
                if cells:
                    terrain_chunks[cid] = cells

        # FLCK is NOT island ground. On Squire's Knoll every column is the
        # identical 10-byte pattern 00…01 00 (fluid/default). Merging it
        # filled the whole 256×256 grid and, with map subsampling, looked
        # like scattered dirt blobs. Story-island shape lives in BKCK
        # voxelData; runtime grass is seed-generated and not fully stored.
        self.log("Map terrain: BKCK-only (FLCK skipped — uniform fluid layer)")

        # Chunk id → world XZ.
        # Sparse BKCK id sets (0,1,4,5,8,9,12,13,32,…) pack via bit-field
        # into a continuous 4×4 disc — linear %8 leaves cross-shaped gaps
        # (the "4 disconnected blobs" bug on flat creative islands).
        # Dense sequential ids 0..N use linear 8×8 + local axis swap.
        terrain_origin = {}  # chunk_id -> (ox, oz)

        # Pick the landing-pad entity that actually sits on block-251 surface
        # voxels. Strip/rebuild can leave ghost pads at old coordinates
        # (e.g. 331,297) that otherwise dominate map bounds and hide the
        # real pad under a huge empty frame.
        def _score_pad_on_251(pad_pos, grid_fn, swap):
            if not pad_pos:
                return 1e9
            best = 1e9
            for cid, cells in terrain_chunks.items():
                try:
                    ci = int(cid)
                except (TypeError, ValueError):
                    continue
                gx, gz = grid_fn(ci & 63) if grid_fn is chunk_id_to_grid_bitfield else grid_fn(ci)
                ox, oz = float(gx * 32), float(gz * 32)
                pts = []
                for lx, ly, lz, b in cells:
                    if b != 251:
                        continue
                    wx, wz = local_to_world_xz(ox, oz, lx, lz, swap)
                    pts.append((wx + 0.5, wz + 0.5))
                if len(pts) < 4:
                    continue
                cx = sum(p[0] for p in pts) / len(pts)
                cz = sum(p[1] for p in pts) / len(pts)
                dist = ((cx - pad_pos[0]) ** 2 + (cz - pad_pos[2]) ** 2) ** 0.5
                if dist < best:
                    best = dist
            return best

        pad_world = None
        if pads:
            ranked = []
            for p in pads:
                pos = p.get("pos")
                if not pos:
                    continue
                d = min(
                    _score_pad_on_251(pos, chunk_id_to_grid_bitfield, False),
                    _score_pad_on_251(pos, chunk_id_to_grid_linear, True),
                )
                ranked.append((d, p))
            ranked.sort(key=lambda t: t[0])
            if ranked:
                pad_world = ranked[0][1]["pos"]
                # Drop ghost pads far from the real one so they cannot
                # stretch the map bounds.
                if ranked[0][0] < 64.0:
                    pads[:] = [p for d, p in ranked if d < 64.0]
                else:
                    # No pad near 251 — keep only the closest entity
                    pads[:] = [ranked[0][1]]

        int_ids = []
        for cid in terrain_chunks:
            try:
                ci = int(cid)
            except (TypeError, ValueError):
                continue
            if ci >= 0:
                int_ids.append(ci)
        sparse_guess = chunk_ids_are_sparse_bitfield(int_ids)
        # Prefer USHD.gameplayMode from parent universe when available.
        # Dense BKCK on a Creative blueprint must still show terrain.
        gameplay_mode = None
        try:
            rows = getattr(self, "_all_saves", None) or find_saves()
            winfo = parse_save_filename(path)
            wslot = winfo.get("universe")
            wcomm = winfo.get("community")
            wroot = os.path.dirname(path)
            for row in rows:
                ui = row[4]
                if (ui.get("type") == "universe"
                        and ui.get("universe") == wslot
                        and ui.get("community") == wcomm
                        and row[1] == wroot):
                    try:
                        uc = load_container(row[3])
                        for ue in uc.entries:
                            if ue.get("tag") != b"USHD":
                                continue
                            udoc, _ = unwrap(uc.chunk(ue), self.dctx)
                            gameplay_mode = extract_universe_gameplay_mode(udoc)
                            break
                    except Exception:
                        pass
                    break
        except Exception:
            pass

        # Pick linear vs bit-field by which mapping puts a 4×4 of block 251
        # nearest the landing-pad entity. Id-pattern heuristics alone miss
        # dense creative islands (41/64 chunks) that still use bit-field
        # packing — those rendered as scattered brown continents.
        def _pad_align_score(grid_fn, swap):
            if pad_world is None:
                return 1e9
            best = 1e9
            for cid, cells in terrain_chunks.items():
                try:
                    ci = int(cid)
                except (TypeError, ValueError):
                    continue
                gx, gz = grid_fn(ci)
                ox, oz = float(gx * 32), float(gz * 32)
                pts = []
                for lx, ly, lz, b in cells:
                    if b != 251:
                        continue
                    wx, wz = local_to_world_xz(ox, oz, lx, lz, swap)
                    pts.append((wx + 0.5, wz + 0.5))
                if len(pts) < 4:
                    continue
                # Prefer ~16-cell compact pads
                if len(pts) > 24:
                    cx = sum(p[0] for p in pts) / len(pts)
                    cz = sum(p[1] for p in pts) / len(pts)
                    pts = sorted(
                        pts,
                        key=lambda p: (p[0] - cx) ** 2 + (p[1] - cz) ** 2
                    )[:16]
                cx = sum(p[0] for p in pts) / len(pts)
                cz = sum(p[1] for p in pts) / len(pts)
                dist = ((cx - pad_world[0]) ** 2 +
                        (cz - pad_world[2]) ** 2) ** 0.5
                # Penalise wrong cell count lightly
                dist += abs(len(pts) - 16) * 0.5
                if dist < best:
                    best = dist
            return best

        score_linear = _pad_align_score(chunk_id_to_grid_linear, True)
        score_bit = _pad_align_score(chunk_id_to_grid_bitfield, False)
        if pad_world is not None and score_bit < score_linear - 8.0:
            sparse = True
        elif pad_world is not None and score_linear < score_bit - 8.0:
            sparse = False
        else:
            sparse = sparse_guess
        # No pad → fall back to id heuristic; Creative USHD forces trusted
        is_creative = (gameplay_mode == "Creative") or sparse
        swap_axes = not sparse
        grid_fn = chunk_id_to_grid_bitfield if sparse else chunk_id_to_grid_linear
        if gameplay_mode == "Creative":
            world_kind = "Creative (USHD)"
        elif sparse:
            world_kind = "Superflat/bitfield"
        else:
            world_kind = "Story/Generated"
        self.log(
            "Map grid: %s (%d chunks), axis_swap=%s — %s "
            "(pad-align linear=%.1f bitfield=%.1f)"
            % ("sparse-bitfield" if sparse else "linear-8x8",
               len(int_ids), swap_axes, world_kind,
               score_linear, score_bit))

        for ci in int_ids:
            gx, gz = grid_fn(ci)
            terrain_origin[ci] = (float(gx * 32), float(gz * 32))

        if not terrain_origin and pad_world is not None:
            # Last resort: place every chunk that has a 4×4 pad surface
            # so its pad center matches the entity.
            for cid, cells in terrain_chunks.items():
                # cells are (lx,ly,lz,b)
                if swap_axes:
                    pad_cells = [(z, x) for x, y, z, b in cells if b == 251]
                else:
                    pad_cells = [(x, z) for x, y, z, b in cells if b == 251]
                if len(pad_cells) >= 4:
                    cx = sum(px + 0.5 for px, pz in pad_cells) / len(pad_cells)
                    cz = sum(pz + 0.5 for px, pz in pad_cells) / len(pad_cells)
                    terrain_origin[cid] = (
                        pad_world[0] - cx, pad_world[2] - cz)

        # Snap grid so landing-pad voxels line up with pad entity.
        # CRITICAL: prop entities (sunstone, chests, …) already use absolute
        # world coords that match the pad entity. Only snap terrain when the
        # pad entity is *not* already sitting on pad surface/detail voxels —
        # otherwise a distant decorative 251 cluster pulls the whole island
        # and every prop ends up in the wrong place.
        snap_dx = snap_dz = 0.0
        pad_local_y = None
        if pad_world is not None and terrain_origin:
            # Is the pad entity already on 244/251 without any snap?
            already_on_pad = False
            near_pad_pts = []
            for cid, cells in terrain_chunks.items():
                orig = terrain_origin.get(cid)
                if orig is None:
                    try:
                        orig = terrain_origin.get(int(cid))
                    except (TypeError, ValueError):
                        continue
                if not orig:
                    continue
                ox, oz = orig
                for lx, ly, lz, b in cells:
                    if b not in (244, 251):
                        continue
                    wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                    d = ((wx + 0.5 - pad_world[0]) ** 2 +
                         (wz + 0.5 - pad_world[2]) ** 2) ** 0.5
                    if d < 6.0:
                        already_on_pad = True
                    if b == 251 and d < 32.0:
                        near_pad_pts.append((wx + 0.5, wz + 0.5, ly, d))
            if already_on_pad:
                # Entity and voxels share a frame — do not shift terrain.
                snap_dx = snap_dz = 0.0
                if near_pad_pts:
                    pad_local_y = int(round(
                        sum(p[2] for p in near_pad_pts) / len(near_pad_pts)))
            else:
                candidates = []
                for cid, cells in terrain_chunks.items():
                    orig = terrain_origin.get(cid)
                    if orig is None:
                        try:
                            orig = terrain_origin.get(int(cid))
                        except (TypeError, ValueError):
                            continue
                    if not orig:
                        continue
                    ox, oz = orig
                    pts = []
                    for lx, ly, lz, b in cells:
                        if b != 251:
                            continue
                        wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                        pts.append((wx + 0.5, wz + 0.5, ly))
                    if len(pts) < 4:
                        continue
                    xs = [p[0] for p in pts]
                    zs = [p[1] for p in pts]
                    area = (max(xs) - min(xs) + 1) * (max(zs) - min(zs) + 1)
                    cx = sum(xs) / len(xs)
                    cz = sum(zs) / len(zs)
                    dist = ((cx - pad_world[0]) ** 2 +
                            (cz - pad_world[2]) ** 2) ** 0.5
                    score = abs(len(pts) - 16) * 1000 + area + dist * 10
                    candidates.append((score, pts, cid, dist))
                candidates.sort(key=lambda t: t[0])
                pad_vox = candidates[0][1] if candidates else []
                best_dist = candidates[0][3] if candidates else 1e9
                if len(pad_vox) > 24:
                    cx = sum(p[0] for p in pad_vox) / len(pad_vox)
                    cz = sum(p[1] for p in pad_vox) / len(pad_vox)
                    pad_vox = sorted(
                        pad_vox,
                        key=lambda p: (p[0] - cx) ** 2 + (p[1] - cz) ** 2
                    )[:16]
                if len(pad_vox) >= 4 and best_dist < 48.0:
                    vx = sum(p[0] for p in pad_vox) / len(pad_vox)
                    vz = sum(p[1] for p in pad_vox) / len(pad_vox)
                    snap_dx = pad_world[0] - vx
                    snap_dz = pad_world[2] - vz
                    if abs(snap_dx) > 64 or abs(snap_dz) > 64:
                        snap_dx = snap_dz = 0.0
                    else:
                        pad_local_y = int(round(
                            sum(p[2] for p in pad_vox) / len(pad_vox)))
                        for cid in list(terrain_origin.keys()):
                            ox, oz = terrain_origin[cid]
                            terrain_origin[cid] = (
                                float(round(ox + snap_dx)),
                                float(round(oz + snap_dz)))
                else:
                    snap_dx = snap_dz = 0.0

        # Diagnostic: help debug voxel/prop alignment
        try:
            cids = sorted(int(c) for c in terrain_chunks.keys()
                          if str(c).lstrip("-").isdigit())
            n_origin = len(terrain_origin)
            prop_n = len(others) + len(npcs) + len(chests) + len(pads)
            self.log(
                "Map terrain: %d BKCK voxel chunk(s), %d with origin, "
                "chunk ids sample=%s, pad_snap=(%.1f, %.1f), props=%d"
                % (len(terrain_chunks), n_origin,
                   cids[:12] if cids else [],
                   snap_dx, snap_dz, prop_n))
            if terrain_origin:
                oxs = [o[0] for o in terrain_origin.values()]
                ozs = [o[1] for o in terrain_origin.values()]
                self.log(
                    "  terrain origin X [%.0f..%.0f]  Z [%.0f..%.0f]"
                    % (min(oxs), max(oxs), min(ozs), max(ozs)))
            if pads:
                self.log("  pad entity pos=%s" % (pads[0].get("pos"),))
            if others or npcs:
                sample = (others or npcs)[:3]
                self.log("  prop sample pos=%s"
                         % [s.get("pos") for s in sample])
        except Exception as _ex:
            pass

        # Heightmap: topmost non-air per world column (for surface mode)
        terrain_heightmap = {}  # (ix, iz) -> (top_y, block_id)
        for cid, cells in terrain_chunks.items():
            orig = terrain_origin.get(cid)
            if orig is None:
                try:
                    orig = terrain_origin.get(int(cid))
                except (TypeError, ValueError):
                    orig = None
            if not orig:
                continue
            ox, oz = orig
            for lx, ly, lz, b in cells:
                if b == 0:
                    continue
                wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                key = (int(round(wx)), int(round(wz)))
                prev = terrain_heightmap.get(key)
                # Surface priority: higher Y wins, with specials:
                # - water (255) stays visible under pad-detail (244)
                # - near the pad entity only, keep 251 visible under the
                #   sample row; elsewhere 251 is often under prop-blocks
                #   (sunstone etc.) and must not paint a false pad strip
                if prev is None:
                    terrain_heightmap[key] = (ly, b)
                elif b == 255 and prev[1] == 244:
                    terrain_heightmap[key] = (ly, b)
                elif b == 244 and prev[1] == 255:
                    pass  # keep water
                elif ly > prev[0]:
                    terrain_heightmap[key] = (ly, b)

        # Entity positions are authoritative. Story/generated islands only
        # store partial BKCK voxels (the continuous mesh is seed-built at
        # runtime), so dumping every solid cell produces scattered brown
        # fragments that do not match the in-game island. Prefer the entity
        # cluster for bounds, and only fold terrain in when it is dense and
        # nearby (creative / superflat / well-aligned grids).
        entity_pts = []
        for group in (chests, signs, npcs, pads, others):
            for it in group:
                x, _y, z = it["pos"]
                entity_pts.append((x, z))

        terrain_pts = []
        for (ix, iz) in terrain_heightmap:
            terrain_pts.append((float(ix), float(iz)))
        for cid, cells in terrain_chunks.items():
            orig = terrain_origin.get(cid)
            if orig is None:
                try:
                    orig = terrain_origin.get(int(cid))
                except (TypeError, ValueError):
                    orig = None
            if not orig:
                continue
            ox, oz = orig
            for lx, ly, lz, b in cells:
                if b == 0:
                    continue
                wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                terrain_pts.append((wx, wz))

        if not entity_pts and not terrain_pts:
            messagebox.showinfo(
                "Empty map",
                "No positioned entities found.\n\n"
                "Check that the world file is selected, pk_dict.bin is "
                "loaded, and the file actually has BKCK chunks.")
            return

        def _pct_bounds(vals, lo=0.05, hi=0.95):
            if not vals:
                return 0.0, 1.0
            s = sorted(vals)
            n = len(s)
            if n < 8:
                return float(s[0]), float(s[-1])
            i_lo = max(0, int(n * lo))
            i_hi = min(n - 1, max(i_lo + 1, int(n * hi)))
            return float(s[i_lo]), float(s[i_hi])

        def _bounds_from(pts_list, expand_frac=0.15, min_expand=16.0):
            if not pts_list:
                return None
            xs = [p[0] for p in pts_list]
            zs = [p[1] for p in pts_list]
            a, b = _pct_bounds(xs)
            c, d = _pct_bounds(zs)
            core_w = max(b - a, 1.0)
            core_h = max(d - c, 1.0)
            expand = max(min_expand, expand_frac * max(core_w, core_h))
            cx0 = (a + b) * 0.5
            cz0 = (c + d) * 0.5
            for x, z in pts_list:
                if abs(x - cx0) <= core_w * 0.5 + expand:
                    a = min(a, x)
                    b = max(b, x)
                if abs(z - cz0) <= core_h * 0.5 + expand:
                    c = min(c, z)
                    d = max(d, z)
            pad = max(8.0, 0.05 * max(b - a, d - c, 1.0))
            return a - pad, b + pad, c - pad, d + pad

        # Creative/superflat grids are trustworthy full shapes. Story islands
        # get entity-anchored bounds; terrain is clipped to that region when
        # drawn so orphan BKCK fragments stay off-screen.
        # Creative with dense terrain: prefer terrain bounds so a long block
        # row reads as a horizontal strip (entity outliers no longer win).
        terrain_trusted = bool(is_creative)
        if terrain_trusted and len(terrain_pts) >= 32:
            min_x, max_x, min_z, max_z = _bounds_from(terrain_pts)
            # Fold in entities that sit near the terrain (real pad, props)
            if entity_pts:
                tcx = (min_x + max_x) * 0.5
                tcz = (min_z + max_z) * 0.5
                tr = max(max_x - min_x, max_z - min_z, 32.0)
                for x, z in entity_pts:
                    if abs(x - tcx) <= tr and abs(z - tcz) <= tr:
                        min_x = min(min_x, x - 4)
                        max_x = max(max_x, x + 4)
                        min_z = min(min_z, z - 4)
                        max_z = max(max_z, z + 4)
        elif entity_pts:
            min_x, max_x, min_z, max_z = _bounds_from(entity_pts)
            if terrain_trusted and terrain_pts:
                t_bounds = _bounds_from(terrain_pts)
                if t_bounds:
                    min_x = min(min_x, t_bounds[0])
                    max_x = max(max_x, t_bounds[1])
                    min_z = min(min_z, t_bounds[2])
                    max_z = max(max_z, t_bounds[3])
            elif terrain_pts and not terrain_trusted:
                # Story: only absorb terrain that sits near the entity cluster
                ecx = (min_x + max_x) * 0.5
                ecz = (min_z + max_z) * 0.5
                er = max(max_x - min_x, max_z - min_z, 32.0) * 0.75
                near = [(x, z) for x, z in terrain_pts
                        if abs(x - ecx) <= er and abs(z - ecz) <= er]
                if near:
                    for x, z in near:
                        min_x = min(min_x, x - 4)
                        max_x = max(max_x, x + 4)
                        min_z = min(min_z, z - 4)
                        max_z = max(max_z, z + 4)
        else:
            min_x, max_x, min_z, max_z = _bounds_from(terrain_pts)

        world_w = max(max_x - min_x, 1.0)
        world_h = max(max_z - min_z, 1.0)
        # Clip window used when drawing story terrain (entity region + margin)
        terrain_clip = None
        if not terrain_trusted and entity_pts:
            terrain_clip = (min_x - 8, max_x + 8, min_z - 8, max_z + 8)

        return WorldMapData(
            chests=chests, signs=signs, npcs=npcs, pads=pads, others=others,
            scanned=scanned, terrain_chunks=terrain_chunks,
            terrain_origin=terrain_origin, terrain_heightmap=terrain_heightmap,
            swap_axes=swap_axes, terrain_clip=terrain_clip,
            terrain_trusted=terrain_trusted,
            min_x=min_x, max_x=max_x, min_z=min_z, max_z=max_z,
            world_w=world_w, world_h=world_h,
        )


    def open_world_map(self, focus_pos=None, focus_label=None):
        """Top-down X/Z map with zoom, pan, and right-click to edit.

        No textures — rectangles for chests / signs / NPCs / landing pad.
        Mouse wheel = zoom, drag = pan, right-click or double-click = open.

        focus_pos: optional (x, z) or (x, y, z) to center/highlight.
        focus_label: optional tooltip string for that highlight.
        """
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (filter → Worlds, or the Worlds tab).")
            return
        if not self._ensure_dict():
            return
        data = self._scan_world_map_data(path)
        if data is None:
            return
        if focus_pos is not None:
            try:
                fx = float(focus_pos[0])
                fz = float(focus_pos[2] if len(focus_pos) > 2 else focus_pos[1])
                self._map_last_opened_pos = (fx, fz)
                self._map_focus_label = focus_label or ""
                # Single external focus — clear any prior multi-hit Find rings
                self._map_focus_hits = [(fx, fz, focus_label or "")]
            except Exception:
                pass
        chests, signs, npcs, pads, others = (
            data.chests, data.signs, data.npcs, data.pads, data.others)
        scanned = data.scanned
        terrain_chunks = data.terrain_chunks
        terrain_origin = data.terrain_origin
        terrain_heightmap = data.terrain_heightmap
        swap_axes = data.swap_axes
        terrain_clip = data.terrain_clip
        terrain_trusted = data.terrain_trusted
        min_x, max_x, min_z, max_z = (
            data.min_x, data.max_x, data.min_z, data.max_z)
        world_w, world_h = data.world_w, data.world_h
        dlg = tk.Toplevel(self)
        if not hasattr(self, "_universe_meta"):
            self._universe_meta = {}
        world_label = resolve_world_display_name(
            info,
            universe_meta=self._universe_meta,
            dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None),
        )
        fname = os.path.basename(path)
        dlg.title("Map — %s  ·  %s" % (world_label, fname))
        dlg.geometry("920x720")

        hdr = ttk.Frame(dlg)
        hdr.pack(fill="x", padx=8, pady=4)
        ttk.Label(
            hdr,
            text="%s  ·  %s" % (world_label, fname),
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")
        zoom_var = tk.StringVar(value="100%")
        ttk.Label(hdr, textvariable=zoom_var, width=6).pack(side="right")
        ttk.Label(
            hdr,
            text="chests=%d  signs=%d  NPCs=%d  pads=%d  other=%d"
                 % (len(chests), len(signs), len(npcs), len(pads),
                    len(others)),
            foreground="#444",
        ).pack(side="right", padx=12)

        # Layer toggles — uncheck to hide that marker type
        layers = ttk.Frame(dlg)
        layers.pack(fill="x", padx=8, pady=(0, 2))
        ttk.Label(layers, text="Show:").pack(side="left")
        show_chests = tk.BooleanVar(value=True)
        show_signs = tk.BooleanVar(value=True)
        show_npcs = tk.BooleanVar(value=True)
        show_enemies = tk.BooleanVar(value=True)
        show_other = tk.BooleanVar(value=True)
        show_pads = tk.BooleanVar(value=True)
        show_portals = tk.BooleanVar(value=True)
        layer_vars = (
            ("Chests", show_chests),
            ("Signs", show_signs),
            ("NPCs", show_npcs),
            ("Enemies", show_enemies),
            ("Other/prop", show_other),
            ("Pad", show_pads),
            ("Portals", show_portals),
        )
        for text, var in layer_vars:
            ttk.Checkbutton(
                layers, text=text, variable=var,
                command=lambda: redraw()).pack(side="left", padx=4)
        ttk.Button(
            layers, text="Show all",
            command=lambda: (
                show_chests.set(True), show_signs.set(True),
                show_npcs.set(True), show_enemies.set(True),
                show_other.set(True), show_pads.set(True),
                show_portals.set(True),
                show_terrain.set(True),
                redraw())
        ).pack(side="left", padx=8)

        # Always show decoded BKCK solids when present. Creative/superflat
        # get the full shape; story islands are clipped to the entity region
        # (terrain_clip) so local ground appears under props without the
        # scattered orphan continents.
        _have_terrain = bool(terrain_heightmap)
        show_terrain = tk.BooleanVar(value=_have_terrain)
        if not _have_terrain:
            _terr_lbl = "Terrain (none)"
        elif terrain_trusted:
            _terr_lbl = "Terrain"
        else:
            _terr_lbl = "Terrain (near props)"
        ttk.Checkbutton(
            layers, text=_terr_lbl, variable=show_terrain,
            command=lambda: redraw()).pack(side="left", padx=6)
        ttk.Label(layers, text="Y").pack(side="left")
        # -1 = Surface (topmost non-air per column). 0..31 = exact slice.
        # Default Surface so empty layers stay empty when scrubbing Y.
        terrain_y = tk.IntVar(value=-1)
        terrain_y_scale = ttk.Scale(
            layers, from_=-1, to=31, orient="horizontal", length=140)
        terrain_y_scale.set(-1)
        terrain_y_scale.pack(side="left", padx=2)
        terrain_y_lbl = ttk.Label(layers, text="Surface", width=8)
        terrain_y_lbl.pack(side="left")

        def _on_terrain_y(_v=None):
            y = int(round(float(terrain_y_scale.get())))
            terrain_y.set(y)
            terrain_y_lbl.config(text="Surface" if y < 0 else str(y))
            redraw()
        terrain_y_scale.configure(command=_on_terrain_y)

        # ---- Block paint / fill / set-id tools (flat surface edits) ----
        paint_bar = ttk.Frame(dlg)
        paint_bar.pack(fill="x", padx=8, pady=(4, 0))
        paint_mode = tk.StringVar(value="pan")  # pan | paint | fill
        paint_block = tk.IntVar(value=1)
        paint_status = tk.StringVar(value="")
        # Pending cells for this stroke: (ix, iz) -> (ly, block_id)
        paint_pending = {}
        # chunk_id -> container entry id (for writes)
        chunk_to_entry = {}
        for e, doc, kind, nodes, _cont in scanned:
            for vx in extract_bkck_voxels(nodes, e.get("id")):
                try:
                    chunk_to_entry[int(vx["chunk_id"])] = (e["id"], kind)
                except (TypeError, ValueError):
                    pass

        ttk.Label(paint_bar, text="Tool:").pack(side="left")
        for label, mode in (("Pan", "pan"), ("Paint", "paint"), ("Fill", "fill")):
            ttk.Radiobutton(
                paint_bar, text=label, value=mode, variable=paint_mode
            ).pack(side="left", padx=2)

        ttk.Label(paint_bar, text="  Block:").pack(side="left")
        block_choices = []
        for bid in sorted(KNOWN_VOXEL_BLOCKS.keys()):
            if bid == 0:
                block_choices.append((0, "0 air (erase)"))
            else:
                block_choices.append(
                    (bid, "%d %s" % (bid, KNOWN_VOXEL_BLOCKS[bid])))
        # Also allow typing any 0..255
        block_combo = ttk.Combobox(
            paint_bar, width=28,
            values=[c[1] for c in block_choices])
        block_combo.set("1 dirt")
        block_combo.pack(side="left", padx=2)

        def _selected_block_id():
            raw = (block_combo.get() or "").strip()
            try:
                return max(0, min(255, int(raw.split()[0])))
            except (ValueError, IndexError):
                return 1

        ttk.Label(
            paint_bar,
            text="  Y=slider/Surface · LMB paint · MMB/Shift-LMB pan"
        ).pack(side="left", padx=6)
        ttk.Label(paint_bar, textvariable=paint_status, foreground="#4a9").pack(
            side="left", padx=4)
        # Show absolute target so it's obvious which file is written
        _paint_target = os.path.abspath(path) if path else ""
        ttk.Label(
            dlg,
            text="Paint writes to: %s" % _paint_target,
            foreground="#888",
            font=("Segoe UI", 8),
        ).pack(fill="x", padx=8)

        def canvas_to_world(evt):
            cx = canvas.canvasx(evt.x)
            cy = canvas.canvasy(evt.y)
            zmul = state["zoom"]
            pw = base_w * zmul
            ph = base_h * zmul
            m = margin * max(1.0, zmul * 0.5)
            wx = min_x + (cx - m) / max(pw, 1e-6) * world_w
            wz = max_z - (cy - m) / max(ph, 1e-6) * world_h
            return wx, wz

        def _paint_y_for_column(ix, iz):
            """Y level to write: exact slice, else surface, else default 2."""
            ysel = int(terrain_y.get())
            if ysel >= 0:
                return ysel
            prev = terrain_heightmap.get((ix, iz))
            if prev is not None:
                return int(prev[0])
            return 2

        def _queue_paint_cell(ix, iz, block_id):
            hit = find_chunk_for_world_xz(
                ix, iz, terrain_origin, swap_axes)
            if not hit:
                paint_status.set(
                    "Outside chunk grid (%d,%d) — click painted terrain"
                    % (ix, iz))
                return False
            ly = _paint_y_for_column(ix, iz)
            paint_pending[(ix, iz)] = (ly, block_id)
            paint_status.set("Queued %d cell(s)…" % len(paint_pending))
            # Live preview on heightmap
            if block_id == 0:
                terrain_heightmap.pop((ix, iz), None)
            else:
                terrain_heightmap[(ix, iz)] = (ly, block_id)
            cid, _ox, _oz, lx, lz = hit
            cells = terrain_chunks.get(cid)
            if cells is not None:
                new_cells = [
                    (a, b, c, d) for (a, b, c, d) in cells
                    if not (a == lx and c == lz and b == ly)]
                if block_id != 0:
                    new_cells.append((lx, ly, lz, block_id))
                terrain_chunks[cid] = new_cells
            return True

        def _commit_paint_pending():
            if not paint_pending:
                paint_status.set("Nothing to write (no cells queued)")
                return 0
            edits = dict(paint_pending)
            paint_pending.clear()
            n, detail = _write_voxel_edits(
                path, edits, terrain_origin, swap_axes, chunk_to_entry)
            paint_status.set(detail)
            self.log("Map paint: %s → %s" % (detail, os.path.basename(path)))
            return n

        def _write_voxel_edits(wpath, edits, origins, swap, cid_entry):
            """Apply {(ix,iz):(ly,bid)} to BKCK voxelData and save wpath.

            Returns (changed_count, status_message).
            """
            if not edits:
                return 0, "No edits"
            if not origins:
                return 0, "No terrain origins (open a world with BKCK voxels)"
            if self.dctx is None or self.cctx is None:
                if not self._ensure_dict():
                    return 0, "Dict/compressor not ready"
            try:
                container = load_container(wpath)
            except Exception as ex:
                messagebox.showerror("Paint", "Load failed: %s" % ex)
                return 0, "Load failed"

            def _walk(ns):
                if isinstance(ns, list):
                    for n in ns:
                        yield from _walk(n)
                elif isinstance(ns, dict):
                    yield ns
                    ch = ns.get("children")
                    if ch:
                        yield from _walk(ch)

            # Build entry_id → (kind, raw_doc_chunk_id) by reading each BKCK
            # so we don't depend on a possibly stale cid_entry map.
            entry_by_chunk = {}  # chunk_id int -> (entry_id, kind)
            for e in container.entries:
                if e.get("tag") != b"BKCK":
                    continue
                try:
                    doc, kind = unwrap(container.chunk(e), self.dctx)
                    nodes, _ = bson_parse(bytearray(doc))
                except Exception:
                    continue
                cid = int(e["id"])
                for n in _walk(nodes):
                    if n.get("key") == "id" and n.get("children") is None:
                        try:
                            cid = int(n.get("value"))
                        except (TypeError, ValueError):
                            pass
                        break
                # Also take every chunk_id from extract
                for vx in extract_bkck_voxels(nodes, e.get("id")):
                    try:
                        entry_by_chunk[int(vx["chunk_id"])] = (
                            e["id"], kind)
                    except (TypeError, ValueError):
                        pass
                entry_by_chunk[cid] = (e["id"], kind)
                entry_by_chunk[int(e["id"])] = (e["id"], kind)

            by_entry = {}  # entry_id -> list of (lx,ly,lz,bid)
            skipped = 0
            for (ix, iz), (ly, bid) in edits.items():
                hit = find_chunk_for_world_xz(ix, iz, origins, swap)
                if not hit:
                    skipped += 1
                    continue
                cid, ox, oz, lx, lz = hit
                if not (0 <= int(ly) < 32 and 0 <= lx < 32 and 0 <= lz < 32):
                    skipped += 1
                    continue
                meta = entry_by_chunk.get(cid)
                if meta is None:
                    meta = entry_by_chunk.get(int(cid) & 63)
                if meta is None:
                    # Last resort: any entry whose origin covers this cell
                    meta = cid_entry.get(cid) or cid_entry.get(int(cid) & 63)
                if meta is None:
                    skipped += 1
                    continue
                eid = meta[0]
                by_entry.setdefault(eid, []).append(
                    (int(lx), int(ly), int(lz), int(bid) & 0xFF))

            if not by_entry:
                return 0, ("0 cells (skipped %d — click on terrain, "
                           "origins=%d)" % (skipped, len(origins)))

            new_entries = []
            changed = 0
            for e in container.entries:
                raw = container.chunk(e)
                eid = e["id"]
                tag = e["tag"]
                if eid not in by_entry or tag != b"BKCK":
                    new_entries.append((eid, tag, raw))
                    continue
                try:
                    doc, kind = unwrap(raw, self.dctx)
                except Exception as ex:
                    self.log("paint unwrap: %s" % ex)
                    new_entries.append((eid, tag, raw))
                    continue
                buf = bytearray(doc)
                try:
                    nodes, _ = bson_parse(buf)
                except Exception as ex:
                    self.log("paint parse: %s" % ex)
                    new_entries.append((eid, tag, raw))
                    continue
                voxel_node = None
                for n in _walk(nodes):
                    if n.get("key") == "voxelData" and n.get("type") == 0x05:
                        val = n.get("value")
                        if isinstance(val, (bytes, bytearray)) and len(val) >= 32768:
                            voxel_node = n
                            break
                if voxel_node is None:
                    self.log("paint: no voxelData in entry %s" % eid)
                    new_entries.append((eid, tag, raw))
                    continue
                full = bytearray(voxel_node["value"])
                val = full[:32768]
                for lx, ly, lz, bid in by_entry[eid]:
                    idx = voxel_xyz_index(lx, ly, lz)
                    if 0 <= idx < 32768:
                        val[idx] = bid
                        changed += 1
                new_val = bytes(val) + bytes(full[32768:])
                try:
                    bson_patch(buf, voxel_node, new_val)
                    payload = wrap(bytes(buf), kind, self.cctx)
                except Exception as ex:
                    self.log("paint patch/wrap: %s" % ex)
                    new_entries.append((eid, tag, raw))
                    continue
                new_entries.append((eid, tag, payload))

            if changed == 0:
                return 0, "0 cells written (patch missed)"
            out = rebuild_container(new_entries)
            # Verify container CRCs before touching disk
            try:
                probe = Container(out)
                hc, dc = probe.verify()
                if not (hc and dc):
                    return 0, "CRC check failed on rebuilt data — not saved"
            except Exception as ex:
                return 0, "Rebuild invalid: %s" % ex
            try:
                import shutil
                wpath = os.path.abspath(wpath)
                if os.path.isfile(wpath):
                    shutil.copy2(wpath, wpath + ".bak")
                tmp = wpath + ".tmp_paint"
                with open(tmp, "wb") as fh:
                    fh.write(out)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, wpath)
                # Confirm bytes actually landed
                on_disk = open(wpath, "rb").read()
                if on_disk != out:
                    return 0, "Write mismatch — disk != buffer"
                self.container = load_container(wpath)
                self.savefile_path.set(wpath)
            except Exception as ex:
                messagebox.showerror("Paint write failed", str(ex))
                return 0, "Write failed: %s" % ex

            # Re-read and confirm at least one edited cell matches
            verified = 0
            try:
                check = load_container(wpath)
                # Rebuild a quick index of entry -> voxel bytes
                for e in check.entries:
                    if e.get("tag") != b"BKCK" or e["id"] not in by_entry:
                        continue
                    doc, _k = unwrap(check.chunk(e), self.dctx)
                    nodes, _ = bson_parse(bytearray(doc))
                    vox = None
                    for n in _walk(nodes):
                        if n.get("key") == "voxelData" and isinstance(
                                n.get("value"), (bytes, bytearray)):
                            vox = n["value"]
                            break
                    if not vox or len(vox) < 32768:
                        continue
                    for lx, ly, lz, bid in by_entry[e["id"]]:
                        idx = voxel_xyz_index(lx, ly, lz)
                        if 0 <= idx < 32768 and vox[idx] == bid:
                            verified += 1
            except Exception as ex:
                self.log("paint verify: %s" % ex)
            msg = "Saved %d cell(s), verified %d → %s" % (
                changed, verified, os.path.basename(wpath))
            if skipped:
                msg += " (%d skipped)" % skipped
            if verified == 0 and changed > 0:
                msg += " ⚠ verify failed — file may not stick"
            self.log("Paint absolute path: %s" % wpath)
            return changed, msg

        def _flood_fill(sx, sz, new_bid):
            """Flood-fill surface cells matching the start block."""
            start = terrain_heightmap.get((sx, sz))
            if start is None:
                old_bid = -1  # empty
            else:
                old_bid = start[1]
            if old_bid == new_bid:
                return
            stack = [(sx, sz)]
            seen = set()
            limit = 8000
            while stack and len(seen) < limit:
                x, z = stack.pop()
                if (x, z) in seen:
                    continue
                seen.add((x, z))
                cur = terrain_heightmap.get((x, z))
                cur_bid = -1 if cur is None else cur[1]
                if cur_bid != old_bid:
                    continue
                _queue_paint_cell(x, z, new_bid)
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, nz = x + dx, z + dz
                    if (nx, nz) not in seen:
                        stack.append((nx, nz))

        legend = ttk.Frame(dlg)
        legend.pack(fill="x", padx=8)

        def _legend_icon(parent, color, bw, bh, oval=False):
            # bw/bh = footprint blocks; scale for legend
            cw, ch = max(int(bw * 5), 5), max(int(bh * 5), 5)
            c = tk.Canvas(parent, width=cw + 4, height=ch + 4,
                          highlightthickness=0)
            c.pack(side="left")
            if oval:
                c.create_oval(2, 2, 2 + cw, 2 + ch, fill=color, outline="#111")
            else:
                c.create_rectangle(2, 2, 2 + cw, 2 + ch, fill=color,
                                   outline="#111")

        for color, bw, bh, label, oval in (
                ("#4a90d9", 2, 1, "Chest 2×1", False),
                ("#9b59b6", 1, 1, "Mannequin", False),
                ("#2ecc71", 1, 1, "Pet/mount", False),
                ("#e6c84b", 1, 1, "Sign", False),
                ("#1abc9c", 1, 1, "Portal (unique colours)", True),
                ("#d94a4a", 1, 1, "NPC", True),
                ("#c0392b", 1, 1, "Enemy", True),
                ("#7f8c8d", 1, 1, "Other/prop", False),
                ("#cccccc", 4, 4, "Pad 4×4", False)):
            f = ttk.Frame(legend)
            f.pack(side="left", padx=4)
            _legend_icon(f, color, bw, bh, oval=oval)
            ttk.Label(f, text=label).pack(side="left", padx=2)

        # NOTE: must not be named `wrap` — that shadows the module-level
        # wrap() used to re-compress BKCK chunks after paint edits.
        map_frame = ttk.Frame(dlg)
        map_frame.pack(fill="both", expand=True, padx=8, pady=4)
        canvas = tk.Canvas(map_frame, bg="#1a1a1a", highlightthickness=0)
        hbar = ttk.Scrollbar(map_frame, orient="horizontal", command=canvas.xview)
        vbar = ttk.Scrollbar(map_frame, orient="vertical", command=canvas.yview)
        canvas.configure(xscrollcommand=hbar.set, yscrollcommand=vbar.set)
        hbar.pack(side="bottom", fill="x")
        vbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        # Base drawing size at zoom=1.0
        BASE = 700.0
        if world_w >= world_h:
            base_w, base_h = BASE, max(80.0, BASE * world_h / world_w)
        else:
            base_h, base_w = BASE, max(80.0, BASE * world_w / world_h)
        margin = 24.0

        state = {
            "zoom": 1.0,
            "hit": [],       # list of dicts with world x/z + payload
            "drag": None,    # (canvasx, canvasy) at press
        }

        def world_to_canvas(x, z, zoom=None):
            zmul = state["zoom"] if zoom is None else zoom
            pw = base_w * zmul
            ph = base_h * zmul
            m = margin * max(1.0, zmul * 0.5)
            cx = m + (x - min_x) / world_w * pw
            cy = m + (max_z - z) / world_h * ph
            return cx, cy

        def redraw():
            canvas.delete("all")
            state["hit"] = []
            zmul = state["zoom"]
            pw = base_w * zmul
            ph = base_h * zmul
            m = margin * max(1.0, zmul * 0.5)
            total_w = pw + 2 * m
            total_h = ph + 2 * m
            canvas.config(scrollregion=(0, 0, total_w, total_h))

            # Frame + grid
            canvas.create_rectangle(m, m, m + pw, m + ph,
                                    outline="#444", width=1)
            grid_n = 8 if zmul < 2 else (16 if zmul < 4 else 32)
            for i in range(grid_n + 1):
                gx = m + pw * i / grid_n
                gz = m + ph * i / grid_n
                canvas.create_line(gx, m, gx, m + ph, fill="#2a2a2a")
                canvas.create_line(m, gz, m + pw, gz, fill="#2a2a2a")

            canvas.create_text(m, m - 6, text="Z↑  X→", fill="#888",
                               anchor="sw", font=("Segoe UI", 8))
            canvas.create_text(m, m + ph + 10,
                               text="(%.0f, %.0f)" % (min_x, min_z),
                               fill="#666", anchor="nw", font=("Segoe UI", 8))
            canvas.create_text(m + pw, m + ph + 10,
                               text="(%.0f, %.0f)" % (max_x, max_z),
                               fill="#666", anchor="ne", font=("Segoe UI", 8))

            # Footprint in game blocks (width X × depth Z), scaled to map.
            # Pixels per world unit on each axis:
            unit_x = pw / world_w
            unit_z = ph / world_h

            def add_footprint(x, z, bw, bh, color, kind, label, payload,
                              oval=False, outline="#111"):
                """Draw a bw×bh block footprint centered on (x,z)."""
                cx, cy = world_to_canvas(x, z)
                # Minimum 4px so markers stay clickable when zoomed out
                hw = max(bw * unit_x * 0.5, 4.0)
                hh = max(bh * unit_z * 0.5, 4.0)
                if oval:
                    iid = canvas.create_oval(
                        cx - hw, cy - hh, cx + hw, cy + hh,
                        fill=color, outline=outline, width=1, tags=("mark",))
                else:
                    iid = canvas.create_rectangle(
                        cx - hw, cy - hh, cx + hw, cy + hh,
                        fill=color, outline=outline, width=1, tags=("mark",))
                state["hit"].append({
                    "iid": iid, "kind": kind, "label": label,
                    "x": x, "z": z, "payload": payload,
                    "hw": hw, "hh": hh,
                })
                return iid

            # Terrain: Surface = heightmap silhouette; moving chunkY uses a Y-slice.
            if show_terrain.get() and (terrain_heightmap or terrain_chunks):
                ty = int(terrain_y.get())
                def _col(val):
                    if val in BLOCK_COLORS:
                        return BLOCK_COLORS[val]
                    # Unknown id: neutral gray (not rainbow) so temples
                    # don't light up yellow/pink from hash colours.
                    g = 45 + (int(val) * 13) % 50
                    return "#%02x%02x%02x" % (g, g + 4, g + 6)
                # Prefer exact slice at chunkY when any voxels exist at that Y
                slice_cells = {}  # (ix,iz)->b
                for cid, cells in terrain_chunks.items():
                    orig = terrain_origin.get(cid)
                    if orig is None:
                        try:
                            orig = terrain_origin.get(int(cid))
                        except (TypeError, ValueError):
                            continue
                    if not orig:
                        continue
                    ox, oz = orig
                    for lx, ly, lz, b in cells:
                        if ly != ty or b == 0:
                            continue
                        wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                        key = (int(round(wx)), int(round(wz)))
                        prev = slice_cells.get(key)
                        if prev is None or b in (244, 251, 252):
                            slice_cells[key] = b
                # Exact Y-slice only — do NOT fall back to heightmap when
                # empty (that made empty layers 13–31 look full of dirt).
                # Surface silhouette uses heightmap when the slider is at
                # the special "Surface" position (ty < 0).
                if ty < 0:
                    solids = terrain_heightmap
                else:
                    solids = {k: (ty, b) for k, b in slice_cells.items()}
                # Story islands: only draw solids inside the entity-anchored
                # clip so distant orphan BKCK fragments stay off the map.
                if terrain_clip is not None and solids:
                    cx0, cx1, cz0, cz1 = terrain_clip
                    solids = {
                        k: v for k, v in solids.items()
                        if cx0 <= k[0] <= cx1 and cz0 <= k[1] <= cz1
                    }
                n_sol = len(solids)
                # Milder subsampling — keep the silhouette readable.
                # Never skip water/pad cells (a 4×4 pool vanishes at step=2).
                step = 1
                if n_sol > 12000:
                    step = 2
                if n_sol > 40000:
                    step = 3
                _priority = {255, 251, 244, 252}  # water + pad surface
                drawn = 0
                hs = max(unit_x * 0.5 * step, 1.0)
                vs = max(unit_z * 0.5 * step, 1.0)
                # Draw bulk dirt first, then priority blocks on top so a
                # tiny water pool isn't buried under oversized dirt samples.
                ordered = sorted(
                    solids.items(),
                    key=lambda kv: (0 if kv[1][1] in _priority else 1))
                for (ix, iz), (yy, b) in ordered:
                    is_prio = b in _priority
                    if (not is_prio) and step > 1 and ((ix % step) or (iz % step)):
                        continue
                    cx, cy = world_to_canvas(ix + 0.5, iz + 0.5)
                    # Priority cells get a slightly larger min pixel so a
                    # 4×4 water pool stays obvious on a full 128² dirt map.
                    if is_prio:
                        phs = max(unit_x * 0.5, 2.5)
                        pvs = max(unit_z * 0.5, 2.5)
                    else:
                        phs, pvs = hs, vs
                    canvas.create_rectangle(
                        cx - phs, cy - pvs, cx + phs, cy + pvs,
                        fill=_col(b), outline="", tags=("terrain",))
                    drawn += 1
                    if drawn >= 25000:
                        break

            # Footprints: draw props first, NPCs/pads last so they stay on top.
            inv_fp = {
                "chest":          (2, 1, "#4a90d9", False),
                "trader stock":    (2, 1, "#e67e22", False),
                "mannequin":      (1, 1, "#9b59b6", False),
                "pet/mount box":  (1, 1, "#2ecc71", False),
                "pet stand":      (1, 1, "#27ae60", False),
                "container":      (1, 1, "#5dade2", False),
            }
            last_pos = getattr(self, "_map_last_opened_pos", None)

            # 1) Other / enemy / portal props (bottom layer)
            if show_other.get() or show_enemies.get() or show_portals.get():
                for o in others:
                    x, y, z = o["pos"]
                    tmpl = o.get("template")
                    tcrc = ((int(tmpl) & 0xFFFFFFFF)
                            if tmpl is not None else None)
                    label = _entity_display_name(o.get("entity"), tmpl)
                    is_enemy = _is_enemy_map_marker(tcrc, o, label)
                    is_portal = is_portal_template(tcrc, label)
                    if is_portal:
                        if not show_portals.get():
                            continue
                    elif is_enemy:
                        if not show_enemies.get():
                            continue
                    elif not show_other.get():
                        continue
                    if is_enemy:
                        color = "#c0392b"
                        oval = True
                        kind = "other"
                    elif is_portal:
                        color = portal_map_color(tcrc)
                        oval = False
                        kind = "portal"
                    elif tcrc is not None and tcrc in BLOCK_PROP_COLORS:
                        color = BLOCK_PROP_COLORS[tcrc]
                        oval = False
                        kind = "other"
                    else:
                        color = "#7f8c8d"
                        oval = False
                        kind = "other"
                    add_footprint(
                        x, z, 1, 1, color, kind,
                        "%s  %s  (%.1f, %.1f, %.1f)"
                        % (label,
                           ("0x%08X" % tcrc) if tcrc is not None else "?",
                           x, y, z),
                        o, oval=oval)

            # 2) Chests / inventories
            # Game entity Position is often 1 block "north" of the visual
            # footprint for multi-block furniture (same issue NPCs had —
            # they already use z-1). Without this, chests sit one tile too
            # high vs mannequins/props in the top-down map.
            if show_chests.get():
                for c in chests:
                    x, y, z = c["pos"]
                    n = c.get("item_count") or 0
                    klabel, counts = classify_inventory_entity(c)
                    if klabel == "empty" or n <= 0:
                        continue
                    if klabel == "trader stock":
                        near_trader = False
                        for n_ent in npcs:
                            tmpl = n_ent.get("template")
                            if tmpl is None:
                                continue
                            if ((int(tmpl) & 0xFFFFFFFF)
                                    not in TRADER_TEMPLATE_CRCS):
                                continue
                            nx, _ny, nz = n_ent["pos"]
                            if abs(nx - x) < 1.5 and abs(nz - z) < 1.5:
                                near_trader = True
                                break
                        if near_trader:
                            continue
                    bw, bh, color, oval = inv_fp.get(
                        klabel, (1, 1, "#5dade2", False))
                    is_last = (last_pos is not None and
                               abs(last_pos[0] - x) < 0.25 and
                               abs(last_pos[1] - z) < 0.25)
                    if is_last:
                        color = {
                            "#4a90d9": "#1a3a66",
                            "#e67e22": "#6b3a0e",
                            "#9b59b6": "#3d1f4d",
                            "#2ecc71": "#0e5c32",
                            "#27ae60": "#0d4a2a",
                            "#5dade2": "#1a4a66",
                        }.get(color, "#222222")
                    add_footprint(
                        x, z, bw, bh, color, "chest",
                        "%s  items=%d  (%.1f, %.1f, %.1f)%s"
                        % (klabel, n, x, y, z,
                           "  [last opened]" if is_last else ""),
                        c, oval=oval,
                        outline=("#ffcc00" if is_last else "#111"))

            # 3) Signs
            if show_signs.get():
                for s in signs:
                    x, y, z = s["pos"]
                    text = (s.get("text") or "").strip()
                    tmpl = s.get("template")
                    tname = template_label(tmpl) if tmpl else "Sign"
                    if text:
                        tip = "Sign  %s  %r  (%.1f, %.1f, %.1f)" % (
                            tname, text[:50], x, y, z)
                    elif s.get("was_edited") is False:
                        tip = "Sign  %s  (default game text)  (%.1f, %.1f, %.1f)" % (
                            tname, x, y, z)
                    else:
                        tip = "Sign  %s  (no text in save)  (%.1f, %.1f, %.1f)" % (
                            tname, x, y, z)
                    add_footprint(
                        x, z, 1, 1, "#e6c84b", "sign", tip, s)

            # 4) NPCs on top of props (so they are not covered by gray)
            if show_npcs.get():
                for n in npcs:
                    x, y, z = n["pos"]
                    tmpl = n.get("template")
                    nname = template_label(tmpl) if tmpl else "NPC"
                    is_trader = tmpl is not None and (
                        int(tmpl) & 0xFFFFFFFF) in TRADER_TEMPLATE_CRCS
                    color = "#e67e22" if is_trader else "#d94a4a"
                    add_footprint(
                        x, z, 1, 1, color, "npc",
                        "%s  %s  (%.1f, %.1f, %.1f)"
                        % (nname,
                           ("0x%08X" % tmpl) if tmpl else "?",
                           x, y, z),
                        n, oval=True, outline="#ffffff")

            # 5) Landing pad — entity centre, fixed 4×4 footprint
            if show_pads.get() and pads:
                best = pads[0]
                if len(pads) > 1:
                    mx = sum(p["pos"][0] for p in pads) / len(pads)
                    mz = sum(p["pos"][2] for p in pads) / len(pads)
                    best = min(pads, key=lambda p: (
                        (p["pos"][0] - mx) ** 2 + (p["pos"][2] - mz) ** 2))
                x, y, z = best["pos"]
                add_footprint(
                    x, z, 4, 4, "#222222", "pad",
                    "Landing pad  4×4  (%.1f, %.1f, %.1f)%s"
                    % (x, y, z,
                       ("  [%d components, showing 1]" % len(pads)
                        if len(pads) > 1 else "")),
                    best, outline="#eeeeee")

            zoom_var.set("%d%%" % int(round(zmul * 100)))
            # Highlight external focus (e.g. Show on map from NPCs) and
            # multi-hit Find results. _map_focus_hits is a list of
            # (x, z, label) — when set, every hit gets a yellow ring.
            focus_hits = getattr(self, "_map_focus_hits", None) or []
            if not focus_hits:
                lp = getattr(self, "_map_last_opened_pos", None)
                if lp is not None:
                    fl = getattr(self, "_map_focus_label", "") or ""
                    focus_hits = [(lp[0], lp[1], fl)]
            for hi, (hx, hz, fl) in enumerate(focus_hits):
                cx, cy = world_to_canvas(hx, hz)
                # Primary hit slightly thicker; others still visible
                w = 3 if hi == 0 else 2
                canvas.create_oval(
                    cx - 10, cy - 10, cx + 10, cy + 10,
                    outline="#ffcc00", width=w, tags=("focus",))
                if fl:
                    canvas.create_text(
                        cx, cy - 14, text=str(fl)[:40], fill="#ffcc00",
                        anchor="s", tags=("focus",))

        search_fr = ttk.Frame(dlg)
        search_fr.pack(fill="x", padx=8, pady=(0, 2))
        ttk.Label(search_fr, text="Find on map:").pack(side="left")
        map_q = tk.StringVar()
        map_entry = ttk.Entry(search_fr, textvariable=map_q, width=28)
        map_entry.pack(side="left", padx=4)
        map_search_status = tk.StringVar(value="")
        ttk.Label(search_fr, textvariable=map_search_status,
                  foreground="#444").pack(side="left", padx=6)

        def center_on_world(x, z):
            try:
                cx, cy = world_to_canvas(x, z)
                # Scroll so (cx,cy) is near the middle of the viewport
                canvas.update_idletasks()
                w = max(canvas.winfo_width(), 1)
                h = max(canvas.winfo_height(), 1)
                sr = canvas.cget("scrollregion")
                parts = [float(p) for p in sr.split()]
                if len(parts) == 4:
                    total_w = max(parts[2] - parts[0], 1)
                    total_h = max(parts[3] - parts[1], 1)
                    canvas.xview_moveto(max(0, (cx - w / 2) / total_w))
                    canvas.yview_moveto(max(0, (cy - h / 2) / total_h))
            except Exception:
                pass

        def map_find(_evt=None):
            q = (map_q.get() or "").strip().lower()
            if not q:
                map_search_status.set("")
                self._map_focus_hits = []
                return
            q_crc = None
            try:
                q_crc = int(q, 0) & 0xFFFFFFFF
            except ValueError:
                pass
            hits = []
            for h in state.get("hit") or []:
                lab = (h.get("label") or "").lower()
                if q in lab:
                    hits.append(h)
                    continue
                if q_crc is not None and ("0x%08x" % q_crc) in lab:
                    hits.append(h)
            if not hits:
                map_search_status.set("No match")
                self._map_focus_hits = []
                return
            # Ring every match; center on the first. Repeated Find advances.
            idx = getattr(self, "_map_find_idx", 0) or 0
            prev_q = getattr(self, "_map_find_q", None)
            if prev_q != q:
                idx = 0
            else:
                idx = (idx + 1) % len(hits)
            self._map_find_q = q
            self._map_find_idx = idx
            h0 = hits[idx]
            self._map_last_opened_pos = (h0["x"], h0["z"])
            self._map_focus_label = (h0.get("label") or "")[:60]
            self._map_focus_hits = [
                (h["x"], h["z"], (h.get("label") or "")[:60]) for h in hits
            ]
            redraw()
            center_on_world(h0["x"], h0["z"])
            if len(hits) > 1:
                map_search_status.set(
                    "%d hit(s) · showing %d/%d (Find again for next)"
                    % (len(hits), idx + 1, len(hits)))
            else:
                map_search_status.set("1 hit")

        map_entry.bind("<Return>", map_find)
        ttk.Button(search_fr, text="Find", command=map_find).pack(
            side="left", padx=2)
        dlg.bind("<Control-f>", lambda _e: (
            map_entry.focus_set(), map_entry.selection_range(0, "end")))
        dlg.bind("<Control-F>", lambda _e: (
            map_entry.focus_set(), map_entry.selection_range(0, "end")))

        tip = tk.StringVar(
            value="Hover · right/double-click: edit chest/sign · "
                  "copy CRC for NPC/enemy/gray prop · Ctrl+F find")
        ttk.Label(dlg, textvariable=tip, foreground="#444").pack(
            anchor="w", padx=8, pady=(0, 2))

        def find_nearest(evt, radius=18):
            """Hit-test: prefer NPCs over props when footprints overlap."""
            cx = canvas.canvasx(evt.x)
            cy = canvas.canvasy(evt.y)
            # Later markers were drawn on top — scan reverse
            priority = {"npc": 0, "pad": 1, "chest": 2, "sign": 3,
                        "other": 4}
            best = None
            best_key = None
            for h in reversed(state["hit"]):
                px, py = world_to_canvas(h["x"], h["z"])
                hw = h.get("hw", 6)
                hh = h.get("hh", 6)
                inside = ((px - hw) <= cx <= (px + hw) and
                          (py - hh) <= cy <= (py + hh))
                d = (px - cx) ** 2 + (py - cy) ** 2
                if not inside and d > radius ** 2:
                    continue
                pri = priority.get(h.get("kind"), 5)
                # lower key is better: priority, then distance
                key = (0 if inside else 1, pri, d)
                if best_key is None or key < best_key:
                    best_key = key
                    best = h
            return best

        def on_motion(evt):
            h = find_nearest(evt)
            tip.set(h["label"] if h else
                    "Hover · right/double-click: edit chest/sign · "
                    "copy CRC for NPC/enemy/gray prop")

        def open_hit(h):
            if not h:
                return
            kind = h["kind"]
            payload = h["payload"]
            if kind == "chest":
                e = payload.get("_e")
                doc = payload.get("_doc")
                kind_w = payload.get("_kind")
                container = payload.get("_container")
                if e is None:
                    return
                # Remember + flash the marker so "last opened" is obvious
                pos = payload.get("pos")
                if pos:
                    self._map_last_opened_pos = (pos[0], pos[2])
                try:
                    iid = h.get("iid")
                    if iid is not None:
                        # Brief gold flash, then redraw darker as last-opened
                        canvas.itemconfigure(iid, fill="#ffcc00",
                                             outline="#ffffff", width=2)
                        def _after_flash():
                            try:
                                redraw()
                            except Exception:
                                pass
                        dlg.after(180, _after_flash)
                except Exception:
                    pass
                self.savefile_path.set(path)
                self.container = container
                self._update_file_info_label()
                self._edit_chest_inventory(
                    path, e, doc, kind_w, payload, container, on_done=None)
            elif kind == "sign":
                # Reuse sign edit flow via a tiny local dialog
                e = payload.get("_e")
                container = payload.get("_container")
                node = payload.get("text_node")
                if e is None or node is None:
                    return
                self.savefile_path.set(path)
                self.container = container
                cur = payload.get("text") or ""
                sd = tk.Toplevel(dlg)
                sd.title("Edit sign text")
                var = tk.StringVar(value=cur)
                ttk.Label(sd, text="Sign text:").pack(anchor="w", padx=10,
                                                      pady=(10, 2))
                ttk.Entry(sd, textvariable=var, width=64).pack(padx=10, pady=4)

                def apply():
                    new = var.get()
                    try:
                        fresh_doc, fresh_kind = unwrap(
                            self.container.chunk(e), self.dctx)
                        fresh_nodes, _ = bson_parse(bytearray(fresh_doc))
                    except Exception as ex:
                        messagebox.showerror("Reload failed", str(ex),
                                             parent=sd)
                        return
                    target = None
                    for s in extract_world_signs(fresh_nodes):
                        if s.get("text") == cur or s.get("pos") == payload.get("pos"):
                            target = s["text_node"]
                            if s.get("text") == cur:
                                break
                    if target is None:
                        messagebox.showerror(
                            "Not found",
                            "Could not re-locate the sign.", parent=sd)
                        return
                    if target.get("type") == 0x05:
                        old = target.get("value") or b""
                        enc = new.encode("utf-8")
                        if len(enc) > len(old):
                            messagebox.showerror(
                                "Too long",
                                "Field holds %d bytes; text needs %d."
                                % (len(old), len(enc)), parent=sd)
                            return
                        new_val = enc + b"\x00" * (len(old) - len(enc))
                        ok = self.commit_bson_edit(
                            e, fresh_doc, fresh_kind, target, new_val)
                    else:
                        ok = self.commit_bson_edit(
                            e, fresh_doc, fresh_kind, target, new)
                    if ok:
                        payload["text"] = new
                        sd.destroy()
                        tip.set("Saved sign text.")

                ttk.Button(sd, text="Save", command=apply).pack(pady=8)
            elif kind in ("npc", "other"):
                # Copy template CRC + coords + optional "add to dictionary"
                payload = h.get("payload") or {}
                tmpl = payload.get("template")
                # Prefer full (x,y,z) from payload; fall back to hit x/z
                pos = payload.get("pos")
                if pos is not None and len(pos) >= 3:
                    try:
                        px, py, pz = float(pos[0]), float(pos[1]), float(pos[2])
                    except (TypeError, ValueError):
                        px = float(h.get("x", 0))
                        py = 0.0
                        pz = float(h.get("z", 0))
                else:
                    px = float(h.get("x", 0))
                    py = 0.0
                    pz = float(h.get("z", 0))
                if tmpl is not None:
                    tcrc = int(tmpl) & 0xFFFFFFFF
                    nname = (_entity_display_name(
                        payload.get("entity") or h.get("entity"), tmpl)
                        or template_label(tcrc) or "")
                    # e.g. 0x092AA07C<TAB>153788540 Portal Activated Volcano01 (25.5 59.0 71.5)
                    text = "0x%08X\t%d %s (%.1f %.1f %.1f)" % (
                        tcrc, tcrc, nname, px, py, pz)
                    try:
                        dlg.clipboard_clear()
                        dlg.clipboard_append(text)
                        dlg.update_idletasks()
                    except Exception:
                        pass
                    known = npc_name_for_template(tcrc)
                    if known and not known.startswith("0x"):
                        tip.set("Copied %s" % text)
                    else:
                        tip.set("Copied %s — opening name dialog…" % text)
                        # Prompt to name unknown CRC → pk_templates.json
                        def _ask():
                            self.open_template_editor(
                                preset_crc=tcrc, preset_name="")
                        dlg.after(50, _ask)
                else:
                    text = "%s (%.1f %.1f %.1f)" % (
                        h.get("label") or "?", px, py, pz)
                    try:
                        dlg.clipboard_clear()
                        dlg.clipboard_append(text)
                        dlg.update_idletasks()
                        tip.set("Copied label")
                    except Exception:
                        tip.set(text)
            elif kind == "pad":
                messagebox.showinfo(
                    "Landing pad",
                    h["label"] + "\n\nThis is the player spawn / landing pad.",
                    parent=dlg)

        def on_right_click(evt):
            open_hit(find_nearest(evt))

        def on_double(evt):
            open_hit(find_nearest(evt))

        # A heavy world's redraw() can create thousands of prop markers
        # plus up to 25000 terrain cells - real, single Tkinter canvas
        # items each. Calling it on every raw mouse-wheel tick or every
        # paint-drag motion event (as before) made zooming/painting a
        # heavily-propped world freeze for seconds per gesture, since a
        # normal scroll or drag fires many of those events per second.
        # This coalesces a burst into at most one redraw every
        # _REDRAW_MIN_MS, with a guaranteed trailing call so the final
        # state is always fully, correctly redrawn once the burst ends.
        _REDRAW_MIN_MS = 60
        state["_redraw_last_ts"] = 0.0
        state["_redraw_pending_id"] = None

        def throttled_redraw():
            pending = state.get("_redraw_pending_id")
            if pending is not None:
                try:
                    canvas.after_cancel(pending)
                except Exception:
                    pass
                state["_redraw_pending_id"] = None
            now = time.monotonic() * 1000
            elapsed = now - state.get("_redraw_last_ts", 0.0)
            if elapsed >= _REDRAW_MIN_MS:
                state["_redraw_last_ts"] = now
                redraw()
                return
            def _fire():
                state["_redraw_pending_id"] = None
                state["_redraw_last_ts"] = time.monotonic() * 1000
                redraw()
            state["_redraw_pending_id"] = canvas.after(
                max(int(_REDRAW_MIN_MS - elapsed), 1), _fire)

        # Zoom on mouse wheel (Windows / Linux / macOS)
        def on_zoom(evt):
            # delta: Windows uses evt.delta (120 steps); Linux Button-4/5
            if hasattr(evt, "delta") and evt.delta:
                factor = 1.15 if evt.delta > 0 else (1 / 1.15)
            elif getattr(evt, "num", None) == 4:
                factor = 1.15
            elif getattr(evt, "num", None) == 5:
                factor = 1 / 1.15
            else:
                return
            old = state["zoom"]
            new = max(0.25, min(12.0, old * factor))
            if abs(new - old) < 1e-6:
                return
            # Zoom around cursor
            cx = canvas.canvasx(evt.x)
            cy = canvas.canvasy(evt.y)
            # World point under cursor before zoom
            # Invert world_to_canvas at old zoom
            pw_old = base_w * old
            ph_old = base_h * old
            m_old = margin * max(1.0, old * 0.5)
            wx = min_x + (cx - m_old) / max(pw_old, 1e-6) * world_w
            wz = max_z - (cy - m_old) / max(ph_old, 1e-6) * world_h
            state["zoom"] = new
            # Recentering math only needs the NEW zoom's geometry, which is
            # a pure function of state - it doesn't actually need redraw()
            # to have run yet. Computing it directly (instead of reading
            # canvas.cget("scrollregion"), which only updates once redraw()
            # runs) is what lets the expensive redraw itself be deferred
            # below without breaking "zoom stays centered on the cursor".
            pw_new = base_w * new
            ph_new = base_h * new
            m_new = margin * max(1.0, new * 0.5)
            tw = max(pw_new + 2 * m_new, 1.0)
            th = max(ph_new + 2 * m_new, 1.0)
            nx, ny = world_to_canvas(wx, wz, zoom=new)
            left = nx - evt.x
            top = ny - evt.y
            canvas.xview_moveto(max(0, min(1, left / tw)))
            canvas.yview_moveto(max(0, min(1, top / th)))
            throttled_redraw()

        def on_press(evt):
            mode = paint_mode.get()
            shift = bool(getattr(evt, "state", 0) & 0x0001)
            # Middle-button or Shift+LMB always pans; Paint/Fill use LMB
            is_pan = (mode == "pan" or shift
                      or getattr(evt, "num", 1) == 2
                      or (getattr(evt, "state", 0) & 0x0200))  # Button2 mask
            if mode in ("paint", "fill") and not shift:
                wx, wz = canvas_to_world(evt)
                ix, iz = int(round(wx)), int(round(wz))
                bid = _selected_block_id()
                if mode == "fill":
                    _flood_fill(ix, iz, bid)
                    _commit_paint_pending()
                    redraw()
                    state["drag"] = None
                    return
                # paint stroke start
                _queue_paint_cell(ix, iz, bid)
                state["drag"] = ("paint", ix, iz)
                redraw()
                return
            # Pan
            sr = canvas.cget("scrollregion").split()
            try:
                x0, y0, x1, y1 = map(float, sr)
                tw = max(x1 - x0, 1.0)
                th = max(y1 - y0, 1.0)
            except Exception:
                tw, th = 1.0, 1.0
            state["drag"] = (
                "pan",
                evt.x, evt.y,
                canvas.xview()[0], canvas.yview()[0],
                tw, th,
            )

        def on_drag(evt):
            if not state["drag"]:
                return
            if state["drag"][0] == "paint":
                wx, wz = canvas_to_world(evt)
                ix, iz = int(round(wx)), int(round(wz))
                if (ix, iz) == (state["drag"][1], state["drag"][2]):
                    return
                state["drag"] = ("paint", ix, iz)
                bid = _selected_block_id()
                _queue_paint_cell(ix, iz, bid)
                # <B1-Motion> fires on every pixel of mouse movement during
                # the drag - throttled here (unlike on_press/on_release's
                # single discrete redraw() calls) since this is the actual
                # rapid-fire hotspot on a heavily-propped world.
                throttled_redraw()
                return
            if state["drag"][0] != "pan":
                return
            _tag, lx, ly, xv0, yv0, tw, th = state["drag"]
            dx = evt.x - lx
            dy = evt.y - ly
            canvas.xview_moveto(max(0.0, min(1.0, xv0 - dx / tw)))
            canvas.yview_moveto(max(0.0, min(1.0, yv0 - dy / th)))

        def on_release(evt):
            if state.get("drag") and state["drag"][0] == "paint":
                _commit_paint_pending()
                redraw()
            state["drag"] = None

        canvas.bind("<Motion>", on_motion)
        canvas.bind("<Button-3>", on_right_click)          # right-click
        canvas.bind("<Double-Button-1>", on_double)        # double left
        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)
        # Middle-button pan even in paint mode
        def on_mid_press(evt):
            paint_mode.set("pan") if False else None
            sr = canvas.cget("scrollregion").split()
            try:
                x0, y0, x1, y1 = map(float, sr)
                tw = max(x1 - x0, 1.0)
                th = max(y1 - y0, 1.0)
            except Exception:
                tw, th = 1.0, 1.0
            state["drag"] = (
                "pan", evt.x, evt.y,
                canvas.xview()[0], canvas.yview()[0], tw, th,
            )
        def on_mid_drag(evt):
            on_drag(evt)
        def on_mid_release(evt):
            state["drag"] = None
        canvas.bind("<ButtonPress-2>", on_mid_press)
        canvas.bind("<B2-Motion>", on_mid_drag)
        canvas.bind("<ButtonRelease-2>", on_mid_release)
        # Zoom
        canvas.bind("<MouseWheel>", on_zoom)               # Windows
        canvas.bind("<Button-4>", on_zoom)                 # Linux up
        canvas.bind("<Button-5>", on_zoom)                 # Linux down
        # Also bind on dialog so wheel works when focus is odd
        dlg.bind("<MouseWheel>", on_zoom)

        bf = ttk.Frame(dlg)
        bf.pack(fill="x", padx=8, pady=4)

        def zoom_btn(factor):
            state["zoom"] = max(0.25, min(12.0, state["zoom"] * factor))
            redraw()

        ttk.Button(bf, text="Zoom −", command=lambda: zoom_btn(1 / 1.25))\
            .pack(side="left")
        ttk.Button(bf, text="Zoom +", command=lambda: zoom_btn(1.25))\
            .pack(side="left", padx=4)
        ttk.Button(bf, text="Reset 100%",
                   command=lambda: (state.update(zoom=1.0), redraw()))\
            .pack(side="left", padx=4)
        ttk.Button(bf, text="Close", command=dlg.destroy).pack(side="right")

        redraw()
        lp = getattr(self, "_map_last_opened_pos", None)
        if lp is not None:
            try:
                center_on_world(lp[0], lp[1])
            except Exception:
                pass

    def open_world_3d_preview(self):
        """Orbitable 3D preview — terrain voxels + entity markers.

        Shows BKCK blocks as coloured cubes (island shape) and props /
        bosses / pads / chests as scatter markers so sparse creative
        worlds still read as a layout. View only — no edit.
        """
        path, info = self._resolve_world_path()
        if not path:
            messagebox.showinfo(
                "No world",
                "Select a world file first (Worlds tab or filter → Worlds).")
            return
        if not self._ensure_dict():
            return
        try:
            from matplotlib.backends.backend_tkagg import (
                FigureCanvasTkAgg, NavigationToolbar2Tk)
            from matplotlib.figure import Figure
            from mpl_toolkits.mplot3d import Axes3D  # noqa: F401
        except ImportError as ex:
            messagebox.showerror(
                "3D preview",
                "Need matplotlib for 3D preview.\n\n"
                "Install with:\n  pip install matplotlib\n\n"
                "(%s)" % ex)
            return

        def _hex_to_rgb(h, alpha=1.0):
            h = (h or "#888888").lstrip("#")
            if len(h) != 6:
                return (0.5, 0.5, 0.5, alpha)
            rgb = tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
            return rgb + (alpha,)

        try:
            scanned = list(self._scan_world_bkck(path))
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        # --- voxels ---
        terrain_chunks = {}
        pad_entity_pos = None
        entity_pts = []  # (x,y,z, kind, label, tcrc)
        # kind: boss | pad | chest | npc | enemy | block | prop
        for e, doc, kind, nodes, _c in scanned:
            for vx in extract_bkck_voxels(nodes, e.get("id")):
                cid = int(vx["chunk_id"])
                cells = []
                for i, b in vx["non_zero"]:
                    if b == 0:
                        continue
                    lx, ly, lz = voxel_index_xyz(i)
                    cells.append((lx, ly, lz, b))
                if cells:
                    terrain_chunks[cid] = cells
            # entities (props / bosses / pads) — these define shape when
            # voxels are almost empty (stripped creative / entity merges)
            for o in extract_world_all_templates(nodes):
                pos = o.get("pos")
                tmpl = o.get("template")
                if not pos or tmpl is None:
                    continue
                tcrc = int(tmpl) & 0xFFFFFFFF
                lab = template_label(tcrc) or ""
                low = lab.lower()
                if tcrc in landing_pad_template_crcs() or "landing" in low:
                    ekind = "pad"
                    if pad_entity_pos is None:
                        pad_entity_pos = pos
                elif any(k in low for k in (
                        "boss", "spawner", "spawning", "damage zone",
                        "loot marker", "dragon_egg", "worm")):
                    ekind = "boss"
                elif tcrc in BLOCK_PROP_COLORS or any(
                        k in low for k in (
                            "block", "stone", "brick", "dirt", "sunstone",
                            "moon stone", "crystal", "ore")):
                    ekind = "block"
                elif _is_enemy_map_marker(tcrc, o, lab):
                    ekind = "enemy"
                elif any(k in low for k in ("chest", "crate", "barrel")):
                    ekind = "chest"
                elif any(k in low for k in ("npc", "trader", "merchant")):
                    ekind = "npc"
                else:
                    ekind = "prop"
                entity_pts.append((
                    float(pos[0]), float(pos[1]), float(pos[2]),
                    ekind, lab, tcrc))

        # inventories as chests if template pass missed them
        try:
            for e, doc, kind, nodes, _c in scanned:
                for ch in extract_world_chests(nodes):
                    pos = ch.get("pos")
                    if not pos:
                        continue
                    entity_pts.append((
                        float(pos[0]), float(pos[1]), float(pos[2]),
                        "chest", "chest", 0))
        except Exception:
            pass

        if not terrain_chunks and not entity_pts:
            messagebox.showinfo(
                "3D preview",
                "No solid voxels or entities found in this world.")
            return

        int_ids = list(terrain_chunks.keys())
        sparse = chunk_ids_are_sparse_bitfield(int_ids) if int_ids else True
        try:
            for e in load_container(path).entries:
                if e.get("tag") == b"USHD":
                    sparse = True
                    break
        except Exception:
            pass
        grid_fn = (chunk_id_to_grid_bitfield if sparse
                   else chunk_id_to_grid_linear)
        swap_axes = not sparse
        origins = {}
        for cid in int_ids:
            gx, gz = grid_fn(cid)
            origins[cid] = (float(gx * 32), float(gz * 32))

        # Snap voxel origins toward landing-pad entity when possible
        # (same idea as the 2D map — creative chunk ids alone mis-align).
        if pad_entity_pos is not None and origins and terrain_chunks:
            best = None
            for cid, cells in terrain_chunks.items():
                pads = [(lx, ly, lz) for lx, ly, lz, b in cells if b == 251]
                if len(pads) < 4:
                    continue
                ox, oz = origins[cid]
                xs, zs = [], []
                for lx, ly, lz in pads:
                    wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                    xs.append(wx + 0.5)
                    zs.append(wz + 0.5)
                cx, cz = sum(xs) / len(xs), sum(zs) / len(zs)
                dist = ((cx - pad_entity_pos[0]) ** 2 +
                        (cz - pad_entity_pos[2]) ** 2) ** 0.5
                if best is None or dist < best[0]:
                    best = (dist, cx, cz)
            if best is not None and best[0] < 48.0:
                dx = pad_entity_pos[0] - best[1]
                dz = pad_entity_pos[2] - best[2]
                if abs(dx) < 64 and abs(dz) < 64:
                    for cid in list(origins.keys()):
                        ox, oz = origins[cid]
                        origins[cid] = (ox + dx, oz + dz)

        cells_world = {}
        for cid, cells in terrain_chunks.items():
            ox, oz = origins.get(cid, (0.0, 0.0))
            # Vertical layer: high bits of chunk id stack 32-tall slabs.
            y_base = (int(cid) >> 6) * 32
            for lx, ly, lz, b in cells:
                wx, wz = local_to_world_xz(ox, oz, lx, lz, swap_axes)
                key = (int(round(wx)), int(ly) + y_base, int(round(wz)))
                cells_world[key] = b

        n_vox = len(cells_world)
        # Sparse creative: block props as pseudo-voxels (sunstone platforms)
        if n_vox < 200:
            for x, y, z, k, _l, _t in entity_pts:
                if k != "block":
                    continue
                key = (int(round(x)), int(round(y)), int(round(z)))
                cells_world.setdefault(key, 37)  # ruinstone stand-in

        # Exterior shell only (keeps underside / overhangs, drops interior fill)
        if cells_world:
            solid = set(cells_world.keys())
            shell = {}
            for (x, y, z), b in cells_world.items():
                if ((x + 1, y, z) not in solid or (x - 1, y, z) not in solid or
                        (x, y + 1, z) not in solid or (x, y - 1, z) not in solid or
                        (x, y, z + 1) not in solid or (x, y, z - 1) not in solid):
                    shell[(x, y, z)] = b
            cells_world = shell

        n_vox = len(cells_world)
        # Spatial grid subsample (list-stride made visible stripes when zoomed)
        MAX_POINTS = 14000
        if n_vox > MAX_POINTS:
            # bucket into ~grid cells so close-ups stay coherent
            import math as _m
            xs = [k[0] for k in cells_world]
            zs = [k[2] for k in cells_world]
            span = max(max(xs) - min(xs), max(zs) - min(zs), 1)
            # aim ~sqrt(MAX_POINTS) cells on the long axis
            cell = max(1, int(_m.ceil(span / _m.sqrt(MAX_POINTS))))
            buckets = {}
            for (x, y, z), b in cells_world.items():
                key = (x // cell, y // max(1, cell // 2), z // cell)
                # keep highest block in bucket (roof) + one lower for underside
                prev = buckets.get(key)
                if prev is None or y > prev[0][1]:
                    buckets[key] = ((x, y, z), b)
                elif y < prev[0][1] and (key + ("lo",)) not in buckets:
                    buckets[key + ("lo",)] = ((x, y, z), b)
            cells_world = {pos: b for pos, b in buckets.values()}
            n_vox = len(cells_world)

        # Bounds from voxels + important entities only (boss/pad/chest/npc)
        important = [p for p in entity_pts if p[3] in (
            "boss", "pad", "chest", "npc", "enemy")]
        xs = [k[0] for k in cells_world] + [p[0] for p in important]
        ys = [k[1] for k in cells_world] + [p[1] for p in important]
        zs = [k[2] for k in cells_world] + [p[2] for p in important]
        if not xs:
            xs = [p[0] for p in entity_pts]
            ys = [p[1] for p in entity_pts]
            zs = [p[2] for p in entity_pts]
        min_x, max_x = int(min(xs) - 0.5), int(max(xs) + 0.5)
        min_y, max_y = int(min(ys) - 0.5), int(max(ys) + 0.5)
        min_z, max_z = int(min(zs) - 0.5), int(max(zs) + 0.5)

        # Top block IDs (helps fix wrong color maps)
        try:
            from collections import Counter as _Ctr
            _top = _Ctr(cells_world.values()).most_common(5)
            _top_s = ", ".join(
                "%d:%s" % (i, KNOWN_VOXEL_BLOCKS.get(i, "?")[:12])
                for i, _n in _top)
        except Exception:
            _top_s = ""
        # Top block ids (helps fix wrong colour → wrong id mapping)
        _top = {}
        for _b in cells_world.values():
            _top[_b] = _top.get(_b, 0) + 1
        _top_s = ", ".join(
            "%d×%s" % (c, KNOWN_VOXEL_BLOCKS.get(i, "#%d" % i))
            for i, c in sorted(_top.items(), key=lambda kv: -kv[1])[:5]
        ) if _top else "—"
        subtitle = "%d shell voxels · %d entities · top: %s" % (
            n_vox, len(entity_pts), _top_s)
        if _top_s:
            subtitle += " · ids " + _top_s

        dlg = tk.Toplevel(self)
        wname = resolve_world_display_name(
            info,
            universe_meta=getattr(self, "_universe_meta", {}),
            dctx=self.dctx,
            save_rows=getattr(self, "_all_saves", None),
        ) if info else os.path.basename(path)
        dlg.title("3D preview — %s" % wname)
        dlg.geometry("1000x760")
        dlg.minsize(640, 480)

        top = ttk.Frame(dlg)
        top.pack(fill="x", padx=8, pady=4)
        ttk.Label(
            top,
            text="Orbit: left-drag · Zoom: scroll · Pan: right-drag  |  %s"
            % subtitle,
        ).pack(side="left")
        ttk.Button(top, text="Close", command=dlg.destroy).pack(side="right")

        legend = ttk.Frame(dlg)
        legend.pack(fill="x", padx=8)
        ttk.Label(
            legend,
            text="terrain (shell) · boss · pad · enemy — underside kept",
            foreground="#888",
        ).pack(side="left")

        fig = Figure(figsize=(9.5, 7.0), dpi=100)
        ax = fig.add_subplot(111, projection="3d")
        ax.set_facecolor("#1a1a22")
        fig.patch.set_facecolor("#1a1a22")

        # Fast path: scatter coloured points (ax.voxels is far too slow)
        if cells_world:
            # Group by colour for fewer draw calls
            by_col = {}
            for (wx, wy, wz), b in cells_world.items():
                col = BLOCK_COLORS.get(b, "#3E484B")
                by_col.setdefault(col, []).append((wx, wy, wz))
            # Marker size scales with density so zoom-in is less hollow
            ms = max(6, min(28, int(18000 / max(n_vox, 1))))
            for col, pts in by_col.items():
                ax.scatter(
                    [p[0] for p in pts],
                    [p[2] for p in pts],
                    [p[1] for p in pts],
                    c=col, marker="s", s=ms, alpha=0.95,
                    depthshade=False, linewidths=0, edgecolors="none")

        # Entity markers — only gameplay-relevant (props already in terrain shell)
        kind_style = {
            "boss":  ("o", "#FF4444", 40, 1.0),
            "pad":   ("D", "#FFD24A", 32, 1.0),
            "chest": ("s", "#4A90D9", 18, 0.9),
            "npc":   ("^", "#E67E22", 20, 0.9),
            "enemy": ("o", "#C0392B", 18, 0.85),
        }
        by_kind = {}
        for pt in entity_pts:
            if pt[3] not in kind_style:
                continue  # skip prop/block noise that floated above terrain
            by_kind.setdefault(pt[3], []).append(pt)

        for ekind, pts in by_kind.items():
            if not pts:
                continue
            marker, color, size, alpha = kind_style[ekind]
            ax.scatter(
                [p[0] for p in pts],
                [p[2] for p in pts],
                [p[1] for p in pts],
                c=color, marker=marker, s=size, alpha=alpha,
                depthshade=True, linewidths=0.4, edgecolors="#111",
                label=ekind)

        ax.set_xlabel("X", color="#aaa")
        ax.set_ylabel("Z", color="#aaa")
        ax.set_zlabel("Y (up)", color="#aaa")
        ax.tick_params(colors="#888")
        try:
            ax.xaxis.pane.set_facecolor((0.08, 0.08, 0.12, 1.0))
            ax.yaxis.pane.set_facecolor((0.08, 0.08, 0.12, 1.0))
            ax.zaxis.pane.set_facecolor((0.08, 0.08, 0.12, 1.0))
            ax.xaxis.pane.set_edgecolor("#333")
            ax.yaxis.pane.set_edgecolor("#333")
            ax.zaxis.pane.set_edgecolor("#333")
        except Exception:
            pass

        # Aspect from full bounds (entities + voxels)
        span_x = max(max_x - min_x, 1)
        span_y = max(max_y - min_y, 1)
        span_z = max(max_z - min_z, 1)
        try:
            ax.set_box_aspect((span_x, span_z, span_y))
        except Exception:
            pass
        try:
            ax.set_xlim(min_x - 1, max_x + 1)
            ax.set_ylim(min_z - 1, max_z + 1)
            ax.set_zlim(min_y - 1, max_y + 1)
        except Exception:
            pass
        ax.view_init(elev=28, azim=-55)
        try:
            ax.legend(
                loc="upper left", fontsize=7, framealpha=0.3,
                labelcolor="#ccc", facecolor="#222")
        except Exception:
            pass
        fig.tight_layout()

        canvas_frame = ttk.Frame(dlg)
        canvas_frame.pack(fill="both", expand=True, padx=4, pady=4)
        canvas = FigureCanvasTkAgg(fig, master=canvas_frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill="both", expand=True)
        toolbar = NavigationToolbar2Tk(canvas, canvas_frame)
        toolbar.update()

        self.log(
            "3D preview: %d voxels, %d entities, %d chunk(s) — %s"
            % (n_vox, len(entity_pts), len(terrain_chunks),
               os.path.basename(path)))

    def _autoload_characters(self):
        """Populate the Characters tab on startup without a button press."""
        try:
            # Only auto-load when the tree is still empty so we don't
            # stomp a selection the user already made.
            if self.tree.get_children():
                return
            dictpath = self.dictfile_path.get()
            if not dictpath or not os.path.isfile(dictpath):
                # Dict not ready yet — try again shortly (auto-extract
                # may still be finishing). Don't pop an error dialog.
                self.after(800, self._autoload_characters)
                return
            if self.dctx is None:
                # Quietly prepare the dict without the error dialog path
                if not self._ensure_dict():
                    return
            self.load_characters()
        except Exception as ex:
            self.log("Auto-load characters skipped: %s" % ex)

    def load_characters(self):
        path = self.savefile_path.get()
        # If current selection is not a character file (e.g. universe/world
        # still selected after browsing those tabs), auto-switch to the
        # local 0100000000000000 character file when we can find it.
        info = parse_save_filename(path) if path else {"type": "unknown"}
        if not path or not os.path.isfile(path) or info["type"] not in (
                "character", "character_backup"):
            found = None
            # Prefer same directory as current selection, then any known root
            roots = []
            if path:
                roots.append(os.path.dirname(path))
            for _label, root in candidate_roots():
                if root not in roots:
                    roots.append(root)
            for root in roots:
                for name in ("0100000000000000", "0200000000000000"):
                    cand = os.path.join(root, name)
                    if os.path.isfile(cand):
                        found = cand
                        break
                if found:
                    break
            if not found:
                # Last resort: scan already-discovered saves
                for _l, _r, _f, full, i, _m in getattr(self, "_all_saves", []):
                    if i["type"] == "character":
                        found = full
                        break
                    if found is None and i["type"] == "character_backup":
                        found = full
            if not found:
                messagebox.showerror(
                    "No character file",
                    "Could not find 0100000000000000.\n\n"
                    "Select it under Show → Characters, then Load selected.")
                return
            path = found
            self.savefile_path.set(path)
            self._update_file_info_label()
            self.log("Auto-selected character file: %s" % path)
            info = parse_save_filename(path)
        if not self._ensure_dict():
            return

        try:
            self.container = load_container(path)
        except Exception as exc:
            messagebox.showerror("Save file error", str(exc))
            return

        hdr_ok, dat_ok = self.container.verify()
        self.log("Loaded %s - %d entries, header CRC %s, data CRC %s"
                  % (path, self.container.count,
                     "valid" if hdr_ok else "MISMATCH",
                     "valid" if dat_ok else "MISMATCH"))

        # Warn if this file has fewer characters than last time. A save
        # silently dropping from 6 entries to 1 is the single most
        # important thing to notice, and it is easy to miss in a log line
        # - valid CRCs say the file is well-formed, not that it is
        # intact.
        self._warn_if_shrunk(path, self.container.count)

        for row in self.tree.get_children():
            self.tree.delete(row)
        self.entries_by_row = {}

        # Collect first, then sort by the character's own slotId. The
        # container's entry order is storage order and does not match the
        # order the game shows characters in.
        rows = []
        for e, doc, kind, err in iter_docs(self.container, self.dctx):
            tag = e.get("tag")
            tag_s = tag.decode("ascii", "replace") if isinstance(tag, bytes) else str(tag)
            if err:
                rows.append((None, e, None, None, None, None,
                             "(failed: %s)" % err))
                self.log("  entry %d tag=%s ERROR: %s" % (e["index"], tag_s, err))
                continue
            if kind == "need-dict":
                rows.append((None, e, None, None, None, None,
                             "(zstd, dictionary problem)"))
                continue
            if doc is None:
                rows.append((None, e, None, None, None, None,
                             "(unrecognised payload, tag=%s)" % tag_s))
                self.log("  entry %d tag=%s unrecognised payload head=%s"
                         % (e["index"], tag_s,
                            self.container.chunk(e)[:8].hex()))
                continue
            slot = character_slot_id(doc)
            fields = find_name_fields(doc)
            if not fields:
                # Debug: show what we *did* find so "no name field" is actionable
                preview = []
                for m in re.finditer(rb"[\x20-\x7e]{4,32}", doc[:800]):
                    preview.append(m.group().decode("ascii", "replace"))
                    if len(preview) >= 6:
                        break
                hint = ", ".join(preview) if preview else "no ascii strings"
                rows.append((slot, e, doc, kind, None, None,
                             "(no name field; tag=%s; %s)" % (tag_s, hint[:60])))
                self.log("  entry %d tag=%s size=%d kind=%s — no \\x05name\\x00 field"
                         % (e["index"], tag_s, e["size"], kind))
                continue
            for off, length, text in fields:
                rows.append((slot, e, doc, kind, off, length, text))
                self.log("  entry %d tag=%s slot=%s name=%r"
                         % (e["index"], tag_s, slot, text))

        # Unknown slot sinks to the bottom rather than pretending to be 0.
        rows.sort(key=lambda r: (r[0] is None,
                                 r[0] if r[0] is not None else 0,
                                 r[1]["index"]))

        # File mtime for the character container (shared across slots).
        char_mod_s = ""
        try:
            char_mod_s = datetime.fromtimestamp(
                os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M")
        except (OSError, ValueError, OverflowError, TypeError):
            char_mod_s = ""

        for slot, e, doc, kind, off, length, text in rows:
            # Prefer lastPlayedTime from the save when present (unix-ish
            # seconds or ms); fall back to the container file mtime.
            mod_s = char_mod_s
            if doc:
                try:
                    nodes_tmp, _ = bson_parse(doc)
                    for n in _walk(nodes_tmp):
                        if n.get("key") == "lastPlayedTime" and \
                                n.get("children") is None and \
                                n.get("value") is not None:
                            v = int(n["value"])
                            # Heuristic: ms vs seconds
                            if v > 10**12:
                                v = v // 1000
                            if 946684800 <= v <= 4102444800:  # 2000..2100
                                mod_s = datetime.fromtimestamp(v).strftime(
                                    "%Y-%m-%d %H:%M")
                            break
                except Exception:
                    pass
            cls_name = ""
            if doc:
                try:
                    cls_name = character_class_name(bson_parse(doc)[0]) or ""
                except Exception:
                    cls_name = ""
            row = self.tree.insert(
                "", "end",
                values=("" if slot is None else slot, cls_name, text,
                        e["index"], e["size"], mod_s))
            if off is not None:
                self.entries_by_row[row] = (e, doc, kind, off, length)

        n_ok = sum(1 for r in rows if r[4] is not None)
        self.log("Characters listed: %d (of %d container entr(y/ies))"
                 % (n_ok, self.container.count))
        if self.container.count <= 1:
            backups = self._find_char_backup(path)
            if backups:
                self.log(
                    "Only %d character entr(y/ies) in this file. "
                    "If you expected more, click 'Restore character backup' "
                    "(found: %s)."
                    % (self.container.count,
                       ", ".join(l for l, _p in backups)))
            else:
                self.log(
                    "Only %d character entr(y/ies) in this file. "
                    "No 0200000000000000 / .bak found to restore from."
                    % self.container.count)

    # -- generic field editor ----------------------------------------------

    def doc_for_entry_id(self, entry_id):
        """Re-read one entry from the currently loaded container.

        Used by the field editor to refresh itself after a write without
        closing. Returns (entry, doc, kind, nodes) or None.
        """
        for e, doc, kind, err in iter_docs(self.container, self.dctx):
            if e["id"] != entry_id or doc is None:
                continue
            try:
                nodes, _ = bson_parse(doc)
            except Exception:
                return None
            return e, doc, kind, nodes
        return None

    def write_container(self, target_id, payload, verify_fn=None,
                        verify_label="edit", path=None):
        """Single, shared write path for every mutation that replaces
        exactly one entry's payload in the currently loaded container
        (which is every mutation this tool makes - rename, stat edit,
        stat insert, equip, bag add/remove all touch one CHAR entry).

        Handles, uniformly, for every caller:
          - rolling backup before every write (.bak = state before this
            edit; .bak.1 … .bak.4 keep the previous few)
          - an ATOMIC write: the full buffer is built in memory first,
            then written to a temp file in the same folder and swapped
            into place with os.replace(), which is atomic on both
            Windows and POSIX. This closes the (small but nonzero)
            window where a crash or power loss mid-write could leave a
            half-written, corrupt save on disk.
          - CRC round-trip verification (header + data) against what
            was actually written back out of memory
          - an optional content-level check via verify_fn(check), for
            confirming the specific value/name/field this edit was
            supposed to change actually reads back correctly - not just
            that the container's checksums are internally consistent

        verify_fn receives the freshly re-parsed Container and should
        return True/False. If it raises, that counts as verification
        failure rather than propagating (a bug in a verify check should
        never look like a corrupted save).

        Returns (ok, check) where check is the Container reflecting
        what's now on disk (only meaningful data on success — callers
        should still treat a False ok as "don't trust this further").
        On success self.container is updated to check.
        """
        path = path or self.savefile_path.get()
        if not path:
            messagebox.showerror(
                "No file",
                "No save path set — cannot write.")
            return False, None
        # Safety: never write a CHAR payload into a universe/world file
        info = parse_save_filename(path)
        if info.get("type") not in ("character", "character_backup", None):
            # Allow if container actually holds matching entry tag CHAR
            pass
        if self.container is None:
            messagebox.showerror("No container", "Nothing loaded to write.")
            return False, None
        target_tag = None
        for entry in self.container.entries:
            if entry["id"] == target_id:
                target_tag = entry.get("tag")
                break
        ftype = info.get("type")
        if target_tag == b"CHAR" and ftype not in (
                "character", "character_backup"):
            messagebox.showerror(
                "Wrong file",
                "Refusing to write character data into:\n%s\n\n"
                "This is a %s file. Load 0100000000000000 (Characters) "
                "first, then open Character Editor again."
                % (path, ftype or "non-character"))
            self.log(
                "BLOCKED write: CHAR payload into %s (%s)"
                % (path, ftype))
            return False, None
        new_entries = []
        for entry in self.container.entries:
            chunk = self.container.chunk(entry)
            new_entries.append(
                (entry["id"], entry["tag"],
                 payload if entry["id"] == target_id else chunk))
        out = rebuild_container(new_entries)

        # Rolling backups: before each write, rotate previous .bak chain
        # then snapshot the current on-disk file as path.bak.
        #   path.bak   = state immediately before this write
        #   path.bak.1 = state before the previous write
        #   … up to .bak.4
        try:
            max_bak = 5
            oldest = path + ".bak.%d" % (max_bak - 1)
            if os.path.exists(oldest):
                try:
                    os.remove(oldest)
                except OSError:
                    pass
            for i in range(max_bak - 1, 1, -1):
                src_b = path + ".bak.%d" % (i - 1)
                dst_b = path + ".bak.%d" % i
                if os.path.exists(src_b):
                    try:
                        os.replace(src_b, dst_b)
                    except OSError:
                        pass
            bak = path + ".bak"
            if os.path.exists(bak):
                try:
                    os.replace(bak, path + ".bak.1")
                except OSError:
                    pass
            shutil.copy2(path, bak)
            self.log("Backup written: %s" % bak)
        except OSError as bex:
            self.log("Backup failed (%s) — write continues" % bex)

        tmp_path = path + ".tmp-%d" % os.getpid()
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(out)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        check = Container(out)
        h_ok, d_ok = check.verify()
        content_ok = True
        if verify_fn is not None:
            try:
                content_ok = bool(verify_fn(check))
            except Exception as vexc:
                self.log("Verification check itself raised: %s" % vexc)
                content_ok = False

        ok = h_ok and d_ok and content_ok
        if ok:
            self.container = check
        else:
            self.log(
                "WARNING: %s wrote but verification failed (header CRC "
                "%s, data CRC %s, content check %s). Restore %s before "
                "running the game." % (verify_label, h_ok, d_ok,
                                        content_ok, bak))
            messagebox.showwarning(
                "Verification failed",
                "The file was written but didn't verify correctly.\n"
                "Restore %s before running the game." % bak)
        return ok, check

    def commit_bson_edits(self, e, doc, kind, edits,
                          verify_label="batch edit"):
        """Apply several (node, new_value) edits to one character's
        document with a single backup/write/verify, instead of one
        full rebuild+write+verify per field.

        A single "max all stacks" click can touch 20+ fields; a single
        write instead of 20 is both faster (one rebuild/CRC/disk write)
        and safer (one CRC check covering the whole batch instead of
        N separate ones each briefly leaving the file at an
        intermediate state).

        Restriction: every field in the batch must round-trip to the
        SAME byte width it started at (true for all the fixed-width
        numeric/bool BSON types - stack counts, item ids, levels,
        coins, and so on). A size-changing edit (e.g. a string getting
        longer or shorter) shifts every offset after it in the buffer,
        which would silently invalidate the other pending edits'
        pre-computed offsets if applied in the same pass. Rather than
        try to track that shift, a size-changing edit here is rejected
        with a clear error - callers should send those through
        commit_bson_edit one at a time instead.
        """
        try:
            buf = bytearray(doc)
            applied = []
            for node, new_value in edits:
                delta = bson_patch(buf, node, new_value)
                if delta != 0:
                    raise ValueError(
                        "batch edit only supports fixed-width fields; "
                        "%r changed size by %d byte(s) - edit it on its "
                        "own instead" % (pretty_path(node["path"]), delta))
                applied.append((node, new_value))

            payload = wrap(bytes(buf), kind, self.cctx)
            target_id = e["id"]

            def verify_fn(check):
                # Verify the actual bytes at the ORIGINAL BSON offsets first.
                # TemplateCRC is fixed-width, so every edited node keeps the
                # same vstart/vend offsets after the write. This avoids relying
                # on BSON path reconstruction, which can be ambiguous for
                # repeated EntityArray paths.
                for ee, ddoc, kkind, eerr in iter_docs(check, self.dctx):
                    if ee["id"] != target_id or ddoc is None:
                        continue
                    for node, new_value in applied:
                        try:
                            expected_bytes = bson_encode_scalar(node, new_value)
                            actual_bytes = ddoc[node["vstart"]:node["vend"]]
                        except Exception as vex:
                            self.log(
                                "VERIFY DEBUG %s: exception at %s: %s" %
                                (verify_label, pretty_path(node["path"]), vex))
                            return False
                        if actual_bytes != expected_bytes:
                            self.log(
                                "VERIFY DEBUG %s: MISMATCH path=%s "
                                "offset=%s:%s expected=%s actual=%s "
                                "expected_value=%r" %
                                (verify_label, pretty_path(node["path"]),
                                 node["vstart"], node["vend"],
                                 expected_bytes.hex(), actual_bytes.hex(),
                                 new_value))
                            return False
                    self.log(
                        "VERIFY DEBUG %s: all %d TemplateCRC byte ranges "
                        "match after write (entry id=%s)." %
                        (verify_label, len(applied), target_id))
                    return True
                self.log(
                    "VERIFY DEBUG %s: target entry id=%s not found after write."
                    % (verify_label, target_id))
                return False

            ok, _check = self.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label=verify_label)
            if ok:
                self.log("%s: %s field(s) set in one write. Verified: "
                         "CRCs valid, all values read back correctly."
                         % (verify_label, len(applied)))
            return ok
        except Exception as exc:
            self.log("ERROR during %s: %s" % (verify_label, exc))
            messagebox.showerror("Edit failed", str(exc))
            return False

    def commit_stat_insert(self, e, doc, kind, parent_node, hexkey, value,
                           label):
        """Write a brand-new stat field, then verify it reads back."""
        try:
            buf = bytearray(doc)
            bson_insert_float(buf, parent_node, hexkey, value)
            # Prove the document is still well-formed before writing.
            fresh_nodes, total = bson_parse(buf)
            if total != len(buf):
                raise ValueError("document length %d != buffer %d after "
                                 "insert" % (total, len(buf)))
            payload = wrap(bytes(buf), kind, self.cctx)
            target_id = e["id"]

            def verify_fn(check):
                for ee, ddoc, _k, _err in iter_docs(check, self.dctx):
                    if ee["id"] != target_id or ddoc is None:
                        continue
                    try:
                        nn, _ = bson_parse(ddoc)
                    except Exception:
                        continue
                    for n in _iter_all(nn):
                        if n["key"] == hexkey:
                            return True
                return False

            ok, _check = self.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label="stat insert")
            if ok:
                self.log("Added %s = %g. Verified: CRCs valid, field reads "
                         "back." % (label, value))
                self.load_characters()
            return ok
        except Exception as exc:
            self.log("ERROR adding stat: %s" % exc)
            messagebox.showerror("Add failed", str(exc))
            return False


    def commit_create_av_block(self, e, doc, kind, component_data_node):
        """Create an empty Impact Component -> AV document from scratch
        and insert it as a new field of ComponentData, for a character
        sparse enough not to have one at all yet (e.g. a level-1
        character that's never triggered any attribute logic - not even
        Health/Mana exist as fields until something touches them).

        Same verified-write path as every other mutation in this tool:
        parse-check before writing, backup + atomic write + CRC verify,
        then confirm the new document actually reads back.
        """
        try:
            buf = bytearray(doc)
            empty_doc = struct.pack("<i", 5) + b"\x00"
            av_field = b"\x03" + b"AV\x00" + empty_doc
            impact_body = av_field + b"\x00"
            impact_doc = struct.pack("<i", 4 + len(impact_body)) + impact_body
            impact_field = b"\x03" + b"Impact Component\x00" + impact_doc

            bson_insert_element(buf, component_data_node, impact_field)
            fresh_nodes, total = bson_parse(buf)
            if total != len(buf):
                raise ValueError("document length %d != buffer %d after "
                                 "insert" % (total, len(buf)))
            payload = wrap(bytes(buf), kind, self.cctx)
            target_id = e["id"]

            def verify_fn(check):
                for ee, ddoc, _k, _err in iter_docs(check, self.dctx):
                    if ee["id"] != target_id or ddoc is None:
                        continue
                    try:
                        nn, _ = bson_parse(ddoc)
                    except Exception:
                        continue
                    for n in _iter_all(nn):
                        if n["key"] == "AV" and n["children"] is not None:
                            return True
                return False

            ok, _check = self.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label="create Impact Component/AV")
            if ok:
                self.log("Created Impact Component/AV block. Verified: "
                         "CRCs valid, document reads back.")
                self.load_characters()
            return ok
        except Exception as exc:
            self.log("ERROR creating AV block: %s" % exc)
            messagebox.showerror("Create failed", str(exc))
            return False


    def install_github_custom_save(self):
        """Download a custom world from the project GitHub.

        This button lives specifically in the Worlds tab, so only the
        "world" entries from GITHUB_CUSTOM_SAVES are offered here -
        universe and character entries in that shared list are for
        their own tabs, not this one.
        """
        world_saves = [
            (label, rel, local) for (label, rel, local) in GITHUB_CUSTOM_SAVES
            if not local.startswith("01") and not local.startswith("03")
        ]
        if not world_saves:
            messagebox.showinfo("None", "No custom worlds listed.")
            return
        dlg = tk.Toplevel(self)
        dlg.title("Install custom world from GitHub")
        dlg.geometry("560x420")

        # Optional: overwrite the currently selected world file (same path)
        # so the custom content appears under the existing island slot.
        # This is the button's main purpose, so it defaults ON whenever
        # a world is selected - pick a world, pick a preset, done.
        replace_var = tk.BooleanVar(value=False)
        sel_world_path = None
        try:
            path, info = self._resolve_world_path()
            if path and os.path.isfile(path):
                sel_world_path = path
        except Exception:
            sel_world_path = None
        if sel_world_path:
            replace_var.set(True)

        ttk.Label(
            dlg,
            text="Downloads from CookiestMonster/Portal-Knights-Save-Editor\n"
                 "World Files. With \"replace currently selected world\" "
                 "checked (the default), this overwrites your selected "
                 "world file directly - a backup is made first.",
            justify="left",
        ).pack(anchor="w", padx=10, pady=8)
        lb = tk.Listbox(dlg, font=("TkDefaultFont", 10), height=14)
        lb.pack(fill="both", expand=True, padx=10, pady=4)
        for label, _rel, local in world_saves:
            lb.insert("end", "%s  →  %s" % (label, local))
        dest_var = tk.StringVar()
        # Default remote folder from known saves
        default_dir = ""
        for _l, root, _f, full, info, _m in getattr(self, "_all_saves", []):
            if info.get("type") in ("world", "universe", "character"):
                default_dir = root
                break
        if not default_dir:
            default_dir = os.path.expanduser("~")
        dest_var.set(default_dir)

        if sel_world_path:
            ttk.Checkbutton(
                dlg,
                text="Replace currently selected world file (%s)"
                     % os.path.basename(sel_world_path),
                variable=replace_var,
            ).pack(anchor="w", padx=10, pady=4)
        else:
            ttk.Label(
                dlg,
                text="No world selected, so this will install to a new "
                     "filename below instead. Select a world in the "
                     "Worlds tab first to replace it directly.",
                foreground="#666", wraplength=520, justify="left",
            ).pack(anchor="w", padx=10, pady=2)

        row = ttk.Frame(dlg)
        row.pack(fill="x", padx=10, pady=4)
        ttk.Label(row, text="Or install to a new filename in:").pack(
            side="left")
        ttk.Entry(row, textvariable=dest_var, width=40).pack(
            side="left", padx=4, fill="x", expand=True)

        def browse():
            d = filedialog.askdirectory(initialdir=dest_var.get())
            if d:
                dest_var.set(d)

        ttk.Button(row, text="Browse…", command=browse).pack(side="left")

        status = ttk.Label(dlg, text="", foreground="#333")
        status.pack(anchor="w", padx=10)

        def do_install():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo("Select", "Pick a custom world.", parent=dlg)
                return
            label, rel, local_name = world_saves[sel[0]]
            dest_dir = dest_var.get().strip()
            if replace_var.get() and sel_world_path:
                dest_path = sel_world_path
            else:
                if not dest_dir or not os.path.isdir(dest_dir):
                    messagebox.showerror(
                        "Folder",
                        "Choose a valid Steam remote folder.", parent=dlg)
                    return
                dest_path = os.path.join(dest_dir, local_name)
            # URL-encode path segments
            from urllib.parse import quote
            url = GITHUB_WORLDS_BASE + quote(rel, safe="")
            status.config(text="Downloading…")
            dlg.update_idletasks()
            try:
                import urllib.request
                req = urllib.request.Request(
                    url, headers={"User-Agent": "pk-save-editor"})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = resp.read()
                if len(data) < 32 or data[:4] != b"KSC1":
                    # Some repo files may be folders or non-KSC1
                    if data[:4] != b"KSC1":
                        messagebox.showerror(
                            "Bad download",
                            "Downloaded data is not a KSC1 save "
                            "(%d bytes, magic %r).\\n"
                            "The GitHub path may be a folder — open the "
                            "repo and confirm the file name."
                            % (len(data), data[:4]),
                            parent=dlg)
                        status.config(text="Failed")
                        return
                if os.path.isfile(dest_path):
                    bak = dest_path + ".bak"
                    # rolling handled elsewhere; simple copy if missing
                    try:
                        if not os.path.exists(bak):
                            shutil.copy2(dest_path, bak)
                        else:
                            shutil.copy2(dest_path, dest_path + ".pre-github")
                    except OSError as ex:
                        self.log("Backup before github install: %s" % ex)
                with open(dest_path, "wb") as fh:
                    fh.write(data)
                self.log(
                    "Installed GitHub custom save %r → %s (%d bytes)"
                    % (label, dest_path, len(data)))
                status.config(text="Installed %s (%d bytes)" % (
                    local_name, len(data)))
                messagebox.showinfo(
                    "Installed",
                    "Wrote:\\n%s\\n\\n%d bytes from GitHub.\\n"
                    "Refresh the Worlds / Universes / Characters list."
                    % (dest_path, len(data)),
                    parent=dlg)
                try:
                    self._all_saves = find_saves()
                    self._apply_save_filter()
                    self.refresh_world_list(quick=True)
                    self.refresh_universe_list(quick=True)
                except Exception:
                    pass
            except Exception as ex:
                status.config(text="Error")
                messagebox.showerror("Download failed", str(ex), parent=dlg)

        ttk.Button(dlg, text="Download & install", command=do_install).pack(
            pady=10)


    def install_github_universe(self):
        """Install 100% Large / Normal Universe into a universe slot 0–3.

        Universe filenames are 03……………N where N is the slot (max slot 3). Asks whether to overwrite an existing file.
        """
        options = [
            (label, rel, local)
            for (label, rel, local) in GITHUB_CUSTOM_SAVES
            if local.startswith("03")
        ]
        if not options:
            messagebox.showinfo("None", "No universe presets listed.")
            return
        dlg = tk.Toplevel(self)
        dlg.title("Install universe from GitHub")
        dlg.geometry("520x360")
        ttk.Label(
            dlg,
            text="Pick a universe preset, then a slot (0–3).\n"
                 "Files are named 030000000000000N — slot cannot be "
                 "remapped by rename.",
            justify="left", wraplength=480,
        ).pack(anchor="w", padx=10, pady=8)
        lb = tk.Listbox(dlg, height=6, font=("TkDefaultFont", 10))
        lb.pack(fill="x", padx=10, pady=4)
        for label, _rel, local in options:
            lb.insert("end", "%s  (%s)" % (label, local))
        lb.selection_set(0)
        row = ttk.Frame(dlg)
        row.pack(fill="x", padx=10, pady=6)
        ttk.Label(row, text="Universe slot (0–3):").pack(side="left")
        slot_var = tk.StringVar(value="0")
        ttk.Combobox(
            row, textvariable=slot_var, width=6, state="readonly",
            values=["0", "1", "2", "3"],
        ).pack(side="left", padx=6)
        dest_var = tk.StringVar()
        default_dir = ""
        for _l, root, _f, full, info, _m in getattr(self, "_all_saves", []):
            if info.get("type") in ("universe", "world", "character"):
                default_dir = root
                break
        if not default_dir:
            default_dir = os.path.expanduser("~")
        dest_var.set(default_dir)
        row2 = ttk.Frame(dlg)
        row2.pack(fill="x", padx=10, pady=4)
        ttk.Label(row2, text="Steam remote folder:").pack(side="left")
        ttk.Entry(row2, textvariable=dest_var, width=40).pack(
            side="left", padx=4, fill="x", expand=True)

        def browse():
            d = filedialog.askdirectory(initialdir=dest_var.get())
            if d:
                dest_var.set(d)

        ttk.Button(row2, text="Browse…", command=browse).pack(side="left")
        status = ttk.Label(dlg, text="", foreground="#333")
        status.pack(anchor="w", padx=10)

        def do_install():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo("Select", "Pick a universe preset.", parent=dlg)
                return
            label, rel, _local = options[sel[0]]
            try:
                slot = int(slot_var.get())
            except ValueError:
                slot = 0
            if not 0 <= slot <= 3:
                messagebox.showerror(
                    "Slot", "Universe slot must be 0–3.",
                    parent=dlg)
                return
            dest_dir = dest_var.get().strip()
            if not dest_dir or not os.path.isdir(dest_dir):
                messagebox.showerror(
                    "Folder", "Choose a valid Steam remote folder.", parent=dlg)
                return
            # 03……………N — last hex digit is the universe slot
            local_name = "030000000000000%d" % slot
            dest_path = os.path.join(dest_dir, local_name)
            if os.path.isfile(dest_path):
                if not messagebox.askyesno(
                        "Overwrite?",
                        "Slot %d already has a universe file:\n%s\n\n"
                        "Overwrite it? A .bak backup will be written first."
                        % (slot, dest_path),
                        parent=dlg):
                    return
            from urllib.parse import quote
            url = GITHUB_WORLDS_BASE + quote(rel, safe="")
            status.config(text="Downloading…")
            dlg.update_idletasks()
            try:
                import urllib.request
                req = urllib.request.Request(
                    url, headers={"User-Agent": "pk-save-editor"})
                with urllib.request.urlopen(req, timeout=180) as resp:
                    data = resp.read()
                if len(data) < 32 or data[:4] != b"KSC1":
                    messagebox.showerror(
                        "Bad download",
                        "Not a KSC1 save (%d bytes, magic %r)."
                        % (len(data), data[:4]),
                        parent=dlg)
                    return
                data = retarget_universe(data, slot)
                if os.path.isfile(dest_path):
                    try:
                        shutil.copy2(dest_path, dest_path + ".bak")
                    except OSError as ex:
                        self.log("Universe install backup: %s" % ex)
                with open(dest_path, "wb") as fh:
                    fh.write(data)
                self.log("Installed universe %r → slot %d (%s, %d bytes)"
                         % (label, slot, dest_path, len(data)))
                messagebox.showinfo(
                    "Installed",
                    "Universe slot %d:\n%s\n\n%d bytes from %s."
                    % (slot, dest_path, len(data), label),
                    parent=dlg)
                try:
                    self._all_saves = find_saves()
                    self.refresh_universe_list(quick=True)
                    self.refresh_world_list(quick=True)
                except Exception:
                    pass
                dlg.destroy()
            except Exception as ex:
                status.config(text="Error")
                messagebox.showerror("Download failed", str(ex), parent=dlg)

        ttk.Button(dlg, text="Download & install", command=do_install).pack(
            pady=10)

    def install_modded_character(self):
        """Install one character from the GitHub multi-slot pack.

        The "01 Modded Characters" file holds all 10 slots. The user picks
        which source character to take and which local slot (0–9) to
        overwrite in their 0100000000000000 file — only that CHAR entry
        is replaced; the rest of their file is left alone.
        """
        # Resolve local character file
        char_path = None
        for _l, root, fname, full, info, _m in getattr(self, "_all_saves", []):
            if info.get("type") == "character" and os.path.isfile(full):
                char_path = full
                break
        if char_path is None:
            # Fall back to first known remote folder
            for _l, root, _f, full, info, _m in getattr(self, "_all_saves", []):
                if info.get("type") in ("universe", "world"):
                    char_path = os.path.join(root, "0100000000000000")
                    break
        if not char_path:
            messagebox.showerror(
                "No character file",
                "Could not find a Steam remote folder with a character "
                "save (0100000000000000). Load / refresh saves first.",
                parent=self)
            return

        from urllib.parse import quote
        rel = "01 Modded Characters"
        url = GITHUB_WORLDS_BASE + quote(rel, safe="")
        status_dlg = tk.Toplevel(self)
        status_dlg.title("Downloading modded characters…")
        status_dlg.geometry("360x80")
        ttk.Label(status_dlg, text="Fetching 01 Modded Characters…").pack(
            padx=12, pady=20)
        status_dlg.update_idletasks()
        try:
            import urllib.request
            req = urllib.request.Request(
                url, headers={"User-Agent": "pk-save-editor"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read()
        except Exception as ex:
            status_dlg.destroy()
            messagebox.showerror("Download failed", str(ex), parent=self)
            return
        try:
            status_dlg.destroy()
        except Exception:
            pass
        if len(data) < 32 or data[:4] != b"KSC1":
            messagebox.showerror(
                "Bad download",
                "Modded characters file is not KSC1 (%d bytes)." % len(data),
                parent=self)
            return

        try:
            src = Container(data)
        except Exception as ex:
            messagebox.showerror("Parse failed", str(ex), parent=self)
            return

        # Catalog source CHAR entries with names (best-effort without dict)
        rows = []  # (entry_id, label, payload)
        for e in src.entries:
            if e.get("tag") != b"CHAR":
                continue
            payload = src.chunk(e)
            name = "?"
            cls = ""
            try:
                doc, kind = unwrap(payload, self.dctx)
                if doc:
                    fields = find_name_fields(doc)
                    if fields:
                        name = fields[0][2] or "?"
                    # class from CLASS_NAMES if possible
                    try:
                        nodes, _ = bson_parse(doc)
                        cn = character_class_name(nodes) or ""
                        cls = cn
                    except Exception:
                        pass
            except Exception:
                pass
            label = "id %d  %s%s" % (
                e["id"], name,
                ("  (%s)" % cls) if cls else "")
            rows.append((e["id"], label, payload))

        if not rows:
            messagebox.showerror(
                "Empty pack",
                "No CHAR entries found in the modded characters file.",
                parent=self)
            return

        dlg = tk.Toplevel(self)
        dlg.title("Install modded character")
        dlg.geometry("560x420")
        ttk.Label(
            dlg,
            text="Source characters from GitHub “01 Modded Characters”.\n"
                 "Pick one, then the local slot (0–9) to overwrite in:\n"
                 "%s\n"
                 "Only that slot’s CHAR entry is replaced."
                 % char_path,
            justify="left", wraplength=520,
        ).pack(anchor="w", padx=10, pady=8)
        lb = tk.Listbox(dlg, height=12, font=("TkDefaultFont", 10))
        lb.pack(fill="both", expand=True, padx=10, pady=4)
        for _eid, label, _pay in rows:
            lb.insert("end", label)
        lb.selection_set(0)
        row = ttk.Frame(dlg)
        row.pack(fill="x", padx=10, pady=6)
        ttk.Label(row, text="Overwrite local slot (0–9):").pack(side="left")
        slot_var = tk.StringVar(value="0")
        ttk.Combobox(
            row, textvariable=slot_var, width=6, state="readonly",
            values=[str(i) for i in range(10)],
        ).pack(side="left", padx=6)

        def do_install():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo("Select", "Pick a source character.",
                                    parent=dlg)
                return
            src_id, src_label, payload = rows[sel[0]]
            try:
                dest_slot = int(slot_var.get())
            except ValueError:
                dest_slot = 0
            if not 0 <= dest_slot <= 9:
                messagebox.showerror("Slot", "Slot must be 0–9.", parent=dlg)
                return
            if not messagebox.askyesno(
                    "Overwrite slot?",
                    "Replace local character slot %d with:\n  %s\n\n"
                    "File: %s\nA .bak backup is written first."
                    % (dest_slot, src_label, char_path),
                    parent=dlg):
                return
            try:
                if os.path.isfile(char_path):
                    shutil.copy2(char_path, char_path + ".bak")
                    dest = Container(open(char_path, "rb").read())
                    rebuilt = []
                    replaced = False
                    for e in dest.entries:
                        if e.get("tag") == b"CHAR" and int(e["id"]) == dest_slot:
                            rebuilt.append((dest_slot, b"CHAR", payload))
                            replaced = True
                        else:
                            rebuilt.append(
                                (e["id"], e["tag"], dest.chunk(e)))
                    if not replaced:
                        # Slot empty — append a new CHAR entry for that id
                        rebuilt.append((dest_slot, b"CHAR", payload))
                    out = rebuild_container(rebuilt)
                else:
                    # Brand-new character file with just this one entry
                    out = rebuild_container([(dest_slot, b"CHAR", payload)])
                with open(char_path, "wb") as fh:
                    fh.write(out)
                self.log(
                    "Installed modded character %r → local slot %d in %s"
                    % (src_label, dest_slot, char_path))
                messagebox.showinfo(
                    "Installed",
                    "Slot %d updated in:\n%s\n\nReload the Characters list."
                    % (dest_slot, char_path),
                    parent=dlg)
                try:
                    self.load_characters()
                except Exception:
                    pass
                dlg.destroy()
            except Exception as ex:
                messagebox.showerror("Install failed", str(ex), parent=dlg)

        ttk.Button(dlg, text="Install into slot", command=do_install).pack(
            pady=10)


    def open_character_editor(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showerror("No selection", "Select a character in the "
                                  "list first.")
            return
        row = sel[0]
        if row not in self.entries_by_row:
            messagebox.showerror("Can't edit", "This row has no readable "
                                  "document (see the list for why).")
            return
        e, doc, kind, _off, _length = self.entries_by_row[row]
        try:
            nodes, _ = bson_parse(doc)
        except Exception as exc:
            messagebox.showerror("Parse failed", str(exc))
            return False
        char_path = self.savefile_path.get()
        cinfo = parse_save_filename(char_path) if char_path else {}
        if cinfo.get("type") not in ("character", "character_backup"):
            # Try to locate 0100… next to current / from scan
            found = None
            for _l, _r, _f, full, i, _m in getattr(self, "_all_saves", []):
                if i.get("type") == "character":
                    found = full
                    break
            if not found and char_path:
                cand = os.path.join(os.path.dirname(char_path),
                                    "0100000000000000")
                if os.path.isfile(cand):
                    found = cand
            if found:
                self.savefile_path.set(found)
                char_path = found
                try:
                    self.container = load_container(found)
                    self.log("Switched write target to character file: %s"
                             % found)
                except Exception as ex:
                    messagebox.showerror(
                        "Character file",
                        "Could not load %s:\n%s" % (found, ex))
                    return
            else:
                messagebox.showerror(
                    "Wrong file",
                    "Character Editor needs 0100000000000000 loaded.\n"
                    "Current file is not a character save.")
                return
        CharacterEditor(self, e, doc, kind, nodes, char_path=char_path)

    def open_field_editor(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showerror("No selection", "Select a character in the "
                                  "list first.")
            return
        row = sel[0]
        if row not in self.entries_by_row:
            messagebox.showerror("Can't edit", "This row has no readable "
                                  "document (see the list for why).")
            return
        e, doc, kind, _off, _length = self.entries_by_row[row]
        try:
            nodes, _ = bson_parse(doc)
        except BsonUnknownType as exc:
            hits = bson_probe(doc, 0, exc.etype)
            lines = ["This document has a custom BSON type this tool "
                     "doesn't know yet:", "",
                     "  type 0x%02X, key %r, offset %d"
                     % (exc.etype, exc.key, exc.offset), ""]
            if not hits:
                lines.append("Tried fixed widths 1-40 bytes and two "
                              "length-prefixed encodings - none let the "
                              "rest of the document parse cleanly.")
            else:
                lines.append("Hypothesis/hypotheses that parse the rest "
                              "of the document cleanly:")
                vstart = exc.offset + 1 + len(exc.key) + 1
                for label, width, count in hits:
                    if width is not None:
                        sample = doc[vstart:vstart + width]
                        lines.append("  %s (%d field(s)) - first value "
                                      "hex: %s" % (label, count,
                                                    sample.hex()))
                    else:
                        L = struct.unpack_from("<i", doc, vstart)[0]
                        lines.append("  %s (%d field(s)) - first "
                                      "declared length: %d" % (label,
                                                                count, L))
                if len(hits) == 1:
                    lines.append("")
                    lines.append("Only one hypothesis worked, which is "
                                  "strong evidence it's correct. Send me "
                                  "this info and I'll add 0x%02X as a "
                                  "known type." % exc.etype)
                else:
                    lines.append("")
                    lines.append("More than one worked - ambiguous from "
                                  "structure alone, send me this info.")
            vstart_dump = exc.offset + 1 + len(exc.key) + 1
            dump_start = max(0, vstart_dump - 16)
            dump = doc[dump_start:vstart_dump + 96]
            lines.append("")
            lines.append("Raw bytes around this field (value starts at "
                          "offset %d, marked with >>):" % vstart_dump)
            for row in range(0, len(dump), 16):
                seg = dump[row:row + 16]
                addr = dump_start + row
                hexs = " ".join("%02X" % b for b in seg)
                asc = "".join(chr(b) if 32 <= b <= 126 else "."
                               for b in seg)
                marker = " >>" if addr <= vstart_dump < addr + 16 else ""
                lines.append("  %06X  %-47s  %s%s"
                              % (addr, hexs, asc, marker))
            lines.append("")
            lines.append("Paste this back and I'll figure out the width "
                          "from the byte pattern.")

            msg = "\n".join(lines)
            self.log(msg)
            messagebox.showinfo(
                "Unknown field type",
                "Details written to the Log panel below - scroll down "
                "and copy the hex dump from there.")
            return
        except Exception as exc:
            messagebox.showerror(
                "Can't parse this document",
                "This entry contains a problem this tool doesn't "
                "recognise, so it's refusing to edit it rather than "
                "risk corrupting it:\n\n%s" % exc)
            return
        FieldEditor(self, e, doc, kind, nodes)

    def open_field_editor_for(self, e, doc, kind):
        """Open FieldEditor for a known entry (e.g. from Character Editor)."""
        try:
            nodes, _ = bson_parse(doc)
        except BsonUnknownType as exc:
            messagebox.showerror(
                "Unknown field type",
                "Custom BSON type 0x%02X key %r — see Log for details."
                % (exc.etype, exc.key))
            return
        except Exception as exc:
            messagebox.showerror("Can't parse", str(exc))
            return
        FieldEditor(self, e, doc, kind, nodes)

    def commit_bson_edit(self, e, doc, kind, node, new_value, path=None):
        """Shared write path for the generic field editor. Same safety
        flow as rename_selected: backup, write, reload, verify."""
        try:
            buf = bytearray(doc)
            bson_patch(buf, node, new_value)
            payload = wrap(bytes(buf), kind, self.cctx)
            # Match by entry id — identity fails after the container is
            # reloaded from disk (Character Editor keeps the old entry
            # dict around across edits).
            target_id = e["id"]

            def verify_fn(check):
                for ee, ddoc, kkind, eerr in iter_docs(check, self.dctx):
                    if ee["id"] != target_id or ddoc is None:
                        continue
                    try:
                        fresh_nodes, _ = bson_parse(ddoc)
                    except Exception:
                        continue
                    hit = bson_find(fresh_nodes, node["path"])
                    if (hit is not None
                            and hit["value"] == node_expected_value(
                                node, new_value)):
                        return True
                return False

            ok, _check = self.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label="field edit")
            if ok:
                self.log("Set %s -> %r. Verified: CRCs valid, new value "
                          "reads back correctly." % (pretty_path(node["path"]),
                                                       new_value))
            return ok
        except Exception as exc:
            self.log("ERROR during field edit: %s" % exc)
            messagebox.showerror("Edit failed", str(exc))
            return False

    def rename_selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showerror("No selection", "Select a character in the "
                                  "list first.")
            return
        row = sel[0]
        if row not in self.entries_by_row:
            messagebox.showerror("Can't rename", "This row has no editable "
                                  "name field (see the list for why).")
            return
        new = self.new_name.get().strip()
        if not new:
            messagebox.showerror("No name", "Type a new name first.")
            return
        if len(new.encode("utf-8")) > GAME_NAME_LIMIT:
            messagebox.showerror("Too long", "Names are limited to %d "
                                  "characters in game." % GAME_NAME_LIMIT)
            return

        if not messagebox.askyesno(
                "Confirm rename",
                "Rename this character to %r?\n\n"
                "A .bak copy of the current file will be made first."
                % new):
            return

        e, doc, kind, off, length = self.entries_by_row[row]
        old_text = self.tree.item(row, "values")[1]

        try:
            target_id = e["id"]
            buf = bytearray(doc)
            set_name(buf, off, length, new)
            payload = wrap(bytes(buf), kind, self.cctx)

            def verify_fn(check):
                for ee, ddoc, kkind, eerr in iter_docs(check, self.dctx):
                    if ddoc is None:
                        continue
                    for _, _, text in find_name_fields(ddoc):
                        if text == new:
                            return True
                return False

            ok, _check = self.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label="rename")
            if ok:
                self.log("Renamed %r -> %r. Verified: CRCs valid, new name "
                          "reads back correctly." % (old_text, new))
                messagebox.showinfo("Done", "Renamed %r to %r." % (old_text, new))
                self.load_characters()
        except Exception as exc:
            self.log("ERROR during rename: %s" % exc)
            messagebox.showerror("Rename failed", str(exc))


class FieldEditor(tk.Toplevel):
    """Shows the full BSON document for one character as a nested tree.
    Double-click any editable leaf to change it. Container types
    (document/array) are shown collapsed/expandable but aren't directly
    editable - only their scalar leaves are."""

    def __init__(self, app, e, doc, kind, nodes):
        super().__init__(app)
        self.app = app
        self.e = e
        self.doc = doc
        self.kind = kind
        self.title("Fields - entry %d" % e["index"])
        self.geometry("620x500")

        cols = ("type", "value")
        self.tv = ttk.Treeview(self, columns=cols, show="tree headings")
        self.tv.heading("#0", text="Field")
        self.tv.heading("type", text="Type")
        self.tv.heading("value", text="Value")
        self.tv.column("#0", width=220)
        self.tv.column("type", width=110)
        self.tv.column("value", width=260)
        self.tv.pack(fill="both", expand=True, padx=8, pady=8)
        self.tv.bind("<Double-1>", self._on_double_click)

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=(0, 4))
        self.show_all = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="show hidden fields (SI, mirrors)",
                        variable=self.show_all,
                        command=self.reload_from_app).pack(side="left")
        ttk.Button(bar, text="Add stat...",
                   command=self.add_stat).pack(side="right", padx=4)
        ttk.Button(bar, text="Max stacks",
                   command=self.max_all_stacks).pack(side="right", padx=4)
        ttk.Button(bar, text="Expand all",
                   command=lambda: self._set_open(True)).pack(side="right")
        ttk.Button(bar, text="Collapse all",
                   command=lambda: self._set_open(False)).pack(side="right",
                                                               padx=4)
        ttk.Label(self, text="Double-click a value to edit it. "
                  "Documents/arrays and unrecognised types aren't "
                  "directly editable.").pack(padx=8, pady=(0, 8), anchor="w")

        self._node_by_iid = {}
        self._insert_nodes("", nodes)

    def add_stat(self):
        """Create a stat that isn't in this save yet.

        The format is sparse: a character stores only the stats it has.
        This save holds 11 of the 218 known fields, so the other 207 have
        no row to edit - they must be inserted first.
        """
        nodes = list(self._node_by_iid.values())
        # children is a list (possibly empty) for a document/array node and
        # None for a leaf - checking "is not None" (not just truthiness)
        # is what makes this find a fresh character's AV document, which
        # legitimately has zero children yet rather than not existing.
        av = [n for n in nodes if n["key"] == "AV" and n["children"] is not None]
        if not av:
            # Genuinely absent (not just empty) - happens for a character
            # sparse enough that not even Impact Component exists yet.
            # Offer to create the whole thing rather than just erroring.
            comp_data = next(
                (n for n in nodes if n["key"] == "ComponentData"
                 and n["children"] is not None), None)
            if comp_data is None:
                messagebox.showerror(
                    "No stat block",
                    "No 'Attributes [AV]' document found in this "
                    "character, and no 'ComponentData' document to "
                    "create one under either - this doesn't look like a "
                    "normal character file.")
                return
            if not messagebox.askyesno(
                    "No stat block yet",
                    "This character has no Attributes [AV] block at all "
                    "yet (normal for a very fresh character - nothing "
                    "has touched its stats).\n\n"
                    "Create an empty one now? A .bak is written first. "
                    "You'll then click 'Add stat' again to add fields "
                    "to it."):
                return
            ok = self.app.commit_create_av_block(
                self.e, self.doc, self.kind, comp_data)
            if ok:
                self.reload_from_app()
            return
        target = av[0]
        present = {int(c["key"], 16) for c in target["children"]
                   if is_hex_key(c["key"])}
        missing = sorted(((h, n) for h, n in attr_names().items()
                          if h not in present), key=lambda t: t[1])

        dlg = tk.Toplevel(self)
        dlg.title("Add stat")
        dlg.geometry("620x460")
        ttk.Label(dlg, text="%d stat(s) not present in this character."
                  % len(missing),
                  font=("TkDefaultFont", 10, "bold")).pack(anchor="w",
                                                           padx=10,
                                                           pady=(10, 0))
        ttk.Label(dlg, foreground="#555", text=(
            "The save only stores stats a character actually has; the rest "
            "default at\nruntime. Adding one writes a new field, after "
            "which it can be edited\nlike any other.")).pack(
            anchor="w", padx=10, pady=(2, 6))

        qvar = tk.StringVar()
        ttk.Entry(dlg, textvariable=qvar).pack(fill="x", padx=10)
        lb = tk.Listbox(dlg, font=("Courier New", 9))
        lb.pack(fill="both", expand=True, padx=10, pady=6)
        rows = []

        def refresh(*_a):
            q = qvar.get().strip().lower()
            lb.delete(0, "end")
            del rows[:]
            for h, name in missing:
                if q and q not in search_name(name):
                    continue
                rows.append((h, name))
                lb.insert("end", "%-44s %08x" % (name, h))
        qvar.trace_add("write", refresh)

        vf = ttk.Frame(dlg)
        vf.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Label(vf, text="value:").pack(side="left")
        vval = tk.StringVar(value="0")
        ttk.Entry(vf, textvariable=vval, width=14).pack(side="left", padx=6)

        def add(_evt=None):
            sel = lb.curselection()
            if not sel:
                return
            h, name = rows[sel[0]]
            try:
                val = float(vval.get())
            except ValueError:
                messagebox.showerror("Bad value",
                                     "Enter a number.", parent=dlg)
                return
            if not messagebox.askyesno(
                    "Add stat",
                    "Add %s = %g to this character?\n\nA .bak is written "
                    "first." % (name, val), parent=dlg):
                return
            dlg.destroy()
            self.app.commit_stat_insert(self.e, self.doc, self.kind,
                                        target, "%08x" % h, val, name)
            self.reload_from_app()

        lb.bind("<Double-1>", add)
        ttk.Button(dlg, text="Add", command=add).pack(pady=(0, 8))
        refresh()

    def max_all_stacks(self):
        """Set every stackable SC in this character to that item's own
        cap, per item_table.json - not a flat 65535.

        SC is a uint16, so 65535 is the largest value that could be
        encoded, but it isn't the real cap for any actual item; the game
        just clamps it back down on load. Per-item caps (10/16/20/32/
        50/99/...) are what the table's max_stack field records from
        real observed play, so filling to that number is a stack that
        actually sticks. Slots holding equipment are skipped - they
        carry a PI sub-document instead of a count, and forcing a stack
        there would corrupt the record.
        """
        nodes = list(self._node_by_iid.values())
        targets = []
        for n in nodes:
            if n["key"] != "SC":
                continue
            parent = next((m for m in nodes
                           if m["children"] and n in m["children"]), None)
            if parent is None:
                continue
            # An entry with a PI sub-document is a unique item, not a stack.
            if any(c["key"] == "PI" for c in parent["children"]):
                continue
            crc = next((c["value"] for c in parent["children"]
                        if c["key"] == "II"), None)
            if crc is None:
                continue
            cap = item_max_stack(crc)
            if n["value"] >= cap:
                continue
            targets.append((n, crc, cap))

        if not targets:
            messagebox.showinfo("Nothing to do",
                                "Every stack here is already at its cap.")
            return

        preview = "\n".join(
            "  %-28s %d -> %d" % (item_name_for_crc(c) or c, n["value"], cap)
            for n, c, cap in targets[:12])
        more = ("\n  ... and %d more" % (len(targets) - 12)
                if len(targets) > 12 else "")
        if not messagebox.askyesno(
                "Max stacks",
                "Set %d stack(s) to their item's cap?\n\n%s%s\n\nA .bak "
                "is written first." % (len(targets), preview, more)):
            return

        done = 0
        edits = [(n, cap) for n, _c, cap in targets]
        if self.app.commit_bson_edits(self.e, self.doc, self.kind, edits,
                                      verify_label="max all stacks"):
            done = len(edits)
            fresh = self.app.doc_for_entry_id(self.e["id"])
            if fresh is not None:
                self.e, self.doc, self.kind, _nodes2 = fresh
        self.app.log("Max stacks: %d of %d set to their per-item cap."
                     % (done, len(targets)))
        self.reload_from_app()

    def _set_open(self, state):
        for iid in self._node_by_iid:
            try:
                self.tv.item(iid, open=state)
            except tk.TclError:
                pass

    # -- refresh --------------------------------------------------------

    def _tree_state(self):
        """Remember which rows are open and which is selected, by path."""
        open_paths = set()
        for iid, node in self._node_by_iid.items():
            try:
                if self.tv.item(iid, "open"):
                    open_paths.add(node["path"])
            except tk.TclError:
                pass
        sel = self.tv.selection()
        sel_path = None
        if sel and sel[0] in self._node_by_iid:
            sel_path = self._node_by_iid[sel[0]]["path"]
        return open_paths, sel_path

    def _restore_state(self, open_paths, sel_path):
        for iid, node in self._node_by_iid.items():
            if node["path"] in open_paths:
                self.tv.item(iid, open=True)
            if sel_path is not None and node["path"] == sel_path:
                self.tv.selection_set(iid)
                self.tv.focus(iid)
                self.tv.see(iid)

    def reload_from_app(self):
        """Re-read this entry from the app's reloaded container and rebuild
        the tree, preserving expansion and selection."""
        open_paths, sel_path = self._tree_state()
        fresh = self.app.doc_for_entry_id(self.e["id"])
        if fresh is None:
            self.destroy()
            return
        e, doc, kind, nodes = fresh
        self.e, self.doc, self.kind = e, doc, kind
        for iid in self.tv.get_children(""):
            self.tv.delete(iid)
        self._node_by_iid = {}
        self._insert_nodes("", nodes)
        self._restore_state(open_paths, sel_path)

    def _insert_nodes(self, parent_iid, nodes, array_key=None):
        for n in display_order(nodes, array_key):
            # SI is the slot index, already shown in the parent row's
            # label ("[0] Helmet"), so the row is pure noise.
            if n["key"] in HIDE_KEYS and not self.show_all.get():
                continue
            tname = TYPE_NAMES.get(n["type"], "0x%02X" % n["type"])
            if n["children"] is not None:
                preview = "(%d field%s)" % (len(n["children"]),
                                             "" if len(n["children"]) == 1
                                             else "s")
            elif n["type"] == 0x05:
                preview = binary_preview(n["key"], n["value"])
            elif n["type"] == 0x14:
                label = crc_label(n["value"])
                if label is None and n["key"] == "N":
                    label = stat_field_label(n["value"])
                if label is None and n["key"] == "II":
                    label = item_name_for_crc(n["value"])
                preview = ("%d  (%s)" % (n["value"], label) if label
                           else str(n["value"]))
            else:
                preview = str(n["value"])
            iid = self.tv.insert(parent_iid, "end",
                                  text=row_label(n, array_key),
                                  values=(tname, preview))
            self._node_by_iid[iid] = n
            if n["children"] is not None:
                sub = n["key"] if n["key"] in ARRAY_LABELS else array_key
                self._insert_nodes(iid, n["children"], sub)
                if n["key"] not in COLLAPSE_BY_DEFAULT:
                    self.tv.item(iid, open=True)

    def _on_double_click(self, _event):
        iid = self.tv.focus()
        node = self._node_by_iid.get(iid)
        if node is None:
            return
        if not is_editable(node):
            if node["type"] == 0x14:
                messagebox.showinfo(
                    "Not editable",
                    "%r is a CRC-32 name hash, not a number.\n\n"
                    "The game looks assets up by this hash. Writing an "
                    "arbitrary value points it at something that doesn't "
                    "exist. To change what this refers to, paste a hash "
                    "the game already uses."
                    % node["key"])
                return
            messagebox.showinfo(
                "Not editable",
                "%r is a %s field - this tool doesn't edit that type."
                % (node["key"], TYPE_NAMES.get(node["type"],
                                                "0x%02X" % node["type"])))
            return
        if node["type"] == 0x14 and node["key"] == "II":
            self._edit_item_hash(node)
            return
        self._edit_dialog(node)

    def _edit_item_hash(self, node):
        """Change an equipment/inventory II (item CRC-32) value.

        Accepts decimal or 0x-hex, or search-and-pick an item by name -
        item_table.json resolves the hash directly, no "teach it a
        pairing" step needed anymore. Does not bypass in-game license
        checks - only writes the save field.
        """
        crc = int(node["value"]) & 0xFFFFFFFF
        known = item_name_for_crc(crc)

        dlg = tk.Toplevel(self)
        dlg.title("Edit item hash (II)")
        dlg.geometry("600x480")
        ttk.Label(dlg, text="Current hash %d (0x%08X)" % (crc, crc),
                  font=("TkDefaultFont", 10, "bold")).pack(
            anchor="w", padx=10, pady=(10, 0))
        ttk.Label(dlg, text=("Currently: %s" % known) if known
                  else "Unknown hash (not in the item table).").pack(
            anchor="w", padx=10)
        ttk.Label(dlg, foreground="#555", text=(
            "Enter a new item CRC (decimal or 0xHEX), or search and pick "
            "an item below.\n"
            "Note: license-locked vanity may still refuse to equip "
            "in-game even if the save has the hash.")).pack(
            anchor="w", padx=10, pady=(4, 6))

        val_var = tk.StringVar(value="0x%08X" % crc)
        row = ttk.Frame(dlg)
        row.pack(fill="x", padx=10)
        ttk.Label(row, text="New hash:").pack(side="left")
        ttk.Entry(row, textvariable=val_var, width=24).pack(
            side="left", padx=6)

        qvar = tk.StringVar()
        ttk.Label(dlg, text="Search items:").pack(anchor="w", padx=10,
                                                   pady=(8, 0))
        ttk.Entry(dlg, textvariable=qvar).pack(fill="x", padx=10)
        lb = tk.Listbox(dlg, font=("Courier New", 9))
        lb.pack(fill="both", expand=True, padx=10, pady=6)
        results = []  # list of item records

        def refresh(*_a):
            lb.delete(0, "end")
            del results[:]
            try:
                for rec in item_search(qvar.get()):
                    results.append(rec)
                    lb.insert("end", "%-42s [%s]"
                              % (rec.get("name", "?"),
                                 rec.get("category", "")))
            except Exception as ex:
                lb.insert("end", "(search error: %s)" % ex)
        qvar.trace_add("write", refresh)

        def pick_from_list(_evt=None):
            sel = lb.curselection()
            if not sel:
                return
            rec = results[sel[0]]
            h = _as_u32(rec.get("hash"))
            if h is None:
                messagebox.showerror(
                    "No hash",
                    "That table row has no hash — cannot use it as II.",
                    parent=dlg)
                return
            val_var.set("0x%08X" % h)

        def apply_hash():
            raw = val_var.get().strip().replace("_", "")
            try:
                if raw.lower().startswith("0x"):
                    new_crc = int(raw, 16) & 0xFFFFFFFF
                else:
                    new_crc = int(raw, 0) & 0xFFFFFFFF
            except ValueError:
                messagebox.showerror("Bad hash",
                                     "Enter decimal or 0x-hex CRC32.",
                                     parent=dlg)
                return
            nm = item_name_for_crc(new_crc) or "(not in the item table)"
            msg = ("Set II to %d (0x%08X)\n%s\n\n"
                   "A .bak is made before writing if missing.\n"
                   "License-locked items may still be rejected in-game."
                   % (new_crc, new_crc, nm))
            if not messagebox.askyesno("Confirm edit", msg, parent=dlg):
                return
            ok = self.app.commit_bson_edit(self.e, self.doc, self.kind,
                                            node, new_crc)
            dlg.destroy()
            if ok:
                self.app.log("Set II = %d (0x%08X) %s"
                             % (new_crc, new_crc, nm))
                self.reload_from_app()

        lb.bind("<Double-1>", pick_from_list)
        bf = ttk.Frame(dlg)
        bf.pack(pady=6)
        ttk.Button(bf, text="Use selected item's hash",
                   command=pick_from_list).pack(side="left", padx=4)
        ttk.Button(bf, text="Apply hash",
                   command=apply_hash).pack(side="left", padx=4)
        refresh()

    def _edit_dialog(self, node):
        dlg = tk.Toplevel(self)
        dlg.title("Edit %s" % pretty_path(node["path"]))
        dlg.geometry("560x170")
        cur = node["value"]
        if node["type"] == 0x05:
            cur = binary_edit_text(node["key"], cur)
        ttk.Label(dlg, text="%s (%s):" % (pretty_path(node["path"]),
                  TYPE_NAMES.get(node["type"], "?"))).pack(
            anchor="w", padx=8, pady=(10, 2))
        if node["type"] == 0x05:
            ttk.Label(dlg, text=binary_hint(node["key"], node["value"]),
                      foreground="#555").pack(anchor="w", padx=8)
        var = tk.StringVar(value=str(cur))
        entry = ttk.Entry(dlg, textvariable=var, width=40)
        entry.pack(padx=8, pady=4, fill="x")
        entry.focus_set()
        entry.select_range(0, "end")

        def apply(_evt=None):
            raw = var.get()
            try:
                new_value = self._coerce(node, raw)
            except Exception as exc:
                messagebox.showerror("Invalid value", str(exc), parent=dlg)
                return
            warn = field_advisory(node, new_value)
            msg = ("Set %s to %r?\n\nA .bak copy is made before writing "
                   "if one doesn't already exist."
                   % (pretty_path(node["path"]), new_value))
            if warn:
                msg = "NOTE: %s\n\n%s" % (warn, msg)
            if not messagebox.askyesno("Confirm edit", msg, parent=dlg):
                return
            ok = self.app.commit_bson_edit(self.e, self.doc, self.kind,
                                            node, new_value)
            dlg.destroy()
            if ok:
                # Refresh in place. This used to call self.destroy(), which
                # slammed the whole field window shut after every single
                # edit - you had to reopen and re-expand the tree to change
                # the next field. The document HAS moved on (offsets shift
                # when a value changes size), so the tree is rebuilt from
                # the freshly parsed document, but the window stays open
                # with the same rows expanded and the same row selected.
                self.reload_from_app()

        ttk.Button(dlg, text="Apply", command=apply).pack(pady=8)
        dlg.bind("<Return>", apply)

    @staticmethod
    def _coerce(node, raw):
        etype = node["type"]
        if etype == 0x02:
            return raw
        if etype == 0x05:
            old_len = node["vend"] - node["vstart"] - 5
            return parse_binary_edit(node["key"], raw, old_len)
        if etype == 0x08:
            low = raw.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off"):
                return False
            raise ValueError("expected true/false, got %r" % raw)
        if etype == 0x01:
            return float(raw)
        if etype in (0x09, 0x10, 0x11, 0x12, 0x13, 0x14, 0x16, 0x18):
            v = int(raw.strip(), 0)
            lim = field_limit(node)
            if lim:
                lo, hi, why = lim
                if not lo <= v <= hi:
                    raise ValueError("%s must be %d-%d: %s"
                                     % (node["key"], lo, hi, why))
            return v
        raise ValueError("don't know how to parse a value for this type")


class CharacterEditor(tk.Toplevel):
    """Multi-tab character editor: Armor, Vanity, Pets/Mounts, Extra Head,
    Player Stats, Backpack/Hotbar, Recipes, Quests.

    Builds on the same verified BSON patch path as FieldEditor. Empty-slot
    insertion for backpack/hotbar/pets is supported; equipment slots that
    already exist are swapped in place. Brand-new equipment slots are
    inserted as plain (SI, II, SC) records (best-effort - PI-bearing unique
    items keep their PI when only the hash is changed).
    """

    def __init__(self, app, e, doc, kind, nodes, char_path=None):
        super().__init__(app)
        self.app = app
        self.e = e
        self.doc = doc
        self.kind = kind
        self.nodes = nodes
        self.char_path = char_path or app.savefile_path.get()
        cname = character_class_name(nodes)
        self.title("Character Editor — %s" % (cname or "unknown class"))
        self.geometry("920x640")
        self.minsize(780, 520)

        # Icon columns need taller rows; default Treeview rowheight clips icons
        try:
            style = ttk.Style(self)
            style.configure("Icon.Treeview", rowheight=34)
        except Exception:
            pass

        # Prefer the player-side inventory mirror when present.
        self.inv_root = (find_component(nodes, "Player Inventory Component")
                         or find_component(nodes, "Server Inventory Component")
                         or nodes)

        top = ttk.Frame(self)
        top.pack(fill="x", padx=8, pady=6)
        ttk.Button(top, text="Reload from save",
                   command=self.reload).pack(side="left")
        ttk.Button(top, text="Max all stacks",
                   command=self.max_all_stacks).pack(side="left", padx=6)
        ttk.Button(top, text="Edit raw fields…",
                   command=self._open_raw_fields).pack(side="left", padx=6)
        ttk.Button(top, text="Download icons…",
                   command=self.app.download_item_icons).pack(
            side="left", padx=6)
        ttk.Label(top, text="Uses item_table.json · unmatched "
                            "items hidden from pickers",
                  foreground="#555").pack(side="right")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        # Equipment (Armor / Vanity / Pets) share one top-level tab with
        # an inner notebook — same pattern as Backpack / Hotbar.
        self._tab_equip = ttk.Frame(self.nb)
        self._tab_stats = ttk.Frame(self.nb)
        self._tab_bags = ttk.Frame(self.nb)
        self._tab_recipes = ttk.Frame(self.nb)
        self._tab_quests = ttk.Frame(self.nb)
        self._tab_loadouts = ttk.Frame(self.nb)
        self._tab_talents = ttk.Frame(self.nb)

        self.nb.add(self._tab_equip, text="Equipment")
        self.nb.add(self._tab_stats, text="Player Stats")
        self.nb.add(self._tab_talents, text="Talents")
        self.nb.add(self._tab_bags, text="Backpack / Hotbar")
        self.nb.add(self._tab_recipes, text="Recipes")
        self.nb.add(self._tab_quests, text="Quests")
        self.nb.add(self._tab_loadouts, text="Loadouts / Builds")

        self._equip_nb = None
        self._bags_nb = None
        self._rebuild_all_tabs()

    def _ensure_char_write_target(self):
        """Force App to write the character file, not a universe/world."""
        path = self.char_path
        if not path:
            messagebox.showerror(
                "No character path",
                "Character Editor has no character file path.",
                parent=self)
            return False
        info = parse_save_filename(path)
        if info.get("type") not in ("character", "character_backup"):
            messagebox.showerror(
                "Wrong file",
                "Character path is not a character save:\n%s" % path,
                parent=self)
            return False
        try:
            # Always point writes at 01… and load that container
            if (self.app.savefile_path.get() != path
                    or self.app.container is None
                    or not any(e.get("tag") == b"CHAR"
                               for e in self.app.container.entries)):
                self.app.container = load_container(path)
                self.app.savefile_path.set(path)
                self.app.log("Write target = character file: %s" % path)
            else:
                self.app.savefile_path.set(path)
        except Exception as ex:
            messagebox.showerror(
                "Load failed", str(ex), parent=self)
            return False
        return True

    def _open_raw_fields(self):
        """Open the generic BSON field editor for this character entry."""
        # Ensure the main app still points at the same character row data
        try:
            nodes, _ = bson_parse(self.doc)
        except Exception as exc:
            messagebox.showerror("Parse failed", str(exc), parent=self)
            return False
        # FieldEditor lives on the App; reuse its dialog with current entry
        if not hasattr(self.app, "open_field_editor_for"):
            # Fallback: select matching row if possible, then call main editor
            self.app.open_field_editor()
            return
        self.app.open_field_editor_for(self.e, self.doc, self.kind)


    def _rebuild_all_tabs(self):
        """Destroy and rebuild every tab body (preserves notebook objects)."""
        for tab in (self._tab_equip, self._tab_stats, self._tab_bags,
                    self._tab_recipes, self._tab_quests, self._tab_loadouts):
            for child in tab.winfo_children():
                child.destroy()

        self._talent_summary = tk.StringVar(
            master=self, value=self._active_talent_text())

        # Equipment sub-tabs
        self._equip_nb = ttk.Notebook(self._tab_equip)
        self._equip_nb.pack(fill="both", expand=True, padx=4, pady=4)
        self._tab_armor = ttk.Frame(self._equip_nb)
        self._tab_vanity = ttk.Frame(self._equip_nb)
        self._tab_pets = ttk.Frame(self._equip_nb)
        self._equip_nb.add(self._tab_armor, text="Armor")
        self._equip_nb.add(self._tab_vanity, text="Vanity")
        self._equip_nb.add(self._tab_pets, text="Pets / Mounts")

        self._build_equip_tab(self._tab_armor, "IEQ", ARMOR_SLOT_CATEGORIES,
                              include_extra_head=False)
        # Extra Head always uses Vanity VEQ[6] (game ignores Armor IEQ[6]).
        self._build_equip_tab(self._tab_vanity, "VEQ", VANITY_SLOT_CATEGORIES,
                              include_extra_head=True)
        self._build_pets_tab()
        self._build_stats_tab()
        self._build_bags_tab()
        self._build_recipes_tab()
        self._build_quests_tab()
        self._build_loadouts_tab()


    def _build_loadouts_tab(self):
        """Preset builds + Apply wizard (armor / weapons / talents / level 30)."""
        outer = ttk.Frame(self._tab_loadouts)
        outer.pack(fill="both", expand=True, padx=6, pady=6)
        ttk.Label(
            outer,
            text="Multi-strike builds. Use Apply to write armor, weapons, "
                 "talents, and level 30 into the character save.",
            foreground="#555", wraplength=760,
        ).pack(anchor="w", pady=(0, 6))

        class_name = character_class_name(self.nodes)
        top = ttk.Frame(outer)
        top.pack(fill="x")
        if class_name:
            ttk.Label(
                top,
                text="This character's class: %s" % class_name,
                font=("TkDefaultFont", 10, "bold"),
            ).pack(side="left")
        else:
            ttk.Label(
                top,
                text="This character's class: (unknown — set Class on Player Stats)",
                foreground="#a60",
            ).pack(side="left")
        # Only show loadouts for this class
        if class_name and class_name in BUILD_LOADOUTS:
            names = [class_name]
        elif class_name:
            names = []
        else:
            names = sorted(BUILD_LOADOUTS.keys())
        if not names:
            ttk.Label(
                outer,
                text="No loadout defined for class %r." % (class_name or "?"),
                foreground="#a60",
            ).pack(anchor="w", pady=8)
            return
        var = tk.StringVar(value=names[0])
        if len(names) > 1:
            ttk.Label(top, text="  Show:").pack(side="left", padx=(12, 0))
            cb = ttk.Combobox(top, textvariable=var, values=names,
                              state="readonly", width=14)
            cb.pack(side="left", padx=6)
            cb.bind("<<ComboboxSelected>>", lambda *_: render())
        ttk.Button(
            top, text="Apply this build…",
            command=lambda: self._apply_loadout_wizard(var.get()),
        ).pack(side="left", padx=8)

        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True, pady=6)
        scroll = ttk.Scrollbar(body)
        text = tk.Text(body, wrap="word", height=28, width=100,
                       yscrollcommand=scroll.set, font=("Consolas", 10))
        scroll.config(command=text.yview)
        scroll.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)

        def render(*_a):
            text.configure(state="normal")
            text.delete("1.0", "end")
            cls = var.get()
            pack = BUILD_LOADOUTS.get(cls) or {}
            lines = [cls, "=" * len(cls)]
            for key, label in (("dlc", "DLC"), ("no_dlc", "No DLC")):
                lo = pack.get(key)
                if not lo:
                    lines.append("")
                    lines.append("[%s] (not available)" % label)
                    continue
                lines.append("")
                lines.append("[%s] %s" % (label, lo.get("title") or ""))
                armor = lo.get("armor") or {}
                if armor:
                    lines.append("  Armor:")
                    for si in sorted(armor):
                        h = armor[si]
                        nm = item_name_for_crc(h) or "?"
                        slot = (EQUIP_SLOT_NAMES[si]
                                if si < len(EQUIP_SLOT_NAMES) else str(si))
                        lines.append("    %s: %s  (0x%08X)" % (
                            slot, nm, h & 0xFFFFFFFF))
                wps = lo.get("weapons") or []
                if wps:
                    lines.append("  Weapons:")
                    for h in wps:
                        lines.append("    %s  (0x%08X)" % (
                            item_name_for_crc(h) or "?", h & 0xFFFFFFFF))
                tals = lo.get("talents") or {}
                tree = TALENT_TREES.get(cls, {})
                if tals:
                    lines.append("  Talents:")
                    for lv in sorted(tals):
                        idx = tals[lv]
                        opts = tree.get(lv) or []
                        nm = opts[idx] if 0 <= idx < len(opts) else str(idx)
                        lines.append("    Lvl %s: %s" % (lv, nm))
            text.insert("1.0", "\n".join(lines))
            text.configure(state="disabled")

        render()


    # -- shared refresh ------------------------------------------------


    def reload(self):
        """Re-read the save file from disk and refresh every tab.

        Preserves which main tab / equipment sub-tab / bag sub-tab was
        selected so adding an item doesn't kick you back to Armor.
        """
        path = self.app.savefile_path.get()
        if not path or not os.path.isfile(path):
            messagebox.showerror("No save", "No save file loaded.",
                                 parent=self)
            return

        # Remember tab positions before rebuild
        main_idx = bag_idx = equip_idx = 0
        try:
            main_idx = self.nb.index(self.nb.select())
        except Exception:
            pass
        try:
            if self._equip_nb is not None:
                equip_idx = self._equip_nb.index(self._equip_nb.select())
        except Exception:
            pass
        try:
            if self._bags_nb is not None:
                bag_idx = self._bags_nb.index(self._bags_nb.select())
        except Exception:
            pass

        entry_id = self.e["id"] if self.e else None
        try:
            self.app.container = load_container(path)
        except Exception as ex:
            messagebox.showerror("Reload failed",
                                 "Could not re-read save file:\n%s" % ex,
                                 parent=self)
            return

        fresh = self.app.doc_for_entry_id(entry_id) if entry_id is not None \
            else None
        if fresh is None:
            messagebox.showerror(
                "Reload failed",
                "Character entry %r not found after re-reading the save. "
                "Close this window and use Load characters."
                % entry_id, parent=self)
            return

        self.e, self.doc, self.kind, self.nodes = fresh
        self.inv_root = (find_component(self.nodes,
                                        "Player Inventory Component")
                         or find_component(self.nodes,
                                           "Server Inventory Component")
                         or self.nodes)
        self._rebuild_all_tabs()

        # Restore tab selection
        try:
            self.nb.select(main_idx)
        except Exception:
            pass
        try:
            if self._equip_nb is not None:
                self._equip_nb.select(equip_idx)
        except Exception:
            pass
        try:
            if self._bags_nb is not None:
                self._bags_nb.select(bag_idx)
        except Exception:
            pass

    def max_all_stacks(self):
        """Delegate to the same per-item-cap logic as FieldEditor."""
        # Temporarily open a FieldEditor-style walk over current nodes.
        targets = []
        for n in _walk(self.nodes):
            if n["key"] != "SC":
                continue
            # find parent
            parent = None
            for p in _walk(self.nodes):
                if p.get("children") and n in p["children"]:
                    parent = p
                    break
            if parent is None:
                continue
            if any(c["key"] == "PI" for c in parent["children"]):
                continue
            crc = next((c["value"] for c in parent["children"]
                        if c["key"] == "II"), None)
            if crc is None:
                continue
            cap = item_max_stack(crc)
            if n["value"] >= cap:
                continue
            targets.append((n, crc, cap))
        if not targets:
            messagebox.showinfo("Nothing to do",
                                "Every stack is already at its cap.",
                                parent=self)
            return
        preview = "\n".join(
            "  %-28s %d -> %d" % (item_name_for_crc(c) or c, n["value"], cap)
            for n, c, cap in targets[:12])
        more = ("\n  ... and %d more" % (len(targets) - 12)
                if len(targets) > 12 else "")
        if not messagebox.askyesno(
                "Max stacks",
                "Set %d stack(s) to their item's cap?\n\n%s%s"
                % (len(targets), preview, more), parent=self):
            return
        edits = [(n, cap) for n, _c, cap in targets]
        self.app.commit_bson_edits(self.e, self.doc, self.kind, edits,
                                   verify_label="max all stacks")
        fresh = self.app.doc_for_entry_id(self.e["id"])
        if fresh is not None:
            self.e, self.doc, self.kind, self.nodes = fresh
        self.reload()

    # -- equipment tabs (Armor / Vanity) --------------------------------

    def _build_equip_tab(self, parent, array_key, slot_cats,
                         include_extra_head=False, extra_head_from=None):
        arr = find_named_array(self.inv_root, array_key)
        # Fall back to whole document search
        if arr is None:
            arr = find_named_array(self.nodes, array_key)
        slots = inventory_slot_map(arr)

        # Extra Head lives on IEQ[6] even when shown under Vanity.
        extra_slots = {}
        extra_array_key = array_key
        if include_extra_head:
            src_key = extra_head_from or array_key
            extra_arr = find_named_array(self.inv_root, src_key) or \
                find_named_array(self.nodes, src_key)
            extra_slots = inventory_slot_map(extra_arr)
            extra_array_key = src_key

        max_slot = 6 if include_extra_head else 5

        hdr = ttk.Frame(parent)
        hdr.pack(fill="x", padx=8, pady=6)
        ttk.Label(hdr, text="%s — double-click a row or use Change to "
                            "pick a new item."
                            % ARRAY_LABELS.get(array_key, array_key)
                  ).pack(side="left")

        # #0 holds icon + slot label; data columns are item stats only so
        # Windows themes cannot draw the slot name through the icon pixels.
        cols = ("name", "defence", "affixes")
        tree = ttk.Treeview(parent, columns=cols, show="tree headings",
                            height=10, selectmode="browse",
                            style="Icon.Treeview")
        tree.heading("#0", text="Slot")
        tree.column("#0", width=130, minwidth=100, stretch=False, anchor="w")
        for col, text, w in (("name", "Item", 250),
                             ("defence", "Defence", 70),
                             ("affixes", "Affixes", 280)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)

        # Keep PhotoImage refs alive for the life of this tree
        tree._icon_photos = []

        # iid -> (si, entry_node or None, write_array_key)
        row_meta = {}
        total_def = 0

        for si in range(0, max_slot + 1):
            name = EQUIP_SLOT_NAMES[si] if si < len(EQUIP_SLOT_NAMES) \
                else str(si)
            if si == 6 and include_extra_head:
                # Vanity overlay slot (Halo / horns). Always label Extra Head.
                name = "Extra Head"
                entry = extra_slots.get(6)
                write_key = extra_array_key
            else:
                entry = slots.get(si)
                write_key = array_key
            photo = None
            if entry:
                fields = item_entry_fields(entry)
                ii = fields.get("II")
                crc = ii["value"] if ii else 0
                rec, stats = item_stats_for_crc(crc)
                label = (rec or {}).get("name") or item_name_for_crc(crc) \
                    or "(unknown item)"
                def_s = "" if stats["defence"] is None else str(stats["defence"])
                if stats["defence"] is not None:
                    total_def += stats["defence"]
                aff = ", ".join(stats["affixes"][:4])
                photo = icon_photo_for_crc(crc, size=30, master=self)
                if photo is not None:
                    tree._icon_photos.append(photo)
                iid = tree.insert(
                    "", "end", text="  " + name, image=photo or "",
                    values=(label, def_s, aff))
            else:
                iid = tree.insert(
                    "", "end", text="  " + name, image="",
                    values=("(empty)", "", ""))
            row_meta[iid] = (si, entry, write_key)

        ttk.Label(hdr, text="  Total defence: %d" % total_def,
                  foreground="#333").pack(side="right")

        btns = ttk.Frame(parent)
        btns.pack(fill="x", padx=8, pady=6)

        def change_selected():
            sel = tree.selection()
            if not sel:
                return
            si, entry, write_key = row_meta[sel[0]]
            cats = slot_cats.get(si, ARMOR_CATEGORIES)
            bind = None
            if entry is not None:
                ii = item_entry_fields(entry).get("II")
                bind = _as_u32(ii.get("value")) if ii else None
            self._item_picker(
                title="Pick item for %s" % EQUIP_SLOT_NAMES[si],
                categories=cats,
                on_pick=lambda rec, wk=write_key, s=si, e=entry, a=arr:
                    self._set_equip_slot(wk, s, e, rec, arr_override=a))

        def clear_selected():
            sel = tree.selection()
            if not sel:
                return
            si, entry, _write_key = row_meta[sel[0]]
            if entry is None:
                return
            fields = item_entry_fields(entry)
            ii = fields.get("II")
            if ii is None:
                return
            if not messagebox.askyesno(
                    "Clear slot",
                    "Clear %s? (sets item hash to 0)"
                    % EQUIP_SLOT_NAMES[si], parent=self):
                return
            ok = self.app.commit_bson_edit(self.e, self.doc, self.kind,
                                           ii, 0)
            if ok:
                self.reload()


        ttk.Button(btns, text="Change item…",
                   command=change_selected).pack(side="left")
        ttk.Button(btns, text="Clear slot",
                   command=clear_selected).pack(side="left", padx=6)
        if array_key == "IEQ":
            ttk.Button(
                btns, text="Apply loadout…",
                command=self._apply_loadout_wizard,
            ).pack(side="left", padx=12)
        tree.bind("<Double-1>", lambda _e: change_selected())

        # Combined affix totals from equipped items
        if array_key == "IEQ":
            tot = ttk.LabelFrame(parent, text="Total stats (from equipped armor)")
            tot.pack(fill="x", padx=8, pady=(0, 8))
            lines = self._sum_equip_affixes(slots)
            tk.Label(
                tot, text="\n".join(lines) if lines else "(empty)",
                justify="left", anchor="nw", font=("Consolas", 9),
            ).pack(side="left", anchor="n", padx=6, pady=4)
            tk.Label(
                tot, textvariable=self._talent_summary, justify="left",
                anchor="nw", wraplength=420, font=("TkDefaultFont", 9),
            ).pack(side="left", anchor="n", padx=12, pady=4)

        # Detail panel: parsed defence / affixes from the description field
        detail = ttk.LabelFrame(parent, text="Selected item")
        detail.pack(fill="x", padx=8, pady=(0, 8))
        detail_txt = tk.Text(detail, height=9, wrap="word",
                             font=("TkDefaultFont", 9))
        detail_txt.pack(fill="x", padx=6, pady=4)
        detail_txt.configure(state="disabled")

        def on_select(_evt=None):
            sel = tree.selection()
            detail_txt.configure(state="normal")
            detail_txt.delete("1.0", "end")
            if not sel:
                detail_txt.configure(state="disabled")
                return
            si, entry, _write_key = row_meta[sel[0]]
            if entry is None:
                detail_txt.insert("end", "(empty slot)")
                detail_txt.configure(state="disabled")
                return
            fields = item_entry_fields(entry)
            ii = fields.get("II")
            crc = ii["value"] if ii else 0
            rec, stats = item_stats_for_crc(crc)
            if not rec:
                detail_txt.insert("end", "No item-table entry for this item.")
            else:
                lines = [rec.get("name") or "(unnamed)",
                         "Category: %s" % (rec.get("category") or "—")]
                if stats["defence"] is not None:
                    lines.append("Defence: %d" % stats["defence"])
                elif "Defence" in (stats["raw"] or ""):
                    lines.append("Defence: —")
                if stats["affixes"]:
                    lines.append("Affixes:")
                    for a in stats["affixes"]:
                        lines.append("  %s" % a)
                if stats["notes"]:
                    lines.append("Notes: %s" % "; ".join(stats["notes"][:4]))
                detail_txt.insert("end", "\n".join(lines))
                # item talents, just under the name so they stay in view
                for talent in reversed(item_talents_in(rec.get("description"))):
                    photo = load_icon_photo(
                        named_icon_path("Item Talents", talent),
                        size=24, master=self)
                    detail_txt.insert("2.0", " %s\n" % talent)
                    if photo is not None:
                        detail_txt.image_create("2.0", image=photo)
            detail_txt.configure(state="disabled")

        tree.bind("<<TreeviewSelect>>", on_select)

    def _set_equip_slot(self, array_key, si, entry, rec, arr_override=None):
        """Set or insert an item into equip/bag/pet slot.

        arr_override: exact array node from the UI (required when multiple
        IAB/PET/IEQ mirrors exist — creative Server vs Player AV/CV).
        """
        if not self._ensure_char_write_target():
            return
        crc = _as_u32((rec or {}).get("hash"))
        if crc is None:
            messagebox.showerror(
                "No hash",
                "That item has no hash in the item table.",
                parent=self)
            return
        if entry is not None:
            fields = item_entry_fields(entry)
            if fields.get("II") is not None:
                edits = [(fields["II"], crc)]
                if fields.get("SC") is not None:
                    edits.append((fields["SC"], 1))
                ok = self.app.commit_bson_edits(
                    self.e, self.doc, self.kind, edits,
                    verify_label="equip")
                if ok:
                    self.reload()
                return
        # Empty slot – insert into the same array the UI is showing
        arr = arr_override
        if arr is None:
            arr = find_normal_bag_array(
                self.nodes, array_key, self.inv_root)
        if arr is None:
            arr = find_named_array(self.inv_root, array_key) or \
                find_named_array(self.nodes, array_key)
        if arr is None:
            messagebox.showerror(
                "Missing array",
                "This character has no %s array to insert into."
                % array_key, parent=self)
            return
        arr_path = arr.get("path")
        self.app.log(
            "Insert %s into %s SI=%d path=%s"
            % ((rec or {}).get("name"), array_key, si, arr_path))
        try:
            buf = bytearray(self.doc)
            # If SI already occupied on this array, change II instead
            existing = inventory_slot_map(arr).get(si)
            if existing is not None:
                fields = item_entry_fields(existing)
                if fields.get("II") is not None:
                    edits = [(fields["II"], crc)]
                    ok = self.app.commit_bson_edits(
                        self.e, self.doc, self.kind, edits,
                        verify_label="equip overwrite SI")
                    if ok:
                        self.reload()
                    return
            bson_insert_plain_item(buf, arr, si, crc, 1)
            fresh_nodes, total = bson_parse(buf)
            if total != len(buf):
                raise ValueError("length mismatch after insert")
            payload = wrap(bytes(buf), self.kind, self.app.cctx)
            target_id = self.e["id"]

            def verify_fn(check):
                for ee, ddoc, kkind, eerr in iter_docs(check, self.app.dctx):
                    if ee["id"] != target_id or ddoc is None:
                        continue
                    try:
                        fresh = bson_parse(ddoc)[0]
                    except Exception as ex:
                        self.app.log("verify parse fail: %s" % ex)
                        return False
                    fresh_arr = None
                    if arr_path:
                        fresh_arr = bson_find(fresh, arr_path)
                    if fresh_arr is None:
                        fresh_arr = find_named_array(fresh, array_key)
                    entry_now = inventory_slot_map(fresh_arr).get(si)
                    if entry_now is None:
                        self.app.log(
                            "verify: SI=%d not in %s after write (path=%s)"
                            % (si, array_key, arr_path))
                        # dump what is there
                        if fresh_arr is not None:
                            self.app.log(
                                "verify: present SIs=%s"
                                % sorted(inventory_slot_map(fresh_arr)))
                        return False
                    ii = item_entry_fields(entry_now).get("II")
                    got = (int(ii["value"]) & 0xFFFFFFFF) if ii else None
                    if got != crc:
                        self.app.log(
                            "verify: SI=%d II got 0x%08X want 0x%08X"
                            % (si, got or 0, crc & 0xFFFFFFFF))
                        return False
                    return True
                self.app.log("verify: CHAR entry id=%s not found in written file"
                             % target_id)
                return False

            ok, _check = self.app.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label="equip insert", path=self.char_path)
            if ok:
                self.app.log(
                    "Inserted %s into %s slot %d. Verified."
                    % ((rec or {}).get("name"), array_key, si))
                self.reload()
            else:
                messagebox.showerror(
                    "Insert verify failed",
                    "Wrote file but could not confirm the item.\n"
                    "See log for SI/path details. Restore .bak if unsure.",
                    parent=self)
        except Exception as ex:
            messagebox.showerror("Insert failed", str(ex), parent=self)


    # -- Pets / Mounts -------------------------------------------------

    def _build_pets_tab(self):
        parent = self._tab_pets
        arr = find_normal_bag_array(self.nodes, "PET", self.inv_root) or \
            find_named_array(self.inv_root, "PET") or \
            find_named_array(self.nodes, "PET")
        slots = inventory_slot_map(arr)

        ttk.Label(
            parent,
            text="Pets / Mounts use a single active slot in-game. Extra PET "
                 "entries are stored but not shown by the client.",
            foreground="#555",
        ).pack(anchor="w", padx=8, pady=6)

        cols = ("name", "kind", "stack")
        tree = ttk.Treeview(parent, columns=cols, show="tree headings",
                            height=6, selectmode="browse",
                            style="Icon.Treeview")
        tree.heading("#0", text="Slot")
        tree.column("#0", width=70, minwidth=60, stretch=False, anchor="w")
        for col, text, w in (("name", "Pet / Mount", 340),
                             ("kind", "Category", 140),
                             ("stack", "Stack", 70)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)
        tree._icon_photos = []

        row_meta = {}
        shown = False
        if slots:
            for si in sorted(slots):
                entry = slots[si]
                fields = item_entry_fields(entry)
                ii = fields.get("II")
                sc = fields.get("SC")
                crc = ii["value"] if ii else 0
                rec = item_record_for_crc(crc)
                label = item_name_for_crc(crc) or "(unknown)"
                cat = (rec or {}).get("category") or ""
                stack = sc["value"] if sc is not None else 1
                photo = icon_photo_for_crc(crc, size=30, master=self)
                if photo is not None:
                    tree._icon_photos.append(photo)
                iid = tree.insert(
                    "", "end", text="  1", image=photo or "",
                    values=(label, cat, stack))
                row_meta[iid] = (si, entry)
                shown = True
                break  # one in-game slot only
        if not shown:
            tree.insert("", "end", text="  1", image="",
                        values=("(empty)", "", ""))

        btns = ttk.Frame(parent)
        btns.pack(fill="x", padx=8, pady=6)

        def change_selected():
            sel = tree.selection()
            if sel and sel[0] in row_meta:
                si, entry = row_meta[sel[0]]
            else:
                si = 0
                entry = slots.get(0) if slots else None
            self._item_picker(
                title="Set pet / mount",
                categories=PET_PLACE_CATEGORIES,
                on_pick=lambda rec, s=si, e=entry, a=arr: self._set_equip_slot(
                    "PET", s, e, rec, arr_override=a))

        ttk.Button(btns, text="Change…",
                   command=change_selected).pack(side="left")
        tree.bind("<Double-1>", lambda _e: change_selected())

    # -- Player stats --------------------------------------------------

    def _build_stats_tab(self):
        parent = self._tab_stats
        # Scrollable body so name/race/class/attrs/health all fit.
        canvas = tk.Canvas(parent, highlightthickness=0)
        vsb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        outer = ttk.Frame(canvas)
        outer.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=outer, anchor="nw")
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        ctrl = find_component(self.nodes, "ServerPlayerControlComponent")
        setup = None
        custom = None
        coins_node = ac_node = playtime_node = None
        if ctrl:
            for ch in ctrl.get("children") or []:
                if ch["key"] == "CharacterSetup":
                    setup = ch
                elif ch["key"] == "C":
                    coins_node = ch
                elif ch["key"] == "AC":
                    ac_node = ch
                elif ch["key"] == "playtime":
                    playtime_node = ch
        # playtime may also sit under setup or as a top-level sibling
        if playtime_node is None:
            for n in _walk(self.nodes):
                if n.get("key") == "playtime" and n.get("children") is None:
                    playtime_node = n
                    break

        level_node = gender_node = race_node = class_node = None
        name_text = ""
        name_field = None  # (off, length) in doc if found
        if setup:
            for ch in setup.get("children") or []:
                if ch["key"] == "level":
                    level_node = ch
                elif ch["key"] == "gender":
                    gender_node = ch
                elif ch["key"] == "customization":
                    custom = ch
            # race/class live under customization
            if custom:
                for ch in custom.get("children") or []:
                    if ch["key"] == "raceCRC":
                        race_node = ch
                    elif ch["key"] == "classCRC":
                        class_node = ch
            # character name is a fixed binary field under setup
            for ch in setup.get("children") or []:
                if ch["key"] == "name" and isinstance(ch.get("value"),
                                                     (bytes, bytearray)):
                    raw = bytes(ch["value"])
                    # null-terminated display string
                    name_text = raw.split(b"\x00", 1)[0].decode(
                        "utf-8", errors="replace")
                    name_field = ch
                    break

        info = ttk.LabelFrame(outer, text="Character")
        info.pack(fill="x", padx=8, pady=4)

        def soft_refresh_doc():
            """Update self.doc/nodes after a write without rebuilding the
            whole stats UI — other fields the user typed stay intact.
            """
            try:
                fresh = self.app.doc_for_entry_id(self.e["id"])
                if fresh is not None:
                    self.e, self.doc, self.kind, self.nodes = fresh
            except Exception:
                pass

        def apply_node(node, label, raw_value, coerce_fn=None, confirm=True):
            if node is None:
                messagebox.showerror("Missing", "%s not on this character."
                                     % label, parent=self)
                return False
            # Re-resolve node by path after prior edits (offsets may shift)
            live = node
            try:
                path = node.get("path")
                if path and self.nodes is not None:
                    hit = bson_find(self.nodes, path)
                    if hit is not None:
                        live = hit
            except Exception:
                pass
            try:
                if coerce_fn:
                    new_v = coerce_fn(raw_value)
                else:
                    new_v = FieldEditor._coerce(live, raw_value)
            except Exception as ex:
                messagebox.showerror("Invalid", str(ex), parent=self)
                return False
            # Level hint for experience spam warning
            level_hint = None
            try:
                if level_node is not None:
                    level_hint = level_node.get("value")
            except Exception:
                pass
            ok_g, guard_msg = stat_edit_guard(label, new_v, level_hint)
            if not ok_g:
                messagebox.showerror("Value not allowed", guard_msg, parent=self)
                return False
            warn = field_advisory(live, new_v)
            if guard_msg:
                warn = (warn + "\n" + guard_msg) if warn else guard_msg
            if confirm:
                msg = "Set %s to %r?" % (label, new_v)
                if warn:
                    msg = "NOTE: %s\n\n%s" % (warn, msg)
                if not messagebox.askyesno("Confirm", msg, parent=self):
                    return False
            if self.app.commit_bson_edit(self.e, self.doc, self.kind,
                                         live, new_v):
                soft_refresh_doc()
                return True
            return False

        pending_numeric = []  # list of (label, node, var)

        def add_entry_row(frame, label, node, width=18):
            row = ttk.Frame(frame)
            row.pack(fill="x", padx=6, pady=2)
            ttk.Label(row, text=label + ":", width=18).pack(side="left")
            var = tk.StringVar(value="" if node is None else str(node["value"]))
            ttk.Entry(row, textvariable=var, width=width).pack(side="left")
            ttk.Button(
                row, text="Apply",
                command=lambda: apply_node(node, label, var.get())
            ).pack(side="left", padx=6)
            if node is not None:
                pending_numeric.append((label, node, var))
            return var

        def add_combo_row(frame, label, node, names_by_crc, by_name):
            row = ttk.Frame(frame)
            row.pack(fill="x", padx=6, pady=2)
            ttk.Label(row, text=label + ":", width=18).pack(side="left")
            cur = ""
            if node is not None:
                cur = names_by_crc.get(int(node["value"]) & 0xFFFFFFFF, "")
                if not cur:
                    cur = str(node["value"])
            var = tk.StringVar(value=cur)
            cb = ttk.Combobox(row, textvariable=var, width=16,
                              values=list(by_name.keys()), state="readonly")
            cb.pack(side="left")

            def apply_combo(lab=label, n=node, v=var, bn=by_name):
                name = (v.get() or "").strip()
                if name not in bn:
                    messagebox.showerror(
                        "Unknown", "Pick a value from the list.", parent=self)
                    return
                crc = bn[name] & 0xFFFFFFFF
                if lab == "Race":
                    self._apply_race_change(n, crc, name)
                else:
                    apply_node(n, lab, str(crc))


            ttk.Button(row, text="Apply", command=apply_combo).pack(
                side="left", padx=6)
            return var

        def add_gender_row(frame, node):
            row = ttk.Frame(frame)
            row.pack(fill="x", padx=6, pady=2)
            ttk.Label(row, text="Gender:", width=18).pack(side="left")
            cur = ""
            if node is not None:
                cur = GENDER_NAMES.get(int(node["value"]), str(node["value"]))
            var = tk.StringVar(value=cur)
            cb = ttk.Combobox(
                row, textvariable=var, width=16,
                values=list(GENDER_BY_NAME.keys()), state="readonly")
            cb.pack(side="left")

            def apply_gender():
                name = (var.get() or "").strip()
                if name not in GENDER_BY_NAME:
                    messagebox.showerror(
                        "Unknown", "Pick Male or Female.", parent=self)
                    return
                self._apply_gender_change(node, GENDER_BY_NAME[name], name)

            ttk.Button(row, text="Apply", command=apply_gender).pack(
                side="left", padx=6)

        def add_currency_row(frame, label, node, max_value=None, icon=None):
            row = ttk.Frame(frame)
            row.pack(fill="x", padx=6, pady=2)
            lbl = ttk.Label(row, text=label + ":", width=18)
            photo = load_icon_photo(
                named_icon_path("Elemental", icon), size=20,
                master=self) if icon else None
            if photo is not None:
                lbl.configure(image=photo, compound="left")
                lbl.image = photo  # keep a reference
            lbl.pack(side="left")
            var = tk.StringVar(
                value="" if node is None else str(node["value"]))
            ttk.Entry(row, textvariable=var, width=14).pack(side="left")
            ttk.Button(
                row, text="Apply",
                command=lambda: apply_node(node, label, var.get()),
            ).pack(side="left", padx=6)
            if max_value is not None:
                def set_max(v=var, mv=max_value, n=node, lab=label):
                    v.set(str(mv))
                    apply_node(n, lab, str(mv))
                ttk.Button(row, text="Max", command=set_max).pack(
                    side="left", padx=2)
            if node is not None:
                pending_numeric.append((label, node, var))
            return var

        # Name
        nrow = ttk.Frame(info)
        nrow.pack(fill="x", padx=6, pady=2)
        ttk.Label(nrow, text="Name:", width=18).pack(side="left")
        name_var = tk.StringVar(value=name_text)
        ttk.Entry(nrow, textvariable=name_var, width=24).pack(side="left")

        def apply_name():
            if name_field is None:
                messagebox.showerror(
                    "Missing", "No name field on this character.", parent=self)
                return
            new = (name_var.get() or "").strip()
            if not new:
                messagebox.showerror("Empty", "Name cannot be empty.", parent=self)
                return
            raw = bytes(name_field["value"])
            # Keep fixed buffer length; pad with zeros
            encoded = new.encode("utf-8") + b"\x00"
            if len(encoded) > len(raw):
                messagebox.showerror(
                    "Too long",
                    "Name must fit in %d bytes (including null)." % len(raw),
                    parent=self)
                return
            padded = encoded + b"\x00" * (len(raw) - len(encoded))
            try:
                buf = bytearray(self.doc)
                # binary subtype layout: length already in node; patch value bytes
                vstart = name_field["vstart"]
                # value is length(4)+subtype(1)+payload — payload starts vstart+5
                payload_off = vstart + 5
                old_len = name_field["vend"] - payload_off
                if len(padded) != old_len:
                    # fixed-size binary: pad/truncate to old_len
                    if len(padded) < old_len:
                        padded = padded + b"\x00" * (old_len - len(padded))
                    else:
                        padded = padded[:old_len]
                buf[payload_off:payload_off + old_len] = padded
                fresh_nodes, total = bson_parse(buf)
                if total != len(buf):
                    raise ValueError("length mismatch after rename")
                payload = wrap(bytes(buf), self.kind, self.app.cctx)
                target_id = self.e["id"]

                def verify_fn(check):
                    for ee, ddoc, kkind, eerr in iter_docs(
                            check, self.app.dctx):
                        if ee["id"] != target_id or ddoc is None:
                            continue
                        for _, _, text in find_name_fields(ddoc):
                            if text == new:
                                return True
                    return False

                ok, _check = self.app.write_container(
                    target_id, payload, verify_fn=verify_fn,
                    verify_label="rename")
                if ok:
                    self.app.log(
                        "Renamed character to %r. Verified." % new)
                    self.reload()
            except Exception as ex:
                messagebox.showerror("Rename failed", str(ex), parent=self)

        ttk.Button(nrow, text="Apply", command=apply_name).pack(
            side="left", padx=6)

        add_combo_row(info, "Race", race_node, RACE_NAMES, RACE_BY_NAME)
        add_combo_row(info, "Class", class_node, CLASS_NAMES, CLASS_BY_NAME)
        add_entry_row(info, "Level", level_node)
        add_currency_row(info, "Coins", coins_node, max_value=4294967295,
                         icon="Gold Coin")
        add_currency_row(info, "Defender Coins", ac_node,
                         max_value=4294967295, icon="Defence Coin")
        add_gender_row(info, gender_node)

        def apply_all_numeric():
            """Commit every numeric field that differs from the saved value.
            Avoids the old behaviour where Apply on one field reloaded the
            tab and wiped other edits still in the entry boxes.
            """
            changes = []
            for lab, node, var in pending_numeric:
                if node is None:
                    continue
                typed = (var.get() or "").strip()
                if typed == "":
                    continue
                try:
                    new_v = FieldEditor._coerce(node, typed)
                except Exception:
                    continue
                try:
                    old_v = node.get("value")
                    if old_v is not None and int(old_v) == int(new_v):
                        continue
                except Exception:
                    if str(old_v) == str(new_v):
                        continue
                changes.append((lab, node, typed, new_v))
            if not changes:
                messagebox.showinfo(
                    "Nothing to apply",
                    "No changed Level/Coins values to write.",
                    parent=self)
                return
            summary = "\n".join("%s → %r" % (lab, nv) for lab, _n, _t, nv in changes)
            if not messagebox.askyesno(
                    "Apply all",
                    "Write these fields?\n\n%s" % summary,
                    parent=self):
                return
            ok_n = 0
            for lab, node, typed, _nv in changes:
                if apply_node(node, lab, typed, confirm=False):
                    ok_n += 1
            messagebox.showinfo(
                "Apply all",
                "Wrote %d field(s). Other boxes (name/race/class) were left as-is."
                % ok_n,
                parent=self)

        all_row = ttk.Frame(info)
        all_row.pack(fill="x", padx=6, pady=4)
        ttk.Button(
            all_row, text="Apply all Level / Coins…",
            command=apply_all_numeric,
        ).pack(side="left")
        ttk.Label(
            all_row,
            text="(Apply on one field no longer resets the others)",
            foreground="#555",
        ).pack(side="left", padx=8)

# Playtime as days / hours / minutes / seconds (stored as uint32 seconds)
        pt_row = ttk.Frame(info)
        pt_row.pack(fill="x", padx=6, pady=2)
        ttk.Label(pt_row, text="Playtime:", width=18).pack(side="left")
        total_sec = 0
        if playtime_node is not None and playtime_node.get("value") is not None:
            try:
                total_sec = int(playtime_node["value"])
            except (TypeError, ValueError):
                total_sec = 0
        if total_sec < 0 or total_sec == PLAYTIME_SENTINEL:
            # 0xFFFFFFFF is the standard "never set" sentinel for a
            # uint32 — seen on fresh characters. The game reads this as
            # 0, not ~49710 days.
            total_sec = 0
        d0 = total_sec // 86400
        h0 = (total_sec % 86400) // 3600
        m0 = (total_sec % 3600) // 60
        s0 = total_sec % 60
        pt_d = tk.StringVar(value=str(d0))
        pt_h = tk.StringVar(value=str(h0))
        pt_m = tk.StringVar(value=str(m0))
        pt_s = tk.StringVar(value=str(s0))
        for lbl, var, w in (("d", pt_d, 5), ("h", pt_h, 4),
                            ("m", pt_m, 4), ("s", pt_s, 4)):
            ttk.Entry(pt_row, textvariable=var, width=w).pack(side="left")
            ttk.Label(pt_row, text=lbl).pack(side="left", padx=(0, 4))
        max_d = PLAYTIME_MAX_SEC // 86400
        raw_lbl = ttk.Label(
            pt_row,
            text="(= %d s · max %d s ≈ %d d)" % (
                total_sec, PLAYTIME_MAX_SEC, max_d),
            foreground="#666")
        raw_lbl.pack(side="left", padx=4)
        # Modded packs sometimes store inflated playtime; the character
        # select screen can show a different figure than this raw field.
        if total_sec > 365 * 86400:
            ttk.Label(
                pt_row,
                text="  (raw field; in-game select may show less)",
                foreground="#a60",
            ).pack(side="left", padx=2)

        def apply_playtime():
            if playtime_node is None:
                messagebox.showerror(
                    "Missing", "No playtime field in this character.",
                    parent=self)
                return
            try:
                d = max(0, int(pt_d.get() or 0))
                h = max(0, int(pt_h.get() or 0))
                m = max(0, int(pt_m.get() or 0))
                s = max(0, int(pt_s.get() or 0))
            except ValueError:
                messagebox.showerror(
                    "Invalid", "Playtime parts must be integers.",
                    parent=self)
                return
            secs = d * 86400 + h * 3600 + m * 60 + s
            # FFFFFFFF is the "unset" sentinel — refuse it as a written value
            if secs > PLAYTIME_MAX_SEC:
                messagebox.showerror(
                    "Too large",
                    "Playtime max is %d seconds (about %d days).\n"
                    "0xFFFFFFFF is reserved as 'never set' by the game."
                    % (PLAYTIME_MAX_SEC, PLAYTIME_MAX_SEC // 86400),
                    parent=self)
                return
            apply_node(playtime_node, "Playtime", str(secs))

        ttk.Button(pt_row, text="Apply", command=apply_playtime).pack(
            side="left", padx=6)
        if playtime_node is None:
            ttk.Label(pt_row, text="(not in save)",
                      foreground="#a60").pack(side="left", padx=4)

        # ---- Attributes + vitals from Impact Component / AV ----
        impact = find_component(self.nodes, "Impact Component")
        av = None
        if impact:
            for ch in impact.get("children") or []:
                if ch["key"] == "AV":
                    av = ch
                    break

        # Index AV children by resolved short name / full name
        av_by_short = {}
        av_arrays = {}  # "health" / "mana" -> array node
        if av and av.get("children"):
            for n in av["children"]:
                if n.get("children") is not None:
                    # nested health/mana arrays — key is hex of Health/Mana
                    label = av_label(n["key"]) if is_hex_key(n["key"]) else None
                    if label and "health" in label.lower():
                        av_arrays["health"] = n
                    elif label and "mana" in label.lower():
                        av_arrays["mana"] = n
                    else:
                        # try attr name for array keys
                        full = attr_names().get(int(n["key"], 16), "") \
                            if is_hex_key(n["key"]) else ""
                        if full.lower() == "health":
                            av_arrays["health"] = n
                        elif full.lower() == "mana":
                            av_arrays["mana"] = n
                    continue
                if is_hex_key(n["key"]):
                    full = attr_names().get(int(n["key"], 16)) or \
                        AV_KNOWN.get(n["key"].lower())
                    if full:
                        short = ATTR_SHORT.get(full, full)
                        av_by_short[short] = n
                        av_by_short[full] = n

        attrs = ttk.LabelFrame(outer, text="Attributes")
        attrs.pack(fill="x", padx=8, pady=4)
        for short in ("CON", "STR", "AGI", "DEX", "WIS", "INT"):
            node = av_by_short.get(short)
            add_entry_row(attrs, short, node, width=12)
        # level + experience from AV if present
        if av_by_short.get("level"):
            add_entry_row(attrs, "AV Level", av_by_short["level"], width=12)
        exp_node = av_by_short.get("experience")
        if exp_node is None and av:
            for n in av.get("children") or []:
                if is_hex_key(n["key"]) and n.get("children") is None:
                    full = attr_names().get(int(n["key"], 16)) or \
                        AV_KNOWN.get(n["key"].lower())
                    if full and "experience" in full.lower():
                        exp_node = n
                        break
        if exp_node is not None:
            add_entry_row(attrs, "Experience", exp_node, width=12)

        def pack_vital_group(title, array_node):
            box = ttk.LabelFrame(outer, text=title)
            box.pack(fill="x", padx=8, pady=4)
            if not array_node or not array_node.get("children"):
                ttk.Label(box, text="(not present)").pack(anchor="w", padx=6)
                return
            for entry in array_node["children"]:
                if not entry.get("children"):
                    continue
                n_node = v_node = None
                for ch in entry["children"]:
                    if ch["key"] == "N":
                        n_node = ch
                    elif ch["key"] == "V":
                        v_node = ch
                if n_node is None or v_node is None:
                    continue
                full = attr_names().get(int(n_node["value"])) or \
                    stat_field_label(n_node["value"]) or \
                    ("0x%08X" % (int(n_node["value"]) & 0xFFFFFFFF))
                add_entry_row(box, str(full), v_node, width=14)

        pack_vital_group("Health", av_arrays.get("health"))
        pack_vital_group("Mana", av_arrays.get("mana"))

        # ---- Talents (class-specific names) ----
        class_name = ""
        if class_node is not None:
            class_name = CLASS_NAMES.get(
                int(class_node["value"]) & 0xFFFFFFFF, "")
        tree_for_class = TALENT_TREES.get(class_name, {})

        talent_comp = find_component(self.nodes, "Talent Line Component")
        tab = self._tab_talents
        for child in tab.winfo_children():
            child.destroy()
        tcanvas = tk.Canvas(tab, highlightthickness=0)
        tvsb = ttk.Scrollbar(tab, orient="vertical", command=tcanvas.yview)
        talents_body = ttk.Frame(tcanvas)
        talents_body.bind(
            "<Configure>",
            lambda e: tcanvas.configure(scrollregion=tcanvas.bbox("all")))
        tcanvas.create_window((0, 0), window=talents_body, anchor="nw")
        tcanvas.configure(yscrollcommand=tvsb.set)
        tcanvas.pack(side="left", fill="both", expand=True)
        tvsb.pack(side="right", fill="y")

        def wheel(ev):
            up = ev.num == 4 or ev.delta > 0
            tcanvas.yview_scroll(-3 if up else 3, "units")

        def wheel_on(_ev):
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                tcanvas.bind_all(seq, wheel)

        def wheel_off(_ev):
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                tcanvas.unbind_all(seq)

        tcanvas.bind("<Enter>", wheel_on)
        tcanvas.bind("<Leave>", wheel_off)

        active = ttk.LabelFrame(talents_body, text="Active talents")
        active.pack(fill="x", padx=8, pady=4)
        ttk.Label(active, textvariable=self._talent_summary,
                  justify="left", wraplength=620).pack(anchor="w", padx=6,
                                                       pady=4)

        tbox = ttk.LabelFrame(
            talents_body,
            text="Talent line%s" % (" — %s" % class_name if class_name else ""))
        tbox.pack(fill="x", padx=8, pady=4)
        tls = None
        if talent_comp:
            for n in _walk(talent_comp):
                if n.get("key") == "talentLineSelection" and \
                        n.get("children") is not None:
                    tls = n
                    break
        if not tls or not tls.get("children"):
            ttk.Label(tbox, text="(no talent selections)").pack(
                anchor="w", padx=6, pady=4)
        else:
            if not tree_for_class:
                ttk.Label(
                    tbox,
                    text="Set Class above to load named talents "
                         "(Ranger / Warrior / Mage / Rogue / Druid).",
                    foreground="#666",
                ).pack(anchor="w", padx=6, pady=2)
            # Keep talent icon PhotoImage refs on the frame
            tbox._talent_photos = []
            ttk.Label(
                tbox,
                text="Click a talent to select it (gold border = current). "
                     "Apply writes the choice.",
                foreground="#555",
            ).pack(anchor="w", padx=6, pady=(2, 4))

            def _talent_photo(cls_name, talent_name, size=40):
                path = talent_icon_path(cls_name, talent_name) if cls_name else None
                photo = load_icon_photo(path, size=size, master=self) if path else None
                if photo is not None:
                    tbox._talent_photos.append(photo)
                return photo

            for entry in tls["children"]:
                if not entry.get("children"):
                    continue
                lvl = sel = None
                for ch in entry["children"]:
                    if ch["key"] == "level":
                        lvl = ch
                    elif ch["key"] == "selection":
                        sel = ch
                if lvl is None or sel is None:
                    continue
                level = int(lvl["value"])
                options = tree_for_class.get(level, [])
                cur_idx = int(sel["value"])
                row = ttk.Frame(tbox)
                row.pack(fill="x", padx=6, pady=4)
                ttk.Label(row, text="L%d" % level, width=4,
                          font=("TkDefaultFont", 10, "bold")).pack(
                    side="left", padx=(0, 6))

                if not options:
                    var = tk.StringVar(value=str(cur_idx))
                    ttk.Entry(row, textvariable=var, width=8).pack(side="left")
                    ttk.Button(
                        row, text="Apply",
                        command=lambda n=sel, v=var: apply_node(
                            n, "Talent selection", v.get())
                    ).pack(side="left", padx=6)
                    continue

                # One cell per option — selected gets a gold-style ring
                # (tk highlight background). Click updates selection index.
                choice_var = tk.IntVar(value=cur_idx if 0 <= cur_idx < len(options) else 0)
                cells = []

                def _refresh_rings(cells=cells, cv=choice_var):
                    sel_i = cv.get()
                    for i, (fr, _btn) in enumerate(cells):
                        if i == sel_i:
                            fr.configure(
                                highlightbackground="#c9a227",
                                highlightcolor="#c9a227",
                                highlightthickness=3,
                                bd=0)
                        else:
                            fr.configure(
                                highlightbackground="#c8c8c8",
                                highlightcolor="#c8c8c8",
                                highlightthickness=1,
                                bd=0)

                for oi, oname in enumerate(options):
                    cell = tk.Frame(row, bg="#f5f0e6", padx=4, pady=4)
                    cell.pack(side="left", padx=4)
                    photo = _talent_photo(class_name, oname, size=44)
                    if photo is not None:
                        img_btn = tk.Label(cell, image=photo, bg="#f5f0e6",
                                           cursor="hand2")
                    else:
                        img_btn = tk.Label(
                            cell, text="·", width=4, height=2,
                            bg="#f5f0e6", cursor="hand2")
                    img_btn.pack()
                    name_lbl = tk.Label(
                        cell, text=oname, bg="#f5f0e6",
                        font=("TkDefaultFont", 8), wraplength=90,
                        justify="center", cursor="hand2")
                    name_lbl.pack()
                    for w in (cell, img_btn, name_lbl):
                        add_hover_text(w, TALENT_INFO.get(oname, ""))
                    cells.append((cell, img_btn))

                    def _pick(idx=oi, cv=choice_var, refresh=_refresh_rings):
                        cv.set(idx)
                        refresh()

                    # Bind with defaults so each level keeps its own handler
                    img_btn.bind("<Button-1>", lambda e, p=_pick: p())
                    name_lbl.bind("<Button-1>", lambda e, p=_pick: p())
                    cell.bind("<Button-1>", lambda e, p=_pick: p())

                _refresh_rings()

                def apply_talent(n=sel, cv=choice_var, opts=options, lv=level):
                    idx = int(cv.get())
                    if not 0 <= idx < len(opts):
                        return
                    if apply_node(n, "Talent L%d" % lv, str(idx)):
                        soft_refresh_doc()
                        self._talent_summary.set(self._active_talent_text())

                ttk.Button(row, text="Apply",
                           command=apply_talent).pack(side="left", padx=8)

        # Catch-all: any other scalar AV fields not already shown
        other = ttk.LabelFrame(outer, text="Other stats")
        other.pack(fill="x", padx=8, pady=(4, 12))
        shown = set()
        for short in ("CON", "STR", "AGI", "DEX", "WIS", "INT", "level",
                      "attribute points"):
            n = av_by_short.get(short)
            if n:
                shown.add(id(n))
        if exp_node is not None:
            shown.add(id(exp_node))
        if av and av.get("children"):
            for n in display_order(av["children"]):
                if n.get("children") is not None:
                    continue
                if id(n) in shown:
                    continue
                label = av_label(n["key"]) if is_hex_key(n["key"]) else n["key"]
                if not label:
                    label = n["key"]
                # skip pure cooldown noise at the bottom of the list unless useful
                add_entry_row(other, label, n, width=14)
        else:
            ttk.Label(other, text="(no Impact/AV block)").pack(
                anchor="w", padx=6)

    # -- Backpack / Hotbar ---------------------------------------------


    def _apply_race_change(self, race_node, new_crc, race_name):
        """Change raceCRC and best-effort appearance fields.

        Only rewriting raceCRC leaves Elf modelIds/textureIds on a Human
        (and vice versa), which is what "corrupts" the character in-game.
        We also set effectPackageIndex when known, and copy model/texture/
        color Id *and* CRC binaries from another character in this file with
        the same class + target race when one exists. Id arrays index into
        the CRC category lists — copying only Ids leaves the old race's
        categories and produces the "says Human, still looks Elf" result.

        There are two independent representations of the same selections:
          - customization/{modelIds,textureIds,colorIds,effectPackageIndex,
            modelCRCs,textureCRCs,colorCRCs} under CharacterSetup
          - PlayerCustomizationSelectorCRCs/{modelCRCs,textureCRCs,
            colorCRCs,effectPackageCRC} under ServerPlayerControlComponent
        Both must stay in sync; a mismatch is a strong candidate for the
        in-game "Corrupted Character" detection.
        """
        if race_node is None:
            messagebox.showerror("Missing", "No raceCRC field.", parent=self)
            return
        if not self._ensure_char_write_target():
            return
        new_crc = int(new_crc) & 0xFFFFFFFF
        old_crc = int(race_node.get("value") or 0) & 0xFFFFFFFF
        if old_crc == new_crc:
            messagebox.showinfo("Race", "Already %s." % race_name, parent=self)
            return

        # Locate customization siblings
        custom = None
        for n in _walk(self.nodes):
            if n is race_node:
                continue
        # walk parent: race_node path ends with customization
        path = race_node.get("path")
        # find customization node containing this raceCRC
        for n in _walk(self.nodes):
            if n.get("key") != "customization" or not n.get("children"):
                continue
            kids = {ch["key"]: ch for ch in n["children"]}
            if kids.get("raceCRC") is race_node or (
                    kids.get("raceCRC")
                    and kids["raceCRC"].get("vstart") == race_node.get("vstart")):
                custom = n
                break
        if custom is None:
            # fallback: any customization under CharacterSetup
            for n in _walk(self.nodes):
                if n.get("key") == "customization" and n.get("children"):
                    path_s = str(n.get("path") or "")
                    if "CharacterSetup" in path_s:
                        custom = n
                        break

        kids = {}
        if custom is not None:
            kids = {ch["key"]: ch for ch in custom["children"]}

        # Parallel CRC block: ServerPlayerControlComponent/
        # PlayerCustomizationSelectorCRCs/{modelCRCs,textureCRCs,colorCRCs,
        # effectPackageCRC}. Independent of the customization/ Id+CRC arrays.
        kids_selector = {}
        for n in _walk(self.nodes):
            if n.get("key") == "PlayerCustomizationSelectorCRCs" and n.get("children"):
                kids_selector = {ch["key"]: ch for ch in n["children"]}
                break

        # Current class / gender for matching donor
        class_crc = None
        gender = None
        if kids.get("classCRC") is not None:
            class_crc = int(kids["classCRC"]["value"]) & 0xFFFFFFFF
        for n in _walk(self.nodes):
            if n.get("key") == "gender" and n.get("children") is None:
                path_s = str(n.get("path") or "")
                if "CharacterSetup" in path_s:
                    gender = int(n["value"])
                    break

        donor = None  # dict of binary fields from customization of another CHAR
        donor_selector = None  # parallel PlayerCustomizationSelectorCRCs kids
        donor_label = None  # for log: entity id / slot
        try:
            for ee, ddoc, kkind, eerr in iter_docs(
                    self.app.container, self.app.dctx):
                if ee["id"] == self.e["id"] or ddoc is None:
                    continue
                try:
                    nnodes, _ = bson_parse(ddoc)
                except Exception:
                    continue
                slot = character_slot_id(ddoc)
                for n in _walk(nnodes):
                    if n.get("key") != "customization" or not n.get("children"):
                        continue
                    path_s = str(n.get("path") or "")
                    if "CharacterSetup" not in path_s:
                        continue
                    k2 = {ch["key"]: ch for ch in n["children"]}
                    if "raceCRC" not in k2:
                        continue
                    if (int(k2["raceCRC"]["value"]) & 0xFFFFFFFF) != new_crc:
                        continue
                    # Prefer same class; if target class unknown, still accept race match
                    if class_crc is not None:
                        if "classCRC" not in k2:
                            continue
                        if (int(k2["classCRC"]["value"]) & 0xFFFFFFFF) != class_crc:
                            continue
                    # gender match optional
                    donor = k2
                    donor_label = "entity %s" % ee.get("id")
                    if slot is not None:
                        donor_label += " (slot %s)" % slot
                    # Grab the donor's parallel SelectorCRCs block from the
                    # same entity document (not from customization).
                    for sn in _walk(nnodes):
                        if (sn.get("key") == "PlayerCustomizationSelectorCRCs"
                                and sn.get("children")):
                            donor_selector = {
                                ch["key"]: ch for ch in sn["children"]}
                            break
                    break
                if donor:
                    break
        except Exception as ex:
            self.app.log("Race donor search: %s" % ex)

        edits = [(race_node, new_crc)]
        notes = ["raceCRC → %s (0x%08X)" % (race_name, new_crc)]

        # effectPackageIndex — prefer donor (class+race accurate) over the
        # coarse RACE_EFFECT_PACKAGE table (e.g. Human Warrior is 1, not 4).
        eff = kids.get("effectPackageIndex")
        if donor and eff is not None and "effectPackageIndex" in donor:
            try:
                donor_eff = int(donor["effectPackageIndex"]["value"])
                edits.append((eff, donor_eff))
                notes.append(
                    "copied effectPackageIndex=%d from donor" % donor_eff)
            except (TypeError, ValueError, KeyError):
                pass
        else:
            want_eff = RACE_EFFECT_PACKAGE.get(new_crc)
            if eff is not None and want_eff is not None:
                edits.append((eff, int(want_eff)))
                notes.append("effectPackageIndex → %d (fallback table)" % want_eff)

        # Copy appearance binaries from donor when present.
        # modelIds[i] indexes into the category named by modelCRCs[i] (same
        # for texture/color) — copying only the Id arrays leaves the old
        # race's CRC categories in place and is exactly the "says Human,
        # still looks Elf" failure mode. Copy both Id and CRC arrays.
        if donor:
            if donor_label:
                notes.append("donor: %s" % donor_label)
            for key in (
                    "modelIds", "textureIds", "colorIds",
                    "modelCRCs", "textureCRCs", "colorCRCs"):
                src_n = donor.get(key)
                dst_n = kids.get(key)
                if src_n is None or dst_n is None:
                    if src_n is not None and dst_n is None:
                        notes.append("%s present on donor but missing on target — skipped" % key)
                    continue
                if not isinstance(src_n.get("value"), (bytes, bytearray)):
                    continue
                if not isinstance(dst_n.get("value"), (bytes, bytearray)):
                    continue
                # Only copy when byte lengths match (avoids document-size shift)
                if len(bytes(src_n["value"])) != len(bytes(dst_n["value"])):
                    notes.append(
                        "%s length mismatch (donor %d vs %d) — skipped"
                        % (key, len(bytes(src_n["value"])),
                           len(bytes(dst_n["value"]))))
                    continue
                edits.append((dst_n, bytes(src_n["value"])))
                notes.append("copied %s from donor" % key)

            # Second representation: PlayerCustomizationSelectorCRCs.
            # Same appearance selections, stored as full CRC hashes rather
            # than index bytes. Leaving this on the old race while
            # customization/ is updated is a strong candidate for the
            # in-game "Corrupted Character" check.
            if donor_selector and kids_selector:
                for key in ("modelCRCs", "textureCRCs", "colorCRCs"):
                    src_n = donor_selector.get(key)
                    dst_n = kids_selector.get(key)
                    if src_n is None or dst_n is None:
                        if src_n is not None and dst_n is None:
                            notes.append(
                                "SelectorCRCs.%s present on donor but "
                                "missing on target — skipped" % key)
                        continue
                    if not isinstance(src_n.get("value"), (bytes, bytearray)):
                        continue
                    if not isinstance(dst_n.get("value"), (bytes, bytearray)):
                        continue
                    if len(bytes(src_n["value"])) != len(bytes(dst_n["value"])):
                        notes.append(
                            "SelectorCRCs.%s length mismatch (donor %d vs %d) "
                            "— skipped"
                            % (key, len(bytes(src_n["value"])),
                               len(bytes(dst_n["value"]))))
                        continue
                    edits.append((dst_n, bytes(src_n["value"])))
                    notes.append("copied SelectorCRCs.%s from donor" % key)
                # effectPackageCRC is a scalar hash (type 0x14), not a byte blob
                if ("effectPackageCRC" in donor_selector
                        and "effectPackageCRC" in kids_selector):
                    try:
                        src_ep = donor_selector["effectPackageCRC"]["value"]
                        dst_ep = kids_selector["effectPackageCRC"]
                        edits.append((dst_ep, int(src_ep) & 0xFFFFFFFF))
                        notes.append(
                            "copied SelectorCRCs.effectPackageCRC from donor")
                    except (TypeError, ValueError, KeyError):
                        pass
            elif donor_selector and not kids_selector:
                notes.append(
                    "donor has PlayerCustomizationSelectorCRCs but target "
                    "does not — skipped selector copy")
            elif kids_selector and not donor_selector:
                notes.append(
                    "target has PlayerCustomizationSelectorCRCs but donor "
                    "does not — selector block left unchanged")
        else:
            notes.append(
                "No same class+race donor in this file — only CRC/effect "
                "updated. Appearance may still look wrong until you "
                "re-customize in-game.")

        msg = "Change race to %s?\n\n%s" % (race_name, "\n".join(notes))
        if not messagebox.askyesno("Confirm race change", msg, parent=self):
            return
        ok = self.app.commit_bson_edits(
            self.e, self.doc, self.kind, edits,
            verify_label="race → %s" % race_name)
        if ok:
            self.app.log("Race change: " + "; ".join(notes))
            self.reload()
        else:
            messagebox.showerror(
                "Race change failed",
                "Write/verify failed — see log. Restore .bak if needed.",
                parent=self)


    def _apply_gender_change(self, gender_node, new_gender, gender_name):
        """Change gender and the appearance bytes that actually show it.

        Writing only the scalar `gender` field (0/1) does not change the
        visible model - the body/face is selected by the first 4 bytes
        of customization.modelIds, mirrored in customization.modelCRCs
        and PlayerCustomizationSelectorCRCs.modelCRCs (two independent
        representations of the same selections - see
        _apply_race_change's docstring for why both must stay in sync).

        Byte-diffing matched Male/Female character pairs across Human
        and Elf confirmed a clean, race-independent split:
            modelIds byte 0-3: gender (41 02 27 34 male / 91 02 93 65 female)
            modelIds byte 4-7: hair/race - untouched by a gender change
        modelIds is therefore always set from GENDER_MODEL_PREFIX
        directly - no donor needed for that part.

        PlayerCustomizationSelectorCRCs.modelCRCs, read as eight 4-byte
        chunks, moves chunks 0/2/3 with gender the same way, but there's
        no known universal constant for those CRC chunks (unlike the
        modelIds prefix), so THAT part still prefers a real donor -
        another character in this save whose own modelIds prefix
        confidently matches the target gender - and copies only the
        donor's gender-linked chunks. Neither this character's nor the
        donor's hair/race bytes/chunks are ever touched. Without a
        donor, modelIds still gets updated (the part that actually
        changes the visible model); only the CRC mirrors are left as-is.

        customization.modelCRCs is assumed to mirror the identical
        chunk layout (it's the other representation of the same
        selection per _apply_race_change), though that specific mirror
        was not independently byte-diffed the way modelIds and the
        PlayerCustomizationSelectorCRCs copy were - the confirmation
        note says so explicitly when this touches it.
        """
        if gender_node is None:
            messagebox.showerror("Missing", "No gender field.", parent=self)
            return
        if not self._ensure_char_write_target():
            return
        new_gender = int(new_gender)

        # Locate this character's customization + SelectorCRCs siblings,
        # same lookup pattern as _apply_race_change.
        custom = None
        for n in _walk(self.nodes):
            if n.get("key") != "customization" or not n.get("children"):
                continue
            if "CharacterSetup" in str(n.get("path") or ""):
                custom = n
                break
        kids = {}
        if custom is not None:
            kids = {ch["key"]: ch for ch in custom["children"]}

        kids_selector = {}
        for n in _walk(self.nodes):
            if (n.get("key") == "PlayerCustomizationSelectorCRCs"
                    and n.get("children")):
                kids_selector = {ch["key"]: ch for ch in n["children"]}
                break

        model_ids_node = kids.get("modelIds")
        if model_ids_node is None or not isinstance(
                model_ids_node.get("value"), (bytes, bytearray)):
            messagebox.showerror(
                "Missing",
                "No customization.modelIds field on this character - "
                "can't safely change the visible model.", parent=self)
            return
        cur_model_bytes = bytes(model_ids_node["value"])
        cur_model_crcs_node = kids.get("modelCRCs")
        cur_selector_crcs_node = kids_selector.get("modelCRCs")

        # Find a donor: another character in this file whose OWN
        # modelIds prefix confidently matches the target gender.
        donor_model_bytes = None
        donor_model_crcs_bytes = None
        donor_selector_crcs_bytes = None
        donor_label = None
        try:
            for ee, ddoc, kkind, eerr in iter_docs(
                    self.app.container, self.app.dctx):
                if ee["id"] == self.e["id"] or ddoc is None:
                    continue
                try:
                    nnodes, _ = bson_parse(ddoc)
                except Exception:
                    continue
                d_custom = None
                for n in _walk(nnodes):
                    if n.get("key") != "customization" or not n.get("children"):
                        continue
                    if "CharacterSetup" not in str(n.get("path") or ""):
                        continue
                    d_custom = n
                    break
                if d_custom is None:
                    continue
                dk = {ch["key"]: ch for ch in d_custom["children"]}
                dmi = dk.get("modelIds")
                if dmi is None or not isinstance(
                        dmi.get("value"), (bytes, bytearray)):
                    continue
                dmi_bytes = bytes(dmi["value"])
                if _model_prefix_gender(dmi_bytes) != new_gender:
                    continue
                donor_model_bytes = dmi_bytes
                dmc = dk.get("modelCRCs")
                if dmc is not None and isinstance(
                        dmc.get("value"), (bytes, bytearray)):
                    donor_model_crcs_bytes = bytes(dmc["value"])
                slot = character_slot_id(ddoc)
                donor_label = "entity %s" % ee.get("id")
                if slot is not None:
                    donor_label += " (slot %s)" % slot
                for sn in _walk(nnodes):
                    if (sn.get("key") == "PlayerCustomizationSelectorCRCs"
                            and sn.get("children")):
                        dsel = {ch["key"]: ch for ch in sn["children"]}
                        dsc = dsel.get("modelCRCs")
                        if dsc is not None and isinstance(
                                dsc.get("value"), (bytes, bytearray)):
                            donor_selector_crcs_bytes = bytes(dsc["value"])
                        break
                break
        except Exception as ex:
            self.app.log("Gender donor search: %s" % ex)

        edits = [(gender_node, new_gender)]
        notes = ["gender -> %s" % gender_name]

        def _swap_chunks(dst_node, donor_bytes, label, confirmed):
            if dst_node is None or donor_bytes is None:
                return
            if not isinstance(dst_node.get("value"), (bytes, bytearray)):
                return
            cur = bytes(dst_node["value"])
            if len(cur) != 32 or len(donor_bytes) != 32:
                notes.append(
                    "%s: unexpected length (want 32, got %d/%d) — "
                    "skipped" % (label, len(cur), len(donor_bytes)))
                return
            chunks = [bytearray(cur[i * 4:(i + 1) * 4]) for i in range(8)]
            dchunks = [donor_bytes[i * 4:(i + 1) * 4] for i in range(8)]
            changed = False
            for ci in GENDER_SELECTOR_CHUNKS:
                if bytes(chunks[ci]) != dchunks[ci]:
                    chunks[ci] = bytearray(dchunks[ci])
                    changed = True
            if changed:
                new_bytes = b"".join(bytes(c) for c in chunks)
                edits.append((dst_node, new_bytes))
                tag = "confirmed" if confirmed else "assumed same layout"
                notes.append(
                    "%s chunks %s -> donor's (%s)" % (
                        label,
                        ",".join(str(c) for c in GENDER_SELECTOR_CHUNKS),
                        tag))

        # modelIds bytes 0-3: always use the confirmed universal constant,
        # never gated behind finding a donor - this was the actual bug
        # behind "the gender button does nothing" when there's no other-
        # gender character in the same save to copy from. GENDER_MODEL_
        # PREFIX is confirmed race-independent (see its own comment), so
        # it needs no donor at all, unlike the CRC mirrors below.
        new_model_bytes = GENDER_MODEL_PREFIX[new_gender] + cur_model_bytes[4:]
        if new_model_bytes != cur_model_bytes:
            edits.append((model_ids_node, new_model_bytes))
            notes.append(
                "modelIds bytes 0-3 -> %s (confirmed constant), hair/race "
                "bytes unchanged" % gender_name)
        else:
            notes.append("modelIds already matched %s" % gender_name)

        # The CRC mirrors have no known universal constant (unlike
        # modelIds above), so they still genuinely need a real same-file
        # donor of the target gender - this part can't work without one.
        _swap_chunks(
            cur_selector_crcs_node, donor_selector_crcs_bytes,
            "PlayerCustomizationSelectorCRCs.modelCRCs",
            confirmed=True)
        _swap_chunks(
            cur_model_crcs_node, donor_model_crcs_bytes,
            "customization.modelCRCs",
            confirmed=False)
        if donor_model_bytes is None:
            notes.append(
                "No same-file character confidently identified as %s (by "
                "modelIds prefix), so the modelCRCs/SelectorCRCs CRC "
                "mirrors couldn't be updated - there's no known universal "
                "constant for those the way there is for modelIds. The "
                "visible model itself is still changed by the modelIds "
                "edit above." % gender_name)

        msg = "Change gender to %s?\n\n%s" % (gender_name, "\n".join(notes))
        if not messagebox.askyesno("Confirm gender change", msg, parent=self):
            return
        ok = self.app.commit_bson_edits(
            self.e, self.doc, self.kind, edits,
            verify_label="gender -> %s" % gender_name)
        if ok:
            self.app.log("Gender change: " + "; ".join(notes))
            self.reload()
        else:
            messagebox.showerror(
                "Gender change failed",
                "Write/verify failed — see log. Restore .bak if needed.",
                parent=self)


    def _build_bags_tab(self):
        parent = self._tab_bags
        self._bags_nb = ttk.Notebook(parent)
        self._bags_nb.pack(fill="both", expand=True, padx=4, pady=4)

        # Backpack
        ibp = find_normal_bag_array(self.nodes, "IBP", self.inv_root)
        filled = len(inventory_slot_map(ibp))
        frame = ttk.Frame(self._bags_nb)
        self._bags_nb.add(frame, text="Backpack (%d/%d)" % (filled, 40))
        self._build_bag_list(frame, "IBP", slot_limit=40, arr_override=ibp)

        # Resolve both IAB mirrors, then swap when both differ — path ranking
        # is inverted on many real saves (CookiestMonster Warrior, etc.).
        a = find_normal_bag_array(self.nodes, "IAB", self.inv_root)
        b = find_creative_hotbar_array(self.nodes, a)
        if a is not None and b is not None:
            if _iab_signature(a) != _iab_signature(b):
                a, b = b, a
            else:
                b = None
        normal_iab, creative_iab = a, b

        filled = len(inventory_slot_map(normal_iab))
        frame = ttk.Frame(self._bags_nb)
        self._bags_nb.add(frame, text="Hotbar (%d/%d)" % (filled, 8))
        self._build_bag_list(frame, "IAB", slot_limit=8, arr_override=normal_iab)

        if creative_iab is not None:
            filled = len(inventory_slot_map(creative_iab))
            frame = ttk.Frame(self._bags_nb)
            self._bags_nb.add(frame, text="Creative Hotbar (%d/8)" % filled)
            note = ttk.Label(
                frame,
                text="Creative-mode block bar. Adventure weapons/tools are "
                     "on the Hotbar tab. Backpack is shared.",
                foreground="#555", wraplength=720)
            note.pack(anchor="w", padx=6, pady=(6, 0))
            self._build_bag_list(frame, "IAB", slot_limit=8,
                                arr_override=creative_iab)

    def _remove_bag_entries(self, array_key, entries, arr_override=None):
        if not self._ensure_char_write_target():
            return False

        """Delete one or more inventory entries from a bag array.

        arr_override: exact array node (needed for Creative Hotbar so we
        do not delete from the normal IAB by mistake).
        """
        if not entries:
            return False
        arr = arr_override or find_normal_bag_array(
            self.nodes, array_key, self.inv_root)
        if arr is None:
            messagebox.showerror("Missing", "No %s array." % array_key,
                                 parent=self)
            return False
        try:
            slots_before = inventory_slot_map(arr)
            expected_filled = max(0, len(slots_before) - len(entries))
            # Capture path of the array so verify hits the same mirror
            arr_path = arr.get("path")

            buf = bytearray(self.doc)
            # Remove highest estart first so earlier offsets stay valid.
            ordered = sorted(
                entries,
                key=lambda n: n.get("estart", 0),
                reverse=True)
            for child in ordered:
                bson_remove_element(buf, arr, child)
            fresh_nodes, total = bson_parse(buf)
            if total != len(buf):
                raise ValueError("length mismatch after remove")
            payload = wrap(bytes(buf), self.kind, self.app.cctx)
            target_id = self.e["id"]

            def verify_fn(check):
                for ee, ddoc, kkind, eerr in iter_docs(check, self.app.dctx):
                    if ee["id"] != target_id or ddoc is None:
                        continue
                    try:
                        fresh = bson_parse(ddoc)[0]
                    except Exception:
                        return False
                    fresh_arr = None
                    if arr_path:
                        fresh_arr = bson_find(fresh, arr_path)
                    if fresh_arr is None or fresh_arr.get("children") is None:
                        # Fall back: any array with this key matching count
                        for n in _walk(fresh):
                            if (n.get("key") == array_key
                                    and n.get("children") is not None
                                    and len(inventory_slot_map(n))
                                    == expected_filled):
                                return True
                        return False
                    return len(inventory_slot_map(fresh_arr)) == expected_filled
                return False

            ok, _check = self.app.write_container(
                target_id, payload, verify_fn=verify_fn,
                verify_label="bag delete")
            if ok:
                self.app.log("Removed %d item(s) from %s. Verified: CRCs "
                             "valid, slot count matches."
                             % (len(entries), array_key))
                self.reload()
            return ok
        except Exception as ex:
            messagebox.showerror("Delete failed", str(ex), parent=self)
            return False

    def _build_bag_list(self, parent, array_key, slot_limit=40,
                        arr_override=None):
        arr = arr_override or find_normal_bag_array(
            self.nodes, array_key, self.inv_root)
        slots = inventory_slot_map(arr)
        filled = len(slots)

        hdr = ttk.Frame(parent)
        hdr.pack(fill="x", padx=6, pady=(6, 0))
        ttk.Label(
            hdr,
            text="%d item%s · capacity %d  ·  Ctrl+click multi-select · "
                 "Del removes"
                 % (filled, "" if filled == 1 else "s", slot_limit),
        ).pack(side="left")

        # #0 = icon + slot# (same fix as Armor: no data-col text through icons)
        cols = ("name", "category", "stack", "cap")
        tree = ttk.Treeview(parent, columns=cols, show="tree headings",
                            height=16, selectmode="extended",
                            style="Icon.Treeview")
        tree.heading("#0", text="Slot")
        tree.column("#0", width=70, minwidth=60, stretch=False, anchor="w")
        for col, text, w in (("name", "Item", 300),
                             ("category", "Category", 140),
                             ("stack", "Stack", 70),
                             ("cap", "Max", 60)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=6, pady=4)

        tree._icon_photos = []
        row_meta = {}
        # Only list occupied slots — empties are not items.
        for si in sorted(slots):
            if si >= slot_limit:
                continue
            entry = slots[si]
            fields = item_entry_fields(entry)
            ii = fields.get("II")
            sc = fields.get("SC")
            crc = _as_u32(ii.get("value")) if ii else None
            if sc is not None:
                stack = sc["value"]
            else:
                stack = 1
            cap = item_max_stack(crc) if crc is not None else ""
            rec = item_record_for_crc(crc) if crc is not None else None
            label = (item_name_for_crc(crc) if crc is not None else None) \
                or "(unknown item)"
            cat = (rec or {}).get("category") or ""
            photo = icon_photo_for_crc(crc, size=30, master=self)
            if photo is not None:
                tree._icon_photos.append(photo)
            iid = tree.insert(
                "", "end", text="  %d" % (si + 1), image=photo or "",
                values=(label, cat, stack, cap))
            row_meta[iid] = (si, entry, fields)

        btns = ttk.Frame(parent)
        btns.pack(fill="x", padx=6, pady=4)

        def change_item():
            sel = tree.selection()
            if not sel or sel[0] not in row_meta:
                return
            si, entry, fields = row_meta[sel[0]]
            ii = fields.get("II")
            bind = _as_u32(ii.get("value")) if ii else None
            self._item_picker(
                title="Change item in slot %d" % (si + 1),
                categories=None,
                on_pick=lambda rec: self._set_bag_item(
                    array_key, si, entry, fields, rec))

        def edit_stack():
            sel = tree.selection()
            if not sel or sel[0] not in row_meta:
                return
            si, entry, fields = row_meta[sel[0]]
            sc = fields.get("SC")
            if sc is None:
                messagebox.showinfo("No stack",
                                    "This slot holds a unique item, "
                                    "not a stack count.", parent=self)
                return
            ii = fields.get("II")
            crc = ii["value"] if ii else 0
            cap = item_max_stack(crc)
            dlg = tk.Toplevel(self)
            dlg.title("Stack slot %d (cap %d)" % (si + 1, cap))
            var = tk.StringVar(value=str(sc["value"]))
            ttk.Label(dlg, text="New stack (1–%d recommended):" % cap)\
                .pack(padx=10, pady=(10, 2))
            ttk.Entry(dlg, textvariable=var, width=12).pack(padx=10)

            def apply():
                try:
                    v = int(var.get().strip(), 0)
                except ValueError:
                    messagebox.showerror("Bad value", "Enter an integer.",
                                         parent=dlg)
                    return
                if v < 0 or v > 65535:
                    messagebox.showerror("Out of range",
                                         "Stack is uint16 (0–65535).",
                                         parent=dlg)
                    return
                if v > cap:
                    if not messagebox.askyesno(
                            "Above cap",
                            "Item cap is %d; the game may clamp this. "
                            "Write %d anyway?" % (cap, v), parent=dlg):
                        return
                if self.app.commit_bson_edit(self.e, self.doc, self.kind,
                                             sc, v):
                    dlg.destroy()
                    self.reload()

            ttk.Button(dlg, text="Apply", command=apply).pack(pady=8)

        def delete_selected(_evt=None):
            sel = [s for s in tree.selection() if s in row_meta]
            if not sel:
                return
            entries = [row_meta[s][1] for s in sel if row_meta[s][1] is not None]
            if not entries:
                return
            if not messagebox.askyesno(
                    "Delete items",
                    "Remove %d item(s) from the inventory?\n"
                    "This deletes the slot entry (not just zero the stack)."
                    % len(entries), parent=self):
                return
            self._remove_bag_entries(array_key, entries, arr_override=arr)

        def select_all(_evt=None):
            tree.selection_set(tree.get_children())
            return "break"

        def add_item():
            used = set(slots)
            si = 0
            while si in used and si < slot_limit:
                si += 1
            if si >= slot_limit:
                messagebox.showinfo(
                    "Full",
                    "All %d slots are full." % slot_limit, parent=self)
                return
            self._item_picker(
                title="Add item to slot %d" % (si + 1),
                categories=None,
                on_pick=lambda rec, ak=array_key, s=si, a=arr:
                    self._set_equip_slot(ak, s, None, rec, arr_override=a))


        ttk.Button(btns, text="Change item…",
                   command=change_item).pack(side="left")
        ttk.Button(btns, text="Edit stack…",
                   command=edit_stack).pack(side="left", padx=6)
        ttk.Button(btns, text="Delete selected",
                   command=delete_selected).pack(side="left", padx=6)
        ttk.Button(btns, text="Add into empty slot…",
                   command=add_item).pack(side="left", padx=6)

        def on_bag_double(evt):
            # Double-click the Stack column to edit count; otherwise change item
            col = tree.identify_column(evt.x)
            # #0 icon+slot, #1 name, #2 category, #3 stack, #4 cap
            if col == "#3":
                edit_stack()
            else:
                change_item()

        tree.bind("<Double-1>", on_bag_double)
        tree.bind("<Delete>", delete_selected)
        tree.bind("<BackSpace>", delete_selected)
        tree.bind("<Control-a>", select_all)
        tree.bind("<Control-A>", select_all)

    def _set_bag_item(self, array_key, si, entry, fields, rec):
        if not self._ensure_char_write_target():
            return

        """Change II on a bag/hotbar slot.

        Creative hotbar is duplicated under Server Inventory IAB and
        Player Inventory CV/IAB. Writing only one mirror is why edits
        looked correct in the tool then snapped back in-game.
        """
        crc = _as_u32((rec or {}).get("hash"))
        if crc is None:
            messagebox.showerror(
                "No hash",
                "That item has no hash in the item table and cannot be "
                "written into the save.",
                parent=self)
            return

        edits = []
        if array_key == "IAB":
            normal = find_normal_bag_array(
                self.nodes, "IAB", self.inv_root)
            creative_arrs = find_creative_hotbar_arrays(self.nodes, normal)
            path_s = str(entry.get("path") or "")
            is_creative = (
                "Server Inventory" in path_s
                or "CV[" in path_s
                or any(
                    inventory_slot_map(a).get(si) is entry
                    for a in creative_arrs)
            )
            if is_creative and creative_arrs:
                for a in creative_arrs:
                    slots = inventory_slot_map(a)
                    if si not in slots:
                        continue
                    f = item_entry_fields(slots[si])
                    ii = f.get("II")
                    if ii is not None:
                        edits.append((ii, crc))
                    sc = f.get("SC")
                    if sc is not None and int(sc.get("value") or 0) == 0:
                        edits.append((sc, 1))
                self.app.log(
                    "Creative hotbar: syncing SI=%d across %d IAB mirror(s)"
                    % (si, len(creative_arrs)))
            else:
                ii = fields.get("II")
                if ii is None:
                    messagebox.showerror(
                        "No II field",
                        "This slot has no item hash field to write.",
                        parent=self)
                    return
                edits.append((ii, crc))
                sc = fields.get("SC")
                if sc is not None and int(sc.get("value") or 0) == 0:
                    edits.append((sc, 1))
        else:
            ii = fields.get("II")
            if ii is None:
                messagebox.showerror(
                    "No II field",
                    "This slot has no item hash field to write.",
                    parent=self)
                return
            edits.append((ii, crc))
            sc = fields.get("SC")
            if sc is not None and int(sc.get("value") or 0) == 0:
                edits.append((sc, 1))

        if not edits:
            messagebox.showerror(
                "Nothing to write",
                "Could not find II fields for this slot.",
                parent=self)
            return
        ok = self.app.commit_bson_edits(
            self.e, self.doc, self.kind, edits,
            verify_label="set %s slot %d (%d field(s))"
            % (array_key, si + 1, len(edits)))
        if ok:
            self.app.log(
                "Set %s[%d] -> %s (0x%08X)  fields=%d"
                % (array_key, si,
                   (rec or {}).get("name") or "?", crc & 0xFFFFFFFF,
                   len(edits)))
            self.reload()
        else:
            messagebox.showerror(
                "Change failed",
                "Could not write the new item into the save.\n"
                "Check the log for CRC / verification details.\n\n"
                "Make sure the character file (01...) is the loaded save, "
                "not a universe/world file.",
                parent=self)


    def _build_recipes_tab(self):
        parent = self._tab_recipes
        ttk.Label(
            parent,
            text="knownRecipeIds: packed recipe-ID CRCs (NOT item-table "
                 "'Recipe for X' hashes). List is sorted by name. "
                 "Change / Add / Remove rewrite the blob like inventory "
                 "edits. Select rows and Copy ID (Ctrl+C) for serials.",
        ).pack(anchor="w", padx=8, pady=6)

        recipe_bin = None
        for n in _walk(self.nodes):
            if n["key"] == "knownRecipeIds" and n.get("value") is not None:
                recipe_bin = n
                break

        cols = ("name", "id", "slot")
        tree = ttk.Treeview(parent, columns=cols, show="headings",
                            height=16, selectmode="extended")
        for col, text, w in (("name", "Recipe", 380),
                             ("id", "Serial / ID", 110),
                             ("slot", "Save #", 60)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)

        # iid -> (save_index, crc)
        row_meta = {}

        def copy_selected(_evt=None):
            sel = tree.selection()
            if not sel:
                return
            pieces = []
            for iid in sel:
                meta = row_meta.get(iid)
                if meta:
                    pieces.append("0x%08X" % meta[1])
                else:
                    vals = tree.item(iid, "values")
                    if vals and len(vals) > 1:
                        pieces.append(str(vals[1]))
            if not pieces:
                return
            text = "\n".join(pieces)
            try:
                self.clipboard_clear()
                self.clipboard_append(text)
                self.update_idletasks()
                self.app.log("Copied recipe id(s): %s" % text.replace("\n", ", "))
            except Exception as ex:
                messagebox.showerror("Copy failed", str(ex), parent=self)

        def change_recipe():
            sel = tree.selection()
            if not sel or sel[0] not in row_meta or recipe_bin is None:
                return
            save_idx, old_crc = row_meta[sel[0]]
            self._recipe_picker(
                title="Change recipe (save #%d)" % (save_idx + 1),
                on_pick=lambda new_crc: self._set_recipe_at(
                    recipe_bin, save_idx, new_crc),
                exclude=None)

        def add_recipe():
            if recipe_bin is None:
                messagebox.showinfo(
                    "No field",
                    "This character has no knownRecipeIds field to write.",
                    parent=self)
                return
            existing = set(parse_recipe_ids(recipe_bin["value"]))
            self._recipe_picker(
                title="Add unlocked recipe",
                on_pick=lambda new_crc: self._add_recipe(recipe_bin, new_crc),
                exclude=existing)

        def add_all_known():
            if recipe_bin is None:
                messagebox.showinfo(
                    "No field",
                    "This character has no knownRecipeIds field to write.",
                    parent=self)
                return
            self._add_all_known_recipes(recipe_bin)

        def remove_selected(_evt=None):
            if recipe_bin is None:
                return
            sel = [s for s in tree.selection() if s in row_meta]
            if not sel:
                return
            indices = sorted(
                (row_meta[s][0] for s in sel), reverse=True)
            names = []
            for s in sel:
                vals = tree.item(s, "values")
                names.append(vals[0] if vals else "?")
            if not messagebox.askyesno(
                    "Remove recipes",
                    "Remove %d recipe(s) from knownRecipeIds?\n\n%s"
                    % (len(indices), "\n".join(names[:12])
                       + ("\n…" if len(names) > 12 else "")),
                    parent=self):
                return
            self._remove_recipes_at(recipe_bin, indices)

        def select_all(_evt=None):
            tree.selection_set(tree.get_children())
            return "break"

        def name_unmapped():
            sel = tree.selection()
            if not sel or sel[0] not in row_meta:
                messagebox.showinfo(
                    "Select a recipe",
                    "Select an \"(unmapped) 0x…\" row first.", parent=self)
                return
            _save_idx, crc = row_meta[sel[0]]
            label = recipe_label_for_id(crc)
            if not label.startswith("0x"):
                messagebox.showinfo(
                    "Already named",
                    "0x%08X is already mapped to:\n%s" % (crc, label),
                    parent=self)
                return
            self._name_recipe_serial_dialog(
                crc, on_named=lambda _c, _n: self.reload())

        btns = ttk.Frame(parent)
        btns.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Button(btns, text="Change…", command=change_recipe).pack(
            side="left")
        ttk.Button(btns, text="Add…", command=add_recipe).pack(
            side="left", padx=6)
        ttk.Button(btns, text="Add all known…",
                   command=add_all_known).pack(side="left", padx=6)
        ttk.Button(btns, text="Remove selected",
                   command=remove_selected).pack(side="left", padx=6)
        ttk.Button(btns, text="Copy ID", command=copy_selected).pack(
            side="left", padx=6)
        ttk.Label(
            btns,
            text="  Double-click to change · Del removes · IDs are recipe "
                 "serials (not item hashes)",
            foreground="#555",
        ).pack(side="left")
        tree.bind("<Control-c>", copy_selected)
        tree.bind("<Control-C>", copy_selected)
        tree.bind("<Double-1>", lambda _e: change_recipe())
        tree.bind("<Delete>", remove_selected)
        tree.bind("<BackSpace>", remove_selected)
        tree.bind("<Control-a>", select_all)
        tree.bind("<Control-A>", select_all)

        if recipe_bin is None:
            tree.insert("", "end", values=("(no knownRecipeIds field)", "", ""))
            return

        ids = parse_recipe_ids(recipe_bin["value"])
        if not ids:
            tree.insert("", "end", values=("(no recipes unlocked)", "", ""))
            return

        # Build (display_name, crc, save_index) then sort by name so the
        # list is readable. Save # column still shows original blob order.
        rows = []
        for i, crc in enumerate(ids):
            crc = int(crc) & 0xFFFFFFFF
            if crc == 0:
                continue  # padding / empty slot from a prior shrink
            name = recipe_label_for_id(crc)
            if name.startswith("0x"):
                display = "(unmapped)  0x%08X" % crc
                sort_key = "\xff" + ("%08X" % crc)  # unmapped after named
            else:
                display = name.split("  (0x")[0]
                sort_key = display.lower()
            rows.append((sort_key, display, crc, i))
        rows.sort(key=lambda r: r[0])

        for _sk, display, crc, save_idx in rows:
            hex_id = "0x%08X" % crc
            iid = tree.insert(
                "", "end", values=(display, hex_id, save_idx + 1))
            row_meta[iid] = (save_idx, crc)

    def _pack_recipe_ids(self, ids):
        """Pack a list of uint32 recipe serials into knownRecipeIds bytes."""
        out = bytearray()
        for crc in ids:
            out += struct.pack("<I", int(crc) & 0xFFFFFFFF)
        return bytes(out)

    def _set_recipe_at(self, recipe_bin, save_idx, new_crc):
        if not self._ensure_char_write_target():
            return
        ids = parse_recipe_ids(recipe_bin["value"])
        if save_idx < 0 or save_idx >= len(ids):
            messagebox.showerror("Bad index", "Recipe slot out of range.",
                                 parent=self)
            return
        new_crc = int(new_crc) & 0xFFFFFFFF
        if ids[save_idx] == new_crc:
            return
        ids[save_idx] = new_crc
        blob = self._pack_recipe_ids(ids)
        if self.app.commit_bson_edit(
                self.e, self.doc, self.kind, recipe_bin, blob):
            self.app.log("Recipe slot %d → 0x%08X (%s)" % (
                save_idx + 1, new_crc, recipe_label_for_id(new_crc)))
            self.reload()

    def _add_recipe(self, recipe_bin, new_crc):
        if not self._ensure_char_write_target():
            return
        new_crc = int(new_crc) & 0xFFFFFFFF
        ids = parse_recipe_ids(recipe_bin["value"])
        # Drop trailing zero padding left by older shrinks
        while ids and ids[-1] == 0:
            ids.pop()
        if new_crc in ids:
            messagebox.showinfo(
                "Already unlocked",
                "0x%08X (%s) is already in knownRecipeIds."
                % (new_crc, recipe_label_for_id(new_crc)),
                parent=self)
            return
        ids.append(new_crc)
        blob = self._pack_recipe_ids(ids)
        if self.app.commit_bson_edit(
                self.e, self.doc, self.kind, recipe_bin, blob):
            self.app.log("Added recipe 0x%08X (%s)" % (
                new_crc, recipe_label_for_id(new_crc)))
            self.reload()

    def _add_all_known_recipes(self, recipe_bin):
        """Unlock every recipe serial this tool has a name for - the
        built-in seed table plus anything confirmed via "Name unmapped…"
        and persisted to pk_recipe_id_names.json. One rebuild/write/
        verify for the whole batch, same shape as "max all stacks",
        instead of one write per recipe.
        """
        if not self._ensure_char_write_target():
            return
        known = recipe_id_names()  # built-in seed + pk_recipe_id_names.json
        if not known:
            messagebox.showinfo(
                "No known recipes",
                "No named recipe serials yet - pk_recipe_id_names.json "
                "is empty and the built-in table has nothing either. "
                "Use \"Name unmapped…\" to build this list up first.",
                parent=self)
            return
        ids = parse_recipe_ids(recipe_bin["value"])
        while ids and ids[-1] == 0:
            ids.pop()
        have = set(ids)
        to_add = sorted(crc for crc in known if crc not in have)
        if not to_add:
            messagebox.showinfo(
                "Nothing to add",
                "Every named recipe (%d) is already unlocked." % len(known),
                parent=self)
            return
        preview = "\n".join(
            "0x%08X  %s" % (crc, known[crc]) for crc in to_add[:12])
        if len(to_add) > 12:
            preview += "\n… and %d more" % (len(to_add) - 12)
        if not messagebox.askyesno(
                "Add all known recipes",
                "Add %d recipe(s) from pk_recipe_id_names.json that "
                "aren't already unlocked?\n\n%s" % (len(to_add), preview),
                parent=self):
            return
        ids.extend(to_add)
        blob = self._pack_recipe_ids(ids)
        if self.app.commit_bson_edit(
                self.e, self.doc, self.kind, recipe_bin, blob):
            self.app.log(
                "Added %d known recipe(s) in one write: %s"
                % (len(to_add),
                   ", ".join("0x%08X" % c for c in to_add[:8])
                   + ("…" if len(to_add) > 8 else "")))
            self.reload()

    def _remove_recipes_at(self, recipe_bin, indices_desc):
        """indices_desc: save indices sorted high→low so pops stay valid."""
        if not self._ensure_char_write_target():
            return
        ids = parse_recipe_ids(recipe_bin["value"])
        removed = []
        for idx in indices_desc:
            if 0 <= idx < len(ids):
                removed.append(ids.pop(idx))
        # Strip trailing zeros
        while ids and ids[-1] == 0:
            ids.pop()
        blob = self._pack_recipe_ids(ids)
        if self.app.commit_bson_edit(
                self.e, self.doc, self.kind, recipe_bin, blob):
            self.app.log("Removed %d recipe(s): %s" % (
                len(removed),
                ", ".join("0x%08X" % c for c in removed[:8])
                + ("…" if len(removed) > 8 else "")))
            self.reload()

    def _recipe_picker(self, title, on_pick, exclude=None):
        """Searchable list of known recipe serials (+ raw hex entry).

        Recipe serials are a different CRC space from item-table
        'Recipe for X' hashes. Only mapped serials (seed set + anything
        confirmed via "Name this serial…") or a typed 0x… serial can be
        written into knownRecipeIds.
        """
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.geometry("580x480")
        info = ttk.Label(dlg, text="", wraplength=560, justify="left")
        info.pack(anchor="w", padx=8, pady=6)
        qvar = tk.StringVar()
        entry = ttk.Entry(dlg, textvariable=qvar)
        entry.pack(fill="x", padx=8, pady=4)
        entry.focus_set()
        status = ttk.Label(dlg, text="", foreground="#555")
        status.pack(anchor="w", padx=8)
        lb = tk.Listbox(dlg, font=("Courier New", 9))
        lb.pack(fill="both", expand=True, padx=8, pady=4)
        rows = []  # list of (crc, label)
        state = {"raw_crc": None, "raw_mapped": True}

        def _tokens_match(q, blob):
            """Substring match, or every whitespace token appears in blob."""
            if not q:
                return True
            if q in blob:
                return True
            toks = [t for t in q.split() if t]
            return bool(toks) and all(t in blob for t in toks)

        def refresh(*_a):
            names = recipe_id_names()
            info.config(
                text="Mapped recipe serials only (not item-table hashes). "
                     "Clear the box to see all %d known IDs, or type part "
                     "of a name / a raw 0x… serial. Typed serials with no "
                     "name yet can be labeled with \"Name this serial…\" "
                     "below." % len(names))
            lb.delete(0, "end")
            del rows[:]
            q = (qvar.get() or "").strip().lower()
            # Raw hex serial → always offer as a direct pick
            raw_crc = None
            qs = q[2:] if q.startswith("0x") else q
            if qs and all(c in "0123456789abcdef" for c in qs) and len(qs) >= 6:
                try:
                    raw_crc = int(qs, 16) & 0xFFFFFFFF
                except ValueError:
                    raw_crc = None
            state["raw_crc"] = raw_crc
            state["raw_mapped"] = raw_crc in names if raw_crc is not None else True
            name_btn.config(
                state=("normal" if (raw_crc is not None
                                    and not state["raw_mapped"])
                       else "disabled"))
            if raw_crc is not None:
                if exclude is None or raw_crc not in exclude:
                    label = recipe_label_for_id(raw_crc)
                    rows.append((raw_crc, label))
                    lb.insert("end", "0x%08X  %s  (typed serial)" % (
                        raw_crc, label))

            items = sorted(names.items(), key=lambda kv: kv[1].lower())
            for crc, name in items:
                if exclude is not None and crc in exclude:
                    continue
                blob = ("%s %08x" % (name, crc)).lower()
                if raw_crc is not None:
                    # hex query: only keep exact serial unless name also matches
                    if crc != raw_crc and not _tokens_match(q, blob):
                        continue
                elif not _tokens_match(q, blob):
                    continue
                rows.append((crc, name))
                lb.insert("end", "0x%08X  %s" % (crc, name))

            n = len(rows)
            if n == 0:
                status.config(
                    text="No matches among %d mapped serials. Clear the "
                         "search or type a full 0x… serial."
                         % len(names))
            else:
                status.config(
                    text="%d match%s · double-click or Use selected"
                         % (n, "" if n == 1 else "es"))

        def pick(_evt=None):
            sel = lb.curselection()
            if not sel:
                return
            crc, _label = rows[sel[0]]
            dlg.destroy()
            try:
                on_pick(crc)
            except Exception as ex:
                messagebox.showerror("Recipe edit failed", str(ex),
                                     parent=self)

        def name_this_serial():
            crc = state["raw_crc"]
            if crc is None or state["raw_mapped"]:
                return
            self._name_recipe_serial_dialog(
                crc, on_named=lambda _c, _n: refresh())

        qvar.trace_add("write", refresh)
        lb.bind("<Double-1>", pick)
        entry.bind("<Return>", pick)
        btns = ttk.Frame(dlg)
        btns.pack(pady=8)
        ttk.Button(btns, text="Use selected", command=pick).pack(
            side="left")
        name_btn = ttk.Button(btns, text="Name this serial…",
                              command=name_this_serial, state="disabled")
        name_btn.pack(side="left", padx=6)
        refresh()

    def _name_recipe_serial_dialog(self, crc, on_named=None):
        """Confirm + persist a name for an unmapped recipe-ID serial.

        Search list is built from recipe_item_table_names() (the "Recipe
        for X" names already in item_table.json) plus a free-text
        fallback for the rare case the right name isn't in that list.
        Saved via add_recipe_id_name() so it's remembered next time -
        recipe serials are a different CRC space from item-table hashes
        (see RECIPE_ID_NAMES above), so this pairing can only ever be a
        human confirmation, never an automatic lookup.
        """
        crc = int(crc) & 0xFFFFFFFF
        pool = recipe_item_table_names()

        dlg = tk.Toplevel(self)
        dlg.title("Name recipe serial 0x%08X" % crc)
        dlg.geometry("560x440")
        ttk.Label(
            dlg,
            text="0x%08X isn't mapped yet. Pick the matching \"Recipe "
                 "for X\" name below (%d known from item_table_merged."
                 "json), or type it if it's not in the list. Saved to "
                 "%s so it's remembered next time."
                 % (crc, len(pool), RECIPE_ID_NAMES_FILE),
            wraplength=520, justify="left",
        ).pack(anchor="w", padx=8, pady=6)

        qvar = tk.StringVar()
        entry = ttk.Entry(dlg, textvariable=qvar)
        entry.pack(fill="x", padx=8, pady=4)
        entry.focus_set()
        status = ttk.Label(dlg, text="", foreground="#555")
        status.pack(anchor="w", padx=8)
        lb = tk.Listbox(dlg, font=("Courier New", 9))
        lb.pack(fill="both", expand=True, padx=8, pady=4)
        rows = []  # names currently listed

        def refresh(*_a):
            lb.delete(0, "end")
            del rows[:]
            q = (qvar.get() or "").strip().lower()
            for name in pool:
                if q and q not in name.lower():
                    continue
                rows.append(name)
                lb.insert("end", name)
            status.config(
                text="%d match%s · double-click / Use selected, or type "
                     "an exact name and Confirm typed name"
                     % (len(rows), "" if len(rows) == 1 else "es"))

        def confirm(name):
            name = (name or "").strip()
            if not name:
                messagebox.showinfo("No name", "Type or pick a name first.",
                                    parent=dlg)
                return
            try:
                add_recipe_id_name(crc, name, log_fn=self.app.log)
            except Exception as ex:
                messagebox.showerror("Save failed", str(ex), parent=dlg)
                return
            dlg.destroy()
            if on_named:
                try:
                    on_named(crc, name)
                except Exception:
                    pass

        def use_selected(_evt=None):
            sel = lb.curselection()
            if not sel:
                return
            confirm(rows[sel[0]])

        qvar.trace_add("write", refresh)
        lb.bind("<Double-1>", use_selected)
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=8, pady=8)
        ttk.Button(btns, text="Use selected", command=use_selected).pack(
            side="left")
        ttk.Button(btns, text="Confirm typed name",
                   command=lambda: confirm(qvar.get())).pack(
            side="left", padx=6)
        refresh()

    def _build_quests_tab(self):
        parent = self._tab_quests
        ttk.Label(
            parent,
            text="Quest Component QB field: each QID is a per-island quest "
                 "graph node (not a personal log). Known names include the "
                 "Basics / Elise / Rupert starter chain. Display only — "
                 "the game re-evaluates quest state on load.",
            foreground="#555", wraplength=720,
        ).pack(anchor="w", padx=8, pady=6)

        qb_node = None
        for n in _walk(self.nodes):
            if n.get("key") == "QB" and n.get("value") is not None:
                qb_node = n
                break

        cols = ("qid", "name", "status")
        tree = ttk.Treeview(parent, columns=cols, show="headings",
                            height=16, selectmode="browse")
        for col, text, w in (
                ("qid", "QID", 120),
                ("name", "Name", 280),
                ("status", "Status", 140)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=4)

        if qb_node is None:
            tree.insert("", "end", values=("", "", "(no QB field)"))
            return

        ok, info = decode_quest_blob(qb_node["value"])
        if not ok:
            tree.insert(
                "", "end",
                values=("", "", "decode failed: %s" % info.get("error")))
            return

        quests = info.get("quests") or []
        if not quests:
            tree.insert(
                "", "end",
                values=("", "", "QB %d bytes, decompressed %s - no QID entries found"
                        % (info.get("raw_len", 0),
                           info.get("decompressed_len", "?"))))
            for s in (info.get("strings") or [])[:40]:
                tree.insert("", "end", values=("", s, ""))
            return

        status_label = {
            "Started": "Active",
            "Finalized": "Completed",
            "Available": "Available",
            "PreconditionFailed": "Locked",
        }
        for q in sorted(quests, key=lambda x: x.get("qid") or 0):
            qid = q.get("qid")
            qid_s = ("0x%08X" % qid) if qid is not None else ""
            name = QUEST_QID_NAMES.get(qid, "") if qid is not None else ""
            raw_state = q.get("state") or ""
            status = status_label.get(raw_state, raw_state)
            tree.insert("", "end", values=(qid_s, name, status))


    def _sum_equip_affixes(self, slots):
        """Aggregate affix strings from equipped IEQ slots."""
        import re as _re
        totals = {}  # (name, is percent) -> [sum, name as written]
        other = []
        defence = 0
        for si, entry in (slots or {}).items():
            if entry is None:
                continue
            ii = item_entry_fields(entry).get("II")
            if not ii:
                continue
            crc = int(ii["value"]) & 0xFFFFFFFF
            rec, stats = item_stats_for_crc(crc)
            if stats.get("defence") is not None:
                defence += int(stats["defence"])
            for a in (stats.get("affixes") or []):
                m = _re.match(r"\+(\d+)(%?)\s+(.+)$", a)
                if not m:
                    other.append(a)
                    continue
                key = (m.group(3).lower(), m.group(2))
                totals.setdefault(key, [0, m.group(3)])[0] += int(m.group(1))
        lines = ["Defence: %d" % defence] if defence else []
        for (_key, pct), (total, name) in totals.items():
            lines.append("+%d%s %s" % (total, pct, name))
        return lines + other

    def _active_talent_text(self):
        """One 'Name - effect' line per selected talent."""
        cls = character_class_name(self.nodes)
        tree = TALENT_TREES.get(cls, {})
        comp = find_component(self.nodes, "Talent Line Component")
        picks = {}
        for n in _walk(comp) if comp else []:
            if n.get("key") != "talentLineSelection":
                continue
            for entry in n.get("children") or []:
                f = {c["key"]: c.get("value")
                     for c in entry.get("children") or []}
                if "level" in f and "selection" in f:
                    picks[int(f["level"])] = int(f["selection"])
        lines = []
        for level in sorted(picks):
            options = tree.get(level, [])
            if 0 <= picks[level] < len(options):
                name = options[picks[level]]
                lines.append("%s - %s" % (name, TALENT_INFO.get(name, "")))
        return "\n".join(lines) or "(none)"

    def _apply_loadout_wizard(self, class_hint=None):
        """Ask DLC / armor / weapons / talents, then write the build."""
        if not self._ensure_char_write_target():
            return
        # Detect class
        class_name = class_hint or character_class_name(self.nodes)
        if class_name not in BUILD_LOADOUTS:
            messagebox.showerror(
                "No class",
                "Pick a class loadout on the Loadouts tab first, or set "
                "character class.",
                parent=self)
            return
        pack = BUILD_LOADOUTS[class_name]
        has_dlc = messagebox.askyesno(
            "DLC",
            "Do you have the Rogues and Rifts DLC?",
            parent=self)
        lo = pack.get("dlc" if has_dlc else "no_dlc")
        if not lo:
            messagebox.showinfo(
                "No build",
                "%s has no No-DLC loadout — need DLC for this class."
                % class_name, parent=self)
            return
        do_armor = messagebox.askyesno(
            "Armor", "Do you want all armor changed?", parent=self)
        do_weapons = messagebox.askyesno(
            "Weapons", "Do you want weapons changed?", parent=self)
        do_talents = messagebox.askyesno(
            "Talents", "Do you want talents changed?", parent=self)
        summary = "%s\\n\\nArmor: %s\\nWeapons: %s\\nTalents: %s\\nLevel → 30" % (
            lo.get("title"), do_armor, do_weapons, do_talents)
        if not messagebox.askyesno("Confirm loadout", summary, parent=self):
            return
        self._apply_loadout(lo, class_name, do_armor, do_weapons, do_talents)

    def _apply_loadout(self, lo, class_name, do_armor, do_weapons, do_talents):
        """Write loadout pieces into the character document."""
        if not self._ensure_char_write_target():
            return
        # Level 30
        level_node = None
        for n in _walk(self.nodes):
            if n.get("key") == "level" and n.get("children") is None:
                # prefer CharacterSetup.level over talent levels
                path = str(n.get("path") or "")
                if "CharacterSetup" in path or level_node is None:
                    if "talent" not in path.lower():
                        level_node = n
        if level_node is not None:
            self.app.commit_bson_edit(
                self.e, self.doc, self.kind, level_node, 30)
            # refresh doc after write
            fresh = self.app.doc_for_entry_id(self.e["id"])
            if fresh:
                self.e, self.doc, self.kind, self.nodes = fresh
                self.inv_root = (
                    find_component(self.nodes, "Player Inventory Component")
                    or find_component(self.nodes, "Server Inventory Component")
                    or self.nodes)

        if do_armor:
            armor = lo.get("armor") or {}
            arr = find_named_array(self.inv_root, "IEQ") or find_named_array(
                self.nodes, "IEQ")
            for si, h in sorted(armor.items()):
                rec = item_record_for_crc(h) or {"hash": h, "name": item_name_for_crc(h)}
                slots = inventory_slot_map(arr)
                entry = slots.get(si)
                self._set_equip_slot("IEQ", si, entry, rec, arr_override=arr)
                fresh = self.app.doc_for_entry_id(self.e["id"])
                if fresh:
                    self.e, self.doc, self.kind, self.nodes = fresh
                    self.inv_root = (
                        find_component(self.nodes, "Player Inventory Component")
                        or find_component(
                            self.nodes, "Server Inventory Component")
                        or self.nodes)
                    arr = find_named_array(self.inv_root, "IEQ") or \
                        find_named_array(self.nodes, "IEQ")

        if do_weapons:
            weapons = [w for w in (lo.get("weapons") or []) if w]
            iab = find_normal_bag_array(self.nodes, "IAB", self.inv_root)
            ibp = find_normal_bag_array(self.nodes, "IBP", self.inv_root)
            placed = 0
            for h in weapons:
                rec = item_record_for_crc(h) or {
                    "hash": h, "name": item_name_for_crc(h)}
                # prefer empty hotbar, then backpack
                target = None
                si = None
                for arr, limit in ((iab, 8), (ibp, 40)):
                    if arr is None:
                        continue
                    used = set(inventory_slot_map(arr))
                    for cand in range(limit):
                        if cand not in used:
                            target, si = arr, cand
                            break
                    if target is not None:
                        break
                if target is None:
                    messagebox.showinfo(
                        "No empty slots",
                        "No empty hotbar/backpack slots left for:\\n%s\\n"
                        "Clear a slot and re-apply weapons."
                        % (rec.get("name") or h),
                        parent=self)
                    break
                self._set_equip_slot(
                    "IAB" if target is iab else "IBP",
                    si, None, rec, arr_override=target)
                placed += 1
                fresh = self.app.doc_for_entry_id(self.e["id"])
                if fresh:
                    self.e, self.doc, self.kind, self.nodes = fresh
                    self.inv_root = (
                        find_component(self.nodes, "Player Inventory Component")
                        or find_component(
                            self.nodes, "Server Inventory Component")
                        or self.nodes)
                    iab = find_normal_bag_array(
                        self.nodes, "IAB", self.inv_root)
                    ibp = find_normal_bag_array(
                        self.nodes, "IBP", self.inv_root)
            self.app.log("Loadout weapons placed: %d" % placed)

        if do_talents:
            tals = lo.get("talents") or {}
            # Find talentLineSelection array entries
            for n in _walk(self.nodes):
                if n.get("key") != "talentLineSelection":
                    continue
                if not n.get("children"):
                    continue
                for entry in n["children"]:
                    if not entry.get("children"):
                        continue
                    lv = sel = None
                    for ch in entry["children"]:
                        if ch["key"] == "level":
                            lv = ch
                        elif ch["key"] == "selection":
                            sel = ch
                    if lv is None or sel is None:
                        continue
                    level = int(lv["value"])
                    if level in tals:
                        self.app.commit_bson_edit(
                            self.e, self.doc, self.kind, sel, int(tals[level]))
                        fresh = self.app.doc_for_entry_id(self.e["id"])
                        if fresh:
                            self.e, self.doc, self.kind, self.nodes = fresh
            self.app.log("Loadout talents applied for %s" % class_name)

        messagebox.showinfo(
            "Loadout",
            "Finished applying %s.\\nReload the character in-game."
            % (lo.get("title") or class_name),
            parent=self)
        self.reload()

    def _item_picker(self, title, categories, on_pick, bind_crc=None):
        """Searchable item list. Hashes come from item_table.json.

        When icons/ has been downloaded (Download icons…), shows a live
        preview of Items/<item_id>.png and an elemental badge from the
        description (Type Earth → Poison.png, Water, Fire, Light,
        Electro, Dark).
        """
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.geometry("640x480")
        has_icons = icons_available()
        tip = ("Select an item (hash is fixed in the item table). "
               "Double-click or Use selected.")
        if not has_icons:
            tip += ("  —  No icons yet: use Characters → Download icons… "
                    "(≈110 MB from the icons release).")
        ttk.Label(dlg, text=tip, wraplength=600).pack(
            anchor="w", padx=8, pady=6)
        qvar = tk.StringVar()
        ttk.Entry(dlg, textvariable=qvar).pack(fill="x", padx=8, pady=4)

        body = ttk.Frame(dlg)
        body.pack(fill="both", expand=True, padx=8, pady=4)
        lb = tk.Listbox(body, font=("Courier New", 9))
        lb.pack(side="left", fill="both", expand=True)
        preview = ttk.Frame(body, width=120)
        preview.pack(side="right", fill="y", padx=(8, 0))
        preview.pack_propagate(False)
        icon_lbl = ttk.Label(preview)
        icon_lbl.pack(pady=(4, 2))
        elem_lbl = ttk.Label(preview)
        elem_lbl.pack(pady=2)
        talent_fr = ttk.Frame(preview)
        talent_fr.pack(pady=2)
        meta_lbl = ttk.Label(preview, text="", wraplength=110,
                             justify="center", foreground="#555")
        meta_lbl.pack(pady=4)
        # Keep PhotoImage refs so GC does not drop them
        preview._photos = []

        rows = []

        def show_preview(rec):
            preview._photos = []
            icon_lbl.configure(image="", text="")
            elem_lbl.configure(image="", text="")
            meta_lbl.configure(text="")
            for child in talent_fr.winfo_children():
                child.destroy()
            if not rec:
                return
            iid = item_id_for_rec(rec)
            name = str(rec.get("name") or "")
            desc = str(rec.get("description") or "")
            bits = []
            if iid is not None:
                bits.append("id %d" % iid)
            elem_name = elemental_type_from_description(desc)
            if elem_name:
                bits.append(elem_name.replace(".png", ""))
            meta_lbl.configure(text="\n".join(bits) if bits else name[:40])
            if has_icons and iid is not None:
                path = item_icon_path(iid)
                photo = load_icon_photo(path, size=64, master=dlg)
                if photo is not None:
                    preview._photos.append(photo)
                    icon_lbl.configure(image=photo, text="")
                else:
                    icon_lbl.configure(text="(no icon)")
            for talent in item_talents_in(desc):
                tphoto = load_icon_photo(
                    named_icon_path("Item Talents", talent),
                    size=28, master=dlg) if has_icons else None
                if tphoto is not None:
                    preview._photos.append(tphoto)
                    ttk.Label(talent_fr, text=talent, image=tphoto,
                              compound="top").pack()
            epath = elemental_icon_path(desc) if has_icons else None
            if epath:
                ephoto = load_icon_photo(epath, size=28, master=dlg)
                if ephoto is not None:
                    preview._photos.append(ephoto)
                    elem_lbl.configure(image=ephoto, text="")

        def on_select(_evt=None):
            sel = lb.curselection()
            if not sel or sel[0] >= len(rows):
                show_preview(None)
                return
            show_preview(rows[sel[0]])

        def refresh(*_a):
            lb.delete(0, "end")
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
                blob = ("%s %s %s %08x" % (search_name(rec), cat, h, h)).lower()
                if q and q not in blob:
                    continue
                rows.append(rec)
                mark = ""
                if has_icons:
                    iid = item_id_for_rec(rec)
                    if iid is not None and item_icon_path(iid):
                        mark = "◆ "
                    else:
                        mark = "  "
                elem = elemental_type_from_description(
                    rec.get("description") or "")
                elem_tag = ""
                if elem:
                    elem_tag = " [%s]" % elem.replace(".png", "")[:8]
                lb.insert("end", "%s%-34s  %-12s%s" % (
                    mark, name[:34], cat[:12], elem_tag))
                n += 1
                if n >= 500:
                    break
            if rows:
                lb.selection_set(0)
                show_preview(rows[0])
            else:
                show_preview(None)

        def pick(_evt=None):
            sel = lb.curselection()
            if not sel:
                return
            rec = rows[sel[0]]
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
        lb.bind("<Double-1>", pick)
        lb.bind("<<ListboxSelect>>", on_select)
        ttk.Button(dlg, text="Use selected", command=pick).pack(pady=8)
        refresh()


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
