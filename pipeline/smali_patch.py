"""Smali patch engine for the YouTube-minimize PiP patch.

Locates the home-press PiP gate by fingerprint (not by name), then rewrites
the gate so that

    (fullScreen && playback == PLAYING)
        OR
    (!fullScreen && isYouTubeHost(url) && (playback == PLAYING || playback == PAUSED))

enters PiP, and so that ``PictureInPictureParams.Builder`` gets
``setAutoEnterEnabled(true)`` on API >= 31.

Every obfuscated type/register/label the patch needs is discovered from the
target method itself (plus a dex-wide scan for the content-state URL field),
so the patch survives R8 name drift as long as the instruction shapes
described in the spec hold. Anything ambiguous or missing raises PatchError
("fail loudly, do not guess").

Strategies:
  * primary   - official R8-minified nightlies: fingerprint scan for a method
                containing enterPictureInPictureMode + "Entering PipMode failed"
                + the fullScreen/playback gate.
  * secondary - unminified builds: mozilla/components/feature/session/
                PictureInPictureFeature.onHomePressed()Z by name.
"""

from __future__ import annotations

import os
import re

HELPER_CLASS = "Lorg/mozilla/fenix/pip/PipYtPatch;"
PIP_BUILDER = "Landroid/app/PictureInPictureParams$Builder;"
SECONDARY_CLASS = "Lmozilla/components/feature/session/PictureInPictureFeature;"
FP_STRING = "Entering PipMode failed"
PIP_ENTER_CALL = "enterPictureInPictureMode"
PATCH_MARKER = "PipYtPatch"

DEFAULT_HOSTS = ["youtube.com", "m.youtube.com", "youtube-nocookie.com", "youtu.be"]
DEFAULT_SUBDOMAIN_SUFFIX = ".youtube.com"


class PatchError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# line classification + patterns
# --------------------------------------------------------------------------

def _is_instr(s: str) -> bool:
    return bool(s) and not s.startswith(".") and not s.startswith("#")


def _is_label(s: str) -> bool:
    return s.startswith(":")


RE_IF_EQZ = re.compile(r"^if-(?:eqz|nez)\s+(v\d+|p\d+),\s*(:[\w$.]+)\s*$")
RE_IF_NE = re.compile(r"^if-(?:ne|eq)\s+(v\d+|p\d+),\s*(v\d+|p\d+|L[^;]+;|\d+|0x[0-9a-f]+)\s*,\s*(:[\w$.]+)\s*$")
# All type capture groups include the trailing ';' (e.g. "Lr8c;").
RE_SGET_OBJ = re.compile(r"^sget-object\s+(v\d+|p\d+),\s*(L[^;]+;)->(\w+):(L[^;]+;)\s*$")
RE_IGET_OBJ = re.compile(r"^iget-object\s+(v\d+|p\d+),\s*(v\d+|p\d+),\s*(L[^;]+;)->(\w+):(L[^;]+;)\s*$")
RE_IGET_BOOL = re.compile(r"^iget-boolean\s+(v\d+|p\d+),\s*(v\d+|p\d+),\s*(L[^;]+;)->(\w+):Z\s*$")
RE_INVOKE = re.compile(
    r"^invoke-(?:static|virtual|interface|direct)\s+\{([^}]*)\},\s*(L[^;]+;)->([^\s(]+)\(([^)]*)\)"
    r"((?:L[^;]+;|V|Z|B|S|I|J|F|D|C|N|\[L[^;]+;))\s*$"
)
RE_NEW_INSTANCE = re.compile(r"^new-instance\s+(v\d+|p\d+),\s*(L[^;]+;)\s*$")
RE_CONST_INT = re.compile(r"^const(?:/4|/16|/10|/22?|/22)?(?:/hist)?\s+(v\d+|p\d+),\s*(-?\d+|0x[0-9a-f]+)\s*$")


