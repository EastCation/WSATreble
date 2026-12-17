# Root 与 KernelSU

本文说明 WSATreble 当前镜像的 root 状态、可直接使用的 root 方法，以及在什么条件下才能使用 KernelSU。

## 当前状态（请先阅读）

WSATreble 的 ARM64 QEMU 引擎使用 `tools\arm64\kernel.img`（Linux `5.10.101-android12-9-00027-g1292f517889e-ab8602202`，Android 12 模拟器内核）启动实例：

- 该内核**未集成 KernelSU**（内核镜像中没有 KernelSU 补丁/模块）。
- 内核配置为 `CONFIG_MODULES=y`、`CONFIG_MODVERSIONS=y`、`CONFIG_KPROBES=y`、`CONFIG_KALLSYMS_ALL=y`，但 **`CONFIG_MODULE_FORCE_LOAD` 未开启**，且 `CONFIG_MODVERSIONS=y` 会校验模块符号 CRC。
- 因此 KernelSU Next 官方发布的预编译 GKI LKM（例如 `aarch64_android12-5.10_kernelsu.ko`，vermagic 为 `5.10.252-dirty ...`）**不能**直接 `insmod` 到当前 5.10.101 内核：vermagic 不匹配且无法强制加载。
- 仓库和 Release 中**没有**附带 KernelSU Manager APK 或可加载的 KernelSU 内核模块。

结论：**当前版本的“root”通过 Android 调试构建自带的 `adb root` 实现，而不是 KernelSU。** KernelSU 需要替换为带 KernelSU 的匹配内核，或构建与当前内核 ABI 完全匹配的 LKM。

## 当前可用的 Root：adb root

WSATreble 使用的 AOSP Android 12L 镜像与 KaleidoscopeOS 12 J607F ROM 均带有可调试属性（`ro.debuggable=1`、`ro.secure=0`，J607F 的 system `build.prop` 同时为 `ro.adb.secure=0`），并且 ramdisk 已设置 `persist.adb.tcp.port=5555`、`ro.adb.secure=0`。

在实例开机完成且 ADB 为 `device` 后：

```powershell
$adb = "tools\android-sdk\platform-tools\adb.exe"

# 重启 adbd 为 root（uid=0）
& $adb -s 127.0.0.1:5555 root

# 验证
& $adb -s 127.0.0.1:5555 shell id
# 期望输出包含 uid=0(root) ... context=u:r:su:s0（或 permissive 下的 root 域）

# 之后可直接执行特权命令
& $adb -s 127.0.0.1:5555 shell "mount -o rw,remount / 2>/dev/null; id; getenforce"
& $adb -s 127.0.0.1:5555 shell "ls -l /data/local/tmp"
```

同一操作也可通过 `treble.py shell`（它使用同一序列号）执行，但 `adb root` 需直接调用 `adb.exe`。

注意事项：

- 重启 adbd 会导致现有 `adb shell` 短暂断开，属正常现象；等待 1～3 秒重试即可。原生宿主窗口的 bridge 连接通常会自动恢复；若未恢复，重新运行 `treble.py window <实例>`。
- 每次重启 QEMU 实例后 adbd 会回到普通 shell，需要重新执行 `adb root`（可在 `Start.bat` 之后自行加一行命令自动化）。
- 这是完整的 uid=0 shell，可读写 `/data`、挂载、执行 `su` 语义操作；但它不是 KernelSU，**不支持 KernelSU Manager、模块（Modules）、卸载列表、SuSFS 隐藏、按应用授权 root 等特性**。
- 部分应用会检测 `ro.debuggable=1` / `adb root` / SELinux permissive 环境而拒绝运行（例如银行、支付、Play Integrity、DRM 类应用本来也因 TEE 关闭无法运行）。

## 如果要使用 KernelSU

KernelSU 的两种集成方式都需要匹配的内核构建：

### 方案 A：集成 KernelSU 内核补丁（推荐但需要重新编译内核）

1. 取得与 `5.10.101-android12-9` 对应的 Android 模拟器内核源码与构建配置（goldfish/ranchu config）。
2. 按 KernelSU / KernelSU Next 文档对内核源码打补丁（`drivers/kernelsu` 等），并开启所需配置（`CONFIG_KSU=y`、`CONFIG_KPROBES=y`、`CONFIG_KALLSYMS_ALL=y`、`CONFIG_OVERLAY_FS=y` 等）。
3. 用 aarch64 LLVM 工具链编译出新的 `Image`，替换 `tools\arm64\kernel.img`（需保持相同的模块 ABI/版本，或同步重新编译 `ramdisk.cpio` 中的 `.ko` 模块；否则 virtio-gpu/net 等模块无法加载）。
4. 启动实例后安装 KernelSU Manager APK（从 KernelSU 官方 Release 获取，例如 KernelSU Next 的 `KernelSU_Next_v*_release.apk`）并验证：
   ```powershell
   & $adb -s 127.0.0.1:5555 install KernelSU_Next_v3.4.2_33355-release.apk
   & $adb -s 127.0.0.1:5555 shell "su -v"   # KernelSU 正常时应输出 KernelSU 版本
   ```
5. 若要持久化内核/模块，请把新 `kernel.img` 与配套模块打包进对应 Release；不要覆盖当前官方 `kernel.img` 而不带配套模块。

### 方案 B：KernelSU LKM（仅在内核支持且 ABI 完全匹配时）

1. LKM 必须用**当前运行内核的精确源码与配置**编译（同样的 `CONFIG_MODVERSIONS` 符号 CRC、相同 vermagic `5.10.101-android12-9-...`），KernelSU 官方预编译 GKI LKM 不适用于模拟器内核。
2. 当前内核 `CONFIG_MODULE_FORCE_LOAD` 关闭，不能靠 `insmod -f` 绕过 vermagic/CRC 检查。
3. 若自行构建出匹配的 `kernelsu.ko`，可在 root shell 中加载并进行 LKM 持久化：
   ```powershell
   & $adb -s 127.0.0.1:5555 root
   & $adb -s 127.0.0.1:5555 push kernelsu.ko /data/local/tmp/kernelsu.ko
   & $adb -s 127.0.0.1:5555 shell "insmod /data/local/tmp/kernelsu.ko"
   & $adb -s 127.0.0.1:5555 shell "dmesg | tail -20"
   ```
   加载成功后再安装 KernelSU Manager APK。重启后模块不会自动加载，需要把 `insmod` 写入启动脚本（例如 Android init service 或 `treble-netcfg` 同类启动器）。
4. LKM 加载失败常见错误：`version magic ... should be ...`（内核版本不匹配）、`disagrees about version of symbol ...`（`CONFIG_MODVERSIONS` CRC 不匹配）、`Unknown symbol`（内核未导出符号或配置不一致）。

## 验证 root/KernelSU 状态

```powershell
# 当前 adbd 是否 root
& $adb -s 127.0.0.1:5555 shell id

# 是否加载了 kernelsu 模块
& $adb -s 127.0.0.1:5555 shell "cat /proc/modules | grep -i kernelsu"

# 是否存在 su（KernelSU 正常时）
& $adb -s 127.0.0.1:5555 shell "which su; su -v; su -c id"

# 内核版本与配置
& $adb -s 127.0.0.1:5555 shell "uname -a"
```

## 安全提示

- Root 会显著降低设备安全性；仅建议在隔离的本地模拟实例中使用。
- TEE/KeyMint 在 WSATreble 中已关闭，即使 root/KernelSU 正常，依赖硬件密钥证明、Play Integrity、DRM 的应用仍无法运行。
