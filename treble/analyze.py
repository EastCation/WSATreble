"""Analyse a normalized system image: properties, ABI, layout, compatibility."""
from __future__ import annotations

import os
import struct
from pathlib import Path

from .importers.ext4 import Ext4, Ext4Error, is_ext4_file

ELF_MACHINES = {
    183: ("arm64-v8a", "arm64"),
    62: ("x86_64", "x86_64"),
    40: ("armeabi-v7a", "arm"),
    3: ("x86", "x86"),
}

PROP_CANDIDATES = [
    "/system/build.prop",
    "/system/system/build.prop",
    "/build.prop",
    "/system/product/etc/build.prop",
    "/product/etc/build.prop",
    "/system/system_ext/etc/build.prop",
    "/system_ext/etc/build.prop",
    "/system/vendor/build.prop",
    "/vendor/build.prop",
    "/system/odm/etc/build.prop",
    "/odm/etc/build.prop",
]

INIT_CANDIDATES = [
    "/system/bin/init",
    "/init",
    "/system/system/bin/init",
    "/system/bin/app_process64",
    "/system/bin/app_process32",
    "/system/bin/linker64",
    "/system/bin/linker",
    "/system/bin/sh",
]

ABI_KEYS = [
    "ro.product.cpu.abilist",
    "ro.system.product.cpu.abilist",
    "ro.product.system.cpu.abilist",
    "ro.vendor.product.cpu.abilist",
    "ro.product.vendor.cpu.abilist",
    "ro.product.cpu.abi",
    "ro.product.system.cpu.abi",
    "ro.system.product.cpu.abi",
]


