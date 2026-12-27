# Changelog

## 0.6.0

- Home Assistant Supervisor WebSocket API（`homeassistant_api: true`）経由で **Assist 公開（Expose）エンティティ名・エイリアス・エリア名** を自動同期する `HaEntitySyncManager` を追加（`sync_ha_entities` / `ha_sync_interval_min` / `ha_sync_max_terms` / `ha_sync_hotwords_score`、`/data/ha_entities_cache.json` キャッシュ・コールドブート自動リトライ・Fail-open 対応）
- `SudachiPostProcessor` に `rapidfuzz` による **5 モーラ以上・編集距離 1・一意一致・助詞境界ガード付き音韻ファジー補正**（`sudachi_fuzzy_fix`）を追加し、完全一致の探索幅も最大 4 形態素へ拡大（例：`湾岸電池`→`マンガン電池`、`ヒーリングライト`→`シーリングライト`、`音量`→`完了` 等の短語誤爆は 5 モーラ下限で遮断）
- 前後無音パディング `PAD_SILENCE_MS` を Parapper / `speech.cpp` 検証推奨値の **320 ms**（+ 10 ms フェード）へ更新
- `Dockerfile` で `onnxruntime>=1.23.0,<1.25` に上限固定し、`official` バックエンド＋x86_64（Intel N100 / AMD 等）における ORT 1.25.0+ の動的 INT8 MatMul 性能退行を予防

## 0.5.0

- 外部辞書の参照先を `Wyoming Haas STT` と共通の `/share/stt-dic/`（`hotwords.txt` / `replace.tsv` / `keywords.txt`）へ統合（旧 `/share/kanaria-stt/` への自動フォールバック・新パス配置時の自動切替に対応）
- `sudachi_reading_fix` で `keywords.txt`（`表記=読み1,読み2` 形式）の明示的な読みも併用参照できるよう拡張
- 認識結果・音声長・推論時間（ms）を応答返送後に記録するオプトイン JSONL ロガー（`log_transcripts` / `log_transcripts_max_kb`、1 世代サイズローテーション・Fail-open、出力先 `/share/kanaria-stt/transcripts.jsonl`）を追加
- `strip_leading_fillers` の既定値を `false` に変更（SudachiPy による品詞フィラー除去を標準とし、補助ルールは任意有効化へ）

## 0.4.0

- `SudachiPy`（`0.7.0`）+ `sudachidict-small`（`20261015`）を組み込み、品詞ベースのフィラー除去（`sudachi_filler`：文頭・文中対応、「おっと」「あの電気」等の誤削除防止）を追加
- `/share/kanaria-stt/hotwords.txt` のカタカナ読み完全一致による軽量自動補正（`sudachi_reading_fix`：例 `大麻`→`タイマー`、`人官`→`人感`）を追加
- `/share/kanaria-stt/replace.tsv` の自動ホットリロードに対応（再起動なしで反映）
- 既定 `leading_fillers` の `"おっ"` / `"あっ"` を読点条件付き（`"おっ、"` / `"あっ、"`）へ修正

## 0.3.1

- コンテナ `HEALTHCHECK`（Wyoming `describe` 応答確認）を追加
- `SIGTERM` / `SIGINT` 受信時のクリーンシャットダウン対応を追加
- `ENV ORT_DISABLE_TELEMETRY=1` を追加し、主要パッケージの上限バージョンおよび公式サンプルの `v1.0` リビジョンを固定
- アドオン用 `icon.png` / `logo.png` を追加

## 0.3.0

- STT 後処理の日本語クレンジング機能を追加（第 1 層: NFKC・句読点/スペース正規化、第 2 層: 語頭フィラー除去、第 3 層: 置換辞書 YAML リストおよび `/share/kanaria-stt/replace.tsv`）
- 置換が発生した場合に `raw -> clean` をログ出力するように改善
- バックアップからダウンロード済みモデルとキャッシュを除外（`backup_exclude`）

## 0.2.0

- C++ ネイティブの `sherpa-onnx` バックエンドを追加（公式 Python バックエンドへの自動フォールバック付き）
- 発話前後の適応的無音トリム＋フェード・パディング処理（`trim_silence`）を追加
- `/share/kanaria-stt/hotwords.txt` によるホットワードブースト対応（`backend: sherpa` + `search: beam`）
- `OMP_WAIT_POLICY=PASSIVE` の設定と通信ログの抑制

## 0.1.0

- 初回リリース（Parakeet-Inc/kanaria v1.0 の Wyoming STT サーバー）
