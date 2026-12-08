# ANGLE SDK 维护工具

## 构建

`build_angle.py` 校验本地 `angle/` checkout 与脚本固定 commit 一致，使用官方
depot_tools/gclient/GN/Ninja 生成 `libEGL` 与 `libGLESv2`。Windows 固定 MSVC 及其原生
标准库，Linux/macOS 使用 Clang；`--source` 可指定其他本地源码目录，但不会放宽 commit
校验。

```text
python tools/build_angle.py all --depot-tools <absolute-depot-tools-path>
python tools/build_angle.py verify
```

`sync`、`configure`、`build`、`verify` 可分别用于增量维护；`print-config` 输出固定 GN 参数。
默认产物位于 `angle/out/ogplay`，验证后写入包含源码 commit、平台、CPU、配置、GN 参数和
核心产物的 `ogplay-angle-manifest.json`。

## 源码补丁与工具链记录

`configure`、`build`、`verify`（以及 `all`）按平台应用源码补丁：所有平台使用
[`patches/uniform-precision-relaxed.patch`](patches/uniform-precision-relaxed.patch)，
Android 再应用 `android-private-runtime.patch`。每个补丁先反向 `git apply --check`，
已应用时跳过；否则先正向检查再应用，冲突立即失败。固定 ANGLE commit 不变。

精度补丁仅把 `ANGLE_PROGRAM_LINK_VALIDATE_UNIFORM_PRECISION` 的默认值从 1 改为 0，
保留上游注释和 `#if !defined` 覆盖机制。API 19 时代设备驱动接受 vertex/fragment
uniform 精度不一致；Shardlands 1.1.9 因 `u_omniLightColor0` 精度校验链接失败，随后
使用 NULL 材质崩溃，因此 SDK 关闭这项校验。尚未重编的平台包仍保持原行为。

构建清单及 SDK 清单的 `source_patches` 按应用顺序记录每个补丁的仓库相对 `path`
和 `sha256`。macOS 新构建还记录 `toolchain`：`clang.path/version` 为实际编译命令中的
Chromium Clang 路径及完整版本，`xcode.version/build` 为 Xcode 版本与 build 号，
`macos_sdk.path/version` 为实际 SDK，`macos_deployment_target` 为编译命令中的最低
macOS 版本。打包时保留这些字段并校验格式；旧 schema 1 清单仍可复验，已有字段不变。

## Windows x64 Release

