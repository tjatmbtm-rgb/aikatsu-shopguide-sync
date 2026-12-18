# aikatsu-shopguide-sync

「アイカツ！アンコール 稼働状況・店舗ガイド」（https://aikatsu-shopguide.pages.dev/ ）の
店舗データを **日本時間 09:00〜22:00 のあいだ 30 分おき** に取得し直し、本番の D1 へ同期するための GitHub Actions 実行用リポジトリ。
（2026-12-18 に 15分おき・24時間から変更。夜間は D1 無料枠を消費するので止めている）

- 取得元: https://dcd.aikatsu.com/encore/shoplist/ （公式・一次情報のみ）
- 同期先: `POST https://aikatsu-shopguide.pages.dev/api/sync`（Bearer トークン認証）
- ページの再ビルドはしない（Cloudflare Pages のビルドを消費しない）

## 仕組み

| ファイル | 役割 |
| --- | --- |
| `fetch_shops.py` | 47都道府県の取扱店舗ページを取得し、店舗・住所・台数・各台のカード状態を抽出して `/api/sync` へ100店ずつ送る |
| `data/geocache.json` | 住所→座標（国土地理院）のキャッシュ。既知の住所はAPIを呼ばない |
| `.github/workflows/sync.yml` | `15,45 0-12 * * *`（UTC・日本時間 09:15〜21:45 の30分おき）と手動実行 |

- `concurrency: aikatsu-sync`（`cancel-in-progress: false`）で重複実行を防ぎ、`timeout-minutes: 8` で打ち切る。
- 前回の取得結果と座標キャッシュは Actions の cache（`data/`）で引き継ぐ。
  前回より取得件数が5%以上減った回は同期せずに終了する安全装置が働く
  （公式一覧が一時的に壊れたときに店舗を非掲載にしないため）。
- 依存パッケージなし（Python 3.11 標準ライブラリのみ）。

## 必要な Secret

| 名前 | 内容 |
| --- | --- |
| `AIKATSU_SYNC_TOKEN` | 本番 `SYNC_TOKEN`（Cloudflare Pages の secret）と同じ値 |

登録:

```sh
gh secret set AIKATSU_SYNC_TOKEN -R tjatmbtm-rgb/aikatsu-shopguide-sync
```

## 手動実行

```sh
gh workflow run sync.yml -R tjatmbtm-rgb/aikatsu-shopguide-sync
gh run list --workflow sync.yml -R tjatmbtm-rgb/aikatsu-shopguide-sync --limit 3
gh run view <run-id> -R tjatmbtm-rgb/aikatsu-shopguide-sync --log
```

同期結果は https://aikatsu-shopguide.pages.dev/api/shops の `syncedAt` で確認できる。

## 運用メモ

- 実行結果（2026-12-09 初回テスト）: `success`、約2分30秒（取得だけで約140秒）。
- GitHub の仕様で、**public リポジトリは60日間コミットなどの活動がないと定期実行が自動停止する**。
  止まったときは Actions タブの「Enable workflow」で再開できる（`gh workflow enable sync.yml`）。
- 定期実行は遅延することがある（GitHub の無料枠は数分〜十数分ずれる場合がある）。

## 注意

- このリポジトリは public。トークン・秘密情報・内部パスは置かない。
- 公式サイトへのアクセスは `--delay 0.3`（0.3秒間隔）を守る。間隔を詰めない。
- サイト本体（HTML / Functions / スキーマ）はここにはない。別リポジトリ／ワークスペース側で管理している。
