@echo off
REM ============================================================
REM  MyStock Windows 绿色版一键打包入口
REM  直接双击运行：自动检测 dist\MyStock\python 是否就绪，已有则复用，没有则自动下载安装并瘦身
REM  需要强制重装依赖时：windows\一键打包.bat -RebuildPython
REM ============================================================
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_bundle.ps1" %*
echo.
pause
endlocal
