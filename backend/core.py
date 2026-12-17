"""核心 RAG 链路：PDF 解析 → 分块 → 向量化 → 检索 → DeepSeek 生成。"""
import os

# 国内网络默认走 HF 镜像下载向量模型（已缓存时无影响）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
# 禁用 HF 的 xet 传输协议：它要求登录认证，匿名访问会报 401（实测踩过这个坑）
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from typing import Iterator

import fitz  # PyMuPDF
import httpx
import numpy as np

from . import store
from .config import load_config, material_file_path

_embedder = None
_embedder_lock = threading.Lock()

# 多语言向量模型：库里资料以英文为主（实测中文占比≈0%），但提问常是中文。
# 中文专用模型（bge-small-zh，512 维）在这套语料上跨语言检索会掉约 30% 相似度，
# 导致「无相关资料」频发。换成多语言模型（384 维）后中英可在同一坐标空间对齐。
# 注意：换模型必须**全量重编码** chunks.embedding —— 维度不同不能混用（见 data/reembed.py）。
EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

# Use the preinstalled ONNX model when available (avoids repeat downloads on macOS).
LOCAL_EMBED_MODEL_DIR = os.environ.get(
    "STUDY_EMBED_MODEL_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "data", "models", "multilingual-minilm"),
)

# fastembed 默认把模型缓存在系统临时目录（$TMPDIR/fastembed_cache），
# macOS 会定期清理 —— 清掉之后每次启动都重新下载 224MB，网一卡解析就永远不结束。
# 固定到项目 data/ 下，一次下载永久可用（该目录已被 .gitignore 排除）。
EMBED_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "models"
)
os.makedirs(EMBED_CACHE_DIR, exist_ok=True)

# 导入 DeepSeek SDK（延迟到使用时，避免没配 Key 时也报错）
from openai import OpenAI  # noqa: E402


# ---------- embedding ----------

# 模型文件 224MB。首次加载要下载，正常 1-2 分钟；超过这个时间基本就是卡住了。
EMBED_LOAD_TIMEOUT = 120
_embed_failed_at = 0.0
_embed_fail_cooldown = 600      # 失败后 10 分钟内不再试，否则每份资料都白等一轮
_embed_last_error = ""


