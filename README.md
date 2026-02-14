# fal.ai API Skills Creator

fal.ai のモデルIDを指定するだけで、そのモデル用の Claude Code Skill を自動生成するツールです。fal.ai REST Queue API を直接使用し、キューデーモンによる並列数制限・レート制限を備えています。

## 公開対象

- このリポジトリで最終公開対象とするスキルは `fal-skill-creator` のみです。
- `generate_fal_skill.py` が生成する `.claude/skills/<model-name>/` は生成物扱い（公開対象外）です。

## 主な機能

- モデルIDから Platform API (OpenAPI 3.0) 経由でスキーマを取得し、スキルを自動生成
- Lazyモードで `SKILL.md` を軽量化し、詳細定義は YAML に分離
- JSON Schema の詳細（`enum` / `default` / `minimum` / `maximum` 等）をパススルー保持
- fal.ai REST Queue API (submit → status → result) パターンを自動化
- キューデーモンによる並列数制限・レート制限で安定運用
- 出力パス戦略（`--output` / `--output-file` / 拡張子自動検出 / 重複回避 / ログ保存）
- ダウンロードサイズ上限（1ファイルあたり 100MB）
- 共有スクリプトを symlink（既定）または copy（`--standalone`）で生成可能
- 公開/配布する生成スキルでは `--standalone` を推奨（symlink 依存を回避）
- 公開用には `--public` を利用可能（`--standalone` 強制 + 生成物ツリー全体の symlink 残存チェック + Python キャッシュ除去）
- キューデーモンのランタイムディレクトリを 0700 で強制し、所有者/権限を検証（ローカル IPC の誤公開防止）
- ソケットの stale パス削除は socket/symlink のみ許可（誤削除防止）

## 必要環境

- Python 3.10+
- 依存ライブラリ: `requests`, `pyyaml`
- 任意: `fal_client`（ローカルファイルのアップロード補助）
- 環境変数: `FAL_KEY`（fal.ai API キー — [fal.ai Dashboard](https://fal.ai/dashboard/keys) で取得）
- セキュリティ推奨: API キーは `FAL_KEY` に設定（`--api-key` は既定で無効。移行目的でのみ `FAL_ALLOW_API_KEY_ARG=1` で一時有効化）

```bash
pip install requests pyyaml
# 任意
pip install fal_client
```

## 使い方

### 1) スキル生成

```bash
# モデルIDからスキルを生成
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev

# Lazyモード（コンテキスト節約）
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev --lazy

# 共有スクリプトをコピーして自己完結スキルとして生成
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev --standalone

# 公開用（standalone 強制 + 生成物ツリー全体の symlink 検証）
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev --public

# 複数モデル
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev \
  --model-id fal-ai/flux/schnell
```

### 2) モデル検索

```bash
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --search "flux" --category "text-to-image"
```

### 3) キューデーモン起動

```bash
python .claude/skills/fal-skill-creator/scripts/queue_daemon.py --background
```

> セキュリティ注意: `--runtime-dir` を変更する場合でも、実行時に所有者と 0700 権限チェックが入ります。共有ディレクトリは使用しないでください。

### 4) fal.ai API 直接実行

```bash
python .claude/skills/fal-skill-creator/scripts/fal_api_call.py \
  --model-id fal-ai/flux/schnell \
  --args '{"prompt": "a cat in a garden"}' \
  --output ./output
```

### 5) 生成されたスキルの実行

```bash
python .claude/skills/fal-ai-flux-dev/scripts/fal_ai_flux_dev.py \
  --args '{"prompt": "sunset over mountains"}' \
  --output ./output
```

### 6) キュー操作（状態確認 / 停止）

```bash
python .claude/skills/fal-skill-creator/scripts/queue_client.py --status
python .claude/skills/fal-skill-creator/scripts/queue_client.py --shutdown
```

## 生成されるスキル構成

```
.claude/skills/<model-name>/
├── SKILL.md
├── queue_config.yaml
├── agents/
│   └── openai.yaml           # UI metadata (display_name / prompt)
├── scripts/
│   ├── fal_api_call.py       # 既定: symlink / --standalone: copy
│   ├── queue_client.py       # 既定: symlink / --standalone: copy
│   ├── queue_protocol.py     # 既定: symlink / --standalone: copy
│   ├── queue_daemon.py       # 既定: symlink / --standalone: copy
│   └── <model_name>.py       # ラッパー (MODEL_ID プリセット)
└── references/
    ├── model_config.json      # {model_id, name, category, description}
    └── tools/                 # lazy mode のみ
        └── <model-name>.yaml  # 入力/出力スキーマ + 使用例
```

## アーキテクチャ

```
model_id → Platform API (OpenAPI 3.0) → スキーマ解析 → スキル生成
                                                          ↓
                                              fal_api_call.py
                                                   ↓
                                         queue_daemon.py (レート制限)
                                                   ↓
                                    POST queue.fal.run/{model_id}
                                         (fal.ai REST Queue API)
```

## 設定（並列・レート制限）

`queue_config.yaml` で同時実行数やレート制限を調整できます。

| 設定 | デフォルト | 説明 |
|------|-----------|------|
| `max_concurrent` | 2 | 同時実行数の上限 |
| `start_interval` | 1.0 | ジョブ開始間隔（秒） |
| `poll_interval` | 5.0 | ステータス確認間隔（秒） |
| `job_timeout` | 600 | ジョブタイムアウト（秒） |
| `global_rate_per_min` | 10 | グローバルレート制限 |
| `global_burst` | 5 | バースト許容量 |
| `model_rates` | {} | モデル別のレート制限 |

環境変数オーバーライド: `FAL_QUEUE_MAX_CONCURRENT`, `FAL_QUEUE_RATE_PER_MIN`, etc.

## 出力パス戦略（要点）

- `--output` は出力ディレクトリ
- `--output-file` は出力ファイルパス（`--output` 配下のみ、上書き許可）
- 拡張子は `--output-file` > `Content-Type` > URL の順で決定
- `--output-file` 未指定時は同名回避のため連番サフィックス付与
- ダウンロードは 1 ファイル 100MB 上限

## ドキュメント

- `docs/lazy-mode.md` - Lazyモードの詳細
- `docs/schema-passthrough.md` - JSON Schema パススルーの仕組み
- `docs/output-path-strategy.md` - 出力パス戦略
