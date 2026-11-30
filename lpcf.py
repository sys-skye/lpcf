#!/usr/bin/env python3
"""lpcf: Launchpad <-> FLpad crossflash helper.

Downloads Novation firmware from the Components API, inspects it, re-wraps
FLpad firmware for a Launchpad X / Mini MK3 bootloader (and the other way
round), and flashes it over MIDI.

No Novation firmware is bundled; everything is fetched from Novation's own
servers when you run it.

  lpcf.py list       [--product P]
  lpcf.py download   [--product P ...] [--all] [--all-builds] [--out DIR]
  lpcf.py inspect    FILE
  lpcf.py crossflash SOURCE --to TARGET [--out FILE] [--version V] [--force]
  lpcf.py identify
  lpcf.py flash      FILE [--yes] [--delay-ms 2]
  lpcf.py restore    --to TARGET [--yes]

Downloading, inspecting and wrapping need only the standard library.
identify / flash / restore need python-rtmidi (pip install python-rtmidi).
"""
import argparse
import hashlib
import json
import os
import re
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

API = "https://components.novationmusic.com/api/v2/firmwares"
USER_AGENT = "lpcf/1.0 (+Launchpad crossflash helper)"

APP_ORIGIN = 0x0800C000          # application start, after the 48 KB bootloader
APP_SIZE = 0x14000               # 80 KB application region on these STM32F401 boards

NOVATION = [0x00, 0x20, 0x29]
UPDATE_INIT, UPDATE_WRITE, UPDATE_FINISH, UPDATE_HEADER = 0x71, 0x72, 0x73, 0x7C
LPX_FAMILY = 0x02
BLOCK_BYTES, BLOCK_7BIT = 32, 37
INQUIRY = [0xF0, 0x7E, 0x7F, 0x06, 0x01, 0xF7]


@dataclass
class Product:
    key: str
    slug: str        # Components API product name
    pid: int         # product id in the firmware update header
    family: int      # family code in the MIDI device inquiry reply
    fmt: str         # "nibbles" (Launchpad) or "bytes" (FLpad) version encoding
    name: str


PRODUCTS = {
    "lpx": Product("lpx", "launchpad-x", 0x0C, 0x03, "nibbles", "Launchpad X"),
    "minimk3": Product("minimk3", "launchpad-mini-mk3", 0x0D, 0x13, "nibbles", "Launchpad Mini MK3"),
    "flpad": Product("flpad", "flpad", 0x20, 0x5F, "bytes", "FLpad"),
    "flpadmini": Product("flpadmini", "flpad-mini", 0x21, 0x6F, "bytes", "FLpad Mini"),
}
OTHER_PIDS = {0x0E: "Launchpad Pro MK3"}
TWIN = {"lpx": "flpad", "flpad": "lpx", "minimk3": "flpadmini", "flpadmini": "minimk3"}


def by_pid(pid):
    return next((p for p in PRODUCTS.values() if p.pid == pid), None)


def by_family(fam):
    return next((p for p in PRODUCTS.values() if p.family == fam), None)


# ---------------------------------------------------------------- helpers

def _crc_table():
    t = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if c & 0x80000000 else (c << 1)
        t.append(c & 0xFFFFFFFF)
    return t


CRC_TABLE = _crc_table()


def crc32_stm(data):
    """CRC-32 as the STM32 CRC unit computes it: MSB first, init 0xFFFFFFFF, no final xor."""
    c = 0xFFFFFFFF
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ CRC_TABLE[(c >> 24) ^ b]
    return c


def nibbles(n):
    return [(n >> s) & 0xF for s in range(28, -1, -4)]


def from_nibbles(vals):
    n = 0
    for v in vals:
        n = (n << 4) | (v & 0xF)
    return n