按 [ANGLE 构建说明](https://chromium.googlesource.com/angle/angle/+/c24d9971269a878a221238a5923abdcc933fa2e9/doc/DevSetup.md)
和 [Chromium Windows 说明](https://chromium.googlesource.com/chromium/src/+/main/docs/windows_build_instructions.md)
安装 Visual Studio 的 Desktop development with C++、MSVC x64/x86 与 MFC/ATL 组件，
以及固定依赖 `angle/build/vs_toolchain.py` 要求的 Windows SDK（含 Debugging Tools）。
本次使用 VS 2026、Windows SDK 10.0.28000.0；不下载 Google 内部工具链，也不升级 ANGLE。
缺少需要管理员权限安装的组件时停止，列出缺失项。

以下命令使用 PowerShell；已有可用的 depot_tools 和固定提交的 `angle/` 可复用。
从零准备时先设置 Git，再 clone；Git 配置也应作用于 gclient 创建的依赖仓库。

```powershell
git config --global core.autocrlf false
git config --global core.filemode false
git config --global core.longpaths true
$env:DEPOT_TOOLS_WIN_TOOLCHAIN = '0'
git clone https://chromium.googlesource.com/chromium/tools/depot_tools.git .local/depot_tools
$env:PATH = "$PWD\.local\depot_tools;$env:PATH"
# 首次初始化 depot_tools 使用 cmd，以完成 Windows 专用工具引导。
cmd /c gclient
git clone https://chromium.googlesource.com/angle/angle.git angle
git -C angle checkout c24d9971269a878a221238a5923abdcc933fa2e9
python tools/build_angle.py all --platform windows --depot-tools .local/depot_tools

# 复用公共许可证；暂存副本已存在时先复验，不覆盖。
New-Item -ItemType Directory -Force .local/angle-sdk
Copy-Item -Recurse licenses .local/angle-sdk/licenses
python tools/package_angle_sdk.py verify-licenses --licenses .local/angle-sdk/licenses
python tools/package_angle_sdk.py package --build angle/out/ogplay
python tools/package_angle_sdk.py verify --sdk .local/angle-sdk/windows-x64/release
python tools/package_angle_sdk.py verify-headers
python tools/package_angle_sdk.py verify-licenses
```

GN 参数保持脚本原值：MSVC（`is_clang=false`）、`use_custom_libcxx=false`、
D3D11 + Vulkan、关闭 SwiftShader、`use_siso=false`。Windows 的补丁列表只有
`patches/uniform-precision-relaxed.patch`，清单 `source_patches` 记录路径及 SHA-256。
复验后才替换仓库 `windows-x64/release`；默认无 PDB，公共头、许可证和其他平台不随之更新。
跳过 `package-licenses`。构建验证会核对实际 SDK 的许可证与公共
`Microsoft-Windows-SDK.rtf` 逐字节一致，并确认输出的 `d3dcompiler_47.dll` 来自该 SDK；
不一致即停止，不更新公共许可证。

清单保持 schema 1，`toolchain` 与 Apple 平台一样使用嵌套的 `path` / `version` 字段：
`visual_studio` 为 VS 安装路径及安装版本，`msvc` 为实际工具集目录及版本，`cl` 为实际
`cl.exe` 路径及文件版本，`windows_sdk` 为实际 SDK 根及版本，`d3dcompiler_47` 为 SDK
来源 DLL 路径及文件版本。信息从 GN 生成的编译器、环境和 VS Installer 读取，打包时保留。
旧 schema 1 包缺少工具链字段时仍可复验；新字段存在时必须完整。

重编时保留旧包，使用同一 `dumpbin /dependents /exports /headers` 比较核心 DLL 的
依赖、导出符号集合、机器类型及子系统，并记录文件大小与运行时 DLL 文件版本。
另外核对实际编译命令的精度宏值为 0，以及 `ProgramLinkedResources.cpp` 的 Ninja 重编记录。
若复用搬迁过的旧输出且日志只有链接、没有 C++ 编译，先运行
`ninja -C angle/out/ogplay -t clean`，再运行
`python tools/build_angle.py build --platform windows --depot-tools <path>`，
不要仅凭链接成功认定头文件补丁已进入产物。

## macOS Release

使用已安装且由 `xcode-select` 选择的 Xcode。Chromium 的 SDK/Xcode 检查不作绕过；
gclient 管理的依赖保留在 ANGLE checkout 的官方路径。

```sh
git clone https://chromium.googlesource.com/chromium/tools/depot_tools.git .local/depot_tools
python3 tools/build_angle.py all --platform macos --depot-tools .local/depot_tools
# 复用根目录公共许可证；暂存目录已有时跳过复制。
mkdir -p .local/angle-sdk
cp -R licenses .local/angle-sdk/licenses
python3 tools/package_angle_sdk.py verify-licenses --licenses .local/angle-sdk/licenses
python3 tools/package_angle_sdk.py package --build angle/out/ogplay
python3 tools/package_angle_sdk.py verify --sdk .local/angle-sdk/macos-arm64/release
python3 tools/package_angle_sdk.py verify-headers
python3 tools/package_angle_sdk.py verify-licenses
```

arm64 主机可用 `--target-cpu x64 --output angle/out/ogplay-macos-x64` 交叉构建，
随后 `package --build angle/out/ogplay-macos-x64` 并复验对应平台包。两个架构使用
独立输出目录；复验通过后才替换根目录对应的 `macos-*/release`。公共 `include/` 与
`licenses/` 不随平台重编更新。

## iOS arm64 / Metal

仅构建 iPhoneOS 真机 arm64 动态 framework，最低 iOS **14.0**。复用已安装的 Xcode、
Metal Toolchain 和 Chromium Clang；不升级固定 ANGLE commit，也不额外签名。
`sync` 使用 `--deps=mac,ios`，同时保留宿主 GN 工具与 iOS 依赖，依赖路径由 gclient 管理。

```sh
python3 tools/build_angle.py all --platform ios --depot-tools .local/depot_tools
# 默认输出为 angle/out/ogplay-ios-arm64；暂存公共许可证沿用已有副本。
python3 tools/package_angle_sdk.py package --build angle/out/ogplay-ios-arm64
python3 tools/package_angle_sdk.py verify --sdk .local/angle-sdk/ios-arm64/release
python3 tools/package_angle_sdk.py verify-headers
python3 tools/package_angle_sdk.py verify-licenses
```

在公共 Release 参数之上固定 `target_os="ios"`、`target_cpu="arm64"`、
`target_environment="device"`、`ios_deployment_target="14.0"`、
`ios_enable_code_signing=false`、`use_system_xcode=true`、`is_clang=true`、
`angle_enable_metal=true`。Vulkan、SwiftShader、GL、GL desktop 和 CGL 均关闭；
EAGL 随 GL 后端关闭。默认不构建测试、非 component、`symbol_level=0`。

`--ios-deployment-target` 允许显式选择 14.0 至 16.0：仅在实际可用性/API 编译错误证明
14.0 不可用时寻找最低可编译版本，不修改上游源码绕过。高于 16.0 应停止；构建和 SDK
清单的 `toolchain.ios_deployment_target` 及 framework `MinimumOSVersion` 必须如实反映
最终值。本次 14.0 编译通过，未提高最低版本。

直接复制 GN 生成的 `libEGL.framework` 与 `libGLESv2.framework`，不改写二进制或 plist。
发布目录为 `ios-arm64/release/lib/<name>.framework/{<name>,Info.plist}`；install name 为
`@rpath/<name>.framework/<name>`，由将来 App 打包统一签名。公共头和许可证仍在仓库根目录，
不随 framework 重打包。复验通过后才把暂存的 iOS Release 目录复制到仓库根目录。

清单保持 schema 1，记录 `source_patches`，工具链字段为 `clang.path/version`、
`xcode.version/build`、`iphoneos_sdk.path/version`、`ios_deployment_target`。
`verify` 直接解析 Mach-O，检查 arm64、IOS 平台、最低版本/SDK、install name、系统依赖、
bitcode、本机路径、plist 和导出 trie。导出边界与现有 macOS 包一致：EGL 的 `egl*`，GLES 的
`gl*` / `GL_*` 入口、`EGL_*` 分发接口，以及存在时的两个 ANGLE 平台接口；不允许私有运行库
或 C++ 导出。框架间依赖如有必须使用 `@rpath`；当前 GLES 不直接链接 EGL，EGL 动态加载
GLES 的分发接口。

验证入口为两个脚本的 `--self-test`、新 SDK 的 `verify`、公共头/许可证复验，以及使用
iPhoneOS SDK 的 C 链接冒烟（`eglGetPlatformDisplayEXT` + Metal 属性、`eglInitialize`、
`glCreateProgram`，`-target arm64-apple-ios14.0`，链接两个 framework）。
**仅链接验证，未在设备运行**；不代表真机显示、Metal 初始化或游戏兼容验收。

## Android arm64

在 Linux 主机上构建 Android `arm64-v8a` 动态库，沿用脚本固定的 ANGLE commit。
按 [ANGLE 官方 Android 构建说明](https://chromium.googlesource.com/angle/angle/+/c24d9971269a878a221238a5923abdcc933fa2e9/doc/DevSetupAndroid.md)
使用 Chromium 配套 Clang、Android NDK 和 SDK，不依赖系统安装的 Android Studio。
`sync` 自动传入 `--deps=android`，下载该 commit 的 Android 依赖。
新增的本地工具请放在仓库 `.local/`（例如 `.local/depot_tools`），gclient 管理的
工具链依赖仍使用 ANGLE checkout 内的官方路径；这些目录都不会提交。
现有 `depot_tools/` 和已同步的 Android 依赖也可直接复用。

```sh
# 新环境需要 depot_tools；已有时跳过 clone，并使用实际路径。
git clone https://chromium.googlesource.com/chromium/tools/depot_tools.git .local/depot_tools
python3 tools/build_angle.py all --platform android --depot-tools .local/depot_tools --jobs 3

# 已同步依赖时，可分别执行 configure / build / verify。
python3 tools/build_angle.py verify --platform android
python3 tools/package_angle_sdk.py package-licenses --licenses .local/angle-sdk/licenses
python3 tools/package_angle_sdk.py package --build angle/out/ogplay-android-arm64
python3 tools/package_angle_sdk.py verify --sdk .local/angle-sdk/android-arm64/release
```

若暂存的公共许可证已存在，跳过 `package-licenses`，直接复验即可。
Android 默认 CPU 为 `arm64`，输出为 `angle/out/ogplay-android-arm64`，不会覆盖桌面
`out/ogplay`。当前只支持 Android arm64；默认 Release、Vulkan 后端、关闭 SwiftShader，
显式设置 `android_ndk_api_level=23` 和 `default_min_sdk_version=23`（Android 6）。
Vulkan 后端仍要求设备提供兼容的 Vulkan 驱动，API 23 编译不代表所有 Android 6 设备都能运行。
不设置 `--output` 时 Debug/Release 共用该 Android 构建目录，需要保留两者时分别指定输出。

平台包位于 `android-arm64/release/lib/`，包含 `libEGL_angle.so` 和 `libGLESv2_angle.so`（保留上游 Android 后缀以区别系统库）；
应用应把它们一起放入 APK 的 `lib/arm64-v8a/`（例如项目的 `jniLibs/arm64-v8a/`）。
Vulkan loader 由 Android 系统提供，不打包桌面 `libvulkan.so.1`。
公共头文件和许可证仍使用根目录 `include/`、`licenses/`；打包时会校验库为 arm64 ELF。
这是供应用链接/加载的原生库 SDK，构建目标为 `libEGL`、`libGLESv2`。

Android 构建脚本会自动、幂等地应用
[`patches/android-private-runtime.patch`](patches/android-private-runtime.patch)，并开启
`ogplay_android_hide_runtime_exports=true`。链接器使用 version script 仅导出 EGL/GLES
接口、`libEGL` 动态加载所需的 `EGL_*` 分发入口及两个 ANGLE 平台接口；同时使用
`--exclude-libs=libunwind.a`。其余符号（包括 `_Unwind_*`、`unw_*`、C++ 运行库）
保持库内可见，防止与宿主 NDK libc++ 的异常展开实现发生 ABI 冲突。参见
[NDK 官方 Unwinding 说明](https://android.googlesource.com/platform/ndk/+/master/docs/BuildSystemMaintainers.md#Unwinding)。
固定的上游 commit 不变，构建及 SDK 清单另记补丁路径和 SHA-256。

更新已有 Android 输出时，先执行 `configure`，再执行 `build` 和 `verify`。
构建验证、打包及 SDK 复验均检查 ELF 动态导出表，拒绝导出私有运行库符号或缺失
关键接口的库。主机校验不替代实机回归：集成后应使用宿主 NDK 的 `libc++_shared.so`
运行“抛异常＋析构清理”用例，并覆盖链接 ANGLE 及动态加载 ANGLE 的路径。

## 打包

公共头文件和许可证与平台二进制分开打包，各平台共用 `include/` 和 `licenses/`。

`package-headers` 从 ANGLE 源码生成仓库级（或暂存）头文件目录，默认目标为仓库根
`include/`。

`package-licenses` 从 ANGLE 源码生成公共许可证目录，默认目标为仓库根 `licenses/`。
发布 Windows SDK 时用 `--windows-sdk-license` 加入微软 SDK 许可证。

`package` 把已验证产物转换为
`.local/angle-sdk/<platform>-<cpu>/<release|debug>`。平台包只保留链接库、运行时文件、
逐文件 SHA-256 清单，默认不携带 PDB，可用 `--include-symbols` 生成调试包。打包和复验时
会校验平台目录旁的公共 `licenses/` 及其 ANGLE commit。

```text
python tools/package_angle_sdk.py package-headers
python tools/package_angle_sdk.py package-licenses \
  --licenses .local/angle-sdk/licenses \
  --windows-sdk-license <absolute-sdk-license.rtf>
python tools/package_angle_sdk.py package
python tools/package_angle_sdk.py verify-headers
python tools/package_angle_sdk.py verify \
  --sdk .local/angle-sdk/windows-x64/release
```

每条打包命令生成的目标目录必须不存在。复验后，将对应平台目录和暂存的公共许可证发布到仓库
根目录。公共头直接维护在根目录 `include/`。源码、原始归档、depot_tools、GN 输出和临时包
均禁止提交。

## 自测

```text
python tools/build_angle.py --self-test
python tools/package_angle_sdk.py --self-test
python tools/test_android_exports.py
python tools/package_angle_sdk.py verify-headers
python tools/package_angle_sdk.py verify-licenses
python tools/package_angle_sdk.py verify --sdk linux-x64/release
python tools/package_angle_sdk.py verify --sdk windows-x64/release
python tools/package_angle_sdk.py verify --sdk macos-arm64/release
python tools/package_angle_sdk.py verify --sdk macos-x64/release
python tools/package_angle_sdk.py verify --sdk android-arm64/release
```
