# スキーマ詳細パススルー

## 目的

モデルパラメータのJSON Schema情報（enum, default, minimum, maximum等）を完全に保持し、LLMがパラメータ制約を正確に理解できるようにします。

## 背景

fal.ai Platform API から取得される OpenAPI 3.0 スキーマには、パラメータの型・説明以外にも多くの制約情報が含まれています。これらを欠落させると、LLMが不正な値を生成するリスクがあります。

## パススルー対象フィールド

| フィールド | 説明 | 例 |
|-----------|------|-----|
| `enum` | 選択肢リスト | `["1:1", "16:9", "9:16"]` |
| `default` | デフォルト値 | `28` |
| `minimum` | 最小値 | `1` |
| `maximum` | 最大値 | `50` |
| `minLength` | 最小文字数 | `1` |
| `maxLength` | 最大文字数 | `4096` |
| `pattern` | 正規表現パターン | `"^[a-z0-9-]+$"` |
| `items` | 配列要素の型 | `{"type": "string", "enum": [...]}` |
| `format` | フォーマット指定 | `"uri"`, `"date-time"` |
| `examples` | 使用例 | `["a cat", "sunset"]` |

## 実装

### Lazyモード (YAML)

全フィールドを直接保持:

```yaml
input:
  parameters:
    steps:
      type: integer
      description: "Number of inference steps"
      default: 28
      minimum: 1
      maximum: 50
    aspect_ratio:
      type: string
      description: "Output aspect ratio"
      enum:
        - "1:1"
        - "16:9"
        - "9:16"
        - "4:3"
        - "3:4"
    loras:
      type: array
      items:
        type: object
        properties:
          path:
            type: string
          scale:
            type: number
            default: 1.0
            minimum: 0.0
            maximum: 2.0
```

### 通常モード (SKILL.md)

人間が読みやすい形式に合成:

```markdown
- `steps`* (integer): Number of inference steps [default: 28, min: 1, max: 50]
- `aspect_ratio` (string): Output aspect ratio [options: ["1:1", "16:9", "9:16", "4:3", "3:4"]]
- `loras` (array): LoRA configurations
```

### 合成ルール

```
[default: X]        → default値がある場合
[options: [...]]     → enum値がある場合
[min: X, max: Y]    → minimum/maximum値がある場合
[options: [...]]     → items.enum値がある場合（配列型）
```

## OpenAPI $ref 解決

fal.ai Platform API の OpenAPI スキーマは `$ref` で他のスキーマを参照することがあります。generate_fal_skill.py は以下を処理します:

- `$ref` の再帰的解決
- 循環参照の検出と回避
- `oneOf` / `anyOf` のフラット化（最初のオプションを採用）
- `allOf` のマージ

## LLM活用シナリオ

### 1. enum選択

```yaml
aspect_ratio:
  type: string
  enum: ["1:1", "16:9", "9:16"]
```

LLMは `enum` を見て有効な値のみを提案。

### 2. 範囲制約

```yaml
steps:
  type: integer
  minimum: 1
  maximum: 50
  default: 28
```

LLMは範囲内の値を提案し、デフォルト値を知っている。

### 3. デフォルト値

```yaml
guidance_scale:
  type: number
  default: 3.5
```

LLMはオプションパラメータのデフォルト値を知り、変更が必要かどうか判断できる。
