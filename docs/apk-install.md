# 安装 APK

实例必须先启动并完成开机（`sys.boot_completed=1`、ADB 状态为 `device`）。即点即用包把 Python 换成 `runtime\python\python.exe` 执行即可。

## 方法一：使用 treble.py 安装（推荐）

```powershell
runtime\python\python.exe treble.py install aosp12 C:\path\to\app.apk
```

成功时会输出 `Success`；失败时返回非零退出码并打印 `adb install` 的错误信息。

安装前可先确认实例在线：

```powershell
runtime\python\python.exe treble.py devices
runtime\python\python.exe treble.py shell aosp12 getprop sys.boot_completed
```

## 方法二：直接使用内置 ADB

```powershell
tools\android-sdk\platform-tools\adb.exe -s 127.0.0.1:5555 install -r C:\path\to\app.apk
```

常用参数：

- `-r`：覆盖安装保留数据
- `-d`：允许降级安装
- `-g`：授予应用清单中声明的全部运行时权限
- `-t`：允许安装 test-only 包

覆盖安装失败时可先卸载：

```powershell
runtime\python\python.exe treble.py uninstall aosp12 com.example.app
# 或保留数据卸载（需 adb shell pm uninstall -k）
```

## 推送文件到 Android

```powershell
# 默认推到 /sdcard/Download/<文件名>
runtime\python\python.exe treble.py push aosp12 D:\files\demo.txt

# 指定目标路径
runtime\python\python.exe treble.py push aosp12 D:\files\demo.txt /sdcard/Download/renamed.txt
```

## 启动已安装应用

```powershell
runtime\python\python.exe treble.py shell aosp12 monkey -p com.example.app -c android.intent.category.LAUNCHER 1
```

或者启动后在原生宿主窗口中点击桌面/最近任务里的应用图标。

## 常见失败原因

| 现象 | 原因与处理 |
| --- | --- |
| `no devices/emulators found` 或 `device offline` | 实例未启动、仍在开机、或 ADB 未连接。等待开机完成，运行 `treble.py devices` 确认状态为 `device`。 |
| `INSTALL_FAILED_NO_MATCHING_ABIS` | APK 不含 `arm64-v8a` 原生库（仅 x86/x86_64 或 32 位专用）。WSATreble 只支持 ARM64，请换用 arm64 版本 APK。 |
| `INSTALL_FAILED_INSUFFICIENT_STORAGE` | 实例磁盘空间不足。userdata 是动态 VHD，默认虚拟容量 6GiB；清理应用或重建实例（`treble.py delete` 后重新创建会重新生成 userdata）。 |
| `INSTALL_PARSE_FAILED_NO_CERTIFICATES` / `INSTALL_PARSE_FAILED_INCONSISTENT_CERTIFICATES` | APK 签名损坏或与已安装版本签名不一致，先卸载旧版再装。 |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | 已安装同包名不同签名应用，先 `treble.py uninstall <实例> <包名>`。 |
| `INSTALL_FAILED_TEST_ONLY` | APK 标记为 test-only，在命令中加 `-t`（直接调用 adb）。 |
| 应用安装成功但闪退 | 检查 `treble.py logcat <实例> --lines 300`；若应用依赖 Google Play 服务、TEE/硬件 keystore、x86 原生库或高版本 Android API，则无法在纯 AOSP Android 12L + 关闭 TEE 的环境中运行。 |

## 后台进程与多窗口

- 安装并启动应用后，宿主窗口宿主通常会在几秒到数十秒内（TCG 模拟较慢）为应用任务创建独立窗口。
- 若窗口未出现，在托盘图标右键选择“显示活动应用”，或等待当前任务切换；也可以使用 `treble.py window <实例>` 重新连接宿主。
- 应用关闭按钮会结束对应 Android 任务（相当于从最近任务移除）。
