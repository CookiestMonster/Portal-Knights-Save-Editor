"""Item table lookups for pk_save_editor.py.

Loads item_table.json from this folder and answers "what is this hash?".
Change lookup behaviour here; the editor only imports from this module.
"""
import json
import os

ITEM_TABLE_FILE = "item_table.json"

# The editor sets this to its GitHub downloader, used if the file is missing.
remote_fetcher = None

_ITEM_TABLE = None
_ITEM_TABLE_PATH = None
_ITEM_BY_HASH = None       # hash -> preferred single record
_ITEM_BY_HASH_ALL = None   # hash -> list of all records (dup hashes)


def _here(filename):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)


# Confidence tags used to be shown in the UI ("??", "gap-filled"). Those
# are research notes, not useful to players — names are shown plain.
CONFIDENCE_TAG = {
    "exact": "", "high": "", "medium": "", "low": "",
    "gap-filled": "", "unmatched": "",
}


def _as_u32(value):
    """Coerce a hash / II / CRC to uint32, or None if missing/invalid."""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            value = value.strip()
            if not value or value.lower() in ("none", "null", "nan", "inf",
                                              "+inf", "-inf"):
                return None
            return int(value, 0) & 0xFFFFFFFF
        if isinstance(value, float):
            import math
            if not math.isfinite(value):
                return None
            value = int(value)
        return int(value) & 0xFFFFFFFF
    except (TypeError, ValueError, OverflowError):
        return None


def _s(value):
    """Safe string for display / .lower() — never crashes on float/None."""
    if value is None:
        return ""
    if isinstance(value, float):
        import math
        if not math.isfinite(value):
            return ""
    return str(value)


def _table_index_of(rec):
    """table_index from a row, or None if missing."""
    v = rec.get("table_index")
    if v is None:
        v = rec.get("index")
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def search_name(rec_or_name):
    """Lower-case text to search: the name plus any other spellings.

    Takes a table row, or just a display name.
    """
    if isinstance(rec_or_name, dict):
        rec = rec_or_name
        names = [_s(rec.get("name"))] + list(rec.get("aliases") or [])
    else:
        name = _s(rec_or_name)
        names = [name]
        for rec in item_table():
            if rec.get("aliases") and rec.get("name") == name:
                names += rec["aliases"]
                break
    return " / ".join(names).lower()


def item_table_path():
    """Always use item_table.json next to pk_save_editor.py.

    Never fall back to cwd — that was writing a different file than the
    one the user was watching in Explorer.
    """
    global _ITEM_TABLE_PATH
    path = os.path.abspath(_here(ITEM_TABLE_FILE))
    _ITEM_TABLE_PATH = path
    return path


def item_table():
    """The full item table (list of dicts), or [] if the file is missing."""
    global _ITEM_TABLE, _ITEM_TABLE_PATH
    if _ITEM_TABLE is None:
        path = item_table_path()
        if not os.path.isfile(path):
            if remote_fetcher:
                remote_fetcher(ITEM_TABLE_FILE)
            path = item_table_path()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                _ITEM_TABLE = json.load(fh)
            _ITEM_TABLE_PATH = os.path.abspath(path)
        except Exception:
            _ITEM_TABLE = []
        # Sanitize bad JSON values (hash_hex: inf, "null", etc.)
        if isinstance(_ITEM_TABLE, list):
            for rec in _ITEM_TABLE:
                if not isinstance(rec, dict):
                    continue
                h = _as_u32(rec.get("hash"))
                hx = rec.get("hash_hex")
                if h is not None:
                    rec["hash"] = h
                    rec["hash_hex"] = "%08x" % h
                else:
                    rec["hash"] = None
                    if not isinstance(hx, str) or hx.lower() in (
                            "null", "none", "nan", "inf", ""):
                        rec["hash_hex"] = None
                # a row may list several spellings; the first is the display name
                if isinstance(rec.get("name"), list):
                    spellings = [str(n) for n in rec["name"] if n]
                    rec["name"] = spellings[0] if spellings else ""
                    rec["aliases"] = spellings[1:]
                for fld in ("name", "category", "description", "confidence"):
                    v = rec.get(fld)
                    if v is not None and not isinstance(v, str):
                        rec[fld] = _s(v)
    return _ITEM_TABLE


def _prefer_item_record(records):
    """Pick one row when several share the same hash.

    Prefer table_index == 0, then the lowest table_index, then first seen.
    Duplicate hashes in item_table.json are intentional (same II,
    different table slots) — not a merge error.
    """
    if not records:
        return None
    if len(records) == 1:
        return records[0]
    with_idx = [( _table_index_of(r), r) for r in records]
    # exact 0 first
    zeros = [r for i, r in with_idx if i == 0]
    if zeros:
        return zeros[0]
    # then lowest non-None index
    numbered = sorted(
        ((i, r) for i, r in with_idx if i is not None),
        key=lambda t: t[0])
    if numbered:
        return numbered[0][1]
    return records[0]


