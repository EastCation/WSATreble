# WSATreble — 在 Windows 上运行任意 ARM64 Android 固件

WSATreble 是一个 WSA 风格的 Android 子系统实验项目：使用上游 QEMU ARM64 TCG 启动 ARM64 Android 固件/ROM，并为每个 Android 任务提供独立的原生 Windows 窗口。

> **与 Microsoft / Google 无关。** Windows、Windows Subsystem for Android 是 Microsoft Corporation 的商标，Android 是 Google LLC 的商标。本仓库只包含 WSATreble 自身源码，**不包含**厂商 ROM、Google 系统镜像、提取的分区或第三方二进制。

> **早期预览，按现状发布。** 目前仅在开发机上验证，欢迎反馈问题。

## 文档

快速开始、APK 安装、调试、通知/剪贴板集成与 Root/KernelSU 说明见 [`docs/`](docs/README.md)。

## Download

不想自己准备运行资源？直接下载 [Releases](https://github.com/EastCation/WSATreble/releases) 中的 **WSATreble AOSP Android 12L (ARM64)** 即点即用包：

1. 解压到任意目录
2. 双击 `Start.bat`
3. 等待首次启动完成（QEMU TCG 软件模拟，需数分钟），会自动打开 Android 原生窗口

包内已包含 QEMU、Mesa/virgl/ANGLE、AOSP Android 12L ARM64 系统镜像和便携 Python，无需安装依赖。退出运行 `Stop.bat`。

## Status

| 组件 | 状态 |
| --- | --- |
| 上游 QEMU 11.1 ARM64 TCG | 可启动、渲染、输入 |
| KaleidoscopeOS 12 J607F (EROFS) | 可启动到桌面，实验性 |
| KaleidoscopeOS 12 GSI | 可启动到桌面 |
| 原生多窗口宿主 | 可用：自由缩放、100% UI 缩放、剪贴板、通知（实验性） |
| Root | 调试构建支持 `adb root`；KernelSU 需自编译匹配内核/模块，见 [docs/kernelsu-root.md](docs/kernelsu-root.md) |

## What works

- 导入 ARM64 GSI / fastboot 镜像 / recovery 包 / 厂商 OTA zip
- 每实例按需增长的 Dynamic VHD userdata
- Mesa virgl → QEMU `virtio-gpu-gl-device` → ANGLE D3D11 渲染
- 每个 Android 任务一个原生 Win32/D3D11 窗口：自由缩放、高 DPI、鼠标/触摸、滚轮、右键返回
- 逻辑分辨率跟随窗口客户区大小，UI 密度固定（100% 缩放）
- 主机↔客户机剪贴板、通知气泡
- SLIRP 上网 + 可选 TAP 直连（默认 `172.30.0.2/24`）
- 可选关闭 TEE/KeyMint/Remote Provisioning

## Known limitations

- **没有硬件加速**：ARM64 通过 QEMU TCG 软件翻译运行，启动和应用响应较慢（首次启动约数分钟）
- **源码仓库不含运行资源**：QEMU/virgl 二进制、baseline 系统镜像、Android platform-tools 和 ROM 数据不随仓库分发；请下载 Releases 即点即用包，或自行准备
- **TEE 安全能力关闭**：银行、支付宝、Play Integrity、DRM、硬件 keystore 类应用无法正常运行
- **仍为实验性**：部分应用/ROM 可能崩溃或无法显示；物理扫描模式固定为启动皮肤分辨率，窗口缩放通过逻辑显示覆盖实现
- 原生窗口宿主为单客户端连接，同一实例不要同时运行多个宿主
- Root：当前镜像不含 KernelSU，可通过 `adb root` 获得 root shell；KernelSU 集成需要自行编译匹配内核，详见 [docs/kernelsu-root.md](docs/kernelsu-root.md)

## Requirements

- Windows 10/11 x64
- Python 3.12 x64 与 `flask`
- 支持 D3D11/OpenGL 的显卡驱动
- WSL2 + e2fsprogs（导入/构建 ROM 时使用）
- 7-Zip（可选）
- TAP 虚拟网卡（可选；不安装仍可通过 SLIRP 上网）
- 本机运行资源：`tools/android-sdk/`、`tools/arm64/`、`tools/arm64_dbg/`、`data/`（不随仓库分发）

## Getting started (from source)

### 1. 获取代码与依赖

```powershell
git clone https://github.com/EastCation/WSATreble.git
cd WSATreble
python -m venv .venv
.\.venv\Scripts\activate
python -m pip install -r requirements.txt
copy config.example.json config.json
```

### 2. 准备运行资源

本仓库只包含源码。将运行资源放到项目根目录，使以下路径就位：

- `tools\android-sdk\` — Android platform-tools 与系统镜像
- `tools\arm64\` / `tools\arm64_dbg\` — QEMU、Mesa/virgl/ANGLE、kernel/ramdisk/vendor/baseline 镜像、`treble-host-v11.exe`、`treble-window-bridge.jar`
- `data\` — 导入的 ROM 与实例数据（运行时自动生成）

### 3. 启动

```powershell
python treble.py doctor
python treble.py devices
python treble.py start <instance-id> --host
```

网页界面：

```powershell
python treble.py serve
# 打开 http://127.0.0.1:8710/
```

常用命令：

```powershell
python treble.py import --name myrom D:\rom.zip
python treble.py create <rom-id> --backend qemu-arm64 --memory 4096 --cores 16
python treble.py install <instance-id> D:\app.apk
python treble.py shell <instance-id> getprop sys.boot_completed
python treble.py stop <instance-id>
```

## Legal

- WSATreble 自身代码使用 GNU General Public License v3.0，见 [LICENSE](LICENSE)。
- 运行时使用 QEMU、Mesa、ANGLE、Android SDK 等第三方组件，其许可证各自适用；本仓库不附带这些二进制。
- 请勿将厂商 ROM、提取的系统镜像、Google 系统镜像或自己的 userdata 提交到仓库。