def parse_prop_text(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def parse_elf_arch(head: bytes):
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    ei_class = head[4]
    ei_data = head[5]
    endian = "<" if ei_data == 1 else ">"
    try:
        (machine,) = struct.unpack(endian + "H", head[18:20])
    except Exception:
        return None
    abi, arch = ELF_MACHINES.get(machine, (f"elf-{machine}", "unknown"))
    bits = 64 if ei_class == 2 else 32
    return {"abi": abi, "arch": arch, "bits": bits, "machine": machine}


def analyze_system(path: str | os.PathLike) -> dict:
    """Read properties and layout from an ext4 system image."""
    path = str(path)
    out: dict = {
        "system_size": os.path.getsize(path),
        "props": {},
        "prop_files": [],
        "abi": None,
        "arch": "unknown",
        "abilist": [],
        "android": None,
        "sdk": None,
        "layout": "unknown",
        "treble": False,
        "is_gsi": False,
        "warnings": [],
    }
    if not is_ext4_file(path):
        out["warnings"].append("system image is not an ext4 filesystem")
        return out
    props: dict[str, str] = {}
    try:
        with Ext4(path) as fs:
            for p in PROP_CANDIDATES:
                try:
                    data = fs.read_file(p, max_bytes=2 * 1024 * 1024)
                except Exception:
                    continue
                if not data:
                    continue
                out["prop_files"].append(p)
                parsed = parse_prop_text(data.decode("utf-8", "replace"))
                # do not let later (product/vendor) files override core system props
                for k, v in parsed.items():
                    if k not in props or (not props[k] and v):
                        props[k] = v
            # layout
            has_root_init = False
            try:
                fs.stat("/init", follow=False)
                has_root_init = True
            except Exception:
                pass
            has_system_bin_init = False
            for cand in ("/system/bin/init", "/system/system/bin/init"):
                try:
                    fs.stat(cand)
                    has_system_bin_init = True
                    break
                except Exception:
                    pass
            has_legacy_root = False
            try:
                st = fs.stat("/system/bin/sh")
                has_legacy_root = False  # /system/bin/... exists in SAR too
            except Exception:
                pass
            out["layout"] = "system-as-root" if (has_root_init or has_system_bin_init) else "legacy"
            out["has_root_init"] = has_root_init
            out["has_system_bin_init"] = has_system_bin_init

            def is_nonempty_dir(p):
                try:
                    st = fs.stat(p)
                    if st["type"] != "dir":
                        return False
                    return len([e for e in fs.listdir(p) if e[0] not in (".", "..")]) > 0
                except Exception:
                    return False

            out["nested_product"] = is_nonempty_dir("/system/product")
            out["nested_system_ext"] = is_nonempty_dir("/system/system_ext")
            try:
                out["apex_count"] = len([e for e in fs.listdir("/system/apex") if e[0] not in (".", "..")])
            except Exception:
                out["apex_count"] = 0
            # real /vendor content (non-GSI full ROM dump)
            vendor_has_content = False
            try:
                vendor_has_content = fs.exists("/vendor/build.prop") or fs.exists("/vendor/etc")
            except Exception:
                pass
            out["has_vendor"] = vendor_has_content
            # ELF arch from init
            elf = None
            for cand in INIT_CANDIDATES:
                try:
                    head = fs.read_file(cand, max_bytes=64)
                except Exception:
                    continue
                elf = parse_elf_arch(head)
                if elf:
                    out["elf"] = elf
                    out["elf_file"] = cand
                    break
            try:
                roots = [e[0] for e in fs.listdir("/") if e[0] not in (".", "..")]
                out["root_entries"] = sorted(roots)
            except Exception:
                pass
    except Ext4Error as e:
        out["warnings"].append(f"ext4 read error: {e}")
        return out

    out["props"] = props

    # ABI from build.prop, falling back to ELF
    abilist: list[str] = []
    for k in ABI_KEYS:
        v = props.get(k)
        if v:
            parts = [x.strip() for x in v.split(",") if x.strip()]
            if parts:
                abilist = parts
                break
    if abilist:
        out["abilist"] = abilist
        out["abi"] = abilist[0]
        if out.get("elf") and out["elf"]["abi"] == abilist[0]:
            out["arch"] = out["elf"]["arch"]
        else:
            out["arch"] = {"arm64-v8a": "arm64", "x86_64": "x86_64", "armeabi-v7a": "arm",
                           "x86": "x86"}.get(abilist[0], "unknown")
    elif out.get("elf"):
        out["abi"] = out["elf"]["abi"]
        out["arch"] = out["elf"]["arch"]
        out["abilist"] = [out["elf"]["abi"]]

    out["android"] = props.get("ro.build.version.release") or props.get("ro.system.build.version.release")
    try:
        sdk = props.get("ro.build.version.sdk") or props.get("ro.system.build.version.sdk")
        out["sdk"] = int(sdk) if sdk and sdk.isdigit() else None
    except Exception:
        out["sdk"] = None
    out["security_patch"] = props.get("ro.build.version.security_patch")
    out["brand"] = (props.get("ro.product.brand") or props.get("ro.product.system.brand")
                    or props.get("ro.product.vendor.brand"))
    out["manufacturer"] = (props.get("ro.product.manufacturer") or props.get("ro.product.system.manufacturer"))
    out["model"] = (props.get("ro.product.model") or props.get("ro.product.system.model")
                    or props.get("ro.product.vendor.model"))
    out["device"] = (props.get("ro.product.device") or props.get("ro.product.system.device")
                     or props.get("ro.product.vendor.device"))
    out["product"] = (props.get("ro.product.name") or props.get("ro.product.system.name"))
    out["fingerprint"] = (props.get("ro.build.fingerprint") or props.get("ro.system.build.fingerprint")
                          or props.get("ro.product.system.build.fingerprint"))
    out["build_id"] = props.get("ro.build.id") or props.get("ro.system.build.id")
    out["build_type"] = props.get("ro.build.type") or props.get("ro.system.build.type")
    out["build_tags"] = props.get("ro.build.tags") or props.get("ro.system.build.tags")
    out["display_id"] = props.get("ro.build.display.id") or props.get("ro.system.build.display.id")
    out["treble"] = (props.get("ro.treble.enabled", "").lower() == "true")
    out["is_gsi"] = bool(out["treble"] and out["layout"] == "system-as-root" and not out["has_vendor"])
    out["build_date"] = props.get("ro.build.date") or props.get("ro.system.build.date")

    if out["abi"] == "arm64-v8a":
        out["port_device"] = out["device"]
        out["warnings"].append(
            "arm64-v8a system image: cannot run on x86_64 WSA natively; boot it with the ARM64 emulator engine (TCG software emulation)."
        )
    elif out["abi"] == "x86_64":
        out["warnings"].append("x86_64 system image: can use the x86_64 emulator engine (WHPX accelerated).")
    if out.get("elf_file") and out["abi"] and out["elf"] and out["elf"]["abi"] != out["abi"]:
        out["warnings"].append(
            f"ABI mismatch: build.prop says {out['abi']} but {out['elf_file']} is {out['elf']['abi']}"
        )
    if out["is_gsi"] and out.get("nested_product"):
        out["warnings"].append("GSI carries nested product/system_ext inside /system (generic image layout).")
    return out


def suggest_engine(analysis: dict) -> dict:
    """Recommend an engine profile for an imported system image."""
    abi = analysis.get("abi")
    arch = analysis.get("arch")
    if abi == "x86_64" or arch == "x86_64":
        return {
            "engine": "emulator-x86_64",
            "profile": "x86_64-emulator",
            "compat": "good",
            "reason": "x86_64 image: hardware-accelerated via WHPX on this machine.",
        }
    if abi == "arm64-v8a" or arch == "arm64":
        return {
            "engine": "qemu-arm64",
            "profile": "arm64-qemu-tcg",
            "compat": "experimental",
            "reason": "arm64 image on an x86_64 PC: runs under upstream QEMU virt machine with TCG (software CPU emulation, slower).",
        }
    return {
        "engine": "emulator",
        "profile": "arm64-emulator" if arch == "arm" else "x86_64-emulator",
        "compat": "unsupported" if arch == "unknown" else "experimental",
        "reason": f"unsupported or unknown ABI: {abi or arch}",
    }


def compat_report(analysis: dict) -> list[dict]:
    """Per-engine capability notes shown in the UI."""
    abi = analysis.get("abi")
    arch = analysis.get("arch")
    android = analysis.get("android") or "?"
    notes = []
    if arch == "arm64":
        notes.append({"engine": "Android Emulator (ARM64 / TCG)", "support": "experimental",
                      "detail": f"Android {android} arm64-v8a image. Boots on the generic ARM64 emulator baseline using software CPU emulation; first boot can take several minutes."})
        notes.append({"engine": "WSA slot (x86_64 / WHPX)", "support": "no",
                      "detail": "WSA uses an x86_64 kernel and requires x86_64 userspace; arm64 system images cannot boot there."})
    elif arch == "x86_64":
        notes.append({"engine": "Android Emulator (x86_64 / WHPX)", "support": "good",
                      "detail": "Hardware-accelerated boot on the generic x86_64 emulator baseline."})
        notes.append({"engine": "WSA slot (x86_64 / WHPX)", "support": "experimental",
                      "detail": "x86_64 image is architecture-compatible with WSA, but Microsoft's WSA vendor expects WSA-patched system images."})
    else:
        notes.append({"engine": "Any", "support": "no", "detail": f"Architecture {abi or arch} is not supported yet."})
    return notes
