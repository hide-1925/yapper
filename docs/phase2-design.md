# フェーズ2 設計: 整形レイヤーとユーザー辞書

状態: 設計のみ（実装は次回の指示待ち）。フェーズ1のコードには差し込み口
（`yapper/textproc.py` の `TextProcessor` / `ProcessContext` と `postprocess` 設定セクション）だけを用意してある。

## 1. 目的と前提

- 確定した文節ごとに、フィラー除去・句読点付与・文脈による誤変換修正を行う。
- 固有名詞・専門用語は、ユーザー辞書（読み → 表記）で表記をそろえる。
- フェーズ1と同じく **完全オフライン**。LLM は llama.cpp でローカル実行する。
- 疑似ストリーミングの体感を壊さない。目標は「文節が確定してから貼り付けまで」の
  増分を GPU で 0.5 秒前後、悪くても 1 秒台に抑える。
- 整形に失敗しても入力は止めない（生の認識結果をそのまま入れる）。

## 2. パイプライン上の位置

```
VAD スレッド ─▶ 認識スレッド ─▶ 整形スレッド（新設） ─▶ 貼り付けスレッド
                  │                   │
                  │  ①辞書置換（決定的） │  ②LLM 整形 → ③辞書で表記を再確認 → ④安全確認
                  └─ hotwords/プロンプトで辞書語を Whisper に事前ヒント
```

- 整形は **別スレッド** にする。文節 n を LLM が整形している間に、文節 n+1 の認識を進められる
  （パイプライン並列）。各段は 1 スレッドなので順序は保たれる。
- `ProcessContext.previous_text` には **整形後** の直前テキスト（最大 200 文字程度）を渡す。
- 処理器は `TextProcessor` プロトコル（`process(text, ctx) -> str`）に合わせる。
  例外は `run_processors` が握りつぶし、元の文字列で続行する（フェーズ1で実装済み）。

## 3. LLM 実行方式

| 方式 | 長所 | 短所 |
|---|---|---|
| **A. llama.cpp の `llama-server.exe` を子プロセスで起動（推奨）** | 公式の Windows 用ビルド（CUDA 版あり）をそのまま使える。ビルド不要。LLM が落ちても本体は落ちない。モデル差し替えが容易 | HTTP（ループバック）経由のオーバーヘッド数 ms |
| B. llama-cpp-python をプロセス内で使う | 依存が Python で完結 | Windows + CUDA のビルド/ホイール入手が面倒。クラッシュが本体を巻き込む |

方式 A の詳細:
- 起動時に `llama-server.exe --host 127.0.0.1 --port <空きポート> -m <gguf> -ngl 99 -c 2048 --no-webui` を起動し、
  `/health` が OK になるまで待つ（トレイは「起動中」表示）。終了時に子プロセスを終了させる。
- 呼び出しは `/v1/chat/completions`（temperature 0、max_tokens は入力文字数×1.5 程度、stop にコードフェンス等）。
- 通信先は 127.0.0.1 のみ。既存のオフラインガードはループバックを許可しているのでそのまま使える。
  起動引数で `--host 127.0.0.1` を強制し、外部から接続できないようにする。
- 実行ファイルとモデルは `tools/llama.cpp/`, `models/llm/` に置く（git 管理外）。ダウンロードは
  `scripts/download_model.py` を拡張して、ネット接続できる時に 1 回だけ行う。

### モデル候補

| モデル (GGUF Q4_K_M) | サイズ | 想定用途 |
|---|---|---|
| Qwen2.5-3B-Instruct | 約 2.0 GB | GPU 既定。日本語の整形として最低限の品質 |
| Qwen2.5-7B-Instruct | 約 4.7 GB | VRAM 8GB 以上なら品質優先で |
| Qwen2.5-1.5B-Instruct | 約 1.0 GB | CPU のみの環境 |
| Qwen3 系 Instruct（非 thinking 版） | — | 使う場合は thinking を必ず無効化（遅延が増えるため） |

VRAM 目安: Whisper large-v3-turbo (float16) 約 1.6GB + Qwen2.5-3B Q4 約 2.5GB（KV 含む）→ 6GB の GPU で同居可。

## 4. 整形の安全策（LLM の暴走対策）

LLM の出力は次のいずれかに当たれば **捨てて生の認識結果を使う**:
1. タイムアウト（既定 2000ms。設定可）
2. 改行・前置き（「清書：」など）・引用符で囲まれている → 除去しても残る場合
3. 長さの比が 0.5〜1.5 倍の範囲外（フィラー除去で短くなる分は許容）
4. ひらがな/カタカナ/漢字/英数字を正規化した上での文字一致率が閾値（例 0.6）未満
   ＝内容が大きく変わっている（要約・言い換え・創作の疑い）

