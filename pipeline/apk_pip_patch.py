#!/usr/bin/env python3
"""APK patch pipeline for the YouTube-minimize auto-PiP feature.

Implements APK_PIP_PATCH_PIPELINE_SPEC.md:

  1. resolve & download an official Fenix nightly arm64 APK
  2. decode with apktool (-r: DEX-only, resources untouched)
  3. locate the home-press PiP gate by fingerprint (fail loudly on drift)
  4. apply the smali patch (relaxed gate + YouTube host allowlist +
     setAutoEnterEnabled on API>=31, optional PipYt breadcrumbs)
  5. optionally rewrite the package id for side-by-side install
  6. rebuild (apktool b), 7. zipalign + apksigner sign, 8. verify

Emits firefox-nightly-arm64-v8a-patched.apk + patch-report.json.

Stdlib only; every native tool (apktool/zipalign/apksigner/aapt2/keytool)
is auto-discovered, with pure-Python fallbacks for zipalign and manifest
inspection so the pipeline also runs on hosts without x86_64 build-tools
(e.g. arm64 dev boxes).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import axml  # noqa: E402
import smali_patch  # noqa: E402
import zipalign as zipalign_py  # noqa: E402

ARCHIVE_BASE = "https://archive.mozilla.org/pub/fenix/nightly"
OFFICIAL_PACKAGE = "org.mozilla.fenix"
DEFAULT_HOSTS_CONFIG = {"hosts": smali_patch.DEFAULT_HOSTS, "subdomain_suffix": smali_patch.DEFAULT_SUBDOMAIN_SUFFIX}
UA = "Mozilla/5.0 (X11; Linux x86_64) apk-pip-patch-pipeline/1.0"


def log(msg: str) -> None:
    print(f"[apk-pip-patch] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"[apk-pip-patch] ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# --------------------------------------------------------------------------
# step 1: resolve & download
# --------------------------------------------------------------------------

def http_get(url: str, timeout: int = 60, retries: int = 3) -> bytes:
    last = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"GET {url} failed after {retries} attempts: {last}")


def http_get_stream(url: str, dest: str, timeout: int = 60) -> str:
    """Download to dest; return sha256."""
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        total = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            f.write(chunk)
            total += len(chunk)
            if total % (16 << 20) < (1 << 20):
                log(f"  downloaded {total / (1 << 20):.0f} MiB ...")
    return h.hexdigest()


BUILD_DIR_RE = re.compile(
    r"href=\"/pub/fenix/nightly/\d{4}/\d{2}/(\d{4}-\d{2}-\d{2})-(\d{2})-(\d{2})-(\d{2})-fenix-([\w.\-]+)-android-arm64-v8a/\""
)


def list_month(year: int, month: int):
    url = f"{ARCHIVE_BASE}/{year}/{month:02d}/"
    body = http_get(url).decode("utf-8", "replace")
    out = []
    for m in BUILD_DIR_RE.finditer(body):
        date, hh, mm, ss, ver = m.groups()
        out.append({
            "date": date,
            "timestamp": f"{date}-{hh}-{mm}-{ss}",
            "version": ver,
            "dir": f"{date}-{hh}-{mm}-{ss}-fenix-{ver}-android-arm64-v8a",
        })
    return out


def resolve_latest(target_date: str | None = None):
    """Return the newest arm64 build dir (optionally restricted to a date)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    years = range(now.year, now.year - 3, -1)
    for year in years:
        for month in range(12, 0, -1):
            try:
                builds = list_month(year, month)
            except Exception:  # noqa: BLE001 - month may not exist yet
                continue
            if not builds:
                continue
            builds.sort(key=lambda b: b["timestamp"])
            if target_date:
                matches = [b for b in builds if b["date"] == target_date]
                if matches:
                    return matches[-1], f"{ARCHIVE_BASE}/{year}/{month:02d}/"
                continue
            return builds[-1], f"{ARCHIVE_BASE}/{year}/{month:02d}/"
    if target_date:
        raise RuntimeError(f"no arm64 nightly build found for {target_date}")
    raise RuntimeError("no arm64 nightly build found in the last 3 years")