class Method:
    """A parsed .method block: raw lines plus a classified body view."""

    def __init__(self, lines: list[str], start: int, end: int):
        self.lines = lines          # full file lines
        self.start = start          # index of ".method ..."
        self.end = end              # index just past ".end method"
        self.body = list(range(start + 1, end - 1))

    def header(self) -> str:
        return self.lines[self.start]

    def items(self):
        """(line_index, kind, text) for non-blank body lines; kind in {instr,label,directive}."""
        out = []
        for i in self.body:
            raw = self.lines[i]
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            if _is_instr(s):
                out.append((i, "instr", s))
            elif _is_label(s):
                out.append((i, "label", s))
            else:
                out.append((i, "directive", s))
        return out

    def instrs(self):
        return [(i, t) for i, k, t in self.items() if k == "instr"]

    def locals_count(self) -> int:
        for i in self.body:
            m = re.match(r"^\.locals\s+(\d+)\s*$", self.lines[i].strip())
            if m:
                return int(m.group(1))
        return 0

    def find(self, pred):
        """Return list of (idx, text) instruction lines matching pred."""
        return [(i, t) for i, t in self.instrs() if pred(t)]

    def one(self, pred, what: str):
        hits = self.find(pred)
        if not hits:
            raise PatchError(f"fingerprint miss: no {what} in target method")
        if len(hits) > 1:
            raise PatchError(f"fingerprint miss: ambiguous {what} ({len(hits)} candidates)")
        return hits[0]


def _split_methods(lines: list[str]):
    """Yield (start, end_exclusive) for every top-level .method block."""
    s = None
    for i, l in enumerate(lines):
        if l.startswith(".method"):
            s = i
        elif l.strip() == ".end method" and s is not None:
            yield s, i + 1
            s = None


# --------------------------------------------------------------------------
# capture discovery
# --------------------------------------------------------------------------

class Captures:
    pass


