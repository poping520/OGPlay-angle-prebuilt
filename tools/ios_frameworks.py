"""Inspect iOS framework Mach-O files without requiring host Apple utilities."""

from pathlib import Path
import plistlib
import re
import struct


def version_tuple(value: str) -> tuple[int, ...]:
    parts = tuple(map(int, value.split(".")))
    return parts + (0,) * (3 - len(parts))


def packed_version(value: int) -> str:
    return f"{value >> 16}.{value >> 8 & 255}.{value & 255}"


def export_names(trie: bytes) -> set[str]:
    names: set[str] = set()

    def uleb(offset: int) -> tuple[int, int]:
        value = 0
        for shift in range(0, 64, 7):
            byte = trie[offset]
            offset += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value, offset
        raise ValueError("invalid export trie integer")

    def visit(offset: int, prefix: str, ancestors: frozenset[int]) -> None:
        if offset in ancestors or len(ancestors) > 256:
            raise ValueError("cyclic or excessively deep export trie")
        terminal_size, pos = uleb(offset)
        if terminal_size:
            names.add(prefix.removeprefix("_"))
        pos += terminal_size
        children = trie[pos]
        pos += 1
        for _ in range(children):
            end = trie.index(0, pos)
            edge = trie[pos:end].decode("ascii")
            child, pos = uleb(end + 1)
            visit(child, prefix + edge, ancestors | {offset})

    visit(0, "", frozenset())
    return names


def inspect_macho(path: Path) -> dict:
    data = path.read_bytes()
    try:
        magic, cpu, subtype, kind, count, command_bytes, _, _ = struct.unpack_from("<8I", data)
        if (magic, cpu, subtype & 0xFFFFFF, kind) != (0xFEEDFACF, 0x100000C, 0, 6):
            raise ValueError("expected a thin arm64 Mach-O dynamic library")
        limit = 32 + command_bytes
        if limit > len(data):
            raise ValueError("truncated load commands")
        result: dict = {"dependencies": [], "rpaths": [], "sections": []}
        export_range = None
        pos = 32
        for _ in range(count):
            command, size = struct.unpack_from("<II", data, pos)
            if size < 8 or pos + size > limit:
                raise ValueError("invalid load command size")

            def string_at(offset: int) -> str:
                if offset < 8 or offset >= size:
                    raise ValueError("invalid load command string offset")
                return data[pos + offset:data.index(0, pos + offset, pos + size)].decode("utf-8")

            if command == 0x32:  # LC_BUILD_VERSION
                platform, minimum, sdk = struct.unpack_from("<III", data, pos + 8)
                if "platform" in result:
                    raise ValueError("duplicate build version")
                result.update(platform=platform, minimum=packed_version(minimum), sdk=packed_version(sdk))
            elif command in (0xD, 0xC, 0x80000018, 0x8000001F, 0x20, 0x80000023):
                name = string_at(struct.unpack_from("<I", data, pos + 8)[0])
                if command == 0xD:
                    result["install_name"] = name
                else:
                    result["dependencies"].append(name)
            elif command == 0x8000001C:  # LC_RPATH
                result["rpaths"].append(string_at(struct.unpack_from("<I", data, pos + 8)[0]))
            elif command == 0x19:  # LC_SEGMENT_64
                section_count = struct.unpack_from("<I", data, pos + 64)[0]
                if 72 + section_count * 80 > size:
                    raise ValueError("truncated section table")
                for index in range(section_count):
                    offset = pos + 72 + index * 80
                    section, segment = struct.unpack_from("<16s16s", data, offset)
                    result["sections"].append([segment.rstrip(b"\0").decode(), section.rstrip(b"\0").decode()])
            elif command == 0x80000033:  # LC_DYLD_EXPORTS_TRIE
                export_range = struct.unpack_from("<II", data, pos + 8)
            elif command in (0x22, 0x80000022):  # LC_DYLD_INFO[_ONLY]
                export_range = struct.unpack_from("<II", data, pos + 40)
            pos += size
        if pos != limit or export_range is None:
            raise ValueError("missing export trie or invalid load command table")
        offset, size = export_range
        if not size or offset < limit or offset + size > len(data):
            raise ValueError("invalid export trie range")
        result["exports"] = sorted(export_names(data[offset:offset + size]))
        # Covers host paths in load commands, symbol strings and compiled __FILE__ data.
        if any(prefix in data for prefix in (b"/Users/", b"/Applications/", b"/Volumes/",
                                              b"/private/", b"/tmp/", b"/home/", b"/var/")):
            raise ValueError("library contains a local host path")
        return result
    except (ValueError, IndexError, struct.error, UnicodeError, RecursionError) as error:
        raise RuntimeError(f"cannot inspect iOS Mach-O {path}: {error}") from error


