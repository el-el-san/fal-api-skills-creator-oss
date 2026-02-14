ユーザー応答は日本語で実施

# fal-api-skills-creator

fal.ai モデル用の Claude Code Skills を自動生成するツール。

## 開発ガイドライン

- Python 3.10+ 必須
- `queue_daemon.py` の `--background` オプションは POSIX のみ（os.fork 使用）
- 全スクリプトで `logging` モジュールを使用（`print` ではなく）
- 生成スキルの共有スクリプト（fal_api_call.py 等）はシンボリックリンクで参照
- fal.ai ステータス値は大文字: `IN_QUEUE`, `IN_PROGRESS`, `COMPLETED`, `FAILED`
- 設定は `queue_config.yaml` で管理、環境変数 `FAL_QUEUE_*` でオーバーライド可能
