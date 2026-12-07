@echo off
chcp 65001 >nul
echo 正在升级店小虾 (COTYK) 到 1.1.21，请稍候，窗口会自动关闭...
taskkill /im COTYK.exe >nul 2>&1
msiexec /i "%USERPROFILE%\Downloads\COTYK-1.1.21.msi" /passive /norestart /l* "%USERPROFILE%\Downloads\cotyk121-install.log"
for /f "tokens=*" %%v in ('powershell -NoProfile -Command "(Get-Item \"$env:LOCALAPPDATA\Programs\COTYK\COTYK.exe\" -ErrorAction SilentlyContinue).VersionInfo.ProductVersion"') do set VER=%%v
echo 安装完成，检测到版本: %VER%
del "%~f0"
