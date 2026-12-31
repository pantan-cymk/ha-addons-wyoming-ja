# Changelog

## 0.3.0
- **`chibi-yomi-words 3` カスタム辞書 ＆ ホットリロード対応**：漢字・3 文字以下の略語（`JR` / `IC` / `AI` 等）・アクセント核（`'`）の登録に対応し、ヘッダ有無どちらも受理。不正行は警告スキップし、`/share/chibi-tts/custom_words.tsv`（Docker では `/dic/custom_words.tsv`）の変更を再起動不要で自動反映。
- **TTS 外科的テキスト前処理（`preprocess_text`）**：Markdown・URL・絵文字の安全な除去、負数（`-0.3度` → `マイナス0.3度`）・HA センサー単位（`℃` / `%` / `hPa` / `kWh` / `W` 等）・時刻（`HH:MM`）の正規化を追加。
- **文単位ストリーミング合成（`stream_sentences` / `sentence_pause_ms`）**：長文応答の初回発声遅延（TTFA）を大幅短縮。
- **韻律パラメータ開放 ＆ 話者動的検出**：`pitch_range` / `pitch_shift` オプションを追加し、モデル設定（`model.config.voices`）から利用可能な話者一覧を動的取得。
- **永続 JSONL 発話ログ（`log_utterances` / `log_utterances_max_kb` / `log_readings`）**：コンテナ再起動後も残る 1 世代ローテーション付き JSONL ログ（`utterances.jsonl` / `chibi-utterances.jsonl`）および `Reading.tokens` 出力に対応。

## 0.2.1
- 独立 Docker コンテナとのデュアルモード対応、話速（`speed`）調整、`NothingToSay` 無音フォールバック修正、上流コミット固定および `HF_HOME` 明示。
