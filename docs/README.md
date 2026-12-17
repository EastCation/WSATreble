# WSATreble 文档

面向使用者的完整操作手册。所有命令默认在 WSATreble 解压目录（或源码仓库根目录）中执行；即点即用包使用内置 Python：

```powershell
runtime\python\python.exe treble.py <子命令>
```

源码环境把上面的 `runtime\python\python.exe` 换成 `python` 即可。

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [快速开始](quick-start.md) | 解压即用包的启动/停止、窗口与输入、DPI/缩放、实例配置、网络说明 |
| [安装 APK](apk-install.md) | 用 `treble.py install` 或内置 `adb` 安装/卸载/推送 APK，常见失败原因 |
| [调试](debugging.md) | 串口/内核日志、logcat、ADB、doctor/devices/ports、截图、QMP、常见故障排查 |
| [通知与剪贴板集成](notifications.md) | 原生宿主如何获取 Android 通知、托盘气泡与剪贴板双向同步、注意事项 |
| [Root 与 KernelSU](kernelsu-root.md) | 当前 J607F/AOSP 镜像的 root 状态、adb root 用法、KernelSU 安装条件与限制 |

## 常用命令速查

```powershell
runtime\python\python.exe treble.py devices
runtime\python\python.exe treble.py start aosp12 --host
runtime\python\python.exe treble.py stop aosp12
runtime\python\python.exe treble.py install aosp12 C:\path\to\app.apk
runtime\python\python.exe treble.py shell aosp12 getprop sys.boot_completed
runtime\python\python.exe treble.py logcat aosp12 --lines 200
runtime\python\python.exe treble.py screenshot aosp12 shot.png
```

## 相关链接

- 源码仓库：<https://github.com/EastCation/WSATreble>
- 即点即用包：[Releases](https://github.com/EastCation/WSATreble/releases)
- 许可证：GNU GPL v3.0（见仓库根目录 `LICENSE`）
