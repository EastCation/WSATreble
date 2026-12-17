# 快速开始

## 环境要求

- Windows 10/11 x64
- 支持 D3D11/OpenGL 的显卡驱动（图形经 Mesa virgl → QEMU `virtio-gpu-gl` → ANGLE D3D11 由主机 GPU 渲染）
- 建议 8GB 以上内存（虚拟机默认分配 4GB）
- 解压后至少预留 3GB 磁盘空间，另加应用和 Android 数据占用；每个实例的 userdata 会按需增长

## 使用即点即用包

1. 从 [Releases](https://github.com/EastCation/WSATreble/releases) 下载 `WSATreble-AOSP12-ARM64.7z*` 全部分卷到同一目录。
2. 用 7-Zip 右键第一个分卷解压到任意纯英文路径目录（路径尽量不要含中文和空格）。若包内只有一个 `.7z` 文件，直接解压即可。
3. 双击 `Start.bat`。
   - 脚本启动 `aosp12` 实例（AOSP Android 12L，Android 12 / SDK 32 / arm64-v8a）。
   - 首次开机需要初始化与 dexopt，在 QEMU TCG 软件模拟下通常需要 **5～10 分钟**（视 CPU 而定），请耐心等待，不要重复双击。
   - 启动完成后自动拉起 `treble-host-v11.exe` 原生窗口宿主，把每个 Android 任务显示为独立 Windows 窗口。
4. 退出 Android：双击 `Stop.bat`，或执行
   ```powershell
   runtime\python\python.exe treble.py stop aosp12
   ```

> 停止时请使用 `Stop.bat`/`treble.py stop`，不要直接杀 QEMU 进程，以免 Android/userdata 未正常落盘。

包内已包含便携 Python 3.12、QEMU 11.1 ARM64 TCG、Mesa/virgl/ANGLE、AOSP 系统镜像、`treble-host-v11.exe`、guest window bridge 与 Android platform-tools（`adb`），无需安装额外依赖。

## 窗口、输入与显示

- 每个 Android 应用/任务对应一个原生 Win32/Direct3D 11 窗口：任务栏图标、标题、移动、自由缩放、最小化/最大化、高 DPI 均可用。
- 宿主窗口**不锁定宽高比**，可以任意拖拽缩放；Android 逻辑分辨率跟随窗口客户区大小变化，UI 密度固定 100%（不随窗口缩放放大或缩小）。
- 鼠标左键=触摸点击/拖动，右键=返回，滚轮=上下滑动。
- 键盘：`Esc`=返回，`F1`=Home，`F2`=最近任务，`F3`=电源（锁屏/亮屏），`Ctrl+H`=Home，`Alt+←`=返回，方向键/回车/Tab/退格正常映射，支持输入法输入的字符。
- 托盘图标：右键托盘图标可以显示主屏幕/当前应用、切换缩放模式（保持屏幕比例 / 填满窗口，亦可按 `F5` 切换）、退出宿主窗口（不停止 Android）。
- 剪贴板：宿主窗口 `Ctrl+C/V/X/A/Z` 会映射到 Android；从 Windows 复制文本后可在 Android 中粘贴，Android 复制的文本也会同步回 Windows。

## 修改实例配置

实例配置位于 `data\instances\<实例ID>\instance.json`。修改前请先停止实例。常用字段（`config` 内）：

| 字段 | 说明 | 默认 |
| --- | --- | --- |
| `memory_mb` | 虚拟机内存（MB） | `4096` |
| `cores` | vCPU 数量，>8 时自动使用 GICv3 | `16` |
| `width` / `height` | 初始物理扫描尺寸 | `1280` / `720` |
| `dpi` | Android 逻辑密度（固定值） | `320` |
| `tb_size_mb` | QEMU TCG 翻译缓存（MB） | `2048` |
| `egl_driver` | 客户机 EGL 驱动，`mesa` 使用主机 GL 加速 | `mesa` |
| `host_gl` | 是否使用 `virtio-gpu-gl-device` + Mesa virgl | `true` |
| `no_audio` | 关闭音频设备 | `true` |
| `network` | 是否添加 SLIRP 网卡与 ADB 端口转发 | `true` |

更多实例操作：

```powershell
# 查看实例
runtime\python\python.exe treble.py devices

# 仅启动（不自动打开宿主窗口），可用 --wait 等待 boot_completed
runtime\python\python.exe treble.py start aosp12 --wait --timeout 1800

# 实例已启动后单独打开/重开原生宿主窗口
runtime\python\python.exe treble.py window aosp12

# 删除实例（会删除该实例的 userdata）
runtime\python\python.exe treble.py delete aosp12
```

## 网络说明

- ADB：QEMU SLIRP 端口转发 `127.0.0.1:5555 -> 10.0.2.15:5555`，实例的 ADB 序列号为 `127.0.0.1:5555`；QMP 默认 `127.0.0.1:4400`。
- 主机通过自身 Wi-Fi + 代理/TUN 上网；**不要把 TAP 网卡桥接到 Wi-Fi**。可选 TAP（`config.json` 的 `tap_adapter`）仅用于主机↔客户机的独立点对点链路（默认 `172.30.0.2/24`），不承载默认路由。
- 每个实例的 userdata 使用按需增长的 **Dynamic VHD**（`data\instances\<实例ID>\userdata.vhd`），首次启动从 `tools\arm64\userdata_blank.vhd` 复制生成，随 Android 写入自动增长。

### AOSP 网络已知情况

- AOSP 镜像内已集成 `treble-netcfg` 启动脚本（将客户机 virtio 网卡配置为 `10.0.2.15/24`、网关 `10.0.2.2`）。
- 在部分首次启动场景下 Android `EthernetTracker` 可能需要接口名为 `eth1` 才会接管并启用系统级网络（DHCP/DNS/网络状态）。如果系统设置里显示无网络或浏览器无法上网，可临时通过 ADB root 执行一次：
  ```powershell
  tools\android-sdk\platform-tools\adb.exe -s 127.0.0.1:5555 root
  tools\android-sdk\platform-tools\adb.exe -s 127.0.0.1:5555 shell "ip link set eth0 down; ip link set eth0 name eth1; ip link set eth1 up"
  ```
  Android 将自动通过 DHCP 获得 `10.0.2.15`，ADB 不受影响。

## 已知限制

- ARM64 通过 QEMU TCG 软件模拟，首次启动和应用响应较慢；仅支持 `arm64-v8a` 应用，不支持 x86/x86_64 应用。
- 系统为纯 AOSP Android 12L，不含 Google Play 服务/GMS。
- TEE/KeyMint/Remote Provisioning 已关闭：银行、支付宝、Play Integrity、DRM、硬件 keystore 类应用无法正常运行。
- 原生宿主为单客户端连接，同一实例不要同时运行多个宿主窗口进程。
- 物理扫描模式固定为启动时的皮肤分辨率；窗口缩放通过逻辑显示覆盖实现。

## 从源码运行

```powershell
git clone https://github.com/EastCation/WSATreble.git
cd WSATreble
python -m venv .venv
.\.venv\Scripts\activate
python -m pip install -r requirements.txt
copy config.example.json config.json
python treble.py doctor
python treble.py devices
python treble.py start aosp12 --host
```

源码仓库不包含大型运行资源（QEMU/图形栈、baseline 镜像、platform-tools、ROM 数据），请使用 Release 即点即用包或自行准备 `tools\` 与 `data\`。网页界面可通过 `python treble.py serve` 启动（默认 <http://127.0.0.1:8710/>）。
