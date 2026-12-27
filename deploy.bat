@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   MT5 价格追踪 - 一键部署 / 更新
echo   直接回车 = 在线检查更新（仓库已公开，免登录免 token）
echo   把新版 ZIP 拖到本 bat 上 = 用本地 ZIP 更新
echo   安装 MT5 日历脚本 = 命令行运行：deploy.bat --mt5-calendar
echo ============================================================
where py >nul 2>nul
if errorlevel 1 goto trypython
py deploy.py %*
goto end
:trypython
python deploy.py %*
:end
echo.
pause
