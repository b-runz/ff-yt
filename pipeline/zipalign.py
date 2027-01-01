"""Pure-Python zipalign fallback (stdlib only).

Implements the subset of `zipalign -p -f 4` semantics the pipeline needs:
  * STORED entries ending in .so  -> data aligned to 4096 (page)
  * other STORED entries          -> data aligned to 4
  * DEFLATED entries              -> data aligned to 4
  * central directory aligned to 4

Padding is inserted by extending each entry's *local* header extra field.
Local-header positions can shift (the source may contain inter-entry
padding), so central-directory offset fields are recomputed to match the
output. Compressed data is copied byte-for-byte (never recompressed),
including any trailing data descriptor.
"""

from __future__ import annotations

import struct
import zipfile


class ZipAlignError(RuntimeError):
    pass


def _find_eocd(data: bytes):
    """Return (cd_offset, cd_size) from the end-of-central-directory record."""
    idx = data.rfind(b"PK\x05\x06")
    if idx < 0:
        raise ZipAlignError("no end-of-central-directory record found")
    cd_size = struct.unpack_from("<I", data, idx + 12)[0]
    cd_offset = struct.unpack_from("<I", data, idx + 16)[0]
    return cd_offset, cd_size


def _descriptor_len(data: bytes, after_data: int) -> int:
    """Length of the data descriptor following an entry's compressed data."""
    if data[after_data : after_data + 4] == b"PK\x07\x08":
        return 16
    return 12


def align_file(src: str, dst: str, align_so: int = 4096, align_default: int = 4) -> dict:
    with open(src, "rb") as f:
        data = f.read()
    zf = zipfile.ZipFile(src)
    infos = zf.infolist()

    out = bytearray()
    cd_records = []  # (record_bytes_without_offset, name, extra, lho_placeholder)
    stats = {"entries": 0, "padded": 0, "bytes_added": 0}

    for info in infos:
        lho = info.header_offset
        if data[lho : lho + 4] != b"PK\x03\x04":
            raise ZipAlignError(f"bad local header signature for {info.filename!r} at {lho}")
        flags = struct.unpack_from("<H", data, lho + 6)[0]
        nlen, elen = struct.unpack_from("<HH", data, lho + 26)
        name = data[lho + 30 : lho + 30 + nlen]
        extra = data[lho + 30 + nlen : lho + 30 + nlen + elen]
        src_data_start = lho + 30 + nlen + elen
        csize = info.compress_size

        # exact compressed stream (+ optional data descriptor), verbatim
        stream_len = csize
        if flags & 0x0008:
            stream_len += _descriptor_len(data, src_data_start + csize)
        stream = data[src_data_start : src_data_start + stream_len]

        # alignment: pad the local extra field so output data starts aligned
        stored = info.compress_type == zipfile.ZIP_STORED
        target = align_so if (stored and name.endswith(b".so")) else align_default
        lho_out = len(out)
        pad = (-(lho_out + 30 + nlen + elen)) % target
        if pad:
            stats["padded"] += 1
            stats["bytes_added"] += pad
        new_extra = extra + b"\x00" * pad

        hdr = bytearray(data[lho : lho + 30])
        struct.pack_into("<H", hdr, 28, len(new_extra))
        out += hdr
        out += name
        out += new_extra
        out += stream

        cd_records.append((lho_out, name, extra, info, csize))
        stats["entries"] += 1

    # central directory (aligned to 4); local-header offsets recomputed
    cd_pad = (-len(out)) % align_default
    out += b"\x00" * cd_pad
    stats["bytes_added"] += cd_pad
    cd_offset = len(out)

    cd = bytearray()
    for lho_out, name, extra, info, csize in cd_records:
        dt = info.date_time  # (year, month, day, hh, mm, ss)
        dos_time = (dt[3] << 11) | (dt[4] << 5) | (dt[5] // 2)
        dos_date = (max(0, dt[0] - 1980) << 9) | (dt[1] << 5) | dt[2]
        cd += b"PK\x01\x02"
        cd += struct.pack(
            "<HHHHHHIIIHHHHHII",
            (info.create_system << 8) | 20,  # version made by (host + 2.0)
            20,  # version needed
            info.flag_bits,
            info.compress_type,
            dos_time,
            dos_date,
            info.CRC,
            csize,
            info.file_size,
            len(name),
            len(extra),  # CD keeps the *original* (unpadded) extra field
            0,  # comment length
            0,  # disk number
            0,  # internal attrs
            info.external_attr,
            lho_out,  # recomputed local header offset
        )
        cd += name
        cd += extra
    out += cd

    out += struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,  # disk number
        0,  # disk with cd
        len(cd_records),
        len(cd_records),
        len(cd),
        cd_offset,
        0,  # comment length
    )

    with open(dst, "wb") as f:
        f.write(out)

    # sanity: result must be a readable, intact zip with identical entries
    zf2 = zipfile.ZipFile(dst)
    bad = zf2.testzip()
    if bad is not None:
        raise ZipAlignError(f"aligned zip failed integrity check at {bad}")
    if len(zf2.infolist()) != len(infos):
        raise ZipAlignError("entry count changed during alignment")
    return stats