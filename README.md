# yapper — 完全オフラインの疑似ストリーミング音声入力（Windows）

ホットキーを押している間だけ録音し、**話の切れ目ごとに**認識したテキストを表示・入力します。
話し終わるのを待たずに文字が出てくる「疑似ストリーミング」動作です。入力のしかたは 2 通りから選べます。

- **ポップアップ方式（既定）**: 話している間は、入力欄（文字カーソル）のそばに出る小さなポップアップに
  認識した文章が順に表示され、キーを離すと全文がまとめて入力欄に入ります。入る前なら Esc で取り消せます
- **直接入力方式**（`output.mode: direct`）: 文節が確定するたびに、入力欄へ直接入力していきます

共通の特長:
- 音声認識は **ローカルの faster-whisper**（既定モデル: large-v3-turbo）。クラウド API は使いません
- 無音検出（Silero VAD）で発話を区切り、確定した文節から順に認識
- 入力はクリップボード経由の貼り付け（Ctrl+V）。**貼り付け後に元のクリップボードの内容を復元**
- **ネットワーク通信を一切行わない**（モデルは事前に配置したものだけを使う。さらに Python レベルで外部通信を遮断）
- 設定画面などの GUI は無し。タスクトレイのアイコンで状態（待機／録音中／認識中）を表示
- 管理者権限は不要

> フェーズ2（ローカル LLM による整形・ユーザー辞書）は設計のみです → [docs/phase2-design.md](docs/phase2-design.md)

---

## 動作環境

- Windows 10 / 11（64bit）
- Python 3.11 以上（3.12 で確認を推奨）
- マイク
- 推奨: NVIDIA GPU（CUDA 対応、VRAM 4GB 以上）。GPU が無い場合は CPU で動きますが、
  large-v3-turbo は遅くなります（「既知の制限」参照）

## セットアップ

### かんたんセットアップ

リポジトリを取得したら、`scripts\setup.bat` をダブルクリックするだけで、下の 1〜4（仮想環境・パッケージ・
GPU 用パッケージ（NVIDIA の GPU があれば）・モデルのダウンロード・動作チェック）をまとめて行います。
PowerShell の「スクリプトの実行が無効」の設定にも影響されません。

```powershell
cd $HOME
git clone https://github.com/hide-1925/yapper.git
cd yapper
.\scripts\setup.bat
```

手順を一つずつ実行したい場合は以下のとおりです。PowerShell で、リポジトリを置きたいフォルダ
（例: `cd $HOME`。`C:\WINDOWS\System32` にはフォルダを作れません）に移動してから実行します。

### 1. 取得と仮想環境

