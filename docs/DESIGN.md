# 設計書：ha-addons-wyoming-ja アーキテクチャ・内部設計・品質保証戦略

- **最終更新日**：2026-12-31
- **対象リポジトリ**：`pantan-cymk/ha-addons-wyoming-ja`（Phase 1 PR #4 マージ・Phase 2 実装反映時点）
- **本書の読み方**：
  - **第 2 章（As-Is）** は現在のソースコードから抽出した**実装済みの事実**のみを記載します。
  - **第 4 章（To-Be）** および **第 5・7 章** は**改善設計・品質戦略・ロードマップ**です。
  - 実装済みの挙動と計画中の仕様を混同しないよう、進捗に応じて第 7 章のステータス表と各章を更新してください。

---

## 1. システムの位置づけと設計思想

### 1.1 ハイブリッド Assist 思想（ルールベース優先 ＋ LLM フォールバック）

日本語の Home Assistant Assist において、すべての発話を最初から LLM へ渡す設計はトークン消費・応答遅延が大きく、さらに Home Assistant 本体のローカル制御との親和性・確定性にも課題が残ります。本リポジトリは次の役割分担を前提としています。

- **第 1 段（日常の 8〜9 割）**：Home Assistant 標準インテント＋日本語カスタムセンテンス（`examples/custom_sentences/ja/`）で**ローカル・確定的・ゼロトークン・低遅延**に処理する。
- **第 2 段（残余の 1〜2 割）**：ルールベースで拾えない調査・要約・曖昧な依頼のみを **LLM（ローカルオフロードまたはクラウド）** へフォールバックする。
- **本リポジトリの責務**：すべてクラウド任せにする大味な設計では埋められない、**ローカル完結・低遅延・高精度な日本語音声 I/O 基盤**を提供する。

```mermaid
flowchart LR
    Mic["音声入力<br/>(Assist Satellite / マイク)"] --> STT["Wyoming STT<br/>Kanaria (:10300) / Haas (:10301)"]
    STT -->|"日本語クレンジング済みテキスト<br/>(フィラー除去・読み/ファジー補正)"| HA["Home Assistant Assist"]
    HA -->|"ローカル優先マッチ<br/>(日常の8〜9割)"| Rule["ルールベース処理<br/>(標準インテント / カスタムセンテンス)"]
    HA -->|"マッチしない発話<br/>(調査・要約・曖昧指示)"| LLM["LLM / 外部検索エージェント<br/>(ローカルオフロード or クラウド)"]
    Rule -->|"短文・定型応答<br/>(部屋名・数値・時刻)"| TTS["Wyoming TTS<br/>Chibi TTS (:10200)"]
    LLM -->|"中〜長文応答<br/>(ニュース要約・解説・Markdown混在あり)"| TTS
    TTS -->|"24 kHz PCM 音声"| Spk["スピーカー出力"]
```

### 1.2 収録サービス一覧（現行 As-Is）

| サービス | 役割 | モデル / ランタイム | バージョン | コンテナ Port | Docker 既定 Host Port | 主な用途 |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| `wyoming-kanaria-stt` | 日本語 STT（高速重視） | `Parakeet-Inc/kanaria` v1.0 / `sherpa-onnx`（フォールバック: 公式 ORT） | `0.6.0` | `10300/tcp` | `10300` | Pi 4 等での速度最優先・日常コマンド |
| `wyoming-haas-stt` | 日本語 STT（高精度・高機能） | `third-intelligence/Haas-ja-v1.5` GGUF / `speech.cpp` | `0.3.0` | `10300/tcp` | `10301` | Orange Pi 5 / Proxmox 等での高精度・言い直し吸収・Focus Mode |
| `wyoming-chibi-tts` | 日本語 TTS（超軽量・24 kHz） | `simulacra-inc/chibi-tts` + `chibi-yomi` / PyTorch CPU | `0.3.0` | `10200/tcp` | `10200` | 話者 `mio` / `yamato`（動的検出）による低遅延・文単位ストリーミング日本語応答 |

---

## 2. 現行アーキテクチャと内部設計（As-Is）

### 2.1 HAOS アドオン / 独立 Docker デュアルモード構成

3 サービスはいずれも同一の `server.py`・`Dockerfile` で **HAOS アドオンモード（`ha_addon`）** と **独立 Docker モード（`docker`）** の両方に対応しています。

