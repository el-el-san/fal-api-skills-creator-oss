# Lazyモード

## 目的

Lazyモードは、fal.aiスキル生成時のコンテキストウィンドウ消費を最小化するために設計されました。

### 背景・課題

オリジナル実装では、SKILL.mdに全パラメータの詳細情報を埋め込んでいました：

```markdown
## Input Parameters

- `prompt`* (string): Image prompt
- `lora_path` (string): LoRA model path
- `aspect_ratio` (string): Output aspect ratio [options: ["1:1", "16:9", ...]]
- `steps` (integer): Number of inference steps [default: 28, min: 1, max: 50]
  ...（数十のパラメータ）
```

モデルによっては数十のパラメータを持つため、SKILL.md読み込み時に大量のトークンを消費し、LLMのコンテキストウィンドウを圧迫していました。

### 解決アプローチ

- SKILL.mdには**パラメータ名と型のみ**を記載
- 詳細なパラメータ情報は**外部YAMLファイル**に分離
- LLMは実行直前に必要なYAMLのみを読み込む

## 最終要件

1. **初期コンテキスト削減**: SKILL.md読み込み時のトークン消費を大幅に削減
2. **実行時情報取得**: LLMがAPI実行前に必要な情報を取得できる
3. **自己完結型YAML**: YAMLファイル1つで実行方法まで理解できる
4. **後方互換性**: 通常モードも引き続きサポート

## 機能設計

### ディレクトリ構造

**通常モード:**
```
.claude/skills/<model-name>/
├── SKILL.md              # 全パラメータ詳細含む（大）
├── queue_config.yaml
├── scripts/
│   ├── fal_api_call.py
│   ├── queue_client.py
│   ├── queue_protocol.py
│   └── <model_name>.py
└── references/
    └── model_config.json
```

**Lazyモード:**
```
.claude/skills/<model-name>/
├── SKILL.md              # パラメータ名のみ（小）
├── queue_config.yaml
├── scripts/
│   ├── fal_api_call.py
│   ├── queue_client.py
│   ├── queue_protocol.py
│   └── <model_name>.py
└── references/
    ├── model_config.json
    └── tools/
        └── <model-name>.yaml  # 全パラメータ詳細 + 使用例
```

### SKILL.md のサイズ比較

| モード | パラメータ数 | SKILL.md サイズ | 削減率 |
|--------|-------------|----------------|--------|
| 通常 | 20パラメータ | ~5,000トークン | - |
| Lazy | 20パラメータ | ~500トークン | ~90% |
| 通常 | 50パラメータ | ~15,000トークン | - |
| Lazy | 50パラメータ | ~600トークン | ~96% |

### YAMLファイルの構造

```yaml
_usage:
  description: "How to execute fal-ai/flux/dev (run from project root)"
  bash: |
    python .claude/skills/fal-ai-flux-dev/scripts/fal_api_call.py \
      --model-id fal-ai/flux/dev \
      --args '{"prompt": "a cat"}' \
      --output ./output
  wrapper: "python .claude/skills/fal-ai-flux-dev/scripts/fal_ai_flux_dev.py --args '{...}'"
  options:
    "--model-id, -m": "fal.ai model ID"
    "--args, -a": "Submit arguments (JSON string)"
    ...

input:
  required:
    - prompt
  parameters:
    prompt:
      type: string
      description: "Image prompt"
    steps:
      type: integer
      description: "Number of inference steps"
      default: 28
      minimum: 1
      maximum: 50
    aspect_ratio:
      type: string
      description: "Output aspect ratio"
      enum: ["1:1", "16:9", "9:16", "4:3", "3:4"]

output:
  images:
    type: array
    description: "Generated images"
  seed:
    type: integer
    description: "Random seed used"
```

### LLMの読み込みパターン

1. SKILL.mdを読む → モデル概要・認証方法・CLI基本を把握
2. 必要なパラメータの確認 → `references/tools/<model>.yaml` を読む
3. パラメータを確認してコマンドを構築
4. fal_api_call.py または ラッパースクリプトで実行

## 使い方

```bash
# Lazyモードでスキル生成
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev \
  --lazy

# 通常モード
python .claude/skills/fal-skill-creator/scripts/generate_fal_skill.py \
  --model-id fal-ai/flux/dev
```

## 技術的注意事項

- `_usage` セクションのキー名はアンダースコア始まり（通常のパラメータと区別）
- YAMLファイルには `enum`, `default`, `minimum`, `maximum`, `items` 等のJSON Schema フィールドがパススルーされる
- `pyyaml` が未インストールの場合、JSON形式にフォールバック