def resolve_apk_url(build_dir: str, month_url: str) -> tuple[str, str]:
    """Return (apk_url, apk_name) for a build dir."""
    body = http_get(f"{month_url}{build_dir}/").decode("utf-8", "replace")
    apks = re.findall(r'href="([^"]+\.apk)"', body)
    apks = [a for a in apks if a.endswith(".apk")]
    if not apks:
        raise RuntimeError(f"no APK artifact listed in {month_url}{build_dir}/")
    # prefer the multi arm64-v8a artifact
    pref = [a for a in apks if "multi.android-arm64-v8a" in a]
    chosen = pref[0] if pref else apks[0]
    if chosen.startswith("/"):
        chosen = "https://archive.mozilla.org" + chosen
    elif not chosen.startswith("http"):
        chosen = f"{month_url}{build_dir}/{chosen}"
    return chosen, chosen.rsplit("/", 1)[-1]


# --------------------------------------------------------------------------
# tool discovery
# --------------------------------------------------------------------------

def _runs(cmd) -> bool:
    try:
        subprocess.run(cmd, capture_output=True, timeout=20)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def find_apktool(explicit: str | None):
    if explicit:
        if explicit.endswith(".jar"):
            return ["java", "-jar", explicit]
        return [explicit]
    for cand in ("apktool",):
        if shutil.which(cand):
            return [cand]
    jar = os.path.expanduser("~/.local/bin/apktool.jar")
    if os.path.isfile(jar):
        return ["java", "-jar", jar]
    die("apktool not found (pass --apktool <jar|binary>)")


def find_zipalign(build_tools_dirs):
    for d in build_tools_dirs:
        p = os.path.join(d, "zipalign")
        if os.access(p, os.X_OK) and _runs([p]):
            return p
    if shutil.which("zipalign") and _runs(["zipalign"]):
        return "zipalign"
    return None  # python fallback


def find_apksigner(build_tools_dirs):
    for d in build_tools_dirs:
        p = os.path.join(d, "apksigner")
        if os.access(p, os.X_OK):
            r = subprocess.run([p, "--version"], capture_output=True, text=True)
            if r.returncode == 0:
                return [p]
        jar = os.path.join(d, "lib", "apksigner.jar")
        if os.path.isfile(jar):
            return ["java", "-jar", jar]
    if shutil.which("apksigner"):
        r = subprocess.run(["apksigner", "--version"], capture_output=True, text=True)
        if r.returncode == 0:
            return ["apksigner"]
    die("apksigner not found (install Android build-tools or pass --build-tools)")


def find_aapt2(build_tools_dirs):
    for d in build_tools_dirs:
        p = os.path.join(d, "aapt2")
        if os.access(p, os.X_OK) and _runs([p, "version"]):
            return p
    return None


def default_build_tools_dirs(explicit: str | None):
    dirs = []
    if explicit:
        dirs.append(explicit)
    env = os.environ.get("ANDROID_BUILD_TOOLS")
    if env:
        dirs.append(env)
    for root in ("/usr/local/lib/android/sdk/build-tools",
                 os.path.expanduser("~/.mozbuild/android-sdk-linux/build-tools"),
                 os.path.expanduser("~/Android/Sdk/build-tools"),
                 "/opt/android-sdk/build-tools"):
        if os.path.isdir(root):
            versions = sorted(os.listdir(root), reverse=True)
            for v in versions:
                p = os.path.join(root, v)
                if os.path.isdir(p):
                    dirs.append(p)
                    break
    return [d for d in dirs if os.path.isdir(d)]


def run_cmd(cmd, **kw):
    log("  $ " + " ".join(cmd))
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        sys.stderr.write(r.stdout or "")
        sys.stderr.write(r.stderr or "")
        die(f"command failed ({r.returncode}): {' '.join(cmd)}")
    return r


# --------------------------------------------------------------------------
# step 5: package id rewrite
# --------------------------------------------------------------------------