```mermaid
flowchart TB
    subgraph HAOS["HAOS アドオンモード (mode=ha_addon)"]
        HOpt["/data/options.json<br/>(+ 明示 ENV で上書き可)"] --> HApp["server.py"]
        HShare["/share/stt-dic/*<br/>/share/{kanaria,haas,chibi}-*"] --> HApp
        HApp <-->|"SUPERVISOR_TOKEN<br/>http://supervisor/discovery"| HSup["Supervisor Discovery"]
        HApp <-->|"ws://supervisor/core/websocket<br/>(STT のみ)"| HCore["HA Core WS API"]
    end

    subgraph DOCKER["独立 Docker モード (mode=docker / compose.yaml)"]
        DEnv[".env / 環境変数<br/>(APP_MODE=docker)"] --> DApp["server.py"]
        DDic["./dic -> /dic:ro<br/>./logs -> /logs"] --> DApp
        DApp <-->|"HA_URL + HA_TOKEN<br/>ws(s)://host/api/websocket<br/>(任意・未設定時オフライン動作)"| DCore["HA Core WS API"]
    end
```

#### モード判定・設定読み込み優先順位（`shared/wyoming_ja_common/runtime.py`）
1. **モード判定（`detect_runtime_mode`）**：
   1. 明示的な `APP_MODE` 環境変数（`ha_addon`/`addon`/`ha` vs `docker`/`standalone`）
   2. `OPTIONS_FILE`（既定 `/data/options.json`）が存在、または `SUPERVISOR_TOKEN` が非空 → `ha_addon`
   3. 上記以外 → `docker`
2. **設定マージ順序（`load_config`）**：
   - `ha_addon`：`DEFAULT_OPTIONS` → `/data/options.json` → 明示的に設定された環境変数
   - `docker`：`DEFAULT_OPTIONS` → 明示的に設定された環境変数（`options.json` は無視）
   - 型付き環境変数（`int`, `float`, `bool`, `str_strip`）に空文字 `""` が渡された場合は未設定扱い（`compose.yaml` の `${VAR:-}` 互換）。
3. **パス解決（`resolve_stt_paths` / `resolve_tts_paths`）**：
   - `ha_addon`（STT）：共通辞書 `/share/stt-dic/{hotwords.txt,keywords.txt,replace.tsv}` を最優先し、未配置時は旧パス `/share/{kanaria,haas}-stt/` へ自動フォールバック。ログは `/share/{kanaria,haas}-stt/transcripts.jsonl`。
   - `ha_addon`（TTS）：カスタム辞書 `/share/chibi-tts/custom_words.tsv`（`CUSTOM_WORDS_FILE` で上書き可）、発話ログ `/share/chibi-tts/utterances.jsonl`（`UTTERANCES_LOG_FILE` で上書き可）。
   - `docker`（STT / TTS）：`/dic`（読み取り専用マウント）配下の各ファイル、ログは `/logs/`（`kanaria-transcripts.jsonl` / `haas-transcripts.jsonl` / `chibi-utterances.jsonl`）。キャッシュは `<DATA_DIR>/ha_entities_cache.json`。

### 2.2 共通モジュールとベンダリング構造

HAOS Supervisor のローカルビルド制約（各アドオンディレクトリ外を `COPY` できない／外部シンボリックリンク不可）を満たすため、`shared/wyoming_ja_common/` を正本とし、`scripts/sync_shared.py` で各サービス配下へコピーしています。

| モジュール（`shared/wyoming_ja_common/`） | 役割 | Kanaria | Haas | Chibi |
| :--- | :--- | :---: | :---: | :---: |
| `__init__.py` | パッケージ初期化 | ○ | ○ | ○ |
| `runtime.py` | デュアルモード判定、設定読込、パス・ポート解決 | ○ | ○ | ○ |
| `healthcheck.py` | 軽量 TCP `describe` プローブ（重い import より前に実行） | ○ | ○ | ○ |
| `discovery.py` | Supervisor Discovery 登録（`docker` モードでは no-op） | ○ | ○ | ○ |
| `audio.py` | PCM→16 kHz mono float32 変換、無音トリム＆パディング、WAV エンコード、バッファ上限算出 | ○ | ○ | - |
| `watchers.py` | `mtime_ns` + `size` ベースのファイル変更監視（`HotReloadFileList` / `file_sig`） | ○ | ○ | ○ |
| `text_cleaner.py` | 5 段階日本語 STT クレンジング、`SudachiPostProcessor`、`HotReloadReplaceRules` | ○ | ○ | - |
| `transcript_logger.py` | Fail-open 1 世代サイズローテーション JSONL ロガー（STT `TranscriptJsonlLogger` / TTS `TtsUtteranceJsonlLogger`） | ○ | ○ | ○ |
| `ha_sync.py` | HA Assist 公開エンティティ自動同期（Supervisor / 直接 WS 両対応） | ○ | ○ | - |

