#!/usr/bin/env python3
"""Prepare and build the pinned ANGLE checkout used by OGPlay."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform as host_platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Iterable, Sequence

from android_exports import verify_android_exports


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPOSITORY_ROOT / "angle"
DEFAULT_OUTPUT = DEFAULT_SOURCE / "out" / "ogplay"
TARGETS = ("libEGL", "libGLESv2")
PINNED_ANGLE_COMMIT = "c24d9971269a878a221238a5923abdcc933fa2e9"
ANDROID_PATCH = REPOSITORY_ROOT / "tools/patches/android-private-runtime.patch"
UNIFORM_PRECISION_PATCH = REPOSITORY_ROOT / "tools/patches/uniform-precision-relaxed.patch"


def detect_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    raise RuntimeError(f"unsupported host platform: {sys.platform}")


def detect_target_cpu() -> str:
    machine = host_platform.machine().lower()
    if machine in {"amd64", "x86_64"}:
        return "x64"
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    raise RuntimeError(f"unsupported host CPU: {machine}")


def gn_args_for(
    platform_name: str, target_cpu: str, debug: bool, ios_deployment_target: str = "14.0"
) -> tuple[str, ...]:
    args = {
        "angle_build_tests": "false",
        "angle_enable_cl": "false",
        "angle_enable_gl": "false",
        "angle_enable_null": "false",
        "angle_enable_vulkan": "true",
        "angle_enable_wgpu": "false",
        "is_component_build": "false",
        "is_debug": "true" if debug else "false",
        "symbol_level": "1" if debug else "0",
        "target_cpu": json.dumps(target_cpu),
    }
    if platform_name == "windows":
        args.update({
            "angle_enable_d3d11": "true",
            "angle_enable_swiftshader": "false",
            "is_clang": "false",
            "use_custom_libcxx": "false",
            # Siso's /showIncludes scanner fails on absolute Windows Kits paths
            # outside the workspace when building with system MSVC.
            "use_siso": "false",
        })
    elif platform_name == "android":
        if target_cpu != "arm64":
            raise ValueError("Android SDK currently supports only arm64")
        args.update({
            "target_os": json.dumps("android"),
            "android_ndk_api_level": "23",
            "default_min_sdk_version": "23",
            "arm_control_flow_integrity": json.dumps("none"),
            "ogplay_android_hide_runtime_exports": "true",
            "angle_enable_swiftshader": "false",
            "is_clang": "true",
            "use_siso": "false",
        })
    elif platform_name == "ios":
        if target_cpu != "arm64":
            raise ValueError("iOS SDK currently supports only arm64 devices")
        if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", ios_deployment_target) or not (
            (14, 0, 0) <= tuple(map(int, (ios_deployment_target + ".0").split(".")[:3])) <= (16, 0, 0)
        ):
            raise ValueError("iOS deployment target must be between 14.0 and 16.0")
        args.update({
            "target_os": json.dumps("ios"),
            "target_environment": json.dumps("device"),
            "ios_deployment_target": json.dumps(ios_deployment_target),
            "ios_enable_code_signing": "false",
            "angle_enable_metal": "true",
            "angle_enable_vulkan": "false",
            "angle_enable_swiftshader": "false",
            "angle_enable_cgl": "false",
            "angle_enable_gl_desktop_backend": "false",
            "is_clang": "true",
            "use_system_xcode": "true",
        })
    elif platform_name == "linux":
        args.update({
            "angle_enable_swiftshader": "true",
            "is_clang": "true",
        })
    elif platform_name == "macos":
        args.update({
            "angle_enable_metal": "true",
            "angle_enable_swiftshader": "true",
            "is_clang": "true",
            # Local maintainers use the installed Xcode; hermetic Xcode needs
            # Google CIPD auth and is not available outside corp machines.
            "use_system_xcode": "true",
        })
    else:
        raise ValueError(f"unsupported platform: {platform_name}")
    return tuple(f"{name}={args[name]}" for name in sorted(args))


def command_text(command: Sequence[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(command)
    return shlex.join(command)


def gclient_sync_command(
    gclient: str, jobs: int | None, platform_name: str | None = None
) -> list[str]:
    command = [gclient, "sync", "--no-history"]
    if platform_name == "android":
        command.append("--deps=android")
    elif platform_name == "ios":
        # --deps replaces the host list; mac supplies the host GN binary.
        command.append("--deps=mac,ios")
    if jobs:
        command.append(f"--jobs={jobs}")
    return command


def resolve_tool(name: str, depot_tools: Path | None) -> str:
    candidates = [name]
    if os.name == "nt":
        candidates = [f"{name}.bat", f"{name}.exe", name]
    if depot_tools is not None:
        for candidate in candidates:
            path = depot_tools / candidate
            if path.is_file():
                return str(path)
    for candidate in candidates:
        path = shutil.which(candidate)
        if path:
            return path
    location = f" under {depot_tools}" if depot_tools else " on PATH"
    raise RuntimeError(f"required depot_tools command '{name}' was not found{location}")


def run(command: Sequence[str], cwd: Path, env: dict[str, str], dry_run: bool) -> None:
    print(f"[{cwd}] {command_text(command)}")
    if dry_run:
        return
    subprocess.run(command, cwd=cwd, env=env, check=True)


def git_output(arguments: Sequence[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
    )
    return result.stdout.strip()


def verify_checkout(source: Path) -> str:
    expected = PINNED_ANGLE_COMMIT
    actual = git_output(["rev-parse", "HEAD"], source)
    if actual != expected:
        raise RuntimeError(
            f"ANGLE checkout is {actual}, but the superproject pins {expected}"
        )
    return actual


def patches_for(platform_name: str) -> tuple[Path, ...]:
    return (UNIFORM_PRECISION_PATCH, ANDROID_PATCH) if platform_name == "android" else (
        UNIFORM_PRECISION_PATCH,
    )


def source_patch_manifest(platform_name: str) -> list[dict[str, str]]:
    return [{
        "path": patch.relative_to(REPOSITORY_ROOT).as_posix(),
        "sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
    } for patch in patches_for(platform_name)]


def prepare_patch(source: Path, patch: Path, env: dict[str, str], dry_run: bool) -> None:
    # Reverse-check makes repeated configure/build/verify invocations idempotent.
    reverse = subprocess.run(
        ["git", "apply", "--reverse", "--check", str(patch)],
        cwd=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if reverse.returncode == 0:
        print(f"patch already applied: {patch.name}")
        return
    run(["git", "apply", "--check", str(patch)], source, env, dry_run)
    run(["git", "apply", str(patch)], source, env, dry_run)


def apple_toolchain(
    output: Path, env: dict[str, str], depot_tools: Path | None, platform_name: str
) -> dict:
    def capture(command: Sequence[str], cwd: Path = output) -> str:
        return subprocess.check_output(
            command, cwd=cwd, env=env, text=True, encoding="utf-8"
        ).strip()

    commands = capture([resolve_tool("ninja", depot_tools), "-t", "commands", "libGLESv2"])
    command = next(line for line in commands.splitlines() if "ProgramLinkedResources.cpp" in line)
    arguments = shlex.split(command)
    compiler = next(arg for arg in arguments
                    if arg.endswith("third_party/llvm-build/Release+Asserts/bin/clang++"))
    compiler_path = (output / compiler).resolve()
    sdk_name = "iphoneos" if platform_name == "ios" else "macosx"
    minimum = re.search(r"-m(?:macosx?|iphoneos)-version-min=([\d.]+)", command)
    if minimum is None:
        minimum = re.search(r"-target\s+\S+-apple-(?:macos(?:x)?|ios)([\d.]+)", command)
    if minimum is None:
        raise RuntimeError("cannot determine deployment target from compile command")
    sdk_path = (output / arguments[arguments.index("-isysroot") + 1]).resolve()
    if sdk_path != Path(capture(["xcrun", "--sdk", sdk_name, "--show-sdk-path"])).resolve():
        raise RuntimeError("compile command uses a different Apple SDK than xcrun")
    xcode = capture(["xcodebuild", "-version"]).splitlines()
    return {
        "clang": {"path": str(compiler_path), "version": capture([str(compiler_path), "--version"])},
        "xcode": {"version": xcode[0].removeprefix("Xcode "),
                  "build": xcode[1].removeprefix("Build version ")},
        ("iphoneos_sdk" if platform_name == "ios" else "macos_sdk"): {
            "path": str(sdk_path),
            "version": capture(["xcrun", "--sdk", sdk_name, "--show-sdk-version"]),
        },
        f"{platform_name}_deployment_target": minimum.group(1),
    }


def windows_toolchain(output: Path) -> dict:
    # Read the generated build, rather than guessing which installed VS/SDK won.
    ninja = (output / "toolchain.ninja").read_text(encoding="utf-8")
    match = re.search(r'-- "([^"\n]+[\\/]cl\.exe)" /c', ninja)
    if match is None:
        raise RuntimeError("cannot determine MSVC compiler from toolchain.ninja")
    compiler = Path(match.group(1))
    msvc = compiler.parents[3]
    vs = msvc.parents[3]
    environment = dict(item.split("=", 1) for item in
                       (output / "environment.x64").read_text(encoding="utf-8").split("\0")
                       if "=" in item)
    sdk_include = next((Path(item) for item in environment["INCLUDE"].split(";")
                        if re.search(r'[\\/]include[\\/]\d+\.\d+\.\d+\.\d+[\\/]ucrt$',
                                     item, re.IGNORECASE)), None)
    if sdk_include is None:
        raise RuntimeError("cannot determine Windows SDK from build environment")
    sdk_version = sdk_include.parent.name
    sdk = sdk_include.parents[2]
    d3d = sdk / "Redist/D3D/x64/d3dcompiler_47.dll"
    license_path = sdk / "Licenses" / sdk_version / "sdk_license.rtf"
    if license_path.read_bytes() != (REPOSITORY_ROOT / "licenses/Microsoft-Windows-SDK.rtf").read_bytes():
        raise RuntimeError("Windows SDK license differs from the shared license; stop before packaging")
    if d3d.read_bytes() != (output / "d3dcompiler_47.dll").read_bytes():
        raise RuntimeError("built d3dcompiler_47.dll differs from the selected Windows SDK")

    def capture(command: Sequence[str]) -> str:
        return subprocess.check_output(command, text=True, encoding="utf-8").strip()

    def file_version(path: Path) -> str:
        literal = str(path).replace("'", "''")
        return capture(["powershell.exe", "-NoProfile", "-Command",
                        f"(Get-Item -LiteralPath '{literal}').VersionInfo.FileVersion"])

    vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    installations = json.loads(capture([str(vswhere), "-all", "-format", "json", "-utf8"]))
    installation = next(item for item in installations
                        if Path(item["installationPath"]).resolve() == vs.resolve())
    return {
        "visual_studio": {"path": str(vs), "version": installation["installationVersion"]},
        "msvc": {"path": str(msvc), "version": msvc.name},
        "cl": {"path": str(compiler), "version": file_version(compiler)},
        "windows_sdk": {"path": str(sdk), "version": sdk_version},
        "d3dcompiler_47": {"path": str(d3d), "version": file_version(d3d)},
    }


def expected_artifact_groups(platform_name: str) -> tuple[tuple[str, ...], ...]:
    if platform_name == "windows":
        return (
            ("libEGL.dll.lib", "libEGL.lib"), ("libEGL.dll",),
            ("libGLESv2.dll.lib", "libGLESv2.lib"), ("libGLESv2.dll",),
        )
    if platform_name == "macos":
        return (("libEGL.dylib",), ("libGLESv2.dylib",))
    if platform_name == "android":
        return (("libEGL_angle.so",), ("libGLESv2_angle.so",))
    if platform_name == "linux":
        return (
            ("libEGL.so", "libEGL.so.1"),
            ("libGLESv2.so", "libGLESv2.so.2"),
        )
    raise ValueError(f"unsupported platform: {platform_name}")


def verify_artifacts(output: Path, platform_name: str) -> tuple[str, ...]:
    if platform_name == "ios":
        frameworks = tuple(f"{name}.framework" for name in TARGETS)
        for name, framework in zip(TARGETS, frameworks):
            if not all((output / framework / file).is_file() for file in (name, "Info.plist")):
                raise RuntimeError(f"ANGLE framework is incomplete: {output / framework}")
        return frameworks
    artifacts: list[str] = []
    missing: list[str] = []
    for alternatives in expected_artifact_groups(platform_name):
        found = next((output / name for name in alternatives if (output / name).is_file()), None)
        if found is None:
            missing.append(" or ".join(alternatives))
        else:
            artifacts.append(found.name)
    if missing:
        raise RuntimeError(
            f"ANGLE output is incomplete at {output}; missing: {', '.join(missing)}"
        )
    if platform_name == "android":
        for name in artifacts:
            verify_android_exports(output / name)
    return tuple(artifacts)


def write_manifest(
    output: Path,
    platform_name: str,
    target_cpu: str,
    configuration: str,
    commit: str,
    gn_args: Iterable[str],
    artifacts: Iterable[str],
    toolchain: dict | None = None,
) -> None:
    manifest = {
        "schema_version": 1,
        "angle_commit": commit,
        "platform": platform_name,
        "target_cpu": target_cpu,
        "configuration": configuration,
        "gn_args": list(gn_args),
        "targets": list(TARGETS),
        "artifacts": list(artifacts),
    }
    manifest["source_patches"] = source_patch_manifest(platform_name)
    if toolchain is not None:
        manifest["toolchain"] = toolchain
    path = output / "ogplay-angle-manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"verified ANGLE output; manifest: {path}")


def self_test() -> int:
    windows = gn_args_for("windows", "x64", False)
    assert windows == tuple(sorted(windows))
    assert "is_clang=false" in windows
    assert "angle_enable_d3d11=true" in windows
    assert "angle_enable_vulkan=true" in windows
    assert "angle_enable_swiftshader=false" in windows
    assert "angle_build_tests=false" in windows
    assert "use_custom_libcxx=false" in windows
    macos = gn_args_for("macos", "arm64", False)
    assert "target_cpu=\"arm64\"" in macos
    assert "angle_enable_metal=true" in macos
    assert "angle_enable_swiftshader=true" in macos
    assert "use_system_xcode=true" in macos
    linux = gn_args_for("linux", "x64", True)
    assert "is_debug=true" in linux
    assert "symbol_level=1" in linux
    assert expected_artifact_groups("windows")[0] == (
        "libEGL.dll.lib", "libEGL.lib"
    )
    assert expected_artifact_groups("linux")[0] == ("libEGL.so", "libEGL.so.1")
    assert gclient_sync_command("gclient", 4) == [
        "gclient", "sync", "--no-history", "--jobs=4"
    ]
    android = gn_args_for("android", "arm64", False)
    assert 'target_os="android"' in android
    assert "android_ndk_api_level=23" in android
    assert "default_min_sdk_version=23" in android
    assert "ogplay_android_hide_runtime_exports=true" in android
    assert not any(arg.startswith("ogplay_android_") for arg in windows)
    assert "angle_enable_swiftshader=false" in android
    assert expected_artifact_groups("android") == (("libEGL_angle.so",), ("libGLESv2_angle.so",))
    assert "--deps=android" in gclient_sync_command("gclient", 2, "android")
    assert len(PINNED_ANGLE_COMMIT) == 40
    ios = gn_args_for("ios", "arm64", False)
    for argument in ('target_os="ios"', 'target_environment="device"',
                     'ios_deployment_target="14.0"', "ios_enable_code_signing=false",
                     "angle_enable_metal=true", "angle_enable_vulkan=false",
                     "angle_enable_swiftshader=false", "angle_enable_gl=false",
                     "angle_enable_cgl=false"):
        assert argument in ios
    assert "--deps=mac,ios" in gclient_sync_command("gclient", None, "ios")
    assert 'ios_deployment_target="15.0"' in gn_args_for("ios", "arm64", False, "15.0")
    for cpu, minimum in (("x64", "14.0"), ("arm64", "16.1"), ("arm64", "13.0")):
        try:
            gn_args_for("ios", cpu, False, minimum)
        except ValueError:
            pass
        else:
            raise AssertionError("unsupported iOS target unexpectedly accepted")
    for platform_name in ("windows", "linux", "macos", "android", "ios"):
        patches = patches_for(platform_name)
        assert patches[0] == UNIFORM_PRECISION_PATCH
        assert (ANDROID_PATCH in patches) == (platform_name == "android")
        assert len(source_patch_manifest(platform_name)) == len(patches)
    assert 'target_cpu="x64"' in gn_args_for("macos", "x64", False)
    with tempfile.TemporaryDirectory(prefix="ogplay-angle-patch-") as temporary:
        source = Path(temporary)
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        feature = source / "src/libANGLE/features.h"
        feature.parent.mkdir(parents=True)
        upstream = (
            "// ENABLED validate that precision for uniforms match between vertex and fragment shaders\n"
            "// DISABLED allow precision for uniforms to differ between vertex and fragment shaders\n"
            "#if !defined(ANGLE_PROGRAM_LINK_VALIDATE_UNIFORM_PRECISION)\n"
            "#    define ANGLE_PROGRAM_LINK_VALIDATE_UNIFORM_PRECISION 1\n"
            "#endif\n\n#endif  // LIBANGLE_FEATURES_H_\n"
        )
        feature.write_text(upstream, encoding="utf-8")
        env = os.environ.copy()
        prepare_patch(source, UNIFORM_PRECISION_PATCH, env, True)
        assert feature.read_text(encoding="utf-8") == upstream
        prepare_patch(source, UNIFORM_PRECISION_PATCH, env, False)
        changed = feature.read_bytes()
        prepare_patch(source, UNIFORM_PRECISION_PATCH, env, False)
        assert feature.read_bytes() == changed
        feature.write_text(upstream.replace("VALIDATE_UNIFORM_PRECISION 1", "VALIDATE_UNIFORM_PRECISION 2"), encoding="utf-8")
        try:
            prepare_patch(source, UNIFORM_PRECISION_PATCH, env, False)
        except subprocess.CalledProcessError:
            pass
        else:
            raise AssertionError("conflicting precision patch unexpectedly applied")
    print("ANGLE build driver self-test passed")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", nargs="?", default="all",
        choices=("all", "sync", "configure", "build", "verify", "print-config"),
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, help="default: angle/out/ogplay (mobile: ogplay-<platform>-arm64)")
    parser.add_argument("--depot-tools", type=Path)
    parser.add_argument(
        "--platform", choices=("auto", "windows", "linux", "macos", "android", "ios"), default="auto"
    )
    parser.add_argument("--target-cpu", choices=("auto", "x64", "arm64"), default="auto")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--ios-deployment-target", default="14.0")
    parser.add_argument("--jobs", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.self_test:
        return self_test()
    if args.jobs is not None and args.jobs < 1:
        raise ValueError("--jobs must be positive")

    source = args.source.resolve()
    depot_tools = args.depot_tools.resolve() if args.depot_tools else None
    platform_name = detect_platform() if args.platform == "auto" else args.platform
    target_cpu = args.target_cpu
    if target_cpu == "auto":
        target_cpu = "arm64" if platform_name in {"android", "ios"} else detect_target_cpu()
    output_name = f"ogplay-{platform_name}-arm64" if platform_name in {"android", "ios"} else "ogplay"
    output = (args.output or source / "out" / output_name).resolve()
    if platform_name == "android" and detect_platform() != "linux":
        raise RuntimeError("Android builds require a Linux host")
    if platform_name == "ios" and detect_platform() != "macos":
        raise RuntimeError("iOS builds require a macOS host with Xcode")
    gn_args = gn_args_for(platform_name, target_cpu, args.debug, args.ios_deployment_target)

    if not (source / "scripts" / "bootstrap.py").is_file():
        raise RuntimeError(f"ANGLE source is missing or incomplete: {source}")
    commit = verify_checkout(source)

    if args.action == "print-config":
        print("\n".join(gn_args))
        return 0

    env = os.environ.copy()
    if depot_tools:
        env["PATH"] = str(depot_tools) + os.pathsep + env.get("PATH", "")
    if platform_name == "windows":
        env["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"

    if args.action in {"all", "sync"}:
        gclient = resolve_tool("gclient", depot_tools)
        if not (source / ".gclient").is_file():
            run([sys.executable, str(source / "scripts" / "bootstrap.py")], source, env,
                args.dry_run)
        run(gclient_sync_command(gclient, args.jobs, platform_name), source, env, args.dry_run)
        if not args.dry_run:
            commit = verify_checkout(source)

    if args.action in {"all", "configure", "build", "verify"}:
        for patch in patches_for(platform_name):
            prepare_patch(source, patch, env, args.dry_run)

    if args.action in {"all", "configure"}:
        gn = resolve_tool("gn", depot_tools)
        output.mkdir(parents=True, exist_ok=True)
        run([gn, "gen", str(output), f"--args={' '.join(gn_args)}"], source, env,
            args.dry_run)

    if platform_name in {"android", "ios"} and args.action in {"all", "build", "verify"} and not args.dry_run:
        configured = {}
        for line in (output / "args.gn").read_text(encoding="utf-8").splitlines():
            name, separator, value = line.partition("=")
            if separator:
                configured[name.strip()] = value.strip()
        if any(configured.get(name) != value
               for argument in gn_args
               for name, value in [argument.split("=", 1)]):
            raise RuntimeError("mobile output GN args differ; run configure with the same options first")

    if args.action in {"all", "build"}:
        autoninja = resolve_tool("autoninja", depot_tools)
        command = [autoninja, "-C", str(output), *TARGETS]
        if args.jobs:
            command.append(f"-j{args.jobs}")
        run(command, source, env, args.dry_run)

    if args.action in {"all", "verify"} and not args.dry_run:
        artifacts = verify_artifacts(output, platform_name)
        configuration = "debug" if args.debug else "release"
        write_manifest(
            output, platform_name, target_cpu, configuration, commit, gn_args, artifacts,
            apple_toolchain(output, env, depot_tools, platform_name)
            if platform_name in {"macos", "ios"} else
            windows_toolchain(output) if platform_name == "windows" else None,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
        print(f"ANGLE build failed: {error}", file=sys.stderr)
        raise SystemExit(1)