def _discover(m: Method) -> Captures:
    cap = Captures()
    items = m.items()

    # --- 1) playback enum + playing field -------------------------------
    # enum-constant reference: sget-object rX, LENUM;->f:LENUM;
    enums = []
    for i, t in m.instrs():
        mo = RE_SGET_OBJ.match(t)
        if mo and mo.group(2) == mo.group(4):
            enums.append((i, mo.group(2), mo.group(3), mo.group(1)))
    if not enums:
        raise PatchError("fingerprint miss: no playback-enum sget-object in target method")
    if len(enums) > 1:
        raise PatchError(
            "fingerprint miss: ambiguous playback enum reference: "
            + ", ".join(f"{c}->{f}" for _, c, f, _ in enums)
        )
    sget_i, cap.enum_type, cap.playing_field, sget_dst = enums[0]
    cap.sget_dst = sget_dst
    cap.sget_i = sget_i

    # --- 2) gate triple --------------------------------------------------
    # three consecutive if-eqz: (fullScreen -> Lfalse), (playing -> Lfalse), (hsf -> Lother)
    seq = [(i, t) for i, k, t in items if k == "instr"]
    gate = None
    for a in range(len(seq) - 2):
        i1, t1 = seq[a]
        i2, t2 = seq[a + 1]
        i3, t3 = seq[a + 2]
        m1, m2, m3 = RE_IF_EQZ.match(t1), RE_IF_EQZ.match(t2), RE_IF_EQZ.match(t3)
        if not (m1 and m2 and m3):
            continue
        if m1.group(2) != m2.group(2) or m1.group(2) == m3.group(2):
            continue
        if not (i1 < i2 < i3):
            continue
        gate = (i1, i2, i3, m1.group(1), m2.group(1), m3.group(1), m1.group(2), m3.group(2))
        break
    if gate is None:
        raise PatchError(
            "fingerprint miss: no (fullScreen, playing, hasSystemFeature) gate triple "
            "(two consecutive if-eqz sharing a target, then a third with a different one)"
        )
    cap.gate_i1, cap.gate_i2, cap.gate_i3 = gate[0], gate[1], gate[2]
    cap.r_fullscreen, cap.r_playing_bool, cap.r_hsf = gate[3], gate[4], gate[5]
    cap.L_false, cap.L_other = gate[6], gate[7]
    if cap.gate_i1 <= sget_i:
        raise PatchError("fingerprint miss: gate triple appears before the playback enum check")

    # the register holding the playback *object* is the first operand of the
    # if-ne immediately following the enum sget; it is then overwritten with the bool
    pos = next(k for k, (i, _) in enumerate(seq) if i == sget_i)
    if pos + 1 >= len(seq):
        raise PatchError("fingerprint miss: no if-ne after playback enum sget")
    mne = RE_IF_NE.match(seq[pos + 1][1])
    if not mne:
        raise PatchError(f"fingerprint miss: expected if-ne after enum sget, got {seq[pos + 1][1]!r}")
    cap.r_playback_obj = mne.group(1)
    if mne.group(2) != cap.sget_dst:
        raise PatchError(
            "fingerprint miss: if-ne after enum sget does not compare against the sget "
            f"register (got {mne.group(2)!r}, expected {cap.sget_dst!r})"
        )

    # --- 3) session-state type/field + tab iface/getter -----------------
    # playback object was loaded by: iget-object rPB, rPB, LSESS;->fD:LENUM;
    # (most recent such iget *before* the enum sget)
    iget_pb = None
    for i, t in reversed(m.instrs()):
        if i >= sget_i:
            continue
        mi = RE_IGET_OBJ.match(t)
        if mi and mi.group(1) == cap.r_playback_obj and mi.group(5) == cap.enum_type:
            iget_pb = (i, mi)
            break
    if iget_pb is None:
        raise PatchError(
            f"fingerprint miss: no iget-object of type {cap.enum_type} into {cap.r_playback_obj}"
        )
    cap.sess_type = iget_pb[1].group(3)
    cap.sess_field = iget_pb[1].group(4)

    # produced by an invoke returning the sess type (called on the tab iface)
    tab_invoke = None
    for i, t in m.instrs():
        if i >= iget_pb[0]:
            break
        mi = RE_INVOKE.match(t)
        if mi and mi.group(5) == cap.sess_type:
            tab_invoke = (i, mi)
    if tab_invoke is None:
        raise PatchError("fingerprint miss: no invoke returning the session-state type")
    cap.tab_iface = tab_invoke[1].group(2)
    cap.sess_getter = tab_invoke[1].group(3)

    # --- 4) content state type + fullScreen field ------------------------
    # exactly two iget-boolean in the method: hasSystemFeature (feature class)
    # and fullScreen (content class). fullScreen is the later one.
    bools = []
    for i, t in m.instrs():
        mb = RE_IGET_BOOL.match(t)
        if mb:
            bools.append((i, mb))
    if len(bools) != 2:
        raise PatchError(
            f"fingerprint miss: expected 2 iget-boolean (hasSystemFeature, fullScreen), "
            f"found {len(bools)}"
        )
    # hasSystemFeature iget: the one whose dst is the 3rd gate register
    cap.hsf_iget_i = next((i for i, mb in bools if mb.group(1) == cap.r_hsf), None)
    fs_i, fs_m = bools[1]
    cap.content_type = fs_m.group(3)
    cap.fullscreen_field = fs_m.group(4)

    # content getter: invoke on the tab iface returning the content type
    cg = None
    for i, t in m.instrs():
        mi = RE_INVOKE.match(t)
        if mi and mi.group(2) == cap.tab_iface and mi.group(5) == cap.content_type:
            cg = (i, mi)
            break
    if cg is None:
        raise PatchError(
            f"fingerprint miss: no invoke on {cap.tab_iface} returning {cap.content_type}"
        )
    cap.content_getter = cg[1].group(3)

    # --- 5) builder block -------------------------------------------------
    bseq = [(i, t) for i, t in m.instrs()]
    builder_reg = None
    for k in range(len(bseq) - 2):
        i1, t1 = bseq[k]
        i2, t2 = bseq[k + 1]
        i3, t3 = bseq[k + 2]
        n1 = RE_NEW_INSTANCE.match(t1)
        i2m = RE_INVOKE.match(t2)
        i3m = RE_INVOKE.match(t3)
        if not (n1 and i2m and i3m):
            continue
        if (
            n1.group(2) == PIP_BUILDER
            and i2m.group(2) == PIP_BUILDER and i2m.group(3) == "<init>"
            and i3m.group(2) == PIP_BUILDER and i3m.group(3) == "build"
            and n1.group(1) == i2m.group(1) == i3m.group(1)
        ):
            if builder_reg is not None and builder_reg != n1.group(1):
                raise PatchError("fingerprint miss: ambiguous PictureInPictureParams$Builder register")
            builder_reg = n1.group(1)
            cap.builder_init_i = i2
            cap.builder_build_i = i3
    if builder_reg is None:
        raise PatchError("fingerprint miss: PictureInPictureParams$Builder new/init/build sequence not found")
    cap.builder_reg = builder_reg

    return cap