### 2.3 起動・ヘルスチェック・シャットダウン（3 サービス共通）

```mermaid
flowchart TD
    Start["python /app/server.py"] --> HC{"argv に --healthcheck?"}
    HC -->|"Yes (重い import 前に即分岐)"| Probe["127.0.0.1:PORT へ<br/>{'type':'describe'} 送信<br/>期待文字列一致で exit 0 / 1"]
    HC -->|"No"| Cfg["load_config / resolve_bind_host_port<br/>resolve_*_paths"]
    Cfg --> Model["モデル確保 (HF ダウンロード / キャッシュ再利用)<br/>エンジン初期化 & ウォームアップ"]
    Model --> Bg["バックグラウンドタスク起動<br/>・register_supervisor_discovery (HAOS のみ)<br/>・ha_sync.run_loop (STT のみ)"]
    Bg --> Serve["Wyoming AsyncServer.run() 待機"]
    Serve -->|"SIGTERM / SIGINT"| Stop["run_task キャンセル<br/>バックグラウンドタスク停止<br/>server.stop() / speech.cpp terminate"]
```

- **ヘルスチェックの工夫**：全 `server.py` 先頭で `numpy` / `torch` / `wyoming` を import する前に `--healthcheck` を判定し、標準ライブラリ（`socket`）だけで `describe` 応答を検証するため、Docker `HEALTHCHECK` のオーバーヘッドが極小です。

### 2.4 STT 内部設計（Kanaria STT / Haas STT）

#### Wyoming イベントシーケンスと排他制御

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant H as STT EventHandler
    participant A as audio.py
    participant E as Inference Engine<br/>(Kanaria / speech.cpp)
    participant C as text_cleaner.py<br/>(Sudachi + Rules)
    participant L as TranscriptJsonlLogger

    HA->>H: Transcribe / AudioStart (rate, width, channels)
    loop 音声ストリーム
        HA->>H: AudioChunk (PCM bytes)
        H->>H: bytearray へ追記
    end
    HA->>H: AudioStop
    H->>A: pcm_to_16k_mono_float32() -> trim_and_pad_audio()
    alt 0.05s 未満 または 無音 (has_speech=False)
        H-->>HA: Transcript(text="")
    else 発話あり
        H->>E: 推論実行 (to_thread + ロックで直列化)
        E-->>H: raw_text
        H->>C: clean_transcript(raw_text, sudachi, replace_watcher)
        C-->>H: cleaned_text
        H-->>HA: Transcript(text=cleaned_text)
        Note over H,L: 応答返送後に記録 (レイテンシ影響ゼロ・Fail-open)
        opt log_transcripts=True
            H->>L: record(model, raw, cleaned, audio_sec, trimmed_sec, infer_ms)
        end
    end
