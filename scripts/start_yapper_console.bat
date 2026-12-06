@echo off
rem yapper をコンソール付きで起動する（ログを見ながら動作確認したいとき）。
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m yapper run --no-tray %*
) else (
  python -m yapper run --no-tray %*
)
pause
