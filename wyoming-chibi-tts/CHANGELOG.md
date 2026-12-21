# Changelog

## 0.2.1

- コンテナ `HEALTHCHECK`（Wyoming `describe` 応答確認）を追加
- `SIGTERM` / `SIGINT` 受信時のクリーンシャットダウン対応を追加
- `ENV ORT_DISABLE_TELEMETRY=1` を追加し、主要パッケージの上限バージョンと Git 参照引数を整理
- アドオン用 `icon.png` / `logo.png` を追加

## 0.2.0

- 話速調整オプション（`speed`: 0.5〜2.0）を追加（ネイティブ対応自動検出＋ピッチ維持 WSOLA フォールバック）
- 合成時間ログの追加、`OMP_WAIT_POLICY=PASSIVE` 設定、通信ログ抑制
- バックアップからダウンロード済みモデルとキャッシュを除外（`backup_exclude`）

## 0.1.0

- 初回リリース（simulacra-inc/chibi-tts + chibi-yomi の Wyoming TTS サーバー、カスタム辞書 `/share/chibi-tts/custom_words.tsv` 対応）