```

#### 音声前処理（`shared/wyoming_ja_common/audio.py`）
1. `pcm_to_16k_mono_float32`：width `1`/`2`/`4` バイト PCM を `[-1.0, 1.0]` の `float32` へ変換 → マルチチャンネル時は平均でモノラル化 → `rate != 16000` の場合は `np.interp` で線形補間リサンプリング。
2. `trim_and_pad_audio`：
   - ピーク `< 0.0015` なら無音として即スキップ（`has_speech=False`）。
   - `trim_silence=True` かつ 0.4 秒超の場合、20 ms 窓 / 10 ms ホップで RMS を算出し、`noise_floor = max(percentile(rms, 20), 0.002)` から動的閾値 `min(max(noise_floor * 3.0, 0.008), max(max_rms * 0.25, 0.003))` を計算。発話区間の前後に `speech_margin_ms=120` を残して切り出し。
   - 前後に `fade_ms=10` の線形フェードを掛け、無音パディング（**Kanaria: 320 ms / Haas: 100 ms**）を付与。最小長 `0.12s` を保証。

#### エンジン固有処理
- **Kanaria STT（`wyoming-kanaria-stt/server.py`）**：
  - `prepare_hotwords_file`：`tokens.txt` を語彙集合に読み込み、手動 `hotwords.txt`（`:スコア` 維持）と HA 同期語（`ha_sync_hotwords_score` 付与、手動優先で重複排除）を最長一致トークン化して `/data/hotwords_prepared.txt` を生成（未知文字を含む行は警告・スキップ）。
  - `build_engine`：`backend == "sherpa"` のとき `SherpaKanariaEngine`（C++ インメモリ、`modified_beam_search` でホットワード有効）を起動し、失敗時は `OfficialKanariaEngine`（公式 ONNX Runtime ラッパー、`/dev/shm` 一時 WAV 経由）へ自動フォールバック。
- **Haas STT（`wyoming-haas-stt/server.py`）**：
  - `prepare_focus_voice`：`focus_mode=True` 時、`speaker.gguf` があれば即採用。なければ `speaker.wav` の `mtime_ns`・`size`・モデル名を `/data/voices/focus.meta.json` と照合し、変更時のみ `speech voice` コマンドで `/data/voices/focus.gguf` を再生成。未配置時は警告のみ出して通常モードで継続（Fail-open）。
  - `SpeechCppBackend`：`speech serve` をローカルサブプロセス（既定 `127.0.0.1:18080`）として起動し、`/v1/models` が 200 を返すまで待機（最大 180 秒）。推論時は `ensure_running()` で死活監視しつつ、`/v1/audio/transcriptions` へ `multipart/form-data`（WAV バイナリ＋最新の `keywords[]` 複数フィールド）を送信。

#### 共通日本語クレンジング 5 段階パイプライン（`shared/wyoming_ja_common/text_cleaner.py`）

```mermaid
flowchart LR
    In["raw_text"] --> N["1. NFKC 正規化<br/>(normalize_text=True)"]
    N --> S1["2a. SudachiPy フィラー除去<br/>・品詞(感動詞,フィラー) / 言い淀み<br/>・保護語ホワイトリストで誤爆防止<br/>  (おはよう/おやすみ/おっと/ストップ等)"]
    S1 --> S2["2b. SudachiPy 読み完全一致補正<br/>・hotwords + keywords + HA同期語<br/>・最大4形態素 / 3文字以上 / 長音吸収"]
    S2 --> S3["2c. 1モーラ音韻ファジー補正<br/>・5モーラ以上 & 編集距離1 & 一意一致<br/>・助詞/助動詞境界を除外"]
    S3 --> L2["3. 第2層: 語頭フィラー補助<br/>(strip_leading_fillers=True のみ)<br/>読点必須語 / 無条件語 最大3回"]
    L2 --> L1["4. 第1層: 記号・空白正規化<br/>句読点・括弧除去<br/>(小数点・長音ー・ハイフン-は保持)"]
    L1 --> L3["5. 第3層: 置換辞書<br/>YAML/ENV + replace.tsv (自動リロード)<br/>=> / -> / TAB / re:正規表現"]
    L3 --> Out["cleaned_text"]
```

#### HA 公開エンティティ自動同期（`shared/wyoming_ja_common/ha_sync.py`）
- 起動時に `<DATA_DIR>/ha_entities_cache.json` をロードしてコールドブートから利用可能にする。
- `run_loop` は起動 3 秒後に初回同期し、失敗時は `15s → 30s → 60s` でバックオフ再試行。成功後は `ha_sync_interval_min`（既定 30 分）間隔で定期同期。
- WebSocket 呼び出し順：
  1. `homeassistant/expose_entity/list`（`assistants["conversation"] is True` のみ抽出）
  2. `config/area_registry/list`（エリア名・エイリアス）
  3. `config/entity_registry/get_entries`（エイリアス・カスタム名・`original_name`）
  4. 名称が欠けたエンティティのみ `get_states` の `friendly_name` で補完
- 優先順は `primary_entity_terms (alias/custom name)` ＞ `area_terms` ＞ `fallback_entity_terms` で重複排除し、`max_terms` 件まで保持。`_clean_ha_phrase` で 2〜24 文字以外の語・`domain.entity_id` 形式・数字/記号のみの語を除外。
- 変更時のみ整数 `version` をインクリメントし、`SudachiPostProcessor` や `load_active_keywords` が O(1) で再構築を検知（`auth_invalid` や `websockets` 未導入時は警告して手動辞書のみで Fail-open 継続）。

### 2.5 TTS 内部設計（Chibi TTS：現行 As-Is / v0.3.0）

```mermaid
flowchart TD
    Init["起動: ensure_models() -> load_tts_model() & load_yomi_reader(base words.tsv)<br/>resolve_available_voices(model.config.voices)"] --> Ev["Wyoming Synthesize(text, voice) 受信"]
    Ev --> Norm["1. 外科的前処理 preprocess_tts_text() (ON/OFF 可)<br/>Markdown/URL/絵文字除去, 負数(-0.3度->マイナス0.3度), HA単位, HH:MM"]
    Norm --> Lock["2. synth_lock 取得 & custom_words.tsv ホットリロード<br/>(HotReloadCustomWords + chibi-yomi-words 3, 不正行スキップ)"]
    Lock --> Stream{"stream_sentences=True かつ<br/>stage API 有効?"}
    Stream -->|"Yes"| Split["3a. sentences(finished(cleaned)) で文分割<br/>1文ずつ yomi.read() -> model_input() -> utterance()<br/>(speed / pitch_range / pitch_shift, ピーク0.99制限)"]
    Split --> Chunk["AudioStart -> 文ごとに即 AudioChunk 送出<br/>(+ 文間 sentence_pause_ms 無音) -> AudioStop"]
    Stream -->|"No / フォールバック"| Batch["3b. speak_tts() (+ WSOLA必要時) -> 一括 AudioChunk -> AudioStop"]
    Chunk --> Log["4. AudioStop 後に TtsUtteranceJsonlLogger 追記<br/>(chibi-utterances.jsonl / 1世代ローテ / 任意で Reading.tokens)"]
    Batch --> Log