def get_embedder(timeout: float = EMBED_LOAD_TIMEOUT):
    """取向量模型，**带超时**。

    原来这里直接 `TextEmbedding(...)`：模型没缓存时会去下载，链路一抖就无限重试，
    解析线程永远不返回，资料状态卡在「解析中」而且界面上没法自救
    （2026-11-26 的真实事故：6 份资料卡了一周）。

    现在放到子线程里加载，超时才抛异常，让调用方降级成「先入库文本、暂无向量」；
    失败后有一段冷却期，避免连续 6 份资料每份都卡 2 分钟。
    """
    global _embedder, _embed_failed_at, _embed_last_error
    if _embedder is not None:
        return _embedder
    with _embedder_lock:
        if _embedder is not None:
            return _embedder
        if _embed_failed_at and time.time() - _embed_failed_at < _embed_fail_cooldown:
            raise RuntimeError(f"向量模型暂不可用：{_embed_last_error}")

        box: dict = {}

        def _load():
            try:
                from fastembed import TextEmbedding
                model_kwargs = {"cache_dir": str(EMBED_CACHE_DIR)}
                if os.path.isfile(os.path.join(LOCAL_EMBED_MODEL_DIR, "model_optimized.onnx")):
                    model_kwargs["specific_model_path"] = LOCAL_EMBED_MODEL_DIR
                box["m"] = TextEmbedding(model_name=EMBED_MODEL, **model_kwargs)
            except BaseException as e:      # noqa: BLE001  线程里必须全接住
                box["e"] = e

        th = threading.Thread(target=_load, daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            _embed_failed_at = time.time()
            _embed_last_error = f"模型加载超过 {timeout} 秒（多半是下载卡住）"
            raise TimeoutError(_embed_last_error)
        if "e" in box:
            _embed_failed_at = time.time()
            _embed_last_error = f"{type(box['e']).__name__}: {box['e']}"
            raise box["e"]
        _embedder = box["m"]
        _embed_failed_at = 0.0
        _embed_last_error = ""
    return _embedder


def embed_texts(texts: list[str]) -> np.ndarray:
    model = get_embedder()
    vecs = np.array(list(model.embed(texts)), dtype=np.float32)
    norm = np.linalg.norm(vecs, axis=1, keepdims=True)
    norm[norm == 0] = 1.0
    return vecs / norm


# ---------- 文本清洗 ----------
# 课件页脚常有联系方式、参考链接、教学系统地址。这些不会被考，却会：
#   1) 占掉检索 top_k 的名额（一整页 URL 的得分和知识点差不多）
#   2) 被模型当成素材，出「这个链接指向哪里」这种题
# 但不能一刀切删掉所有 URL —— Web/网络课的正文本来就在讲 URL 结构。
# 所以只删「整行基本就是邮箱/网址」的行（页脚特征），正文里提到的保留。
_URL_RE = re.compile(r"https?://\S+|www\.[\w.-]+\.\w{2,}\S*", re.I)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{7,}\d")


def clean_noise(text: str) -> str:
    kept = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        has_noise = bool(_URL_RE.search(s) or _EMAIL_RE.search(s))
        leftover = _EMAIL_RE.sub("", _URL_RE.sub("", s))
        if has_noise:                       # 联系方式行常带电话，一并算作"没内容"
            leftover = _PHONE_RE.sub("", leftover)
        leftover = leftover.strip(" ·•|,;，、—-()[]:")
        # 只删「含网址/邮箱、且去掉后剩不下什么」的行（如 "Email: a@b.com"）。
        # 阈值 20：正文里提到 URL 的整句（"See https://… for the full paper"）
        # 去掉链接后还剩 20+ 字，会保留。
        if has_noise and len(leftover) < 20:
            continue
        kept.append(line)
    return "\n".join(kept)


# ---------- PDF 处理 ----------

def parse_pdf(path: str) -> list[tuple[int, str]]:
    """返回 [(page_no(从1起), page_text)]，跳过几乎为空的页。"""
    pages = []
    with fitz.open(path) as doc:
        for i, page in enumerate(doc):
            text = clean_noise(page.get_text("text").strip())
            if len(text) >= 20:
                pages.append((i + 1, text))
    return pages


def render_page_png(path: str, page_no: int, width: int = 900) -> bytes:
    """把 PDF 的某一页渲染成 PNG。

    用途：题目/回答引用了课件里的图，而文字提取拿不到图 —— 只给文字用户没法作答
    （典型如「如下图所示的 ER 图」）。这里直接把原页渲出来，让人对照着看。
    缩放限制在 0.5~3 倍，避免超宽页渲出几 MB 的图。
    """
    with fitz.open(path) as doc:
        if page_no < 1 or page_no > doc.page_count:
            raise ValueError(f"页码超出范围（共 {doc.page_count} 页）")
        page = doc[page_no - 1]
        zoom = max(0.5, min(3.0, width / max(1.0, page.rect.width)))
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        return pix.tobytes("png")


# 分块参数：块大小与相邻块重叠字数（检索召回率与上下文体量的折中）
CHUNK_SIZE = 600
CHUNK_OVERLAP = 100


def chunk_pages(pages: list[tuple[int, str]], size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP):
    """把每页文本切成约 size 字的块，保留页码。"""
    out = []
    for page_no, text in pages:
        text = re.sub(r"\s+", " ", text)
        if len(text) <= size:
            out.append((page_no, text))
            continue
        step = size - overlap
        for i in range(0, len(text), step):
            piece = text[i : i + size]
            if len(piece) < 30 and out and out[-1][0] == page_no:
                break
            out.append((page_no, piece))
            if i + size >= len(text):
                break
    return out


# ---------- PDF / DOCX 处理 ----------

def parse_docx(path: str) -> list[str]:
    """提取 docx 的段落和表格文本块（顺带滤掉纯网址/邮箱行）。"""
    import docx
    d = docx.Document(path)
    blocks = []
    for para in d.paragraphs:
        t = clean_noise(para.text.strip())
        if t:
            blocks.append(t)
    for table in d.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                line = clean_noise(" | ".join(cells))
                if line:
                    blocks.append(line)
    return blocks


def chunk_docx(blocks: list[str], size: int = 600) -> list[tuple[int, str]]:
    """把 docx 文本块合并成约 size 字的分块，page 记为块序号（引用时显示为段落号）。"""
    out, buf, no = [], "", 0
    for b in blocks:
        b = re.sub(r"\s+", " ", b)
        if not b:
            continue
        if len(buf) + len(b) <= size:
            buf = f"{buf}\n{b}" if buf else b
            continue
        if buf:
            no += 1
            out.append((no, buf))
        buf = b if len(b) <= size else b[:size]
        # 超长单块再切
        while len(buf) >= size:
            no += 1
            out.append((no, buf[:size]))
            buf = buf[size:]
    if buf.strip():
        no += 1
        out.append((no, buf.strip()))
    return out


# ---------- 资料性质自动判定 ----------

# 优先级从高到低：往年卷 > 习题 > 课程具体要求 > 文献 > 讲义（越具体的越先匹配）
# 注意：这里是「规则兜底」，入库后还有一次 AI 判定会覆盖它（人工改过标签的除外）
TAG_RULES = [
    ("往年卷", ["past paper", "pastpaper", "past-paper", "past exam", "exam", "final",
               "midterm", "mid-term", "quiz", "试卷", "往年", "真题", "考试", "期末", "期中"]),
    ("习题", ["exercise", "tutorial", "worksheet", "problem set", "problemset",
             "homework", "assignment", "hw", "practice", "习题", "作业", "练习", "题库"]),
    ("课程具体要求", ["handbook", "syllabus", "module spec", "module specification",
                    "assessment brief", "coursework brief", "requirement", "learning outcome",
                    "marking scheme", "grading", "课程要求", "考核要求", "评分标准",
                    "教学大纲", "课程大纲", "作业要求", "课程说明"]),
    ("文献", ["reference", "reading list", "reading", "literature", "bibliography",
             "journal", "article", "paper", "citation", "文献", "参考文献", "阅读材料", "论文"]),
    ("讲义", ["lecture", "slide", "note", "chapter", "handout", "week",
             "讲义", "课件", "笔记", "教案", "复习"]),
]


def pick_sample(texts: list[str], limit: int = 2000) -> str:
    """取「首 + 中 + 尾」拼出判定样本。

    只看开头会漏掉中后段才出现的关键词，三段采样成本几乎为零、命中率明显更高。
    """
    if not texts:
        return ""
    if sum(len(t) for t in texts) <= limit:
        return " ".join(texts)
    n = len(texts)
    idxs = []
    for i in (0, n // 2, n - 1):
        if i not in idxs:
            idxs.append(i)
    per = limit // len(idxs)
    return " ".join(texts[i][:per] for i in idxs)


def guess_tag(filename: str, sample_text: str = "") -> str:
    s = (filename + " " + sample_text[:2000]).lower()
    for tag, kws in TAG_RULES:
        if any(k in s for k in kws):
            return tag
    return "其他"


def process_material(material_id: str):
    """后台任务：解析 PDF/DOCX → 分块 → 向量化 → 入库 → 一次 AI 分析。"""
    ready = False
    try:
        store.update_material(material_id, status="processing")
        mat = store.get_material(material_id)
        ext = (mat.get("ext") or "pdf").lower()
        path = material_file_path(material_id, ext)
        if ext == "docx":
            # 有 LibreOffice 转出的 PDF 就用它解析：真实分页，引用页码才准；
            # 没有转换产物才退回「按文本块近似分段」（page 记的是块序号）。
            pdf_ver = material_file_path(material_id, "pdf")
            if os.path.exists(pdf_ver):
                pages = parse_pdf(pdf_ver)
                chunks = chunk_pages(pages)
                total_units = max((p for p, _ in pages), default=0)
                empty_msg = "Word 文档（已转 PDF）中没有可提取的文字"
            else:
                blocks = parse_docx(path)
                chunks = chunk_docx(blocks)
                total_units = len(chunks)
                empty_msg = "Word 文档中没有可提取的文字（可能是纯图片内容）"
        else:
            pages = parse_pdf(path)
            chunks = chunk_pages(pages)
            total_units = max((p for p, _ in pages), default=0)
            empty_msg = "PDF 中没有可提取的文字（可能是扫描件，本工具暂不支持 OCR）"
        if not chunks:
            store.update_material(material_id, status="failed", error=empty_msg)
            return
        texts = [t for _, t in chunks]
        # 规则兜底：用「文件名 + 首/中/尾采样」判定性质，人工改过的标签锁定不动
        if not mat.get("tag_locked"):
            store.update_material(
                material_id, tag=guess_tag(mat["orig_name"], pick_sample(texts))
            )
        try:
            vecs = embed_texts(texts)
        except Exception as e:            # noqa: BLE001
            # **不能因为向量化失败就把整份资料判死**：正文、注释、出题、读原文
            # 都只依赖 chunks.text。先入库，语义检索暂时查不到它，
            # 等模型可用后重新解析一次就能补上向量。
            vecs = None
            print(f"[parse] {material_id} 向量化失败，先入库文本：{type(e).__name__}: {e}", flush=True)
        rows = [
            (chunks[i][0], i, chunks[i][1],
             vecs[i].tobytes() if vecs is not None else None)
            for i in range(len(chunks))
        ]
        store.add_chunks(mat["course_id"], material_id, rows)
        store.update_material(material_id, status="ready", pages=total_units)
        ready = True
        print(f"[parse] {material_id} 完成：{len(chunks)} 块 / {total_units} 页"
              f"{'' if vecs is not None else '（无向量）'}", flush=True)
    except Exception as e:  # noqa: BLE001
        store.update_material(material_id, status="failed", error=str(e)[:300])
    # 资料已经可用。这一步只在后台补信息，失败不影响任何功能。
    if ready:
        analyze_material(material_id)


def process_material_async(material_id: str):
    threading.Thread(target=process_material, args=(material_id,), daemon=True).start()


# ---------- 入库 AI 分析（每份资料只跑一次） ----------

AI_TAGS = ("讲义", "习题", "往年卷", "文献", "课程具体要求", "其他")

ANALYZE_PROMPT = (
    "下面是一份大学课程资料的文件名和内容片段（开头、中间、结尾）。"
    "请判断这份资料，只输出 JSON，不要输出任何解释文字：\n"
    '{"tag":"讲义","summary":"一句话摘要","keywords":["关键词1","关键词2"],"course_code":"CPT203"}\n'
    "规则：\n"
    "1. tag 只能从这 6 个里选一个：讲义 / 习题 / 往年卷 / 文献 / 课程具体要求 / 其他。\n"
    "2. summary 用不超过 30 字的中文说清「这是什么资料、覆盖什么内容」。\n"
    "3. keywords 给 3-5 个最能代表内容的知识点词，保留英文原词。\n"
    "4. course_code 填内容里出现的课程代码（如 CPT203、BUS102）；没有就填空字符串。\n"
)


def analyze_material(material_id: str, texts: list | None = None) -> dict | None:
    """入库后一次性 AI 分析：性质标签 / 一句话摘要 / 关键词 / 课程代码提示。

    - 每份资料只调用一次（ai_analyzed 落库，不重复花钱）
    - 人工改过标签的（tag_locked）不会被覆盖
    - 任何失败都返回 None，绝不影响资料本身的可用性
    """
    try:
        cfg = load_config()
        if not cfg.get("api_key"):
            return None
        mat = store.get_material(material_id)
        if not mat or mat.get("ai_analyzed"):
            return None
        sample = pick_sample(texts if texts is not None else store.material_sample_texts(material_id))
        if len(sample.strip()) < 50:
            return None
        prompt = (ANALYZE_PROMPT
                  + f"【文件名】{mat['orig_name']}\n【内容片段】\n{sample}")
        resp = _client().chat.completions.create(
            model=cfg["model"],
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=320,
            response_format={"type": "json_object"},
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        tag = str(data.get("tag") or "").strip()
        if tag not in AI_TAGS:
            tag = ""
        keywords = [str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()][:6]
        code = re.sub(r"[^A-Za-z0-9]", "", str(data.get("course_code") or ""))[:12].upper()
        fields = {
            "summary": str(data.get("summary") or "").strip()[:120],
            "keywords": ",".join(keywords),
            "ai_course": code,
            "ai_analyzed": 1,
        }
        if tag and not mat.get("tag_locked"):
            fields["tag"] = tag
        store.update_material(material_id, **fields)
        return fields
    except Exception as e:  # noqa: BLE001
        print(f"[analyze] {material_id} 分析失败：{e}")
        return None


# ---------- 检索 ----------

# 常见 CS 术语中英对照：中文提问时补出英文写法，让词面信号也能命中英文资料
_TERM_MAP = {
    # —— 数据库 ——
    "外键": "foreign key", "主键": "primary key", "候选键": "candidate key",
    "范式": "normal form", "索引": "index", "事务": "transaction",
    "视图": "view", "触发器": "trigger", "存储过程": "stored procedure",
    "游标": "cursor", "元组": "tuple", "属性": "attribute", "关系": "relation",
    "连接": "join", "查询": "query", "数据库": "database",
    # —— 通用 ——
    "进程": "process", "线程": "thread", "死锁": "deadlock", "并发": "concurrency",
    "缓存": "cache", "内存": "memory", "指针": "pointer", "数组": "array",
    "链表": "linked list", "栈": "stack", "队列": "queue", "哈希": "hash",
    "二叉树": "binary tree", "递归": "recursion", "编译": "compile",
    "算法": "algorithm", "操作系统": "operating system",
    # —— 计算机组成 / 体系结构（CSI 教材语言）——
    "指令": "instruction", "指令集": "instruction set", "指令周期": "instruction cycle",
    "操作码": "opcode", "操作数": "operand", "寻址方式": "addressing mode",
    "寄存器": "register", "寄存器堆": "register file", "程序计数器": "program counter",
    "数据通路": "datapath", "控制单元": "control unit", "算术逻辑单元": "arithmetic logic unit",
    "微程序": "microprogram", "微指令": "microinstruction", "微架构": "microarchitecture",
    "时钟周期": "clock cycle", "总线": "bus", "仲裁": "arbitration",
    # 流水线（含 hazard 一族——实测缺这些词时中文提问完全匹配不上英文教材。
    # 注意「冒险」映射到三个词：这本教材主要用 dependence，hazard 只是顺带一提，
    # 只映射 hazard 会漏掉真正讲 RAW/WAR 依赖的那几页）
    "流水线": "pipeline", "冒险": "hazard dependence stall", "冲突": "conflict hazard",
    "依赖": "dependence", "停顿": "stall",
    "前递": "forwarding", "旁路": "bypassing", "分支预测": "branch prediction",
    "数据相关": "data dependence", "控制相关": "control dependence",
    "超标量": "superscalar", "乱序执行": "out-of-order", "并行": "parallelism",
    "多核": "multicore",
    # 存储层次
    "命中": "hit", "未命中": "miss", "缓存行": "cache line",
    "写回": "write-back", "写直达": "write-through", "一致性": "coherence",
    "虚拟内存": "virtual memory", "页表": "page table", "页错误": "page fault",
    "快表": "translation lookaside buffer", "主存": "primary memory",
    "只读存储器": "read only memory", "随机存取": "random access",
    # 中断 / IO
    "中断": "interrupt", "异常": "exception", "直接内存访问": "direct memory access",
    "输入输出": "input output",
    # 语言层
    "汇编": "assembly", "汇编器": "assembler", "链接器": "linker", "装载器": "loader",
    "编译器": "compiler", "解释器": "interpreter", "过程调用": "procedure call",
    # 数值
    "二进制": "binary", "补码": "two's complement", "浮点": "floating point",
    "溢出": "overflow", "布尔": "boolean", "逻辑门": "logic gate",
}

VEC_WEIGHT = 0.72      # 向量分权重（语义相近）
KW_WEIGHT = 0.28       # 关键词分权重（术语精确命中）
KW_CANDIDATES = 200    # 先按向量粗筛这么多，再算关键词分（避免对全库做字符串匹配）


def _keyword_tokens(question: str) -> set[str]:
    """把问题切成用于词面匹配的 token。

    只收有区分度的：英文 3 字母以上的词、短中文串（≤6 字，多半是术语）、
    以及 _TERM_MAP 补出的英文写法。

    **不再收中文 2-gram**：原来收了，一个中文问题能产出几十个「有哪 / 些冒」
    这类噪声 token，分母被稀释，真正的术语命中（hazard / pipeline）只值 0.05 分，
    关键词这一路几乎等于失效。
    """
    tokens = set(re.findall(r"[a-zA-Z]{3,}", question.lower()))
    for seg in re.findall(r"[\u4e00-\u9fff]+", question):
        if 2 <= len(seg) <= 6:          # 长中文串是自然语言句子，不是术语
            tokens.add(seg)
    for zh, en in _TERM_MAP.items():
        if zh in question:
            tokens.update(en.split())   # 一个中文词可对应多个英文同义词
    return tokens


def _expand_query(question: str) -> str:
    """检索 query 扩展：把中文术语对应的英文一并送进 embedding。

    实测：「流水线的 hazard 有哪些」这种中文提问，对英文教材的向量分只有
    0.24–0.35，落在噪声区 —— 命中的是「三态缓冲器」「浮点溢出」这种完全无关的段落，
    模型只能回答「资料里没找到」。补上 pipeline / hazard / stall 等英文术语后，
    向量才能落到真正讲它们的那些页上。
    """
    ens = sorted({en for zh, en in _TERM_MAP.items() if zh in question})
    if not ens:
        return question
    return question + "\n" + " ".join(ens)


_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _material_hint(question: str, course_id: str) -> set:
    """认出问题里点名的资料（「讲 L01 的重点」「lab2 讲什么」）。

    为什么单独做这一步：`L01` 只是**文件名前缀**，正文里根本不存在这个字符串。
    语义检索会把它当噪声，命中一堆无关内容后判定「资料里没有」—— 而这是学生
    最自然的提问方式，实测这类问题全部被拒答。

    策略：从问题里抽出资料编号（L01 / Lab2 / Lesson 3 / 第三讲），再到文件名里
    找对应。命中资料 ≤2 份才限定范围（1 份是点名，2 份多半是 pdf+docx 同源）；
    超过 2 份视为泛指，退回普通检索，避免把范围搞错。
    """
    if not question:
        return set()

    # 「L01」和「Lab01」必须分开收：正则里 l|lab 会互相回溯，
    # 混在一起的结果是问 L01 也把 Lab01 那份资料匹配进来（实测踩到）。
    lecture_nums, lab_nums = set(), set()
    for m in re.finditer(r"(?<![a-z])lab\s*0*(\d{1,2})(?![0-9])", question, re.I):
        lab_nums.add(int(m.group(1)))
    for m in re.finditer(r"(?<![a-z])l\s*0*(\d{1,2})(?![0-9])", question, re.I):
        lecture_nums.add(int(m.group(1)))
    for m in re.finditer(r"\b(?:lesson|lecture)\s*0*(\d{1,2})(?![0-9])", question, re.I):
        lecture_nums.add(int(m.group(1)))
    # 中文序数：第一讲 / 第 3 节 / 第二课 → 归到 lecture 组。
    # 不处理「章」——那多半指教材章节，chunk 没有章节元数据，硬匹配会指错。
    for m in re.finditer(r"第\s*([一二三四五六七八九十]|\d{1,2})\s*(?:讲|节|课)", question):
        v = m.group(1)
        lecture_nums.add(int(v) if v.isdigit() else _CN_NUM.get(v, 0))
    lecture_nums.discard(0)
    lab_nums.discard(0)
    if not lecture_nums and not lab_nums:
        return set()

    hits = set()
    for m in store.list_materials(course_id):
        name = (m.get("orig_name") or "").lower()
        if any(re.search(rf"(?<![a-z])(?:l|lesson|lecture)\s*0*{n}(?![0-9])", name)
               for n in lecture_nums):
            hits.add(m["id"])
            continue
        if any(re.search(rf"(?<![a-z])lab\s*0*{n}(?![0-9])", name) for n in lab_nums):
            hits.add(m["id"])
    return hits if len(hits) <= 2 else set()


def _keyword_score(tokens: set[str], text: str) -> float:
    """词面重合度 0~1。向量检索对精确术语（FOREIGN KEY、3NF）不够敏感，由这块补。"""
    if not tokens:
        return 0.0
    low = text.lower()
    return sum(1 for t in tokens if t in low) / len(tokens)


def retrieve(course_id: str, question: str, cross_course: bool = False) -> list[dict]:
    """混合检索：向量语义相似度 + 词面重合度。

    - 向量分负责「换了说法也能找到」
    - 关键词分负责「术语精确命中」，中文提问靠 _TERM_MAP 补出英文写法

    cross_course=True 时跨全部课程检索（「允许外部资料」模式）。
    """
    cfg = load_config()
    qvec = embed_texts([_expand_query(question)])[0]
    rows = store.all_chunks_with_vectors("" if cross_course else course_id)
    if not rows:
        return []

    # 用户在问题里点名了某份资料（「讲 L01 的重点」）→ 直接把检索范围收到那份资料。
    # 「L01」在正文里不存在，不收范围的话语义检索命中不了它，只能拒答。
    # 该资料分块太少（<5）时不收，免得检索不到任何东西。
    if not cross_course:
        hint = _material_hint(question, course_id)
        if hint:
            scoped = [r for r in rows if r["material_id"] in hint]
            if len(scoped) >= 5:
                rows = scoped

    mat = np.array(
        [np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]
    )
    sims = mat @ qvec

    # 先按向量粗筛，再对候选算关键词分 —— 避免对全库 13000+ 段做字符串匹配
    order = np.argsort(-sims)[:KW_CANDIDATES]
    tokens = _keyword_tokens(question)
    scored = []
    for idx in order:
        vs = float(sims[idx])
        kw = _keyword_score(tokens, rows[idx]["text"])
        scored.append((idx, vs * VEC_WEIGHT + kw * KW_WEIGHT, vs, kw))
    scored.sort(key=lambda x: -x[1])

    results = []
    seen_pages = set()
    for idx, score, vs, kw in scored:
        if score < cfg["threshold"]:
            continue
        r = rows[idx]
        # 同页只取最高分的一条。滑窗把一页切成多块、相邻块高度相似，
        # 不去重的话 top-k 会全落在同一页（实测出现过 5 条里 2 条同页），
        # 等于把检索名额浪费在重复内容上。
        page_key = (r["material_id"], r["page"])
        if page_key in seen_pages:
            continue
        seen_pages.add(page_key)
        results.append(
            {
                "material_id": r["material_id"],
                "orig_name": r["orig_name"],
                "page": r["page"],
                "ord": int(r.get("ord") or 0),
                "ext": r.get("ext") or "pdf",
                "course_code": r.get("course_code") or "",
                "text": r["text"],
                "score": round(score, 3),
                "vec_score": round(vs, 3),
                "kw_score": round(kw, 3),
            }
        )
        if len(results) >= cfg["top_k"] * 2:
            break
    # 多取一倍候选再扩展合并：合并相邻窗口后条目会变少，靠候选数补回来
    return _expand_context(results, limit=cfg["top_k"])


def search_content_semantic(query: str, limit: int = 30) -> list[dict]:
    """全库语义搜索：只给「命中的那一块」，不做上下文扩展。

    和 retrieve() 的顺序不同：retrieve 是给模型喂上下文，要把命中块补成完整段落
    （_expand_context，一页可能拼到几千字）；这里是把结果摆给人看，
    每条只要一小段 + 页码，所以要原始命中块、并且要多得多的条数。

    打分公式、阈值、粗筛候选数与 retrieve 保持一致 —— 两处若漂移，
    同一个问题在问答里和在搜索里给出不同结果，用户会觉得工具精神分裂。
    """
    cfg = load_config()
    qvec = embed_texts([_expand_query(query)])[0]
    rows = store.all_chunks_with_vectors("")
    if not rows:
        return []

    mat = np.array([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
    sims = mat @ qvec
    order = np.argsort(-sims)[:KW_CANDIDATES]
    tokens = _keyword_tokens(query)

    scored = []
    for idx in order:
        vs = float(sims[idx])
        kw = _keyword_score(tokens, rows[idx]["text"])
        score = vs * VEC_WEIGHT + kw * KW_WEIGHT
        if score < cfg["threshold"]:
            continue
        scored.append((score, vs, kw, rows[idx]))
    scored.sort(key=lambda x: -x[0])

    out, seen_pages = [], set()
    for score, vs, kw, r in scored:
        key = (r["material_id"], r["page"])
        if key in seen_pages:      # 同一页只留最高分那条，理由同 retrieve
            continue
        seen_pages.add(key)
        text = (r["text"] or "").replace("\n", " ").strip()
        out.append({
            "material_id": r["material_id"],
            "orig_name": r["orig_name"],
            "ext": r.get("ext") or "pdf",
            "page": r["page"],
            "snippet": text[:200] + ("…" if len(text) > 200 else ""),
            "terms": [],
            "score": round(score, 3),
            "course_code": r.get("course_code") or "",
        })
        if len(out) >= limit:
            break
    return out


CONTEXT_NEIGHBORS = 1       # 命中块前后各带几块（1 → 约 3 块拼成完整一段）
CONTEXT_MAX_CHARS = 16000   # 扩展后总字数上限，防止把整章塞进上下文


def _stitch(texts: list) -> str:
    """把滑窗切出来的相邻块拼回去，**去掉重叠**。

    切块参数是 600 字 / 重叠 100 字，直接拼接会出现重复的 100 字。
    这里逐块找「上一段结尾 == 这一段开头」的最长重叠并裁掉。
    """
    if not texts:
        return ""
    out = texts[0]
    for t in texts[1:]:
        max_k = min(len(out), len(t), int(CHUNK_OVERLAP * 1.5))
        cut = 0
        for k in range(max_k, 0, -1):
            if out.endswith(t[:k]):
                cut = k
                break
        out += t[cut:]
    return out


def _expand_context(results: list, limit: int = 5) -> list:
    """把命中的「碎片」补成完整段落。

    实测问题：教材按 600 字滑窗切块，单块常从句子中间开始
    （如 "e of feed- ing instructions into the pip"）到句子中间结束。
    AI 收到的是一堆半句话，自然答不出教材里的详细解释 —— 用户会以为是
    「完全没检索到教材」，其实是「检索到了但读不懂」。

    做法：每个命中点把同资料内 ord 前后各 CONTEXT_NEIGHBORS 块一起取回、
    按 ord 拼成完整一段（裁掉滑窗重叠）。窗口**相邻或重叠**都合并 ——
    实测 ord 521 与 524 两个命中分属两段但同在一页，不合并会让同一页
    在结果里出现两次，既占名额又像重复。
    """
    if not results:
        return results

    # ① 合并同一资料内相邻 / 重叠的 ord 窗口
    windows: list[dict] = []
    for r in results:
        mid, o = r["material_id"], int(r.get("ord") or 0)
        lo, hi = max(0, o - CONTEXT_NEIGHBORS), o + CONTEXT_NEIGHBORS
        merged = False
        for w in windows:
            if w["material_id"] == mid and lo <= w["hi"] + 1 and hi >= w["lo"] - 1:
                w["lo"], w["hi"] = min(w["lo"], lo), max(w["hi"], hi)
                merged = True
                break
        if not merged:
            windows.append({"material_id": mid, "lo": lo, "hi": hi, "best": r})

    # ② 按「窗口里最好的那条命中分」排序，取前 limit 个
    windows.sort(key=lambda w: -w["best"]["score"])

    # ③ 取回窗口内全部块并拼成一段
    out, total = [], 0
    for w in windows[:limit]:
        chunks = store.chunks_by_ord_range(w["material_id"], w["lo"], w["hi"])
        if not chunks:
            continue
        text = _stitch([c["text"] for c in chunks])
        if not text:
            continue
        if total + len(text) > CONTEXT_MAX_CHARS and out:
            break                      # 超预算就停，保留已拿到的
        item = dict(w["best"])
        item["text"] = text
        item["page"] = chunks[0]["page"]
        item["page_to"] = chunks[-1]["page"]
        item["expanded"] = len(chunks)
        out.append(item)
        total += len(text)
    return out or results


# ---------- DeepSeek 生成 ----------

STRICT_SYSTEM = (
    "你是一位严谨的课程学习助手。规则：\n"
    "1. 只依据提供的【资料片段】回答问题，禁止使用资料之外的任何知识。\n"
    "2. 回答中引用资料时，必须在句子后面标注来源编号，格式如 [1]、[2]。\n"
    "3. **术语对应**：如果资料讲的是同一个概念，只是用的术语与提问不同"
    "（例如提问用「流水线 hazard」，而资料用的是 dependence / stall；"
    "或提问用中文译名，资料用英文原词），要按资料内容正常回答，"
    "并在开头用一句话点明术语对应关系，**不要因为字面上没有那个词就判定「没找到」**。\n"
    "4. 只有当资料确实**没有涉及这个主题**时，才回复一句话："
    "「资料库中未找到足够相关的内容，无法回答该问题。」并简短说明资料里大概涉及什么主题。"
    "不要猜测，不要编造。\n"
    "5. 用简体中文回答，条理清晰，适合学习复习场景。"
)

# ---------- 联网检索 ----------
# 「允许外部资料」= 真的去网上搜，不是跨课程检索（那是另一件事，且会污染 RAG 出处）。
# 不依赖任何 API key：抓搜索结果页。
# 源的选择是按实测定的：搜狗对中文问句最准；Bing 对中文长句常只匹配前几个字
# （问「2024 巴黎奥运中国金牌数」会返回「感动中国颁奖」「2024 年日历」）；
# DuckDuckGo 墙内连不通，等它超时纯属浪费，只作最后兜底。

_SEARCH_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# 搜狗被限流后的冷却截止时间（epoch 秒）
_sogou_block_until = 0.0


def _search_sogou(query: str, limit: int, client: httpx.Client) -> list[dict]:
    # 搜狗连续请求会返回「验证页」（~3.8KB、无结果块）。被限后冷却 2 分钟，
    # 别每次提问都先去撞一次墙 —— 直接走兜底源，响应快得多。
    global _sogou_block_until
    if time.time() < _sogou_block_until:
        raise RuntimeError("搜狗限流冷却中，跳过")
    r = client.get("https://www.sogou.com/web", params={"query": query},
                   headers={"User-Agent": _SEARCH_UA,
                            "Referer": "https://www.sogou.com/",
                            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    r.raise_for_status()
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    out = []
    for blk in soup.select("div.vrwrap")[: limit * 2]:
        a = blk.select_one("h3 a")
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if href.startswith("/"):
            href = "https://www.sogou.com" + href     # 搜狗结果是站内跳转链接
        if not href.startswith("http"):
            continue
        snip = None
        for sel in (".fz-mid", ".str-text-info", ".space-txt", ".text-layout", ".str_info"):
            el = blk.select_one(sel)
            if el and el.get_text(strip=True):
                snip = el
                break
        snippet = snip.get_text(" ", strip=True) if snip else ""
        if not snippet:
            # 聚合卡片/不同版式的摘要类名不固定，兜底取块内最长的段落；
            # 再不行就整块文本去掉标题 —— 光有标题，模型判断不了相关性
            ps = [p.get_text(" ", strip=True) for p in blk.select("p")]
            ps = [p for p in ps if len(p) > 15]
            if ps:
                snippet = max(ps, key=len)
            else:
                title_txt = a.get_text(" ", strip=True)
                snippet = blk.get_text(" ", strip=True).replace(title_txt, "", 1).strip()[:300]
        out.append({
            "title": a.get_text(" ", strip=True),
            "url": href,
            "snippet": snippet,
        })
        if len(out) >= limit:
            break
    if not out:
        _sogou_block_until = time.time() + 120
        raise RuntimeError(f"搜狗无结果（疑似验证页，响应 {len(r.text)} 字节），冷却 2 分钟")
    return out


def _search_ddg(query: str, limit: int, client: httpx.Client) -> list[dict]:
    r = client.post("https://html.duckduckgo.com/html/", data={"q": query},
                    headers={"User-Agent": _SEARCH_UA})
    r.raise_for_status()
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    out = []
    for a in soup.select(".result__a")[: limit * 2]:
        href = a.get("href") or ""
        m = re.search(r"uddg=([^&]+)", href)
        if m:
            href = urllib.parse.unquote(m.group(1))
        if not href.startswith("http"):
            continue
        parent = a.find_parent(class_="result")
        snip = parent.select_one(".result__snippet") if parent else None
        out.append({
            "title": a.get_text(" ", strip=True),
            "url": href,
            "snippet": snip.get_text(" ", strip=True) if snip else "",
        })
        if len(out) >= limit:
            break
    return out


def _search_bing(query: str, limit: int, client: httpx.Client) -> list[dict]:
    r = client.get("https://cn.bing.com/search",
                   params={"q": query, "ensearch": "0"},
                   headers={"User-Agent": _SEARCH_UA,
                            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    r.raise_for_status()
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    out = []
    for li in soup.select("li.b_algo")[:limit]:
        a = li.select_one("h2 a")
        if not a or not a.get("href"):
            continue
        p = li.select_one(".b_caption p") or li.select_one("p")
        out.append({
            "title": a.get_text(" ", strip=True),
            "url": a.get("href"),
            "snippet": p.get_text(" ", strip=True) if p else "",
        })
    return out


def web_search(query: str, limit: int = 5, timeout: float = 12.0) -> list[dict]:
    """联网检索，返回 [{title, url, snippet}]。失败返回 []（调用方负责降级）。"""
    q = (query or "").strip()
    if not q:
        return []
    # 这个问题本身是「讲讲这道题」，直接搜整句效果差；截掉问号后的口语部分
    q = re.sub(r"\s+", " ", q)[:120]
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for fn, name in ((_search_sogou, "sogou"), (_search_bing, "bing"), (_search_ddg, "ddg")):
            try:
                got = fn(q, limit, client)
            except Exception as e:                      # 网络/解析失败都换下一个源
                print(f"[search] {name} 失败：{type(e).__name__}: {e}", flush=True)
                continue
            if got:
                print(f"[search] 命中 {len(got)} 条（{name}）", flush=True)
                return got
    return []


def _web_block(web: list) -> str:
    """网页结果拼成上下文块：[W1] 标题 / 摘要 / URL。"""
    lines = []
    for i, w in enumerate(web, 1):
        lines.append(f"[W{i}] {w.get('title', '').strip()}\n"
                     f"{w.get('snippet', '').strip()}\n"
                     f"{w.get('url', '').strip()}")
    return "\n\n".join(lines)


# 「允许外部资料」模式：本地资料 + 联网网页两路材料，必须区分来源、不得伪造引用
EXTERNAL_SYSTEM = (
    "你是一位严谨的课程学习助手。本次给你两路材料：\n"
    "· 【课程资料片段】= 用户自己的课件，引用标 [1]、[2]…\n"
    "· 【联网检索结果】= 网页搜索摘要，引用标 [W1]、[W2]…\n"
    "规则：\n"
    "1. 优先用课程资料回答；两路内容冲突时以课程资料为准，并明确指出冲突在哪。\n"
    "2. 引用课程资料标 [n]，引用网页标 [Wn]，**两种编号绝不能混用**。\n"
    "3. 用到网页内容时，行文里要说明这是网络来源（如「网上资料指出…」），"
    "因为网络口径可能和老师讲的不一致。\n"
    "4. 两路都不足以回答时，可以用你自己的知识补充，但必须先说明「资料和网络检索都没找到」，"
    "再以「以下是资料之外的补充」起头；这部分不许标任何编号。\n"
    "5. 回答末尾单独一行列出引用到的网页链接（标题 - URL），最多 5 条。\n"
    "6. 严禁编造来源、页码或链接。\n"
    "7. 用简体中文回答，条理清晰，适合学习复习场景。"
)

GUIDE_PROMPT = (
    "请基于下面这门课程资料的片段，为我做一次「课程导学」，输出以下三部分：\n"
    "## 一、资料覆盖的主题\n列出资料中能看出的主题/知识点清单\n"
    "## 二、各主题重点\n每个主题用一两句话概括核心内容\n"
    "## 三、建议我先弄懂的问题\n给出 3 个适合我先问你的问题（附编号）\n"
    "只使用资料中的内容，引用时标注 [n]。"
)


def _build_context(results: list[dict]) -> str:
    parts = []
    for i, r in enumerate(results, 1):
        tag = f"{r['course_code']} · " if r.get("course_code") else ""
        parts.append(f"[{i}] {tag}{r['orig_name']} · 第{r['page']}页\n{r['text'][:800]}")
    return "\n\n".join(parts)


_proxy_state = {"ts": 0.0, "ok": True}
_direct_client = {"c": None}


def _direct_http_client(timeout):
    """不读 env 的 httpx client（复用一份，别每次调用都开连接池）。"""
    if _direct_client["c"] is None:
        _direct_client["c"] = httpx.Client(trust_env=False, timeout=timeout)
    return _direct_client["c"]


def _proxy_alive() -> bool:
    """环境变量里的代理还活着吗？60 秒缓存一次。

    踩过的坑：服务进程继承了一份 http_proxy（沙箱 / 临时代理），代理一关，
    进程里所有请求都变成 APIConnectionError: Connection error. ——
    表现出来就是「注释失败」「问答失败」，可网络本身是通的。
    所以这里先探一下端口，死了就绕开 env 直连。
    """
    now = time.time()
    if now - _proxy_state["ts"] < 60:
        return _proxy_state["ok"]
    url = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
           or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
    ok = True
    if url:
        import socket
        import urllib.parse
        try:
            p = urllib.parse.urlparse(url)
            host = p.hostname
            port = p.port or (443 if p.scheme == "https" else 80)
            if host:
                with socket.create_connection((host, port), timeout=0.4):
                    ok = True
        except OSError:
            ok = False
    if not ok and _proxy_state.get("ok"):
        # 只在状态翻转时打一行：以后看到「注释失败」先翻日志确认是不是这条
        import sys
        print(f"[core] 环境代理 {url} 不可达，改直连", file=sys.stderr, flush=True)
    _proxy_state.update(ts=now, ok=ok)
    return ok


def _client():
    """构造 DeepSeek 客户端。

    timeout 必须显式调大：openai SDK 默认的 connect 超时只有 5 秒。
    在网络需要绕代理 / 跨境线路的情况下，DNS + TCP + TLS 握手很容易超过 5 秒，
    表现出来的就是 APIConnectionError: Connection error.（实测踩过这个坑）

    代理不可达时用 trust_env=False 的 client 直连 —— 否则一份死掉的
    http_proxy 会让整个应用看起来「全挂了」。
    """
    cfg = load_config()
    if not cfg.get("api_key"):
        raise RuntimeError("尚未配置 DeepSeek API Key，请在右上角「设置」中填写")
    timeout = httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=20.0)
    extra = {}
    if not _proxy_alive():
        extra["http_client"] = _direct_http_client(timeout)
    return OpenAI(
        api_key=cfg["api_key"],
        base_url=cfg["base_url"],
        timeout=timeout,
        max_retries=2,
        **extra,
    )


def stream_chat(course_id: str, question: str, mode: str = "ask",
                allow_external: bool = False) -> Iterator[dict]:
    """流式生成回答。yield {"type": "citations"/"delta"/"done"/"error", ...}

    allow_external=True（「允许外部资料」）：额外做**联网检索**，网页结果作为
    第二路上下文喂给模型。本地检索仍然只限本课程 —— 跨课程检索是另一件事，
    会把别的课的页码混进出处里，不在这里做。
    """
    try:
        web = []
        if mode == "guide":
            results = _guide_context(course_id)
            user_content = GUIDE_PROMPT + "\n\n【资料片段】\n" + _build_context(results)
        else:
            results = retrieve(course_id, question, cross_course=False)
            if allow_external:
                web = web_search(question)
            if not results and not web and not allow_external:
                yield {
                    "type": "delta",
                    "text": "资料库中未找到足够相关的内容，无法回答该问题。\n\n"
                            "（已尝试在当前课程的所有资料中检索，没有片段达到相关度要求。"
                            "可以换个问法，或确认相关资料已上传到本课程；"
                            "也可以打开「允许外部资料」再问一次，我会联网搜。）",
                }
                yield {"type": "done", "citations": []}
                return
            blocks = []
            blocks.append("【课程资料片段】\n" + (_build_context(results) if results
                                                  else "（本次没有找到相关片段）"))
            if web:
                blocks.append("【联网检索结果｜网页，不是课程资料】\n" + _web_block(web))
            user_content = "\n\n".join(blocks) + f"\n\n【问题】\n{question}"

        store.add_message(course_id, "user", question)
        messages = [
            {"role": "system", "content": EXTERNAL_SYSTEM if allow_external else STRICT_SYSTEM},
            {"role": "user", "content": user_content},
        ]
        cfg = load_config()
        client = _client()
        stream = client.chat.completions.create(
            model=cfg["model"], messages=messages, stream=True, temperature=0.3,
        )
        full = []
        for event in stream:
            delta = event.choices[0].delta.content or ""
            if delta:
                full.append(delta)
                yield {"type": "delta", "text": delta}
        text = "".join(full)
        # course_code 必须带上：开了「允许外部资料」时检索会跨课程，
        # 前端要能标出「这条来自别的课」，否则用户会以为 RAG 串了数据。
        own_code = (store.get_course(course_id) or {}).get("code", "")
        cites = [
            {"n": i + 1, "orig_name": r["orig_name"], "page": r["page"],
             "material_id": r["material_id"],
             # Word 若已转出 PDF，引用按 PDF 呈现（页码是页、跳转进沉浸模式）
             "ext": _cite_ext(r),
             "course_code": r.get("course_code") or "",
             "foreign": bool(r.get("course_code")) and r["course_code"] != own_code}
            for i, r in enumerate(results)
        ]
        # 引用必须跟回答一起落库：以前只推给前端、不存库，刷新或切课程再回来，
        # 历史消息就没有出处可点了 —— 表现就是"引用跳转是坏的"。
        store.add_message(course_id, "assistant", text, cites)
        yield {"type": "done", "citations": cites}
    except Exception as e:  # noqa: BLE001
        yield {"type": "error", "message": str(e)}


# ---------- 出题 ----------

QUIZ_KIND_LABEL = {"choice": "四选一选择题", "short": "简答题", "mixed": "混合题型（选择+简答）"}


# ---------- 沉浸模式逐页注释 ----------

def _looks_drifted(seg: str) -> bool:
    """判断这条注释是不是「整段写成了原文语言」。

    实测：西语课件偶发整页被写成西班牙语（[Idea principal] / [Puntos clave] /
    [Términos]），英文课件偶发写成英文。模型镜像原文语言是概率性的，
    提示词压不住全部，所以要有这道出口检查。

    判据按「小标题」而不是整体中文占比：一页如果全是人名作品名，
    中文占比天然就低，但标题仍是【本页主旨】，那不是漂移。
    """
    if any(h in seg for h in ("本页主旨", "要点展开")):
        return False
    if _DRIFT_HEAD_RE.search(seg):
        return True
    return len(seg) >= 60 and sum(1 for ch in seg if "\u4e00" <= ch <= "\u9fff") < 5


_DRIFT_HEAD_RE = re.compile(
    r"(idea\s*principal|puntos?\s*clave|puntos?\s*importantes|key\s*points?|main\s*idea|"
    r"t[eé]rminos?|key\s*terms?|vocabulary|resumen|summary)",
    re.I,
)

# 模型偶尔自创小标题（【英文名词解释】之类），统一拉回固定写法
_HEAD_FIX_RE = re.compile(r"【\s*(英文名词解释|外语术语解释?|术语解释|专有名词|名词解释)\s*】")

_NOTE_STRUCT = (
    "请为其中每一页分别生成上课注释，每一页都必须严格按以下结构输出：\n"
    "第一行单独写：【第 X 页】（X 为该页页码）\n"
    "然后：【本页主旨】\n用一两句中文说明这页在讲什么。\n"
    "【要点展开】\n把该页要点展开成完整、能听懂的中文句子，用 1. 2. 3. 编号；"
    "原文是外语的直接译成中文表达；该页没有文字要点就写：本页无文字要点（可能是图表页）。\n"
    "【原文术语】\n只列该页文字中实际出现的外语术语（英语、西班牙语都算），"
    "每条一行：• 原词：中文解释；没有就写：本页无外语术语。\n"
    "**术语行不要标注语种** —— 不要写「（英语）」「（西班牙语）」，"
    "读者自己分得清；每条只保留「原词：中文解释」。\n"
    "页与页之间不要加分隔符，直接连续输出，不要输出任何其他内容。\n"
)

# 模型有时仍会给术语加「（英语）」「（西班牙语）」。读者自己分得清，
# 这个标注纯属噪音 —— 只剥术语条目行（以 • - * 开头），正文一律不动。
_LANG_TAG_RE = re.compile(
    r"[（(]\s*(?:英语|英文|西班牙语|西语|English|Spanish|Espa[ñn]ol)\s*[）)]"
)


def _strip_lang_tags(text: str) -> str:
    lines = []
    for line in text.split("\n"):
        if line.lstrip()[:1] in ("•", "-", "*", "·"):
            line = _LANG_TAG_RE.sub("", line)
            line = re.sub(r"\s+([：:])", r"\1", line)   # 去掉标注后残留的空格
        lines.append(line)
    return "\n".join(lines)


_HARD_RULE = (
    "\n\n【上一版这三页写成了原文语言，这是错误的】\n"
    "下面这些页必须**整段用简体中文重写**：正文、小标题、编号全部中文。\n"
    "三个小标题只能用：【本页主旨】【要点展开】【原文术语】——"
    "禁止出现 Idea principal / Puntos clave / Key points / Main idea / Términos 这类原文标题。\n"
    "页标记只能写【第 X 页】——禁止 [Page X] / [Página X]。\n"
)


def generate_page_notes_batch(course_name: str, pages: list) -> dict:
    """一次调用为多页生成注释，返回 {page_no: note}。

    **注释一律输出中文**，不管原文是英语、西班牙语还是中文。
    原文是外语时要求先读懂再译成中文（不逐字硬翻），术语段保留原词 + 中文解释。

    外层还有一道语言校验：整页写成原文语言的（西语课件实测会偶发）不算成功，
    丢掉后**立刻用更硬的指令重问一次**。只靠提示词压不住概率性漂移。

    pages: [(page_no, page_text), ...]。解析失败的页不会出现在返回值里
    （调用方下一轮会补跑）。
    """
    if not pages:
        return {}
    cfg = load_config()
    client = _client()
    # 输出预算：每页注释约 900 token，再加余量。原来固定 2400 在 8 页批次会被截断，
    # 最后一页就存成半截内容；这里按实际页数给足，上限 8000。
    out_tokens = min(8000, max(1200, len(pages) * 900 + 400))

    def ask(batch: list, extra_rule: str = "") -> dict:
        sub_list = "、".join(str(p[0]) for p in batch)
        sub_body = "\n\n".join(f"【第 {pno} 页文字】\n{text[:2500]}" for pno, text in batch)
        prompt = (
            f"你是课程「{course_name}」的助教。下面是同一份上课课件 PDF 中第 {sub_list} 页"
            "提取出的文字（可能因排版提取不完整，按能提取的内容理解）。\n"
            "【硬性要求，违反即视为错误】\n"
            "1. 输出语言**只能是简体中文**。原文无论是英语、西班牙语还是中文都一样。\n"
            "2. 外语内容要读懂之后用中文讲清楚，不要逐字硬翻，不要保留整段外语原文。\n"
            "3. 唯一允许出现外语的地方是【原文术语】里的「原词」。\n"
            "3b. 【原文术语】的每一行只写「• 原词：中文解释」，**禁止标注语种**"
            "（不要出现「（英语）」「（西班牙语）」这类括号）。\n"
            "4. **人名、作品名、机构名保留原文写法**（如 Alauda Ruiz de Azúa、Cinco lobitos、"
            "Igloo Films），需要解释时在括号里补中文；不要音译成人名、不要把片名意译成中文 ——"
            "这门课考的是西语原名，译成中文等于帮倒忙。\n"
            + extra_rule +
            _NOTE_STRUCT +
            f"\n{sub_body}"
        )
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=out_tokens,
        )
        return _parse_note_output(resp, batch)

    def _parse_note_output(resp, batch) -> dict:
        choice = resp.choices[0]
        content = choice.message.content or ""
        truncated = getattr(choice, "finish_reason", "") == "length"
        # 按页标记切分解析。标记随语言变化：中文【第 X 页】/ 英文 [Page X] / 西语 [Página X]
        matches = list(re.finditer(
            r"【第\s*(\d+)\s*页】|\[\s*Page\s*(\d+)\s*\]|\[\s*Página\s*(\d+)\s*\]",
            content, re.I))

        def _mark_no(m):
            return int(next(g for g in m.groups() if g))

        # 被截断时最后一段大概率是半截的，丢掉它，让调用方下一轮重新生成
        if truncated and matches:
            print(f"[notes] 输出触顶被截断，丢弃最后一段 p{_mark_no(matches[-1])}")
            matches = matches[:-1]
        allowed = {p[0] for p in batch}
        parsed = {}
        for k, m in enumerate(matches):
            pno = _mark_no(m)
            seg_end = matches[k + 1].start() if k + 1 < len(matches) else len(content)
            seg = content[m.end():seg_end].strip()
            if seg and pno in allowed:
                parsed[pno] = seg
        return parsed

    out = ask(pages)
    drifted = [p for p, seg in out.items() if _looks_drifted(seg)]
    if drifted:
        print(f"[notes] {len(drifted)} 页写成了原文语言，重问：{sorted(drifted)}")
        for p in drifted:
            out.pop(p, None)
        retry_batch = [(p, t) for p, t in pages if p in drifted]
        retried = ask(retry_batch, _HARD_RULE)
        for p, seg in retried.items():
            if not _looks_drifted(seg):
                out[p] = seg
        if any(p not in out for p in drifted):
            print(f"[notes] 重问后仍有 {sorted(p for p in drifted if p not in out)} 页不合格，留给下一轮")

    for p, seg in list(out.items()):
        out[p] = _strip_lang_tags(_HEAD_FIX_RE.sub("【原文术语】", seg))
    return out


# ---------- HandBook 扫描 ----------

# ---------- Word → PDF ----------
# Word 文档要走和 PDF 一样的阅读 / 圈画 / 逐页注释，前提是**有固定分页**。
# 用 LibreOffice 转一份 PDF，下游全部复用 PDF 那条链路；转不了就退回 HTML 阅读器。
_SOFFICE_CANDIDATES = (
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/opt/homebrew/bin/soffice",
    "/usr/local/bin/soffice",
)


def soffice_path() -> str:
    for p in _SOFFICE_CANDIDATES:
        if os.path.exists(p):
            return p
    return shutil.which("soffice") or ""


def has_pdf_preview(material_id: str) -> bool:
    """docx 是否已经有转换出的 PDF（决定前端走沉浸模式还是 HTML 阅读器）。"""
    from .config import material_file_path
    return os.path.exists(material_file_path(material_id, "pdf"))


def convert_docx_to_pdf(src: str, out_dir: str = "") -> str:
    """docx → PDF，返回产物路径；没装 LibreOffice 或转换失败返回空串。

    产物按源文件主名命名，正好落在 material_file_path(mid, "pdf") 上，
    所以下游的阅读器、页图渲染、分页注释都不用改路径规则。

    用独立的 UserInstallation 目录：并发转换时 LibreOffice 会争用默认 profile
    直接失败，指定一个临时 profile 就避开了。
    """
    exe = soffice_path()
    if not exe or not os.path.exists(src):
        return ""
    out_dir = out_dir or os.path.dirname(src)
    stem = os.path.splitext(os.path.basename(src))[0]
    out = os.path.join(out_dir, stem + ".pdf")
    try:
        subprocess.run(
            [exe, "--headless", "--norestore", "--nolockcheck",
             "-env:UserInstallation=file:///tmp/lo_profile_" + str(os.getpid()),
             "--convert-to", "pdf", "--outdir", out_dir, src],
            check=True, timeout=180,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out if os.path.exists(out) and os.path.getsize(out) > 0 else ""


def doc_bytes_to_docx(raw: bytes) -> bytes:
    """上传流里的 .doc 字节 → .docx 字节；转换失败返回 b""。

    上传和批量导入都走这里，避免每个入口各写一遍临时文件逻辑。
    """
    import tempfile
    if not raw:
        return b""
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.doc")
        with open(src, "wb") as f:
            f.write(raw)
        out = convert_doc_to_docx(src, td)
        if not out:
            return b""
        with open(out, "rb") as f:
            return f.read()


def convert_doc_to_docx(src: str, out_dir: str) -> str:
    """旧版 .doc（Word 97-2003 二进制格式）→ .docx，返回产物路径，失败返回空串。

    为什么需要单独这一步：python-docx 和 mammoth 都只认 OOXML（.docx），
    读不了 .doc 的二进制结构。macOS 自带 textutil 能转，转完就和普通 docx 一样，
    下游的解析、HTML 阅读器、逐页注释全都不用改。

    没有 LibreOffice 也能用 —— textutil 是系统自带的，不需要额外安装。
    """
    import shutil as _shutil
    if not os.path.exists(src):
        return ""
    exe = _shutil.which("textutil") or ("/usr/bin/textutil" if os.path.exists("/usr/bin/textutil") else "")
    if not exe:
        return ""
    stem = os.path.splitext(os.path.basename(src))[0]
    out = os.path.join(out_dir, stem + ".docx")
    try:
        subprocess.run([exe, "-convert", "docx", "-output", out, src],
                       check=True, timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out if os.path.exists(out) and os.path.getsize(out) > 0 else ""


def _cite_ext(row: dict) -> str:
    """引用该按什么呈现：Word 已有转换版就按 PDF（页码是页、跳转进沉浸模式），
    否则用它自己的扩展名。"""
    ext = (row.get("ext") or "pdf").lower()
    if ext == "docx" and has_pdf_preview(str(row.get("material_id") or "")):
        return "pdf"
    return ext


def docx_to_html_cached(path: str) -> str:
    """docx 转 HTML，带磁盘缓存（mammoth 转换不便宜，同一份文档只转一次）。

    缓存失效条件：源文件 mtime 或大小变化（重传 HandBook 会自动重建）。
    """
    import mammoth
    cache_dir = os.path.join(os.path.dirname(path), ".htmlcache")
    os.makedirs(cache_dir, exist_ok=True)
    st = os.stat(path)
    key = f"{os.path.basename(path)}.{int(st.st_mtime)}.{st.st_size}.html"
    cache_path = os.path.join(cache_dir, key)
    if os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            return f.read()
    with open(path, "rb") as f:
        html = mammoth.convert_to_html(f).value
    with open(cache_path, "w", encoding="utf-8") as f:
        f.write(html)
    # 清掉该文件的旧缓存版本，避免堆积
    for old_file in os.listdir(cache_dir):
        if old_file.startswith(os.path.basename(path) + ".") and old_file != key:
            try:
                os.remove(os.path.join(cache_dir, old_file))
            except OSError:
                pass
    return html


# ---------- HandBook 日期解析 ----------
# HandBook 里的日期写法杂（13/Dec/2026、13/12/2026、2026-12-13、Dec 13, 2026），
# 且常带时刻（13/Dec/2026 23:59）。**换算一律在 Python 侧做，不交给模型**——
# 让模型自行换算是日期写错的直接来源（实测编出过原文根本不存在的年份）。

_MONTH_NAMES = {
    m: i for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun",
         "jul", "aug", "sep", "oct", "nov", "dec"], 1)
}


def _month_num(token: str):
    """'Dec' / 'December' / '12' → 12；认不出返回 None。"""
    t = (token or "").strip().lower().rstrip(".")
    if t[:3] in _MONTH_NAMES:
        return _MONTH_NAMES[t[:3]]
    if t.isdigit() and 1 <= int(t) <= 12:
        return int(t)
    return None


def parse_date_text(raw: str):
    """日期文字 → 'YYYY-MM-DD' 或 'YYYY-MM-DDTHH:MM'；认不出返回 None。

    刻意只认「明确的年月日」，不做任何推算（比如"只在手册里出现过的年份"这种）。
    认不出就让调用方丢弃这条，而不是猜一个日期出来。
    """
    if not raw:
        return None
    s = str(raw).strip()
    day = mon = year = None

    m = re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", s)          # 2026-12-13
    if m:
        year, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"\b(\d{1,2})[-/.](\d{1,2}|[A-Za-z]{3,9})[-/.](\d{4})\b",
                      s)                                                   # 13/Dec/2026、13/12/2026
        if m:
            day, year, mon = int(m.group(1)), int(m.group(3)), _month_num(m.group(2))
        else:
            m = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
                          s)                                               # Dec 13, 2026
            if m:
                mon, day, year = _month_num(m.group(1)), int(m.group(2)), int(m.group(3))
            else:
                m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b",
                              s)                                           # 13 December 2026
                if m:
                    day, mon, year = int(m.group(1)), _month_num(m.group(2)), int(m.group(3))

    if not (day and mon and year):
        return None
    if not (1 <= day <= 31 and 1 <= mon <= 12 and 1990 <= year <= 2100):
        return None

    hh = mm = None
    t = re.search(r"\b(\d{1,2}):(\d{2})\b", s)
    if t and int(t.group(1)) <= 23 and int(t.group(2)) <= 59:
        hh, mm = int(t.group(1)), int(t.group(2))

    base = f"{year:04d}-{mon:02d}-{day:02d}"
    return f"{base}T{hh:02d}:{mm:02d}" if hh is not None else base


# 扫原文日期用的模式（覆盖 parse_date_text 支持的全部写法）
_DATE_SCAN_RE = re.compile(
    r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b"
    r"|\b\d{1,2}[-/.]\d{1,2}[-/.]\d{4}\b"
    r"|\b\d{1,2}[-/.][A-Za-z]{3,9}[-/.]\d{4}\b"
    r"|\b[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\.?,?\s+\d{4}\b"
)


def collect_dates(text: str) -> set:
    """扫出原文里**真实存在**的日期（YYYY-MM-DD）集合，用作防幻觉白名单。"""
    out = set()
    for m in _DATE_SCAN_RE.finditer(text or ""):
        iso = parse_date_text(m.group(0))
        if iso:
            out.add(iso[:10])
    return out


def _irrelevant_spans(text: str) -> list:
    """原文里「不是课程 DDL」的字符区间：Cut-off Date 行、Resit Assessment 区块。

    注意这里返回的是**区间**而不是日期值 —— 同一个日期可能既出现在补考区块里，
    又（作为真正的 Due Date）出现在主考核表格里（ISA104 的 09/Oct/2026 就是如此）。
    按日期值剔除会连带把合法的那次也删掉，所以必须按位置判断。
    """
    spans = []
    for m in re.finditer(r"Cut-?off\s*Date[^\n]{0,120}", text or "", re.I):
        spans.append((m.start(), m.end()))
    for m in re.finditer(r"Resit\s+Assessment", text or "", re.I):
        end = m.end() + 1200
        stop = re.search(r"SECTION\s+[A-Z]", text[m.end():end], re.I)
        if stop:
            end = m.end() + stop.start()
        spans.append((m.start(), end))
    return spans


def usable_dates(text: str) -> set:
    """可作为 DDL 的日期集合：原文里真实存在，且**至少有一次合法出现**。

    作为防幻觉白名单用 —— 模型给的日期必须在这里面，否则判定为编造。
    """
    spans = _irrelevant_spans(text)
    out = set()
    for m in _DATE_SCAN_RE.finditer(text or ""):
        iso = parse_date_text(m.group(0))
        if not iso:
            continue
        if any(s <= m.start() < e for s, e in spans):
            continue                       # 落在无关区块内的这一次出现，忽略
        out.add(iso[:10])
    return out


def scan_handbook(path: str, ext: str = "pdf") -> dict:
    """AI 扫描 HandBook，一次调用同时提取两类信息：

    - components：考核构成（名称 + 权重%）
    - ddls：重要时间节点（事项 + 截止时间，取自表格的 Due Date 列；
      无时刻为 YYYY-MM-DD，有时刻为 YYYY-MM-DDTHH:MM）
    - skipped：被判为不可用而丢弃的条目（补考区块 / 日期编造 / 无法解析），供排查

    一次调用拿两份结果，避免为了扫 DDL 再花一次额度。
    只做预填，用户可完全手工修改。
    返回 {"components": [...], "ddls": [...], "skipped": [...]}
    """
    if ext == "docx":
        text = "\n".join(parse_docx(path))
    else:
        text = "\n".join(t for _, t in parse_pdf(path))
    text = text[:15000]
    if len(text.strip()) < 50:
        raise ValueError("HandBook 中没有可提取的文字")

    prompt = (
        "下面是一份大学课程/项目手册（HandBook）的文本。请提取两类信息：\n"
        "A. 考核构成：找到 Assessment / Marking Scheme 部分，提取每个组成部分的 "
        "name（名称，保留英文原名）和 weight（占总分的百分比数字）。\n"
        "B. 重要时间节点（DDL）：只从**考核表格**里取，不要从规章制度段落里取。"
        "这类表格的表头通常是 Assessment Task / Weighting / Release Date / Due Date，"
        "**只取 Due Date 列（截止日），绝对不要用 Release Date（发布日）**。\n"
        "   · 每条提取 title（事项名称）与 due_raw（**原样照抄手册中的日期文字**，"
        '例如 "13/Dec/2026 23:59"；**不要换算成 YYYY-MM-DD、不要补全、不要推算**）。\n'
        "   · 每条还要标 section：位于主考核表格内填 \"main\"；位于 Resit Assessment"
        "（补考）区块内填 \"resit\"；其他位置填 \"other\"。\n"
        "   · 表格里日期写成 \"/\" 或留空的行表示没有日期，请直接跳过。\n"
        "   · 重要规律：表格文本里每行日期的排列是「先 Release Date、后 Due Date」，"
        "同一行出现两个日期时**后一个才是 Due Date**，取它；只出现一个日期时就用它。\n"
        "   · 忽略 Cut-off Date（选课/退课截止日）。\n"
        "要求：\n"
        "1. 忽略得分、等级说明等其他信息；某一类找不到就返回空数组。\n"
        "2. weight 是 0-100 的数字（不带百分号）。\n"
        "3. 各考核项的权重之和应当等于 100%。表格里若有 Total / Overall / 合计 / 总计 "
        "这类**汇总行**，请忽略它，不要当成考核项。\n"
        '4. 只输出 JSON：{"components":[{"name":"Coursework 1","weight":30}],'
        '"ddls":[{"title":"Final Group Project","due_raw":"13/Dec/2026 23:59","section":"main"}]}\n\n'
        f"【手册文本】\n{text}"
    )
    import json as _json
    cfg = load_config()
    client = _client()
    resp = client.chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "user", "content": prompt}],
        temperature=0.1,
        response_format={"type": "json_object"},
    )
    data = _json.loads(resp.choices[0].message.content)

    out = []
    for comp in data.get("components", [])[:12]:
        try:
            w = float(comp.get("weight"))
        except (TypeError, ValueError):
            continue
        if w <= 0:
            continue
        out.append({"name": str(comp.get("name") or "Component"), "weight": w})

    # 汇总行兜底：HandBook 的表格常有一行「Total / Overall 100%」，模型偶尔会给它
    # 编个名字（实测出现过叫 "Exam" 的）混进考核项，表现是合计正好变成 200%，
    # 且其中恰有一条正好 100%。出现这种情况就剔除那一条。
    if len(out) > 1 and abs(sum(c["weight"] for c in out) - 200) < 0.5:
        hundred = [c for c in out if abs(c["weight"] - 100) < 0.5]
        if len(hundred) == 1:
            out.remove(hundred[0])

    # DDL：模型只负责「挑出哪条、原样引用日期文字」，换算与校验全部在代码里做。
    # 三道门：① 补考区块剔除；② 日期用 parse_date_text 解析（模型不参与换算）；
    #         ③ 解析结果必须出现在原文日期白名单里，否则判定为编造并丢弃。
    known = usable_dates(text)
    ddls, skipped = [], []
    for d in data.get("ddls", [])[:30]:
        title = str(d.get("title") or "").strip()
        raw = str(d.get("due_raw") or d.get("due") or "").strip()
        section = str(d.get("section") or "main").strip().lower()
        if not title or not raw:
            continue
        if section == "resit":
            skipped.append(f"{title}｜补考区块，已跳过")
            continue
        iso = parse_date_text(raw)
        if not iso:
            skipped.append(f"{title}｜日期无法解析：{raw}")
            continue
        if iso[:10] not in known:
            skipped.append(f"{title}｜日期不在手册原文中：{raw}")
            continue
        ddls.append({"title": title, "due": iso, "due_raw": raw})

    return {"components": out, "ddls": ddls, "skipped": skipped}


# ---------- 知识点单元 ----------
# chunk 是检索单位，不是知识单位：滑窗切块为保证召回而设置重叠，相邻块往往是
# 同一段内容的延续。以 chunk 为出题单位会产出大量语义重复的碎片题，
# 也无法回答「这门课覆盖了多少」——因为 chunk 数量会随切块参数变化。
#
# 本项目资料是 PPT 导出的 PDF，**一页就是一个知识主题**，页是天然且稳定的边界。
# 于是按页聚合、超长页再按字数拆分。unit_key 只依赖「资料 + 页 + 段号」，
# 资料内容不变它就永远不变，覆盖率台账才能跨次累积。

MAX_UNIT_CHARS = 1500        # 单个知识点单元的字数上限（超长页按此拆分）
BATCH_MAX_UNITS = 6          # 全面覆盖时每批最多处理几个知识点
BATCH_CHAR_BUDGET = 7000     # 每批原文总量上限，控制单次请求的输入规模


def _unit_keys(material_id: str, page: int, chars: int) -> list:
    """一页拆成几个知识点单元、各自 key 是什么。

    这是 unit_key 的**唯一定义处** —— chrome 别处不要另写一份，
    覆盖率分子分母对不上就会显示成「练过却说没覆盖」。
    """
    if chars <= 0:
        return []                                   # 空页不成单元
    n = max(1, -(-chars // MAX_UNIT_CHARS))         # 向上取整
    if n == 1:
        return [f"{material_id}#p{page}"]
    return [f"{material_id}#p{page}#{k}" for k in range(n)]


def _page_is_meta(chars: int, head: str) -> bool:
    """这一页是不是封面/目录（不出题、也不计入覆盖率分母）。

    轻量路径只有页首采样，必须截到同一长度上限再判 ——
    head 是多块拼接的，可能超过 600 字，_is_meta_page 会因长度检查直接放行。
    """
    return chars <= _META_PAGE_MAX_CHARS and _is_meta_page((head or "")[:_META_PAGE_MAX_CHARS])


def unit_keys_for(material_ids: list) -> list:
    """范围内全部知识点单元的 key。不读正文，覆盖率统计走这条轻量路径。

    必须和 build_knowledge_units 用**同一套过滤**：封面/目录页在那里被跳过，
    这里也得跳过，否则分母里混进几十个永远不会出题的页，
    覆盖率就永远到不了 100%（实测 SOE101 天花板只有 93%）。
    """
    keys = []
    for material_id, page, chars, head in store.chunk_sizes_for_materials(material_ids):
        if _page_is_meta(chars, head):
            continue
        keys.extend(_unit_keys(material_id, page, chars))
    return keys


# 封面 / 目录 / 日程页：内容是元信息而不是知识点。
# 用字数上限兜住「正文页提到 assessment」的情况 —— 那种是在讲评分规则，属于课程内容，
# 不能一起过滤掉。只有又短又满是元信息词的页才判为 meta。
_META_PAGE = re.compile(
    r"agenda|schedule|assessment|grading|learning outcomes|today'?s (task|plan)|"
    r"course outline|目录|课程安排|考核|学习目标|主讲人|讲师|lecturer|instructor",
    re.I,
)
_META_PAGE_MAX_CHARS = 600


def _is_meta_page(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > _META_PAGE_MAX_CHARS:
        return False
    return bool(_META_PAGE.search(t))


def build_knowledge_units(material_ids: list) -> list:
    """把 chunk 按页聚合成知识点单元（出题的基本单位）。"""
    rows = store.chunks_for_materials(material_ids)
    if not rows:
        return []
    by_page, order = {}, []
    for r in rows:
        k = (r["material_id"], int(r["page"]))
        if k not in by_page:
            by_page[k] = []
            order.append(k)
        by_page[k].append(r)

    units = []
    for mid, page in order:
        chunks = sorted(by_page[(mid, page)], key=lambda x: int(x.get("ord") or 0))
        total = sum(len(c.get("text") or "") for c in chunks)
        keys = _unit_keys(mid, page, total)
        if not keys:
            continue
        text = "\n".join(c.get("text") or "" for c in chunks).strip()
        if not text:
            continue
        # 封面 / 目录 / 日程 / 考核说明这类页没有可考的知识点，
        # 硬做成单元只会逼模型出「主讲人是谁」「目录有哪些章节」这种题。
        if _is_meta_page(text):
            continue
        if len(keys) == 1:
            segs = [text]
        else:
            size = -(-total // len(keys))
            # 按 keys 的数量切，**不过滤空段** —— 段数必须与 unit_keys_for 完全一致
            segs = [text[i * size:(i + 1) * size] for i in range(len(keys))]
        head = chunks[0]
        for key, seg in zip(keys, segs):
            units.append({
                "unit_key": key,
                "material_id": mid,
                "orig_name": head.get("orig_name") or "",
                "ext": head.get("ext") or "pdf",
                "page": page,
                "text": seg,
            })
    return units


def _pack_units(units: list, max_units: int, char_budget: int) -> list:
    """按字数预算打包：短知识点多装、长的少装，避免一批里塞进整节内容。"""
    out, batch, used = [], [], 0
    for u in units:
        if batch and (len(batch) >= max_units or used + len(u["text"]) > char_budget):
            out.append(batch)
            batch, used = [], 0
        batch.append(u)
        used += len(u["text"])
    if batch:
        out.append(batch)
    return out


# 元信息题：问谁讲的、目录是什么、这页讲了什么 —— 对备考零价值。
# 提示词里已经禁止，但模型偶尔还是会犯，这里兜一道（宁缺毋滥）。
_META_Q = re.compile(
    r"主讲人|讲师|授课人|课程安排|考核|评分标准|联系方式|目录|第几章|第几页|"
    r"本页讲(了)?什么|这一讲讲|lecturer|instructor|who is the (teacher|lecturer)|"
    r"agenda|schedule|assessment|grading|contact|file name|"
    r"what does this (slide|page|lecture) (talk about|cover)",
    re.I,
)


def _quiz_is_meta(q: dict) -> bool:
    text = (q.get("question") or "") + " " + " ".join(q.get("options") or [])
    return bool(_META_Q.search(text))


# 难度分档。默认 standard —— 之前只有「挑战」一档（排查/推理），
# 用户反馈太难：从「复述原文」直接跳到「多步推理」，中间少了「理解」这一层。
_LEVEL_BLOCK = {
    "basic": (
        "【难度：基础】\n"
        "目标是**确认你真的懂了概念**，不要设复杂场景、不要多步推理。\n"
        "适合的题：\n"
        "- 判断某种说法对不对（拿常见误解当干扰项：看起来像对的错说法）\n"
        "- 两个容易混的概念，区别在哪\n"
        "- 某个术语 / 机制在什么情况下适用、解决什么问题\n"
        "**不要抠具体语法细节、参数顺序、罕见特性**。如果这一页全是语法表/参数表，"
        "就出「这个机制解决什么问题」「它和 XX 有什么区别」，不要出「这段代码输出什么」。\n"
        "【正例】页内容：外键约束\n"
        "→ Q: Which statement about a FOREIGN KEY constraint is correct?\n"
        "  （选项里放几种常见误解，选对就说明概念清楚）\n\n"
    ),
    "standard": (
        "【难度：标准】\n"
        "目标是**在典型情形下用得出来**：给一个直接、常见的场景，"
        "问该怎么做 / 会得到什么结果 / 为什么要这样设计。\n"
        "**一个弯就够**，别套两三层；不考生僻边界。\n"
        "【正例】页内容：外键约束\n"
        "→ Q: A row is inserted into Enrollment with a StudentID that does not exist in "
        "Students. With a FOREIGN KEY defined, what happens?\n"
        "  （典型情形，考约束何时生效，不是背定义）\n\n"
    ),
    "challenge": (
        "【难度：挑战】\n"
        "目标是**排查与推理**：给一个容易写错的做法 / 设计 / 语句，问题在哪、为什么、怎么改；"
        "或改动某个前提，推断结果怎么变。\n"
        "可以用边界情况和反直觉结论，但必须能从片段推出来。\n"
        "【正例】页内容：二级索引\n"
        "→ Q: The optimizer will not use a secondary index even if it exists. "
        "Should the designer still add it?\n"
        "  （要权衡开销与收益，不是查条文）\n\n"
    ),
}
_LEVELS = tuple(_LEVEL_BLOCK)

# 题型规则。之前只写了「简答题 options 为空数组」，模型照旧给 4 个选项 ——
# 因为整段提示词的语境都是选择题。必须按题型说清「全部出什么、不要出什么」。
_KIND_RULE = {
    "choice": (
        "**全部出四选一选择题**：每题 4 个选项（A/B/C/D），answer 填正确字母。\n"
    ),
    "short": (
        "**全部出简答题**：options 必须是**空数组 []**，一个选项都不要给 —— "
        "这是要我自己写答案的题，给了选项就变成选择题了。\n"
        "answer 写完整参考答案（英文，3~5 句，把要点说全）。\n"
    ),
    "mixed": (
        "**选择题与简答题交替**：奇数题四选一（4 个选项、answer 填字母），"
        "偶数题简答（options 为空数组、answer 写参考答案）。\n"
    ),
}


def _norm_level(level: str) -> str:
    level = (level or "").strip().lower()
    return level if level in _LEVEL_BLOCK else "standard"


def _quiz_from_units(units: list, kind: str = "choice", temperature: float = 0.7,
                     difficulty: str = "standard") -> list:
    """给一批知识点单元，一次调用生成题目。

    单元直接作为 context 条目 —— refs 的编号就是单元编号，每道题据此回填
    unit_key，覆盖率才有依据。
    """
    if not units:
        return []
    parts = [f"[{i}] {u['orig_name']} · 第{u['page']}页\n{u['text']}"
             for i, u in enumerate(units, 1)]
    context = "\n\n".join(parts)
    prompt = (
        "你是这门课的出题老师。下面每个编号片段是课件的一页，"
        f"请为每一个片段各出 1 道题（共 {len(units)} 道，题型：{QUIZ_KIND_LABEL.get(kind, '选择题')}），"
        "用于**备考**。\n\n"
        "【唯一核心标准】\n"
        "好题能区分「真懂了」和「背了这句原文」。**任何把课件原句抄一遍就能答的题，都不要出。**\n\n"
        "【绝对不要出】\n"
        "- 元信息：主讲人/讲师是谁、这一讲讲了什么、目录有哪些章节、课程安排、"
        "考核占比、联系方式、文件叫什么、第几页\n"
        "- 纯定义复述：「X 是什么」，且答案就是原文那一句\n"
        "- 无意义数字记忆（除非数字本身就是考点，如存储范围、复杂度量级）\n\n"
        "【反例（出了等于浪费备考时间）】\n"
        "→ Q: Who is the lecturer of this lecture?          ✗ 元信息\n"
        "→ Q: What is a foreign key?                         ✗ 原文抄一句就能答\n"
        "→ Q: What does this slide talk about?               ✗ 问了个寂寞\n\n"
        + _LEVEL_BLOCK[_norm_level(difficulty)] +
        "【硬性格式】\n"
        "- **全部英文**：question / options / answer / explanation 一律英文，"
        "术语保持原文；我要靠刷这些题适应英文授课与考试\n"
        + _KIND_RULE.get(kind, _KIND_RULE["choice"]) +
        "- **选项质量**：四个选项都要「看起来像对的」—— 用常见误解做干扰项，"
        "不要放「procedures can never accept parameters」这种一眼假的凑数项；"
        "正确项也不能明显比其他项长\n"
        "- answer：正确选项字母，或简答的参考答案；explanation 用英文讲清**为什么**（2~3 句）\n"
        "- **每题必填 refs**（所依据的片段编号，如 [2]）\n"
        "- 题干必须自包含：不许写「如下图」「上表所示」「图中第 X 行」—— 你看到的只有文字，"
        "图不在里面。需要图里的信息就用文字描述出来；实在离不开图的（如 what the query plan "
        "looks like），跳过该片段、少出一题\n"
        "- 只输出 JSON：{\"questions\":[{\"question\":\"...\",\"options\":[\"A...\",\"B...\",\"C...\",\"D...\"],"
        "\"answer\":\"A\",\"explanation\":\"...\",\"refs\":[1],\"level\":\"medium\"}]}\n\n"
        "【难度标注 level（必填）】\n"
        "按**答对它需要想几步**判：\n"
        "- easy：认出概念 / 记住区别就能答，一步\n"
        "- medium：要在一个典型情形里用一次，两步\n"
        "- hard：要排查、权衡取舍、或考虑边界，三步以上\n"
        "**这一项独立于上面选的出题档位**：档位是目标，level 是这题实际长什么样，"
        "两者允许不一致（比如选了标准档，但某道题抽到的页偏细，level 就该老实标 hard）。\n"
        "不要为了整齐一律标 medium —— 那样这个标签就没用了。\n\n"
        f"【资料片段】\n{context}"
    )
    cfg = load_config()
    client = _client()
    resp = client.chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "user", "content": prompt}],
        temperature=temperature,
        response_format={"type": "json_object"},
    )
    import json as _json
    data = _json.loads(resp.choices[0].message.content)
    qs = data.get("questions", [])
    out = []
    dropped = 0
    for idx, q in enumerate(qs[:len(units)]):
        # 提示词已经要求不许出元信息题，但模型偶尔还是会给 —— 这里兜一道
        if _quiz_is_meta(q):
            dropped += 1
            continue
        refs = []
        for n in (q.get("refs") or []):
            if isinstance(n, int) and 1 <= n <= len(units):
                u = units[n - 1]
                refs.append({"n": n, "material_id": u["material_id"],
                             "orig_name": u["orig_name"], "page": u["page"],
                             "ext": _cite_ext(u)})
        # 归属知识点：取它引用的第一个片段；模型漏填 refs 时退回「按出题顺序对齐」
        if refs:
            owner = units[refs[0]["n"] - 1]
        elif len(qs) == len(units):
            owner = units[idx]
        else:
            owner = None
        out.append({
            "question": q.get("question", ""),
            # 简答题一律不带选项：模型偶尔还是会塞 4 个进来（它把题型当成了选择题），
            # 清空比让前端显示一道「有选项的简答题」诚实
            "options": [] if kind == "short" else (q.get("options") or []),
            "answer": q.get("answer", ""),
            "explanation": q.get("explanation", ""),
            "refs": refs,
            "level": str(q.get("level") or "").lower(),   # easy/medium/hard，store 侧再校验
            "unit_key": owner["unit_key"] if owner else "",
            "material_id": owner["material_id"] if owner else "",
            "page": owner["page"] if owner else 0,
        })
    if dropped:
        print(f"[quiz] 丢弃 {dropped} 道元信息题（主讲人/目录/日程这类）", flush=True)
    return out


def generate_quiz(course_id: str, material_ids: list, num: int = 5, kind: str = "choice",
                  difficulty: str = "standard") -> dict:
    """练习模式出题：按知识点单元抽样，**优先抽还没出过题的**。

    这样日常练习本身就在推进覆盖率，而不是反复考同一批内容。
    返回 {questions, units_total, units_fresh}。
    """
    units = build_knowledge_units(material_ids)
    if not units:
        raise ValueError("所选范围内没有已解析成功的资料内容")
    import random
    covered = store.covered_unit_keys(course_id)
    fresh = [u for u in units if u["unit_key"] not in covered]
    picked = random.sample(fresh, min(num, len(fresh))) if fresh else []
    if len(picked) < num:                       # 新的不够，从已覆盖里补齐题量
        rest = [u for u in units if u["unit_key"] in covered]
        # 复用时优先挑「出过题最少」的页，同样少的再随机打散 ——
        # 不然已经刷满的那几页会被反复抽中（实测一页出了 8 道）。
        cnt = store.coverage_counts(course_id)
        rest.sort(key=lambda u: (cnt.get(u["unit_key"], 0), random.random()))
        picked += rest[:num - len(picked)]
    if not picked:
        picked = random.sample(units, min(num, len(units)))
    random.shuffle(picked)
    return {
        "questions": _quiz_from_units(picked, kind, difficulty=difficulty),
        "units_total": len(units),
        "units_fresh": len(fresh),
    }


def generate_quiz_full(course_id: str, material_ids: list, kind: str = "choice",
                       on_progress=None, max_batches: int = 40,
                       difficulty: str = "standard") -> dict:
    """全面覆盖出题：遍历范围内**所有未出过题**的知识点，分批生成。

    分批是这里的关键——一次调用处理一批知识点，调用次数从「单元数」压到
    「单元数 ÷ 每批个数」；否则一门课几百个知识点就是几百次请求。
    """
    units = build_knowledge_units(material_ids)
    if not units:
        raise ValueError("所选范围内没有已解析成功的资料内容")
    covered = store.covered_unit_keys(course_id)
    todo = [u for u in units if u["unit_key"] not in covered]
    batches = _pack_units(todo, BATCH_MAX_UNITS, BATCH_CHAR_BUDGET)
    run = batches[:max_batches]
    added = 0
    for i, batch in enumerate(run, 1):
        qs = _quiz_from_units(batch, kind, difficulty=difficulty)
        store.save_quiz_questions(course_id, qs)
        added += len(qs)
        if on_progress:
            on_progress(i, len(run), added)
    return {
        "total_units": len(units),
        "pending_units": len(todo),
        "batches": len(run),
        "truncated": len(batches) > len(run),
        "added": added,
    }


def coverage_report(course_id: str, material_ids: list = None,
                    batch_limit: int = 40, sec_per_batch: float = 12.0) -> dict:
    """覆盖率报告：总体进度 + 按资料明细 + 剩余工作量预估。

    material_ids 为空时按该课程全部「已解析成功」的资料统计。

    为什么要给工作量预估：一轮全面覆盖的规模可能差两个数量级 —— 几份课件
    约 200 个知识点（十几批就完事），而范围里混进一本千页教材就是几千个
    知识点、几百批、几小时。**在启动前把代价摊给用户看**，比让他点下去干等强。
    """
    if not material_ids:
        material_ids = [m["id"] for m in store.list_materials(course_id)
                        if m["status"] == "ready"]
    if not material_ids:
        return {"total": 0, "covered": 0, "pending": 0, "percent": 0.0,
                "batches": 0, "this_run_batches": 0, "eta_seconds": 0,
                "truncated": False, "by_material": []}

    per_mat_total: dict[str, int] = {}
    total = 0
    for mid, page, chars, head in store.chunk_sizes_for_materials(material_ids):
        if _page_is_meta(chars, head):
            continue          # 与 unit_keys_for 同一口径，否则两个接口的覆盖率对不上
        n = len(_unit_keys(mid, page, chars))
        if not n:
            continue
        per_mat_total[mid] = per_mat_total.get(mid, 0) + n
        total += n

    covered_map = store.coverage_by_material(course_id)
    covered = sum(min(per_mat_total.get(mid, 0), n)
                  for mid, n in covered_map.items() if mid in per_mat_total)
    pending = max(0, total - covered)
    batches = -(-pending // BATCH_MAX_UNITS) if pending else 0     # 向上取整（下界估算）
    this_run = min(batches, batch_limit)

    names = {m["id"]: m["orig_name"] for m in store.list_materials(course_id)}
    by_material = [
        {"material_id": mid, "orig_name": names.get(mid, ""),
         "total": n, "covered": min(n, covered_map.get(mid, 0))}
        for mid, n in sorted(per_mat_total.items(), key=lambda x: -x[1])
    ]
    return {
        "total": total,
        "covered": covered,
        "pending": pending,
        "percent": round(covered * 100 / total, 1) if total else 0.0,
        "batches": batches,
        "this_run_batches": this_run,
        "eta_seconds": int(this_run * sec_per_batch),
        "truncated": batches > this_run,
        "by_material": by_material,
    }


def _guide_context(course_id: str, per_material: int = 6, max_chars: int = 12000) -> list[dict]:
    """导学模式：从每份资料取开头几块，拼出课程全貌。"""
    mats = store.list_materials(course_id)
    results = []
    total = 0
    for m in mats:
        rows = [r for r in store.all_chunks_with_vectors(course_id)
                if r["material_id"] == m["id"]]
        rows.sort(key=lambda r: (r["page"], 0))
        for r in rows[:per_material]:
            total += len(r["text"])
            results.append({
                "material_id": r["material_id"], "orig_name": r["orig_name"], "ext": r.get("ext") or "pdf",
                "page": r["page"], "text": r["text"], "score": 0,
            })
            if total > max_chars:
                return results
    return results


# ---------- 知识图：AI 起草原图 ----------
# 只负责「起个草」，之后这张图归用户维护（拖动 / 改字 / 增删都在前端写库）。
# 刻意不生成任何进度、正确率、页码统计 —— 用户明确说过那些对他没意义。

MAP_PROMPT = (
    "你在帮一个大学生把课件整理成一张概念图。\n"
    "规则：\n"
    "1. 每份资料给 5-8 个节点，最多 3 层（课程/主题 → 章节 → 知识点）。\n"
    "2. 节点文字 6-14 个字，用名词短语，不要整句、不要「本页讲了…」这种描述。\n"
    "3. 必须给出 page：该知识点主要出现在第几页（用我给的页码，不要编）。\n"
    "4. parent 填父节点的下标（从 0 开始）；顶层主题的 parent 填 -1。\n"
    "5. material 填该知识点来自第几份资料（下标从 0 开始）。\n"
    "6. 不要输出目录页、封面、考核说明这类内容。\n"
    "只输出 JSON：{\"nodes\":[{\"label\":\"…\",\"parent\":-1,\"page\":12,\"material\":0}]}\n"
)


def generate_map_draft(course_id: str, material_ids: list) -> dict:
    """按所选资料生成一张草稿图（节点 + 层级），坐标在返回前算好。

    - 每份资料最多取 18 页，均匀抽样：整本塞进去会超上下文，只取前几页又只看得到引言
    - 返回的节点带 x/y，前端直接渲染，不需要再跑一次布局
    """
    cfg = load_config()
    if not cfg.get("api_key"):
        raise ValueError("还没配置 API Key")

    units = build_knowledge_units(material_ids)
    by_mat: dict[str, list] = {}
    name_of: dict[str, str] = {}
    for u in units:
        by_mat.setdefault(u["material_id"], []).append(u)
        name_of[u["material_id"]] = u.get("orig_name") or ""

    blocks, used = [], []
    for mid in material_ids:
        us = by_mat.get(mid) or []
        if not us:
            continue
        step = max(1, len(us) // 18)
        sample = us[::step][:18]
        idx = len(used)
        used.append(mid)
        body = "\n".join(f"p{u['page']}: {(u['text'] or '')[:260]}" for u in sample)
        blocks.append(f"【资料 {idx}】{name_of.get(mid, '')}\n{body}")
    if not blocks:
        raise ValueError("所选资料还没有解析成功的正文")

    prompt = MAP_PROMPT + "\n" + "\n\n".join(blocks)
    resp = _client().chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "user", "content": prompt}],
        temperature=0.2,
        max_tokens=2000,
        response_format={"type": "json_object"},
    )
    data = json.loads(resp.choices[0].message.content or "{}")
    raw = data.get("nodes") or []

    clean = []
    for n in raw:
        label = str(n.get("label") or "").strip()[:60]
        if not label:
            continue
        try:
            page = int(n.get("page") or 0)
        except (TypeError, ValueError):
            page = 0
        try:
            mi = int(n.get("material") or 0)
        except (TypeError, ValueError):
            mi = 0
        try:
            parent = int(n.get("parent")) if n.get("parent") is not None else -1
        except (TypeError, ValueError):
            parent = -1
        clean.append({
            "label": label,
            "page": max(0, page),
            "material_id": used[mi] if 0 <= mi < len(used) else "",
            "parent": parent if -1 <= parent < len(raw) else -1,
        })
    if not clean:
        raise ValueError("模型没有给出可用的节点")

    _layout_map(clean)
    return {"nodes": clean, "materials": used}


def _layout_map(nodes: list) -> None:
    """给草稿节点算坐标：深度定 y，叶子顺序定 x。

    前端只是把结果画出来；用户之后怎么拖都行，坐标会写回库里。
    """
    children: dict[int, list] = {}
    for i, n in enumerate(nodes):
        children.setdefault(n["parent"], []).append(i)

    x_cursor = [0.0]
    X_GAP, Y_GAP = 210.0, 130.0

    def walk(idx: int, depth: int) -> float:
        kids = children.get(idx, [])
        if not kids:
            x = x_cursor[0]
            x_cursor[0] += X_GAP
        else:
            xs = [walk(k, depth + 1) for k in kids]
            x = sum(xs) / len(xs)
        nodes[idx]["x"] = round(x, 1)
        nodes[idx]["y"] = round(120 + depth * Y_GAP, 1)
        return x

    for root in children.get(-1, []):
        walk(root, 0)
    # 没有根的节点（模型给了坏 parent）也不能丢：挂在最后一层
    for i, n in enumerate(nodes):
        if "x" not in n:
            n["x"] = round(x_cursor[0], 1)
            n["y"] = round(120 + Y_GAP * 2, 1)
            x_cursor[0] += X_GAP


# ---------- 速查表：AI 生成四段 ----------
# 结构固定：术语 / 公式 / 代码模板 / 易错点。每一条都带页码 ——
# 速查表的价值一半在「考前能扫一眼」，另一半在「想细看时知道翻哪页」。

# 以前这里写死了「每段最多 8 条」+ 每份资料只抽 16 页，一门课上完只剩 8 个词，
# 用户原话「词汇实在太少」。现在改成：每份资料按字数均匀抽样 → 打包成多批 →
# 每批都要把术语收全 → 合并去重。一门大课能出几百条。

CHEAT_PROMPT = (
    "你在帮一个大学生做考前速查表，这份表会在考场上被快速扫读。只输出 JSON，"
    "四个键：terms / formulas / code / pitfalls。\n"
    "为了省 token，每条用**数组**表示，不要用对象：\n"
    "terms:     [[\"术语（英文原词 / 缩写 / 符号）\",\"一句中文解释，≤60字\",页码,资料下标]]\n"
    "formulas:  [[\"公式或规则（纯文本，如 R(A,B) = ...）\",\"什么时候用\",页码,资料下标]]\n"
    "code:      [[\"这段代码解决什么\",\"代码（最多 8 行）\",页码,资料下标]]\n"
    "pitfalls:  [[\"容易错 / 容易混的点\",页码,资料下标]]\n"
    "规则：\n"
    "1. terms 要把这段材料里出现的**所有**术语、缩写、符号、函数/命令名、算法名、定理名都收进来，"
    "包括看起来简单的；条数不设上限，宁多勿漏。同一个东西的不同写法各算一条。\n"
    "2. formulas 最多 12 条，code 最多 8 条，pitfalls 最多 10 条；没有就给空数组。\n"
    "3. 页码必须是我给出的行首页码，不要编；资料下标是方括号里的数字。\n"
    "4. 解释要能独立看懂：必要时用「例：」带一个最小例子，不要写「本页介绍了…」这种空话。\n"
    "5. 只依据给定材料，不要补充材料里没有的内容；不确定的不要写。\n"
)

CHEAT_SECTION_CAPS = {"formulas": 60, "code": 40, "pitfalls": 60}


def _json_lenient(text: str) -> dict:
    """模型输出被 max_tokens 截断时，尽量把已经完整的那部分救回来。

    一整批几百条术语很容易顶到输出上限，截断后 json.loads 直接报错 ——
    这里是「丢掉最后半条」而不是「整批作废」。
    """
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 从后往前找最后一个能闭合的位置（只看末尾 4000 字符，别把整篇重试上千次）
    for cut in range(len(text), max(0, len(text) - 4000), -1):
        if text[cut - 1] in "}]":
            try:
                return json.loads(text[:cut] + ("}" if text[cut - 1] == "]" else ""))
            except json.JSONDecodeError:
                continue
    raise ValueError(f"模型输出不是合法 JSON：{text[:120]!r}")


def cheat_batches(material_ids: list, per_mat_chars: int = 12000,
                  batch_chars: int = 15000):
    """把所选资料切成人能承受的多批提示词。

    每份资料按字数**均匀抽样**到 per_mat_chars：整本塞进去会超上下文，
    只取前几页又只看得到引言（一门课的术语大多在中后段）。
    返回 (batches, used_material_ids)，每行自带 `[资料下标] p页码:`。
    """
    units = build_knowledge_units(material_ids)
    if not units:
        return [], []
    by_mat: dict[str, list] = {}
    for u in units:
        by_mat.setdefault(u["material_id"], []).append(u)
    used = [m for m in material_ids if by_mat.get(m)]

    lines_by_mat = []
    for mid in used:
        us = by_mat[mid]
        total = sum(len(u["text"] or "") for u in us)
        if total <= per_mat_chars or not us:
            sel = us
        else:
            # 按「目标条数」等间隔取。按字数累加判断会把每个单元都放进来
            # （单元动辄几百字，累计值永远追得上步长）—— 实测 21 份资料出了 75 批。
            avg = total / len(us)
            keep = max(1, int(per_mat_chars / max(1.0, avg)))
            step = len(us) / float(keep)
            sel = [us[min(len(us) - 1, int(i * step))] for i in range(keep)]
        mi = used.index(mid)
        lines_by_mat.append(
            [f"[{mi}] p{u['page']}: {(u['text'] or '')[:600]}" for u in sel])

    batches, cur, size = [], [], 0
    for lines in lines_by_mat:
        for line in lines:
            if cur and size + len(line) + 1 > batch_chars:
                batches.append("\n".join(cur))
                cur, size = [], 0
            cur.append(line)
            size += len(line) + 1
    if cur:
        batches.append("\n".join(cur))
    return batches, used


def _cheat_key(section: str, title: str, body: str) -> tuple:
    """去重键：同一术语在不同批次里被重复抽出是常态。

    归一化要狠一点：2's complement 与 2’s complement、`LOOP` 与 LOOP 都是同一个词，
    只去空白的话它们会并排出现两次。
    """
    def flat(s):
        s = re.sub(r"[\s'‘’“”`\"\-_.]", "", s or "")
        return s.lower()

    if section == "code":                   # 代码标题会重复（「查询模板」），带上正文开头
        return (section, flat(title) + "|" + flat(body[:60]))
    if section == "pitfalls":               # 易错点没有标题
        return (section, flat(body[:80]))
    return (section, flat(title))


def _cheat_entry(v, keys: tuple) -> dict:
    """模型可能给数组（省 token）也可能给对象，统一成 dict 再取字段。"""
    if isinstance(v, dict):
        return v
    if isinstance(v, (list, tuple)):
        return {k: (v[i] if i < len(v) else None) for i, k in enumerate(keys)}
    return {}


def _cheat_collect(items: list, seen: set, data: dict, pick_material) -> None:
    def add(section, title, body, page, material):
        title, body = str(title or "").strip(), str(body or "").strip()
        if not title and not body:
            return
        key = _cheat_key(section, title, body)
        if key in seen:
            return
        seen.add(key)
        items.append({
            "section": section,
            "title": title[:200],
            "body": body[:2000],
            "page": max(0, int(page or 0)),
            "material_id": pick_material(material),
        })

    def as_int(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    for t in data.get("terms") or []:
        t = _cheat_entry(t, ("term", "def", "page", "material"))
        add("terms", t.get("term"), t.get("def"), as_int(t.get("page")), t.get("material"))
    for f in data.get("formulas") or []:
        f = _cheat_entry(f, ("expr", "note", "page", "material"))
        add("formulas", f.get("expr"), f.get("note"), as_int(f.get("page")), f.get("material"))
    for c in data.get("code") or []:
        c = _cheat_entry(c, ("title", "code", "page", "material"))
        add("code", c.get("title") or "代码", c.get("code"), as_int(c.get("page")), c.get("material"))
    for p in data.get("pitfalls") or []:
        p = _cheat_entry(p, ("text", "page", "material"))
        add("pitfalls", "", p.get("text"), as_int(p.get("page")), p.get("material"))


def _cheat_finish(items: list) -> list:
    """封顶 + 排序：术语按字母序，考前翻起来才像速查表。"""
    out = []
    for sec in ("terms", "formulas", "code", "pitfalls"):
        rows = [x for x in items if x["section"] == sec]
        cap = CHEAT_SECTION_CAPS.get(sec)
        if cap:
            rows = rows[:cap]
        if sec in ("terms", "formulas"):
            rows.sort(key=lambda x: (x["title"] or "").lower())
        out.extend(rows)
    return out


def generate_cheat(course_id: str, material_ids: list, progress=None) -> list:
    """分批把整门课的术语扫一遍，返回可直接落库的 items。

    progress(done, total) 给前端显示「第 3/14 批」—— 十几批调用要好几分钟，
    没有进度条用户会以为卡死了。
    """
    cfg = load_config()
    if not cfg.get("api_key"):
        raise ValueError("还没配置 API Key")

    batches, used = cheat_batches(material_ids)
    if not batches:
        raise ValueError("所选资料还没有解析成功的正文")

    def pick_material(v) -> str:
        try:
            i = int(v or 0)
        except (TypeError, ValueError):
            i = 0
        return used[i] if 0 <= i < len(used) else ""

    items, seen, errors = [], set(), []
    total = len(batches)
    for bi, body in enumerate(batches):
        if progress:
            progress(bi, total)
        try:
            resp = _client().chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "user", "content": CHEAT_PROMPT + "\n\n" + body}],
                temperature=0.2,
                max_tokens=8000,        # 一批几百条术语，6000 会被截断
                response_format={"type": "json_object"},
            )
            data = _json_lenient(resp.choices[0].message.content or "{}")
        except Exception as e:              # noqa: BLE001  单批失败不该毁掉整份表
            errors.append(f"{type(e).__name__}: {e}"[:160])
            continue
        _cheat_collect(items, seen, data, pick_material)

    if progress:
        progress(total, total)
    if not items:
        hint = f"（{errors[0]}）" if errors else ""
        raise ValueError("模型没有给出可用内容" + hint)
    return _cheat_finish(items)



