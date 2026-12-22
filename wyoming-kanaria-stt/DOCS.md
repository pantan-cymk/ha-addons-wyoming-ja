# Home Assistant Add-on: Wyoming Kanaria STT

[Parakeet-Inc/kanaria](https://huggingface.co/Parakeet-Inc/kanaria)（v1.0、Apache-2.0）を Home Assistant の Wyoming Protocol STT サーバーとして動かすアドオンです。

PyTorch を使わず `sherpa-onnx`（C++ 推論エンジン）で動作し、さらに Rust 実装の形態素解析器 `SudachiPy`（`sudachidict-small`）による超軽量な品詞ベース・フィラー除去と読みベース補正を組み合わせています。

## 初期セットアップ

1. アドオンをインストールして **「起動」** を押します。初回起動時に Hugging Face から Kanaria v1.0 の ONNX モデル（約 280 MB）が `/data/onnx/v1_0/` へ自動ダウンロードされます。
2. ログに `Ready on tcp://0.0.0.0:10300` と表示されたら、**「設定」→「デバイスとサービス」** で自動検出された **Wyoming Protocol** を登録します。
3. **「設定」→「音声アシスタント」** から Assist パイプラインの音声認識に `kanaria` を選択します。

> **バックアップについて:** モデルファイルは再ダウンロード可能なため、Home Assistant のバックアップ対象から自動除外されます。

## オプション設定

リスト形式のオプション（`leading_fillers`、`replacements`）を追加・削除する場合は、構成タブ右上の **「⋮」→「YAMLで編集」** から編集してください。

### 基本設定

- **`backend`**（既定: `sherpa`）：C++ ネイティブの `sherpa-onnx`（推奨）または `official`。
- **`encoder`**（既定: `q8`）：量子化エンコーダ `q8`（CPU 推奨）または `fp32`。
- **`search`**（既定: `beam`）：`modified_beam_search`（高精度・ホットワード有効）または `greedy`。
- **`threads`**（既定: `2`）：推論スレッド数。Raspberry Pi 4 では `2` 推奨。
- **`trim_silence`**（既定: `true`）：発話前後の余分な無音を自動カットして応答時間を短縮。
- **`hotwords_score`**（既定: `2.0`）：`/share/kanaria-stt/hotwords.txt` の既定加点スコア（`1.5〜2.5` 推奨）。

### 日本語クレンジング機能（SudachiPy＋ルールベース後処理）

処理負荷は 1 発話あたり **1 ms 未満** です。変換が起きた発話のみ `raw='...' -> clean='...'` の形でログに記録されます。

- **`sudachi_filler`**（既定: `true`）
  - `SudachiPy`（`sudachidict-small`）で形態素解析し、品詞が `感動詞,フィラー` の語や短い言い淀み（`えーと` `あのー` `あっ` `おっ` 等）を**文頭・文中を問わず**安全に除去します。
  - 品詞・単語境界で判定するため、「おっとこっちか」の頭を削ったり、「あの電気を消して」（連体詞）や「おはよう」「おやすみ」を誤って消す破綻を防ぎます。
- **`sudachi_reading_fix`**（既定: `true`）
  - `/share/kanaria-stt/hotwords.txt` に登録した語彙のカタカナ読み（3 文字以上）と**完全一致（長音 `ー` の有無は吸収）**する同音誤変換だけを自動で補正します（例：`大麻`→`タイマー`、`人官`→`人感`）。
  - 曖昧な距離計算を行わないため高速かつ誤爆しにくい設計です。
- **`normalize_text`**（既定: `true`）
  - Unicode NFKC 正規化、句読点・記号の除去、日本語周辺の余分なスペース除去を行います（`3.5` のような小数点は保持）。
- **`strip_leading_fillers`**（既定: `true`） / **`leading_fillers`**
  - Sudachi で拾われない独自の語頭フィラーを補助的に除去するための YAML リストです。末尾に `、` を付けた項目や 1 文字の項目は直後に読点・スペースがある場合のみ除去されます。
- **`replacements`**（既定: `[]`）
  - 誤認識されやすい語句を明示的に書き換える置換ルール（`"変換前 => 変換後"`、先頭に `re:` で正規表現可）。

## 外部ファイルによる拡張（`/share/kanaria-stt/`）

### 1. ホットワードブースト（`/share/kanaria-stt/hotwords.txt`）

`backend: sherpa` かつ `search: beam` のときに有効です。1 行に 1 語、必要に応じて `:スコア` を付けて記述します（変更をデコード時ブーストへ反映するには**アドオンの再起動**が必要です）。

```text
タイマー :2.0
人感センサー :2.0
ショッピングリスト :2.0
```

### 2. 置換辞書ファイル（`/share/kanaria-stt/replace.tsv`）

タブ区切り（または `=>` 区切り）で記述します。**アドオン再起動なしで自動リロード**されるため、ログを見ながらリアルタイムに調整できます。

```text
# 変換前<TAB>変換後
残りしか	残り時間
にせと	にセット
```
