# 同梱フォントについて

このディレクトリのフォントは、本リポジトリのコード（MITライセンス）とは
**別のライセンス**で配布されています。

## NotoSansCJKjp-Regular.otf

| 項目 | 内容 |
|------|------|
| フォント名 | Noto Sans CJK JP Regular |
| バージョン | 2.004 |
| 著作権表示 | © 2014-2021 Adobe (http://www.adobe.com/) |
| ライセンス | SIL Open Font License, Version 1.1 |
| ライセンス全文 | [LICENSE.txt](./LICENSE.txt) |
| 入手元 | https://github.com/notofonts/noto-cjk |

ライセンス種別は、フォントファイル自身に埋め込まれたメタデータ
（name テーブルの nameID 13 / 14）で確認しています。
`LICENSE.txt` は配布元の LICENSE ファイルをそのまま複製したものです
（2026-12-11 取得）。

## 同梱している理由

貸出履歴のPDF出力に [WeasyPrint](https://weasyprint.org/) を使用しており、
日本語を描画するにはCJKフォントが必要です。デプロイ先の Render の実行環境には
CJKフォントが含まれていないため、このフォントを同梱しないと
PDF内の日本語がすべて豆腐（□）になります。

フォントの読み込み箇所:

- 参照パス生成: `inventory/views.py` の `_pdf_font_url()`
- `@font-face` 宣言: `inventory/templates/inventory/rental_export_pdf.html`

なお `@font-face` は、WeasyPrint の仕様上、`write_pdf(stylesheets=[...])` に
渡したCSSに書いても無視されます。必ずテンプレート内の `<style>` に置いてください。
