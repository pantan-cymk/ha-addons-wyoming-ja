# Examples（日本語 Assist・辞書サンプル集）

Home Assistant の非 LLM（ルールベース）日本語 Assist を、`Wyoming Kanaria STT` / `Wyoming Haas STT` と組み合わせて快適に使うための汎用設定サンプルです。

## ファイル一覧と配置先

STT 用辞書は `Wyoming Kanaria STT`（v0.5.0+）と `Wyoming Haas STT`（v0.2.0+）の両方で共有できる **`/share/stt-dic/`** への配置を推奨しています（旧 `/share/kanaria-stt/`・`/share/haas-stt/` からの自動フォールバックにも対応）。

| ファイル | HAOS 上の配置先 | 反映に必要な操作 | 用途 |
| :--- | :--- | :--- | :--- |
| `stt-dic/hotwords.txt` | `/share/stt-dic/hotwords.txt` | Kanaria 再起動（読み補正は自動反映） | Kanaria デコード時ブースト＋両アドオン共通の Sudachi 読み一致補正用定番語彙 |
| `stt-dic/keywords.txt` | `/share/stt-dic/keywords.txt` | **再起動不要**（自動反映） | Haas-ja-v1.5 用カスタム語彙（`表記=読み1,読み2`）＋両アドオン共通の Sudachi 読み一致補正 |
| `stt-dic/replace.tsv` | `/share/stt-dic/replace.tsv` | **再起動不要**（自動反映） | Kanaria / Haas 共通の汎用誤認識補正（タイマー・買い物リスト・メディア操作） |
| `custom_sentences/ja/shoppinglist.yaml` | `/config/custom_sentences/ja/shoppinglist.yaml` | HA 再起動 / 会話再読み込み | 買い物リスト（既定名「買い物リスト」）の追加・完了・削除 |
| `automations/voice_alarms.yaml` | オートメーション YAML 編集画面へ貼り付け | 保存のみ | [Voice Alarms](https://github.com/custom-components/) 統合の日本語音声操作（セット・停止・解除・スヌーズ・確認） |
| `scripts/sleep_alarm_prompt.yaml` | スクリプト YAML 編集画面へ貼り付け（ID: `script.sleep_alarm_prompt`） | 保存のみ | おやすみ時等に `assist_satellite.ask_question` でアラーム設定を音声確認 |

## 使い方のヒント

- **`shoppinglist.yaml` の前提**
  - Home Assistant の `todo.shopping_list` の公開名が既定の **「買い物リスト」**（必要に応じてエイリアスに「ショッピングリスト」を追加）であることを前提にしています。
  - エンティティ名が異なる場合は、`slots: name: "買い物リスト"` をご自身のリスト名へ書き換えてください。
- **`sleep_alarm_prompt.yaml` の呼び出し方**
  - 既存の「おやすみ」会話オートメーションの末尾から、`script.turn_on` で非同期起動してください（会話応答と発話が衝突しないよう、`wait_template` でサテライトが `idle` に戻るのを待ってから質問します）。
