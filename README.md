# Home Assistant Add-ons: Wyoming Japanese Voice (Kanaria STT / Chibi TTS)

Home Assistant OS（HAOS）上で、**完全ローカル・CPU のみ・低遅延**で日本語音声アシスタント（Assist）を動かすための Wyoming Protocol アドオンリポジトリです。

Raspberry Pi 4（8GB）などの省電力 ARM ボードでも、STT＋TTS 合計で実用的な応答速度を目指して設計しています。

> **English summary:** Lightweight, CPU-only Japanese Speech-to-Text (`Parakeet-Inc/kanaria` v1.0 via `sherpa-onnx`) and Text-to-Speech (`simulacra-inc/chibi-tts` + `chibi-yomi`) Wyoming add-ons for Home Assistant OS.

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
| **[Wyoming Kanaria STT](./wyoming-kanaria-stt/)** | 日本語音声認識 (STT) | [Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria) v1.0 | `sherpa-onnx` による CPU 高速推論、前後無音トリム、句読点・語頭フィラー除去、置換辞書、ホットワードブースト対応 |
| **[Wyoming Chibi TTS](./wyoming-chibi-tts/)** | 日本語音声合成 (TTS) | [simulacra-inc/chibi-tts](https://huggingface.co/simulacra-inc/chibi-tts) + [chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi) | 24 kHz・超軽量日本語音声合成（話者 `mio` / `yamato`）、話速調整（0.5〜2.0倍）、カスタム読み辞書対応 |

### 実測の目安（Raspberry Pi 4 8GB / aarch64 / CPU のみ）

- **Wyoming Kanaria STT**（`sherpa` / `q8` / `beam` / 2 スレッド / 無音トリム有効）：短いコマンドで **約 0.9〜1.3 秒**
- **Wyoming Chibi TTS**（2 スレッド）：短い応答文で **1 秒未満**

## インストール方法（Home Assistant OS）

### ワンクリックでリポジトリを追加

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpantan-cymk%2Fha-addons-wyoming-ja)

### 手動で追加する場合

1. Home Assistant の **「設定」→「アドオン」→「アドオンストア」** を開きます。
2. 右上の **「⋮」→「リポジトリ」** を開きます。
3. このリポジトリの URL（`https://github.com/pantan-cymk/ha-addons-wyoming-ja`）を追加します。
4. ストアに **Wyoming Kanaria STT** と **Wyoming Chibi TTS** が表示されたら、それぞれインストールして起動します。
   - 初回はコンテナのビルド（数分）と、初回起動時のモデルダウンロード（`/data` にキャッシュ）が行われます。
5. 起動後、**「設定」→「デバイスとサービス」** に Wyoming Protocol サービスとして自動検出されるので登録し、**「設定」→「音声アシスタント」** の Assist パイプラインで音声認識／音声合成を選択してください。

## ポートと既存アドオンとの共存

- `wyoming-kanaria-stt` はコンテナ内 `10300/tcp`、`wyoming-chibi-tts` はコンテナ内 `10200/tcp` を使用しますが、ホスト側ポートは初期状態で未割り当て（`null`）のため、公式の Whisper / Piper アドオンと同時に起動して比較運用できます。
- Home Assistant の Supervisor Discovery により自動で検出されます。

## 日本語 Assist の設定例（おまけ）

非 LLM（ルールベース）で時刻・タイマー・メディア・買い物リスト・天気・アラームなどを日本語で操作するための参考設定（`custom_sentences/ja/` および会話オートメーション）を [`examples/`](./examples/) にまとめています。

## ライセンスとクレジット

本リポジトリのアドオン構成ファイルおよびラッパースクリプトは [MIT License](./LICENSE) で公開しています。モデル重み自体は同梱しておらず、初回起動時に各配布元から自動的にダウンロードされます。

各モデル・ライブラリの権利およびライセンスは開発元に帰属します：

- **Kanaria v1.0**: [Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria)（Apache License 2.0）
- **chibi-tts / chibi-yomi**: [simulacra-inc/chibi-tts](https://github.com/simulacra-inc/chibi-tts) / [simulacra-inc/chibi-yomi](https://github.com/simulacra-inc/chibi-yomi)（Apache License 2.0）
- **sherpa-onnx**: [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（Apache License 2.0）
- **Wyoming Protocol**: [OHF-Voice / Rhasspy](https://github.com/rhasspy/wyoming)（MIT License）
