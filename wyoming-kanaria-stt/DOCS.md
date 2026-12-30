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
- **`hotwords_score`**（既定: `2.0`）：`/share/stt-dic/hotwords.txt` の既定加点スコア（`1.5〜2.5` 推奨）。

### 日本語クレンジング機能（SudachiPy＋ルールベース後処理）

処理負荷は 1 発話あたり **1 ms 未満** です。変換が起きた発話のみ `raw='...' -> clean='...'` の形でログに記録されます。実行順は `NFKC → SudachiPy → 第2層語頭フィラー補助 → 第1層記号/空白正規化 → 第3層置換辞書` で、`Wyoming Haas STT` と完全に統一されています。

- **`sudachi_filler`**（既定: `true`）
  - `SudachiPy`（`sudachidict-small`）で形態素解析し、品詞が `感動詞,フィラー` の語や短い言い淀み（`えーと` `あのー` `あっ` `おっ` 等）を**文頭・文中を問わず**安全に除去します。
  - 品詞・単語境界で判定するため、「おっとこっちか」の頭を削ったり、「あの電気を消して」（連体詞）や「おはよう」「おやすみ」を誤って消す破綻を防ぎます。
- **`sudachi_reading_fix`**（既定: `true`）
  - `/share/stt-dic/hotwords.txt`・`/share/stt-dic/keywords.txt`（未配置時はそれぞれ旧 `/share/kanaria-stt/hotwords.txt`・`/share/haas-stt/keywords.txt` へ自動フォールバック）および HA 自動同期語に登録された語彙のカタカナ読み（3 文字以上・最大 4 形態素）と**完全一致（長音 `ー` の有無は吸収）**する同音誤変換を自動で補正します（例：`大麻`→`タイマー`、`人官`→`人感`）。
- **`sudachi_fuzzy_fix`**（既定: `true`）
  - 完全一致で拾えなかった **5 モーラ以上** の語彙に限り、`rapidfuzz` でカタカナ編集距離 1 かつ一意一致する誤認識を補正します（例：`湾岸電池`→`マンガン電池`、`ヒーリングライト`→`シーリングライト`）。
  - `完了`（4 モーラ）と `音量` のような短語の誤爆や助詞の巻き込みを防ぐため、5 モーラ未満・助詞境界・同率複数候補は自動除外されます。
- **`sync_ha_entities`**（既定: `true`） / **`ha_sync_interval_min`**（既定: `30`） / **`ha_sync_max_terms`**（既定: `80`） / **`ha_sync_hotwords_score`**（既定: `1.5`）
  - Supervisor WebSocket API（`ws://supervisor/core/websocket`）経由で **Assist に公開（Expose）されたエンティティ名・エイリアス・エリア名のみ** を自動取得します（手動辞書が常に優先）。
  - 取得した語彙は `/data/ha_entities_cache.json` にキャッシュされ、Sudachi 読み/ファジー補正へは即時反映、`sherpa-onnx` ホットワードへは次回起動時から自動反映されます。
  - ※ v0.5.0 以前からアップデートした場合、Supervisor が `homeassistant_api: true` 権限を付与するため **アドオンの更新（リビルド）または再インストール** が 1 回必要です（権限未付与時は警告ログを出して手動辞書のみで安全に動作継続します）。
- **`normalize_text`**（既定: `true`）
  - Unicode NFKC 正規化、句読点・記号の除去、日本語周辺の余分なスペース除去を行います（`3.5` のような小数点、長音 `ー`、ハイフン `-` は保持）。
- **`strip_leading_fillers`**（既定: `false`） / **`leading_fillers`**
  - Sudachi で拾われない独自の語頭フィラーを補助的に除去するための YAML リストです（誤爆防止のため既定オフ）。末尾に `、` を付けた項目や 1 文字の項目は直後に読点・スペースがある場合のみ除去されます。
- **`replacements`**（既定: `[]`）
  - 誤認識されやすい語句を明示的に書き換える置換ルール（`"変換前 => 変換後"`、先頭に `re:` で正規表現可）。
- **`debug`**（既定: `false`）
  - 詳細なデバッグログ（SudachiPy の除去・補正内訳と処理時間を含む）を出力します。

### 認識結果の JSONL ログ保存（将来の評価・辞書育成向け）

- **`log_transcripts`**（既定: `false`）：有効にすると、発話ごとの生出力・補正後テキスト・音声長・推論時間（ms）を `/share/kanaria-stt/transcripts.jsonl` へ 1 行 JSON 形式で追記します。
  - Wyoming の `Transcript` 応答を Home Assistant へ返送した**直後**に記録するため、応答レイテンシへの影響はありません。
  - 書き込みエラーが発生しても警告ログのみ出して STT 処理自体は継続します（Fail-open）。
  - `Wyoming Haas STT` と完全に同一のスキーマ（`ts` / `model` / `raw` / `cleaned` / `changed` / `audio_sec` / `trimmed_sec` / `infer_ms`）で出力されます。
- **`log_transcripts_max_kb`**（既定: `1024`、範囲: `64〜102400`）：ファイルサイズが上限を超えると `transcripts.jsonl.1` へ 1 世代だけ自動ローテーションします（既定で合計最大約 2 MB）。

## 外部辞書ファイル（`/share/stt-dic/` 共通配置）

`Wyoming Kanaria STT` と `Wyoming Haas STT` で同じ辞書を共有できるよう、共通ディレクトリ `/share/stt-dic/` を優先参照します。既存環境向けに旧パス（`/share/kanaria-stt/`）への自動フォールバックも備えており、ファイルを `/share/stt-dic/` へ移動すると自動検出されます。

### 1. ホットワードブースト（`/share/stt-dic/hotwords.txt`）

`backend: sherpa` かつ `search: beam` のときに有効です。1 行に 1 語、必要に応じて `:スコア` を付けて記述します（デコード時ブーストへの反映には**アドオンの再起動**が必要ですが、`sudachi_reading_fix` / `sudachi_fuzzy_fix` へは**再起動不要で自動反映**されます）。

```text
タイマー :2.0
人感センサー :2.0
ショッピングリスト :2.0
```

### 2. 置換辞書ファイル（`/share/stt-dic/replace.tsv`）

タブ区切り（または `=>` / `->` 区切り）で記述します。**アドオン再起動なしで自動リロード**されるため、ログを見ながらリアルタイムに調整できます。

```text
# 変換前<TAB>変換後
残りしか	残り時間
にせと	にセット
```

### 3. キーワード辞書（`/share/stt-dic/keywords.txt`）

`Wyoming Haas STT` と共有する `"表記=読み1,読み2"` 形式のファイルです。未配置時は旧 `/share/haas-stt/keywords.txt` へ自動フォールバックし、Kanaria 側でも `sudachi_reading_fix` / `sudachi_fuzzy_fix` の対象語彙として**アドオン再起動なしで自動リロード**されます（デコード時のホットワードブーストには使用しません）。

## 独立 Docker コンテナで利用する場合

独立した Linux ホスト（Orange Pi 5 Plus / Proxmox 等）で `docker compose` 運用する場合は、辞書は `/dic:ro`、ログは `/logs/kanaria-transcripts.jsonl`、HA エンティティ同期は `HA_URL` / `HA_TOKEN`（長期アクセストークン）を使用します。手順や環境変数一覧は [`../DOCKER.md`](../DOCKER.md) を参照してください。
