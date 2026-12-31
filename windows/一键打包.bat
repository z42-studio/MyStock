@echo off
REM ============================================================
REM  MyStock Windows 绿色版一键打包入口
REM  直接双击运行：自动下载嵌入式 Python -> 装精简依赖 -> 瘦身 -> 拷代码 -> 压缩
REM  命令行增量更新代码（复用已有 python\）：windows\一键打包.bat -SkipPython
REM ============================================================
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_bundle.ps1" %*
echo.
pause
endlocal