def verify_ios_framework(framework: Path, minimum: str, sdk_version: str) -> dict:
    name = framework.stem
    if name not in {"libEGL", "libGLESv2"}:
        raise RuntimeError(f"unexpected iOS framework: {framework}")
    try:
        with (framework / "Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
    except (OSError, ValueError, plistlib.InvalidFileException) as error:
        raise RuntimeError(f"invalid iOS framework plist: {framework}: {error}") from error
    expected = {"CFBundleExecutable": name, "CFBundlePackageType": "FMWK",
                "CFBundleSupportedPlatforms": ["iPhoneOS"]}
    if any(info.get(key) != value for key, value in expected.items()):
        raise RuntimeError(f"incorrect iOS framework plist fields: {framework}")
    if (not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", str(info.get("CFBundleIdentifier", "")))
            or not re.fullmatch(r"\d+(?:\.\d+){0,2}", str(info.get("CFBundleVersion", "")))
            or info.get("MinimumOSVersion") != minimum):
        raise RuntimeError(f"invalid framework identifier, version or MinimumOSVersion: {framework}")
    if (framework / "_CodeSignature").exists():
        raise RuntimeError(f"iOS SDK must not contain a signed bundle: {framework}")
    binary = inspect_macho(framework / name)
    if (binary.get("platform") != 2
            or version_tuple(binary.get("minimum", "0")) != version_tuple(minimum)
            or version_tuple(binary.get("sdk", "0")) != version_tuple(sdk_version)):
        raise RuntimeError(f"iOS platform/minimum/SDK mismatch: {framework}: {binary}")
    if binary.get("install_name") != f"@rpath/{name}.framework/{name}":
        raise RuntimeError(f"incorrect framework install name: {framework}")
    if any(segment == "__LLVM" or section in {"__bitcode", "__bundle"}
           for segment, section in binary["sections"]):
        raise RuntimeError(f"iOS SDK must not contain bitcode: {framework}")
    allowed_frameworks = (
        "Metal|MetalKit|Foundation|CoreFoundation|CoreGraphics|QuartzCore|UIKit|"
        "IOSurface|CoreVideo|CoreMedia|AVFoundation|Accelerate|Security"
    )
    for dependency in binary["dependencies"]:
        if not (re.fullmatch(r"/usr/lib/lib[A-Za-z0-9_.+\-]+\.dylib", dependency)
                or re.fullmatch(rf"/System/Library/Frameworks/({allowed_frameworks})\.framework/\1", dependency)
                or dependency in {f"@rpath/{lib}.framework/{lib}" for lib in ("libEGL", "libGLESv2")}):
            raise RuntimeError(f"unexpected iOS dependency: {framework}: {dependency}")
    if any(not path.startswith(("@loader_path", "@executable_path", "@rpath")) for path in binary["rpaths"]):
        raise RuntimeError(f"non-relocatable framework rpath: {framework}")
    if name == "libEGL":
        pattern = r"egl[A-Z].*"
        required = {"eglGetProcAddress", "eglGetPlatformDisplayEXT", "eglInitialize"}
    else:
        # Apple SDKs export the GL_* GLES entry points as well as gl* wrappers,
        # matching the macOS SDK. Platform interfaces are allowed when exported.
        pattern = r"gl[A-Z].*|GL_[A-Z].*|EGL_.*|ANGLEGetDisplayPlatform|ANGLEResetDisplayPlatform"
        required = {"glCreateProgram", "glGetString", "EGL_GetProcAddress"}
    exports = set(binary["exports"])
    unexpected = sorted(symbol for symbol in exports if not re.fullmatch(pattern, symbol))
    if unexpected or required - exports:
        raise RuntimeError(f"invalid iOS exports: {framework}: private={unexpected}, missing={sorted(required - exports)}")
    return binary
