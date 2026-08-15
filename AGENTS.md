# AGENTS.md — agent-paper-editor 使用指南（给接手的 agent 看）

这个仓库是一个**论文编辑器服务**，部署在写论文的服务器上。agent 不需要打开浏览器，直接通过 HTTP API 读批注、改 LaTeX、触发编译。

## 1. 启动方式

```bash
python paper_editor.py --config /path/to/papers.json --paper <id> [--port 8791]
# 或
PAPER_EDITOR_CONFIG=/path/to/papers.json PAPER_EDITOR_PAPER=<id> python paper_editor.py
```

- 配置格式见 `papers.example.json`。
- `docs[].key` 固定为 `en`（左栏）和 `zh`（右栏，可选）；它们只是角色名。
- 每个服务实例只服务一篇论文；多篇论文多开实例。

## 2. 读批注（优先用这个）

服务启动后，批注有两份可读形式：

1. **Markdown（推荐）**：直接读 `papers.json` 中 `annotations_md` 指向的文件（如 `ANNOTATIONS.md`）。每次批注变更都会自动重写它。
2. **JSON API**：`GET http://<host>:<port>/api/annotations`，返回 `{"items": [...]}`。

批注条目结构：

```json
{
  "id": "a1b2c3d4e5",
  "ts": "2026-08-15 03:00:00",
  "lang": "en",           // en=左栏文档, zh=右栏文档
  "idx": 42,              // 该文档第几行（0 基）
  "midx": 87,             // 对齐到另一文档的行号（单文档时等于 idx）
  "color": "#FFE066",
  "text": "把 75% 声明改成……",
  "status": "open",       // open | resolved
  "snippet": "原文句子",
  "stale": false          // true=PDF 重编后没定位到原文，注意别按旧行号改
}
```

改动批注状态用 `PATCH /api/annotations/<id>`，删除用 `DELETE /api/annotations/<id>`。**不要手改 JSON 文件再让服务覆盖**；服务启动时会读文件，之后每次写批注会整体写回，手改内容可能丢失。

## 3. 改 LaTeX 源码

```
GET  http://<host>:<port>/api/tex/<key>      # key 为 en 或 zh，返回 {"name":..., "content":...}
PUT  http://<host>:<port>/api/tex/<key>      # body: {"content": "..."}，自动备份到 <base>/backup/
```

工作流建议：

1. `GET` 当前源码。
2. 本地修改后 `PUT` 回去。
3. `POST /api/compile` 触发编译，body `{"target": "<key>"}` 或 `{"target": "all"}`。
4. 轮询 `GET /api/compile/<job_id>`，`status` 为 `running | done | failed | timeout`，`log` 是编译日志（尾部 8000 字符）。

## 4. 编译

```
POST http://<host>:<port>/api/compile   body: {"target": "en" | "zh" | "all"}
```

- 实际执行的命令来自配置里对应文档的 `compile` 数组，工作目录是 `base`。
- 编译完成后服务端页面图片缓存自动失效；网页端会刷新预览。
- 如果编辑了 PDF 结构（增删章节），网页对齐数据可能过期：`POST /api/reload` 可重建对齐缓存。

## 5. 其他端点

| 端点 | 说明 |
|---|---|
| `GET /api/data` | 全部行文本、对齐映射、章节列表（结构较大，一般用不到） |
| `GET /api/pages/<key>` | PDF 页数 |
| `GET /img/<key>/<pno>?z=1.8` | 渲染某页为 PNG |
| `GET /api/annotations.md` | 下载批注 Markdown |
| `POST /api/reload` | 重编 PDF 后重建对齐数据并重新锚定批注 |

## 6. 注意

- 只有 PDF 编译成功后才去读 `GET /api/pages/<key>` 或 `/img/...`，否则读到的是旧 PDF。
- 单文档论文只有 `en`，`zh` 相关端点会返回 404；批注只会落在 `en`。
- 服务器一般用 `nohup python paper_editor.py ... > editor.log 2>&1 &` 常驻。
