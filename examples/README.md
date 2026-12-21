# 日本語 Assist 設定例（カスタムセンテンス・オートメーション）

`Wyoming Kanaria STT` + `Wyoming Chibi TTS` の組み合わせで、非 LLM（ルールベース）の日本語 Assist を実用的に動かすための参考設定集です。

Kanaria STT のクレンジング機能（`normalize_text: true` / 句読点除去）および日本語特有の話し言葉の揺れを想定して組んでいます。

> [!NOTE]
> 個人環境で動作確認した設定を汎用化・匿名化した参考例です。Home Assistant のバージョンや導入している統合によって、エンティティ ID や動作を適宜調整してご利用ください。

---

## 1. カスタムセンテンス（`custom_sentences/ja/`）

Home Assistant 標準インテントの日本語表現を拡充する YAML です。特定のエンティティ ID に依存しないため、そのまま導入できます。

### 収録ファイル

| ファイル | 対応機能 | 主な発話例 |
| :--- | :--- | :--- |
| `time.yaml` | 現在時刻（`HassGetCurrentTime`） | 「今何時」「現在時刻を教えて」 |
| `date.yaml` | 今日の日付・曜日（`HassGetCurrentDate`） | 「今日は何月何日」「何曜日だっけ」 |
| `nevermind.yaml` | キャンセル（`HassNevermind`） | 「なんでもない」「やっぱりいいや」「間違えた」 |
| `timers.yaml` | タイマー開始・キャンセル・残り/経過時間確認 | 「3分半のタイマー」「タイマーをキャンセル」「残り時間教えて」 |
| `media.yaml` | 再生・一時停止・曲送り・音量調整 | 「一時停止して」「次の曲」「音量50パーセント」「ちょっと大きくして」 |
| `broadcast.yaml` | 一斉アナウンス（`HassBroadcast`） | 「ごはんできたよとアナウンスして」 |
| `shoppinglist.yaml` | To-do / ショッピングリスト追加・完了・削除 | 「ショッピングリストに牛乳を追加して」「牛乳を完了にして」 |

### 導入手順

1. Home Assistant の `/config/custom_sentences/ja/` フォルダを作成し、使いたい YAML ファイルをコピーします（Samba / File Editor / SSH 等）。
2. **「開発者ツール」→「YAML」** から **「Conversation」** をリロードします（または Home Assistant を再起動）。
3. **「開発者ツール」→「Assist」** で実際に文言を入力して、意図したインテントにマッチするか確認してください。

---

## 2. 会話トリガー・連携オートメーション（`automations/`）

標準インテントだけではカバーしにくい処理や、音声操作を快適にするオートメーション集です。

### 収録ファイルと要書き換え箇所

| ファイル | 内容 | 環境依存・書き換えポイント |
| :--- | :--- | :--- |
| `shopping_list_read.yaml` | ショッピングリストの未完了項目を読み上げ | 既定は `todo.shopping_list`（別リストを使う場合のみ置換） |
| `weather_report.yaml` | 現在・今日/明日/明後日・〇時間後・12時間以内の雨/傘チェック（朝は2地点まとめ読み上げ対応） | **要書き換え**: `weather.forecast_home` / `weather.forecast_office` を自分の天気エンティティ ID に変更 |
| `voice_alarms.yaml` | HACS「Voice Alarms」のセット・停止・キャンセル・スヌーズ・一覧読み上げ（漢数字・午前/午後・曜日繰り返し対応） | **要前提**: HACS カスタム統合 `voice_alarms` が必要（エンティティ ID の書き換えは基本不要） |
| `media_pause_while_listening.yaml` | 音声聞き取り中（`listening`）に再生中メディアを自動一時停止＆ミュートし、応答後に自動再開（「一時停止して」等の指示時は再開しない） | **要書き換え**: `assist_satellite.your_satellite_1` / `2` を自分のサテライト ID に変更。除外したいプレイヤーがあれば `exclude_players` に追加 |

### 導入手順

1. Home Assistant の **「設定」→「オートメーションとシーン」→「オートメーションを作成」→「新しいオートメーションを作成」** を開きます。
2. 右上の **「⋮」→「YAMLで編集」** を選び、各 YAML ファイルの内容を貼り付けます。
3. ファイル先頭のコメントに従って、環境依存のエンティティ ID をご自身の環境に合わせて書き換えて保存してください。
