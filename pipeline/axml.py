"""Minimal Android XML (AXML) binary reader/rewriter.

Used to rewrite package ids and provider authorities in a compiled
AndroidManifest.xml without recompiling resources (the pipeline decodes with
apktool -r, which leaves the manifest as raw AXML).

Supported operations:
  * parse the string pool (UTF-8 or UTF-16), decode every string
  * walk the XML tree and map attribute name -> (string index, typed value)
  * replace specific pool strings (exact bytes -> new string, same encoding)
  * re-emit the file with a rebuilt string pool; all later chunks shift but
    keep their relative layout (AXML parsers walk chunks sequentially and
    reference pool strings by index, never by absolute file offset)
"""

from __future__ import annotations

import struct

RES_XML_TYPE = 0x00080003  # file-header chunk type (u32: type<<16 | 0x0003)
RES_XML_STRING_POOL = 0x0001  # chunk type; its headerSize is 0x001C (28)
RES_XML_RESOURCE_MAP = 0x0180
RES_XML_START_NAMESPACE = 0x0100
RES_XML_END_NAMESPACE = 0x0101
RES_XML_START_ELEMENT = 0x0102
RES_XML_END_ELEMENT = 0x0103
RES_XML_CDATA = 0x0104
RES_XML_TEXT = 0x0105

FLAG_SORTED = 0x0001
FLAG_UTF8 = 0x00100

TYPE_STRING = 0x03
TYPE_INT_DEC = 0x10
TYPE_INT_HEX = 0x11
TYPE_NULL = 0x00

ANDROID_NS = "http://schemas.android.com/apk/res/android"


class AxmlError(RuntimeError):
    pass


def _u16(b, o):
    return struct.unpack_from("<H", b, o)[0]


def _u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


class StringPool:
    def __init__(self, data: bytes, start: int):
        self.start = start
        ctype = _u16(data, start)
        if ctype != RES_XML_STRING_POOL:
            raise AxmlError(f"not a string pool chunk: {ctype:#x}")
        hsize = _u16(data, start + 2)
        self.size = _u32(data, start + 4)
        if hsize != 28:
            raise AxmlError(f"unexpected string pool header size {hsize}")
        o = start + 8
        self.string_count = _u32(data, o)
        self.style_count = _u32(data, o + 4)
        self.flags = _u32(data, o + 8)
        self.strings_start = _u32(data, o + 12)
        self.styles_start = _u32(data, o + 16)
        self.offsets = [
            _u32(data, start + 28 + 4 * i) for i in range(self.string_count)
        ]
        self.utf8 = bool(self.flags & FLAG_UTF8)

    def string_at(self, data: bytes, idx: int) -> bytes:
        """Raw bytes of string idx (decoded text, no length prefix/terminator)."""
        if idx == 0xFFFFFFFF:
            return None
        off = self.start + self.strings_start + self.offsets[idx]
        if self.utf8:
            # u8 char count (high bit extension), u8 byte count, bytes, u8 nul
            cc = data[off]
            if cc & 0x80:
                cc = ((cc & 0x7F) << 8) | data[off + 1]
                off += 2
            else:
                off += 1
            bc = data[off]
            if bc & 0x80:
                bc = ((bc & 0x7F) << 8) | data[off + 1]
                off += 2
            else:
                off += 1
            return data[off : off + bc]
        else:
            cc = _u16(data, off)
            if cc & 0x8000:
                cc = ((cc & 0x7FFF) << 16) | _u16(data, off + 2)
                off += 4
            else:
                off += 2
            return data[off : off + 2 * cc]

    def decode(self, data: bytes, idx: int) -> str:
        raw = self.string_at(data, idx)
        if raw is None:
            return None
        return raw.decode("utf-8" if self.utf8 else "utf-16-le")


def encode_string(pool: StringPool, s: str) -> bytes:
    """Encode s in the pool's encoding, without length prefix/terminator."""
    if pool.utf8:
        return s.encode("utf-8")
    return s.encode("utf-16-le")


def _encode_string_field(pool: StringPool, raw: bytes) -> bytes:
    """Full on-disk string (length prefix + bytes + terminator)."""
    if pool.utf8:
        n = len(raw)
        # char count in UTF-8 mode counts characters, not bytes
        cc = len(raw.decode("utf-8")) if raw else 0
        out = bytearray()
        if cc < 0x80:
            out.append(cc)
        else:
            out.append(0x80 | (cc >> 8))
            out.append(cc & 0xFF)
        if n < 0x80:
            out.append(n)
        else:
            out.append(0x80 | (n >> 8))
            out.append(n & 0xFF)
        out += raw
        out.append(0)
        return bytes(out)
    else:
        cc = len(raw) // 2
        out = bytearray()
        if cc < 0x8000:
            out += struct.pack("<H", cc)
        else:
            out += struct.pack("<H", 0x8000 | (cc >> 16))
            out += struct.pack("<H", cc & 0xFFFF)
        out += raw
        out += struct.pack("<H", 0)
        return bytes(out)


