# Windows 软件远程安装 SOP（免管理员 / %LOCALAPPDATA% 方案）

- 适用场景：从 Mac 通过 ssh/tailnet 向 Windows 机器远程安装软件；目标用户非管理员。
- 结论先行：**不要用 NSIS 安装包的 /S 静默安装**（远程会话必挂死），用 7z 解包后整目录拷贝。
- 脚本入口：`scripts/win_install_app.sh`，参数化封装全流程。
- 记录日期：2026-11-15（北京时间）

## 前提

- Mac 到目标机 `ssh -o BatchMode=yes` 免密可达（tailnet 别名或 IP）。
- 免管理员方案：安装到 `%LOCALAPPDATA%\Programs\<应用名>`，无需提权。
- 需管理员方案（装 Program Files 等）：计划任务提权（`schtasks` + `/RL HIGHEST`）——但 NSIS /S 同样会在该会话挂死，仍须走解包拷贝；仅当软件确需系统级注册（驱动/服务）才考虑。
- Windows 10+ 自带 bsdtar，可直接 `tar xzf`。
- NSIS 包 `bsdtar` 解不开，Mac 端必须用 7z：`7z x 安装包.exe -y -o 解包目录`。

## 快速执行（脚本）

```bash
bash scripts/win_install_app.sh <HOST别名或IP> <Windows用户名> <本地解包目录或tar.gz> <显示名> [APP_DIR_NAME]
# 例：
bash scripts/win_install_app.sh 100.107.27.96 xinso /tmp/bambu-x "Bambu Studio"
```

## 手工步骤（脚本做的事）

1. 连通检查：`ssh -o BatchMode=yes -o ConnectTimeout=5 user@host "echo ok"`。
2. Mac 端打包：`tar czf /tmp/app.tar.gz -C /tmp/解包目录 .`。
3. 上传：`scp /tmp/app.tar.gz user@host:Downloads/`（目标机 /tmp 不可写，必须用 Downloads；520MB 级需数分钟，失败先查目标机已传大小再决定续传/重传）。
4. 目标机解压：`ssh user@host "mkdir -p '/c/Users/<user>/AppData/Local/Programs/<应用名>' && tar xzf '/c/Users/<user>/Downloads/win_install_app.tar.gz' -C '<该目录>'"`（1-3 分钟）。
5. 验证：exe 与主 DLL 存在（如 bambu-studio.exe 约 160KB 启动桩 + BambuStudio.dll + resources/，正常）。
6. 桌面快捷方式：PowerShell **必须写成 .ps1 文件 scp 过去再 `-File` 执行**，TargetPath 指向安装目录内 exe；执行与验证拆成两次独立 ssh 调用。
7. 清理：删两端临时文件（Mac /tmp 与目标机 Downloads）。

## 已踩坑（勿再踩）

1. **NSIS /S 远程挂死**：无论直接 ssh 会话还是计划任务提权会话，`安装包.exe /S` 都会挂住不退出。可靠路径 = 7z 解包 → 整目录拷贝。
2. **ssh 多层引号碎裂**：`ssh host "powershell -Command New-Object ...CreateShortcut(\"...\")"` 多层转义必碎。复杂 PowerShell 一律写本地 .ps1 → scp → `powershell -NoProfile -ExecutionPolicy Bypass -File` 执行。
3. **Windows OpenSSH scp 目标 /tmp 不可写**：`scp file user@host:/tmp/` 报 `dest open "/tmp/": Failure`。临时文件（tar.gz/.ps1）一律传到 `~/Downloads`。
4. **cmd 把 `;` 拼进参数**：`ssh host "powershell -File a.ps1; if exist ..."` 中 cmd 会把 `;if exist ...` 当作 -File 参数的一部分，报"文件名缺 .ps1 扩展名"。powershell 执行与结果验证必须拆成两次独立 ssh 调用。

## 相关资源

- beelink-ts（零刻 SER7，100.x）：已手工装 Bambu Studio v02.09.01.70，同路径方案已验证。
- x1（ThinkPad P52s，100.107.27.96，用户 xinso）：本 SOP 首次落地机。
- Mac 端安装包：`~/Downloads/Bambu_Studio_win-v02.09.01.70.exe`（456MB，7z 解包后约 520MB）。

## 验收与回滚

- 验收：安装目录内 exe 可列出大小/版本；桌面 .lnk 存在。
- 回滚/卸载：删除 `%LOCALAPPDATA%\Programs\<应用名>` 整目录 + 桌面 .lnk 即完全卸载，无注册表残留（解包式安装不写注册表）。