def rewrite_package_in_tree(apkout: str, new_package: str, old_package: str) -> dict:
    mpath = os.path.join(apkout, "AndroidManifest.xml")
    with open(mpath, "rb") as f:
        data = f.read()
    new_data, report = axml.rewrite_manifest(data, new_package, old_package)
    if not report.get("changed"):
        raise RuntimeError("package rewrite requested but nothing matched in the manifest")
    with open(mpath, "wb") as f:
        f.write(new_data)
    return report


# --------------------------------------------------------------------------
# main pipeline
# --------------------------------------------------------------------------

def cmd_resolve(args):
    if args.apk_url:
        print(json.dumps({"url": args.apk_url, "explicit": True}, indent=2))
        return
    build, month_url = resolve_latest(args.date)
    url, name = resolve_apk_url(build["dir"], month_url)
    print(json.dumps({
        "url": url,
        "name": name,
        "build_dir": build["dir"],
        "version": build["version"],
        "date": build["date"],
        "month_url": month_url,
    }, indent=2))


def cmd_run(args):
    t0 = time.time()
    workdir = os.path.abspath(args.workdir)
    os.makedirs(workdir, exist_ok=True)
    apk_path = os.path.join(workdir, "source.apk")
    apkout = os.path.join(workdir, "apkout")
    unsigned = os.path.join(workdir, "patched-unsigned.apk")
    aligned = os.path.join(workdir, "patched-aligned.apk")
    out_apk = os.path.abspath(args.out) if args.out else os.path.abspath(
        os.path.join(os.getcwd(), "firefox-nightly-arm64-v8a-patched.apk"))
    report_path = os.path.abspath(args.report) if args.report else os.path.join(workdir, "patch-report.json")

    report = {
        "pipeline": "apk-pip-patch/1.0",
        "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "host": {"platform": platform.platform(), "python": platform.python_version()},
    }

    # ---- tool discovery ----
    apktool = find_apktool(args.apktool)
    bt_dirs = default_build_tools_dirs(args.build_tools)
    zipalign = find_zipalign(bt_dirs)
    apksigner = find_apksigner(bt_dirs)
    aapt2 = find_aapt2(bt_dirs)
    log(f"tools: apktool={' '.join(apktool)} zipalign={zipalign or 'python-fallback'} "
        f"apksigner={' '.join(apksigner)} aapt2={aapt2 or 'skipped'}")
    report["tools"] = {
        "apktool": apktool,
        "zipalign": zipalign or "python-fallback",
        "apksigner": apksigner,
        "aapt2": aapt2,
        "build_tools_dirs": bt_dirs,
    }
    try:
        v = subprocess.run(apktool + ["--version"], capture_output=True, text=True, timeout=60)
        report["tools"]["apktool_version"] = (v.stdout or v.stderr).strip().splitlines()[0]
    except Exception:  # noqa: BLE001
        pass
    try:
        v = subprocess.run(apksigner + ["--version"], capture_output=True, text=True, timeout=60)
        report["tools"]["apksigner_version"] = (v.stdout or v.stderr).strip()
    except Exception:  # noqa: BLE001
        pass

    # ---- step 1: resolve & download ----
    source_url = args.apk_url
    if args.apk:
        apk_path = os.path.abspath(args.apk)
        if not os.path.isfile(apk_path):
            die(f"--apk given but {apk_path} does not exist")
        source_url = source_url or "local"
        log(f"step 1: using local APK {apk_path}")
    elif source_url:
        log(f"step 1: downloading {source_url}")
    else:
        build, month_url = resolve_latest(args.date)
        source_url, _name = resolve_apk_url(build["dir"], month_url)
        report["source_build"] = build
        log(f"step 1: resolved {source_url}")
    # reuse the cached download only when it came from the same URL
    url_marker = os.path.join(workdir, "source.url")
    cached_url = None
    if os.path.isfile(url_marker):
        cached_url = open(url_marker).read().strip()
    reuse = (not args.force_download and os.path.isfile(apk_path)
             and (source_url == "local" or cached_url == source_url))
    if not reuse:
        src_sha = http_get_stream(source_url, apk_path + ".part")
        os.replace(apk_path + ".part", apk_path)
        if source_url != "local":
            with open(url_marker, "w") as f:
                f.write(source_url + "\n")
    else:
        src_sha = sha256_file(apk_path)
        log(f"step 1: reusing cached {apk_path}")
    size = os.path.getsize(apk_path)
    log(f"step 1: sha256={src_sha} size={size}")
    report["source"] = {"url": source_url, "sha256": src_sha, "size_bytes": size}

    # ---- step 2: decode ----
    log("step 2: apktool decode (-r)")
    if os.path.isdir(apkout):
        shutil.rmtree(apkout)
    run_cmd(apktool + ["d", "-r", "-f", "-o", apkout, apk_path])
    smali_dirs = []
    for name in sorted(os.listdir(apkout)):
        if re.match(r"^smali", name) and os.path.isdir(os.path.join(apkout, name)):
            smali_dirs.append(os.path.join(apkout, name))
    if not smali_dirs:
        die("decode produced no smali directories")
    log(f"step 2: smali dirs: {[os.path.basename(d) for d in smali_dirs]}")

    # manifest package check (binary AXML, parsed with our reader)
    with open(os.path.join(apkout, "AndroidManifest.xml"), "rb") as f:
        man = f.read()
    pool = axml.StringPool(man, 8)
    refs = axml.find_attr_string_refs(man, pool, {"package"})
    if not refs or refs[0][4] != OFFICIAL_PACKAGE:
        got = refs[0][4] if refs else None
        die(f"step 2: manifest package is {got!r}, expected {OFFICIAL_PACKAGE!r} (not an official Fenix nightly?)")
    current_package = refs[0][4]
    log(f"step 2: manifest package = {current_package}")
    report["source_package"] = current_package

    # ---- steps 3+4: fingerprint + smali patch ----
    hosts_cfg = DEFAULT_HOSTS_CONFIG
    if args.hosts_config:
        with open(args.hosts_config) as f:
            hosts_cfg = json.load(f)
    log("steps 3-4: fingerprint locate + smali patch")
    patch_rep = smali_patch.patch_tree(
        workdir, smali_dirs,
        hosts=hosts_cfg.get("hosts"),
        debug_logs=args.debug_logs,
        auto_enter=args.auto_enter,
    )
    if not patch_rep.get("patched"):
        die(f"step 3-4: patch did not apply: {patch_rep}")
    log(f"step 3-4: patched via {patch_rep['captures']['strategy']} strategy: "
        f"{patch_rep['captures']['file']} {patch_rep['captures']['method']}")
    report["patch"] = patch_rep["captures"]
    report["patch"]["hosts_config"] = hosts_cfg

    # ---- step 5: package id rewrite ----
    final_package = args.package_id or current_package
    if final_package != current_package:
        log(f"step 5: rewriting package id {current_package} -> {final_package}")
        rw = rewrite_package_in_tree(apkout, final_package, current_package)
        report["package_rewrite"] = {
            "from": current_package,
            "to": final_package,
            "refs": rw["refs"],
            "replaced_indices": rw.get("replaced_indices"),
        }
        log(f"step 5: rewrote {len(rw.get('replaced_indices', []))} pool strings "
            f"({len(rw['refs'])} manifest attr refs inspected)")
    else:
        log("step 5: keeping official package id (no rewrite)")
    report["final_package"] = final_package

    # ---- step 6: rebuild ----
    log("step 6: apktool build")
    build_cache = os.path.join(apkout, "build")
    if os.path.isdir(build_cache):
        shutil.rmtree(build_cache)  # never trust incremental caches for a fresh sign
    if os.path.exists(unsigned):
        os.remove(unsigned)
    run_cmd(apktool + ["b", apkout, "-o", unsigned])
    if not os.path.isfile(unsigned):
        die("step 6: apktool b produced no output")

    # structure check
    with zipfile.ZipFile(unsigned) as z:
        names = set(z.namelist())
        need = {"AndroidManifest.xml", "resources.arsc"}
        missing = need - names
        dex = sorted(n for n in names if re.match(r"^classes\d*\.dex$", n))
        if not dex:
            missing.add("classes*.dex")
        so = [n for n in names if n.startswith("lib/arm64-v8a/") and n.endswith(".so")]
        if missing:
            die(f"step 6: rebuilt APK missing {sorted(missing)}")
        log(f"step 6: ok ({len(dex)} dex, {len(so)} arm64 .so, {len(names)} entries)")
    report["rebuilt"] = {"entries": len(names), "dex": dex, "arm64_so_count": len(so)}

    # ---- step 7: align & sign ----
    log("step 7: zipalign")
    if zipalign:
        run_cmd([zipalign, "-p", "-f", "4", unsigned, aligned])
        report["align"] = {"method": "native", "tool": zipalign}
    else:
        stats = zipalign_py.align_file(unsigned, aligned)
        log(f"step 7: python zipalign fallback: {stats}")
        report["align"] = {"method": "python-fallback", **stats}

    keystore, ks_pass, key_alias, key_pass = resolve_keystore(args, workdir)
    log(f"step 7: signing with keystore {keystore} (alias {key_alias})")
    if os.path.exists(out_apk):
        os.remove(out_apk)
    run_cmd(apksigner + [
        "sign",
        "--ks", keystore,
        "--ks-pass", f"pass:{ks_pass}",
        "--key-pass", f"pass:{key_pass}",
        "--ks-key-alias", key_alias,
        "--out", out_apk,
        aligned,
    ])
    report["signing"] = {"keystore": keystore, "key_alias": key_alias, "generated": key_alias == "androiddebugkey" and keystore.endswith("pip-debug.keystore")}

    # ---- step 8: verify ----
    log("step 8: verify")
    v = run_cmd(apksigner + ["verify", "--print-certs", "--verbose", out_apk])
    cert_sha = None
    m = re.search(r"SHA-256 digest:\s*([0-9A-Fa-f:]+)", v.stdout)
    if m:
        cert_sha = m.group(1).replace(":", "").lower()
    report["signing"]["certificate_sha256"] = cert_sha
    log(f"step 8: apksigner verify OK, signer cert sha256={cert_sha}")

    # final package id check (parse the shipped manifest)
    with zipfile.ZipFile(out_apk) as z:
        man2 = z.read("AndroidManifest.xml")
    pool2 = axml.StringPool(man2, 8)
    refs2 = axml.find_attr_string_refs(man2, pool2, {"package"})
    shipped_package = refs2[0][4] if refs2 else None
    if shipped_package != final_package:
        die(f"step 8: shipped package id {shipped_package!r} != expected {final_package!r}")
    log(f"step 8: shipped package id = {shipped_package}")

    if aapt2:
        b = run_cmd([aapt2, "dump", "badging", out_apk])
        pkg_line = [l for l in b.stdout.splitlines() if l.startswith("package:")]
        report["badging"] = pkg_line[0] if pkg_line else None
        log(f"step 8: aapt2 badging: {report['badging']}")
    else:
        report["badging"] = "skipped (aapt2 unavailable; manifest parsed with pipeline AXML reader)"
        log("step 8: aapt2 unavailable, badging skipped (manifest verified via AXML reader)")

    # Alignment check. apksigner appends its own (compressed) signature
    # entries after our zipalign step -- normal, and harmless because
    # Fenix minSdk >= 24 never reads v1 signatures -- but it means the
    # *signed* artifact is not byte-identical to the aligned one. So:
    #   * native `zipalign -c 4` runs against the pre-sign aligned APK,
    #   * the signed APK gets a stored-entry alignment + integrity check.
    if zipalign:
        run_cmd([zipalign, "-c", "4", aligned])
        report["align_check"] = "native zipalign -c 4 passed (pre-sign artifact)"
    else:
        report["align_check"] = "python zipalign fallback (alignment verified at write time)"
    import struct as _struct

    with open(out_apk, "rb") as f:
        signed_bytes = f.read()
    with zipfile.ZipFile(out_apk) as z:
        if z.testzip() is not None:
            die("step 8: signed APK failed zip integrity check")
        misaligned = []
        for zi in z.infolist():
            lho = zi.header_offset
            nlen, elen = _struct.unpack_from("<HH", signed_bytes, lho + 26)
            data_start = lho + 30 + nlen + elen
            if zi.compress_type == zipfile.ZIP_STORED:
                target = 4096 if zi.filename.endswith(".so") else 4
                if data_start % target:
                    misaligned.append(zi.filename)
    if misaligned:
        die(f"step 8: signed APK has misaligned STORED entries: {misaligned[:5]}")
    report["align_check_signed"] = "signed APK: all STORED entries aligned, zip integrity OK"

    out_sha = sha256_file(out_apk)
    report["output"] = {
        "path": out_apk,
        "sha256": out_sha,
        "size_bytes": os.path.getsize(out_apk),
    }
    report["finished_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    report["duration_s"] = round(time.time() - t0, 1)

    with open(report_path, "w") as f:
        json.dump(report, f, indent=2)
    log(f"done: {out_apk} ({report['output']['size_bytes']} bytes, sha256={out_sha[:16]}...)")
    log(f"report: {report_path}")

    if not args.keep:
        for p in (apkout,):
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
                log(f"cleaned {p} (use --keep to retain)")


def resolve_keystore(args, workdir: str):
    if args.keystore:
        return (os.path.abspath(args.keystore),
                args.keystore_password or "android",
                args.key_alias or "androiddebugkey",
                args.key_password or args.keystore_password or "android")
    # generate a debug keystore
    ks = os.path.join(workdir, "pip-debug.keystore")
    keytool = shutil.which("keytool")
    if not keytool:
        jh = os.environ.get("JAVA_HOME")
        if jh:
            cand = os.path.join(jh, "bin", "keytool")
            if os.access(cand, os.X_OK):
                keytool = cand
    if not keytool:
        die("no keystore provided and keytool not found - cannot generate a debug key")
    if not os.path.exists(ks):
        run_cmd([keytool, "-genkeypair", "-v", "-keystore", ks,
                 "-storepass", "android", "-keypass", "android",
                 "-alias", "androiddebugkey", "-keyalg", "RSA", "-keysize", "2048",
                 "-validity", "10000",
                 "-dname", "CN=Android Debug,O=Android,C=US"])
    return ks, "android", "androiddebugkey", "android"


# --------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("resolve", help="resolve the latest nightly arm64 APK URL")
    pr.add_argument("--date", help="restrict to YYYY-MM-DD")
    pr.add_argument("--apk-url", help="explicit APK URL (bypass resolution)")
    pr.set_defaults(fn=cmd_resolve)

    rr = sub.add_parser("run", help="run the full patch pipeline")
    rr.add_argument("--workdir", default=os.path.join(os.getcwd(), ".cache", "patch-work"))
    rr.add_argument("--apk", help="use a local APK instead of downloading")
    rr.add_argument("--apk-url", help="explicit APK URL (default: resolve latest)")
    rr.add_argument("--date", help="resolve latest build for this date (YYYY-MM-DD)")
    rr.add_argument("--force-download", action="store_true")
    rr.add_argument("--package-id", help="rewrite package id for side-by-side install "
                                         "(default: keep the official org.mozilla.fenix)")
    rr.add_argument("--hosts-config", help="JSON file {hosts:[...], subdomain_suffix:...}")
    rr.add_argument("--debug-logs", action="store_true",
                    help="include Log.d(\"PipYt\", ...) breadcrumbs (off by default)")
    rr.add_argument("--auto-enter", action="store_true",
                    help="set setAutoEnterEnabled(true) on API>=31 params (off by default: "
                         "device testing showed manual onUserLeaveHint entry returning false "
                         "with autoEnter params; plain params match official behavior)")
    rr.add_argument("--out", help="output APK path")
    rr.add_argument("--report", help="patch-report.json path")
    rr.add_argument("--keep", action="store_true", help="keep the decoded tree")
    rr.add_argument("--apktool", help="apktool binary or jar")
    rr.add_argument("--build-tools", help="Android build-tools directory")
    rr.add_argument("--keystore", help="signing keystore (default: generated debug key)")
    rr.add_argument("--keystore-password")
    rr.add_argument("--key-alias")
    rr.add_argument("--key-password")
    rr.set_defaults(fn=cmd_run)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()