def rebuild_pool(data: bytes, pool: StringPool, replacements: dict[int, bytes]) -> bytes:
    """Return the whole file with the string pool rebuilt.

    replacements: {string_index: new_raw_bytes}. Unmodified strings keep their
    exact original bytes. Returns new file bytes (pool may grow/shrink).
    """
    pool_start = pool.start
    # Slice out each original string's exact on-disk extent (length prefix +
    # bytes + terminator) so untouched strings are copied byte-for-byte.
    old_strings = []
    for i in range(pool.string_count):
        off = pool_start + pool.strings_start + pool.offsets[i]
        o = off
        if pool.utf8:
            c = data[o]
            o += 2 if (c & 0x80) else 1
            b = data[o]
            o += 2 if (b & 0x80) else 1
            o += b + 1  # skip bytes + nul
        else:
            c = _u16(data, o)
            o += 4 if (c & 0x8000) else 2
            o += 2 * c + 2
        old_strings.append(data[off:o])

    new_parts = []
    new_offsets = []
    body = bytearray()
    for i in range(pool.string_count):
        new_offsets.append(len(body))
        if i in replacements:
            body += _encode_string_field(pool, replacements[i])
        else:
            body += old_strings[i]
    strings_start = 28 + 4 * pool.string_count + 4 * pool.style_count
    new_pool_size = strings_start + len(body)

    header = bytearray(28)
    struct.pack_into("<H", header, 0, RES_XML_STRING_POOL)
    struct.pack_into("<H", header, 2, 28)
    struct.pack_into("<I", header, 4, new_pool_size)
    struct.pack_into("<I", header, 8, pool.string_count)
    struct.pack_into("<I", header, 12, pool.style_count)
    struct.pack_into("<I", header, 16, pool.flags)
    struct.pack_into("<I", header, 20, strings_start)
    struct.pack_into("<I", header, 24, pool.styles_start)

    out = bytearray()
    out += header
    for off in new_offsets:
        out += struct.pack("<I", off)
    if pool.style_count:
        # styles offsets (rare; keep original)
        for i in range(pool.style_count):
            out += struct.pack("<I", _u32(data, pool_start + 28 + 4 * pool.string_count + 4 * i))
    out += body

    # splice: file header (update total size) + new pool + rest after old pool
    rest = data[pool_start + pool.size :]
    file_header = bytearray(data[:pool_start])
    total = len(file_header) + len(out) + len(rest)
    struct.pack_into("<I", file_header, 4, total)
    return bytes(file_header) + bytes(out) + bytes(rest)


class Attr:
    __slots__ = ("ns", "name", "raw_value", "data", "dtype")

    def __init__(self, ns, name, raw_value, data, dtype):
        self.ns = ns
        self.name = name
        self.raw_value = raw_value
        self.data = data
        self.dtype = dtype

    def __repr__(self):
        return f"Attr(ns={self.ns!r}, name={self.name!r}, raw={self.raw_value!r}, data={self.data!r}, dtype={self.dtype:#x})"


def walk_tree(data: bytes, pool: StringPool):
    """Yield (kind, element_name_or_None, attrs) for START_ELEMENT events."""
    o = pool.start + pool.size
    # skip resource map chunk if present
    if o + 8 <= len(data):
        ctype = _u16(data, o)
        if ctype == RES_XML_RESOURCE_MAP:
            o += _u32(data, o + 4)
    while o + 8 <= len(data):
        ctype = _u16(data, o)
        hsize = _u16(data, o + 2)
        csize = _u32(data, o + 4)
        if csize == 0:
            raise AxmlError(f"zero-size chunk at {o}")
        if ctype == RES_XML_START_ELEMENT:
            ns_idx = _u32(data, o + 16)
            name_idx = _u32(data, o + 20)
            attr_start = _u16(data, o + 24)
            attr_size = _u16(data, o + 26)
            attr_count = _u16(data, o + 28)
            attrs = []
            ao = o + hsize + attr_start
            for _ in range(attr_count):
                a_ns = _u32(data, ao)
                a_name = _u32(data, ao + 4)
                a_raw = _u32(data, ao + 8)
                a_size = _u16(data, ao + 12)
                a_type = data[ao + 15]
                a_data = _u32(data, ao + 16)
                attrs.append(
                    Attr(
                        pool.decode(data, a_ns),
                        pool.decode(data, a_name),
                        pool.decode(data, a_raw),
                        a_data,
                        a_type,
                    )
                )
                ao += attr_size if attr_size else 20
            yield ("start", pool.decode(data, name_idx), pool.decode(data, ns_idx), attrs)
        o += csize


def find_attr_string_refs(data: bytes, pool: StringPool, names, ns_filter=None):
    """For each element attribute whose name is in `names`, return
    (element_name, attr_name, ns, string_index, value)."""
    out = []
    for kind, el_name, el_ns, attrs in walk_tree(data, pool):
        if kind != "start":
            continue
        for a in attrs:
            if a.name in names and (ns_filter is None or a.ns == ns_filter):
                if a.dtype == TYPE_STRING:
                    out.append((el_name, a.name, a.ns, a.data, pool.decode(data, a.data)))
                else:
                    out.append((el_name, a.name, a.ns, None, a.raw_value))
    return out


