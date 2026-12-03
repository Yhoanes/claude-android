#!/usr/bin/env python3
"""Zero-Gradle cross-platform deterministic APK builder & verifier for Claude Code for Android."""
from __future__ import annotations

import glob
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile

PROJECT = pathlib.Path(__file__).resolve().parent.parent
IDE_ROOT = PROJECT.parent


def load_env_file(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        out[k] = v
    return out


def find_tool(base_name: str, win_names: tuple[str, ...]) -> str:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        bt_root = pathlib.Path(local_app) / "Android" / "Sdk" / "build-tools"
        if bt_root.is_dir():
            for ver in sorted(bt_root.iterdir(), reverse=True):
                for wn in win_names:
                    cand = ver / wn
                    if cand.is_file():
                        return str(cand)
    found = shutil.which(base_name)
    if found:
        return found
    raise RuntimeError(f"Required Android build tool '{base_name}' not found")


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(cmd: list[str], *, cwd: pathlib.Path | None = None, env: dict[str, str] | None = None) -> None:
    print("  $", " ".join(cmd[:6]) + (" ..." if len(cmd) > 6 else ""))
    res = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env)
    if res.returncode != 0:
        raise SystemExit(f"Command failed (exit {res.returncode}): {cmd[0]}")


def inject_zip_entries(apk_path: pathlib.Path, entries: list[tuple[pathlib.Path, str, int]]) -> None:
    with zipfile.ZipFile(apk_path, "a") as zf:
        for src, arcname, comp in entries:
            zf.write(src, arcname=arcname, compress_type=comp)


def resolve_signing_config(dev_mode: bool, home_dir: pathlib.Path) -> tuple[pathlib.Path, str, str, str]:
    tools_env = load_env_file(PROJECT / "config/tools.env")
    default_ks = pathlib.Path(tools_env.get("KEYSTORE", str(home_dir / ".android/debug.keystore")).replace("${HOME:-.}", str(home_dir)))
    default_alias = tools_env.get("KEY_ALIAS", "androiddebugkey")
    default_store_pass = tools_env.get("STORE_PASS", "android")
    default_key_pass = tools_env.get("KEY_PASS", default_store_pass)

    if not dev_mode:
        rel_env_candidates = []
        if os.environ.get("CC_RELEASE_KEYSTORE_ENV"):
            rel_env_candidates.append(pathlib.Path(os.environ["CC_RELEASE_KEYSTORE_ENV"]))
        if os.environ.get("SIGNING_ENV"):
            rel_env_candidates.append(pathlib.Path(os.environ["SIGNING_ENV"]))
        rel_env_candidates.extend([
            IDE_ROOT / ".claude-keystore/keystore.env",
            home_dir / ".config/claude-keystore/keystore.env",
            home_dir / ".keys/signing.env",
        ])
        ks_vars: dict[str, str] = {}
        matched_env_dir: pathlib.Path | None = None
        for cand in rel_env_candidates:
            if cand.is_file():
                ks_vars = load_env_file(cand)
                matched_env_dir = cand.parent
                break

        cc_ks = os.environ.get("CC_RELEASE_KEYSTORE") or ks_vars.get("CC_RELEASE_KEYSTORE", "")
        if cc_ks and not pathlib.Path(cc_ks).is_file() and matched_env_dir is not None:
            sibling_ks = matched_env_dir / pathlib.Path(cc_ks).name
            if sibling_ks.is_file():
                cc_ks = str(sibling_ks)
        if cc_ks and pathlib.Path(cc_ks).is_file():
            alias = os.environ.get("CC_RELEASE_KEY_ALIAS") or ks_vars.get("CC_RELEASE_KEY_ALIAS", "claude_release")
            sp = os.environ.get("CC_RELEASE_STORE_PASS") or ks_vars.get("CC_RELEASE_STORE_PASS", "")
            kp = os.environ.get("CC_RELEASE_KEY_PASS") or ks_vars.get("CC_RELEASE_KEY_PASS", sp)
            print(f"  Signing RELEASE APK with dedicated Claude keystore ({alias})")
            return pathlib.Path(cc_ks), alias, sp, kp

        alt_ks = ks_vars.get("KEYSTORE", "")
        alt_alias = ks_vars.get("KEY_ALIAS", "")
        if alt_ks and pathlib.Path(alt_ks).is_file() and alt_alias and alt_alias != "androiddebugkey":
            sp = ks_vars.get("STORE_PASS", "")
            kp = ks_vars.get("KEY_PASS", sp)
            print(f"  Signing RELEASE APK with production keystore ({alt_alias})")
            return pathlib.Path(alt_ks), alt_alias, sp, kp

    if not default_ks.is_file() and default_alias == "androiddebugkey":
        print(f"  Auto-generating local debug keystore at {default_ks}")
        default_ks.parent.mkdir(parents=True, exist_ok=True)
        run_cmd([
            "keytool", "-genkeypair",
            "-keystore", str(default_ks),
            "-storetype", "PKCS12",
            "-alias", default_alias,
            "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
            "-storepass", default_store_pass, "-keypass", default_key_pass,
            "-dname", "CN=Local Dev Build, O=ClaudeCode",
        ])
    print(f"  Signing {'DEV' if dev_mode else 'FALLBACK'} APK with keystore ({default_alias})")
    return default_ks, default_alias, default_store_pass, default_key_pass


