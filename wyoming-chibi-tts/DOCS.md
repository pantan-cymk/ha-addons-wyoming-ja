# Home Assistant Add-on: Wyoming Chibi TTS

[simulacra-inc/chibi-tts](https://huggingface.co/simulacra-inc/chibi-tts) および [chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi)（Apache-2.0）を Home Assistant の Wyoming Protocol TTS サーバーとして動かすアドオンです。

24 kHz のクリアな日本語音声（話者 `mio` / `yamato`）を、CPU のみの省電力環境でも 1 秒未満の低遅延で合成できます。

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
  - モデル側がネイティブ速度指定に対応している場合はそのまま渡し、未対応の場合は声の高さを保つ WSOLA（タイムストレッチ）で速度調整を行います。
- **`threads`**（既定: `2`）
  - 音声合成に使用する PyTorch の CPU スレッド数。
- **`debug`**（既定: `false`）
  - デバッグログを出力します。

## カスタム読み辞書（`/share/chibi-tts/custom_words.tsv`）

英単語や固有名詞・自宅の部屋名などの読み方を調整したい場合は、`/share/chibi-tts/custom_words.tsv` を作成してタブ区切りで追記し、アドオンを再起動してください（`chibi-yomi` の標準 `words.tsv` の末尾に自動マージされます）。

```text
# 表記<TAB>読み（chibi-yomi の words.tsv 形式に準拠）
# 例:
# HomeAssistant	ホームアシスタント
```

## 独立 Docker コンテナで利用する場合

独立した Linux ホスト（Orange Pi 5 Plus / Proxmox 等）で `docker compose` 運用する場合は、カスタム読み辞書は `/dic/custom_words.tsv`（読み取り専用マウント）に配置し、コンテナを再起動して反映します。手順や環境変数一覧は [`../DOCKER.md`](../DOCKER.md) を参照してください。
