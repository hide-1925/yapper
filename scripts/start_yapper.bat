@echo off
rem yapper をコンソール無しで起動する（タスクトレイに常駐）。
rem スタートアップに登録するには、このファイルのショートカットを
rem  Win+R → shell:startup で開くフォルダに置く。
cd /d "%~dp0.."
if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" -m yapper
) else (
  start "" pythonw -m yapper
)