def item_by_hash_all():
    """int(hash) -> list of all table rows with that hash (may be >1)."""
    global _ITEM_BY_HASH_ALL
    if _ITEM_BY_HASH_ALL is None:
        _ITEM_BY_HASH_ALL = {}
        for rec in item_table():
            key = _as_u32(rec.get("hash"))
            if key is None:
                continue
            _ITEM_BY_HASH_ALL.setdefault(key, []).append(rec)
    return _ITEM_BY_HASH_ALL


def item_by_hash():
    """int(hash) -> preferred item record (table_index 0 wins on ties).

    Save II values are this hash. When the table has two rows with the
    same hash (e.g. Titanium Masterwork fists of war), we keep both in
    item_by_hash_all() and resolve display via table_index.
    """
    global _ITEM_BY_HASH
    if _ITEM_BY_HASH is None:
        _ITEM_BY_HASH = {}
        for h, recs in item_by_hash_all().items():
            _ITEM_BY_HASH[h] = _prefer_item_record(recs)
    return _ITEM_BY_HASH


def item_record_for_crc(crc, table_index=None, category_hint=None):
    """Preferred row for a save II hash.

    If table_index is given, prefer that row. Else if category_hint is a
    category string or iterable of categories (e.g. from chest context),
    prefer a row whose category matches. Else table_index 0 / lowest.
    """
    key = _as_u32(crc)
    if key is None:
        return None
    alts = item_by_hash_all().get(key, [])
    if not alts:
        return None
    if table_index is not None:
        try:
            want = int(table_index)
        except (TypeError, ValueError):
            want = None
        if want is not None:
            for rec in alts:
                if _table_index_of(rec) == want:
                    return rec
    if category_hint:
        if isinstance(category_hint, str):
            hints = {category_hint}
        else:
            try:
                hints = set(category_hint)
            except TypeError:
                hints = {category_hint}
        hints = {h for h in hints if h}
        if hints:
            matched = [r for r in alts
                       if (r.get("category") or "") in hints]
            if matched:
                return _prefer_item_record(matched)
    return item_by_hash().get(key) or _prefer_item_record(alts)


def item_records_for_crc(crc):
    """All table rows that share this hash (empty list if none)."""
    key = _as_u32(crc)
    if key is None:
        return []
    return list(item_by_hash_all().get(key, []))


def chest_context_categories(crcs):
    """Majority categories among unambiguous items in a chest.

    Only rows with a unique name for their hash vote — so shared-hash
    noise does not dominate. Returns a list of categories sorted by
    frequency (ties keep insertion order).
    """
    from collections import Counter
    votes = Counter()
    for crc in crcs:
        alts = item_records_for_crc(crc)
        if not alts:
            continue
        names = {(r.get("name") or "") for r in alts}
        if len(names) != 1:
            continue  # ambiguous — don't vote
        cat = alts[0].get("category")
        if cat:
            votes[cat] += 1
    if not votes:
        return []
    # most common first
    return [c for c, _n in votes.most_common()]


def item_name_for_crc(crc, table_index=None, category_hint=None):
    """Readable name for a save's II hash.

    category_hint: optional category or list of categories (chest context)
    used to pick among shared-hash rows.
    """
    rec = item_record_for_crc(crc, table_index=table_index,
                              category_hint=category_hint)
    if not rec:
        return None
    name = rec.get("name") or "(unnamed)"
    name = name + CONFIDENCE_TAG.get(rec.get("confidence"), "")
    if table_index is not None:
        return name
    alts = item_records_for_crc(crc)
    if len(alts) <= 1:
        return name
    names = {(r.get("name") or "(unnamed)") for r in alts}
    if category_hint and len(names) > 1:
        # Context resolved it — only note if still ambiguous among matches
        return name
    idxs = sorted(
        {_table_index_of(r) for r in alts if _table_index_of(r) is not None})
    if len(names) > 1:
        return "%s  [hash shared ×%d, using idx %s]" % (
            name, len(alts),
            _table_index_of(rec) if _table_index_of(rec) is not None else "?")
    if idxs:
        return "%s  [idx %s; hash ×%d]" % (
            name,
            _table_index_of(rec) if _table_index_of(rec) is not None else "?",
            len(alts))
    return name


def recipe_item_table_names():
    """Distinct 'Recipe for X' names from item_table.json.

    This is the candidate pool offered when naming an unmapped
    knownRecipeIds serial: the same set of crafting-recipe display names
    the game uses, even though the CRC space is unrelated (see note
    above) - so a confirmed serial gets a name that actually matches
    something in the game, not free text. Sourced fresh from item_table()
    each call so it stays in sync if that file is redownloaded/updated.
    """
    names = set()
    for rec in item_table():
        cat = rec.get("category") or ""
        n = rec.get("name") or ""
        if cat == "Recipes" or n.startswith("Recipe for"):
            if n:
                names.add(n)
    return sorted(names)


def invalidate_item_cache():
    """Drop cached table maps so the next lookup reloads from disk."""
    global _ITEM_TABLE, _ITEM_BY_HASH, _ITEM_BY_HASH_ALL
    _ITEM_TABLE = None
    _ITEM_BY_HASH = None
    _ITEM_BY_HASH_ALL = None