def _scan_url_field(smali_dirs, content_type: str) -> str:
    """Dex-wide: find the content-state String field fed to Uri.parse."""
    iget_re = re.compile(
        r"^iget-object\s+(?:v\d+|p\d+),\s*(?:v\d+|p\d+),\s*"
        + re.escape(content_type) + r"->(\w+):Ljava/lang/String;\s*$"
    )
    hits = {}
    needle = content_type + "->"
    for d in smali_dirs:
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if not fn.endswith(".smali"):
                    continue
                path = os.path.join(root, fn)
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if needle.encode() not in data:
                    continue
                lines = data.decode("utf-8", "replace").splitlines()
                for idx, line in enumerate(lines):
                    mi = iget_re.match(line.strip())
                    if not mi:
                        continue
                    window = "\n".join(lines[idx + 1: idx + 8])
                    if "Landroid/net/Uri;->parse" in window:
                        hits[mi.group(1)] = hits.get(mi.group(1), 0) + 1
    fields = sorted(hits)
    if len(fields) != 1:
        raise PatchError(
            f"fingerprint miss: URL-field scan for {content_type} found "
            f"{len(fields)} candidate fields (need exactly 1): {fields} (hits={hits})"
        )
    return fields[0]


def _enum_constant_map(smali_dirs, enum_type: str):
    """Parse the enum's <clinit> -> {field_name: CONSTANT_NAME}."""
    rel = enum_type[1:-1] + ".smali"
    path = None
    for d in smali_dirs:
        p = os.path.join(d, rel)
        if os.path.isfile(p):
            path = p
            break
    if path is None:
        raise PatchError(f"fingerprint miss: enum smali file not found for {enum_type}")
    mapping = {}
    cur = None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if s.startswith("const-string"):
                mc = re.match(r'^const-string(?:/jax)?\s+\w+,\s+"(.*)"\s*$', s)
                if mc:
                    cur = mc.group(1)
            elif s.startswith("sput-object") and cur is not None:
                ms = re.match(r"^sput-object\s+\w+,\s*(L[^;]+;)->(\w+):L[^;]+;\s*$", s)  # noqa: group(1) has ';'
                if ms and ms.group(1) == enum_type:
                    mapping[ms.group(2)] = cur
                    cur = None
    return mapping, path


# --------------------------------------------------------------------------
# helper class generation
# --------------------------------------------------------------------------

def _label_for(host: str) -> str:
    return ":ls_" + re.sub(r"[^a-z0-9]+", "_", host.lower()).strip("_")


def helper_smali(hosts=None, subdomain_suffix=DEFAULT_SUBDOMAIN_SUFFIX) -> str:
    hosts = list(hosts or DEFAULT_HOSTS)
    # Each exact-match block jumps to its own label (placed right after the
    # block) when the host does not match; the final endsWith block falls
    # through to :ls_end and returns its result.
    checks = []
    for h in hosts:
        checks.append(f"""    const-string v2, "{h}"
    invoke-virtual {{v1, v2}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v0
    if-eqz v0, {_label_for(h)}
    const/4 v0, 0x1
    return v0

    {_label_for(h)}
""")
    last = f"""    const-string v2, "{subdomain_suffix}"
    invoke-virtual {{v1, v2}}, Ljava/lang/String;->endsWith(Ljava/lang/String;)Z
    move-result v0
    :ls_end
    .catch Ljava/lang/Throwable; {{:ls_start .. :ls_end}} :ls_err
    return v0

    :ls_err
    const/4 v0, 0x0
    return v0
"""
    body = "\n".join(checks)
    return f""".class public final {HELPER_CLASS}
.super Ljava/lang/Object;
.source "PipYtPatch"


.method public static isPipEligibleHost(Ljava/lang/String;)Z
    .locals 3

    if-nez p0, :ls_notnull
    const/4 v0, 0x0
    return v0

    :ls_notnull
    :ls_start
    invoke-static {{p0}}, Landroid/net/Uri;->parse(Ljava/lang/String;)Landroid/net/Uri;
    move-result-object v0
    if-nez v0, :ls_have_uri
    const/4 v0, 0x0
    return v0

    :ls_have_uri
    invoke-virtual {{v0}}, Landroid/net/Uri;->getHost()Ljava/lang/String;
    move-result-object v1
    if-nez v1, :ls_have_host
    const/4 v0, 0x0
    return v0

    :ls_have_host
    sget-object v2, Ljava/util/Locale;->ROOT:Ljava/util/Locale;
    invoke-virtual {{v1, v2}}, Ljava/lang/String;->toLowerCase(Ljava/util/Locale;)Ljava/lang/String;
    move-result-object v1
{body}{last}.end method
"""


# --------------------------------------------------------------------------
# rewrite
# --------------------------------------------------------------------------

def _free_labels(m: Method, wanted):
    existing = {t for _, k, t in m.items() if k == "label"}
    out = []
    n = 0
    for w in wanted:
        lab = w
        while lab in existing:
            n += 1
            lab = f"{w}{n}"
        existing.add(lab)
        out.append(lab)
    return out


