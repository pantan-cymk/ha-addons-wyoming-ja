# Wyoming Haas STT (Home Assistant Add-on)

[Third Intelligence Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5)（GGUF 版）を [speech.cpp](https://github.com/nyosegawa/speech.cpp) 経由で動かす日本語 Wyoming STT アドオンです（`SudachiPy` 品詞フィラー除去・読みベース補正・共通辞書 `/share/stt-dic/`・JSONL ログ保存対応）。

詳細な設定方法・フォーカスモード・カスタム語彙の使い方は [DOCS.md](./DOCS.md) を参照してください。

独立 Docker コンテナで利用する場合は [DOCKER.md](../DOCKER.md) を参照してください。