```

- **Phase 1〜2 で解消済みの旧制約**：
  - 旧 `words_merged.tsv` 単純連結による `chibi-yomi-words 2` 制約（漢字・略語・アクセント核不可）→ `HotReloadCustomWords` による `chibi-yomi-words 3` 原子再構築へ刷新。
  - `NothingToSay` 捕捉漏れ → `NothingToRead` / `NothingToSay` 両捕捉＋前処理後空文字の即無音フォールバックへ修正。
  - コンテナ再起動による TTS ログ消失 → STT と共通の `RotatingJsonlLogger`（`TtsUtteranceJsonlLogger`）で `/logs/chibi-utterances.jsonl`（HAOS: `/share/chibi-tts/utterances.jsonl`）へ永続保存。

---

## 3. 実稼働ログ・実機ベースラインから抽出した課題と改善ターゲット

Proxmox / Docker 実稼働ログ（2026-12-29〜31、`haas-transcripts.jsonl` 95 件および `chibi.log` 80 行）に加え、Phase 1 完了時の Proxmox（x86-64）3 サービス同時起動ベースライン（`eval_local.py` / `20261231_210326`）から、以下の実運用パターンが確認されています。

### 3.1 STT（Haas / Kanaria 実測）から見えた事実と課題
- **動作実績**：`haas-ja-v1.5-q8_0-intended` で 1 発話 **550〜950 ms** 程度の高速推論を実現。`eval_local.py` の 28.45 秒ニュース長文（`long_news_summary`）でも **Haas は CER 0.0%（3,959 ms）**、小数・単位混じり文（`3.8度`, `5.6ミリ`, `17倍`）も完全一致。一方 **Kanaria は約 2 倍高速**だが小数点落ち（`9.7度` → `九十七度`）や `17倍` → `七倍` の傾向あり。
- **課題 ①（4 モーラ誤認識によるルールベース取りこぼし）**：`ダイバーの残り時間は`、`タイマーの起き時間`、`タイマーが残りさま`、`北海道の残り時間は` のように崩れ、複数回言い直すケースが発生。`ダイバー`（4 モーラ）は `sudachi_fuzzy_fix` の 5 モーラ以上ガードで正しく除外されているため、誤爆ガードは維持しつつ **`replace.tsv` で個別に拾う運用** および回帰テスト整備が適切。
- **課題 ②（雑音通過による空出力）**：95 件中 9 件で `trimmed_sec` 1.0〜6.9 秒・推論 400〜1,626 ms 実行後に `raw=""` を返却。

### 3.2 TTS（Chibi 実測）から見えた事実と課題
- **動作実績**：Proxmox 2 スレッド CPU で **RTFx 43〜58 倍**、全ケース `clip_ratio: 0.0`、`boundary_emoji_only` / `boundary_symbols_only` は `0.10s / 1〜2 ms` で正常フォールバック。
- **実機ベースラインで確定した TTS バグ（Phase 2 で修正）**：`weather_negative_temp`（`最低-0.3度です。`）で Kanaria・Haas の両方からマイナスが消失（`最低0.3度です`）し、`chibi-yomi` が `-` を読み飛ばすバグを特定。一方、`9.7度`・`2026年1月`・`17倍`・`Windows 11`・`AI`・`JR`・`IC`・`Suica` は既に高精度に発音できていたため、前処理は外科的・保守的に限定。
- **長文の初回発声待ち時間（TTFA）**：Phase 1 一括合成ベースラインでは `long_news_summary`（28.45 秒）で **TTFA 476 ms / Total 490 ms**、`weather_morning_long`（17.17 秒）で **TTFA 311 ms / Total 319 ms**（実稼働 Orange Pi 5 等では 1.4〜2.0 秒級）。Phase 2 の文単位ストリーミングで TTFA を大幅短縮。

---

## 4. 改善設計リファレンス（Phase 1 / Phase 2 反映済み）

### 4.1 運用・再現性ガード設計（Phase 1 実装済み）
1. **上流 Git リファレンスのピン留め**：
   - `wyoming-chibi-tts/Dockerfile`（`CHIBI_YOMI_REF=14a55e047fb4457ca527c20e04637280786b8268`, `CHIBI_TTS_REF=3434ee5d6ce0ce844a524ae7e73387c321b34867`）および `wyoming-haas-stt/Dockerfile`（`SPEECH_CPP_REF=94dd8f5fa0d622f88068a090306c3a88553d2dce`）の既定値を実機動作確認済みのコミット SHA へ固定（ビルド引数での上書きは引き続き可能）。
2. **`HF_HOME` の明示**：
   - 全 3 サービスの `Dockerfile` に `HF_HOME=/data/.cache/huggingface` を明示し、`backup_exclude`（`.cache`）と整合させ、コンテナ再作成時のキャッシュ残留・再ダウンロードを防ぐ。
3. **STT 音声バッファ上限ガード**：
   - `KanariaSttEventHandler` / `HaasSttEventHandler` の受信バッファに上限（`compute_max_audio_bytes`：最大 60 秒分・ハード上限 16 MiB）を設け、`AudioStop` 欠落時のメモリ枯渇を防ぐ。
4. **`compose.yaml` の運用ガード**：
   - `logging`（`json-file`, `max-size: "10m"`, `max-file: "3"`）を追加して長期常駐時のログ肥大を防止。

### 4.2 TTS 日本語処理の改善設計（Phase 2 実装済み）

#### 主要設計ポイント
1. **`chibi-yomi-words 3` 正式対応 ＋ ホットリロード**：
   - 上流 `chibi-yomi`（2026-12-24 追加）の `chibi-yomi-words 3` 形式と `Words.with_words()` を活用。起動時の標準 `words.tsv`（`base_words`）をスナップショット保持し、`HotReloadCustomWords` が `custom_words.tsv` の追加・編集・削除を検知したときだけ原子的に `reader.words` を再構築する。
   - ヘッダなし形式（`表記<TAB>ヨミ`）と `chibi-yomi-words 3` ヘッダ付きの両方を自動受理。不正行は警告ログを出してスキップし、サーバーを止めない。
2. **TTS 向け日本語前処理層（`wyoming-chibi-tts/tts_text.py`・`preprocess_text` で ON/OFF 可）**：
   - **LLM 出力耐性**：Markdown（コードブロック、`**強調**`、見出し `#`、箇条書き、引用、表、`[text](url)` / 生 URL）や絵文字を安全に整形・除去し、空になった場合はモデル呼び出しを省略して即無音フォールバック。
   - **HA 頻出表記の外科的補助**：実測で読み落ちが確定した負数記号（`-0.3度` → `マイナス0.3度`、日付 `2026-12-31` や範囲 `10-20` や `GPIO-12` は除外）、`chibi-yomi` 内蔵 `UNITS` に無い `℃`/`°C`・`%`・`hPa`・`kWh`/`kW`/`W`・`mm/h`・`km/h`・`m/s`・`ppm`/`ppb`・`dB`・`μg/m3`、および時刻 `HH:MM(:SS)` に限定して正規化する。