# --------------------------------------------------------------------------
# debug instrumentation (--debug-logs)
#
# All breadcrumbs reuse two registers that are dead from the gate onward
# (the fullScreen bool and the enum-sget destination). Liveness is verified
# by scanning before any debug code is emitted; if the method shape drifts,
# debug instrumentation is skipped (the core patch is unaffected).
# --------------------------------------------------------------------------

_DEBUG_TAG = "PipYt"
_WRITE_FIRST = ("const", "move", "new-instance", "iget", "iput", "aput",
                "sput", "sget", "check-cast")


def _dbg_const(dA, dB, msg):
    return (f"    const-string {dA}, \"{_DEBUG_TAG}\"\n"
            f"    const-string {dB}, \"{msg}\"\n"
            f"    invoke-static {{{dA}, {dB}}}, Landroid/util/Log;->d(Ljava/lang/String;Ljava/lang/String;)I\n")


def _dbg_sb(dA, dB, parts):
    """StringBuilder log. parts: list of (kind, value);
    kind in {str: literal, strreg: String register, bool: boolean register,
    obj: any-object register via String.valueOf}."""
    out = [f"    new-instance {dA}, Ljava/lang/StringBuilder;\n",
           f"    invoke-direct {{{dA}}}, Ljava/lang/StringBuilder;-><init>()V\n"]
    for kind, val in parts:
        if kind == "str":
            out.append(f"    const-string {dB}, \"{val}\"\n")
            out.append(f"    invoke-virtual {{{dA}, {dB}}}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n")
        elif kind == "strreg":
            out.append(f"    invoke-virtual {{{dA}, {val}}}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n")
        elif kind == "bool":
            out.append(f"    invoke-virtual {{{dA}, {val}}}, Ljava/lang/StringBuilder;->append(Z)Ljava/lang/StringBuilder;\n")
        elif kind == "obj":
            out.append(f"    invoke-static {{{val}}}, Ljava/lang/String;->valueOf(Ljava/lang/Object;)Ljava/lang/String;\n")
            out.append(f"    move-result-object {dB}\n")
            out.append(f"    invoke-virtual {{{dA}, {dB}}}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n")
        else:
            raise PatchError(f"internal: unknown debug part kind {kind!r}")
        out.append(f"    move-result-object {dA}\n")
    out.append(f"    invoke-virtual {{{dA}}}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;\n")
    out.append(f"    move-result-object {dB}\n")
    out.append(f"    const-string {dA}, \"{_DEBUG_TAG}\"\n")
    out.append(f"    invoke-static {{{dA}, {dB}}}, Landroid/util/Log;->d(Ljava/lang/String;Ljava/lang/String;)I\n")
    return "".join(out)


def _no_uninit_reads(m, from_i, to_i, regs):
    """Linear scan of [from_i, to_i): True if none of `regs` is READ before a
    write re-initializes it (our debug code clobbers them at `from_i`, so
    they count as garbage until the first write)."""
    written = {r: False for r in regs}
    for i, t in m.instrs():
        if i < from_i or i >= to_i:
            continue
        regs_found = re.findall(r"\b[vp]\d+\b", t)
        if not regs_found:
            continue
        if t.startswith(_WRITE_FIRST):
            if regs_found[0] in written:
                written[regs_found[0]] = True
            reads = regs_found[1:]
        else:
            reads = regs_found
        for r in reads:
            if r in written and not written[r]:
                return False
    return True