```powershell
git clone https://github.com/hide-1925/yapper.git
cd yapper
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

`Activate.ps1` の実行が拒否される場合は、そのウィンドウだけ
`Set-ExecutionPolicy -Scope Process RemoteSigned` を実行してから再度有効化してください。

### 2. GPU を使う場合（NVIDIA のみ・任意）

```powershell
pip install -r requirements-gpu.txt
```

cuBLAS / cuDNN を pip で入れます（CUDA Toolkit の別途インストールは不要。NVIDIA のドライバは最新に）。
yapper は起動時にこれらの DLL を自動で見つけます。GPU で読み込めない場合は自動で CPU に切り替わり、
ログに理由が出ます。

### 3. モデルの配置（ネット接続が必要なのはここだけ）

```powershell
python scripts\download_model.py
```

`models\faster-whisper-large-v3-turbo\` に約 1.6GB のモデルが保存されます。
別のモデルは `python scripts\download_model.py small` のように指定します（`config.yaml` の `asr.model` も合わせて変更）。

**ネットに繋がない PC で使う場合**: 繋がる PC で上のコマンドを実行し、できた `models\` フォルダを丸ごとコピーします。
手動で入れる場合は Hugging Face の `mobiuslabsgmbh/faster-whisper-large-v3-turbo` から
`config.json`, `model.bin`, `preprocessor_config.json`, `tokenizer.json`, `vocabulary.json` を
`models\faster-whisper-large-v3-turbo\` に置いてください。

### 4. 診断

```powershell
python -m yapper check
```

モデルの読み込み（GPU / CPU のどちらで動くか）、VAD、マイクの試し録り（3 秒）と認識を確認します。
入力デバイスを確認・指定したい場合は `python -m yapper devices` で一覧を出し、`config.yaml` の `audio.device` に番号か名前の一部を書きます。

## 起動

| 方法 | 内容 |
|---|---|
| `scripts\start_yapper.bat` をダブルクリック | コンソール無しでタスクトレイに常駐（普段使い） |
| `scripts\start_yapper_console.bat` | コンソールにログを出しながら起動（動作確認・トラブル時） |
| `python -m yapper` | 現在のコンソールから起動（タスクトレイあり） |
| `python -m yapper run --dry-run --no-tray` | 貼り付けせず、認識結果をコンソールに表示するだけ |

起動直後はモデル読み込みのため数秒〜十数秒かかります（トレイアイコンが青 → 灰色になれば準備完了）。

**Windows の起動時に自動で起動する**: `Win+R` → `shell:startup` で開いたフォルダに、
`scripts\start_yapper.bat` のショートカットを置きます。

**終了**: トレイアイコンを右クリック →「終了」。

## 使い方

1. 文字を入力したい場所（ブラウザの入力欄、Word、メモ帳など）をクリックしてカーソルを置く
2. **Ctrl + Win を押している間**に話す（押した瞬間に短い音が鳴り、カーソルのそばにポップアップが出ます）
3. 話の切れ目（既定 0.5 秒の無音）ごとに、認識した文章がポップアップに足されていく
4. キーを離すと、最後の部分の認識を待ってから、**全文がまとめて入力欄に入り**、ポップアップが消える
5. 入力される前に **Esc** を押すと取り消し（何も入力されません）

ポップアップは入力欄からフォーカスを奪わず、マウス操作も素通しします。文字カーソルの位置が分からない
アプリでは、マウスポインタの下に出ます（`popup.position: mouse` で常にマウスの下）。

直接入力方式（`output.mode: direct`）では 3 の時点で入力欄に直接入っていきます（ポップアップも Esc 取り消しも無し）。

トレイアイコンの色: 灰 = 待機中 / 赤 = 録音中 / 橙 = 認識中 / 青 = 起動中 / 黒に斜線 = エラー（マウスを乗せるとツールチップに状態と詳細）

ちょっとしたコツ:
- 押してから 0.3 秒以内に別のキーを押すと「Windows のショートカット（Ctrl+Win+D など）を押そうとした」と見なして録音を取り消します
- 0.25 秒未満の短い押下は無視します
- 区切りを細かく（速く）したいときは `vad.min_silence_ms` を 300〜400 に、まとめて精度を上げたいときは 700〜800 にします

## 設定（config.yaml）

主な項目。すべての項目と説明は [config.yaml](config.yaml) のコメントを参照してください。変更後は再起動が必要です。

| 項目 | 既定 | 説明 |
|---|---|---|
| `hotkey.combo` | `ctrl+win` | 押している間だけ録音するキー。例: `ctrl+alt+space`, `f13`, `right_alt`, `vk:0x87` |
| `output.mode` | `popup` | `popup`（ポップアップに表示し、離したらまとめて入力）/ `direct`（文節ごとに直接入力） |
| `popup.position` | `caret` | `caret`（文字カーソルの下。取れなければマウスの下）/ `mouse` |
| `popup.font_size` / `popup.max_width` | `12` / `560` | ポップアップの文字の大きさ（pt）と最大幅 |
| `asr.model` | `large-v3-turbo` | モデル名（`models\faster-whisper-<名前>`）またはモデルフォルダのパス |
| `asr.device` | `auto` | `auto`（GPU があれば GPU）/ `cuda` / `cpu` |
| `asr.language` | `ja` | 認識言語（固定） |
| `asr.beam_size` | `5` | CPU で遅い場合は 1〜2 に下げると速くなる |
| `vad.min_silence_ms` | `500` | この長さ黙ったら文節を確定して入力 |
| `vad.soft_max_segment_seconds` | `8` | 文節がこの秒数を超えたら、`soft_min_silence_ms`（0.25 秒）の短い間でも区切る |
| `vad.max_segment_seconds` | `20` | 黙らずに話し続けても、この秒数で区切る |
| `output.paste_shortcut` | `ctrl+v` | 端末などで Ctrl+V が効かないときは `shift+insert` |
| `output.restore_delay_ms` | `500` | 貼り付けからクリップボード復元までの待ち。元の内容が貼られてしまう場合は増やす |
| `feedback.sounds` | `true` | 開始・終了音（トレイのメニューからも切り替え可） |
| `logging.log_transcripts` | `true` | 認識した本文をログに残すか |
| `network_guard` | `true` | Python からの外部通信を遮断する安全装置 |

## オフライン動作について

- 認識モデル（Whisper）と VAD（Silero、faster-whisper に同梱）はローカルのファイルだけを使い、
  `local_files_only=True` と `HF_HUB_OFFLINE=1` でダウンロードを禁止しています
- `network_guard: true`（既定）では、起動時に Python の socket に関所を設け、ループバック（127.0.0.1）以外への
  接続・名前解決をすべてエラーにします。万一どこかのライブラリが通信しようとしてもその前に止まり、ログに記録されます
- 一時的にクリップボードへ入れたテキストには「クリップボード履歴・クラウド同期に載せない」印を付けています
  （Windows のクリップボード同期機能による外部送信も起きないように）
- ネットワークに接続するのは `scripts\download_model.py`（モデルの取得）だけです

## ログ

`logs\yapper.log`（5MB × 4 世代でローテーション）。トレイのメニュー「ログフォルダを開く」でも開けます。
各文節について、音声の長さ・区切り方・待ち時間・認識時間（RTF）・認識結果、貼り付けまでの遅延を記録します。

```
文節 s3#1 音声=2.37s 区切り=silence 待ち=0.00s 認識=0.42s (RTF 0.18) 「明日の会議の資料を送ります。」
貼り付け 15 文字（区切り確定から s3#1:0.47s）
録音 s3 完了: 文節=3 文字=33 発話=6.1s 認識合計=1.3s 離してから完了まで=0.61s
```

## 動作確認用のコマンド

```powershell
# 音声ファイルをマイクの代わりに実時間で流し、どのタイミングで何が確定するかを表示
python -m yapper simulate 録音.wav
python -m yapper simulate 録音.wav --fast --json result.json   # 実時間を待たない / 結果を JSON 保存