# ---------- 知识图：从速查表长出来 ----------
# 不再从资料原文抽节点 —— 那是在「概括课件」，不是知识网络。
# 现在速查表就是知识点全集，AI 负责分主题 + 说出点与点之间是什么关系。

THEME_PROMPT = (
    "下面是一门课的全部知识点标题。为它设计 10–12 个主题（每个 ≤12 个字，"
    "像「进程调度」「内存层次」），要覆盖整门课的内容，不要出现「其他」「杂项」。\n"
    "只输出 JSON：{\"themes\":[\"主题1\",\"主题2\", ...]}\n"
)

ASSIGN_PROMPT = (
    "把下面每个知识点归入给定主题之一（用主题序号）。\n"
    "硬要求：每个编号必须且只能出现一次，一个都不能漏。\n"
    "只输出 JSON：{\"groups\":[[主题序号,[编号,...]], ...]}\n"
)


def _theme_taxonomy(cfg: dict, items: list, want: int = 12) -> list:
    """先定主题表：后面所有批次都往这套名字里塞，簇名才不会一会儿一个叫法。"""
    titles = "\n".join(
        f"{i}. {(it.get('title') or (it.get('body') or '')[:20])}"
        for i, it in enumerate(items, 1))
    resp = _client().chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "user", "content": THEME_PROMPT + "\n" + titles}],
        temperature=0.3,
        max_tokens=800,
        response_format={"type": "json_object"},
    )
    data = _json_lenient(resp.choices[0].message.content or "{}")
    themes = [str(t).strip()[:24] for t in (data.get("themes") or []) if str(t).strip()]
    themes = [t for t in themes if not _is_dump_cluster(t)]
    if len(themes) < 4:
        raise ValueError("模型没有给出可用的主题划分")
    return themes[:max(6, want + 4)]