3. **永続 JSONL 発話ログ ＆ `Reading.tokens` 可視化**：
   - `shared/wyoming_ja_common/transcript_logger.py` を `RotatingJsonlLogger` 基盤へ汎用化し、`TtsUtteranceJsonlLogger` を追加（`log_utterances` / `log_utterances_max_kb` / `log_readings`）。コンテナ再起動後も `/logs/chibi-utterances.jsonl`（HAOS: `/share/chibi-tts/utterances.jsonl`）に `raw`・`cleaned`・`sentences`・`audio_sec`・`ttfa_ms`・`total_ms`・`status`・任意で `readings`（`Reading.tokens`）を永続保存。
4. **文単位ストリーミング配信（TTFA 短縮）＋ 文間ポーズ制御**：
   - `sentences(finished(text))` で分割し、`yomi.read()` → `model_input()` → `utterance()` を 1 文ずつ実行して即 `AudioChunk` 送出。文間ポーズ（`sentence_pause_ms`、既定 120 ms）と文単位のピーク制限（`PEAK_LIMIT=0.99`、超過時のみ減衰）で自然な音量バランスを保つ。
5. **ネイティブ韻律パラメータ ＆ 話者動的化**：
   - `pitch_range`（抑揚幅 `0.0〜3.0`）と `pitch_shift`（対数 F0 シフト `-0.5〜0.5`）をオプション露出。
   - `resolve_available_voices(model)` で `model.config.voices` から動的取得する。

