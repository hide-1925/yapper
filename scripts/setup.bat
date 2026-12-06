@echo off
setlocal
rem yapper の初回セットアップをまとめて行う。
rem   仮想環境の作成 / 必要なパッケージ / GPU 用パッケージ / モデルのダウンロード / 動作チェック
rem エクスプローラーからダブルクリックで実行できる。何度実行しても問題ない。
cd /d "%~dp0.."

if exist ".venv\Scripts\python.exe" goto venv_ok
echo [1/4] Python の仮想環境を作成しています...
for %%V in (3.12 3.11 3.13) do (
  py -%%V -c "import sys" >nul 2>&1 && (
    py -%%V -m venv .venv
    goto venv_made
  )
)
:venv_made
if not exist ".venv\Scripts\python.exe" (
  echo Python 3.11 から 3.13 のいずれかが見つかりません。
  echo   winget install -e --id Python.Python.3.12
  echo で入れてから、もう一度実行してください。
  goto fail
)
:venv_ok
set "PY=.venv\Scripts\python.exe"

echo [2/4] 必要なパッケージを入れています。数分かかります...
"%PY%" -m pip install --upgrade pip || goto fail
"%PY%" -m pip install -r requirements.txt || goto fail
where nvidia-smi >nul 2>&1 && (
  echo NVIDIA の GPU が見つかったので、GPU 用のパッケージも入れます...
  "%PY%" -m pip install -r requirements-gpu.txt || goto fail
)

echo [3/4] 音声認識モデルを確認しています...
if exist "models\faster-whisper-large-v3-turbo\model.bin" (
  echo モデルは配置済みです。
) else (
  echo モデルをダウンロードします。約 1.6GB あります...
  "%PY%" scripts\download_model.py || goto fail
)

echo.
echo [4/4] 動作チェック。マイクで 3 秒録音するので、何か話してください。
"%PY%" -m yapper check
echo.
echo セットアップが終わりました。
echo   ログを見ながら起動: scripts\start_yapper_console.bat
echo   普段の起動:         scripts\start_yapper.bat
pause
exit /b 0

:fail
echo.
echo エラーで止まりました。上に出ているメッセージを確認してください。
pause
exit /b 1
