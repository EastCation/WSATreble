# 调试

## 状态与健康检查

```powershell
# 检查主机工具/资源
runtime\python\python.exe treble.py doctor

# 列出 ROM 与实例
runtime\python\python.exe treble.py roms
runtime\python\python.exe treble.py devices

# 查看实例运行时 JSON（pid、adb_state、boot_completed、端口等）
Get-Content data\instances\aosp12\runtime.json -Raw
```

`runtime.json` 中关键字段：

- `pid`：QEMU 进程 PID
- `serial`：ADB 序列号（通常 `127.0.0.1:5555`）
- `state`：`starting` / `booting` / `running` / `stopped`
- `adb_state`：`offline` / `device`
- `boot_completed`：是否已 `sys.boot_completed=1`
- `bridge_port` / `host_pid`：guest window bridge 与原生宿主进程

## 日志

```powershell
# 内核/串口/开机日志末尾（写入 data\instances\aosp12\serial.log）
runtime\python\python.exe treble.py log aosp12 --tail 200

# Android logcat 最近 200 行
runtime\python\python.exe treble.py logcat aosp12 --lines 200

# 实时跟随 logcat（Ctrl+C 结束）
runtime\python\python.exe treble.py logcat aosp12 --follow

# QEMU stderr
Get-Content data\instances\aosp12\qemu-stderr.log -Tail 100
```

串口日志文件 `serial.log` 开头包含完整 QEMU 启动参数（`ARGS: ...`），可直接查看内核命令行、网卡/ADB 转发和设备参数。首次开机时可在日志里搜索：

```powershell
Select-String -Path data\instances\aosp12\serial.log -Pattern 'sys.boot_completed=1|TREBLE_NETCFG|Service .*surfaceflinger|FATAL EXCEPTION'
```

## ADB

内置 adb：`tools\android-sdk\platform-tools\adb.exe`。

```powershell
$adb = "tools\android-sdk\platform-tools\adb.exe"
& $adb devices
& $adb -s 127.0.0.1:5555 shell getprop sys.boot_completed
& $adb -s 127.0.0.1:5555 logcat -d -t 300
& $adb -s 127.0.0.1:5555 shell input keyevent 3          # Home
& $adb -s 127.0.0.1:5555 shell dumpsys activity activities | Select-Object -First 60
```

说明：

- 主机可能还连着其他实体 Android 设备（例如 `d2704c13`）；操作 WSATreble 实例时务必加 `-s 127.0.0.1:5555`，或直接用 `treble.py shell/logcat` 等封装命令。
- 同一时间 ADB 只应有一个客户端大量并发操作；TCG 模拟下频繁的 `adb shell` 会明显拖慢开机，首次启动期间尽量少操作。
- 若 `adb devices` 显示 `emulator-5554` 重复条目，是历史 `adb connect` 留下的别名，不用时可以 `adb disconnect emulator-5554`。

## 截图与属性

```powershell
runtime\python\python.exe treble.py screenshot aosp12 shot.png
runtime\python\python.exe treble.py props aosp12
runtime\python\python.exe treble.py shell aosp12 getprop ro.build.version.release
```

## 端口

- ADB：`127.0.0.1:5555`（实例配置/自动选择，见 `runtime.json`）
- QMP：`127.0.0.1:4400`（`qemu-system-aarch64` 的 QMP socket，可用于 `screendump` 等调试）
- VNC：`127.0.0.1:5901`（QEMU 内置 VNC 输出，仅调试用）
- 宿主窗口 bridge：`127.0.0.1:<bridge_port>` 经 `adb forward` 转发到客户机 `127.0.0.1:5600`
- `treble.py ports aosp12` 可列出已自动镜像的客户机端口

## 宿主窗口调试日志

```powershell
# 前台查看宿主日志（需先停止已有宿主进程，避免双开）
runtime\python\python.exe treble.py window aosp12 --log host.log
Get-Content host.log -Tail 100
```

宿主日志中会记录窗口创建/缩放、通知气泡、bridge 命令错误等。桥本身运行在 Android 内的 `app_process`，可用如下命令确认：

```powershell
& $adb -s 127.0.0.1:5555 shell "ps -A | grep -i treble"
& $adb -s 127.0.0.1:5555 forward --list
```

## 常见问题

| 问题 | 排查 |
| --- | --- |
| 一直 `booting` | TCG 首次启动需 5～10 分钟；查看 `serial.log` 是否在推进（文件持续增长），确认 QEMU 进程存活：`Get-Process qemu-system-aarch64`。 |
| ADB 一直 `offline` | 等待系统启动；检查串口日志 DHCP/网卡部分，查看是否有 `Service 'adbd'` 启动。必要时 `adb disconnect 127.0.0.1:5555` 后重试 `adb connect 127.0.0.1:5555`。 |
| QEMU 启动后立刻退出 | 查看 `qemu-stderr.log`；常见为端口被占用（5555/4400/5901）、显卡不支持 host GL（把实例配置 `host_gl` 改为 `false` 或用 `egl_driver: "angle"`）、显存/内存不足。 |
| 画面黑屏/无窗口 | 等待开机完成；确认宿主进程 `Get-Process treble-host-v11`；查看 `host.log`；尝试 `treble.py window aosp12` 重新拉起宿主。 |
| 应用窗口不跟随缩放 | 确认运行的是 `treble-host-v11.exe`；按 `F5` 或托盘菜单切换“保持屏幕比例/填满窗口”。 |
| userdata 损坏/无法开机 | 停止实例后删除 `data\instances\<id>\userdata.vhd`，重新启动会从 `userdata_blank.vhd` 生成全新数据盘（数据会丢失）。不要直接强杀 QEMU。 |
| 想重置实例 | `treble.py stop <id>`、`treble.py delete <id>`，再按需要重新创建。 |

## 查看 QMP（可选）

QMP 是明文 JSON 协议（`tcp:127.0.0.1:4400`）。例如用 Python 取一帧客户机扫描输出做底层排查：

```python
import json, socket
s = socket.create_connection(("127.0.0.1", 4400))
s.recv(4096)
for cmd in [{"execute": "qmp_capabilities"},
            {"execute": "screendump", "arguments": {"filename": "qmp.ppm"}}]:
    s.sendall((json.dumps(cmd) + "\n").encode())
    print(s.recv(4096))
```

（`screendump` 只用于虚拟扫描输出排查；正式显示由原生宿主窗口负责。）
