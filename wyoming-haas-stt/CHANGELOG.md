# Changelog

## 0.3.0

- Home Assistant Supervisor WebSocket API（`homeassistant_api: true`）経由で **Assist 公開（Expose）エンティティ名・エイリアス・エリア名** を自動同期する `HaEntitySyncManager` を追加（`sync_ha_entities` / `ha_sync_interval_min` / `ha_sync_max_terms`）。Sudachi でカタカナ読みを自動生成し、再起動なしで `speech.cpp` の `keywords[]` および読み補正へ動的反映（手動辞書優先・キャッシュ・Fail-open 対応）
- `SudachiPostProcessor` に `rapidfuzz` による **5 モーラ以上・編集距離 1・一意一致・助詞境界ガード付き音韻ファジー補正**（`sudachi_fuzzy_fix`）を追加し、完全一致の探索幅も最大 4 形態素へ拡大
- `Dockerfile` の `speech.cpp` ビルドに `-DGGML_NATIVE=ON` を追加し、Raspberry Pi 4（ARMv8.0）での安全ビルドを維持しつつ Raspberry Pi 5 / Home Assistant Green（`asimddp` / `fp16`）や x86_64（AVX2）のネイティブ命令セットを自動活用

## 0.2.0

- `Wyoming Kanaria STT`（v0.5.0）と日本語クレンジングパイプラインを完全同期：`SudachiPy`（`0.7.0`）+ `sudachidict-small`（`20261015`）を導入し、`sudachi_filler`（品詞ベース・フィラー除去）および `sudachi_reading_fix`（読みベース自動補正）を追加
- 外部辞書の参照先を共通ディレクトリ `/share/stt-dic/`（`keywords.txt` / `replace.tsv` / `hotwords.txt`）へ統合（旧 `/share/haas-stt/` への自動フォールバック・新パス配置時の自動切替に対応、話者音声 `speaker.wav` / `speaker.gguf` は `/share/haas-stt/` のまま維持）
- 第 1 層正規化（長音 `ー`・ハイフン `-`・小数点・数値カンマ保護）、第 3 層区切り記号（`=>` / `->` / タブ）、無音クリップの推論スキップを Kanaria と同一ロジックへ統一
- 認識結果・音声長・純粋推論時間（ms）を応答返送後に記録するオプトイン JSONL ロガー（`log_transcripts` / `log_transcripts_max_kb`、1 世代サイズローテーション・Fail-open、出力先 `/share/haas-stt/transcripts.jsonl`）を追加

## 0.1.0

- 初回リリース（Haas-ja-v1.5 GGUF + speech.cpp による Wyoming STT サーバー）
- 量子化選択（`q4_k` / `q5_k` / `q6_k` / `q8_0` / `f16`）、出力スタイル切替（`intended` / `verbatim`）、フォーカスモード自動エンロール対応
- カスタム語彙（`keywords` + `/share/haas-stt/keywords.txt` ホットリロード）および 3 層日本語クレンジング対応