def rewrite_method(m: Method, cap: Captures, url_field: str, paused_field: str,
                   debug_logs: bool = False):
    """Return the new full-file line list with the gate relaxed."""
    lines = list(m.lines)

    # register allocation: new locals start at the old .locals count
    n = m.locals_count()
    max_v = -1
    for _, t in m.instrs():
        for rm in re.finditer(r"\bv(\d+)\b", t):
            max_v = max(max_v, int(rm.group(1)))
    if max_v >= n:
        raise PatchError(f"internal: explicit register v{max_v} >= .locals {n}")
    # dex register file is capped at 16 registers (locals + params). params here
    # are just `this` (p0), so locals may grow to 15.
    need = 7
    if n + need + 1 > 16:
        raise PatchError(
            f"register budget exhausted: .locals {n} + {need} new + 1 param > 16; "
            "patch a build with a leaner onHomePressed"
        )
    new_regs = [f"v{n + k}" for k in range(need)]
    r_tab, r_pb, r_tmp, r_paused_c = new_regs[0:4]
    r_sdk, r_30, r_true = new_regs[4:7]

    # debug breadcrumbs reuse the fullScreen bool + enum-sget destination
    # registers (dead from the gate onward); verify liveness first.
    dA = cap.r_fullscreen
    dB = cap.sget_dst
    debug_ok = debug_logs
    debug_skip_reason = None
    if debug_logs and cap.hsf_iget_i is None:
        debug_ok = False
        debug_skip_reason = "hasSystemFeature iget not attributable to the gate register"
    if debug_logs and cap.hsf_iget_i is not None:
        if not _no_uninit_reads(m, 0, cap.gate_i1, [dA, dB]):
            debug_ok = False
            debug_skip_reason = f"{dA}/{dB} read before re-init above the gate"
        elif not _no_uninit_reads(m, cap.gate_i1 + 1, 10**9, [dA, dB]):
            debug_ok = False
            debug_skip_reason = f"{dA}/{dB} read after the gate without re-init"
    cap.debug_ok = debug_ok
    cap.debug_skip_reason = debug_skip_reason
    cap.debug_regs = [dA, dB] if debug_ok else None

    L_relax, L_enter, L_skip = _free_labels(m, [":pip_yt_relax", ":pip_yt_enter", ":pip_yt_skip_auto"])

    # ---- collect edit operations (line-index based) ----
    edits = []  # (kind, idx, payload); kind in {"replace", "insert_before"}

    # 1) .locals bump
    for i in m.body:
        if re.match(r"^\.locals\s+\d+\s*$", lines[i].strip()):
            edits.append(("replace_locals", i, n + need))
            break
    else:
        raise PatchError("internal: .locals directive not found")

    # 2) copy tab register before the guard if-eqz of the session getter
    sess_invoke_i = None
    for i, t in m.instrs():
        mi = RE_INVOKE.match(t)
        if mi and mi.group(2) == cap.tab_iface and mi.group(3) == cap.sess_getter:
            sess_invoke_i = i
            break
    if sess_invoke_i is None:
        raise PatchError("internal: session getter invoke not found")
    # nearest preceding instruction must be the guarding if-eqz/if-nez
    prev_instr = None
    for i, k, t in m.items():
        if k == "instr" and i < sess_invoke_i:
            prev_instr = (i, t)
    if prev_instr is None or not RE_IF_EQZ.match(prev_instr[1]):
        raise PatchError("internal: session getter is not guarded by an if-eqz")
    guard_i, guard_t = prev_instr
    gm = RE_IF_EQZ.match(guard_t)
    r_tab_src = gm.group(1)
    edits.append(("insert_before", guard_i, f"    move-object {r_tab}, {r_tab_src}\n"))

    # 3) copy playback object register before the enum sget
    edits.append(("insert_before", cap.sget_i, f"    move-object {r_pb}, {cap.r_playback_obj}\n"))

    # 4) gate: first if-eqz target -> relaxation label
    edits.append(("replace", cap.gate_i1,
                  f"    if-eqz {cap.r_fullscreen}, {L_relax}\n"))

    # 5) relaxation block before the third gate if-eqz. It must NOT sit on
    #    the fall-through path of gate2 (fullscreen+playing), or non-YouTube
    #    fullscreen videos would be host-checked and rejected -- a regression
    #    versus the original gate. So gate2's success path jumps over the
    #    block to :pip_yt_enter, and the block ends by falling into it.
    relax = f"""    goto {L_enter}
    {L_relax}
    if-eqz {r_tab}, {cap.L_false}
    invoke-interface {{{r_tab}}}, {cap.tab_iface}->{cap.content_getter}(){cap.content_type}
    move-result-object {r_tmp}
    if-eqz {r_tmp}, {cap.L_false}
    iget-object {r_tmp}, {r_tmp}, L{cap.content_type[1:-1]};->{url_field}:Ljava/lang/String;
"""
    if debug_ok:
        relax += _dbg_sb(dA, dB, [("str", "onHomePressed: relax url="),
                                  ("strreg", r_tmp), ("str", " playing="),
                                  ("bool", cap.r_playing_bool), ("str", " pb="),
                                  ("obj", r_pb)])
    relax += f"""    invoke-static {{{r_tmp}}}, {HELPER_CLASS}->isPipEligibleHost(Ljava/lang/String;)Z
    move-result {r_tmp}
"""
    if debug_ok:
        relax += _dbg_sb(dA, dB, [("str", "onHomePressed: eligible="),
                                  ("bool", r_tmp)])
    relax += f"""    if-eqz {r_tmp}, {cap.L_false}
    if-nez {cap.r_playing_bool}, {L_enter}
    sget-object {r_paused_c}, L{cap.enum_type[1:-1]};->{paused_field}:L{cap.enum_type[1:-1]};
    if-ne {r_pb}, {r_paused_c}, {cap.L_false}
    {L_enter}
"""
    if debug_ok:
        relax += _dbg_const(dA, dB, "onHomePressed: gate passed")
    edits.append(("insert_before", cap.gate_i3, relax))

    # 5b) entry + hsf breadcrumbs
    if debug_ok:
        first_instr_i = m.instrs()[0][0]
        edits.append(("insert_before", first_instr_i,
                      _dbg_const(dA, dB, "onHomePressed: enter")))
        # after the hasSystemFeature iget-boolean, before its if-eqz
        hsf_i = cap.hsf_iget_i
        nxt = next((i for i, k, t in m.items() if k == "instr" and i > hsf_i), None)
        if nxt is None:
            raise PatchError("internal: no instruction after hsf iget")
        edits.append(("insert_before", nxt,
                      _dbg_sb(dA, dB, [("str", "onHomePressed: hsf="),
                                       ("bool", cap.r_hsf)])))

    # 5c) enterPictureInPictureMode result breadcrumb (inside the try block)
    if debug_ok:
        enter_i = None
        for i, t in m.instrs():
            mi = RE_INVOKE.match(t)
            if mi and mi.group(3) == "enterPictureInPictureMode":
                enter_i = i
                break
        if enter_i is None:
            raise PatchError("internal: enterPictureInPictureMode invoke not found")
        # layout: invoke -> move-result p0 -> ...; the breadcrumb goes after
        # the move-result (p0 holds the boolean result there)
        mv = next((i for i, k, t in m.items() if k == "instr" and i > enter_i), None)
        if mv is None or not m.lines[mv].strip().startswith("move-result"):
            raise PatchError("internal: expected move-result after enterPictureInPictureMode")
        nxt = next((i for i, k, t in m.items() if k == "instr" and i > mv), None)
        if nxt is None:
            raise PatchError("internal: no instruction after enterPictureInPictureMode result")
        edits.append(("insert_before", nxt,
                      _dbg_sb(dA, dB, [("str", "onHomePressed: enterPip="),
                                       ("bool", "p0")])))

    # 6) builder: SDK_INT >= 31 guard -> setAutoEnterEnabled(true)
    guard = f"""    sget {r_sdk}, Landroid/os/Build$VERSION;->SDK_INT:I
    const/16 {r_30}, 30
    if-le {r_sdk}, {r_30}, {L_skip}
    const/4 {r_true}, 0x1
    invoke-virtual {{{cap.builder_reg}, {r_true}}}, {PIP_BUILDER}->setAutoEnterEnabled(Z){PIP_BUILDER}
    move-result-object {cap.builder_reg}
    {L_skip}
"""
    edits.append(("insert_before", cap.builder_build_i, guard))

    # ---- apply edits (descending index order so earlier indices stay valid) ----
    for kind, idx, payload in sorted(edits, key=lambda e: -e[1]):
        if kind == "replace":
            lines[idx] = payload.rstrip("\n")
        elif kind == "replace_locals":
            lines[idx] = f"    .locals {payload}"
        elif kind == "insert_before":
            block = payload.rstrip("\n").split("\n")
            lines[idx:idx] = block
    return lines


