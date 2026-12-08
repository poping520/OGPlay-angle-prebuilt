#!/usr/bin/env python3
"""Package and verify a small, relocatable ANGLE SDK for OGPlay."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
import shutil
import tempfile

from android_exports import verify_android_exports
from ios_frameworks import verify_ios_framework, version_tuple


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPOSITORY_ROOT / "angle"
DEFAULT_BUILD = DEFAULT_SOURCE / "out" / "ogplay"
DEFAULT_DESTINATION = REPOSITORY_ROOT / ".local" / "angle-sdk"
DEFAULT_HEADERS = REPOSITORY_ROOT / "include"
DEFAULT_LICENSES = REPOSITORY_ROOT / "licenses"
BUILD_MANIFEST = "ogplay-angle-manifest.json"
SDK_MANIFEST = "manifest.json"
HEADER_DIRECTORIES = ("EGL", "GLES", "GLES2", "GLES3", "KHR")
LICENSE_SOURCES = (
    ("LICENSE", "ANGLE.txt"),
    ("third_party/zlib/LICENSE", "third-party/zlib.txt"),
    ("third_party/spirv-tools/src/LICENSE", "third-party/SPIRV-Tools.txt"),
    ("third_party/vulkan-loader/src/LICENSE.txt", "third-party/Vulkan-Loader.txt"),
    (
        "third_party/vulkan_memory_allocator/LICENSE.txt",
        "third-party/Vulkan-Memory-Allocator.txt",
    ),
    ("third_party/astc-encoder/src/LICENSE.txt", "third-party/ASTC-Encoder.txt"),
    ("src/common/third_party/xxhash/LICENSE", "third-party/xxHash.txt"),
)
WINDOWS_RUNTIME_FILES = ("d3dcompiler_47.dll", "vulkan-1.dll")
LINUX_RUNTIME_FILES = ("libvk_swiftshader.so", "vk_swiftshader_icd.json")
MACOS_RUNTIME_FILES = ("libvk_swiftshader.dylib", "vk_swiftshader_icd.json")
PLATFORMS = ("windows", "linux", "macos", "android", "ios")

# ANGLE's Vulkan backend dlopens the Vulkan loader by basename at runtime. On
# Linux the OGPlay test executable carries a RUNPATH into the SDK lib/ dir, so
# the loader only looks there and never falls back to the system loader. The
# Vulkan loader therefore must ship next to libEGL/libGLESv2 for the SDK to be
# self-contained. Windows/macOS reach Vulkan through their own system loaders
# (vulkan-1.dll / MoltenVK) and do not need this file.
LINUX_VULKAN_LOADER = "libvulkan.so.1"


def swiftshader_runtime_files(platform_name: str, gn_args: list) -> tuple[str, ...]:
    """Return the SwiftShader runtime files required for the platform, if any.

    Windows always ships d3dcompiler/vulkan; Linux/macOS ship SwiftShader only
    when the build enabled it, matching the ANGLE SDK consumer contract.
    """
    if platform_name == "windows":
        return WINDOWS_RUNTIME_FILES
    if "angle_enable_swiftshader=true" not in gn_args:
        return ()
    if platform_name == "linux":
        return LINUX_RUNTIME_FILES
    if platform_name == "macos":
        return MACOS_RUNTIME_FILES
    return ()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"cannot read JSON manifest {path}: {error}") from error
    if not isinstance(value, dict):
        raise RuntimeError(f"manifest root must be an object: {path}")
    return value


def safe_relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise RuntimeError(f"unsafe SDK path: {value!r}")
    return path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def copy_file(source: Path, destination_root: Path, relative: str) -> None:
    target_path = safe_relative_path(relative)
    target = destination_root.joinpath(*target_path.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def copy_header_tree(source: Path, destination: Path) -> None:
    include = source / "include"
    for directory in HEADER_DIRECTORIES:
        header_root = include / directory
        if not header_root.is_dir():
            raise RuntimeError(f"ANGLE header directory is missing: {header_root}")
        shutil.copytree(header_root, destination / directory)


def copy_licenses(
    source: Path, destination: Path, windows_sdk_license: Path | None
) -> None:
    angle_license = source / "LICENSE"
    if not angle_license.is_file():
        raise RuntimeError(f"ANGLE license is missing: {angle_license}")
    for source_name, destination_name in LICENSE_SOURCES:
        license_path = source / source_name
        if license_path.is_file():
            copy_file(license_path, destination, destination_name)
    if windows_sdk_license is not None:
        if not windows_sdk_license.is_file():
            raise RuntimeError(f"Windows SDK license is missing: {windows_sdk_license}")
        copy_file(
            windows_sdk_license, destination, "Microsoft-Windows-SDK.rtf"
        )


def artifact_destination(platform_name: str, artifact: str) -> str:
    if platform_name == "windows":
        if artifact.endswith((".dll.lib", ".lib")):
            return f"lib/{artifact}"
        if artifact.endswith(".dll"):
            return f"bin/{artifact}"
    return f"lib/{artifact}"


def manifest_files(destination: Path) -> list[dict[str, object]]:
    files: list[dict[str, object]] = []
    for path in sorted(item for item in destination.rglob("*") if item.is_file()):
        if path.name == SDK_MANIFEST and path.parent == destination:
            continue
        if path.name == ".DS_Store":
            continue
        relative = path.relative_to(destination).as_posix()
        files.append({"path": relative, "size": path.stat().st_size, "sha256": sha256(path)})
    return files


def write_manifest(destination: Path, manifest: dict) -> None:
    (destination / SDK_MANIFEST).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


def verify_manifest_files(root: Path, files: list) -> set[str]:
    if not isinstance(files, list) or not files:
        raise RuntimeError(f"manifest has no files: {root / SDK_MANIFEST}")
    declared: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise RuntimeError("manifest file entry must be an object")
        relative = safe_relative_path(str(entry.get("path", ""))).as_posix()
        if relative in declared:
            raise RuntimeError(f"duplicate manifest file: {relative}")
        declared.add(relative)
        path = root.joinpath(*PurePosixPath(relative).parts)
        if not path.is_file():
            raise RuntimeError(f"manifest file is missing: {relative}")
        if path.stat().st_size != entry.get("size") or sha256(path) != entry.get("sha256"):
            raise RuntimeError(f"manifest file failed integrity check: {relative}")
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path != root / SDK_MANIFEST and path.name != ".DS_Store"
    }
    extras = sorted(actual - declared)
    if extras:
        raise RuntimeError(f"directory contains undeclared files: {', '.join(extras)}")
    return declared


def git_commit(source: Path) -> str:
    import subprocess

    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=source,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    return result.stdout.strip()


def package_headers(
    source: Path, destination: Path, angle_commit: str | None = None
) -> Path:
    if destination.exists():
        raise RuntimeError(f"headers destination already exists: {destination}")
    commit = angle_commit or git_commit(source)
    destination.mkdir(parents=True)
    try:
        copy_header_tree(source, destination)
        for directory in HEADER_DIRECTORIES:
            if not (destination / directory).is_dir():
                raise RuntimeError(f"packaged header directory is missing: {directory}")
        manifest = {
            "schema_version": 1,
            "kind": "headers",
            "angle_commit": commit,
            "files": manifest_files(destination),
        }
        write_manifest(destination, manifest)
        verify_headers(destination)
    except Exception:
        shutil.rmtree(destination)
        raise
    return destination


def package_licenses(
    source: Path,
    destination: Path,
    windows_sdk_license: Path | None,
    angle_commit: str | None = None,
) -> Path:
    if destination.exists():
        raise RuntimeError(f"licenses destination already exists: {destination}")
    commit = angle_commit or git_commit(source)
    destination.mkdir(parents=True)
    try:
        copy_licenses(source, destination, windows_sdk_license)
        write_manifest(destination, {
            "schema_version": 1,
            "kind": "licenses",
            "angle_commit": commit,
            "files": manifest_files(destination),
        })
        verify_licenses(destination)
    except Exception:
        shutil.rmtree(destination)
        raise
    return destination


def package_sdk(
    build: Path,
    destination_root: Path,
    include_symbols: bool,
) -> Path:
    build_manifest = read_json(build / BUILD_MANIFEST)
    required = ("angle_commit", "platform", "target_cpu", "configuration", "gn_args")
    missing = [name for name in required if name not in build_manifest]
    if missing:
        raise RuntimeError(f"build manifest is missing: {', '.join(missing)}")
    verify_build_metadata(build_manifest)
    platform_name = str(build_manifest["platform"])
    if platform_name not in PLATFORMS:
        raise RuntimeError(f"unsupported SDK platform: {platform_name}")
    target_cpu = str(build_manifest["target_cpu"])
    configuration = str(build_manifest["configuration"])
    destination = destination_root / f"{platform_name}-{target_cpu}" / configuration
    if destination.exists():
        raise RuntimeError(f"SDK destination already exists: {destination}")
    destination.mkdir(parents=True)
    try:
        artifacts = build_manifest.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            raise RuntimeError("build manifest has no artifacts")
        if platform_name == "ios" and set(artifacts) != {"libEGL.framework", "libGLESv2.framework"}:
            raise RuntimeError("iOS build must contain the two dynamic frameworks")
        for name_value in artifacts:
            name = safe_relative_path(str(name_value))
            if len(name.parts) != 1:
                raise RuntimeError(f"build artifact must be a file name: {name}")
            artifact = build / name.name
            if platform_name == "ios":
                if not artifact.is_dir():
                    raise RuntimeError(f"build framework is missing: {artifact}")
                shutil.copytree(artifact, destination / "lib" / name.name)
                continue
            if not artifact.is_file():
                raise RuntimeError(f"build artifact is missing: {artifact}")
            copy_file(artifact, destination, artifact_destination(platform_name, name.name))
        runtime_artifacts: list[str] = []
        runtime_files = swiftshader_runtime_files(
            platform_name, build_manifest["gn_args"]
        )
        for name in runtime_files:
            runtime = build / name
            if not runtime.is_file():
                raise RuntimeError(f"ANGLE runtime dependency is missing: {runtime}")
            copy_file(runtime, destination, f"bin/{name}")
            runtime_artifacts.append(f"bin/{name}")
        if (
            platform_name == "linux"
            and "angle_enable_vulkan=true" in build_manifest["gn_args"]
        ):
            loader = build / LINUX_VULKAN_LOADER
            if not loader.is_file():
                raise RuntimeError(
                    f"ANGLE Vulkan loader dependency is missing: {loader}"
                )
            copy_file(loader, destination, f"lib/{LINUX_VULKAN_LOADER}")
        if platform_name == "windows" and include_symbols:
            for symbol in sorted(build.glob("*.pdb")):
                copy_file(symbol, destination, f"symbols/{symbol.name}")
        if (destination / "include").exists():
            raise RuntimeError("platform SDK must not contain include/; use shared headers")
        manifest = {
            "schema_version": 1,
            "angle_commit": build_manifest["angle_commit"],
            "platform": platform_name,
            "target_cpu": target_cpu,
            "configuration": configuration,
            "gn_args": build_manifest["gn_args"],
            "runtime_artifacts": runtime_artifacts,
            "shared_headers": "include",
            "shared_licenses": "licenses",
            "files": manifest_files(destination),
        }
        if "source_patches" in build_manifest:
            manifest["source_patches"] = build_manifest["source_patches"]
        if "toolchain" in build_manifest:
            manifest["toolchain"] = build_manifest["toolchain"]
        write_manifest(destination, manifest)
        verify_sdk(destination)
    except Exception:
        shutil.rmtree(destination)
        raise
    return destination


def verify_headers(headers: Path) -> dict:
    manifest = read_json(headers / SDK_MANIFEST)
    if manifest.get("schema_version") != 1:
        raise RuntimeError("unsupported ANGLE headers manifest schema")
    if manifest.get("kind") != "headers":
        raise RuntimeError("headers manifest kind must be 'headers'")
    if not manifest.get("angle_commit"):
        raise RuntimeError("headers manifest is missing angle_commit")
    declared = verify_manifest_files(headers, manifest.get("files"))
    for directory in HEADER_DIRECTORIES:
        if not any(path == directory or path.startswith(f"{directory}/") for path in declared):
            raise RuntimeError(f"headers package is missing directory: {directory}")
    return manifest


def verify_licenses(licenses: Path) -> dict:
    manifest = read_json(licenses / SDK_MANIFEST)
    if manifest.get("schema_version") != 1 or manifest.get("kind") != "licenses":
        raise RuntimeError(f"unsupported ANGLE licenses manifest: {licenses}")
    if not manifest.get("angle_commit"):
        raise RuntimeError("licenses manifest is missing angle_commit")
    if "ANGLE.txt" not in verify_manifest_files(licenses, manifest.get("files")):
        raise RuntimeError("licenses package is missing ANGLE.txt")
    return manifest


def verify_build_metadata(manifest: dict) -> None:
    # Older schema-1 packages remain readable; validate new metadata when present.
    if "source_patches" in manifest:
        patches = manifest["source_patches"]
        if not isinstance(patches, list) or not patches:
            raise RuntimeError("source_patches must be a nonempty list")
        seen = set()
        for patch in patches:
            if not isinstance(patch, dict) or not isinstance(patch.get("path"), str):
                raise RuntimeError("source patch must contain a path and SHA-256")
            path = safe_relative_path(patch["path"]).as_posix()
            if path in seen or not re.fullmatch(r"[0-9a-f]{64}", str(patch.get("sha256", ""))):
                raise RuntimeError("invalid or duplicate source patch metadata")
            seen.add(path)
    platform_name = manifest.get("platform")
    if "toolchain" in manifest and platform_name == "windows":
        toolchain = manifest["toolchain"]
        if not isinstance(toolchain, dict):
            raise RuntimeError("Windows toolchain metadata must be an object")
        for name in ("visual_studio", "msvc", "cl", "windows_sdk", "d3dcompiler_47"):
            entry = toolchain.get(name)
            if not isinstance(entry, dict) or any(
                not isinstance(entry.get(field), str) or not entry[field].strip()
                for field in ("path", "version")
            ):
                raise RuntimeError(f"Windows toolchain metadata is missing {name} fields")
    if platform_name == "ios" and ("toolchain" not in manifest or "source_patches" not in manifest):
        raise RuntimeError("iOS manifest requires toolchain and source_patches")
    if "toolchain" in manifest and platform_name in {"macos", "ios"}:
        toolchain = manifest["toolchain"]
        if not isinstance(toolchain, dict):
            raise RuntimeError("Apple toolchain metadata must be an object")
        sdk_key = "iphoneos_sdk" if platform_name == "ios" else "macos_sdk"
        for name, fields in (("clang", ("path", "version")),
                             ("xcode", ("version", "build")),
                             (sdk_key, ("path", "version"))):
            entry = toolchain.get(name)
            if not isinstance(entry, dict) or any(
                not isinstance(entry.get(field), str) or not entry[field].strip()
                for field in fields
            ):
                raise RuntimeError(f"Apple toolchain metadata is missing {name} fields")
        minimum = str(toolchain.get(f"{platform_name}_deployment_target", ""))
        if not re.fullmatch(r"\d+(?:\.\d+){1,2}", minimum):
            raise RuntimeError("Apple toolchain metadata has no valid deployment target")
        if platform_name == "ios":
            if not (version_tuple("14.0") <= version_tuple(minimum) <= version_tuple("16.0")):
                raise RuntimeError("iOS minimum version must be between 14.0 and 16.0")
            if not re.fullmatch(r"\d+(?:\.\d+){1,2}", toolchain[sdk_key]["version"]):
                raise RuntimeError("invalid iPhoneOS SDK version")
            args = manifest.get("gn_args", [])
            required = {'target_os="ios"', 'target_cpu="arm64"', 'target_environment="device"',
                        f'ios_deployment_target="{minimum}"', "ios_enable_code_signing=false",
                        "angle_enable_metal=true", "angle_enable_gl=false", "angle_enable_cgl=false",
                        "angle_enable_vulkan=false", "angle_enable_swiftshader=false"}
            if manifest.get("target_cpu") != "arm64" or not required.issubset(args):
                raise RuntimeError("iOS SDK must use arm64/device Metal-only GN arguments")


def verify_sdk(sdk: Path) -> dict:
    manifest = read_json(sdk / SDK_MANIFEST)
    if manifest.get("schema_version") != 1:
        raise RuntimeError("unsupported ANGLE SDK manifest schema")
    if manifest.get("platform") not in PLATFORMS:
        raise RuntimeError("unsupported SDK platform")
    verify_build_metadata(manifest)
    if (sdk / "include").exists():
        raise RuntimeError(
            f"platform SDK must not embed include/; use shared headers instead: {sdk / 'include'}"
        )
    declared = verify_manifest_files(sdk, manifest.get("files"))
    if manifest.get("platform") == "ios":
        toolchain = manifest["toolchain"]
        for name in ("libEGL", "libGLESv2"):
            verify_ios_framework(sdk / "lib" / f"{name}.framework",
                                 toolchain["ios_deployment_target"],
                                 toolchain["iphoneos_sdk"]["version"])
        if any(not path.startswith(("lib/libEGL.framework/", "lib/libGLESv2.framework/"))
               for path in declared):
            raise RuntimeError("iOS SDK must contain only the two frameworks and its manifest")
    if manifest.get("platform") == "android":
        if manifest.get("target_cpu") != "arm64":
            raise RuntimeError("Android SDK currently supports only arm64")
        if 'target_os="android"' not in manifest.get("gn_args", []):
            raise RuntimeError("Android SDK must be built with target_os=android")
        for library in ("libEGL_angle.so", "libGLESv2_angle.so"):
            relative = f"lib/{library}"
            if relative not in declared:
                raise RuntimeError(f"Android SDK is missing {relative}")
            with (sdk / relative).open("rb") as stream:
                header = stream.read(20)
            # ELF64, little endian, ET_DYN, EM_AARCH64.
            if (header[:6] != b"\x7fELF\x02\x01"
                    or header[16:20] != b"\x03\x00\xb7\x00"):
                raise RuntimeError(f"Android library must be an arm64 ELF shared object: {relative}")
            verify_android_exports(sdk / relative)
    if "shared_licenses" in manifest:
        if manifest["shared_licenses"] != "licenses" or (sdk / "licenses").exists():
            raise RuntimeError("platform SDK must use the shared licenses directory")
        licenses = verify_licenses(sdk.parent.parent / "licenses")
        if licenses["angle_commit"] != manifest.get("angle_commit"):
            raise RuntimeError("shared licenses and platform SDK use different ANGLE commits")
    return manifest


def self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="ogplay-angle-sdk-") as temporary:
        root = Path(temporary)
        source = root / "angle"
        build = root / "build"
        for directory in HEADER_DIRECTORIES:
            header = source / "include" / directory / f"{directory.lower()}.h"
            header.parent.mkdir(parents=True, exist_ok=True)
            header.write_text("/* header */\n", encoding="utf-8")
        (source / "LICENSE").write_text("license\n", encoding="utf-8")
        build.mkdir()
        artifacts = ["libEGL.dll.lib", "libEGL.dll", "libGLESv2.dll.lib", "libGLESv2.dll"]
        for name in (*artifacts, *WINDOWS_RUNTIME_FILES):
            (build / name).write_bytes(name.encode("ascii"))
        commit = "a" * 40
        (build / BUILD_MANIFEST).write_text(
            json.dumps({
                "schema_version": 1,
                "angle_commit": commit,
                "platform": "windows",
                "target_cpu": "x64",
                "configuration": "release",
                "gn_args": ["is_debug=false"],
                "artifacts": artifacts,
            }),
            encoding="utf-8",
        )
        headers = package_headers(source, root / "include", angle_commit=commit)
        headers_manifest = verify_headers(headers)
        assert headers_manifest["kind"] == "headers"
        assert headers_manifest["angle_commit"] == commit
        assert (headers / "EGL" / "egl.h").is_file()
        package_licenses(source, root / "sdk" / "licenses", None, angle_commit=commit)
        sdk = package_sdk(build, root / "sdk", False)
        manifest = verify_sdk(sdk)
        assert manifest["platform"] == "windows"
        assert manifest.get("shared_headers") == "include"
        assert not (sdk / "include").exists()
        assert all(not str(entry["path"]).startswith("include/") for entry in manifest["files"])
        windows_toolchain = {
            name: {"path": f"C:/{name}", "version": "1.2.3.4"}
            for name in ("visual_studio", "msvc", "cl", "windows_sdk", "d3dcompiler_47")
        }
        windows_build = read_json(build / BUILD_MANIFEST)
        windows_build["toolchain"] = windows_toolchain
        (build / BUILD_MANIFEST).write_text(json.dumps(windows_build), encoding="utf-8")
        shutil.rmtree(sdk)
        sdk = package_sdk(build, root / "sdk", False)
        assert verify_sdk(sdk)["toolchain"] == windows_toolchain
        # Verification must accept old schema-1 packages and reject partial new metadata.
        verify_build_metadata({**manifest, "toolchain": windows_toolchain})
        for name in windows_toolchain:
            invalid = {**windows_toolchain, name: {"path": "C:/missing-version"}}
            try:
                verify_build_metadata({**manifest, "toolchain": invalid})
            except RuntimeError as error:
                assert name in str(error)
            else:
                raise AssertionError(f"incomplete Windows {name} metadata unexpectedly verified")
        (sdk / "bin" / "libEGL.dll").write_bytes(b"corrupt")
        try:
            verify_sdk(sdk)
        except RuntimeError as error:
            assert "integrity check" in str(error)
        else:
            raise AssertionError("corrupt SDK unexpectedly verified")
        macos_build = root / "macos-build"
        macos_build.mkdir()
        macos_artifacts = ["libEGL.dylib", "libGLESv2.dylib"]
        for name in macos_artifacts:
            (macos_build / name).write_bytes(name.encode("ascii"))
        patches = [{"path": "tools/patches/uniform-precision-relaxed.patch", "sha256": "b" * 64}]
        toolchain = {
            "clang": {"path": "/angle/third_party/llvm-build/Release+Asserts/bin/clang++", "version": "clang test"},
            "xcode": {"version": "26.3", "build": "17C529"},
            "macos_sdk": {"path": "/test/MacOSX.sdk", "version": "26.2"},
            "macos_deployment_target": "11.0",
        }
        (macos_build / BUILD_MANIFEST).write_text(json.dumps({
            "schema_version": 1, "angle_commit": commit, "platform": "macos",
            "target_cpu": "arm64", "configuration": "release",
            "gn_args": ["is_debug=false"], "artifacts": macos_artifacts,
            "source_patches": patches, "toolchain": toolchain,
        }), encoding="utf-8")
        macos_sdk = package_sdk(macos_build, root / "sdk", False)
        macos_manifest = verify_sdk(macos_sdk)
        assert macos_manifest["source_patches"] == patches
        assert macos_manifest["toolchain"] == toolchain
        for invalid, expected in (
            ({**macos_manifest, "source_patches": [{**patches[0], "sha256": "invalid"}]}, "source patch"),
            ({**macos_manifest, "toolchain": {**toolchain, "xcode": {"version": "26.3"}}}, "xcode"),
        ):
            try:
                verify_build_metadata(invalid)
            except RuntimeError as error:
                assert expected in str(error)
            else:
                raise AssertionError("invalid build metadata unexpectedly verified")
        android_build = root / "android-build"
        android_build.mkdir()
        from test_android_exports import make_android_elf
        for name, exports in (
            ("libEGL_angle.so", ["eglGetProcAddress", "eglInitialize", "eglCreateContext"]),
            ("libGLESv2_angle.so", ["glGetString", "glDrawArrays", "EGL_GetProcAddress",
                                    "ANGLEGetDisplayPlatform", "ANGLEResetDisplayPlatform"]),
        ):
            (android_build / name).write_bytes(make_android_elf(exports))
        (android_build / BUILD_MANIFEST).write_text(json.dumps({
            "angle_commit": commit,
            "platform": "android", "target_cpu": "arm64",
            "configuration": "release",
            "gn_args": ['target_os="android"', "angle_enable_vulkan=true",
                        "angle_enable_swiftshader=false"],
            "artifacts": ["libEGL_angle.so", "libGLESv2_angle.so"],
        }), encoding="utf-8")
        android_sdk = package_sdk(android_build, root / "sdk", False)
        android_manifest = verify_sdk(android_sdk)
        assert android_manifest["runtime_artifacts"] == []
        assert {entry["path"] for entry in android_manifest["files"]} == {
            "lib/libEGL_angle.so", "lib/libGLESv2_angle.so"
        }
        (android_build / "libEGL_angle.so").write_bytes(make_android_elf([
            "eglGetProcAddress", "eglInitialize", "eglCreateContext", "unw_get_proc_info",
        ]))
        try:
            package_sdk(android_build, root / "leaking-sdk", False)
        except RuntimeError as error:
            assert "exports private symbols" in str(error)
        else:
            raise AssertionError("Android library exporting unwinder unexpectedly packaged")
        (android_build / "libEGL_angle.so").write_bytes(b"wrong architecture")
        try:
            package_sdk(android_build, root / "invalid-sdk", False)
        except RuntimeError as error:
            assert "arm64 ELF" in str(error)
        else:
            raise AssertionError("non-arm64 Android library unexpectedly packaged")
        from build_angle import gn_args_for
        from test_ios_frameworks import make_framework, run_self_tests

        run_self_tests()
        ios_build = root / "ios-build"
        ios_build.mkdir()
        for name in ("libEGL", "libGLESv2"):
            make_framework(ios_build, name)
        ios_toolchain = {
            "clang": toolchain["clang"], "xcode": toolchain["xcode"],
            "iphoneos_sdk": {"path": "/test/iPhoneOS.sdk", "version": "26.2"},
            "ios_deployment_target": "14.0",
        }
        ios_manifest = {
            "schema_version": 1, "angle_commit": commit, "platform": "ios",
            "target_cpu": "arm64", "configuration": "release",
            "gn_args": list(gn_args_for("ios", "arm64", False)),
            "artifacts": ["libEGL.framework", "libGLESv2.framework"],
            "toolchain": ios_toolchain, "source_patches": patches,
        }
        (ios_build / BUILD_MANIFEST).write_text(json.dumps(ios_manifest), encoding="utf-8")
        ios_sdk = package_sdk(ios_build, root / "sdk", False)
        packaged = verify_sdk(ios_sdk)
        assert packaged["toolchain"] == ios_toolchain and packaged["source_patches"] == patches
        assert packaged["runtime_artifacts"] == []
        assert len(packaged["files"]) == 4
        for bad in ({**ios_manifest, "target_cpu": "x64"},
                    {**ios_manifest, "toolchain": {**ios_toolchain, "ios_deployment_target": "18.0"}}):
            try:
                verify_build_metadata(bad)
            except RuntimeError:
                pass
            else:
                raise AssertionError("unsupported iOS metadata unexpectedly verified")
    print("ANGLE SDK packager self-test passed")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        nargs="?",
        choices=("package", "package-headers", "package-licenses", "verify", "verify-headers", "verify-licenses"),
        default="package",
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--build", type=Path, default=DEFAULT_BUILD)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--sdk", type=Path)
    parser.add_argument("--headers", type=Path, default=DEFAULT_HEADERS)
    parser.add_argument("--licenses", type=Path, default=DEFAULT_LICENSES)
    parser.add_argument("--include-symbols", action="store_true")
    parser.add_argument("--windows-sdk-license", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.windows_sdk_license and args.action != "package-licenses":
        parser.error("--windows-sdk-license requires package-licenses")
    return args


def main() -> int:
    args = parse_args()
    if args.self_test:
        return self_test()
    if args.action == "verify":
        if args.sdk is None:
            raise RuntimeError("verify requires --sdk")
        verify_sdk(args.sdk.resolve())
        print(f"verified ANGLE SDK: {args.sdk.resolve()}")
        return 0
    if args.action == "verify-headers":
        headers = args.headers.resolve()
        verify_headers(headers)
        print(f"verified ANGLE headers: {headers}")
        return 0
    if args.action == "package-headers":
        destination = package_headers(args.source.resolve(), args.headers.resolve())
        print(f"packaged ANGLE headers: {destination}")
        return 0
    if args.action == "verify-licenses":
        licenses = args.licenses.resolve()
        verify_licenses(licenses)
        print(f"verified ANGLE licenses: {licenses}")
        return 0
    if args.action == "package-licenses":
        destination = package_licenses(
            args.source.resolve(), args.licenses.resolve(), args.windows_sdk_license
        )
        print(f"packaged ANGLE licenses: {destination}")
        return 0
    destination = package_sdk(args.build.resolve(), args.destination.resolve(), args.include_symbols)
    print(f"packaged ANGLE SDK: {destination}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as error:
        print(f"ANGLE SDK packaging failed: {error}")
        raise SystemExit(1)