# テスト
pip install -r requirements-dev.txt
python -m pytest
python scripts\make_test_audio.py test_audio   # テスト用の日本語音声を合成（オフライン）
```

## 既知の制限

- **管理者権限で動いているウィンドウ**（タスクマネージャー、管理者として実行したアプリ等）には入力できず、
  そのウィンドウにフォーカスがある間はホットキーも効きません（Windows の UIPI による制限。yapper を管理者として
  起動すれば回避できますが、通常は不要です）
- ポップアップの位置は、Windows の文字カーソル情報かアクセシビリティ情報から取ります。どちらも出していない
  アプリ（一部のゲーム、独自描画のエディタ等）ではマウスポインタの下に出ます。フルスクリーンのゲームの上には
  表示されないことがあります
- ポップアップ方式では、全文が入るのはキーを離して最後の文節の認識が終わってからです（話している途中の文章は
  ポップアップで確認できます）。入力欄に順に入っていくほうがよければ `output.mode: direct` にしてください
- 入力は貼り付け方式です。Ctrl+V が貼り付けにならないアプリ（一部のターミナル、Vim 等）では
  `output.paste_shortcut` を `shift+insert` などに変えてください
- **クリップボードの復元は「貼り付けキーを送ってから一定時間（既定 500ms）後」に行います。** 貼り付け先が
  それより遅れてクリップボードを読むと、認識結果ではなく **元のクリップボードの内容が貼られます**（パスワード等を
  コピーしていた場合は特に注意）。非常に重いアプリ、リモートデスクトップ・Citrix・仮想マシンのウィンドウでは
  起こりやすいので、`restore_delay_ms` を 1000 以上にするか `restore_clipboard: false` にしてください。
  待ちの間に次の文節が確定した場合は、復元せずに続けて貼り付けます
- 元のクリップボードのうち、テキスト・HTML・RTF・ファイル一覧などは復元します。画像は「画像だけ」をコピーして
  いた場合に復元します。テキストと画像の両方を含むコピー（Excel のセル範囲、Word の文章など）では、退避に
  時間がかかるのを避けるため画像形式は復元しません。また、Excel のコピー範囲の点線枠は消え、「切り取り」は
  「コピー」として戻ります。GDI ハンドル形式や OLE の内部形式も復元しません
- 文節ごとに独立して認識するため、文節が短すぎると精度が下がります。同じ録音の直前の文をヒントとして渡して
  表記の一貫性を補っています。同音異義語の誤変換（例: 一次回答 → 一時回答）はフェーズ2の整形レイヤーで対処予定です
- **CPU のみの場合の速度**: 検証環境（4 コアの仮想 CPU）では large-v3-turbo が 1 文節あたり約 5 秒かかり、
  話す速さに追いつきませんでした（話し終えてから 7〜12 秒遅れで入力完了）。同環境で small モデルなら
  1 文節 1.5〜3 秒で、話し終えてから 1〜2 秒で完了します。GPU があれば large-v3-turbo でも 1 文節 0.5 秒未満の想定です。
  CPU のみの PC では `asr.model: small` か `asr.beam_size: 1` を試してください
- 黙らずに話し続けた場合は 8 秒を超えたところの短い間、なければ 20 秒で区切るため、その位置の単語が
  分断されて誤認識することがあります
- 押した直後の音声が欠ける場合は `audio.keep_stream_open: true`（マイクを常時開いておき、押す直前 0.3 秒も使う）を
  試してください。この場合、Windows のマイク使用中表示が常に点灯します
- IME で変換中（未確定の文字がある状態）に入力すると、未確定文字との順序が崩れることがあります。確定してから話してください
- 押しっぱなしのまま画面ロック（Win+L）や UAC の画面に切り替わってキーの解放を取りこぼした場合は、
  ウォッチドッグが 0.5 秒程度で録音を終了させます（上限 `hotkey.max_record_seconds`）。ロック解除後に
  取りこぼしたキーが「押されたまま」と誤認されないよう、録音開始時にも Windows のキー状態と照合します
- PowerToys や AutoHotkey でキーを割り当てている場合（例: CapsLock → Ctrl）、割り当て後のキーとして
  ホットキーに使えます
- GPU 用の DLL（cuBLAS / cuDNN）が見つからない場合は、落ちるのを避けるため CUDA を試さずに CPU で動きます
  （ログに不足している DLL 名が出ます）

## 構成

```
yapper/
  cli.py          コマンド（run / simulate / check / devices）
  app.py          常駐アプリ本体と録音制御（ホットキー → 録音 → 認識 → 貼り付け）
  hotkey.py       ホットキー定義の解析と押下判定、低レベルキーボードフック（pynput）
  audio.py        マイク入力（sounddevice）、16kHz へのストリーミング・リサンプラ
  vad.py          Silero VAD のストリーミング実行（faster-whisper 同梱の ONNX を使用）
  segmenter.py    VAD の結果から文節を切り出す状態機械（疑似ストリーミングの中核）
  transcriber.py  faster-whisper（GPU/CPU 自動選択、モデルのローカル解決、定型文フィルタ）
  pipeline.py     VAD スレッド・認識スレッドとセッション管理
  inserter.py     クリップボード退避 → 貼り付け → 復元
  popup.py        ポップアップ方式の制御（表示内容の管理、離したらまとめて入力、Esc 取り消し、配置計算）
  textproc.py     後処理の差し込み口（フェーズ2用）
  offline.py      オフライン強制（環境変数と通信遮断）
  tray.py / feedback.py / logutil.py / config.py
  win32/keys.py       SendInput によるキー送出（押下中の修飾キーの扱い）
  win32/clipboard.py  Win32 API でのクリップボード全形式の退避・復元
  win32/popup_window.py  フォーカスを奪わないポップアップウィンドウ
  win32/caret.py      入力中の文字カーソル位置の取得（GetGUIThreadInfo / MSAA）
scripts/          モデル取得、起動用バッチ、テスト音声の合成
docs/             フェーズ2の設計、動作確認の結果
tests/            pytest
```

### 録音中に貼り付けるための工夫（直接入力方式）

直接入力方式では、録音中（ユーザーが Ctrl+Win を押したまま）に貼り付けます。そのため、そのまま Ctrl+V を送ると Win+Ctrl+V（Windows 11 では
音声出力の設定が開く）になってしまいます。yapper は 1 回の `SendInput` の中で
「マスクキー → 押されている修飾キーを離す → Ctrl+V → まだ押されている修飾キーを押し直す → マスクキー」
の順にキーを送ります。マスクキー（未割り当ての仮想キー 0xE8）は、Win/Alt を離したときにスタートメニューや
メニューバーが開くのを防ぐためのものです（AutoHotkey と同じ手法）。自分で送ったキーはキーボードフックで
無視するので、ホットキーの判定は乱れません。
