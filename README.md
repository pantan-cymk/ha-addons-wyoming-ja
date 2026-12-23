# Home Assistant Japanese Wyoming STT Add-ons

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpantan-cymk%2Fha-addons-wyoming-ja)

Home Assistant Assist 向けの**完全ローカル・CPU 動作**に最適化した日本語 Wyoming Protocol 音声認識（STT）アドオン集と、非 LLM（ルールベース）Assist 用の設定サンプル集です。

Raspberry Pi 4 などの省電力ボードでも実用的な応答速度と日本語コマンド認識率を両立することを目的にチューニングしています。

---

## 収録アドオン一覧

| アドオン | バージョン | ベースモデル / ランタイム | 主な特徴 | 対応アーキテクチャ |
| :--- | :--- | :--- | :--- | :--- |
| **[Wyoming Kanaria STT](./wyoming-kanaria-stt/)** | `0.4.0` | `Parakeet-Inc/kanaria` v1.0 / `sherpa-onnx` + `SudachiPy` | **超高速（Pi 4 で 1〜2 秒）**。ホットワードブースト、SudachiPy 品詞フィラー除去・読み一致補正、`replace.tsv` 自動リロード対応 | `amd64` / `aarch64` |
| **[Wyoming Haas STT](./wyoming-haas-stt/)** | `0.1.0` | `third-intelligence/Haas-ja-v1.5` (GGUF) / `speech.cpp` | **高精度・文脈処理に強い**。モデル内蔵のフィラー／言い直し除去（`intended`）、特定話者のみ拾うフォーカスモード対応 | `amd64` / `aarch64` |

※2 つのアドオンはポート衝突なく共存できるため、Assist パイプラインで切り替えながら比較できます。

---

## どちらを選ぶべきか（Raspberry Pi 4 実測目安）

同じ Raspberry Pi 4（`aarch64`・`threads: 2`）上で、Echo などの音声サテライトから 3〜5 秒の日本語コマンドを投げた際の実測比較です。

| 比較項目 | Wyoming Kanaria STT（`q8`） | Wyoming Haas STT（`q4_k`） |
| :--- | :--- | :--- |
| **応答速度（Pi 4 実測）** | **約 1.0〜1.8 秒**（Sudachi 後処理 0.3 ms 台） | 約 2.3〜4.0 秒（`threads: 4` は競合で遅延増あり） |
| **初回導入の手間** | 速い（バイナリ wheel 導入） | コンテナ内で `speech.cpp` をビルド（Pi 4 で 5〜10 分） |
| **モデルサイズ** | 約 280 MB（`q8`） | 約 379 MB（`q4_k`） |
| **フィラー除去** | 優秀（Kanaria 本体の吸収 ＋ SudachiPy 品詞除去） | **非常に優秀**（モデル側 `intended` モード） |
| **言い直しの処理** | 非対応 | **対応**（`intended` モード） |
| **雑音下・話者限定** | 標準 | **フォーカスモード対応**（登録話者の声に集中） |
| **カスタム語彙・補正** | `hotwords.txt`（要再起動）＋ Sudachi 読み一致 ＋ `replace.tsv`（即時反映） | `keywords.txt`（即時反映）＋ `replace.tsv`（即時反映） |
| **向いている環境** | **Raspberry Pi 4 等で応答速度を最優先したい場合** | **Raspberry Pi 5 / x86-64 ミニ PC 等、または精度・フォーカスモード重視の場合** |

---

## 導入手順

1. 上部の **「ADD REPOSITORY」** ボタンを押すか、Home Assistant の **「設定」→「アドオン」→「アドオンストア」→ 右上「⋮」→「リポジトリ」** から以下の URL を追加します。
   ```text
   [https://github.com/pantan-cymk/ha-addons-wyoming-ja](https://github.com/pantan-cymk/ha-addons-wyoming-ja)
   ```
2. ストア一覧から **Wyoming Kanaria STT** または **Wyoming Haas STT** をインストールして **「起動」** します。
   - 初回起動時に Hugging Face からモデルが自動ダウンロードされます（バックアップ対象からは自動除外済み）。
3. ログに `Ready on tcp://0.0.0.0:10300` と表示されたら、**「設定」→「デバイスとサービス」** で自動検出された **Wyoming Protocol** を登録します。
4. **「設定」→「音声アシスタント」** から Assist パイプラインの音声認識エンジンに `kanaria`（または `haas`）を選択します。

各アドオンのオプション詳細・チューニング方法はそれぞれの `DOCS.md` を参照してください。
- [Wyoming Kanaria STT ドキュメント](./wyoming-kanaria-stt/DOCS.md)
- [Wyoming Haas STT ドキュメント](./wyoming-haas-stt/DOCS.md)

---

## 日本語 Assist・辞書サンプル集（`examples/`）

非 LLM（ルールベース）の日本語 Assist を日常使いしやすくするための汎用設定ファイルを **[`examples/`](./examples/)** にまとめています。

- **STT 辞書サンプル**
  - [`examples/kanaria-stt/hotwords.txt`](./examples/kanaria-stt/hotwords.txt)：タイマー・買い物リスト・操作語の定番ブースト語彙
  - [`examples/kanaria-stt/replace.tsv`](./examples/kanaria-stt/replace.tsv)：汎用的な誤認識補正（再起動なしで自動リロード）
  - [`examples/haas-stt/keywords.txt`](./examples/haas-stt/keywords.txt)：Haas 用カスタム語彙サンプル
- **Home Assistant 会話・オートメーションサンプル**
  - [`examples/custom_sentences/ja/shoppinglist.yaml`](./examples/custom_sentences/ja/shoppinglist.yaml)：買い物リストの追加・完了・削除用カスタムセンテンス
  - [`examples/automations/voice_alarms.yaml`](./examples/automations/voice_alarms.yaml)：Voice Alarms 統合の日本語音声操作（セット・停止・解除・スヌーズ・確認）
  - [`examples/scripts/sleep_alarm_prompt.yaml`](./examples/scripts/sleep_alarm_prompt.yaml)：`assist_satellite.ask_question` を使ったおやすみ時のアラーム確認スクリプト

配置先や反映手順の詳細は [`examples/README.md`](./examples/README.md) を参照してください。

---

## 謝辞・ライセンス

本リポジトリの各アドオンは、以下のオープンソースモデル・ライブラリを利用しています。各モデル・ソフトウェアの利用条件は配布元のライセンスに従ってください。

- **[Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria)**（Apache-2.0）
- **[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)**（Apache-2.0）
- **[SudachiPy](https://github.com/WorksApplications/sudachi.rs)** / **[SudachiDict](https://github.com/WorksApplications/SudachiDict)**（Apache-2.0）
- **[third-intelligence/Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5)**（Apache-2.0） / **[sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF)**
- **[speech.cpp](https://github.com/nyosegawa/speech.cpp)**（MIT）
- **[Wyoming Protocol](https://github.com/rhasspy/wyoming)**（MIT）