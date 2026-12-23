# Home Assistant Add-on: Wyoming Haas STT

Third Intelligence の日本語音声認識モデル **[Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5)**（Apache-2.0）の GGUF 量子化版（[sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF)）を、C++ 推論ランタイム **[speech.cpp](https://github.com/nyosegawa/speech.cpp)**（MIT）経由で Home Assistant の Wyoming STT サーバーとして動かすアドオンです。

`Wyoming Kanaria STT` や公式 `Whisper` アドオンとポート衝突せずに共存できるため、Assist パイプラインで切り替えながら精度・応答速度・フィラー除去・フォーカスモードを比較できます。

> **ハードウェア別の速度目安:**
> モデル規模が約 6.3 億パラメータのため、Raspberry Pi 4（`q4_k` / `threads: 2`）では 1 発話あたり **2.5〜4.0 秒前後** かかります（`threads: 4` にすると他コンテナと競合して遅延が増える場合があります）。Pi 4 で応答速度を最優先する場合は `Wyoming Kanaria STT`、Raspberry Pi 5 や x86-64 ミニ PC 等でフィラー処理・言い直し・フォーカスモードを活かしたい場合は本アドオンが向いています。

## 初期セットアップ

1. アドオンをインストールします。
   - 初回インストール時にコンテナ内で `speech.cpp` を対象 CPU（`aarch64` / `amd64`）向けにネイティブビルドするため、Raspberry Pi 4 では 5〜10 分ほどかかります。
2. 起動すると初回のみ選択した量子化モデル（既定 `q4_k` で約 379 MB）が `/data/models/` へ自動ダウンロードされます（バックアップ対象からは自動除外されます）。
3. ログに `Ready on tcp://0.0.0.0:10300` と表示されたら、**「設定」→「デバイスとサービス」** で自動検出された **Wyoming Protocol**（`haas`）を登録し、Assist パイプラインで音声認識に選択します。

## 主なオプション

- **`quantization`**（既定: `q4_k`）
  - `q4_k`（約 379 MB・軽量推奨）／ `q5_k`（約 455 MB）／ `q6_k`（約 536 MB）／ `q8_0`（約 684 MB）／ `f16`（約 1.26 GB）。
- **`transcript_mode`**（既定: `intended`）
  - `intended`: フィラー（「えーと」「あのー」等）や言い直しをモデル側で自動除去した意図表記を出力します。
  - `verbatim`: 発話どおりの逐語表記を出力します。
- **`threads`**（既定: `2`）
  - CPU 推論スレッド数。4 コア機（Pi 4 等）では `2` が安定しやすい傾向があります。
- **`trim_silence`**（既定: `true`）
  - 発話前後の余分な無音をカットしてから推論し、応答時間を短縮します。
- **`focus_mode`**（既定: `false`）
  - 特定話者の声だけに絞って認識する Haas-ja-v1.5 のフォーカスモードを有効にします。
  - 使い方：自分の声だけを静かな環境で 10〜20 秒録音した 16 kHz モノラル WAV ファイルを `/share/haas-stt/speaker.wav`（または作成済み `.gguf` を `/share/haas-stt/speaker.gguf`）に配置し、`focus_mode: true` にしてアドオンを再起動してください（初回起動時に voiceprint を自動生成します）。
- **`keywords`**（既定: `[]`） / **`/share/haas-stt/keywords.txt`**
  - Haas ネイティブのカスタム語彙を `"表記=読み1,読み2"` 形式で指定します。
  - `/share/haas-stt/keywords.txt` は**アドオン再起動なしで自動リロード**されます。

```text
# /share/haas-stt/keywords.txt の記述例
タイマー=タイマー,タイマ
ショッピングリスト=ショッピングリスト
```

- **日本語クレンジング（後処理）**
  - `normalize_text`（既定: `true`）：NFKC 正規化・句読点除去・日本語周辺スペース整理。Haas 本来の句読点付き出力を見たい場合は `false` にしてください。
  - `strip_leading_fillers`（既定: `false`）：Haas の `intended` モードを活かすため初期値はオフです。
  - `replacements` / `/share/haas-stt/replace.tsv`：`"変換前 => 変換後"`（先頭 `re:` で正規表現可）による最終置換。`/share/haas-stt/replace.tsv` も再起動不要で自動反映されます。
