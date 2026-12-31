# Home Assistant Add-on: Wyoming Chibi TTS

[simulacra-inc/chibi-tts](https://huggingface.co/simulacra-inc/chibi-tts) および [chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi)（Apache-2.0）を Home Assistant の Wyoming Protocol TTS サーバーとして動かすアドオンです。

24 kHz のクリアな日本語音声（話者 `mio` / `yamato`、およびチェックポイント定義の話者一覧を動的検出）を、CPU のみの省電力環境でも超低遅延で合成・文単位ストリーミング配信できます。

## 初期セットアップ

1. アドオンをインストールして **「起動」** を押します。初回起動時に Hugging Face からモデルファイル（`chibi-tts` と `chibi-yomi`）が `/data/` へ自動ダウンロードされます。
2. ログに `Ready on tcp://0.0.0.0:10200` と表示されたら、**「設定」→「デバイスとサービス」** で自動検出された **Wyoming Protocol** を登録します。
   - 自動検出されない場合は「統合を追加」→「Wyoming Protocol」で、ホストにアドオン情報画面のホスト名、ポートに `10200` を指定します。
3. **「設定」→「音声アシスタント」** から Assist パイプラインの音声合成に `chibi-tts` を選択し、好みの話者（`mio` または `yamato`）を選びます。

> **バックアップについて:** モデルファイルは再ダウンロード可能なため、Home Assistant のバックアップ対象から自動除外されます。

## オプション設定

- **`default_voice`**（既定: `mio`）
  - 呼び出し側で話者が指定されなかった場合に使用する既定の話者（`mio` / `yamato`）。
- **`speed`**（既定: `1.0`、範囲: `0.5〜2.0`）
  - 読み上げ速度の倍率。`1.0` より大きくすると速く、小さくするとゆっくりになります。テンポよく応答させたい場合は `1.05〜1.15` 程度がおすすめです。
- **`pitch_range`**（既定: `1.0`、範囲: `0.0〜3.0`）
  - 発話内の抑揚幅の倍率。大きくすると抑揚が豊かに、小さくすると落ち着いた平坦な読み上げになります。
- **`pitch_shift`**（既定: `0.0`、範囲: `-0.5〜0.5`）
  - 対数 F0 オフセットによる声の高さ調整（約 `0.058` が半音相当）。
- **`preprocess_text`**（既定: `true`）
  - LLM 出力や Home Assistant センサー値に対する外科的前処理を有効にします：
    - Markdown（見出し・太字・箇条書き・コードブロック・リンク・表）、生 URL、絵文字の安全な除去
    - 負数の読み落ち防止（例：`最低-0.3度` → `最低マイナス0.3度`）
    - HA センサー頻出単位（`℃` / `°C` / `%` / `hPa` / `kWh` / `kW` / `W` / `mm/h` / `km/h` / `m/s` / `ppm` / `ppb` / `dB` / `μg/m3`）および時刻（`07:30` → `7時30分`、`18:00` → `18時`）の正規化
    - `chibi-yomi` が既に高精度に読める一般的な小数・年月日・英単語には干渉しません。
- **`stream_sentences`**（既定: `true`）
  - 長文を 1 文ごとに合成して即座に `AudioChunk` を送出し、初回発声までの待ち時間（TTFA）を短縮します。
- **`sentence_pause_ms`**（既定: `120`、範囲: `0〜1000`）
  - 文単位ストリーミング時に文と文の間へ挿入する無音ポーズ（ms）。
- **`log_utterances`**（既定: `false`）
  - 合成履歴（入力テキスト・前処理後テキスト・文数・音声長・TTFA・総処理時間・ステータス）を `/share/chibi-tts/utterances.jsonl` へ永続保存します（コンテナ再起動をまたいで保持・Fail-open）。
- **`log_utterances_max_kb`**（既定: `1024`、範囲: `64〜102400`）
  - `utterances.jsonl` が指定サイズを超えると `.1` へ 1 世代サイズローテーションします。
- **`log_readings`**（既定: `false`）
  - `chibi-yomi` が生成したカナ読み＋アクセント核（`Reading.tokens`）をログおよび JSONL へ記録します。読み誤り・アクセント誤りの原因切り分けに便利です。
- **`threads`**（既定: `2`）
  - 音声合成に使用する PyTorch の CPU スレッド数。
- **`debug`**（既定: `false`）
  - デバッグログを出力します（`debug: true` 時も `Reading.tokens` をログ出力します）。

## カスタム読み辞書（`/share/chibi-tts/custom_words.tsv`）

**`chibi-yomi-words 3` 形式に対応**しており、英単語だけでなく **漢字の部屋名・人名・3 文字以下の略語（`JR` / `IC` / `AI` / `LED`）・アクセント核指定（`'`）** を自由に登録できます。ファイルの追加・編集・削除は **再起動不要で自動反映（ホットリロード）** され、形式不正な行があっても警告ログを出して該当行のみスキップするためサーバーは停止しません。

```text
# 先頭行に chibi-yomi-words 3 を書いても、ヘッダなしでも両方受理されます
# 表記<TAB>カタカナ読み（アクセント核 ' は下がり目の直後に付与、平板は先頭 '、省略時はモデル推定）
書斎	ショサイ
玄関	ゲ'ンカン
JR	ジェイア'ール
Suica	ス'イカ
HomeAssistant	ホームアシスタント
```

## 独立 Docker コンテナで利用する場合

独立した Linux ホスト（Orange Pi 5 Plus / Proxmox 等）で `docker compose` 運用する場合は、カスタム読み辞書は `/dic/custom_words.tsv`（読み取り専用マウント・再起動不要で自動反映）、発話永続ログは `/logs/chibi-utterances.jsonl`（`CHIBI_LOG_UTTERANCES=true` 時）に出力されます。手順や環境変数一覧は [`../DOCKER.md`](../DOCKER.md) を参照してください。
