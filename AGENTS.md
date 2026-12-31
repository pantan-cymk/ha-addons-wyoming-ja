# AGENTS.md — AI 開発・引き継ぎ運用ガイド

このリポジトリ（`ha-addons-wyoming-ja`）は、Home Assistant OS（HAOS）および独立 Docker コンテナ（Orange Pi 5 / Proxmox 等）上で、**完全ローカル・CPU のみ・低遅延**で日本語音声アシスタント（Assist）を動かすための Wyoming Protocol サーバー群（Kanaria STT / Haas STT / Chibi TTS）を提供します。

## 1. アーキテクチャの大前提（必読）

- **ハイブリッド Assist 思想**：すべての発話を最初から LLM へ丸投げするのではなく、**日常の 8〜9 割はルールベース（HA カスタムセンテンス・ローカル処理）で確定・低遅延・ゼロトークンに処理し、拾えない 1〜2 割だけを LLM（ローカルオフロードまたはクラウド）へ逃がす**構成を前提としています。
- **本リポジトリの責務**：すべてクラウド任せにする大味なアプローチでは埋められない、低遅延・確定的・ローカル完結の日本語音声基盤を担います。
  - **STT 側**：ルールベースのヒット率を落とさないこと（誤変換・フィラー残留で無駄に LLM へ落ちないこと、かつ正常発話を誤爆で壊さないこと）。
  - **TTS 側**：ルールベースの短文応答（部屋名・家電名・単位・時刻の正確な読み）と、LLM フォールバックの長文応答（Markdown/絵文字耐性・文単位ストリーミングによる TTFA 短縮）の両方を破綻なく読み上げること。

## 2. 作業開始前に必ず読むファイル

新しいセッションや別の AI が引き継ぐ際は、コードを触る前に必ず次の順で確認してください。

1. `AGENTS.md`（本ファイル：不変ルール・禁止事項・必須手順）
2. `docs/DESIGN.md`（現行の内部設計 As-Is、改善設計 To-Be、意思決定ログ Why、現在地ステータス表）
3. 変更対象サービスの `server.py`、`config.yaml`、`DOCS.md`、および `DOCKER.md`

## 3. 共通モジュールの正本とベンダリング規約

Home Assistant OS Supervisor は各アドオンディレクトリ単体（例：`wyoming-kanaria-stt/`）をビルドコンテキストとするため、外部ディレクトリの `COPY` やシンボリックリンクが使えません。そのため共通コードはベンダリングで運用しています。

- **正本**：`shared/wyoming_ja_common/`
- **ベンダリング先**：`wyoming-{kanaria-stt,haas-stt,chibi-tts}/wyoming_ja_common/`
- **ルール**：
  - `wyoming-*/wyoming_ja_common/` 配下を直接編集しない。必ず `shared/wyoming_ja_common/` を編集する。
  - 編集後は必ず同期スクリプトを実行し、差分がないことを確認する：
    ```bash
    python3 scripts/sync_shared.py
    python3 scripts/sync_shared.py --check
    ```
  - 配信対象モジュール一覧（`STT_MODULES` / `TTS_MODULES`）を変更する場合は、`scripts/sync_shared.py` と `tests/test_shared_sync.py` を合わせて更新する。

## 4. 絶対禁止事項（Do Not リスト）

1. **ベンダリング構造の破壊禁止**
   - `shared/wyoming_ja_common/` のベンダリングを「重複削減」の名目でシンボリックリンクや `COPY ../shared` に書き換えない（HAOS ビルドが失敗します）。
2. **根拠のない依存バージョン・ピン留め解除禁止**
   - `sudachipy==0.7.0` と `sudachidict-small==20261015` の組み合わせ（辞書形式 V1 互換）、`onnxruntime>=1.23.0,<1.25`（Intel N100 / AMD 向け INT8 MatMul 退行回避）、およびピン留めされた上流 Git リファレンスを、実機検証なしに最新化・解除しない。
3. **テストの期待値を勝手に緩めない・消さない**
   - 実装を通す目的で、既存の誤爆防止ガード（例：`おっと`、`あの電気`、`おはよう`、`おやすみ`、4 モーラ以下のファジー除外）やゴールデンテストの期待値を削除・緩和しない。
4. **スキップされたテストを「全件通過」と誤認しない**
   - `tests/` には `numpy` / `sudachipy` / `chibi-yomi` 等の環境依存テスト（`@unittest.skipUnless`）が含まれる。実行結果に `skipped=` がある場合は、**何がスキップされ何が未検証か**を必ず明示して報告する。
