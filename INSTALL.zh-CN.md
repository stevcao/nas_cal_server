# NAS Compute 一键安装

此安装包在 Windows 或 Mac 上部署计算 Worker。先在 NAS 上启动计算接口，准备电脑可访问的接口地址（例如 `http://192.168.1.10:8091`）和对应的 Worker 令牌。

1. 将安装包完整解压到固定目录。
2. **Windows 10/11**：双击 `install-windows.cmd`。缺失的 Python、FFmpeg 由 WinGet 安装，需要 Windows 的 Microsoft App Installer。
3. **macOS**：双击 `install-macos.command`，也可在终端进入解压目录后运行 `bash install-macos.command`。缺失的工具由 Homebrew 安装。
4. 根据提示填入 NAS 地址和令牌。安装成功后 Worker 会立即启动，并在当前用户以后登录时自动启动。

Windows 可在首次安装时指定缓存盘：

```powershell
.\install-windows.cmd install --cache-dir "D:\NAS Compute Cache" --cache-gib 128
```

在安装命令后加入 `--allow-offline`，可在 NAS 暂时不可达时先完成配置。重跑安装会复用已有配置；使用 `install --reset-token` 更新令牌。

| 操作 | Windows（PowerShell） | macOS（终端） |
| --- | --- | --- |
| 查看状态 | `.\install-windows.cmd status` | `./install-macos.command status` |
| 停止 Worker | `.\install-windows.cmd stop` | `./install-macos.command stop` |
| 启动 Worker | `.\install-windows.cmd start` | `./install-macos.command start` |

后台日志位于 Windows 的 `%LOCALAPPDATA%\NASCompute\worker.log` 或 macOS 的 `~/Library/Application Support/NASCompute/worker.log`。默认缓存上限为 64 GiB。Windows 已安装 NVIDIA 驱动时，安装程序会试跑 NVDEC，硬解不可用时启用软件解码。OpenCLIP 等模型需要另行提供权重；参数见 `README.md`。