# --------------------------------------------------------------------------
# target location + tree patching
# --------------------------------------------------------------------------

def _method_blocks(text: str):
    lines = text.splitlines()
    return [(s, e) for s, e in _split_methods(lines)], lines


def find_target_method(smali_dirs, strategy: str = "auto"):
    """Locate the home-press PiP gate method.

    Returns (path, method_header_line, strategy). Raises PatchError on miss.
    """
    hits = []
    for d in smali_dirs:
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if not fn.endswith(".smali"):
                    continue
                path = os.path.join(root, fn)
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if FP_STRING.encode() not in data or PIP_ENTER_CALL.encode() not in data:
                    continue
                text = data.decode("utf-8", "replace")
                blocks, lines = _method_blocks(text)
                for s, e in blocks:
                    block = "\n".join(lines[s:e])
                    if PIP_ENTER_CALL in block and FP_STRING in block:
                        hits.append((path, lines[s].strip()))
    if hits:
        if len(hits) > 1:
            raise PatchError(f"fingerprint scan found multiple candidate methods: {hits}")
        return hits[0][0], hits[0][1], "primary"

    if strategy in ("auto", "secondary"):
        rel = SECONDARY_CLASS[1:-1] + ".smali"
        for d in smali_dirs:
            p = os.path.join(d, rel)
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
                lines = text.splitlines()
                for s, e in _split_methods(lines):
                    if "onHomePressed()Z" in lines[s]:
                        return p, lines[s].strip(), "secondary"
                raise PatchError(
                    f"secondary fingerprint miss: {SECONDARY_CLASS} found but no onHomePressed()Z"
                )
    raise PatchError(
        "fingerprint miss: no method containing both "
        f"{PIP_ENTER_CALL!r} and {FP_STRING!r}; unminified secondary target "
        f"({SECONDARY_CLASS}) not found either. Version drift - refusing to guess."
    )