def pack7(block):
    """32 bytes -> 37 seven-bit bytes, MSB first; the stream is padded with 1 bits."""
    out = bytearray(BLOCK_7BIT)
    for k in range(BLOCK_BYTES * 8):
        bit = (block[k // 8] >> (7 - k % 8)) & 1
        out[k // 7] |= bit << (6 - k % 7)
    return out


def unpack7(payload):
    out = bytearray(BLOCK_BYTES)
    for k in range(BLOCK_BYTES * 8):
        bit = (payload[k // 7] >> (6 - k % 7)) & 1
        out[k // 8] |= bit << (7 - k % 8)
    return out


def http_get(url):
    """HTTPS GET with certificate checks. python.org builds on macOS often lack a CA bundle,
    so fall back to certifi, then to the system curl, instead of turning verification off."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
            raise
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
            return r.read()
    except ImportError:
        pass
    try:
        return subprocess.run(["curl", "-fsSL", "-A", USER_AGENT, url], check=True, capture_output=True, timeout=120).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        raise urllib.error.URLError("certificate check failed and curl fallback failed (%s); on macOS run 'Install Certificates.command' from your Python folder" % e)


def die(msg, code=1):
    print("error: " + msg, file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------- update files

@dataclass
class Update:
    family: int
    pid: int
    init_version: list
    header_version: list
    data: bytes

    @property
    def product(self):
        return by_pid(self.pid)

    @property
    def build(self):
        v = self.init_version
        if self.product and self.product.fmt == "bytes":
            return v[2] * 128 + v[3]
        return int("".join("%x" % (x & 0xF) for x in v[3:6]), 10) if all((x & 0xF) < 10 for x in v[3:6]) else None

    def label(self):
        p = self.product
        return (p.name if p else OTHER_PIDS.get(self.pid, "product 0x%02X" % self.pid)) + (" build %s" % self.build if self.build else "")


def split_sysex(raw):
    msgs, cur = [], None
    for b in raw:
        if b == 0xF0:
            cur = bytearray()
        elif b == 0xF7:
            if cur is not None:
                msgs.append(bytes(cur))
            cur = None
        elif cur is not None:
            cur.append(b)
    return msgs


def parse_update(raw):
    """Parse a Launchpad X-family update .syx into an Update (CRC checked)."""
    init = header = finish = None
    writes = []
    for m in split_sysex(raw):
        if len(m) < 5 or list(m[:4]) != NOVATION + [0x00]:
            continue
        t, p = m[4], m[5:]
        if t == UPDATE_INIT:
            init = p
        elif t == UPDATE_HEADER:
            header = p
        elif t == UPDATE_WRITE:
            writes.append(p)
        elif t == UPDATE_FINISH:
            finish = p
    if init is None or header is None or finish is None:
        raise ValueError("not a Launchpad X-family firmware update (missing INIT, HEADER or FINISH)")
    if init[0] != LPX_FAMILY:
        raise ValueError("update family 0x%02X is not the Launchpad X family" % init[0])
    size, crc = from_nibbles(header[7:15]), from_nibbles(header[15:23])
    # the device receives blocks 1..n first and block 0 last (FINISH)
    data = bytes(unpack7(finish)) + b"".join(bytes(unpack7(w)) for w in writes)
    data = data[:size]
    if len(data) != size:
        raise ValueError("file holds %d bytes, header says %d" % (len(data), size))
    if crc32_stm(data) != crc:
        raise ValueError("CRC mismatch: header 0x%08X, data 0x%08X" % (crc, crc32_stm(data)))
    return Update(init[0], init[1], list(init[2:8]), list(header[1:7]), data)


def encode_update(data, product, version6):
    """Build an update .syx for `product` the same way Novation's files are laid out."""
    out = bytearray()

    def msg(t, payload):
        out.extend(bytes([0xF0] + NOVATION + [0x00, t]) + bytes(payload) + b"\xF7")

    hdr_version = version6 if product.fmt == "bytes" else [0x30 | v for v in version6]
    msg(UPDATE_INIT, [LPX_FAMILY, product.pid] + version6)
    msg(UPDATE_HEADER, [0x00] + hdr_version + nibbles(len(data)) + nibbles(crc32_stm(data)))
    blocks = max(1, -(-len(data) // BLOCK_BYTES))
    padded = data + b"\xFF" * (blocks * BLOCK_BYTES - len(data))
    for j in range(1, blocks):
        msg(UPDATE_WRITE, pack7(padded[j * BLOCK_BYTES:(j + 1) * BLOCK_BYTES]))
    msg(UPDATE_FINISH, pack7(padded[:BLOCK_BYTES]))
    return bytes(out)


def make_version(product, build, major=1, minor=0):
    if product.fmt == "bytes":
        # FLpad 1.1 build 437 is sent as 01 01 03 35 00 00: major, minor, build in two 7-bit bytes
        return [major & 0x7F, minor & 0x7F, (build >> 7) & 0x7F, build & 0x7F, 0, 0]
    digits = "%03d" % build
    if len(digits) != 3:
        raise ValueError("Launchpad version must be a 3-digit build number")
    return [0, 0, 0] + [int(d) for d in digits]


def parse_version_arg(s):
    parts = [int(x) for x in s.split(".")]
    if len(parts) == 1:
        return 1, 0, parts[0]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise ValueError("--version is BUILD or MAJOR.MINOR.BUILD, e.g. 437 or 1.1.437")


# ---------------------------------------------------------------- analysis

FLASH_KEYS = {0x45670123, 0xCDEF89AB}


def words(data):
    n = len(data) // 4
    return set(struct.unpack_from("<%dI" % n, data[:n * 4]))


def pll_configs(ws):
    """Plausible RCC_PLLCFGR values (HSE source) among the literal words."""
    out = set()
    for w in ws:
        if w & 0xF0BC8000 or not w & (1 << 22):
            continue
        m, n, q = w & 0x3F, (w >> 6) & 0x1FF, (w >> 24) & 0xF
        if 2 <= m <= 63 and 50 <= n <= 432 and 2 <= q <= 15:
            out.add(w)
    return out


def usb_names(data):
    return sorted({s.decode() for s in re.findall(rb"[A-Za-z][A-Za-z0-9 \-]{1,40} (?:MIDI|DAW|HID|Onboarding Drive)[A-Za-z ]{0,8}", data)})


def analyze(data):
    ws = words(data)
    sp, reset = struct.unpack_from("<II", data, 0)
    return {
        "size": len(data),
        "sp": sp,
        "reset": reset,
        "reset_in_app": APP_ORIGIN <= reset < APP_ORIGIN + APP_SIZE,
        "fits": len(data) <= APP_SIZE,
        "flash_keys": bool(ws & FLASH_KEYS),
        "boot_refs": sorted(w for w in ws if 0x08000000 <= w < APP_ORIGIN),
        "pll": pll_configs(ws),
        "usb": usb_names(data),
    }


# RCC_PLLCFGR literal found in Launchpad X and FLpad firmware but not in the Mini MK3 / FLpad Mini
# builds; a cheap way to tell the full-size board from the mini one.
X_CLOCK_WORD = 0x07402A0C


def compat_checks(src, ref):
    a, b = analyze(src), analyze(ref)
    sa, sb = X_CLOCK_WORD in a["pll"], X_CLOCK_WORD in b["pll"]
    return [
        ("fits the 80 KB app region", a["fits"], "%d of %d bytes" % (a["size"], APP_SIZE)),
        ("starts at the app origin 0x%08X" % APP_ORIGIN, a["reset_in_app"] and b["reset_in_app"], "reset vector 0x%08X" % a["reset"]),
        ("same initial stack pointer as target stock", a["sp"] == b["sp"], "0x%08X vs 0x%08X" % (a["sp"], b["sp"])),
        ("same clock setup as target stock", sa == sb, "%s board vs %s board" % ("full-size" if sa else "mini", "full-size" if sb else "mini")),
        ("no internal-flash unlock code (can't touch the bootloader)", not a["flash_keys"] or b["flash_keys"], "unlock keys present" if a["flash_keys"] else "none found"),
    ]


# ---------------------------------------------------------------- Components API

def firmware_list():
    return json.loads(http_get(API))["firmwares"]


def latest_entry(slug):
    fws = [f for f in firmware_list() if f["product"] == slug and f.get("firmware_type") == "firmware"]
    if not fws:
        die("Components lists no firmware for '%s'" % slug)
    return max(fws, key=lambda f: f["build"])


def entry_version(entry):
    major, minor = 1, 0
    try:
        bits = [int(x) for x in re.findall(r"\d+", entry.get("version") or "")[:2]]
        major, minor = (bits + [0, 0])[:2]
    except ValueError:
        pass
    return major, minor, entry["build"]


def cache_dir(args):
    d = getattr(args, "cache", None) or os.path.join(os.getcwd(), "firmware-cache")
    os.makedirs(d, exist_ok=True)
    return d


def get_stock(product, args):
    """Latest stock firmware for a product, cached on disk."""
    entry = latest_entry(product.slug)
    path = os.path.join(cache_dir(args), "%s-%d.syx" % (product.slug, entry["build"]))
    if not os.path.exists(path):
        print("downloading %s %s (build %d) from Novation..." % (product.name, entry["version"], entry["build"]))
        with open(path, "wb") as f:
            f.write(http_get(entry["url"]))
    raw = open(path, "rb").read()
    return entry, path, parse_update(raw)


# ---------------------------------------------------------------- commands

def cmd_list(args):
    fws = firmware_list()
    if args.product:
        fws = [f for f in fws if f["product"] == args.product]
    fws.sort(key=lambda f: (f["product"], f["build"]))
    for f in fws:
        print("%4d  %-24s build %-6s v%-12s %s" % (f["id"], f["product"], f["build"], f["version"], f.get("firmware_type", "")))
    print("%d entries" % len(fws))


def cmd_download(args):
    fws = firmware_list()
    if args.all:
        wanted = None
    else:
        wanted = set(args.product or [p.slug for p in PRODUCTS.values()])
    fws = [f for f in fws if wanted is None or f["product"] in wanted]
    if not args.all_builds:
        best = {}
        for f in fws:
            k = (f["product"], f.get("firmware_type"))
            if k not in best or f["build"] > best[k]["build"]:
                best[k] = f
        fws = list(best.values())
    fws.sort(key=lambda f: (f["product"], f["build"]))
    manifest = []
    for f in fws:
        d = os.path.join(args.out, f["product"])
        os.makedirs(d, exist_ok=True)
        raw = http_get(f["url"])
        ext = ".syx" if raw[:1] == b"\xF0" else ".zip" if raw[:2] == b"PK" else ".bin"
        base = os.path.join(d, "%s-%s-%s" % (f["product"], f.get("firmware_type", "fw"), f["build"]))
        with open(base + ext, "wb") as fh:
            fh.write(raw)
        rec = {k: f.get(k) for k in ("id", "product", "firmware_type", "build", "version", "release_notes")}
        rec.update(file=os.path.relpath(base + ext, args.out), sha256=hashlib.sha256(raw).hexdigest())
        note = ""
        if ext == ".syx":
            try:
                u = parse_update(raw)
                with open(base + ".bin", "wb") as fh:
                    fh.write(u.data)
                rec.update(bin=os.path.relpath(base + ".bin", args.out), crc_ok=True, size=len(u.data))
                note = "  -> .bin %d bytes, CRC ok" % len(u.data)
            except ValueError:
                pass
        manifest.append(rec)
        print("%-24s build %-6s %s%s" % (f["product"], f["build"], os.path.basename(base + ext), note))
        time.sleep(0.2)
    with open(os.path.join(args.out, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=1)
    print("saved %d files to %s" % (len(manifest), args.out))


def load_any(path, args, product_hint=None):
    raw = open(path, "rb").read()
    if raw[:1] == b"\xF0":
        return parse_update(raw)
    p = PRODUCTS.get(product_hint) if product_hint else None
    if not p:
        die("%s is a raw .bin; say which product it is with --from" % path)
    return Update(LPX_FAMILY, p.pid, [], [], raw)


def cmd_inspect(args):
    u = load_any(args.file, args, args.source_product)
    a = analyze(u.data)
    print("file          %s" % args.file)
    print("product       %s (update product id 0x%02X)" % (u.label(), u.pid))
    if u.init_version:
        print("version bytes %s" % " ".join("%02X" % v for v in u.init_version))
    print("size          %d bytes (%s the 80 KB app region)" % (a["size"], "fits" if a["fits"] else "DOES NOT fit"))
    print("vectors       SP 0x%08X  reset 0x%08X (%s)" % (a["sp"], a["reset"], "inside app region" if a["reset_in_app"] else "OUTSIDE app region"))
    print("PLL config    %s" % (", ".join("0x%08X" % x for x in sorted(a["pll"])) or "none found"))
    print("flash unlock  %s" % ("present: this image can write internal flash" if a["flash_keys"] else "none (cannot rewrite the bootloader)"))
    print("bootloader    reads %s" % (", ".join("0x%08X" % x for x in a["boot_refs"]) or "nothing"))
    print("USB names     %s" % (", ".join(a["usb"]) or "none found"))


def cmd_crossflash(args):
    target = PRODUCTS.get(args.to)
    if not target:
        die("--to must be one of: " + ", ".join(PRODUCTS))
    major = minor = build = None
    if args.source in PRODUCTS:
        src_product = PRODUCTS[args.source]
        entry, path, u = get_stock(src_product, args)
        major, minor, build = entry_version(entry)
        print("source: %s (%s)" % (u.label(), path))
    else:
        u = load_any(args.source, args, args.source_product)
        src_product = u.product
        if u.init_version and src_product:
            build = u.build
            if src_product.fmt == "bytes":
                major, minor = u.init_version[0], u.init_version[1]
        print("source: %s (%s)" % (u.label(), args.source))
    if args.version:
        major, minor, build = parse_version_arg(args.version)
    if build is None:
        die("could not tell the firmware version; pass --version, e.g. 1.1.437")
    if src_product and TWIN.get(src_product.key) != target.key and src_product.key != target.key:
        msg = "%s is not the twin of %s; only FLpad <-> Launchpad X and FLpad Mini <-> Mini MK3 share hardware" % (src_product.name, target.name)
        if not args.force:
            die(msg + " (use --force to try anyway)")
        print("warning: " + msg)

    _, ref_path, ref = get_stock(target, args)
    print("checking against %s stock (%s):" % (target.name, os.path.basename(ref_path)))
    ok = True
    for name, passed, detail in compat_checks(u.data, ref.data):
        print("  [%s] %s  (%s)" % ("ok" if passed else "FAIL", name, detail))
        ok &= passed
    if not ok and not args.force:
        die("compatibility checks failed; not writing anything (use --force to override)")

    version6 = make_version(target, build, major or 1, minor or 0)
    out = encode_update(u.data, target, version6)
    out_path = args.out or "%s-%d-for-%s.syx" % ((src_product.slug if src_product else "firmware"), build, target.key)
    with open(out_path, "wb") as fh:
        fh.write(out)
    # round-trip: the file we wrote must decode back to the exact same image
    back = parse_update(out)
    assert back.data == u.data and back.pid == target.pid
    print("wrote %s: %s image wrapped for the %s bootloader (product 0x%02X, version %s)" % (
        out_path, (src_product.name if src_product else "firmware"), target.name, target.pid, " ".join("%02X" % v for v in version6)))
    tested = src_product and src_product.key == "flpad" and target.key == "lpx"
    if not tested and src_product and src_product.key != target.key:
        print("note: only FLpad -> Launchpad X has been flashed on real hardware so far; this pair is untested.")


# ---------------------------------------------------------------- MIDI

def rtmidi_mod():
    try:
        import rtmidi
        return rtmidi
    except ImportError:
        die("this command needs python-rtmidi: pip install python-rtmidi")


def inquiry(rtmidi, only_out=None, wait=0.6):
    ins = rtmidi.MidiIn().get_ports()
    outs = rtmidi.MidiOut().get_ports()
    listeners = []
    for i, name in enumerate(ins):
        mi = rtmidi.MidiIn()
        mi.ignore_types(sysex=False)
        mi.open_port(i)
        listeners.append((name, mi))
    for j, name in enumerate(outs):
        if only_out is not None and j != only_out:
            continue
        mo = rtmidi.MidiOut()
        mo.open_port(j)
        mo.send_message(INQUIRY)
        mo.close_port()
    time.sleep(wait)
    replies = []
    for name, mi in listeners:
        while True:
            m = mi.get_message()
            if not m:
                break
            d = m[0]
            if d[:5] == [0xF0, 0x7E, d[2], 0x06, 0x02] and d[5:8] == NOVATION:
                replies.append((name, d))
        mi.close_port()
    return replies, outs


def describe(d):
    fam, flag = d[8], d[9]
    p = by_family(fam)
    name = p.name if p else {0x23: "Launchpad Pro MK3"}.get(fam, "family 0x%02X" % fam)
    mode = "bootloader" if flag == 0x11 else "firmware"
    ver = d[12:-1]
    return "%s, %s, version %s" % (name, mode, " ".join("%02X" % v for v in ver))


def cmd_identify(args):
    rtmidi = rtmidi_mod()
    replies, _ = inquiry(rtmidi)
    if not replies:
        print("no Novation device answered")
    for name, d in replies:
        print("%-36s %s" % (name, describe(d)))


def find_bootloader(rtmidi, family):
    outs = rtmidi.MidiOut().get_ports()
    for j, name in enumerate(outs):
        replies, _ = inquiry(rtmidi, only_out=j, wait=0.4)
        for _, d in replies:
            if d[8] == family and d[9] == 0x11:
                return j, name, d
    return None


def do_flash(raw, args):
    rtmidi = rtmidi_mod()
    u = parse_update(raw)
    p = u.product
    if not p:
        die("this tool only flashes Launchpad X, Mini MK3, FLpad and FLpad Mini images")
    found = find_bootloader(rtmidi, p.family)
    if not found:
        replies, _ = inquiry(rtmidi)
        seen = "; ".join(describe(d) for _, d in replies) or "nothing"
        die("no %s bootloader found (saw: %s).\nUnplug it, hold the top-right button (Capture MIDI / Shift), plug it back in, then run this again." % (p.name, seen))
    j, port, d = found
    print("target: %s on '%s'" % (describe(d), port))
    print("image:  %s, %d bytes, CRC ok" % (u.label(), len(u.data)))
    if not args.yes:
        if input("Type FLASH to write it: ").strip() != "FLASH":
            die("cancelled", 0)
    msgs = [bytes([0xF0]) + m + b"\xF7" for m in split_sysex(raw)]
    mo = rtmidi.MidiOut()
    mo.open_port(j)
    t0 = time.monotonic()
    for k, m in enumerate(msgs, 1):
        mo.send_message(list(m))
        time.sleep(args.delay_ms / 1000.0)
        if k % 400 == 0 or k == len(msgs):
            print("  %d/%d messages (%.1fs)" % (k, len(msgs), time.monotonic() - t0), flush=True)
    mo.close_port()
    print("sent; waiting for the device to reboot...")
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        time.sleep(1.5)
        try:
            replies, _ = inquiry(rtmidi)
        except Exception:
            continue
        apps = [(n, r) for n, r in replies if r[9] != 0x11]
        if apps:
            for n, r in apps:
                print("  %-34s %s" % (n, describe(r)))
            return
    print("no reply yet; replug the device and run 'identify'.")


def cmd_flash(args):
    do_flash(open(args.file, "rb").read(), args)


def cmd_restore(args):
    target = PRODUCTS.get(args.to)
    if not target:
        die("--to must be one of: " + ", ".join(PRODUCTS))
    _, path, _ = get_stock(target, args)
    print("restoring stock %s from %s" % (target.name, path))
    do_flash(open(path, "rb").read(), args)


def main():
    ap = argparse.ArgumentParser(description="Launchpad <-> FLpad crossflash helper")
    ap.add_argument("--cache", help="where downloaded stock firmware is kept (default ./firmware-cache)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="list firmware Novation Components offers")
    s.add_argument("--product", help="e.g. flpad, launchpad-x")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("download", help="download firmware and decode it to .bin")
    s.add_argument("--product", action="append", help="Components product name; repeatable (default: the four Launchpad/FLpad models)")
    s.add_argument("--all", action="store_true", help="every product Components lists")
    s.add_argument("--all-builds", action="store_true", help="every build, not just the latest")
    s.add_argument("--out", default="firmware", help="output folder (default ./firmware)")
    s.set_defaults(func=cmd_download)

    s = sub.add_parser("inspect", help="decode and analyse a .syx (or .bin with --from)")
    s.add_argument("file")
    s.add_argument("--from", dest="source_product", choices=list(PRODUCTS))
    s.set_defaults(func=cmd_inspect)

    s = sub.add_parser("crossflash", help="re-wrap firmware for another model's bootloader")
    s.add_argument("source", help="a .syx/.bin file, or a model key (" + ", ".join(PRODUCTS) + ") to fetch its latest firmware")
    s.add_argument("--to", required=True, choices=list(PRODUCTS))
    s.add_argument("--from", dest="source_product", choices=list(PRODUCTS), help="model of a raw .bin source")
    s.add_argument("--version", help="override the version, BUILD or MAJOR.MINOR.BUILD")
    s.add_argument("--out", help="output .syx path")
    s.add_argument("--force", action="store_true", help="write even if a compatibility check fails")
    s.set_defaults(func=cmd_crossflash)

    s = sub.add_parser("identify", help="ask connected Novation devices who they are")
    s.set_defaults(func=cmd_identify)

    s = sub.add_parser("flash", help="send a firmware .syx to a device in bootloader mode")
    s.add_argument("file")
    s.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    s.add_argument("--delay-ms", type=float, default=2.0)
    s.set_defaults(func=cmd_flash)

    s = sub.add_parser("restore", help="flash the latest stock firmware for a model")
    s.add_argument("--to", required=True, choices=list(PRODUCTS))
    s.add_argument("--yes", action="store_true")
    s.add_argument("--delay-ms", type=float, default=2.0)
    s.set_defaults(func=cmd_restore)

    args = ap.parse_args()
    try:
        args.func(args)
    except ValueError as e:
        die(str(e))
    except OSError as e:
        if isinstance(e, urllib.error.URLError):
            die("could not reach Novation's servers: %s" % e)
        die(str(e))
    except urllib.error.URLError as e:
        die("could not reach Novation's servers: %s" % e)


if __name__ == "__main__":
    main()
