"""Portable fixtures and regression checks for iOS framework inspection."""

from pathlib import Path
import plistlib
import struct
import tempfile
import unittest

from ios_frameworks import verify_ios_framework


EXPORTS = {
    "libEGL": ["eglGetProcAddress", "eglGetPlatformDisplayEXT", "eglInitialize"],
    "libGLESv2": ["glCreateProgram", "glGetString", "GL_CreateProgram", "EGL_GetProcAddress"],
}


def make_ios_macho(name: str, exports: list[str], *, cpu: int = 0x100000C,
                   platform: int = 2, minimum: int = 0xE0000, sdk: int = 0x1A0200,
                   dependency: str = "/usr/lib/libSystem.B.dylib", bitcode: bool = False) -> bytes:
    def uleb(value: int) -> bytes:
        result = bytearray()
        while value >= 128:
            result.append((value & 127) | 128)
            value >>= 7
        return bytes(result + bytes([value]))

    def dylib(command: int, value: str) -> bytes:
        string = value.encode() + b"\0"
        size = (24 + len(string) + 7) & ~7
        return struct.pack("<6I", command, size, 24, 0, 0x10000, 0x10000) + string.ljust(size - 24, b"\0")

    # A root with one edge per export and terminal child nodes. Iterate because
    # child offsets affect ULEB lengths (including offsets greater than 127).
    root = b""
    for _ in range(10):
        updated = bytes([0, len(exports)])
        for index, symbol in enumerate(exports):
            updated += b"_" + symbol.encode() + b"\0" + uleb(len(root) + index * 4)
        if updated == root:
            break
        root = updated
    else:
        raise AssertionError("fixture export trie did not converge")
    trie = root + b"\x02\x00\x00\x00" * len(exports)
    commands = [dylib(0xD, f"@rpath/{name}.framework/{name}"),
                struct.pack("<6I", 0x32, 24, platform, minimum, sdk, 0),
                dylib(0xC, dependency)]
    if bitcode:
        segment = struct.pack("<II16sQQQQIIII", 0x19, 152, b"__LLVM", 0, 0, 0, 0, 0, 0, 1, 0)
        section = struct.pack("<16s16sQQIIIIIIII", b"__bitcode", b"__LLVM", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        commands.append(segment + section)
    size = sum(map(len, commands)) + 16
    commands.append(struct.pack("<4I", 0x80000033, 16, 32 + size, len(trie)))
    return struct.pack("<8I", 0xFEEDFACF, cpu, 0, 6, len(commands), size, 0, 0) + b"".join(commands) + trie


def make_framework(root: Path, name: str, exports: list[str] | None = None, **options) -> Path:
    framework = root / f"{name}.framework"
    framework.mkdir(parents=True)
    info = {"CFBundleExecutable": name, "CFBundleIdentifier": f"org.ogplay.{name}",
            "CFBundlePackageType": "FMWK", "CFBundleSupportedPlatforms": ["iPhoneOS"],
            "CFBundleVersion": "1.0", "MinimumOSVersion": "14.0"}
    (framework / "Info.plist").write_bytes(plistlib.dumps(info))
    (framework / name).write_bytes(make_ios_macho(name, exports or EXPORTS[name], **options))
    return framework


class IosFrameworkTests(unittest.TestCase):
    def test_frameworks_and_large_export_trie(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in EXPORTS:
                exports = EXPORTS[name] + [f"{'egl' if name == 'libEGL' else 'gl'}Test{i}" for i in range(20)]
                framework = make_framework(root, name, exports)
                result = verify_ios_framework(framework, "14.0", "26.2")
                self.assertEqual(set(result["exports"]), set(exports))

    def test_rejects_wrong_architecture_platform_version_and_dependency(self):
        cases = [(dict(cpu=0x1000007), "thin arm64"),
                 (dict(platform=7), "platform/minimum/SDK"),
                 (dict(minimum=0xF0000), "platform/minimum/SDK"),
                 (dict(sdk=0x1A0000), "platform/minimum/SDK"),
                 (dict(dependency="/System/Library/Frameworks/OpenGLES.framework/OpenGLES"), "dependency"),
                 (dict(dependency="/System/Library/Frameworks/AppKit.framework/AppKit"), "dependency"),
                 (dict(dependency="@rpath/MoltenVK.framework/MoltenVK"), "dependency"),
                 (dict(bitcode=True), "bitcode")]
        for options, message in cases:
            with self.subTest(options=options), tempfile.TemporaryDirectory() as temporary:
                framework = make_framework(Path(temporary), "libEGL", **options)
                with self.assertRaisesRegex(RuntimeError, message):
                    verify_ios_framework(framework, "14.0", "26.2")

    def test_rejects_private_exports_host_paths_and_wrong_plist(self):
        with tempfile.TemporaryDirectory() as temporary:
            framework = make_framework(Path(temporary), "libGLESv2", EXPORTS["libGLESv2"] + ["_Unwind_RaiseException"])
            with self.assertRaisesRegex(RuntimeError, "private="):
                verify_ios_framework(framework, "14.0", "26.2")
            (framework / "libGLESv2").write_bytes(make_ios_macho("libGLESv2", EXPORTS["libGLESv2"]) + b"/Users/builder/angle")
            with self.assertRaisesRegex(RuntimeError, "local host path"):
                verify_ios_framework(framework, "14.0", "26.2")
            (framework / "libGLESv2").write_bytes(make_ios_macho("libGLESv2", EXPORTS["libGLESv2"]))
            info = plistlib.loads((framework / "Info.plist").read_bytes())
            info["MinimumOSVersion"] = "15.0"
            (framework / "Info.plist").write_bytes(plistlib.dumps(info))
            with self.assertRaisesRegex(RuntimeError, "MinimumOSVersion"):
                verify_ios_framework(framework, "14.0", "26.2")


def run_self_tests() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(IosFrameworkTests)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if not result.wasSuccessful():
        raise AssertionError("iOS framework self-test failed")


if __name__ == "__main__":
    run_self_tests()