# Attributes whose values are package-scoped identifiers we may rewrite.
# Class names (activity/service/receiver/provider/application `name`), intent
# `action` strings and meta-data are deliberately NOT in here: component class
# names must keep matching the (unpatched) dex, and action strings are also
# compiled into smali.
_PERM_ELEMENTS = {"permission", "permission-group", "permission-tree"}
_PERM_REF_ELEMENTS = {"uses-permission", "uses-permission-sdk-2x"}
_PERM_ATTRS = {"permission", "readPermission", "writePermission", "permissionGroup"}

# (element, attr) pairs allowed to reference a rewritten pool string.
_ALLOWED_REFS = (
    {("manifest", "package"),
     ("manifest", "targetPackage"),
     ("provider", "targetPackage"),
     ("package", "targetPackage"),
     ("manifest", "sharedUserId")}
    | {(el, "authorities") for el in
       ("provider", "activity", "activity-alias", "service", "receiver")}
    | {(el, "name") for el in _PERM_ELEMENTS | _PERM_REF_ELEMENTS}
    | {(el, attr) for el in ("provider", "activity", "activity-alias", "service", "receiver",
                             "manifest", "application", "uses-permission", "uses-permission-sdk-2x")
       for attr in _PERM_ATTRS}
)


def rewrite_manifest(data: bytes, new_package: str, old_package: str,
                     rewrite_authorities: bool = True) -> tuple[bytes, dict]:
    """Rewrite package-scoped identifiers in a compiled manifest.

    Rewrites (old prefix -> new prefix):
      * manifest @package / @targetPackage (exact match only)
      * provider @authorities, @sharedUserId
      * <permission>/<permission-group>/<permission-tree> @name declarations
        and every reference to them (uses-permission @name, @permission,
        @readPermission, ...) -- otherwise a side-by-side install collides
        with the official app's permission declarations
        (INSTALL_FAILED_DUPLICATE_PERMISSION).

    Returns (new_file, report).
    """
    pool = StringPool(data, 8)  # pool always starts after the 8-byte file header
    # sanity: file header (u32 type at offset 0)
    if _u32(data, 0) != RES_XML_TYPE:
        raise AxmlError(f"not an AXML file: {_u32(data, 0):#x}")

    elements = [ev for ev in walk_tree(data, pool) if ev[0] == "start"]

    # pass 1: permissions this app *declares* under the old package id
    declared_values = set()
    for _kind, el, _ns, attrs in elements:
        if el not in _PERM_ELEMENTS:
            continue
        for a in attrs:
            if a.name == "name" and a.ns == ANDROID_NS and a.dtype == TYPE_STRING and a.data is not None:
                val = pool.decode(data, a.data)
                if val and (val == old_package or val.startswith(old_package + ".")):
                    declared_values.add(val)

    # pass 2: decide every replacement
    replacements = {}   # pool index -> new raw bytes
    refs_report = []
    used_by = {}        # pool index -> {(element, attr)}
    for _kind, el, _ns, attrs in elements:
        for a in attrs:
            if a.dtype != TYPE_STRING or a.data is None:
                continue
            val = pool.decode(data, a.data)
            if val is None:
                continue
            used_by.setdefault(a.data, set()).add((el, a.name))
            new_val = None
            if a.name == "package" and val == old_package:
                new_val = new_package
            elif a.name == "targetPackage" and val == old_package:
                new_val = new_package
            elif a.name == "sharedUserId" and (val == old_package or val.startswith(old_package + ".")):
                new_val = new_package + val[len(old_package):]
            elif rewrite_authorities and a.name == "authorities" and (
                val == old_package or val.startswith(old_package + ".")
            ):
                new_val = new_package + val[len(old_package):]
            elif val in declared_values or (
                a.name in _PERM_ATTRS and val.startswith(old_package + ".")
            ):
                # declared-permission reference (or any old-namespace permission
                # reference): keep declaration and references in lockstep
                new_val = new_package + val[len(old_package):]
            if new_val is not None and new_val != val:
                refs_report.append(
                    {"element": el, "attr": a.name, "ns": a.ns, "idx": a.data,
                     "value": val, "new": new_val}
                )
                replacements[a.data] = encode_string(pool, new_val)

    # a pool string shared by a rewritten attr and some *other* attr would
    # leak the change (e.g. a class name); fail loudly instead.
    for sidx in replacements:
        others = used_by.get(sidx, set()) - _ALLOWED_REFS
        if others:
            raise AxmlError(
                f"pool string {sidx} is referenced by unexpected attrs {others}; "
                "refusing to rewrite"
            )

    report = {"refs": refs_report, "declared_permissions": sorted(declared_values)}
    if not replacements:
        return data, {**report, "changed": False}

    new_data = rebuild_pool(data, pool, replacements)
    return new_data, {**report, "changed": True, "replaced_indices": sorted(replacements)}