def _assign_themes(cfg: dict, lines: list, themes: list, batch: int = 80) -> list:
    """每 80 条一批归类，输出只有编号 —— 这是保证「一个不漏」的关键。"""
    assign: dict = {}
    tlist = "\n".join(f"{i}={t}" for i, t in enumerate(themes))
    n = len(lines)
    for start in range(0, n, batch):
        chunk = list(range(start + 1, min(start + batch, n) + 1))
        body = "\n".join(lines[k - 1] for k in chunk)
        resp = _client().chat.completions.create(
            model=cfg["model"],
            messages=[{"role": "user",
                       "content": ASSIGN_PROMPT + f"\n主题：\n{tlist}\n\n知识点：\n{body}"}],
            temperature=0.2,
            max_tokens=3000,
            response_format={"type": "json_object"},
        )
        data = _json_lenient(resp.choices[0].message.content or "{}")
        for g in (data.get("groups") or []):
            if isinstance(g, dict):
                g = [g.get("theme") or g.get("t"), g.get("items") or g.get("ids") or []]
            if not isinstance(g, (list, tuple)) or len(g) < 2:
                continue
            try:
                ti = int(g[0])
            except (TypeError, ValueError):
                continue
            if not (0 <= ti < len(themes)):
                continue
            for v in (g[1] or []):
                try:
                    k = int(v)
                except (TypeError, ValueError):
                    continue
                if k in chunk and k not in assign:
                    assign[k] = ti

    clusters = []
    for ti, name in enumerate(themes):
        ids = [k for k in range(1, n + 1) if assign.get(k) == ti]
        if ids:
            clusters.append({"name": name, "ids": ids})
    return clusters


