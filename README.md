# agent-paper-editor

面向「服务器上的 agent 改论文」场景的轻量论文编辑器：

- **双栏 PDF 对照阅读**：两个 PDF（如英文投稿版 + 中文审阅版）按章节/段落/数字锚点自动对齐，单击句子跳转到另一侧对应位置。
- **Overleaf 式在线编辑**：左侧编辑 `.tex`，右侧实时渲染编译后的 PDF（停止输入 1.2 秒自动保存 + 自动编译，也可手动编译）。
- **批注系统**：单击句子写批注，JSON 存储 + 每次变更自动导出 `ANNOTATIONS.md`，agent 可以直接读 Markdown 看批注、通过 HTTP API 改稿。

## 快速开始

```bash
pip install -r requirements.txt

# 1. 在你的论文仓库根目录放一份 papers.json（从本仓库的 papers.example.json 复制并修改路径）
# 2. 启动
python paper_editor.py --config /path/to/papers.json --paper taes
# 浏览器打开 http://<host>:8791
```

默认读取当前目录的 `papers.json`，也可以：

```bash
PAPER_EDITOR_CONFIG=/path/to/papers.json PAPER_EDITOR_PAPER=taes python paper_editor.py
```

## 配置格式（papers.json）

```jsonc
{
  "port": 8791,                       // 可选，默认 8791
  "papers": [
    {
      "id": "taes",                   // 论文 id，--paper 选择用
      "name": "IEEE TAES 投稿稿",      // 页面标题显示名
      "base": ".",                    // 相对 config 文件所在目录；所有 pdf/tex 路径都相对 base
      "docs": [
        {
          "key": "en",                // 必须是 "en"（左栏）或 "zh"（右栏，可选）。它们是角色名，不要求真的是中英文
          "label": "English",         // UI 显示名
          "pdf": "paper/TAES_paper.pdf",
          "tex": "paper/TAES_paper.tex",
          "compile": ["bash", "paper/scripts/compile_paper.sh", "en"]   // 在 base 目录下执行的编译命令
        },
        {
          "key": "zh",
          "label": "中文",
          "pdf": "paper/TAES_paper_zh.pdf",
          "tex": "paper/TAES_paper_zh.tex",
          "compile": ["bash", "paper/scripts/compile_paper.sh", "zh"]
        }
      ],
      "annotations_file": "paper/scripts/annotations.json",
      "annotations_md": "ANNOTATIONS.md",
      "cache_file": ".paper_editor_cache.json"
    }
  ]
}
```

说明：

- `docs` 可以只有 1 个（单文档论文）；有 2 个时自动做双语对齐。`key` 固定为 `en` / `zh` 作为左/右角色名。
- `compile` 是任意 shell 命令（数组），在 `base` 目录执行。单文档论文只需要给这一个文档配 `compile`。
- 一个 `papers.json` 可以放多篇论文；每个实例服务一篇，用 `--paper <id>` 选择（也可以在多个端口各起一个实例）。

## 对 agent 的接口

见 [AGENTS.md](AGENTS.md)。

## 说明

- 中英对齐为「分层对齐」：书签结构配对 → 段内行索引插值 → 数字锚点 LCS + 短语锚点增强。两个 PDF 书签结构不一致时会自动退化为全文比例映射。
- 编辑保存会自动备份 `.tex` 到 `<base>/backup/`。
- 页面图片缓存 160 MB，编译完成后自动失效。

## License

MIT