---

## 5. 品質保証・テスト戦略（AI 主導開発・3 環境運用前提）

AI に実装を任せ、人間の目が行き届きにくい前提で品質を守るため、**「AI の自己申告を信じず、機械的な不変条件と実測値でゲートをかける」** 5 層構成を採用します。

### 5.1 5 つの品質ゲート

| ゲート | 対象・検証内容 | モデル要否 | 導入 Phase |
| :--- | :--- | :---: | :---: |
| **1. 静的整合・コントラクト検証** | `sync_shared.py --check`、`config.yaml` / `translations/{en,ja}.yaml` / `server.py`（`DEFAULT_OPTIONS`, `ENV_SPECS`, `version`） / `compose.yaml` / `.env.example` の整合チェック（意図的差分は明示管理）、`ruff` | 不要 | Phase 1（CI は Phase 3） |
| **2. ゴールデン回帰テスト** | STT：誤認識補正（正例）＋誤爆防止ガード（負例：`おっと`, `あの電気`, `おはよう`, 4 モーラ除外等）。TTS：前処理回帰＋実 `chibi-yomi` の読み・アクセント回帰（`@unittest.skipUnless`） | 一部不要 / `chibi-yomi` のみローカル | Phase 1〜2 |
| **3. 波形サニティ ＆ TTS→STT 往復検証** | `scripts/eval_local.py` で代表 10〜20 文を合成し、RMS・クリップ・NaN・音声長・TTFA を検査＋再生用 WAV 書き出し。合成音声を Kanaria / Haas へ流す **ラウンドトリップ比較表** と前回 JSON 差分を出力 | 実コンテナ要 | Phase 1 |
| **4. 異常系・並列・Fail-open テスト** | 空文字・絵文字のみ・長文・壊れた TSV・0 バイト音声・48 kHz ステレオ・同時接続・HA 認証失敗・辞書削除・`speech.cpp` 異常終了からの復帰 | 不要（モック） | Phase 1〜2 |
| **5. 実機パフォーマンス・メモリ回帰** | 代表文の連続実行による TTFA・推論時間・RTFx・RSS メモリ推移の記録（前回値との比較） | 実コンテナ要 | Phase 1〜3 |

### 5.2 3 環境の役割分担

| 環境 | アーキテクチャ / 形態 | 役割 |
| :--- | :--- | :--- |
| **Proxmox（x86-64）** | `amd64` / Docker Compose | **主戦場のテスト＆品質ラボ**（`unittest`、3 サービス同時起動、`eval_local.py` による往復比較・ベースライン計測） |
| **Orange Pi 5（RK3588）** | `aarch64` / Docker Compose | **ARM64 本番稼働＆実測検証**（ARM64 wheel、`speech.cpp` `GGML_NATIVE=ON` ビルド、実測レイテンシ確認） |
| **Raspberry Pi（HAOS）** | `aarch64` / HAOS アドオン | **HAOS 受け入れ検証**（上記 2 環境を通過した変更を反映し、`options.json`・`/share/`・Supervisor Discovery・`homeassistant_api` を確認） |

### 5.3 ローカル手動確認 → 段階的自動化への移行設計
- **Phase 1（ローカル手動＋人の目・耳で確認）**：`eval_local.py` は終了コードと JSON/Markdown レポートを出力する設計にしておき、まず人が 2〜3 分で差分と WAV を確認しながら妥当な基準値を掴む。
- **Phase 2→3（軽量クラウド CI）**：安定したモデル不要テスト・コントラクト検証・`ruff` をそのまま `.github/workflows/ci.yml` へ昇格。
- **Phase 3（自宅実機の自動検証）**：公開リポジトリのセキュリティ確保のため、**Self-hosted Runner の直結は行わず**、自宅側（Proxmox / Orange Pi 5）から自分の特定ブランチだけを Pull してビルド＆`eval_local.py` を回す **Pull 型**（または Private ミラー）を採用する。

---

## 6. 意思決定ログ（ADR：Why と「あえてやらないこと」）