def _split_oversized(cfg: dict, clusters: list, lines: list, limit: int = 26) -> list:
    """一个主题吃掉上百个点时，分区会长成两三千像素高的长条。

    让模型把它再拆成 2–3 个子主题（只给它自己那批编号，输出很短）；
    拆不动就按 18 个一组切块，至少版面不崩。
    """
    out = []
    for c in clusters:
        if len(c["ids"]) <= limit:
            out.append(c)
            continue
        want = min(3, max(2, len(c["ids"]) // limit + 1))
        body = "\n".join(lines[k - 1] for k in c["ids"] if 1 <= k <= len(lines))
        prompt = (
            f"主题「{c['name']}」里的知识点太多了，把它拆成 {want} 个子主题"
            "（每个名字 ≤12 字，别再用原名字）。\n"
            "硬要求：每个编号必须且只能出现一次。\n"
            "只输出 JSON：{\"clusters\":[[\"子主题\",[编号,...]], ...]}\n\n" + body
        )
        subs = []
        try:
            resp = _client().chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=2500,
                response_format={"type": "json_object"},
            )
            got = _json_lenient(resp.choices[0].message.content or "{}")
            subs = [x for x in _normalize_clusters(got.get("clusters") or [], len(lines))
                    if not _is_dump_cluster(x["name"])]
        except Exception:                 # noqa: BLE001  拆不动就走切块兜底
            subs = []
        if len(subs) >= 2:
            out.extend(subs)
        else:
            for i in range(0, len(c["ids"]), 18):
                chunk = c["ids"][i:i + 18]
                suffix = f" {i // 18 + 1}" if len(c["ids"]) > 18 else ""
                out.append({"name": (c["name"] + suffix)[:24], "ids": chunk})
    return out

MAP_EDGE_PROMPT = (
    "下面是这门课的全部知识点（编号、所在簇、标题、解释）。给它们加连线。\n"
    "类型只能取这五种：\n"
    "  depends  —— 前者是理解后者的基础\n"
    "  prereq   —— 前者是后者严格意义上的前置知识\n"
    "  contrast —— 容易混淆，通常放在一起对比\n"
    "  apply    —— 前者是解决后者 / 实现后者时用到的方法或工具\n"
    "  cause    —— 前者导致后者的结果\n"
    "方向：a → b 表示「a 是前提 / 原因 / 工具」。\n"
    "要求：\n"
    "1. 连线总数约为知识点数的 1.2–1.8 倍；每个知识点至少被连一次。\n"
    "2. 只连真的有关的；跨簇的连线尤其重要（那是这张图的价值所在）。\n"
    "3. 同一对知识点最多一条线。\n"
    "只输出 JSON，用数组省 token：{\"edges\":[[a,b,\"kind\"], ...]}\n"
)

MAP_EDGE_KINDS = {"depends", "prereq", "contrast", "apply", "cause"}
CHEAT_SECTION_LABEL = {"terms": "术语", "formulas": "公式", "code": "代码", "pitfalls": "易错"}

# 分区布局常数，前端画格子要跟这里对齐（节点宽 190 / 高 44）
_MAP_COLS = 3
_MAP_REGION_W = 650
_MAP_COL_GAP = 80
_MAP_ROW_GAP = 90
_MAP_ITEM_COLS = 3
_MAP_ITEM_W = 190
_MAP_ITEM_H = 44
_MAP_GAP_X, _MAP_GAP_Y = 14, 34
_MAP_PAD = 26


def generate_map_from_cheat(course_id: str, items: list) -> dict:
    """把（几乎）全部速查条目变成节点：定主题 → 逐批归类 → 连线。

    为什么分三步：让模型一次「分组 + 连线」时输出太长，它会**只归一部分点**
    （实测 278 条只归了 139 条，剩下全堆进「其他」）。现在的做法是
    ① 先定一套固定的主题名（10~12 个），② 每 80 条一批往里塞（输出只有编号，
    漏不掉），③ 最后单独跑连线。每步输出都短，覆盖率才守得住。
    """
    cfg = load_config()
    if not cfg.get("api_key"):
        raise ValueError("还没配置 API Key")
    items = list(items)[:900]
    if not items:
        raise ValueError("速查表还是空的 —— 先生成速查表，再让它长成知识图")

    lines = []
    for i, it in enumerate(items, 1):
        sec = CHEAT_SECTION_LABEL.get(it.get("section") or "", "")
        title = it.get("title") or (it.get("body") or "")[:24]
        note = re.sub(r"\s+", " ", it.get("body") or "")[:70]
        lines.append(f"{i}. [{sec}] {title}：{note}")
    listing = "\n".join(lines)

    # ① 主题表：先把整门课切成固定的 10~12 个主题，后面每批都往这套名字里塞
    themes = _theme_taxonomy(cfg, items)
    # ② 逐批归类
    clusters = _assign_themes(cfg, lines, themes)
    # ②b 有个主题吃掉太多点时再拆一层：区域高度不能失控
    clusters = _split_oversized(cfg, clusters, lines)
    # ③ 连线：带上「主题 → 编号」，跨主题关系才有依据
    cl_lines = "\n".join(
        f"- {c['name']}：{','.join(str(k) for k in c['ids'])}" for c in clusters)
    resp2 = _client().chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "user", "content": MAP_EDGE_PROMPT
                   + "\n\n【知识点】\n" + listing
                   + "\n\n【主题划分】\n" + cl_lines}],
        temperature=0.2,
        max_tokens=8000,
        response_format={"type": "json_object"},
    )
    edge_data = _json_lenient(resp2.choices[0].message.content or "{}")

    data = {"clusters": clusters, "edges": edge_data.get("edges") or []}
    nodes, edges = _build_map_graph(items, data)
    _layout_map_clusters(nodes, edges)
    return {"nodes": nodes, "edges": edges}