5. **公開リポジトリへの私物・機密情報の混入禁止**
   - 自宅固有の部屋名・家族名・住所・IP アドレス・トークン・実マイク録音 WAV をコミットしない。
   - `.env`、`dic/`、`logs/`、`eval_out/`、`eval_wavs/` はローカル専用（`.gitignore` 管理）とする。テストデータやサンプルには匿名化・汎用化した文面のみ使う。
6. **Public リポジトリへの Self-hosted Runner 直結禁止**
   - このリポジトリは公開（Public）リポジトリのため、自宅の Proxmox や Orange Pi 5 を GitHub Actions の Self-hosted Runner として直接接続しない（第三者フォーク PR 経由の任意コード実行リスクがある）。自宅側での自動検証は Pull 型または Private ミラーで行う。
7. **フロントエンドの独断差し替え・過剰な正規表現変換の禁止**
   - `chibi-yomi` を辞書ベース（Haqumei / Open JTalk 等）へ丸ごと差し替えたり、TTS 前処理で数字を無差別に漢数字へ置換するような過剰変換を入れない（理由は `docs/DESIGN.md` の ADR を参照）。

## 5. 設定・辞書の運用規約

- **辞書・リスト運用の統一**：
  - 辞書・リスト系（`hotwords.txt` / `keywords.txt` / `replace.tsv` / `custom_words.tsv`）は **HAOS（`/share/`）と Docker（`/dic/`）のファイル運用を正道** とし、両環境で同じ辞書ファイルを使い回してメンテコストを下げる。
  - Docker の `compose.yaml` / `.env.example` に複数行リスト環境変数（`LEADING_FILLERS` / `REPLACEMENTS` / `KEYWORDS`）を無理に追加しない。HAOS 互換のための既存 UI オプションとの差分は、設定コントラクトテスト上で「意図的な差分」として管理する。
- **TTS カスタム辞書（`custom_words.tsv`）の形式**：
  - 既存のヘッダなし形式（`表記<TAB>ヨミ`、アクセント核 `'` 指定可）を標準とし、先頭に `chibi-yomi-words 3` が記述されているファイルも自動受理する後方互換方針を維持する。

## 6. 変更時の必須手順・チェックリスト

### ブランチと PR 運用
- `main` ブランチへ直接コミットしない。作業用ブランチ（例：`feat/...`, `fix/...`, `test/...`, `docs/...`）を切って PR を作成する。

### コミット前に必ず実行するコマンド
```bash
python3 scripts/sync_shared.py --check
python3 -m unittest discover -s tests -v
```

### 設定追加・仕様変更・リリース時の整合チェックリスト
変更内容に応じて、以下が食い違わないよう必ず同期してください。

- [ ] `shared/wyoming_ja_common/` を変更した場合、`scripts/sync_shared.py` を実行済み
- [ ] オプションを追加・変更した場合、以下のすべてを同期済み：
  - `wyoming-<service>/config.yaml`（`options` と `schema`）
  - `wyoming-<service>/translations/en.yaml` および `ja.yaml`
  - `wyoming-<service>/server.py`（`DEFAULT_OPTIONS` と `ENV_SPECS`）
  - `compose.yaml` および `.env.example`（Docker 共通対象の場合）
  - `wyoming-<service>/DOCS.md` および `DOCKER.md`
- [ ] HAOS アドオンとしてリリースする変更の場合、`config.yaml` の `version`、`server.py` の `ADDON_VERSION` / `SERVICE_VERSION`、`CHANGELOG.md` を合わせて更新済み
- [ ] 設計やロードマップの現在地が変わった場合、`docs/DESIGN.md` の該当セクションとステータス表を更新済み

## 7. 実機検証環境の役割分担

- **Proxmox（x86-64 / Docker）**：日常の高速ビルド・`unittest`・3 サービス同時起動・品質評価スクリプト実行の主戦場
- **Orange Pi 5（ARM64 / Docker）**：ARM64 向けビルド確認（`speech.cpp` `GGML_NATIVE=ON`、依存 wheel）・実測レイテンシ検証
- **Raspberry Pi（HAOS）**：上記 2 環境を通過した変更の最終受け入れ（Supervisor Discovery、`options.json`、`/share/`、`homeassistant_api` 権限の確認）
