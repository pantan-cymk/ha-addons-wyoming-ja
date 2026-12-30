# Home Assistant Add-on: Wyoming Haas STT

Third Intelligence の日本語音声認識モデル **[Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5)**（Apache-2.0）の GGUF 量子化版（[sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF)）を、C++ 推論ランタイム **[speech.cpp](https://github.com/nyosegawa/speech.cpp)**（MIT）経由で Home Assistant の Wyoming STT サーバーとして動かすアドオンです。

`Wyoming Kanaria STT` と完全同一の日本語クレンジングパイプライン（`SudachiPy` 品詞フィラー除去・読み一致補正・3 層ルール）、共通辞書 `/share/stt-dic/`、および同一スキーマの JSONL ログ記録に対応しています。ポート衝突せずに共存できるため、Assist パイプラインで切り替えながら精度・応答速度・フィラー除去・フォーカスモードを比較できます。

> **ハードウェア別の速度目安:**
> モデル規模が約 6.3 億パラメータのため、Raspberry Pi 4（`q4_k` / `threads: 2`）では 1 発話あたり **2.3〜4.0 秒前後** かかります。Pi 4 で応答速度を最優先する場合は `Wyoming Kanaria STT`、Raspberry Pi 5 / Orange Pi 5 Plus（RK3588）や x86-64 ミニ PC 等で高精度・言い直し処理・フォーカスモードを活かしたい場合は本アドオンが向いています。

## 初期セットアップ

1. アドオンをインストールします。
   - 初回インストール時にコンテナ内で `speech.cpp` を対象 CPU（`aarch64` / `amd64`）向けにネイティブビルドするため、Raspberry Pi 4 では 5〜10 分ほどかかります。
2. 起動すると初回のみ選択した量子化モデル（既定 `q4_k` で約 379 MB）が `/data/models/` へ自動ダウンロードされます（バックアップ対象からは自動除外されます）。
3. ログに `Ready on tcp://0.0.0.0:10300` と表示されたら、**「設定」→「デバイスとサービス」** で自動検出された **Wyoming Protocol**（`haas`）を登録し、Assist パイプラインで音声認識に選択します。

## 主なオプション

リスト形式のオプション（`keywords`、`leading_fillers`、`replacements`）を追加・削除する場合は、構成タブ右上の **「⋮」→「YAMLで編集」** から編集してください。

### 基本設定

- **`quantization`**（既定: `q4_k`）
  - `q4_k`（約 379 MB・軽量推奨）／ `q5_k`（約 455 MB）／ `q6_k`（約 536 MB）／ `q8_0`（約 684 MB）／ `f16`（約 1.26 GB）。
- **`transcript_mode`**（既定: `intended`）
  - `intended`: フィラー（「えーと」「あのー」等）や言い直しをモデル側で自動除去した意図表記を出力します。
  - `verbatim`: 発話どおりの逐語表記を出力します。
- **`threads`**（既定: `2`）
  - CPU 推論スレッド数。4 コア機（Pi 4 等）では `2`、8 コア big.LITTLE 機（RK3588 等）では高性能コア数（`4` 程度）が目安です。
- **`trim_silence`**（既定: `true`）
  - 発話前後の余分な無音をカットしてから推論し、無音クリップは推論をスキップして応答時間を短縮します。
- **`focus_mode`**（既定: `false`）
  - 特定話者の声だけに絞って認識する Haas-ja-v1.5 のフォーカスモードを有効にします。
  - 使い方：自分の声だけを静かな環境で 10〜20 秒程度（実装上の案内範囲は 3〜30 秒）録音した 16 kHz モノラル WAV ファイルを `/share/haas-stt/speaker.wav`（または作成済み `.gguf` を `/share/haas-stt/speaker.gguf`）に配置し、`focus_mode: true` にしてアドオンを再起動してください（初回起動時に voiceprint を自動生成します）。
- **`keywords`**（既定: `[]`） / **`/share/stt-dic/keywords.txt`**
  - Haas ネイティブのカスタム語彙を `"表記=読み1,読み2"` 形式で指定します。
  - `/share/stt-dic/keywords.txt`（未配置時は旧 `/share/haas-stt/keywords.txt` へ自動フォールバック）は**アドオン再起動なしで自動リロード**されます。

```text
# /share/stt-dic/keywords.txt の記述例
タイマー=タイマー,タイマ
ショッピングリスト=ショッピングリスト
```

### 日本語クレンジング（Kanaria STT 共通パイプライン）

実行順は `NFKC → SudachiPy（品詞フィラー除去＋読み一致/1 モーラ音韻ファジー補正）→ 第2層語頭フィラー補助 → 第1層記号/空白正規化 → 第3層置換辞書` で、`Wyoming Kanaria STT` と完全に統一されています。

- **`sudachi_filler`**（既定: `true`）：`SudachiPy`（`sudachidict-small`）の品詞情報を使い、`intended` モードで取り切れなかったフィラーも安全に除去します（「おっと」「あの電気」「おはよう」等の誤削除防止ホワイトリスト付き）。
- **`sudachi_reading_fix`**（既定: `true`）：`keywords` 設定、`/share/stt-dic/` 配下の `keywords.txt`・`hotwords.txt`（未配置時はそれぞれ旧 `/share/haas-stt/keywords.txt`・`/share/kanaria-stt/hotwords.txt` へ自動フォールバック）、および HA 自動同期語とカタカナ読み（3 文字以上・最大 4 形態素）が完全一致する同音誤変換を自動補正します。
- **`sudachi_fuzzy_fix`**（既定: `true`）：完全一致で拾えなかった **5 モーラ以上** の語彙に限り、`rapidfuzz` でカタカナ編集距離 1 かつ一意一致する誤認識を安全に補正します（助詞境界・短語誤爆ガード付き）。
- **`sync_ha_entities`**（既定: `true`） / **`ha_sync_interval_min`**（既定: `30`） / **`ha_sync_max_terms`**（既定: `60`）：Supervisor WebSocket API 経由で Assist に公開（Expose）されたエンティティ名・エイリアス・エリア名のみを自動取得し、Sudachi で読みを補完したうえで再起動なしに `keywords[]` と読み補正へ反映します（手動辞書が常に優先、`/data/ha_entities_cache.json` にキャッシュ）。
  - ※ v0.2.0 以前からアップデートした場合、`homeassistant_api: true` 権限を反映させるため **アドオンの更新（リビルド）または再インストール** が 1 回必要です。
- **`normalize_text`**（既定: `true`）：NFKC 正規化・句読点除去・日本語周辺スペース整理（小数点・長音 `ー`・ハイフン `-` は保持）。Haas 本来の句読点付き出力を見たい場合は `false` にしてください。
- **`strip_leading_fillers`**（既定: `false`） / **`leading_fillers`**：Sudachi や `intended` モードで拾われない独自の語頭フィラーを補助的に除去したい場合のみオンにします。
- **`replacements`** / **`/share/stt-dic/replace.tsv`**：`"変換前 => 変換後"`（`->`・タブ区切り・先頭 `re:` 正規表現対応）による最終置換。`/share/stt-dic/replace.tsv`（旧 `/share/haas-stt/replace.tsv` 自動フォールバック）は再起動不要で自動反映されます。
- **`debug`**（既定: `false`）：詳細なデバッグログ（SudachiPy の除去・補正内訳と処理時間を含む）を出力します。

### 認識結果の JSONL ログ保存

- **`log_transcripts`**（既定: `false`）：有効にすると、発話ごとの生出力・補正後テキスト・音声長・純粋推論時間（ms）を `/share/haas-stt/transcripts.jsonl` へ 1 行 JSON 形式で追記します（Wyoming 応答返送後に記録、Fail-open）。`Wyoming Kanaria STT` と完全同一スキーマ（`ts` / `model` / `raw` / `cleaned` / `changed` / `audio_sec` / `trimmed_sec` / `infer_ms`）のため、そのまま横並びで精度・速度比較ができます。
- **`log_transcripts_max_kb`**（既定: `1024`、範囲: `64〜102400`）：上限サイズ超過時に `transcripts.jsonl.1` へ 1 世代だけ自動ローテーションします（既定で合計最大約 2 MB）。

## 独立 Docker コンテナで利用する場合

独立した Linux ホスト（Orange Pi 5 Plus / Proxmox 等）で `docker compose` 運用する場合は、辞書・話者ファイルは `/dic:ro`、ログは `/logs/haas-transcripts.jsonl`、HA エンティティ同期は `HA_URL` / `HA_TOKEN`（長期アクセストークン）を使用します。手順や環境変数一覧は [`../DOCKER.md`](../DOCKER.md) を参照してください。
