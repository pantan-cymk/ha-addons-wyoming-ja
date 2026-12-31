# 独立 Docker コンテナでの利用ガイド

本リポジトリは Home Assistant OS（HAOS）アドオン互換を完全に維持したまま、**Orange Pi 5 Plus（RK3588）や Proxmox 9 上の Linux 環境**などで独立した Docker コンテナ（`docker compose`）として稼働させるデュアルモードに対応しています。

## HA アドオンモードとの自動判別

各サービスの `server.py` は起動時に実行モードを自動判定します。

| モード | 判定条件 | 設定ソース | 辞書 / ログ / 話者パス | HA エンティティ同期 |
| :--- | :--- | :--- | :--- | :--- |
| **`ha_addon`** | `APP_MODE=ha_addon`、または `/data/options.json` 存在 / `SUPERVISOR_TOKEN` 設定 | `/data/options.json`（明示 ENV があれば上書き） | `/share/stt-dic/*`（旧パスフォールバック含む）、`/share/chibi-tts/custom_words.tsv`、`/share/{kanaria,haas}-stt/transcripts.jsonl`、`/share/chibi-tts/utterances.jsonl`、`/share/haas-stt/speaker.{wav,gguf}` | `ws://supervisor/core/websocket`（`SUPERVISOR_TOKEN`） |
| **`docker`** | 上記以外（`compose.yaml` では `APP_MODE=docker` を明示） | 環境変数のみ | `/dic`（`:ro`）、`/logs` | `ws(s)://<host>/api/websocket`（`HA_URL`＋`HA_TOKEN`） |

`docker` モードでは Supervisor discovery（`http://supervisor/discovery`）は実行されず、`HA_URL` / `HA_TOKEN` 未設定時は警告やクラッシュなしでオフライン（手動辞書のみ）動作します。

---

## クイックスタート（ローカルビルド）

```bash
# 1. 環境変数テンプレートをコピーして編集
cp .env.example .env

# 2. 共有辞書ディレクトリを準備（必要に応じてサンプルを配置）
mkdir -p dic logs
cp examples/stt-dic/* dic/

# 3. 起動したいプロファイルを選んでビルド・起動
#    default = kanaria-stt + chibi-tts
#    kanaria = kanaria-stt のみ
#    haas    = haas-stt のみ
#    chibi   = chibi-tts のみ
#    all     = 3 サービスすべて
docker compose --profile all up -d --build
```

### 既定のホスト公開ポート

Kanaria と Haas を同時起動して比較できるよう、ホスト側ポートを分離しています（コンテナ内はいずれも `10300` / `10200`）。

| サービス | ホスト既定ポート | コンテナ内ポート | 環境変数 |
| :--- | :--- | :--- | :--- |
| `kanaria-stt` | `10300` | `10300` | `KANARIA_HOST_PORT` |
| `haas-stt` | `10301` | `10300` | `HAAS_HOST_PORT` |
| `chibi-tts` | `10200` | `10200` | `CHIBI_HOST_PORT` |

### Home Assistant への登録

1. Home Assistant の **「設定」→「デバイスとサービス」→「統合を追加」→「Wyoming Protocol」** を開きます。
2. Docker ホストの IP / ホスト名とポート（`10300` / `10301` / `10200`）をそれぞれ登録します。
3. **「設定」→「音声アシスタント」** の Assist パイプラインで STT / TTS を選択します。

---

## 主な設定項目（Docker モード）

全環境変数と既定値の一覧は [`.env.example`](./.env.example) を参照してください。

### 1. HA エンティティ自動同期（任意）

Home Assistant のプロフィール画面から **長期アクセストークン（LLAT）** を発行し、`.env` に設定します。

```dotenv
SYNC_HA_ENTITIES=true
HA_URL=http://192.168.1.10:8123
HA_TOKEN=eyJ...
```

- `http://` → `ws://.../api/websocket`、`https://` → `wss://.../api/websocket` へ自動変換されます。
- WebSocket URL を直接指定したい場合は `HA_WS_URL` を設定してください。
- 取得した語彙は各コンテナの `/data/ha_entities_cache.json` にキャッシュされます。

### 2. 外部辞書・ログ・Haas Focus Mode

- `./dic` は全コンテナへ読み取り専用（`/dic:ro`）でマウントされます：
  - `hotwords.txt`（Kanaria ホットワード＋STT 共通読み/ファジー補正。デコード時ブースト反映は**再起動必要**、読み/ファジー補正は**再起動不要**で自動反映）
  - `keywords.txt`（Haas カスタム語彙＋STT 共通読み/ファジー補正、再起動不要）
  - `replace.tsv`（STT 共通置換辞書、再起動不要）
  - `custom_words.tsv`（Chibi TTS カスタム読み辞書。`chibi-yomi-words 3` 対応・漢字/略語/アクセント核 `'` 可・**再起動不要で自動反映**）
  - `speaker.wav` / `speaker.gguf`（Haas Focus Mode 入力、再起動で反映。`HAAS_FOCUS_MODE=true` 時、生成キャッシュ `focus.gguf` は書込可能な `/data/voices/` に保存）
- `./logs` は全コンテナへ読み書き可能（`/logs`）でマウントされます（1 世代サイズローテーション `.1`・Fail-open）：
  - `LOG_TRANSCRIPTS=true` 時：`kanaria-transcripts.jsonl` / `haas-transcripts.jsonl`
  - `CHIBI_LOG_UTTERANCES=true` 時：`chibi-utterances.jsonl`（`CHIBI_LOG_READINGS=true` で `Reading.tokens` も記録）

### 3. 環境別チューニング目安

- **Orange Pi 5 Plus（RK3588 / aarch64）**: 高性能コアに合わせて `KANARIA_THREADS=4` / `HAAS_THREADS=4` が目安。Haas の `q4_k` / `q5_k` も実用域です。
- **Proxmox 9（x86-64 VM / LXC）**: 割り当て vCPU に応じて `KANARIA_THREADS` / `HAAS_THREADS` / `CHIBI_THREADS`（各 `2〜4`）。
- **`HAAS_GGML_NATIVE`**: ローカルビルド最適化を活かすため既定は `ON`。別世代 CPU のマシンへビルド済みイメージを転送する場合のみ `OFF` に切り替えてください。

---

## ローカル 1 コマンド品質評価（`scripts/eval_local.py`）

3 サービス起動中（`docker compose --profile all up -d`）に標準ライブラリのみで実行でき、Chibi TTS の波形サニティ・TTFA・RTFx と、Kanaria / Haas への往復認識（CER・推論時間）を一覧比較できます。

```bash
python3 scripts/eval_local.py
# 実マイク録音 WAV も合わせて比較する場合（eval_wavs/ に *.wav を配置）
python3 scripts/eval_local.py --wav-dir eval_wavs
```

結果は `eval_out/<timestamp>/report.md`・`report.json`・試聴用 `wavs/` に保存され、前回実行（`eval_out/latest.json`）との差分が自動ハイライトされます。

---

## 開発時の共通モジュール管理

HAOS Supervisor のローカルビルド制約（各アドオンディレクトリ外を `COPY` できない／外部シンボリックリンク不可）を守るため、共通コードは次のように運用しています。

- **正本**: `shared/wyoming_ja_common/`
- **ベンダリング先**: `wyoming-{kanaria-stt,haas-stt,chibi-tts}/wyoming_ja_common/`

共通コードを編集したら、必ず同期スクリプトを実行し、テストを通してください。

```bash
python3 scripts/sync_shared.py
python3 scripts/sync_shared.py --check
REQUIRE_FULL_TESTS=1 python3 -m unittest discover -s tests -v
```