採否と処理時間はログに残す（`log_transcripts` が true なら前後の文も）。

## 5. ユーザー辞書

`dictionary.yaml`（パスは `postprocess.dictionary_file`）:

```yaml
terms:
  - surface: CTranslate2          # 入力したい表記
    variants: [シートランスレート2, C トランスレート 2]   # 誤認識されがちな表記（そのまま置換）
    reading: しーとらんすれーとつー  # 読み（LLM と Whisper へのヒント用）
  - surface: 宮嶋
    variants: [宮島, 宮じま]
    mode: llm_only                # 地名の「宮島」もあり得るので機械的置換はせず、LLM に文脈判断させる
  - surface: yapper
    reading: やっぱー
```

辞書は 3 か所で効かせる:
1. **認識前**: faster-whisper の `hotwords`（または `initial_prompt` の先頭）に表記を並べ、
   Whisper にその語を出しやすくさせる。プロンプトは 224 トークン上限なので、語数が多い場合は
   直近で使われた語を優先して詰める。
2. **認識直後（決定的置換）**: `variants` → `surface` を最長一致で置換（`mode: always` の語のみ）。
   LLM を使わない設定でも辞書だけは効く。
3. **LLM 整形**: プロンプトの「用語集」に `読み → 表記` を差し込む。整形後にもう一度 2 を適用して表記を確定する。

辞書ファイルは更新時刻を見て自動再読込（アプリ再起動不要）。

## 6. プロンプトの外部化

- 既定は `prompts/format_ja.txt`（草案を同梱済み）。`[system]` / `[user]` の 2 セクションと、
  差し込み変数 `{glossary}` `{context}` `{text}` を持つ。`#` 行はコメント。
- 更新時刻を見て自動再読込。読み込み失敗時は直前の正常なプロンプトを使い続ける。
- 用途別に複数用意して設定で切り替えられるようにする（例: `format_ja_business.txt` で常に敬体）。

## 7. 設定案（config.yaml に追加）

```yaml
postprocess:
  enabled: true
  dictionary_file: dictionary.yaml
  formatter:
    enabled: true
    server_exe: tools/llama.cpp/llama-server.exe
    model: models/llm/qwen2.5-3b-instruct-q4_k_m.gguf
    gpu_layers: 99            # CPU のみなら 0
    ctx_size: 2048
    prompt_file: prompts/format_ja.txt
    timeout_ms: 2000
    context_chars: 200
    min_similarity: 0.6
    length_ratio: [0.5, 1.5]
  # LLM を使わない軽量整形（フィラーの正規表現除去など）。CPU のみの環境向け
  rule_based_fillers: true
```

## 8. 文節境界の扱い

**ポップアップ方式（既定）の場合**: 入力欄に入れるのはキーを離して全文の認識が終わった後なので、
整形は「話している間は文節ごとに軽く（ポップアップ表示用）」「離した後に全文をまとめて 1 回（入力用）」の
2 段構えにできる。全文をまとめて整形すれば、文節をまたぐ句読点や言い直しの修正もできる。
入力までの待ちが LLM の処理時間ぶん増えるので、ポップアップに「整形中…」を出し、時間切れなら生の全文を入れる。

以下は直接入力方式（`output.mode: direct`）の場合:

- 文節は無音で区切っているため、文の途中（「まず、」など）で切れることがある。
  整形は文節単位で独立に行い、句点は「言い切りの形で終わっている場合のみ付ける」よう指示する。
- 既に貼り付けた文を後から書き換えることはしない（貼り付け先アプリの状態を壊すリスクが高いため）。
  文をまたぐ修正が必要なケースは、将来「確定前の文節を 1 つだけ保留して、次の文節と合わせて整形する」
  モード（遅延は増える）を検討する。

## 9. 評価方法

- `python -m yapper simulate <wav> --json out.json` に整形前後の文と各段の処理時間を出力する項目を追加し、
  正解テキストとの文字誤り率（CER）、句読点の一致、遅延（p50 / p95）を比較する。
- 評価セット: `scripts/make_test_audio.py` の合成音声＋本人の実録音（フィラーを含む自然な話し方）。

## 10. 実装手順（次回）

1. `textproc.py` に `UserDictionary`（決定的置換・再読込）を実装、テスト追加
2. `transcriber.py` に辞書語の hotwords 連携
3. `llm_server.py`（llama-server の起動・死活監視・停止）と `LlmFormatter`（プロンプト・安全策）
4. `pipeline.py` に整形スレッドを追加（順序保証のテスト）
5. 設定・README 更新、合成音声＋実録音での評価