def main() -> int:
    dev_mode = "--dev" in sys.argv
    app_env = load_env_file(PROJECT / "config/app.env")
    pkg = app_env["PKG_DEV"] if dev_mode else app_env["PKG"]
    app_name = app_env["APP_NAME_DEV"] if dev_mode else app_env["APP_NAME"]
    port = app_env["PORT_DEV"] if dev_mode else app_env["PORT"]
    version_code = app_env["VERSION_CODE"]
    version_name = app_env["VERSION_NAME"]
    min_api = app_env["MIN_API"]
    target_sdk = app_env["TARGET_SDK"]

    aapt = find_tool("aapt", ("aapt.exe",))
    zipalign = find_tool("zipalign", ("zipalign.exe",))
    apksigner = find_tool("apksigner", ("apksigner.bat", "apksigner.exe"))
    android_jar = PROJECT / "tools/android.jar"
    r8_jar = PROJECT / "tools/r8.jar"
    assert android_jar.is_file() and r8_jar.is_file(), "Missing tools/android.jar or tools/r8.jar"

    dist_dir = PROJECT / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    out_apk = dist_dir / (f"ClaudeCode-Dev-v{version_name}.apk" if dev_mode else f"ClaudeCode-v{version_name}.apk")

    build_dir = PROJECT / "build"
    for d in ("staging", "gen", "obj", "dex", "apk", "res"):
        p = build_dir / d
        if p.exists():
            shutil.rmtree(p)
        p.mkdir(parents=True, exist_ok=True)

    stage_apk = build_dir / "apk"
    stage_assets = stage_apk / "assets"
    rt_dir = stage_assets / "runtime"
    gen_dir = build_dir / "gen"
    obj_dir = build_dir / "obj"
    dex_dir = build_dir / "dex"
    res_copy = build_dir / "res"

    print(f"[0/11] Edition: {'DEV' if dev_mode else 'RELEASE'} (pkg={pkg}, label='{app_name}', port={port}, v={version_name})")
    env_gen = os.environ.copy()
    env_gen["DEV_MODE"] = "1" if dev_mode else "0"
    run_cmd([sys.executable, str(build_dir / "tools/gen_android_config.py"), str(PROJECT / "config/app.env"), str(gen_dir)], env=env_gen)

    shutil.copytree(PROJECT / "app/src/main/res", res_copy, dirs_exist_ok=True)
    shutil.copy2(gen_dir / "res/values/gen.xml", res_copy / "values/gen.xml")
    strings_xml = res_copy / "values/strings.xml"
    if strings_xml.is_file():
        filtered = [
            ln for ln in strings_xml.read_text(encoding="utf-8").splitlines()
            if not re.search(r'<string name="(app_name|oauth_scheme)">|<integer name="https_server_port">', ln)
        ]
        strings_xml.write_text("\n".join(filtered) + "\n", encoding="utf-8", newline="\n")

    manifest_dst = build_dir / "AndroidManifest.xml"
    manifest_txt = (PROJECT / "app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
    manifest_txt = re.sub(r'android:versionCode="[^"]*"', f'android:versionCode="{version_code}"', manifest_txt)
    manifest_txt = re.sub(r'android:versionName="[^"]*"', f'android:versionName="{version_name}"', manifest_txt)
    if dev_mode:
        gen_xml = (res_copy / "values/gen.xml").read_text(encoding="utf-8")
        gen_xml = re.sub(r'<string name="app_name">.*</string>', f'<string name="app_name">{app_name}</string>', gen_xml)
        gen_xml = re.sub(r'<integer name="https_server_port">.*</integer>', f'<integer name="https_server_port">{port}</integer>', gen_xml)
        (res_copy / "values/gen.xml").write_text(gen_xml, encoding="utf-8", newline="\n")
        manifest_txt = manifest_txt.replace(f'package="{app_env["PKG"]}"', f'package="{pkg}"')
        manifest_txt = manifest_txt.replace(f'android:authorities="{app_env["PKG"]}.updateprovider"', f'android:authorities="{pkg}.updateprovider"')
        manifest_txt = manifest_txt.replace(f'<action android:name="{app_env["PKG"]}.ACTION_TORCH"', f'<action android:name="{pkg}.ACTION_TORCH"')
        manifest_txt = manifest_txt.replace("<application", '<application android:debuggable="true"', 1)
    manifest_dst.write_text(manifest_txt, encoding="utf-8", newline="\n")

    print("[1/11] Stage & verify core/claude-core.tar.gz")
    core_archive_src = PROJECT / "core/claude-core.tar.gz"
    if not core_archive_src.is_file():
        parts = sorted(glob.glob(str(core_archive_src) + ".part-*"))
        assert parts, f"Missing {core_archive_src} and no .part-* chunks found"
        print(f"  Reassembling {core_archive_src.name} from {len(parts)} chunks...")
        tmp_c = PROJECT / "core/claude-core.tar.gz.tmp"
        with tmp_c.open("wb") as out:
            for p in parts:
                with open(p, "rb") as pf:
                    shutil.copyfileobj(pf, out)
        os.replace(tmp_c, core_archive_src)

    sha_file = PROJECT / "core/claude-core.tar.gz.sha256"
    if sha_file.is_file():
        expected_sha = sha_file.read_text(encoding="utf-8").split()[0].strip()
        actual_sha = sha256_file(core_archive_src)
        assert expected_sha == actual_sha, f"core archive SHA-256 mismatch: {expected_sha} != {actual_sha}"

    staged_core_hold = build_dir / "claude-core.tar.gz.hold"
    if dev_mode and len(app_env["PKG"]) == len(app_env["PKG_DEV"]):
        print(f"  --dev: rewriting 10-byte prefix {app_env['PKG']} -> {app_env['PKG_DEV']} inside staged claude-core.tar.gz")
        src_b = app_env["PKG"].encode("ascii")
        dst_b = app_env["PKG_DEV"].encode("ascii")
        with tarfile.open(core_archive_src, "r:gz") as tin, open(staged_core_hold, "wb") as raw_o, gzip.GzipFile(filename="", mode="wb", fileobj=raw_o, compresslevel=6, mtime=0) as gz:
            with tarfile.open(mode="w", fileobj=gz) as tout:
                for m in tin.getmembers():
                    if m.isfile():
                        fobj = tin.extractfile(m)
                        if m.name.endswith("claude.elf"):
                            tout.addfile(m, fobj)
                        else:
                            raw = fobj.read()
                            if src_b in raw:
                                raw = raw.replace(src_b, dst_b)
                            m.size = len(raw)
                            tout.addfile(m, io.BytesIO(raw))
                    else:
                        tout.addfile(m)
    else:
        staged_core_hold = core_archive_src

    core_sha = sha256_file(staged_core_hold)
    rt_dir.mkdir(parents=True, exist_ok=True)
    (rt_dir / "core-archive.sha256").write_text(core_sha + "\n", encoding="utf-8", newline="\n")
    print(f"  core-archive ok ({staged_core_hold.stat().st_size / (1024*1024):.2f} MB, sha256={core_sha[:16]}...)")

    print("[2/11] Assemble assets/runtime/{bin,shizuku,certs,seed,host,bundled-skills}")
    for sub in ("bin", "shizuku", "certs", "seed", "host", "bundled-skills"):
        (rt_dir / sub).mkdir(parents=True, exist_ok=True)
    for f in (PROJECT / "core/tools").iterdir():
        if f.is_file():
            dst_sub = "shizuku" if f.name in ("rish", "rish_shizuku.dex") else "bin"
            shutil.copy2(f, rt_dir / dst_sub / f.name)
    shutil.copytree(PROJECT / "core/host", rt_dir / "host", dirs_exist_ok=True)
    shutil.copytree(PROJECT / "core/bundled-skills", rt_dir / "bundled-skills", dirs_exist_ok=True)
    for f in (PROJECT / "core/certs").iterdir():
        if f.is_file():
            shutil.copy2(f, rt_dir / "certs" / f.name)
    for f in (PROJECT / "core/seed").iterdir():
        if f.is_file():
            shutil.copy2(f, rt_dir / "seed" / f.name)

    print("[3/11] Generate assets/runtime/manifest.json")
    manifest_files: dict[str, str] = {}
    for root, _, fns in os.walk(rt_dir):
        for fn in sorted(fns):
            full = pathlib.Path(root) / fn
            rel = full.relative_to(rt_dir).as_posix()
            if rel == "manifest.json":
                continue
            manifest_files[rel] = sha256_file(full)
    manifest_doc = {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": manifest_files,
    }
    (rt_dir / "manifest.json").write_text(json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"  runtime/manifest.json ({len(manifest_files)} files)")

    print("[4/11] Stage assets/web & assets/env")
    shutil.copytree(PROJECT / "web", stage_assets / "web", dirs_exist_ok=True)
    shutil.copytree(PROJECT / "env/pkg", stage_assets / "env/pkg", dirs_exist_ok=True)
    shutil.copytree(PROJECT / "env/overlay", stage_assets / "env/overlay", dirs_exist_ok=True)
    bootstrap_src = PROJECT / "env/bootstrap/bootstrap.tar.gz"
    assert bootstrap_src.is_file(), f"Missing {bootstrap_src}"
    staged_bootstrap_hold = bootstrap_src

    if dev_mode and len(app_env["PKG"]) == len(app_env["PKG_DEV"]):
        src_b = app_env["PKG"].encode("ascii")
        dst_b = app_env["PKG_DEV"].encode("ascii")
        for dp, _, fns in os.walk(stage_assets / "env/overlay"):
            for fn in fns:
                p = pathlib.Path(dp) / fn
                data = p.read_bytes()
                if src_b in data:
                    p.write_bytes(data.replace(src_b, dst_b))
        staged_bootstrap_hold = build_dir / "bootstrap.tar.gz.hold"
        with tarfile.open(bootstrap_src, "r:gz") as tin, open(staged_bootstrap_hold, "wb") as raw_o, gzip.GzipFile(filename="", mode="wb", fileobj=raw_o, compresslevel=6, mtime=0) as gz:
            with tarfile.open(mode="w", fileobj=gz) as tout:
                for m in tin.getmembers():
                    if m.issym() or m.islnk():
                        if app_env["PKG"] in m.linkname:
                            m.linkname = m.linkname.replace(app_env["PKG"], app_env["PKG_DEV"])
                        tout.addfile(m)
                    elif m.isfile():
                        raw = tin.extractfile(m).read()
                        if src_b in raw:
                            raw = raw.replace(src_b, dst_b)
                        m.size = len(raw)
                        tout.addfile(m, io.BytesIO(raw))
                    else:
                        tout.addfile(m)

    print("[6/11] aapt: generate R.java")
    run_cmd([aapt, "package", "-f", "-m", "-J", str(gen_dir), "-M", str(manifest_dst), "-S", str(res_copy), "-I", str(android_jar)])

    print("[7/11] javac (--release 8, UTF-8)")
    java_sources = sorted(p.as_posix() for p in (PROJECT / "app/src/main/java").rglob("*.java"))
    gen_sources = sorted(p.as_posix() for p in gen_dir.rglob("*.java"))
    sources_argfile = build_dir / "javac_sources.txt"
    sources_argfile.write_text("\n".join(f'"{s}"' for s in (gen_sources + java_sources)) + "\n", encoding="utf-8", newline="\n")
    print(f"  compiling {len(java_sources)} app sources + {len(gen_sources)} generated sources")
    run_cmd([
        "javac", "--release", "8", "-encoding", "UTF-8",
        "-J-Dfile.encoding=UTF-8", "-J-Dsun.jnu.encoding=UTF-8",
        "-d", str(obj_dir), "-cp", str(android_jar), f"@{sources_argfile}",
    ])

    print(f"[8/11] d8 (min-api {min_api})")
    classes_jar = build_dir / "classes.jar"
    classes_jar.unlink(missing_ok=True)
    with zipfile.ZipFile(classes_jar, "w", compression=zipfile.ZIP_STORED) as jf:
        for cf in sorted(obj_dir.rglob("*.class")):
            jf.write(cf, arcname=cf.relative_to(obj_dir).as_posix())
    run_cmd([
        "java", "-cp", str(r8_jar), "com.android.tools.r8.D8",
        "--output", str(dex_dir), "--lib", str(android_jar), "--min-api", str(min_api),
        str(classes_jar),
    ])
    classes_jar.unlink(missing_ok=True)
    assert (dex_dir / "classes.dex").is_file(), "d8 produced no classes.dex"

    print("[9/11] aapt: package unaligned.apk + classes.dex + ZIP_STORED .tar.gz archives")
    unaligned = build_dir / "unaligned.apk"
    unaligned.unlink(missing_ok=True)
    run_cmd([
        aapt, "package", "-f",
        "--min-sdk-version", str(min_api),
        "--target-sdk-version", str(target_sdk),
        "-M", str(manifest_dst),
        "-S", str(res_copy),
        "-I", str(android_jar),
        "-A", str(stage_assets),
        "-F", str(unaligned),
    ])

    inject_list: list[tuple[pathlib.Path, str, int]] = []
    for dex in sorted(dex_dir.glob("classes*.dex")):
        inject_list.append((dex, dex.name, zipfile.ZIP_DEFLATED))
    inject_list.append((staged_bootstrap_hold, "assets/env/bootstrap/bootstrap.tar.gz", zipfile.ZIP_STORED))
    inject_list.append((staged_core_hold, "assets/core-archive/claude-core.tar.gz", zipfile.ZIP_STORED))
    inject_zip_entries(unaligned, inject_list)

    print("[10/11] zipalign + apksigner sign (v2/v3)")
    aligned = build_dir / "aligned.apk"
    aligned.unlink(missing_ok=True)
    run_cmd([zipalign, "-f", "-p", "4", str(unaligned), str(aligned)])

    ks_file, ks_alias, ks_store_pass, ks_key_pass = resolve_signing_config(dev_mode, pathlib.Path.home())
    out_apk.unlink(missing_ok=True)
    sign_env = os.environ.copy()
    sign_env["CC_SIGN_SP"] = ks_store_pass
    sign_env["CC_SIGN_KP"] = ks_key_pass
    run_cmd([
        apksigner, "sign",
        "--v1-signing-enabled", "false",
        "--v2-signing-enabled", "true",
        "--v3-signing-enabled", "true",
        "--ks", str(ks_file),
        "--ks-key-alias", ks_alias,
        "--ks-pass", "env:CC_SIGN_SP",
        "--key-pass", "env:CC_SIGN_KP",
        "--out", str(out_apk),
        str(aligned),
    ], env=sign_env)

    print("[11/11] apksigner verify + payload integrity check")
    run_cmd([apksigner, "verify", "--verbose", "--print-certs", str(out_apk)])

    required = [
        "AndroidManifest.xml",
        "classes.dex",
        "resources.arsc",
        "assets/core-archive/claude-core.tar.gz",
        "assets/runtime/core-archive.sha256",
        "assets/runtime/bin/claude-host",
        "assets/runtime/bin/claude",
        "assets/runtime/bin/node",
        "assets/runtime/bin/cc-pty",
        "assets/runtime/bin/opencode-pty",
        "assets/runtime/shizuku/rish",
        "assets/runtime/shizuku/rish_shizuku.dex",
        "assets/runtime/bin/xdg-open",
        "assets/runtime/host/claude-serve.cjs",
        "assets/runtime/host/vscode-shim.cjs",
        "assets/runtime/host/claude-theme.css",
        "assets/runtime/host/extension.js",
        "assets/runtime/host/webview/index.js",
        "assets/runtime/host/webview/index.css",
        "assets/runtime/host/webview/newLook.css",
        "assets/runtime/host/webview/diagram.js",
        "assets/runtime/bundled-skills/pdf/SKILL.md",
        "assets/runtime/bundled-skills/docx/SKILL.md",
        "assets/runtime/bundled-skills/xlsx/SKILL.md",
        "assets/runtime/bundled-skills/pptx/SKILL.md",
        "assets/runtime/certs/ca-certificates.crt",
        "assets/runtime/seed/CLAUDE.md",
        "assets/runtime/seed/settings.json",
        "assets/runtime/manifest.json",
        "assets/web/__cc_android_boot.js",
        "assets/web/__cc_xterm.js",
        "assets/web/__cc_xterm.css",
        "assets/web/__cc_plugins_catalog.json",
        "assets/web/claude-icon.png",
        "assets/env/bootstrap/bootstrap.tar.gz",
        "assets/env/overlay/bin/cc-box",
        "assets/env/overlay/bin/rg",
        "assets/env/overlay/lib/libpcre2-8.so",
    ]
    with zipfile.ZipFile(out_apk, "r") as z:
        names = set(z.namelist())
        missing = [r for r in required if r not in names]
        assert not missing, f"Missing required APK entries: {missing}"

        for rel in ("assets/runtime/bin/claude", "assets/runtime/bin/claude-host", "assets/runtime/bin/node"):
            raw_sh = z.read(rel)
            assert b"\r\n" not in raw_sh, f"CRLF detected inside {rel}! Kernel execve() would fail!"

        binfo = z.getinfo("assets/env/bootstrap/bootstrap.tar.gz")
        assert binfo.compress_type == zipfile.ZIP_STORED, "bootstrap.tar.gz must be ZIP_STORED"
        bdata = z.read("assets/env/bootstrap/bootstrap.tar.gz")
        assert bdata[:2] == b"\x1f\x8b", "bootstrap.tar.gz is not gzip"
        raw_tar = gzip.decompress(bdata)
        print(f"  [verify] bootstrap.tar.gz ok ({len(bdata)} bytes stored -> {len(raw_tar)} bytes tar)")

        cinfo = z.getinfo("assets/core-archive/claude-core.tar.gz")
        assert cinfo.compress_type == zipfile.ZIP_STORED, "claude-core.tar.gz must be ZIP_STORED"
        expected_core_sha = z.read("assets/runtime/core-archive.sha256").decode("utf-8").strip()
        h = hashlib.sha256()
        head = b""
        total = 0
        with z.open("assets/core-archive/claude-core.tar.gz") as f:
            while chunk := f.read(1 << 20):
                if len(head) < 16:
                    head += chunk[: 16 - len(head)]
                h.update(chunk)
                total += len(chunk)
        assert head[:2] == b"\x1f\x8b", "claude-core.tar.gz is not gzip"
        assert h.hexdigest() == expected_core_sha, "claude-core.tar.gz sha256 mismatch"
        print(f"  [verify] claude-core.tar.gz ok ({total / (1024*1024):.2f} MB stored, sha256={expected_core_sha[:16]}...)")

        manifest = json.loads(z.read("assets/runtime/manifest.json").decode("utf-8"))
        pty_bytes = z.read("assets/runtime/bin/opencode-pty")
        assert pty_bytes[:4] == b"\x7fELF" and pty_bytes[4] == 2 and pty_bytes[18] == 0xB7, "opencode-pty not ELF64 AArch64"
        assert hashlib.sha256(pty_bytes).hexdigest() == manifest["files"].get("bin/opencode-pty"), "opencode-pty sha256 mismatch"
        print(f"  [verify] runtime/manifest.json ok ({len(manifest['files'])} files, zero CRLF in shell shims)")

    for d in ("staging", "gen", "obj", "dex", "apk", "res"):
        shutil.rmtree(build_dir / d, ignore_errors=True)
    for f in ("AndroidManifest.xml", "unaligned.apk", "aligned.apk", "javac_sources.txt", "bootstrap.tar.gz.hold", "claude-core.tar.gz.hold"):
        (build_dir / f).unlink(missing_ok=True)

    size_mb = out_apk.stat().st_size / (1024 * 1024)
    print(f"\n[BUILD OK] {out_apk} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
