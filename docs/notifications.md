# 通知与剪贴板集成

WSATreble 通过“客户机 window bridge + 原生 Win32 宿主”实现 Android 通知和剪贴板与 Windows 的双向集成。启动 `Start.bat` 或 `treble.py start <实例> --host` / `treble.py window <实例>` 时会自动部署并启动它们。

## 组件

| 组件 | 位置 | 作用 |
| --- | --- | --- |
| guest window bridge | `tools\arm64\treble-window-bridge.jar` + `treble-window-bridge` 脚本，经 ADB 推送到 `/data/local/tmp/` 并以 `app_process`（shell 身份）运行 | 枚举 Android 任务、采集显示帧、注入输入、轮询通知与剪贴板、提供本地 TCP 服务（客户机 5600 端口） |
| 原生宿主 | `tools\arm64\treble-host-v11.exe` | 通过 `adb forward` 连接 bridge，为每个 Android 任务创建独立 Win32/D3D11 窗口，显示托盘图标，弹出通知气泡，同步剪贴板 |
| 转发 | 自动执行 `adb forward tcp:<bridge_port> tcp:5600` | 主机↔客户机通信 |

bridge 在实例开机完成（`sys.boot_completed=1`）后自动部署。若需要重新部署，可先停止宿主进程，再运行 `treble.py window <实例>`。

## 通知集成

- bridge 周期性轮询 Android `notification` 服务（`dumpsys notification --noredact`），解析活动通知的包名、标题、正文，过滤掉系统 `android` 包自身的低价值通知。
- 新通知出现时，bridge 通过 TCP 推送 `{"type":"notifications", ...}` JSON 给原生宿主。
- 宿主在系统托盘（`WSATreble <实例标题>` 图标）弹出 Windows 通知气泡，并在宿主日志中记录 `[notify] <标题> | <正文>`；单击气泡或双击托盘图标会把当前活动任务的窗口带到前台。
- 托盘图标右键菜单支持：显示主屏幕、显示活动应用、切换缩放模式、退出宿主（仅关闭窗口宿主，不停止 Android VM）。

### 验证通知

1. 启动实例并打开原生宿主窗口。
2. 在 Android 中触发一条通知，例如：
   ```powershell
   runtime\python\python.exe treble.py shell aosp12 cmd notification post -S bigtext -t "WSATreble" tag "Hello from Android"
   ```
3. 查看当前活动通知列表：
   ```powershell
   runtime\python\python.exe treble.py notifications aosp12
   ```
   输出形如 `<包名>: <标题> | <正文>`。
4. Windows 右下角应出现来自 WSATreble 托盘图标的气泡通知。若没有弹出，检查 Windows 通知/专注助手设置，并查看宿主日志中的 `[notify]` 行。

### 已知限制

- 通知为轮询捕获并弹出气泡，不是常驻的 Windows 操作中心通知中心镜像；已消失的 Android 通知不会保留在 Windows 中。
- 通知标题/正文来自 `dumpsys notification` 的文本字段，富媒体、内联回复、按钮动作不会映射到 Windows 气泡；点击气泡只负责激活应用窗口。
- 通知优先级和免打扰由 Android 端决定；系统包 `android` 的部分通知会被过滤。
- TCG 模拟下轮询较慢（数秒级延迟），属于正常现象。

## 剪贴板集成

- **Windows → Android**：在宿主窗口中按 `Ctrl+V`，宿主读取 Windows 剪贴板文本并发送给 bridge，通过 Android `clipboard` binder 服务（`IClipboard`）写入客户机剪贴板。
- **Android → Windows**：bridge 读取 Android 剪贴板文本（`getPrimaryClip`）通过 TCP 推送 `{"type":"clipboard","text":"..."}`，宿主更新 Windows 剪贴板；宿主会记录最近一次推送的内容，避免循环同步。
- 宿主窗口中的 `Ctrl+C/X/A/Z` 会作为按键事件（含 Ctrl 修饰）发送给 Android 当前焦点应用，用于复制/剪切/全选/撤销；普通字符输入通过 `WM_CHAR` 转 UTF-8 后注入 Android。
- 仅支持纯文本剪贴板；图片/HTML/文件 URI 不会同步。
- Android 10+ 限制后台应用读取剪贴板；bridge 以 shell 身份访问，部分敏感场景可能被系统拦截，此时剪贴板同步会失败但不影响输入。

### 验证剪贴板

1. 在 Windows 记事本复制一段文字，点击 Android 应用输入框，按 `Ctrl+V`，文字应出现在 Android 中。
2. 在 Android 应用（如浏览器地址栏或文本编辑器）中全选复制文本，回到 Windows 粘贴，应得到相同文本。
3. 若不同步，确认只有一个宿主进程在运行、`adb forward --list` 中有 bridge 端口转发，并查看宿主日志与 `adb -s 127.0.0.1:5555 logcat -d | findstr /i treble`。
