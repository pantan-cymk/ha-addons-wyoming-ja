# Home Assistant Add-ons: Wyoming Japanese Voice (Kanaria STT / Haas STT / Chibi TTS)

Home Assistant OS（HAOS）上で、**完全ローカル・CPU のみ・低遅延**で日本語音声アシスタント（Assist）を動かすための Wyoming Protocol アドオンリポジトリです。

Raspberry Pi 4（8GB）などの省電力 ARM ボードでも、STT＋TTS 合計で実用的な応答速度を目指して設計しています。

> **English summary:** Local, CPU-only Japanese Speech-to-Text (`Parakeet-Inc/kanaria` v1.0 via `sherpa-onnx` + `SudachiPy`, and `third-intelligence/Haas-ja-v1.5` GGUF via `speech.cpp`) and Text-to-Speech (`simulacra-inc/chibi-tts` + `chibi-yomi`) Wyoming add-ons for Home Assistant OS.

> [!NOTE]
> **ご利用にあたって**
>
> 本リポジトリのアドオンは、自宅の Home Assistant 環境（Raspberry Pi 4 8GB / HAOS）向けに **AI の補助を活用しながら作成・動作確認したもの** を、同じような構成を試したい方向けに参考として公開しています。
>
> 個人用途をベースにしているため、他環境での動作保証・継続的な更新・個別のサポートは行っておりません。ご利用や改変は自己責任にてお願いいたします。
>
> *Note: This is a personal project created with AI assistance and tested only on Raspberry Pi 4 (8GB, HAOS). Provided as-is with no warranty or individual support.*

## 収録アドオン

| アドオン | 役割 | 使用モデル | 主な特徴 |
| :--- | :--- | :--- | :--- |
| **[Wyoming Kanaria STT](./wyoming-kanaria-stt/)** | 日本語音声認識 (STT・高速重視) | [Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria) v1.0 | `sherpa-onnx` による CPU 高速推論、前後無音トリム、`SudachiPy` 品詞フィラー除去・読み/1モーラ音韻ファジー補正、HA 公開エンティティ自動同期、ホットワードブースト、`/share/stt-dic/` 共通辞書・JSONL ログ保存対応 |
| **[Wyoming Haas STT](./wyoming-haas-stt/)** | 日本語音声認識 (STT・高精度/高機能) | [third-intelligence/Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) (GGUF) | `speech.cpp`（ネイティブ ISA 最適化ビルド）経由で動作。モデル内蔵のフィラー・言い直し除去（`intended`）、特定話者フォーカスモード、HA 公開エンティティ自動同期（再起動不要）、Kanaria 共通の `SudachiPy`＋1モーラ音韻ファジー補正・`/share/stt-dic/` 辞書・JSONL ログ保存対応 |
| **[Wyoming Chibi TTS](./wyoming-chibi-tts/)** | 日本語音声合成 (TTS) | [simulacra-inc/chibi-tts](https://huggingface.co/simulacra-inc/chibi-tts) + [chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi) | 24 kHz・超軽量日本語音声合成（話者 `mio` / `yamato`）、話速調整（0.5〜2.0倍）、カスタム読み辞書対応 |

### 実測の目安（Raspberry Pi 4 8GB / aarch64 / CPU のみ）

- **Wyoming Kanaria STT**（`sherpa` / `q8` / `beam` / 2 スレッド / 無音トリム・SudachiPy 有効）：短いコマンドで **約 0.9〜1.3 秒**（長めの発話でも **1.5〜1.8 秒前後**、Sudachi 後処理は 0.3 ms 台）
- **Wyoming Haas STT**（`q4_k` / 2 スレッド / 無音トリム有効）：**約 2.3〜4.0 秒**（Pi 4 ではやや重め。Raspberry Pi 5 や x86-64 ミニ PC 等の環境や、フォーカスモード／言い直し処理を活かしたい用途向け）
- **Wyoming Chibi TTS**（2 スレッド）：短い応答文で **1 秒未満**

### STT アドオンの使い分け目安

| 比較項目 | Wyoming Kanaria STT（`q8`） | Wyoming Haas STT（`q4_k`） |
| :--- | :--- | :--- |
| **応答速度（Pi 4 実測）** | **約 1.0〜1.8 秒** | 約 2.3〜4.0 秒 |
| **初回導入** | 速い（wheel 導入） | コンテナ内で `speech.cpp` をビルド（Pi 4 で 5〜10 分） |
| **モデルサイズ** | 約 280 MB | 約 379 MB |
| **フィラー・言い直し** | 本体吸収 ＋ SudachiPy 品詞除去（言い直し非対応） | **モデル内蔵 `intended` モードで両方に対応** |
| **特定話者フォーカス** | 非対応 | **対応**（`focus_mode`） |
| **向いている環境** | **Pi 4 等で速度最優先の日常コマンド** | **Pi 5 / ミニ PC、または精度・雑音耐性重視** |

## インストール方法（Home Assistant OS）

### ワンクリックでリポジトリを追加

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpantan-cymk%2Fha-addons-wyoming-ja)

### 手動で追加する場合

