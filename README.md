# Self-Learning Space · 本地 AI 学习助手

> 本仓库是 [Terrence20070515/Self-study_AI_Assistant](https://github.com/Terrence20070515/Self-study_AI_Assistant) 的衍生版本，保留原项目 MIT 许可与作者署名。当前版本面向人工智能、数据科学及计算机课程，逐页 AI 注释统一使用中文；不包含西班牙语注释选项或汇编训练入口。

**中文** | [English](README.en.md)

把 PDF、Word 课件按课程整理，在自己的资料上提问、复习和追踪学习进度。问答会标出处页码；资料不足时会明确说明。资料与学习记录默认保存在本机，只有调用大模型或主动开启联网搜索时才会联网。

## 功能

| 模块 | 功能 |
|---|---|
| 课程与资料 | 按课程管理 PDF / DOCX / DOC，批量导入（含 ZIP）、标签、回收区、单份或批量导出 |
| 资料问答 | 向量与词面混合检索，回答带 `[n]` 引用并可跳到原文页；资料不足时拒答。可选开启网页搜索，网页来源标为 `[Wn]` |
| AI 逐页注释 | 生成并编辑中文要点和考点；外文术语可保留原词并配中文解释 |
| 阅读与批注 | PDF 圈画、高亮、文本框、书签和笔记；Word 段落批注锚定段落，滚动和缩放时保持位置 |
| 练习与错题 | 按课程生成练习，支持选择题和简答题；错题本跨课程汇总，答对后自动移出 |
| 资料搜索 | 搜文件名和正文；支持词面搜索与语义搜索，结果显示资料、页码和上下文 |
| 知识整理 | 速查表、知识图、覆盖率台账；知识点可关联原文并持续追踪练习覆盖 |
| SQL 练习 | 选择题和 SQL 填空，按题目规则本地判分 |
| 学习辅助 | 番茄钟、待办、考核权重记录和加权均分计算 |

## 界面预览

**带出处的资料问答：**

![RAG 问答](docs/screenshots/rag-answer.png)

**练习闭环：**

![练习闭环](docs/screenshots/practice-closed-loop.png)

**中文逐页注释：**

![逐页注释](docs/screenshots/notes-multilingual.png)

**知识点覆盖率：**

![覆盖率](docs/screenshots/coverage.png)

## 快速开始

需要 Python 3.10+。桌面窗口需要系统 WebView（macOS 自带，Windows 使用 WebView2，Linux 需要 `webkit2gtk`）。

```bash
git clone https://github.com/QuuuuuuuuuX/Self-study_AI_Assistant.git
cd Self-study_AI_Assistant
python3 -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # 在 .env 中配置 DEEPSEEK_API_KEY
python launcher.py              # 桌面窗口
# 或
bash start.sh                   # 浏览器模式；Windows 使用 start.bat
```

也可以启动后在应用设置中填写 API Key，配置保存在本机 `data/config.json`。首次启动会下载本地向量模型；之后向量推理可离线运行。

### macOS 本地模型

若已把模型放在 `data/models/multilingual-minilm/`，应用会优先使用本地 ONNX 文件，避免重复下载。也可通过 `STUDY_EMBED_MODEL_DIR` 指定模型目录。项目自带 `~/Applications/自主学习.app` 启动器是本机配置，其他用户可以直接运行 `python launcher.py`。

## 技术概览

```text
PDF / Word → 文本解析 → 分块 → 多语言向量 + 词面检索
           → 相关性过滤 → 大模型回答并附资料引用
```

- FastAPI 后端，SQLite 保存课程、资料索引和学习记录。
- 前端使用原生 JavaScript，桌面窗口由 pywebview 提供。
- 向量模型在本机运行；资料问答通过配置的大模型 API 生成回答。
- 网页搜索为可选功能，启用时会把网页摘要作为单独来源展示。

## 数据与隐私

- 课件、数据库、笔记、聊天记录和配置保存在 `data/`，该目录已加入 `.gitignore`。
- API Key 可放在 `.env` 或应用设置中，不要提交密钥。
- 默认不上传课程资料；使用大模型问答或主动开启网页搜索时会产生网络请求。

## 已知限制

- 扫描版或纯图片 PDF 需要先做 OCR。
- Word 文档没有固定分页；段落批注可用，页面圈画和原页图需要先转换成 PDF。
- 检索效果取决于资料解析、术语映射和所配置模型。
- SQL 练习题库针对特定课程内容；可按自己的课程资料扩充。

## 项目结构

```text
backend/       FastAPI、RAG 链路、SQLite 数据层和 API
frontend/      原生 JavaScript 界面
docs/          文档和截图
tools/         导入、转换与本地辅助工具
data/          运行期文件（已 gitignore）
launcher.py    pywebview 桌面启动器
```

## 许可

MIT。上游作者与衍生关系见 [ATTRIBUTION.md](ATTRIBUTION.md)。