def _normalize_clusters(raw: list, n: int) -> list:
    """把模型的簇输出统一成 [{'name', 'ids'}]，并按出现顺序去重。"""
    out, used = [], set()
    for c in raw:
        if isinstance(c, dict):
            name, ids = c.get("name"), c.get("items") or c.get("ids") or []
        elif isinstance(c, (list, tuple)) and len(c) >= 2:
            name, ids = c[0], c[1] or []
        else:
            continue
        name = str(name or "").strip()[:24]
        keep = []
        for v in ids:
            try:
                k = int(v)
            except (TypeError, ValueError):
                continue
            if 1 <= k <= n and k not in used:
                used.add(k)
                keep.append(k)
        if name and keep:
            out.append({"name": name, "ids": keep})
    return out


def _is_dump_cluster(name: str) -> bool:
    """「其他 / 杂项 / 未分类」这类筐：模型分类偷懒的产物，不能当真主题。"""
    n = (name or "").strip()
    return any(t in n for t in ("其他", "其它", "杂项", "未分类", "补充", "misc", "other"))


def _build_map_graph(items: list, data: dict) -> tuple:
    """把模型输出翻译成「簇节点 → 条目节点 + 语义连线」。"""
    n = len(items)
    clusters = _normalize_clusters(data.get("clusters") or [], n)
    # 硬上限：一个分区最多 30 个点（约 10 行）。模型偶尔会把一半知识点塞进
    # 一个主题，那会让分区变成两三千像素高的长条 —— 这里不靠模型自觉。
    capped = []
    for c in clusters:
        if len(c["ids"]) <= 30:
            capped.append(c)
            continue
        for i in range(0, len(c["ids"]), 18):
            capped.append({"name": f"{c['name']} {i // 18 + 1}"[:24],
                           "ids": c["ids"][i:i + 18]})
    clusters = capped
    assign: dict = {}
    for ci, c in enumerate(clusters):
        for k in c["ids"]:
            assign[k] = ci

    # 模型漏掉的条目：绝不能从图上消失。量大就拆几个小簇，
    # 否则一个「其他知识点」会变成 47 行高的巨型区域，把版面顶穿。
    missed = [k for k in range(1, n + 1) if k not in assign]
    for chunk_i in range(0, len(missed), 20):
        chunk = missed[chunk_i:chunk_i + 20]
        name = "其他知识点" if len(missed) <= 20 else f"其他知识点 {chunk_i // 20 + 1}"
        clusters.append({"name": name, "ids": chunk})
        for k in chunk:
            assign[k] = len(clusters) - 1

    nodes = []
    for c in clusters:
        nodes.append({
            "label": c["name"], "note": f"{len(c['ids'])} 个知识点",
            "is_group": 1, "parent": -1, "material_id": "", "page": 0,
        })
    base = len(nodes)
    for k, it in enumerate(items, 1):
        title = (it.get("title") or "").strip()
        body = re.sub(r"\s+", " ", it.get("body") or "").strip()
        # 节点上只放得下一行：易错点没有标题，取第一个分句当名字。
        # 整句硬塞进去会被裁成「…，如」这种半截话。
        if title:
            label = title[:30]
        else:
            label = (re.split(r"[，,。;；、:：]", body)[0][:14] or "知识点")
        nodes.append({
            "label": label,
            "note": body[:200],
            "is_group": 0,
            "parent": assign.get(k, 0),
            "material_id": it.get("material_id") or "",
            "page": int(it.get("page") or 0),
        })

    edges, seen = [], set()
    for e in (data.get("edges") or []):
        if isinstance(e, dict):
            a, b, kind = e.get("a"), e.get("b"), e.get("kind")
        elif isinstance(e, (list, tuple)) and len(e) >= 2:
            a, b = e[0], e[1]
            kind = e[2] if len(e) > 2 else "depends"
        else:
            continue
        try:
            a, b = int(a), int(b)
        except (TypeError, ValueError):
            continue
        if not (1 <= a <= n and 1 <= b <= n) or a == b:
            continue
        kind = kind if kind in MAP_EDGE_KINDS else "depends"
        key = (min(a, b), max(a, b), kind)
        if key in seen:
            continue
        seen.add(key)
        edges.append({"from": base + a - 1, "to": base + b - 1, "kind": kind})

    # 每个知识点都要有线：模型漏掉的，挂到同簇里连接最多的那个点上。
    # 图上孤零零一个方块，等于告诉用户「这个点不重要」。
    deg: dict = {}
    for e in edges:
        deg[e["from"]] = deg.get(e["from"], 0) + 1
        deg[e["to"]] = deg.get(e["to"], 0) + 1
    for k in range(1, n + 1):
        idx = base + k - 1
        if deg.get(idx):
            continue
        peers = [base + j - 1 for j in clusters[assign[k]]["ids"] if j != k]
        if peers:
            best = max(peers, key=lambda p: (deg.get(p, 0), -p))
            edges.append({"from": best, "to": idx, "kind": "depends"})
            deg[best] = deg.get(best, 0) + 1
            deg[idx] = 1
        else:                            # 簇里只有它一个：连到簇标题，别留孤点
            edges.append({"from": assign[k], "to": idx, "kind": "belongs"})
    return nodes, edges