1. Home Assistant の **「設定」→「アドオン」→「アドオンストア」** を開きます。
2. 右上の **「⋮」→「リポジトリ」** を開きます。
3. このリポジトリの URL（`https://github.com/pantan-cymk/ha-addons-wyoming-ja`）を追加します。
4. ストアに **Wyoming Kanaria STT**、**Wyoming Haas STT**、**Wyoming Chibi TTS** が表示されたら、使いたいアドオンをインストールして起動します。
   - 初回はコンテナのビルド（数分〜10 分程度）と、初回起動時のモデルダウンロード（`/data` にキャッシュ、バックアップからは自動除外）が行われます。
5. 起動後、**「設定」→「デバイスとサービス」** に Wyoming Protocol サービスとして自動検出されるので登録し、**「設定」→「音声アシスタント」** の Assist パイプラインで音声認識／音声合成を選択してください。

各アドオンの詳細なオプションやチューニング方法は、それぞれの `DOCS.md` を参照してください。
- [Wyoming Kanaria STT ドキュメント](./wyoming-kanaria-stt/DOCS.md)
- [Wyoming Haas STT ドキュメント](./wyoming-haas-stt/DOCS.md)
- [Wyoming Chibi TTS ドキュメント](./wyoming-chibi-tts/DOCS.md)

## ポートと既存アドオンとの共存

- `wyoming-kanaria-stt` / `wyoming-haas-stt` はコンテナ内 `10300/tcp`、`wyoming-chibi-tts` はコンテナ内 `10200/tcp` を使用しますが、ホスト側ポートは初期状態で未割り当て（`null`）のため、公式の Whisper / Piper アドオンや Kanaria・Haas 同士を同時に起動して比較運用できます。
- Home Assistant の Supervisor Discovery により自動で検出されます。

## 独立 Docker コンテナでの利用（Orange Pi 5 Plus / Proxmox 等）

HAOS アドオン互換を維持したまま、環境変数＋`docker compose` で独立した Linux ホスト（Orange Pi 5 Plus / Proxmox 9 等）へ展開できるデュアルモードにも対応しています。

- 手順・環境変数・`HA_URL` / `HA_TOKEN`（長期アクセストークン）設定・ポート分離（`10300` / `10301` / `10200`）・共通モジュール同期ルールは **[DOCKER.md](./DOCKER.md)** を参照してください。

## 日本語 Assist の設定例（おまけ）

非 LLM（ルールベース）でタイマー・買い物リスト・アラームなどを日本語で操作するための汎用サンプルと STT 辞書テンプレートを [`examples/`](./examples/) にまとめています。

- **STT 共通辞書サンプル（`/share/stt-dic/`、Docker は `./dic/`）**：[`stt-dic/hotwords.txt`](./examples/stt-dic/hotwords.txt) / [`stt-dic/keywords.txt`](./examples/stt-dic/keywords.txt) / [`stt-dic/replace.tsv`](./examples/stt-dic/replace.tsv)
- **カスタムセンテンス（`custom_sentences/ja/`・全 7 ファイル）**：タイマー、買い物リスト（[`shoppinglist.yaml`](./examples/custom_sentences/ja/shoppinglist.yaml)）、メディア操作、日付・時刻、アナウンス、キャンセル
- **オートメーション（`automations/`・全 4 ファイル）**：Voice Alarms 操作（[`voice_alarms.yaml`](./examples/automations/voice_alarms.yaml)）、天気読み上げ、聞き取り中メディア一時停止、買い物リスト読み上げ
- **スクリプト（`scripts/`）**：おやすみ時アラーム確認（[`sleep_alarm_prompt.yaml`](./examples/scripts/sleep_alarm_prompt.yaml)）

全ファイル一覧や配置先・反映手順は [`examples/README.md`](./examples/README.md) を参照してください。

## ライセンスとクレジット

本リポジトリのアドオン構成ファイルおよびラッパースクリプトは [MIT License](./LICENSE) で公開しています。モデル重み自体は同梱しておらず、初回起動時に各配布元から自動的にダウンロードされます。

各モデル・ライブラリの権利およびライセンスは開発元に帰属します：

- **Kanaria v1.0**: [Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria)（Apache License 2.0）
- **sherpa-onnx**: [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（Apache License 2.0）
- **RapidFuzz**: [rapidfuzz/RapidFuzz](https://github.com/rapidfuzz/RapidFuzz)（MIT License）
- **SudachiPy / SudachiDict**: [WorksApplications/sudachi.rs](https://github.com/WorksApplications/sudachi.rs) / [SudachiDict](https://github.com/WorksApplications/SudachiDict)（Apache License 2.0）
- **Haas-ja-v1.5**: [third-intelligence/Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5)（Apache License 2.0） / GGUF: [sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF)
- **speech.cpp**: [nyosegawa/speech.cpp](https://github.com/nyosegawa/speech.cpp)（MIT License）
- **chibi-tts / chibi-yomi**: [simulacra-inc/chibi-tts](https://huggingface.co/simulacra-inc/chibi-tts) / [simulacra-inc/chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi)（Apache License 2.0）
- **Wyoming Protocol**: [OHF-Voice / Rhasspy](https://github.com/rhasspy/wyoming)（MIT License）
