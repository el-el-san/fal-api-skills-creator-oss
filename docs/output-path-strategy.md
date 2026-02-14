# 出力パス戦略

## 概要

fal.ai API の実行結果（画像、動画、音声等）のダウンロードと保存を直感的かつ堅牢に行うための出力パス戦略。

## CLI オプション

| オプション | 意味 | 上書き | 例 |
|-----------|------|--------|-----|
| `--output ./dir` | 出力ディレクトリ | × (連番) | `./output/` |
| `--output-file path` | 出力ファイルパス | ○ (許可) | `./results/image.png` |
| `--auto-filename` | 自動命名 | × (連番) | `{request_id}_{timestamp}.{ext}` |

## パス解決ルール

### 1. `--output-file` 指定時

```
--output-file ./results/my_image.png
→ ./results/my_image.png (上書き許可)

--output-file my_image.png --output ./results
→ ./results/my_image.png (上書き許可)

--output-file ../outside/image.png --output ./results
→ エラー（`--output` 配下のパスのみ許可）
```

### 2. `--auto-filename` 指定時

```
--auto-filename --output ./results
→ ./results/{request_id}_{timestamp}.{ext}

例: ./results/abc123_20240101_120000.png
```

### 3. デフォルト（どちらも未指定）

```
--output ./results
→ URLまたはContent-Dispositionからファイル名を推測
→ 同名ファイルが存在する場合: output.png → output_1.png → output_2.png
```

## 拡張子検出

優先順位:

1. `--output-file` で指定された拡張子
2. ダウンロードレスポンスの `Content-Type` ヘッダー
3. URLパスの拡張子
4. 検出不可の場合は警告表示

### Content-Type マッピング

| Content-Type | 拡張子 |
|-------------|--------|
| `image/png` | `.png` |
| `image/jpeg` | `.jpg` |
| `image/webp` | `.webp` |
| `video/mp4` | `.mp4` |
| `audio/mpeg` | `.mp3` |
| `application/pdf` | `.pdf` |
| ... | ... |

## 複数ファイル対応

fal.ai のモデルが複数のURLを返す場合（例: 複数画像生成）、全て自動でダウンロードされます。

### `--output-file` 指定時
```
--output-file result.png
→ result_1.png, result_2.png, result_3.png, ...
```

### デフォルト
```
→ URLまたはContent-Dispositionからファイル名を推測
→ 各ファイルに連番サフィックス（必要な場合）
```

### 戻り値

```json
{
  "download_urls": ["url1", "url2", "url3"],
  "saved_paths": ["path1.png", "path2.png", "path3.png"],
  "download_url": "url1",
  "saved_path": "path1.png"
}
```

- `saved_paths`: 全ファイルのパスリスト
- `saved_path`: 最初のファイルパス（後方互換性）

## URL抽出

レスポンスJSON内のURLは再帰的に抽出されます:

- ネストされたdict/list/JSON文字列を走査
- `http://` / `https://` で始まる文字列を検出
- API エンドポイント URL はフィルタ（`queue.fal.run`, `/requests/`, `/status` を除外）

## ダウンロード上限

- 1ファイルあたり **100MB** 上限
- `Content-Length` が上限超過なら保存前にエラー
- ヘッダーが無い/不正でも、ストリーミング中の実測サイズで上限超過を検知して停止

## ログ保存

| オプション | 保存先 | 内容 |
|-----------|--------|------|
| `--save-logs` | `{output}/logs/` | submit_request.json, submit_response.json, status_final.json, result_response.json |
| `--save-logs-inline` | 出力ファイルの隣 | `{filename}_submit_request.json` 等 |

## 運用ルール

- **プロジェクトルートから実行**: 相対パスはカレントディレクトリ基準
- `--output` のデフォルトは `./output`
- ディレクトリは自動作成される