def patch_tree(workdir: str, smali_dirs, hosts=None, debug_logs=False, dry_run=False) -> dict:
    """Locate, verify and patch the target method; add the helper class.

    Returns a report dict.
    """
    path, header, strategy = find_target_method(smali_dirs)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    if PATCH_MARKER in text:
        return {"patched": False, "already_patched": True, "file": path, "strategy": strategy}

    lines = text.splitlines()
    blocks = [(s, e) for s, e in _split_methods(lines)]
    target = None
    for s, e in blocks:
        block = "\n".join(lines[s:e])
        if PIP_ENTER_CALL in block and FP_STRING in block:
            target = (s, e)
            break
    if target is None:
        # secondary strategy: match by method name
        for s, e in blocks:
            if "onHomePressed()Z" in lines[s]:
                target = (s, e)
                break
    if target is None:
        raise PatchError(f"internal: target method block not resolved in {path}")

    m = Method(lines, target[0], target[1])
    cap = _discover(m)
    url_field = _scan_url_field(smali_dirs, cap.content_type)
    enum_map, enum_path = _enum_constant_map(smali_dirs, cap.enum_type)
    if enum_map.get(cap.playing_field) != "PLAYING":
        raise PatchError(
            f"fingerprint miss: enum field {cap.playing_field} of {cap.enum_type} "
            f"is {enum_map.get(cap.playing_field)!r}, expected 'PLAYING'"
        )
    paused_fields = [f for f, name in enum_map.items() if name == "PAUSED"]
    if len(paused_fields) != 1:
        raise PatchError(f"fingerprint miss: cannot resolve PAUSED constant in {cap.enum_type}: {enum_map}")
    paused_field = paused_fields[0]

    captures = {
        "strategy": strategy,
        "file": os.path.relpath(path, workdir),
        "method": header,
        "playback_enum": cap.enum_type,
        "playing_field": cap.playing_field,
        "paused_field": paused_field,
        "tab_iface": cap.tab_iface,
        "session_state_type": cap.sess_type,
        "session_getter": cap.sess_getter,
        "session_field": cap.sess_field,
        "content_state_type": cap.content_type,
        "fullscreen_field": cap.fullscreen_field,
        "url_field": url_field,
        "gate_registers": {
            "fullscreen": cap.r_fullscreen,
            "playing": cap.r_playing_bool,
            "has_system_feature": cap.r_hsf,
        },
    }
    if dry_run:
        return {"patched": True, "dry_run": True, "captures": captures}

    new_lines = rewrite_method(m, cap, url_field, paused_field, debug_logs=debug_logs)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(new_lines) + "\n")

    # helper class goes into the same smali dir (same dex) as the patched class
    smali_dir = None
    d = os.path.dirname(path)
    while d and d != os.path.dirname(d):
        if re.match(r"^smali", os.path.basename(d)):
            smali_dir = d
            break
        d = os.path.dirname(d)
    if smali_dir is None:
        raise PatchError(f"internal: could not locate smali root for {path}")
    helper_pkg_dir = os.path.join(smali_dir, "org", "mozilla", "fenix", "pip")
    os.makedirs(helper_pkg_dir, exist_ok=True)
    helper_path = os.path.join(helper_pkg_dir, "PipYtPatch.smali")
    with open(helper_path, "w", encoding="utf-8") as f:
        f.write(helper_smali(hosts=hosts))

    captures["helper_class_file"] = os.path.relpath(helper_path, workdir)
    captures["debug_logs"] = bool(getattr(cap, "debug_ok", False))
    if debug_logs and not getattr(cap, "debug_ok", False):
        captures["debug_skipped"] = getattr(cap, "debug_skip_reason", "unknown")
    if debug_logs:
        captures["debug_registers"] = getattr(cap, "debug_regs", None)
    return {"patched": True, "captures": captures}