def _layout_map_clusters(nodes: list, edges: list = None) -> None:
    """分区排布：每个主题一块网格区域，关联强的主题排在相邻格子。

    以前那套「叶子顺序定 x」的树形布局，几百个节点会排成两万像素长条。
    现在先按主题之间的连线强度排个顺序（贪心：每一步挑和上一个主题连得最紧的），
    再按蛇形铺进格子 —— 相关主题挨着，跨主题的线就不会横穿整张图。

    试过真做力导向，但几百像素见方的矩形块互相排斥很容易发散（实测坐标跑到 4 万），
    还得再写一套约束；贪心排序 + 蛇形格子确定、可复现，效果也够。
    """
    groups = [n for n in nodes if n.get("is_group")]
    if not groups:
        return
    kids: dict = {}
    for i, n in enumerate(nodes):
        if not n.get("is_group"):
            kids.setdefault(int(n.get("parent") or 0), []).append(i)

    sizes = []
    for gi in range(len(groups)):
        rows = max(1, -(-len(kids.get(gi, [])) // _MAP_ITEM_COLS))
        sizes.append((_MAP_REGION_W, 144 + (rows - 1) * (_MAP_ITEM_H + _MAP_GAP_Y)))

    # 主题之间的连接强度：nodes 里的 parent 就是簇下标，edges 里的 from/to
    # 是节点下标 —— 全程用下标，别去摸 id（草稿节点还没有 id）
    weight: dict = {}
    parent_g: dict = {}
    for i, n in enumerate(nodes):
        if n.get("is_group"):
            continue
        p = int(n.get("parent") or 0)
        if 0 <= p < len(groups):
            parent_g[i] = p
    for e in (edges or []):
        a, b = e.get("from"), e.get("to")
        if a is None or b is None:
            continue
        ga, gb = parent_g.get(a), parent_g.get(b)
        if ga is None or gb is None or ga == gb:
            continue
        key = (min(ga, gb), max(ga, gb))
        weight[key] = weight.get(key, 0) + 1

    order = _greedy_cluster_order(len(groups), weight)
    # 列数随主题数走：几十个分区还排 4 列，画布会变成两三万像素的长条。
    # 目标接近方形，肉眼（和滚轮）都好处理。
    cols = max(3, min(7, int((len(groups) * 1.15) ** 0.5 + 0.5)))

    row_y = 60.0
    for ri in range(0, len(order), cols):
        row = order[ri:ri + cols]
        row_h = max(sizes[gi][1] for gi in row)
        for ci, gi in enumerate(row):
            # 蛇形：奇数行反向，相邻行的首尾不会隔着整行远
            col = ci if (ri // cols) % 2 == 0 else len(row) - 1 - ci
            x0 = 60 + col * (_MAP_REGION_W + _MAP_COL_GAP)
            y0 = row_y
            g = groups[gi]
            g["x"] = round(x0 + _MAP_REGION_W / 2, 1)
            g["y"] = round(y0 + 34, 1)
            for mi, ni in enumerate(kids.get(gi, [])):
                r, c = divmod(mi, _MAP_ITEM_COLS)
                nodes[ni]["x"] = float(x0 + _MAP_PAD + _MAP_ITEM_W / 2
                                       + c * (_MAP_ITEM_W + _MAP_GAP_X))
                nodes[ni]["y"] = float(y0 + 96 + r * (_MAP_ITEM_H + _MAP_GAP_Y))
        row_y += row_h + _MAP_ROW_GAP

    for n in nodes:
        n["x"] = float(n.get("x") or 0)
        n["y"] = float(n.get("y") or 0)


def _greedy_cluster_order(n: int, weight: dict) -> list:
    """按「和上一个排好的是不是连得紧」排序，让相关主题落在相邻格子。"""
    adj = [dict() for _ in range(n)]
    for (a, b), w in weight.items():
        if 0 <= a < n and 0 <= b < n:
            adj[a][b] = w
            adj[b][a] = w
    if n == 0:
        return []
    start = max(range(n), key=lambda i: (sum(adj[i].values()), -i))
    order, left = [start], set(range(n)) - {start}
    while left:
        last = order[-1]
        nxt = max(left, key=lambda j: (adj[last].get(j, 0), sum(adj[j].values()), -j))
        order.append(nxt)
        left.remove(nxt)
    return order
