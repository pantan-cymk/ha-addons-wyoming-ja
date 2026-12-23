# Changelog

## 0.1.0

- 初回リリース（Haas-ja-v1.5 GGUF + speech.cpp による Wyoming STT サーバー）
- 量子化選択（`q4_k` / `q5_k` / `q6_k` / `q8_0` / `f16`）、出力スタイル切替（`intended` / `verbatim`）、フォーカスモード自動エンロール対応
- カスタム語彙（`keywords` + `/share/haas-stt/keywords.txt` ホットリロード）および 3 層日本語クレンジング対応
