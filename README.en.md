# Self-Learning Space · Local AI Study Assistant

> This repository is a derivative of [Terrence20070515/Self-study_AI_Assistant](https://github.com/Terrence20070515/Self-study_AI_Assistant). It retains the original MIT license and attribution. This version is tailored to AI, data science, and computing coursework. Per-page AI notes are in Chinese; Spanish note options and the assembly-training entry are not included.

[中文](README.md) | **English**

Organize PDF and Word course materials, ask questions grounded in your own sources, and track revision. Answers cite source pages and explicitly say when the materials do not contain enough information. Materials and study records stay local by default; network access is used when calling an LLM or when optional web search is enabled.

## Features

| Module | Description |
|---|---|
| Courses and materials | Organize PDF / DOCX / DOC by course; batch import including ZIP, tags, recycle bin, and single or bulk export |
| Material-grounded Q&A | Hybrid vector and lexical retrieval, page citations, and refusal when sources are insufficient. Optional web search labels web results as `[Wn]` |
| Per-page AI notes | Generate and edit Chinese summaries and exam points; retain foreign terms with Chinese explanations |
| Reading and annotation | PDF ink, highlights, text boxes, bookmarks, and notes; Word comments anchor to paragraphs |
| Practice and wrong answers | Generate course-based quizzes with multiple-choice and short-answer questions; review wrong answers across courses |
| Material search | Search filenames and document text with lexical and semantic retrieval; results include source, page, and context |
| Knowledge organization | Cheat sheets, knowledge maps, and cumulative coverage tracking linked to source material |
| SQL practice | Multiple-choice questions and SQL fill-in-the-blanks with local grading |
| Study tools | Pomodoro timer, to-dos, assessment weights, and weighted GPA calculation |

## Screenshots

**Source-cited Q&A:**

![RAG answer](docs/screenshots/rag-answer.png)

**Practice loop:**

![Practice loop](docs/screenshots/practice-closed-loop.png)

**Chinese per-page notes:**

![Per-page notes](docs/screenshots/notes-multilingual.png)

**Coverage tracking:**

![Coverage](docs/screenshots/coverage.png)

## Quick start

Requires Python 3.10+. Desktop mode uses the system WebView (built in on macOS, WebView2 on Windows, `webkit2gtk` on Linux).

```bash
git clone https://github.com/QuuuuuuuuuX/Self-study_AI_Assistant.git
cd Self-study_AI_Assistant
python3 -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # Add DEEPSEEK_API_KEY
python launcher.py              # Desktop window
# or
bash start.sh                   # Browser mode; use start.bat on Windows
```

You can also enter the API key in app settings; it is stored locally in `data/config.json`. The embedding model downloads on first launch and runs locally afterward.

### Local model on macOS

If the ONNX model is already in `data/models/multilingual-minilm/`, the app uses it to avoid another download. Set `STUDY_EMBED_MODEL_DIR` to use another model directory. The `~/Applications/自主学习.app` launcher is specific to one local installation; others can run `python launcher.py` directly.

## Technical overview

```text
PDF / Word → parse text → chunk → multilingual embeddings + lexical search
           → relevance filtering → LLM answer with source citations
```

- FastAPI backend; SQLite stores courses, material indexes, and study records.
- Native JavaScript frontend, with pywebview for the desktop window.
- Embeddings run locally. Q&A uses the configured LLM API.
- Web search is optional and presents web summaries as separate sources.

## Data and privacy

- Course files, the database, notes, chat history, and configuration live in `data/`, which is gitignored.
- Keep API keys in `.env` or app settings; do not commit secrets.
- Course materials are not uploaded by default. LLM requests and optional web search use the network.

## Known limitations

- Scanned or image-only PDFs need OCR first.
- Word documents do not have fixed pagination. Paragraph comments work; page-level drawing and page images require converting the document to PDF.
- Retrieval quality depends on document parsing, term mapping, and the configured model.
- The included SQL question bank targets specific course material and may need adapting for other courses.

## Project layout

```text
backend/       FastAPI, RAG pipeline, SQLite layer, and API routes
frontend/      Native JavaScript UI
docs/          Documentation and screenshots
tools/         Import, conversion, and local helper tools
data/          Runtime files (gitignored)
launcher.py    pywebview desktop launcher
```

## License

MIT. See [ATTRIBUTION.md](ATTRIBUTION.md) for upstream authorship and derivative-project details.
