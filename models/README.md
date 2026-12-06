# models/

Whisper モデル（CTranslate2 形式）を置くフォルダです。中身は git 管理外です。

```
models/
  faster-whisper-large-v3-turbo/
    config.json
    model.bin
    preprocessor_config.json
    tokenizer.json
    vocabulary.json
```

`python scripts/download_model.py` でここにダウンロードされます（ネット接続が必要なのはこの 1 回だけ）。