| ID | 決定事項 | 理由（Why） | 再検討条件（反証条件） |
| :--- | :--- | :--- | :--- |
| **ADR-01** | ルールベース優先＋LLM フォールバック前提で設計する | 全発話 LLM 丸投げはトークン・遅延・HA ローカル制御の確定性で破綻しやすいため（特に日本語） | HA の会話エンジンやローカル LLM の遅延・確定性がルールベースと同等水準に達した場合 |
| **ADR-02** | `shared/wyoming_ja_common/` のベンダリング運用を維持する | HAOS Supervisor はアドオンディレクトリ外からの `COPY` やシンボリックリンクを許可しないため | HAOS アドオン配布を終了し、独立 Docker 専用リポジトリへ完全移行する場合 |
| **ADR-03** | 辞書・リスト系は `/dic`・`/share` ファイル運用へ一本化する | 複数行リストの `.env` 管理は壊れやすく、両環境で同一辞書ファイルを使い回す方がメンテコスト最小のため | Docker 環境でファイルマウントを使えない制約が生じた場合 |
| **ADR-04** | TTS フロントエンドは `chibi-yomi` を維持し、辞書ベース（Haqumei 等）へ全面差し替えしない | 上流ベンチマークで数字（85.4% vs 57.0%）と英単語（83.5% vs 57.3%）に大きな優位性があり、残り 2〜3% の固有名詞は `words 3` 辞書で補う方がスマートホーム用途で合理的 | `chibi-yomi` の開発停止や、数字・英単語含めて明確に上回る軽量代替が登場した場合 |
| **ADR-05** | Public リポに自宅 Self-hosted Runner を直結しない | 第三者フォーク PR 経由で自宅 LAN 上に任意コード実行を許す重大なセキュリティリスクがあるため | リポジトリを Private 化するか、検証用 Private ミラーを分離した場合 |
| **ADR-06** | 以下の 3 項目は当面保留とする：<br>① `audio.py` リサンプリング高度化<br>② Kanaria ホットワード動的リロード<br>③ GHCR イメージ配布 | ① Wyoming 標準 16 kHz 入力では素通り、② 再起動で実用上十分、③ `GGML_NATIVE=ON` ローカルビルドの性能と Docker キャッシュ効率が良好なため | ① 48 kHz 入力や実環境雑音で認識劣化を実測、② HA エンティティ更新頻度増大、③ ビルド時間が運用ボトルネックになった場合 |

---

## 7. 実装ロードマップ ＆ 現在地ステータス

| フェーズ | 主な内容 | 受け入れ基準（DoD） | ステータス |
| :--- | :--- | :--- | :---: |
| **Phase 0**<br>設計・引き継ぎ基盤 | `AGENTS.md`、`docs/DESIGN.md`（本書）、`.gitignore` 拡充（`dic/`, `eval_out/`, `eval_wavs/`） | コード無変更でドキュメントと現実のソースが一致し、別の AI が迷わず引き継げること | **完了（PR #3）** |
| **Phase 1**<br>品質テスト基盤 ＋ ローカル評価 ＋ 運用ガード | モデル不要テスト大幅拡充（設定コントラクト・STT 誤爆ガード・ファジー・HA 同期・各 `server.py`・TTS `NothingToSay` 修正）、`scripts/eval_local.py`、上流 SHA ピン留め・`HF_HOME`・STT バッファ上限・`compose.yaml` ログ設定 | `unittest` 全 46 件 PASS（Proxmox `REQUIRE_FULL_TESTS=1`）、3 コンテナ全ビルド＆`healthy`、`eval_local.py` ベースライン取得完了 | **完了（PR #4）** |
| **Phase 2**<br>TTS 日本語処理強化 ＋ 永続 JSONL ログ | `chibi-yomi-words 3`＋ホットリロード、HA/LLM 向け外科的前処理層、永続 JSONL ログ（`chibi-utterances.jsonl`）＆ `Reading.tokens`、文単位ストリーミング＋文間ポーズ、`pitch_range`/`pitch_shift`・話者動的化、TTS ユニット＆`chibi-yomi` 回帰テスト、ドキュメント最新化 | Phase 1 ベースラインとの比較で `-0.3度` 修正・長文 TTFA 短縮・デグレゼロを Proxmox ＆ Orange Pi 5 でローカル確認 | **実装完了（実機検証待ち）** |
| **Phase 3**<br>段階的自動化 | GitHub Actions 軽量 CI（`.github/workflows/ci.yml`）、必要に応じて自宅 Pull 型自動検証 | PR ごとに軽量テスト・コントラクト検証・`ruff` が自動実行されること | 未着手 |
