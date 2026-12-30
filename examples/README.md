# Examples（日本語 Assist・辞書サンプル集）

Home Assistant の非 LLM（ルールベース）日本語 Assist を、`Wyoming Kanaria STT` / `Wyoming Haas STT` と組み合わせて快適に使うための汎用設定サンプルです。

## ファイル一覧と配置先

STT 用辞書は `Wyoming Kanaria STT`（v0.5.0+）と `Wyoming Haas STT`（v0.2.0+）の両方で共有できる **`/share/stt-dic/`** への配置を推奨しています（旧 `/share/kanaria-stt/`・`/share/haas-stt/` からの自動フォールバックにも対応）。

> 独立 Docker コンテナで利用する場合は、`stt-dic/` のファイルをホスト側 `./dic/`（コンテナ内 `/dic:ro`）へ配置してください。手順は [`../DOCKER.md`](../DOCKER.md) を参照してください。

| ファイル | HAOS 上の配置先 | 反映に必要な操作 | 用途 |
| :--- | :--- | :--- | :--- |
| [`stt-dic/hotwords.txt`](./stt-dic/hotwords.txt) | `/share/stt-dic/hotwords.txt` | Kanaria 再起動（読み/ファジー補正は自動反映） | Kanaria デコード時ブースト＋両アドオン共通の Sudachi 読み/ファジー補正用定番語彙 |
| [`stt-dic/keywords.txt`](./stt-dic/keywords.txt) | `/share/stt-dic/keywords.txt` | **再起動不要**（自動反映） | Haas-ja-v1.5 用カスタム語彙（`表記=読み1,読み2`）＋両アドオン共通の Sudachi 読み/ファジー補正 |
| [`stt-dic/replace.tsv`](./stt-dic/replace.tsv) | `/share/stt-dic/replace.tsv` | **再起動不要**（自動反映） | Kanaria / Haas 共通の汎用誤認識補正（タイマー・買い物リスト・メディア操作） |
| [`custom_sentences/ja/broadcast.yaml`](./custom_sentences/ja/broadcast.yaml) | `/config/custom_sentences/ja/broadcast.yaml` | HA 再起動 / 会話再読み込み | 一斉アナウンス（`HassBroadcast`） |
| [`custom_sentences/ja/date.yaml`](./custom_sentences/ja/date.yaml) | `/config/custom_sentences/ja/date.yaml` | HA 再起動 / 会話再読み込み | 今日の日付・曜日の確認（`HassGetCurrentDate`） |
| [`custom_sentences/ja/media.yaml`](./custom_sentences/ja/media.yaml) | `/config/custom_sentences/ja/media.yaml` | HA 再起動 / 会話再読み込み | メディア操作（一時停止・再開・次の曲・前の曲・音量調整） |
| [`custom_sentences/ja/nevermind.yaml`](./custom_sentences/ja/nevermind.yaml) | `/config/custom_sentences/ja/nevermind.yaml` | HA 再起動 / 会話再読み込み | 発話のキャンセル（`HassNevermind`） |
| [`custom_sentences/ja/shoppinglist.yaml`](./custom_sentences/ja/shoppinglist.yaml) | `/config/custom_sentences/ja/shoppinglist.yaml` | HA 再起動 / 会話再読み込み | 買い物リスト（既定名「買い物リスト」）の追加・完了・削除 |
| [`custom_sentences/ja/time.yaml`](./custom_sentences/ja/time.yaml) | `/config/custom_sentences/ja/time.yaml` | HA 再起動 / 会話再読み込み | 現在時刻の確認（`HassGetCurrentTime`） |
| [`custom_sentences/ja/timers.yaml`](./custom_sentences/ja/timers.yaml) | `/config/custom_sentences/ja/timers.yaml` | HA 再起動 / 会話再読み込み | タイマー操作（開始・一時停止・再開・キャンセル・残り/経過時間確認） |
| [`automations/media_pause_while_listening.yaml`](./automations/media_pause_while_listening.yaml) | オートメーション YAML 編集画面へ貼り付け | 保存のみ | 聞き取り中（`listening`）に再生中メディアを一時停止・ミュートし、応答後に自動再開（要 `assist_satellite.*` 等書き換え） |
| [`automations/shopping_list_read.yaml`](./automations/shopping_list_read.yaml) | オートメーション YAML 編集画面へ貼り付け | 保存のみ | To-do リスト（既定 `todo.shopping_list`）の未完了項目を音声で読み上げ |
| [`automations/voice_alarms.yaml`](./automations/voice_alarms.yaml) | オートメーション YAML 編集画面へ貼り付け | 保存のみ | [Voice Alarms](https://github.com/Gamer92000/hass_alarm) 統合の日本語音声操作（セット・停止・解除・スヌーズ・確認） |
| [`automations/weather_report.yaml`](./automations/weather_report.yaml) | オートメーション YAML 編集画面へ貼り付け | 保存のみ | 自宅・職場（2 地点対応）の天気・雨/傘チェック・〇時間後の予報を読み上げ（要 `weather.*` 書き換え） |
| [`scripts/sleep_alarm_prompt.yaml`](./scripts/sleep_alarm_prompt.yaml) | スクリプト YAML 編集画面へ貼り付け（ID: `script.sleep_alarm_prompt`） | 保存のみ | おやすみ時等に `assist_satellite.ask_question` でアラーム設定を音声確認 |

> **旧パス向けサンプルについて:** `kanaria-stt/`（`hotwords.txt` / `replace.tsv`）および `haas-stt/`（`keywords.txt`）は旧バージョン構成向けの後方互換サンプルです（一部 `stt-dic/` と差分があります）。新規導入では **`stt-dic/`** のファイルを使用してください。

## 使い方のヒント

- **`shoppinglist.yaml` の前提**
  - Home Assistant の `todo.shopping_list` の公開名が既定の **「買い物リスト」**（必要に応じてエイリアスに「ショッピングリスト」を追加）であることを前提にしています。
  - エンティティ名が異なる場合は、`slots: name: "買い物リスト"` をご自身のリスト名へ書き換えてください。
- **`sleep_alarm_prompt.yaml` の呼び出し方**
  - 既存の「おやすみ」会話オートメーションの末尾から、`script.turn_on` で非同期起動してください（会話応答と発話が衝突しないよう、`wait_template` でサテライトが `idle` に戻るのを待ってから質問します）。
