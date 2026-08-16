#!/usr/bin/env python3
"""Agent-friendly paper editor: dual-pane PDF reading + live TeX preview.

Project-driven and generic. A project is described by a JSON config file
(default: ./papers.json). Each paper exposes one or two PDFs (two documents
are aligned and shown side by side), their .tex sources, per-document compile
commands, and the annotations file (JSON + auto-exported Markdown).

Run:
    python paper_editor.py                    # use ./papers.json, first paper
    python paper_editor.py --paper taes       # select a paper by id
    PAPER_EDITOR_CONFIG=/path/papers.json python paper_editor.py --paper foo
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter, OrderedDict
from pathlib import Path

import pymupdf as fitz  # PyMuPDF
from flask import Flask, Response, jsonify, request

RENDER_ZOOM = 1.8


# --------------------------------------------------------------------------
# Project configuration
# --------------------------------------------------------------------------

def _resolve_paper_state(config_path: Path, paper: dict) -> dict:
    paper_id = paper.get("id")
    if not paper_id:
        raise SystemExit(f"paper missing id in {config_path}")
    base = Path(paper.get("base", ".")).expanduser()
    if not base.is_absolute():
        base = config_path.parent / base
    base = base.resolve()

    docs = []
    for d in paper.get("docs", []):
        doc = dict(d)
        # "en"/"zh" are role names (left/right), not language requirements.
        if doc.get("key") not in {"en", "zh"}:
            raise SystemExit(
                f"paper {paper_id}: doc key must be 'en' or 'zh' "
                f"(left/right role), got {doc.get('key')!r}"
            )
        doc["_pdf"] = (base / Path(doc["pdf"])).resolve()
        doc["_tex"] = (base / Path(doc["tex"])).resolve() if doc.get("tex") else None
        doc["compile"] = list(doc.get("compile") or [])
        docs.append(doc)
    if not docs:
        raise SystemExit(f"paper {paper_id} has no docs")
    if len({d["key"] for d in docs}) != len(docs):
        raise SystemExit(f"paper {paper_id}: duplicate doc keys")

    annot_file = (base / Path(paper.get("annotations_file", "annotations.json"))).resolve()
    annot_md = (base / Path(paper.get("annotations_md", "ANNOTATIONS.md"))).resolve()
    cache_file = (base / Path(paper.get("cache_file", ".paper_editor_cache.json"))).resolve()

    return {
        "id": paper_id,
        "name": paper.get("name", paper_id),
        "base": base,
        "docs": docs,
        "annotations_file": annot_file,
        "annotations_md": annot_md,
        "cache_file": cache_file,
    }


def _load_config() -> dict:
    parser = argparse.ArgumentParser(description="Agent-friendly paper editor")
    parser.add_argument("--config", default=None, help="Path to papers.json")
    parser.add_argument("--paper", default=None, help="Default paper id to serve")
    parser.add_argument("--port", type=int, default=None, help="Override listen port")
    args, _ = parser.parse_known_args()

    config_path = Path(
        args.config or os.environ.get("PAPER_EDITOR_CONFIG") or "papers.json"
    ).resolve()
    if not config_path.exists():
        raise SystemExit(f"missing config file: {config_path}")

    cfg = json.loads(config_path.read_text())
    raw_papers = cfg.get("papers") or []
    if not raw_papers:
        raise SystemExit(f"no papers defined in {config_path}")

    port = args.port or int(os.environ.get("PAPER_EDITOR_PORT", cfg.get("port", 8791)))
    papers: dict[str, dict] = {}
    for p in raw_papers:
        st = _resolve_paper_state(config_path, p)
        if st["id"] in papers:
            raise SystemExit(f"duplicate paper id: {st['id']}")
        papers[st["id"]] = st

    default_id = args.paper or os.environ.get("PAPER_EDITOR_PAPER") or next(iter(papers))
    if default_id not in papers:
        raise SystemExit(
            f"unknown paper id: {default_id} "
            f"(available: {', '.join(papers.keys())})"
        )
    return {"papers": papers, "default": default_id, "port": port}


CFG = _load_config()
PAPERS = CFG["papers"]
DEFAULT_PAPER = CFG["default"]
PORT = CFG["port"]

# Per-request current paper state. These globals are swapped atomically by
# apply_paper() when the user selects another paper in the UI.
CURRENT_PAPER_ID: str | None = None
BASE: Path | None = None
DOCS: list = []
DOC_KEYS: list = []
LEFT = "en"
RIGHT: str | None = None
NAME = ""
EN_PDF: Path | None = None
ZH_PDF: Path | None = None
CACHE_FILE: Path | None = None
DOC_LABELS: dict = {}
DOC_PDF: dict = {}
TEX_FILES: dict = {}
DOC_COMPILE: dict = {}
ANNOT_FILE: Path | None = None
ANNOT_MD_FILE: Path | None = None
DATA: dict = {"lines_en": [], "lines_zh": [], "match_en": [], "match_zh": [],
             "sections_en": [], "sections_zh": [], "anchors_en": [], "anchors_zh": [],
             "docs": {}}
ANNOTATIONS: dict = {"items": []}

_PAPER_LOCK = threading.Lock()

app = Flask(__name__)

_img_cache: OrderedDict[str, tuple] = OrderedDict()
IMG_CACHE_MAX = 96
_img_gen = 0  # bumped after every compile so stale page images are never reused


# --------------------------------------------------------------------------
# Text extraction
# --------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s.lower())


def _extract_lines(doc: fitz.Document):
    """Flat line list in reading order with bbox, char accounting, and a flag
    marking the first line of each text block (paragraph). PyMuPDF returns
    blocks already in reading order for multi-column layouts; do not re-sort
    across blocks."""
    lines_by_page = []
    for pno in range(doc.page_count):
        page = doc[pno]
        ph = page.rect.height
        d = page.get_text("dict")
        lines = []
        for block in d.get("blocks", []):
            if block.get("type") != 0:
                continue
            first_in_block = True
            for ln in block.get("lines", []):
                spans = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
                if not spans:
                    continue
                y0 = min(s["bbox"][1] for s in spans)
                y1 = max(s["bbox"][3] for s in spans)
                # drop running headers and footers (top/bottom margin bands)
                if y1 < 0.06 * ph or y0 > 0.94 * ph:
                    continue
                text = " ".join(s["text"].strip() for s in spans)
                if re.search(r"^XXXXX|IEEE TRANSACTIONS|VOL\. XX", text):
                    continue
                lines.append({
                    "p": pno,
                    "t": text,
                    "x0": min(s["bbox"][0] for s in spans),
                    "y0": y0,
                    "x1": max(s["bbox"][2] for s in spans),
                    "y1": y1,
                    "n": len(text),
                    "par": first_in_block,
                    "ph": ph,
                })
                first_in_block = False
        lines_by_page.append(lines)

    total = 0
    flat = []
    for lines in lines_by_page:
        for ln in lines:
            ln["c0"] = total
            total += ln["n"]
            ln["c1"] = total
            ln["cm"] = (ln["c0"] + ln["c1"]) / 2.0
            flat.append(ln)

    # cumulative chars at the start of each page (page p -> index p)
    cs = [0]
    acc = 0
    for lines in lines_by_page:
        cs.append(acc)
        for ln in lines:
            acc += ln["n"]
    cs.append(acc)
    return flat, lines_by_page, cs, total


def _anchor_line_for_title(page_lines: list, title: str):
    """Find the line in page_lines that carries the bookmark title."""
    t = _norm(title)
    if not t:
        return None
    for ln in page_lines:
        if t in _norm(ln["t"]):
            return ln
    for ln in page_lines:
        if t[:20] in _norm(ln["t"]):
            return ln
    return None


def _bookmark_anchors(doc: fitz.Document, lines_by_page: list):
    """Bookmark entries annotated with the line index of their heading."""
    toc = doc.get_toc(simple=True)
    anchors = []
    for lvl, title, page in toc:
        if lvl > 2:
            continue
        pno = max(0, min(page - 1, doc.page_count - 1))
        ln = _anchor_line_for_title(lines_by_page[pno], title)
        anchors.append({
            "lvl": lvl, "title": title, "page": pno,
            "line": None if ln is None else ln["p"],  # page of the line
            "y0": None if ln is None else ln["y0"],
        })
    return anchors


def _flat_index_of_line(lines_by_page, page, y0):
    """Global flat index of a heading line found on `page` at `y0`."""
    if page is None or y0 is None:
        return None
    off = 0
    for pno in range(0, page + 1):
        for ln in lines_by_page[pno]:
            if pno == page and abs(ln["y0"] - y0) < 0.5:
                return off
            off += 1
    return None


def _block_pairs(anchors):
    """Group level-2 entries under their level-1 heading, drop REFERENCES."""
    blocks, cur = [], None
    for a in anchors:
        if a["lvl"] == 1:
            if cur is not None:
                blocks.append(cur)
            cur = [a, []]
        elif a["lvl"] == 2 and cur is not None:
            cur[1].append(a)
    if cur is not None:
        blocks.append(cur)
    return [b for b in blocks if not re.match(r"^\s*references\s*$", b[0]["title"], re.I)]


# --------------------------------------------------------------------------
# Hierarchical alignment
# --------------------------------------------------------------------------

def _build_alignment_data(en, zh):
    flat_en, pages_en, cs_en, tot_en = _extract_lines(en)
    flat_zh, pages_zh, cs_zh, tot_zh = _extract_lines(zh)

    # global flat index for each bookmark heading line
    anc_en_raw = _bookmark_anchors(en, pages_en)
    anc_zh_raw = _bookmark_anchors(zh, pages_zh)
    for anc in anc_en_raw:
        anc["idx"] = _flat_index_of_line(pages_en, anc["line"], anc["y0"])
    for anc in anc_zh_raw:
        anc["idx"] = _flat_index_of_line(pages_zh, anc["line"], anc["y0"])

    blocks_en = _block_pairs(anc_en_raw)
    blocks_zh = _block_pairs(anc_zh_raw)
    if not blocks_en or len(blocks_en) != len(blocks_zh):
        raise RuntimeError("bookmark structure mismatch")

    # pair headings: level-2 by index when counts match, else level-1
    pairs = []
    for (l1a, l2a), (l1b, l2b) in zip(blocks_en, blocks_zh):
        if l2a and l2b and len(l2a) == len(l2b):
            pairs.extend(zip(l2a, l2b))
        else:
            pairs.append((l1a, l1b))

    # heading line index in each doc for every pair
    seq_en = [a for a, _ in pairs]
    seq_zh = [b for _, b in pairs]

    def heading_idx(anc, flat, cs):
        if anc["idx"] is not None:
            return anc["idx"]
        return bisect.bisect_right(
            [l["c0"] for l in flat], cs[anc["page"]])

    hd_en = [heading_idx(a, flat_en, cs_en) for a in seq_en]
    hd_zh = [heading_idx(b, flat_zh, cs_zh) for b in seq_zh]

    # char intervals per paired heading: [start of heading line, start of next)
    c_en, c_zh = [], []
    for i in range(len(hd_en)):
        c_en.append(flat_en[hd_en[i]]["c0"])
        c_zh.append(flat_zh[hd_zh[i]]["c0"])

    # numeric landmark anchors: distinctive number tokens appear in the same
    # order in both translations; LCS pairing yields dense, layout-independent
    # anchor pairs.
    tok_re = re.compile(r"\d+(?:\.\d+)?")

    def tokens_of(flat):
        seq = []
        for i, l in enumerate(flat):
            # skip running headers/footers and metadata noise
            if l["y1"] < 0.07 * l["ph"] or l["y0"] > 0.95 * l["ph"]:
                continue
            if re.search(r"XXXXX|IEEE TRANS|Manuscript received", l["t"]):
                continue
            norm = l["t"].replace(" ", "")
            for m in tok_re.finditer(norm):
                t = m.group(0)
                if len(t.replace(".", "")) >= 3:
                    seq.append((t, i))
        return seq

    seq_en = tokens_of(flat_en)
    seq_zh = tokens_of(flat_zh)
    # only landmarks that are rare in both docs survive; frequent tokens
    # such as "225" repeat too often to pair unambiguously
    cnt_en = Counter(t for t, _ in seq_en)
    cnt_zh = Counter(t for t, _ in seq_zh)
    seq_en = [(t, i) for t, i in seq_en if cnt_en[t] <= 2 and cnt_zh[t] <= 2]
    seq_zh = [(t, i) for t, i in seq_zh if cnt_en[t] <= 2 and cnt_zh[t] <= 2]

    def lcs_pairs(seq_a, seq_b):
        ta = [s[0] for s in seq_a]
        tb = [s[0] for s in seq_b]
        n, m = len(ta), len(tb)
        dp = [[0] * (m + 1) for _ in range(n + 1)]
        for i in range(n - 1, -1, -1):
            row, nxt = dp[i], dp[i + 1]
            for j in range(m - 1, -1, -1):
                if ta[i] == tb[j]:
                    row[j] = 1 + nxt[j + 1]
                else:
                    row[j] = nxt[j] if nxt[j] >= row[j + 1] else row[j + 1]
        pairs, i, j = [], 0, 0
        while i < n and j < m:
            if ta[i] == tb[j]:
                pairs.append((seq_a[i][1], seq_b[j][1]))
                i += 1
                j += 1
            elif dp[i + 1][j] >= dp[i][j + 1]:
                i += 1
            else:
                j += 1
        return pairs

    tok_pairs = lcs_pairs(seq_en, seq_zh)

    # structural landmarks: theorem-like headings and equation numbers are
    # numbered identically in both documents and pair by index/number
    th_en = re.compile(r"^(Assumption|Lemma|Proposition|Corollary|Remark)\s*\d+")
    th_zh = re.compile(r"^(假设|引理|命题|推论|注记)\s*\d+")
    ie = [i for i, l in enumerate(flat_en) if th_en.match(l["t"])]
    iz = [i for i, l in enumerate(flat_zh) if th_zh.match(l["t"])]
    extra_pairs = list(zip(ie, iz)) if len(ie) == len(iz) else []

    eq = re.compile(r"\((\d+)\)")

    def eq_nums(flat):
        out = []
        for i, l in enumerate(flat):
            for m in eq.finditer(l["t"].replace(" ", "")):
                out.append((int(m.group(1)), i))
        return out

    ee, ez = eq_nums(flat_en), eq_nums(flat_zh)
    i = j = 0
    while i < len(ee) and j < len(ez):
        if ee[i][0] == ez[j][0]:
            extra_pairs.append((ee[i][1], ez[j][1]))
            i += 1
            j += 1
        elif ee[i][0] < ez[j][0]:
            i += 1
        else:
            j += 1

    # curated phrase anchors for rows/hotspots where floats or repeated
    # numbers defeat automatic pairing; matched on page-concatenated text so
    # line wrapping does not break the phrase.
    phrase_pairs = [
        ("median per-frame algorithm time reported by each program", "每帧算法时间中值"),
        ("its search is incremental", "其搜索是增量的"),
        ("the lowest final error", "为最低终值"),
        ("MCTS-only crosses", "MCTS-only 在"),
        ("Policy-only crosses first", "Policy-only 最早越过"),
        ("AlphaZero crosses at", "AlphaZero 在"),
        ("Frm.95/over", "帧 95 百分位/超预算"),
        ("Deadline-timeout misses", "截止超时错过"),
        ("Frames beyond the 225 ms budget", "超出 225 ms 预算的帧数"),
        ("Median inference time", "中值推理时间"),
        ("Frame latency, 95th pct", "帧延迟 95 百分位"),
        ("Initial attitude error", "初始姿态误差"),
        ("Time below 1", "降到 1 以下时间"),
        ("Final attitude error", "最终姿态误差"),
        ("Deployment form", "部署形态"),
        ("frame latency is the per-frame log latency", "帧延迟指每帧日志延迟"),
        ("committing five completed decisions", "提交五次完成的决策"),
    ]

    def find_phrase(flat, phrase):
        """Line indices whose page-concatenated text contains the phrase
        (case-insensitive for Latin script)."""
        phrase = phrase.replace(" ", "").lower()
        out = []
        by_page = {}
        for idx, l in enumerate(flat):
            by_page.setdefault(l["p"], []).append((idx, l["t"].replace(" ", "").lower()))
        for pno, lines in by_page.items():
            text = "".join(t for _, t in lines)
            pos = 0
            while True:
                k = text.find(phrase, pos)
                if k < 0:
                    break
                acc = 0
                for idx, t in lines:
                    if acc + len(t) > k:
                        out.append(idx)
                        break
                    acc += len(t)
                pos = k + max(len(phrase), 1)
        return out

    for en_ph, zh_ph in phrase_pairs:
        pe = find_phrase(flat_en, en_ph)
        pz = find_phrase(flat_zh, zh_ph)
        if pe and pz and len(pe) == len(pz):
            extra_pairs.extend(zip(pe, pz))

    # merge with priority: phrase/structural pairs first, then headings,
    # then numeric landmarks; every insertion keeps both index sequences
    # strictly increasing.
    def insert_pair(kept, a, b):
        i = bisect.bisect_left([x[0] for x in kept], a)
        if (i == 0 or kept[i - 1][1] < b) and (i == len(kept) or b < kept[i][1]):
            kept.insert(i, (a, b))
            return True
        return False

    cand = extra_pairs + list(zip(hd_en, hd_zh)) + tok_pairs
    cand.sort(key=lambda p: (p[0], p[1]))
    kept = [(0, 0)]
    for a, b in cand:
        insert_pair(kept, a, b)
    a_en = [p[0] for p in kept]
    a_zh = [p[1] for p in kept]

    # per-anchor line ranges: anchors are line indices in each doc
    def ranges(anchors, n):
        return [(anchors[i], anchors[i + 1] if i + 1 < len(anchors) else n)
                for i in range(len(anchors))]

    rg_en = ranges(a_en, len(flat_en))
    rg_zh = ranges(a_zh, len(flat_zh))

    def build_one(anchors_src, ranges_src, anchors_dst, ranges_dst, n_src, n_dst):
        res = []
        for idx in range(n_src):
            i = bisect.bisect_right(anchors_src, idx) - 1
            i = max(0, min(i, len(anchors_src) - 1))
            lo_s, hi_s = ranges_src[i]
            lo_d, hi_d = ranges_dst[i]
            f = (idx - lo_s) / max(hi_s - lo_s, 1)
            f = min(max(f, 0.0), 1.0)
            target = lo_d + f * (hi_d - lo_d)
            k = int(target + 0.5)
            k = max(lo_d, min(hi_d - 1, k))
            best = k
            for cand in (k - 1, k, k + 1):
                if lo_d <= cand < hi_d and abs(cand - target) < abs(best - target):
                    best = cand
            res.append(best)
        return res

    n_en, n_zh = len(flat_en), len(flat_zh)
    match_en = build_one(a_en, rg_en, a_zh, rg_zh, n_en, n_zh)
    match_zh = build_one(a_zh, rg_zh, a_en, rg_en, n_zh, n_en)

    # region override: the ground-to-orbit comparison table floats to a
    # different position in each layout, so its rows are mapped directly
    # by in-region relative position.
    def override_region(match, flat_src, flat_dst, s_ph, e_ph, ds_ph, de_ph, tail):
        s_src = find_phrase(flat_src, s_ph)
        e_src = find_phrase(flat_src, e_ph)
        s_dst = find_phrase(flat_dst, ds_ph)
        e_dst = find_phrase(flat_dst, de_ph)
        if not (s_src and e_src and s_dst and e_dst):
            return
        s_src, e_src = s_src[0], min(e_src[-1] + 1 + tail, len(flat_src))
        s_dst, e_dst = s_dst[0], min(e_dst[-1] + 1 + tail, len(flat_dst))
        n_src, n_dst = e_src - s_src, e_dst - s_dst
        if n_src < 1 or n_dst < 1:
            return
        for i in range(s_src, e_src):
            f = (i - s_src) / max(n_src - 1, 1)
            match[i] = s_dst + int(round(f * (n_dst - 1)))

    override_region(match_en, flat_en, flat_zh,
                    "deployment form", "deadline-timeout misses",
                    "部署形态", "截止超时错过", tail=4)
    override_region(match_zh, flat_zh, flat_en,
                    "部署形态", "截止超时错过",
                    "deployment form", "deadline-timeout misses", tail=4)

    # section lists for the dropdown (heading pairs + pre-section)
    sections_en = [{"title": "Abstract / 摘要", "page": 0, "c0": 0,
                    "c1": c_en[0] if c_en else tot_en}]
    sections_zh = [{"title": "摘要 / Abstract", "page": 0, "c0": 0,
                    "c1": c_zh[0] if c_zh else tot_zh}]
    for i, (a, b) in enumerate(pairs):
        sections_en.append({"title": a["title"], "page": a["page"],
                            "c0": c_en[i],
                            "c1": c_en[i + 1] if i + 1 < len(c_en) else tot_en})
        sections_zh.append({"title": b["title"], "page": b["page"],
                            "c0": c_zh[i],
                            "c1": c_zh[i + 1] if i + 1 < len(c_zh) else tot_zh})

    return {
        "lines_en": flat_en, "lines_zh": flat_zh,
        "match_en": match_en, "match_zh": match_zh,
        "sections_en": sections_en, "sections_zh": sections_zh,
        "anchors_en": a_en, "anchors_zh": a_zh,
    }


def _single_doc_data(doc: fitz.Document) -> dict:
    """Alignment data for a single-PDF paper: identity mapping, no pairing."""
    flat, pages, cs, tot = _extract_lines(doc)
    n = len(flat)
    sections = []
    for anc in _bookmark_anchors(doc, pages):
        idx = _flat_index_of_line(pages, anc["line"], anc["y0"])
        c0 = flat[idx]["c0"] if idx is not None else cs[anc["page"]]
        sections.append({"title": anc["title"], "page": anc["page"], "c0": c0, "c1": tot})
    if not sections or sections[0]["c0"] > 0:
        sections.insert(0, {"title": "Start", "page": 0, "c0": 0, "c1": tot})
    for i in range(len(sections)):
        sections[i]["c1"] = sections[i + 1]["c0"] if i + 1 < len(sections) else tot
    return {
        "lines_en": flat, "lines_zh": [],
        "match_en": list(range(n)), "match_zh": [],
        "sections_en": sections, "sections_zh": [],
        "anchors_en": [0] if n else [], "anchors_zh": [],
    }


def _fallback_dual_data(en: fitz.Document, zh: fitz.Document) -> dict:
    """Linear proportional fallback when the two PDFs have no matching
    bookmark structure."""
    flat_en, _pages_en, _cs_en, tot_en = _extract_lines(en)
    flat_zh, _pages_zh, _cs_zh, tot_zh = _extract_lines(zh)
    n_en, n_zh = len(flat_en), len(flat_zh)
    match_en = [min(n_zh - 1, int(round(i * (n_zh - 1) / max(n_en - 1, 1)))) for i in range(n_en)] if n_zh else [0] * n_en
    match_zh = [min(n_en - 1, int(round(i * (n_en - 1) / max(n_zh - 1, 1)))) for i in range(n_zh)] if n_en else [0] * n_zh
    sections_en = [{"title": "Start", "page": 0, "c0": 0, "c1": tot_en}]
    sections_zh = [{"title": "Start", "page": 0, "c0": 0, "c1": tot_zh}]
    return {
        "lines_en": flat_en, "lines_zh": flat_zh,
        "match_en": match_en, "match_zh": match_zh,
        "sections_en": sections_en, "sections_zh": sections_zh,
        "anchors_en": [0] if n_en else [], "anchors_zh": [0] if n_zh else [],
    }


def _pdf_mtime() -> float:
    mt = EN_PDF.stat().st_mtime
    if ZH_PDF is not None:
        mt = max(mt, ZH_PDF.stat().st_mtime)
    return mt


def _build_data() -> dict:
    en = fitz.open(EN_PDF)
    if ZH_PDF is None:
        try:
            pge = en[0].rect
            data = _single_doc_data(en)
            data["docs"] = {"en": {"pages": en.page_count, "w": pge.width, "h": pge.height}}
            data["mtime"] = _pdf_mtime()
            return data
        finally:
            en.close()
    zh = fitz.open(ZH_PDF)
    try:
        pge = en[0].rect
        pgz = zh[0].rect
        try:
            data = _build_alignment_data(en, zh)
        except RuntimeError:
            data = _fallback_dual_data(en, zh)
        data["docs"] = {
            "en": {"pages": en.page_count, "w": pge.width, "h": pge.height},
            "zh": {"pages": zh.page_count, "w": pgz.width, "h": pgz.height},
        }
        data["mtime"] = _pdf_mtime()
        return data
    finally:
        en.close()
        zh.close()


def _load_data() -> dict:
    mtime = _pdf_mtime()
    if CACHE_FILE.exists():
        try:
            cached = json.loads(CACHE_FILE.read_text())
            if cached.get("mtime") == mtime:
                return cached
        except Exception:
            pass
    t0 = time.time()
    data = _build_data()
    CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False))
    print(f"[viewer] alignment rebuilt in {time.time()-t0:.2f}s "
          f"(en {len(data['lines_en'])} lines, zh {len(data['lines_zh'])} lines, "
          f"{len(data['anchors_en'])} anchors, {len(data['sections_en'])} sections)")
    return data


def _build_data_for(st: dict) -> dict:
    """Alignment data for one paper state (PDFs resolved from st, not globals)."""
    en_pdf = st["docs"][0]["_pdf"]
    zh_pdf = st["docs"][1]["_pdf"] if len(st["docs"]) > 1 else None
    en = fitz.open(en_pdf)
    if zh_pdf is None:
        try:
            pge = en[0].rect
            data = _single_doc_data(en)
            data["docs"] = {"en": {"pages": en.page_count, "w": pge.width, "h": pge.height}}
            data["mtime"] = en_pdf.stat().st_mtime
            return data
        finally:
            en.close()
    zh = fitz.open(zh_pdf)
    try:
        pge = en[0].rect
        pgz = zh[0].rect
        try:
            data = _build_alignment_data(en, zh)
        except RuntimeError:
            data = _fallback_dual_data(en, zh)
        data["docs"] = {
            "en": {"pages": en.page_count, "w": pge.width, "h": pge.height},
            "zh": {"pages": zh.page_count, "w": pgz.width, "h": pgz.height},
        }
        data["mtime"] = max(en_pdf.stat().st_mtime, zh_pdf.stat().st_mtime)
        return data
    finally:
        en.close()
        zh.close()


def _load_data_for(st: dict) -> dict:
    cache_file = st["cache_file"]
    en_pdf = st["docs"][0]["_pdf"]
    zh_pdf = st["docs"][1]["_pdf"] if len(st["docs"]) > 1 else None
    mtime = en_pdf.stat().st_mtime if zh_pdf is None else max(
        en_pdf.stat().st_mtime, zh_pdf.stat().st_mtime)
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text())
            if cached.get("mtime") == mtime:
                return cached
        except Exception:
            pass
    t0 = time.time()
    data = _build_data_for(st)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(data, ensure_ascii=False))
    print(f"[viewer] alignment rebuilt in {time.time()-t0:.2f}s for {st['id']} "
          f"(en {len(data['lines_en'])} lines, zh {len(data['lines_zh'])} lines)")
    return data


def _load_annotations_for(st: dict) -> dict:
    path = st["annotations_file"]
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {"items": []}


def apply_paper(paper_id: str) -> str:
    """Atomically swap every per-paper global to the selected paper."""
    global CURRENT_PAPER_ID, BASE, DOCS, DOC_KEYS, LEFT, RIGHT, NAME, EN_PDF, ZH_PDF, \
        CACHE_FILE, DOC_LABELS, DOC_PDF, TEX_FILES, DOC_COMPILE, ANNOT_FILE, \
        ANNOT_MD_FILE, DATA, ANNOTATIONS, _img_gen
    st = PAPERS.get(paper_id)
    if st is None:
        raise KeyError(paper_id)
    # Build before swapping so a broken paper leaves the current one intact.
    new_data = _load_data_for(st)
    new_ann = _load_annotations_for(st)
    with _PAPER_LOCK:
        CURRENT_PAPER_ID = paper_id
        BASE = st["base"]
        DOCS = st["docs"]
        DOC_KEYS = [d["key"] for d in DOCS]
        LEFT = DOC_KEYS[0]
        RIGHT = DOC_KEYS[1] if len(DOCS) > 1 else None
        NAME = st["name"]
        EN_PDF = DOCS[0]["_pdf"]
        ZH_PDF = DOCS[1]["_pdf"] if RIGHT else None
        CACHE_FILE = st["cache_file"]
        DOC_LABELS = {d["key"]: d.get("label", d["key"]) for d in DOCS}
        DOC_PDF = {d["key"]: d["_pdf"] for d in DOCS}
        TEX_FILES = {d["key"]: d["_tex"] for d in DOCS if d.get("_tex")}
        DOC_COMPILE = {d["key"]: d.get("compile") or [] for d in DOCS}
        ANNOT_FILE = st["annotations_file"]
        ANNOT_MD_FILE = st["annotations_md"]
        DATA = new_data
        ANNOTATIONS = new_ann
        _img_cache.clear()
        _img_gen += 1
    return NAME


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------

@app.route("/api/data")
def api_data():
    return jsonify(DATA)


@app.route("/api/reload", methods=["GET", "POST"])
def api_reload():
    """Rebuild alignment data after the PDFs are recompiled."""
    global DATA
    CACHE_FILE.unlink(missing_ok=True)
    DATA = _load_data()
    _reanchor_annotations()
    return jsonify({"ok": True, "lines_en": len(DATA["lines_en"]),
                    "lines_zh": len(DATA["lines_zh"]),
                    "anchors": len(DATA["anchors_en"])})


# --------------------------------------------------------------------------
# Annotations, source editing, and recompilation
# --------------------------------------------------------------------------

_annot_lock = threading.Lock()


def _load_annotations() -> dict:
    with _annot_lock:
        if ANNOT_FILE.exists():
            try:
                return json.loads(ANNOT_FILE.read_text())
            except Exception:
                pass
        return {"items": []}


def _annotations_markdown(data: dict) -> str:
    out = [f"# {NAME} 批注导出 / Annotations", ""]
    out.append("> Agent-readable export. Edit annotations through the web UI or "
               "the JSON API; this Markdown is regenerated on every change.")
    out.append("")
    for it in data.get("items", []):
        lang = it.get("lang", "")
        lang_label = DOC_LABELS.get(lang, lang or "?")
        out.append(f"## [{it.get('status', 'open')}] {it.get('id')} "
                   f"({it.get('ts')}) {lang_label} line {it.get('idx')}")
        out.append(f"- 原文/Snippet: {it.get('snippet', '')}")
        out.append(f"- 批注/Note: {it.get('text', '')}")
        if it.get("resolved_note"):
            out.append(f"- 处置/Resolution: {it.get('resolved_note')}")
        if it.get("stale"):
            out.append("- ⚠️ stale：PDF 已重编，定位可能失效")
        out.append("")
    return "\n".join(out)


def _save_annotations(data: dict):
    with _annot_lock:
        ANNOT_FILE.parent.mkdir(parents=True, exist_ok=True)
        ANNOT_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        if ANNOT_MD_FILE:
            ANNOT_MD_FILE.write_text(_annotations_markdown(data), encoding="utf-8")


def _snapshot(lang, idx):
    if lang not in DOC_KEYS:
        return ""
    lines = DATA["lines_en"] if lang == LEFT else DATA["lines_zh"]
    if 0 <= idx < len(lines):
        return lines[idx]["t"]
    return ""


def _reanchor_annotations():
    """Re-locate annotations after the PDFs change; missing ones go stale."""
    for it in ANNOTATIONS.get("items", []):
        lang = it.get("lang", "en")
        if lang not in DOC_KEYS:
            it["stale"] = True
            continue
        lines = DATA["lines_en"] if lang == LEFT else DATA["lines_zh"]
        want = (it.get("snippet") or "").replace(" ", "").lower()
        found = False
        if want:
            for i, l in enumerate(lines):
                if l["t"].replace(" ", "").lower() == want:
                    it["idx"] = i
                    found = True
                    break
        if found and 0 <= it["idx"] < len(DATA["match_" + lang]):
            it["midx"] = DATA["match_" + lang][it["idx"]]
            it["stale"] = False
        else:
            it["stale"] = True
    _save_annotations(ANNOTATIONS)


@app.route("/api/annotations", methods=["GET", "POST"])
def annotations():
    if request.method == "POST":
        body = request.get_json(force=True)
        lang = body.get("lang", "en")
        idx = int(body.get("idx", -1))
        if lang not in DOC_KEYS or not (0 <= idx < len(DATA["lines_" + lang])):
            return jsonify({"error": "bad anchor"}), 400
        item = {
            "id": uuid.uuid4().hex[:10],
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "lang": lang,
            "idx": idx,
            "midx": DATA["match_" + lang][idx],
            "color": body.get("color", "#FFE066"),
            "text": (body.get("text") or "").strip(),
            "status": "open",
            "snippet": _snapshot(lang, idx),
            "stale": False,
        }
        ANNOTATIONS["items"].append(item)
        _save_annotations(ANNOTATIONS)
        return jsonify(item)
    return jsonify(ANNOTATIONS)


@app.route("/api/annotations/<aid>", methods=["PATCH", "DELETE"])
def annotation_item(aid):
    for it in ANNOTATIONS["items"]:
        if it["id"] != aid:
            continue
        if request.method == "DELETE":
            ANNOTATIONS["items"].remove(it)
            _save_annotations(ANNOTATIONS)
            return jsonify({"ok": True})
        body = request.get_json(force=True)
        for k in ("text", "color", "status", "resolved_note"):
            if k in body:
                it[k] = body[k]
        _save_annotations(ANNOTATIONS)
        return jsonify(it)
    return jsonify({"error": "not found"}), 404


@app.route("/api/annotations.md")
def annotations_md():
    return Response(_annotations_markdown(ANNOTATIONS), mimetype="text/markdown",
                    headers={"Content-Disposition":
                             "attachment; filename=annotations.md"})


@app.route("/api/tex/<name>")
def tex_get(name):
    if name not in TEX_FILES:
        return jsonify({"error": "unknown file"}), 404
    return jsonify({"name": name, "content": TEX_FILES[name].read_text()})


@app.route("/api/tex/<name>", methods=["PUT"])
def tex_put(name):
    if name not in TEX_FILES:
        return jsonify({"error": "unknown file"}), 404
    content = request.get_json(force=True).get("content", "")
    path = TEX_FILES[name]
    bak = BASE / "backup"
    bak.mkdir(exist_ok=True)
    shutil.copy2(path, bak / f"{path.stem}_{time.strftime('%Y%m%d_%H%M%S')}.tex")
    path.write_text(content)
    return jsonify({"ok": True})


_compile_jobs = {}


@app.route("/api/compile", methods=["POST"])
def compile_start():
    body = request.get_json(force=True)
    target = body.get("target", LEFT)
    if target == "all":
        jobs = [(k, v) for k, v in DOC_COMPILE.items() if v]
    elif target in DOC_COMPILE and DOC_COMPILE.get(target):
        jobs = [(target, DOC_COMPILE[target])]
    else:
        return jsonify({"error": "bad target or no compile command configured"}), 400
    if not jobs:
        return jsonify({"error": "no compile commands configured"}), 400

    job_id = uuid.uuid4().hex[:8]
    _compile_jobs[job_id] = {"status": "running", "log": "", "started": time.time()}

    def run():
        chunks: list[str] = []
        rc = 0
        try:
            for _key, cmd in jobs:
                cmd = [str(c) for c in cmd]
                chunks.append(f"$ cd {BASE} && {' '.join(cmd)}\n")
                proc = subprocess.run(
                    cmd, cwd=str(BASE), capture_output=True, text=True, timeout=900)
                chunks.append(proc.stdout or "")
                chunks.append(proc.stderr or "")
                if proc.returncode != 0:
                    rc = proc.returncode
            _compile_jobs[job_id]["status"] = "done" if rc == 0 else "failed"
            _compile_jobs[job_id]["log"] = "".join(chunks)[-8000:]
        except subprocess.TimeoutExpired:
            _compile_jobs[job_id]["status"] = "timeout"
            _compile_jobs[job_id]["log"] = "compile timed out\n" + "".join(chunks)[-8000:]
        finally:
            # PDFs may have changed: advance the image-cache generation so the
            # editor preview always re-renders from the fresh files.
            global _img_gen
            _img_gen += 1

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"job": job_id})


@app.route("/api/compile/<job_id>")
def compile_status(job_id):
    job = _compile_jobs.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job)


def _pdf_for(lang: str):
    if lang == LEFT:
        return EN_PDF
    if RIGHT is not None and lang == RIGHT:
        return ZH_PDF
    return None


@app.route("/img/<lang>/<int:pno>")
def page_image(lang: str, pno: int):
    pdf = _pdf_for(lang)
    if pdf is None:
        return "bad lang", 404
    try:
        z = float(request.args.get("z", RENDER_ZOOM))
    except ValueError:
        z = RENDER_ZOOM
    z = min(max(z, 1.0), 6.0)
    key = f"{lang}:{pno}:{z:.2f}:{_img_gen}"
    if key in _img_cache:
        _img_cache.move_to_end(key)
        return Response(_img_cache[key][0], mimetype="image/png")
    doc = fitz.open(pdf)
    try:
        if not 0 <= pno < doc.page_count:
            return "bad page", 404
        pix = doc[pno].get_pixmap(matrix=fitz.Matrix(z, z))
        png = pix.tobytes("png")
    finally:
        doc.close()
    _img_cache[key] = (png, len(png))
    _evict_img_cache()
    return Response(png, mimetype="image/png")


@app.route("/api/pages/<lang>")
def api_pages(lang: str):
    """Cheap page-count lookup so the editor can rebuild its preview after a
    compile changes the number of pages."""
    pdf = _pdf_for(lang)
    if pdf is None:
        return "bad lang", 404
    doc = fitz.open(pdf)
    try:
        return jsonify({"pages": doc.page_count, "mtime": pdf.stat().st_mtime})
    finally:
        doc.close()


_IMG_CACHE_BYTES = 160 * 1024 * 1024  # 160 MB budget


def _evict_img_cache():
    total = sum(sz for _, sz in _img_cache.values())
    while _img_cache and (total > _IMG_CACHE_BYTES or len(_img_cache) > IMG_CACHE_MAX):
        _, (_, sz) = _img_cache.popitem(last=False)
        total -= sz


@app.route("/api/papers")
def api_papers():
    items = []
    for st in PAPERS.values():
        items.append({
            "id": st["id"],
            "name": st["name"],
            "tex": {d["key"]: bool(d.get("_tex")) for d in st["docs"]},
            "compile": any(d.get("compile") for d in st["docs"]),
        })
    return jsonify({"current": CURRENT_PAPER_ID, "items": items})


@app.route("/api/paper", methods=["POST"])
def api_switch_paper():
    body = request.get_json(silent=True) or {}
    pid = str(body.get("id", ""))
    if pid not in PAPERS:
        return jsonify({"error": f"unknown paper: {pid}"}), 400
    try:
        name = apply_paper(pid)
    except Exception as exc:  # pragma: no cover
        return jsonify({"error": f"failed to load paper {pid}: {exc}"}), 500
    return jsonify({"ok": True, "id": pid, "name": name})


@app.route("/")
def index():
    requested = request.args.get("paper") or CURRENT_PAPER_ID
    if requested in PAPERS and requested != CURRENT_PAPER_ID:
        try:
            apply_paper(requested)
        except Exception as exc:
            return f"failed to load paper {requested}: {exc}", 500
    elif requested not in PAPERS:
        return f"unknown paper: {requested}", 400

    html = INDEX_HTML
    right_label = DOC_LABELS[RIGHT] if RIGHT else ""
    right_pdf = DOC_PDF[RIGHT].name if RIGHT else ""
    right_tex = TEX_FILES[RIGHT].name if RIGHT and TEX_FILES.get(RIGHT) else ""
    doc_meta = {
        "left": LEFT,
        "right": RIGHT,
        "labels": DOC_LABELS,
        "tex_names": {k: v.name for k, v in TEX_FILES.items()},
        "pdf_names": {k: v.name for k, v in DOC_PDF.items()},
        "has_compile": any(DOC_COMPILE.values()),
    }
    papers_list = [{"id": st["id"], "name": st["name"]} for st in PAPERS.values()]
    replacements = {
        "<title>TAES 中英对照阅读器</title>": f"<title>{NAME} · Agent Paper Editor</title>",
        "<h1>TAES 中英对照</h1>": f"<h1>{NAME}</h1>",
        "English — TAES_paper.pdf": f"{DOC_LABELS[LEFT]} — {DOC_PDF[LEFT].name}",
        "中文 — TAES_paper_zh.pdf": f"{right_label} — {right_pdf}" if RIGHT else "—",
        "英文 TAES_paper.tex": f"{DOC_LABELS[LEFT]} {TEX_FILES[LEFT].name}" if TEX_FILES.get(LEFT) else f"{DOC_LABELS[LEFT]} (no tex)",
        "中文 TAES_paper_zh.tex": f"{DOC_LABELS[RIGHT]} {right_tex}" if RIGHT and TEX_FILES.get(RIGHT) else (f"{DOC_LABELS[RIGHT]} (no tex)" if RIGHT else "(no tex)"),
        "预览 — TAES_paper.pdf": f"预览 — {DOC_PDF[LEFT].name}",
        "let DOC = null;": (
            "let DOC = null;\n"
            "const PAPER_ID = " + json.dumps(CURRENT_PAPER_ID) + ";\n"
            "const PAPERS_LIST = " + json.dumps(papers_list, ensure_ascii=False) + ";\n"
            "const DOC_META = " + json.dumps(doc_meta, ensure_ascii=False) + ";"
        ),
    }
    for old, new in replacements.items():
        html = html.replace(old, new)
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


INDEX_HTML = r"""
<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TAES 中英对照阅读器</title>
<style>
:root { --accent:#0F6FC6; --line-hover:rgba(15,111,198,.18); --line-active:rgba(230,159,0,.55); }
* { box-sizing:border-box; }
html,body { margin:0; padding:0; height:100%; font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:#f4f5f7; }
header { position:sticky; top:0; z-index:50; display:flex; align-items:center; gap:10px;
  padding:8px 12px; background:#fff; border-bottom:1px solid #ddd; flex-wrap:wrap; }
header h1 { font-size:15px; margin:0 8px 0 0; color:#222; white-space:nowrap; }
select, input[type=checkbox] { font-size:13px; padding:4px 6px; }
label { font-size:13px; color:#444; display:flex; align-items:center; gap:4px; white-space:nowrap; }
button { font-size:13px; padding:4px 10px; border:1px solid #bbb; background:#fff; border-radius:4px; cursor:pointer; }
button:hover { border-color:var(--accent); color:var(--accent); }
button.primary { background:var(--accent); color:#fff; border-color:var(--accent); }
#wrap { display:flex; height:calc(100% - 46px); }
#reader { display:flex; flex:1; min-width:0; }
.pane { flex:1 1 50%; overflow-y:auto; padding:14px 10px 40vh; position:relative; }
.pane.left { border-right:1px solid #ccc; background:#e9ebee; }
.pane.right { background:#f0efe9; }
.pane-title { position:sticky; top:-14px; z-index:5; text-align:center; font-size:12.5px;
  color:#555; background:rgba(255,255,255,.92); padding:5px 0 7px; margin:0 0 12px; backdrop-filter:blur(2px); }
.page { position:relative; width:100%; max-width:880px; margin:0 auto 22px; background:#fff;
  box-shadow:0 1px 4px rgba(0,0,0,.25); }
.page .ratio { width:100%; padding-bottom:calc(var(--ph) / var(--pw) * 100%); position:relative; }
.page img { position:absolute; inset:0; width:100%; height:100%; }
.page .pageno { position:absolute; right:6px; top:4px; font-size:11px; color:#888; z-index:3;
  background:rgba(255,255,255,.7); padding:1px 5px; border-radius:8px; }
.line { position:absolute; z-index:2; cursor:pointer; border-radius:2px; }
.line:hover { background:var(--line-hover); }
.line.active { background:var(--line-active); }
.line.flash { animation:flash 1.6s ease-out; }
@keyframes flash { 0% { background:#ffe066; box-shadow:0 0 0 3px #ffe06666; } 100% { background:transparent; } }
.pane::-webkit-scrollbar { width:10px; }
.pane::-webkit-scrollbar-thumb { background:#c3c8cf; border-radius:5px; }
#hint { font-size:12px; color:#777; }
/* sidebar */
#side { width:300px; border-left:1px solid #ccc; background:#fff; overflow-y:auto; display:flex; flex-direction:column; }
#side.hidden { display:none; }
#side h2 { font-size:13px; margin:0; padding:10px 12px; border-bottom:1px solid #eee; display:flex; justify-content:space-between; align-items:center; }
#side .tools { padding:6px 12px; border-bottom:1px solid #eee; display:flex; gap:8px; flex-wrap:wrap; }
.ann { padding:8px 12px; border-bottom:1px solid #f0f0f0; font-size:12.5px; }
.ann .snip { color:#888; font-size:11.5px; margin:2px 0; max-height:44px; overflow:hidden; }
.ann .note { margin:4px 0; white-space:pre-wrap; }
.ann .meta { color:#999; font-size:11px; display:flex; gap:8px; align-items:center; }
.ann .meta .dot { width:10px; height:10px; border-radius:50%; display:inline-block; }
.ann.done { opacity:.6; }
.ann .acts { display:flex; gap:6px; margin-top:4px; }
.ann .acts button { font-size:11.5px; padding:2px 8px; }
/* popup */
#pop { position:fixed; inset:0; background:rgba(0,0,0,.25); z-index:100; display:none; align-items:center; justify-content:center; }
#pop .box { background:#fff; width:520px; max-width:92vw; border-radius:8px; padding:14px; box-shadow:0 6px 24px rgba(0,0,0,.3); }
#pop .snip { color:#666; font-size:12px; background:#f5f5f5; padding:6px 8px; border-radius:4px; margin:8px 0; max-height:70px; overflow:auto; }
#pop textarea { width:100%; height:90px; font-size:13px; padding:8px; border:1px solid #ccc; border-radius:4px; resize:vertical; }
#pop .row { display:flex; gap:8px; margin-top:10px; justify-content:flex-end; align-items:center; }
/* editor */
#editor { display:none; position:fixed; inset:0; background:#fff; z-index:90; flex-direction:column; }
#editor .bar { display:flex; gap:10px; align-items:center; padding:8px 12px; border-bottom:1px solid #ddd; flex-wrap:wrap; }
#editor .bar .tab { padding:5px 14px; border-radius:4px 4px 0 0; cursor:pointer; border:1px solid #ccc; border-bottom:none; }
#editor .bar .tab.on { background:var(--accent); color:#fff; border-color:var(--accent); }
#ed-main { flex:1; display:flex; min-height:0; }
#ed-text { flex:1 1 50%; min-width:0; border:none; outline:none; resize:none; font-family:ui-monospace,Menlo,Consolas,monospace; font-size:12.5px; padding:12px; line-height:1.5; background:#fbfbf8; }
#ed-preview { flex:1 1 50%; min-width:0; overflow-y:auto; background:#e9ebee; padding:14px 10px 30vh; position:relative; }
#ed-preview .edpage { position:relative; width:100%; max-width:820px; margin:0 auto 18px; background:#fff; box-shadow:0 1px 4px rgba(0,0,0,.25); }
#ed-preview .edpage .ratio { width:100%; padding-bottom:calc(var(--ph)/var(--pw)*100%); position:relative; }
#ed-preview .edpage img { position:absolute; inset:0; width:100%; height:100%; }
#ed-preview .pageno { position:absolute; right:6px; top:4px; font-size:11px; color:#888; z-index:3; background:rgba(255,255,255,.7); padding:1px 5px; border-radius:8px; }
#ed-overlay { position:absolute; inset:0; z-index:5; display:none; align-items:flex-start; justify-content:center; padding-top:18px; background:rgba(233,235,238,.75); font-size:13px; color:#333; }
#ed-overlay.show { display:flex; }
#ed-overlay .badge { background:#fff; border:1px solid #ccc; border-radius:999px; padding:6px 14px; box-shadow:0 2px 8px rgba(0,0,0,.12); }
#editor #compile-log { height:140px; border-top:1px solid #ddd; overflow-y:auto; font-family:ui-monospace,monospace; font-size:11.5px; padding:8px 12px; background:#f7f7f7; white-space:pre-wrap; display:none; }
#status { font-size:12px; color:#555; margin-left:auto; }
</style>
</head>
<body>
<header>
  <h1>TAES 中英对照</h1>
  <label>论文
    <select id="papersel"></select>
  </label>
  <label>章节
    <select id="secsel"><option value="">— 全部 —</option></select>
  </label>
  <label title="勾选后两侧滚动联动，默认不联动"><input type="checkbox" id="sync"> 同步滚动</label>
  <label title="开启后单击句子直接写批注，不再跳转"><input type="checkbox" id="annmode"> 批注模式</label>
  <button id="btn-side">批注列表</button>
  <button id="btn-export">导出批注</button>
  <button id="btn-editor">在线编辑</button>
  <button id="btn-reload" class="primary">刷新预览</button>
  <span id="hint">单击句子跳对应 · 批注模式单击写批注</span>
</header>
<div id="wrap">
  <div id="reader">
    <div class="pane left" id="pane-en">
      <div class="pane-title">English — TAES_paper.pdf</div>
    </div>
    <div class="pane right" id="pane-zh">
      <div class="pane-title">中文 — TAES_paper_zh.pdf</div>
    </div>
  </div>
  <div id="side" class="hidden">
    <h2>批注 <span id="ann-count"></span></h2>
    <div class="tools">
      <select id="ann-filter">
        <option value="all">全部</option>
        <option value="open">未解决</option>
        <option value="resolved">已解决</option>
      </select>
      <button id="btn-side-close">收起</button>
    </div>
    <div id="ann-list"></div>
  </div>
</div>
<div id="pop">
  <div class="box">
    <b>新增批注</b>
    <div class="snip" id="pop-snip"></div>
    <textarea id="pop-text" placeholder="写修改意见，例如：把 75% 声明改成……"></textarea>
    <div class="row">
      <label>颜色 <select id="pop-color">
        <option value="#FFE066">黄</option>
        <option value="#FF9E9E">红</option>
        <option value="#A8E6A1">绿</option>
        <option value="#A9D4F5">蓝</option>
      </select></label>
      <button id="pop-cancel">取消</button>
      <button id="pop-save" class="primary">保存</button>
    </div>
  </div>
</div>
<div id="editor">
  <div class="bar">
    <span class="tab on" data-tab="en">英文 TAES_paper.tex</span>
    <span class="tab" data-tab="zh">中文 TAES_paper_zh.tex</span>
    <button id="ed-save" class="primary">保存（自动备份）</button>
    <button id="ed-compile-en">编译英文</button>
    <button id="ed-compile-zh">编译中文</button>
    <button id="ed-compile-all">编译全部</button>
    <label title="停止输入 1.2 秒后自动保存并编译当前文档"><input type="checkbox" id="ed-auto" checked /> 自动编译</label>
    <button id="ed-close">关闭编辑器</button>
    <span id="status"></span>
  </div>
  <div id="ed-main">
    <textarea id="ed-text" spellcheck="false"></textarea>
    <div id="ed-preview">
      <div class="pane-title" id="ed-preview-title">预览 — TAES_paper.pdf</div>
      <div id="ed-overlay"><span class="badge">编译中…</span></div>
    </div>
  </div>
  <pre id="compile-log"></pre>
</div>
<script>
let DOC = null;
let annotateMode = false;
let popAnchor = null;
let edDirty = false, edTab = 'en', edName = '';

async function api(url, opts) {
  const r = await fetch(url, opts);
  return r.json();
}

async function boot() {
  DOC = await api('/api/data');
  buildPages(DOC_META.left);
  if (DOC_META.right) buildPages(DOC_META.right);
  buildPaperSelect();
  applyLayout();
  buildSections();
  bindEvents();
  renderAnnList();
}

function buildPaperSelect() {
  const sel = document.getElementById('papersel');
  if (!sel || !PAPERS_LIST) return;
  PAPERS_LIST.forEach(p => {
    const o = document.createElement('option');
    o.value = p.id;
    o.textContent = p.name;
    if (p.id === PAPER_ID) o.selected = true;
    sel.appendChild(o);
  });
  sel.addEventListener('change', async () => {
    if (sel.value === PAPER_ID) return;
    try {
      const r = await fetch('/api/paper', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: sel.value })
      });
      const j = await r.json();
      if (!r.ok) { alert(j.error || '切换失败'); return; }
    } catch (err) { alert(String(err)); return; }
    location.href = '/?paper=' + encodeURIComponent(sel.value);
  });
}

function applyLayout() {
  const hasTex = DOC_META.tex_names || {};
  if (!DOC_META.right) {
    const leftPane = document.getElementById('pane-' + DOC_META.left);
    if (leftPane) leftPane.style.flex = '1 1 100%';
  }
  // hide editor tabs without a TeX source
  ['en', 'zh'].forEach(k => {
    if (hasTex[k]) return;
    const t = document.querySelector('#editor .tab[data-tab="' + k + '"]');
    if (t) t.style.display = 'none';
  });
  if (!DOC_META.right) {
    const zhTab = document.querySelector('#editor .tab[data-tab="zh"]');
    if (zhTab) zhTab.style.display = 'none';
  }
  // hide compile controls when this paper has no compile commands
  if (!DOC_META.has_compile) {
    ['ed-compile-en', 'ed-compile-zh', 'ed-compile-all'].forEach(id => {
      const b = document.getElementById(id);
      if (b) b.style.display = 'none';
    });
    const auto = document.getElementById('ed-auto');
    if (auto && auto.closest('label')) auto.closest('label').style.display = 'none';
  }
  // default editor tab: first doc that has a TeX source
  if (!hasTex[edTab] && hasTex['zh']) edTab = 'zh';
  else if (!hasTex[edTab] && hasTex['en']) edTab = 'en';
}

function pageZoom(lang) {
  const doc = DOC.docs[lang];
  const pane = document.getElementById('pane-' + lang);
  const cssW = Math.min(Math.max(pane.clientWidth - 20, 300), 880);
  const dpr = window.devicePixelRatio || 1;
  return Math.max(1.6, Math.min(5, Math.ceil(cssW * dpr / doc.w * 100) / 100));
}

function refreshImages(lang) {
  const z = pageZoom(lang).toFixed(2);
  const pane = document.getElementById('pane-' + lang);
  pane.querySelectorAll('img').forEach(img => {
    const src = '/img/' + lang + '/' + img.dataset.page + '?z=' + z;
    if (img.dataset.src !== src) { img.dataset.src = src; img.src = src; }
  });
}

function buildPages(lang) {
  const pane = document.getElementById('pane-' + lang);
  const doc = DOC.docs[lang];
  const lines = lang === 'en' ? DOC.lines_en : DOC.lines_zh;
  const z = pageZoom(lang).toFixed(2);
  let idx = 0;
  for (let p = 0; p < doc.pages; p++) {
    const div = document.createElement('div');
    div.className = 'page';
    div.dataset.page = p;
    div.style.setProperty('--pw', doc.w);
    div.style.setProperty('--ph', doc.h);
    const ratio = document.createElement('div');
    ratio.className = 'ratio';
    ratio.innerHTML = '<img loading="lazy" data-page="' + p + '" data-src="/img/' + lang + '/' + p + '?z=' + z
      + '" src="/img/' + lang + '/' + p + '?z=' + z + '" alt="p' + (p+1) + '">'
      + '<span class="pageno">' + (p+1) + '/' + doc.pages + '</span>';
    div.appendChild(ratio);
    while (idx < lines.length && lines[idx].p === p) {
      const ln = lines[idx];
      const el = document.createElement('div');
      el.className = 'line';
      el.title = ln.t;
      el.dataset.lang = lang;
      el.dataset.idx = idx;
      el.style.left = (ln.x0 / doc.w * 100) + '%';
      el.style.top = (ln.y0 / doc.h * 100) + '%';
      el.style.width = ((ln.x1 - ln.x0) / doc.w * 100) + '%';
      el.style.height = ((ln.y1 - ln.y0) / doc.h * 100) + '%';
      el.addEventListener('click', () => onLineClick(lang, parseInt(el.dataset.idx, 10)));
      ratio.appendChild(el);
      idx += 1;
    }
    pane.appendChild(div);
  }
}

function buildSections() {
  const sel = document.getElementById('secsel');
  DOC.sections_en.forEach((s, i) => {
    const o = document.createElement('option');
    o.value = i;
    o.textContent = s.title;
    sel.appendChild(o);
  });
  sel.addEventListener('change', () => {
    const i = parseInt(sel.value, 10);
    if (isNaN(i)) return;
    jumpToSection(i);
  });
}

function lineEl(lang, idx) {
  return document.querySelector('#pane-' + lang + ' .line[data-idx="' + idx + '"]');
}

function clearActive() {
  document.querySelectorAll('.line.active').forEach(e => e.classList.remove('active'));
  document.querySelectorAll('.line.flash').forEach(e => e.classList.remove('flash'));
}

function centerOn(el) {
  const pane = el.closest('.pane');
  const top = el.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop;
  pane.scrollTo({ top: top - pane.clientHeight * 0.35, behavior: 'smooth' });
}

function onLineClick(lang, idx) {
  if (annotateMode) { openAnnotatePopup(lang, idx); return; }
  jumpFrom(lang, idx);
}

function jumpFrom(lang, idx) {
  clearActive();
  const other = lang === 'en' ? 'zh' : 'en';
  const midx = DOC['match_' + lang][idx];
  const a = lineEl(lang, idx), b = lineEl(other, midx);
  if (a) { a.classList.add('active'); centerOn(a); }
  if (b) { b.classList.add('active'); b.classList.add('flash'); centerOn(b); }
}

function jumpToSection(i) {
  const se = DOC.sections_en[i], sz = DOC.sections_zh[i] || se;
  const fEn = DOC.lines_en.findIndex(l => l.cm >= se.c0);
  const fZh = DOC.lines_zh.findIndex(l => l.cm >= sz.c0);
  clearActive();
  if (fEn >= 0) { const e = lineEl('en', fEn); e.classList.add('active'); centerOn(e); }
  if (fZh >= 0) { const e = lineEl('zh', fZh); e.classList.add('active'); centerOn(e); }
}

/* ---------- annotations ---------- */

let ANN = { items: [] };

function openAnnotatePopup(lang, idx) {
  popAnchor = { lang, idx };
  const lines = lang === 'en' ? DOC.lines_en : DOC.lines_zh;
  document.getElementById('pop-snip').textContent = lines[idx].t;
  document.getElementById('pop-text').value = '';
  document.getElementById('pop').style.display = 'flex';
  document.getElementById('pop-text').focus();
}

async function saveAnnotation() {
  const text = document.getElementById('pop-text').value.trim();
  if (!text || !popAnchor) { closePopup(); return; }
  await api('/api/annotations', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ lang: popAnchor.lang, idx: popAnchor.idx, text,
                           color: document.getElementById('pop-color').value })
  });
  closePopup();
  await reloadAnns();
}

function closePopup() { document.getElementById('pop').style.display = 'none'; popAnchor = null; }

async function reloadAnns() {
  ANN = await api('/api/annotations');
  renderAnnList();
  applyAnnStyles();
}

function applyAnnStyles() {
  document.querySelectorAll('.line.ann-hl').forEach(e => e.classList.remove('ann-hl'));
  for (const it of ANN.items) {
    if (it.stale) continue;
    const el = lineEl(it.lang, it.idx);
    if (el) {
      el.classList.add('ann-hl');
      el.style.boxShadow = 'inset 0 0 0 2px ' + (it.color || '#FFE066');
    }
  }
}

function renderAnnList() {
  const filter = document.getElementById('ann-filter').value;
  const list = document.getElementById('ann-list');
  const items = ANN.items.filter(it => filter === 'all' || it.status === filter);
  document.getElementById('ann-count').textContent = ANN.items.length ? '(' + ANN.items.length + ')' : '';
  list.innerHTML = '';
  if (!items.length) { list.innerHTML = '<div style="padding:12px;color:#999;font-size:12px">暂无批注</div>'; return; }
  items.slice().reverse().forEach(it => {
    const div = document.createElement('div');
    div.className = 'ann ' + (it.status === 'resolved' ? 'done' : '');
    const lang = DOC_META.labels[it.lang] || it.lang;
    div.innerHTML =
      '<div class="meta"><span class="dot" style="background:' + (it.color || '#FFE066') + '"></span>'
      + lang + '·' + (it.idx + 1) + '行' + (it.stale ? '·<b>已失效</b>' : '') + '·' + it.ts + '</div>'
      + '<div class="snip">' + escapeHtml(it.snippet || '') + '</div>'
      + '<div class="note">' + escapeHtml(it.text || '') + '</div>'
      + (it.resolved_note ? '<div class="note" style="color:#2a7d2a">处置: ' + escapeHtml(it.resolved_note) + '</div>' : '')
      + '<div class="acts">'
      + '<button data-act="goto">定位</button>'
      + (it.status === 'open' ? '<button data-act="resolve">解决</button>' : '<button data-act="reopen">重开</button>')
      + '<button data-act="del">删除</button>'
      + '</div>';
    div.querySelectorAll('button').forEach(b => b.addEventListener('click', async () => {
      const act = b.dataset.act;
      if (act === 'goto') {
        if (it.stale) return;
        document.getElementById('annmode').checked = false; annotateMode = false;
        jumpFrom(it.lang, it.idx);
      } else if (act === 'del') {
        await api('/api/annotations/' + it.id, { method: 'DELETE' });
        await reloadAnns();
      } else if (act === 'resolve') {
        const note = prompt('处置说明（可选）：') || '';
        await api('/api/annotations/' + it.id, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status: 'resolved', resolved_note: note })
        });
        await reloadAnns();
      } else if (act === 'reopen') {
        await api('/api/annotations/' + it.id, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status: 'open', resolved_note: '' })
        });
        await reloadAnns();
      }
    }));
    list.appendChild(div);
  });
}

function escapeHtml(s) {
  return (s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

/* ---------- editor (Overleaf-style split view + live recompile) ---------- */

let edStamp = Date.now();
let edPreviewPages = 0;
let edPreviewLang = 'en';
let compileTimer = null;
let currentCompile = null;
let pendingCompile = false;

function setTab(tab) {
  edTab = tab;
  document.querySelectorAll('#editor .tab').forEach(t => t.classList.toggle('on', t.dataset.tab === tab));
}

function previewZoom() {
  const doc = DOC.docs[edPreviewLang];
  const pane = document.getElementById('ed-preview');
  const cssW = Math.min(Math.max(pane.clientWidth - 20, 300), 820);
  const dpr = window.devicePixelRatio || 1;
  return Math.max(1.6, Math.min(5, Math.ceil(cssW * dpr / doc.w * 100) / 100));
}

function showCompiling(on) {
  document.getElementById('ed-overlay').classList.toggle('show', on);
}

function buildPreview(pages) {
  const pane = document.getElementById('ed-preview');
  pane.querySelectorAll('.edpage').forEach(e => e.remove());
  edPreviewPages = pages;
  const doc = DOC.docs[edPreviewLang];
  const z = previewZoom().toFixed(2);
  for (let p = 0; p < pages; p++) {
    const div = document.createElement('div');
    div.className = 'edpage';
    div.style.setProperty('--pw', doc.w);
    div.style.setProperty('--ph', doc.h);
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.alt = 'p' + (p + 1);
    img.dataset.page = p;
    img.src = '/img/' + edPreviewLang + '/' + p + '?z=' + z + '&v=' + edStamp;
    const ratio = document.createElement('div');
    ratio.className = 'ratio';
    ratio.appendChild(img);
    ratio.insertAdjacentHTML('beforeend', '<span class="pageno">' + (p + 1) + '/' + pages + '</span>');
    div.appendChild(ratio);
    pane.appendChild(div);
  }
}

function refreshPreviewImages() {
  const z = previewZoom().toFixed(2);
  document.querySelectorAll('#ed-preview img').forEach(img => {
    const src = '/img/' + edPreviewLang + '/' + img.dataset.page + '?z=' + z + '&v=' + edStamp;
    if (img.dataset.src !== src) { img.dataset.src = src; img.src = src; }
  });
}

async function loadPreviewFor(lang) {
  edPreviewLang = lang;
  document.getElementById('ed-preview-title').textContent =
    '预览 — ' + (DOC_META.pdf_names[lang] || '');
  const info = await api('/api/pages/' + lang);
  buildPreview(info.pages);
}

async function openEditor(tab) {
  document.getElementById('editor').style.display = 'flex';
  setTab(tab || edTab);
  await loadTex();
  await loadPreviewFor(edTab);
}

async function loadTex() {
  document.getElementById('status').textContent = '加载中…';
  const res = await api('/api/tex/' + edTab);
  document.getElementById('ed-text').value = res.content;
  edName = res.name;
  edDirty = false;
  document.getElementById('status').textContent = edName;
}

async function saveTex() {
  await api('/api/tex/' + edTab, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content: document.getElementById('ed-text').value })
  });
  edDirty = false;
  document.getElementById('status').textContent = edName + ' 已保存（含备份）';
}

async function startCompile(target, auto) {
  if (currentCompile) { if (auto) pendingCompile = true; return; }
  currentCompile = target;
  pendingCompile = false;
  const log = document.getElementById('compile-log');
  log.style.display = 'block';
  log.textContent = '编译启动（' + target + '）…\n';
  showCompiling(true);
  document.getElementById('status').textContent = '编译中…';
  let res;
  try {
    res = await api('/api/compile', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target })
    });
  } catch (err) {
    currentCompile = null;
    showCompiling(false);
    document.getElementById('status').textContent = '编译请求失败';
    return;
  }
  const timer = setInterval(async () => {
    let st;
    try { st = await api('/api/compile/' + res.job); } catch (e) { return; }
    log.textContent = st.log || '编译进行中…\n';
    log.scrollTop = log.scrollHeight;
    if (st.status !== 'running') {
      clearInterval(timer);
      currentCompile = null;
      showCompiling(false);
      edStamp = Date.now();
      document.getElementById('status').textContent = '编译 ' + st.status +
        (st.status === 'done' ? ' · ' + new Date().toLocaleTimeString() : '');
      if (target === edTab || auto || target === 'all') {
        try {
          const info = await api('/api/pages/' + edTab);
          if (info.pages !== edPreviewPages) buildPreview(info.pages);
          else refreshPreviewImages();
        } catch (e) {
          if (edPreviewPages > 0) refreshPreviewImages();
          else loadPreviewFor(edTab);
        }
      }
      if (pendingCompile) {
        pendingCompile = false;
        startCompile(edTab, true);
      }
    }
  }, 1200);
}

async function autoPulse() {
  await saveTex();
  if (!document.getElementById('ed-auto').checked) return;
  if (currentCompile) { pendingCompile = true; return; }
  await startCompile(edTab, true);
}

/* ---------- global bindings ---------- */

function bindEvents() {
  const panes = [DOC_META.left, DOC_META.right].filter(Boolean)
    .map(l => document.getElementById('pane-' + l));

  // re-render page images at the right DPI when the pane width changes
  // (window resize, sidebar toggle, browser zoom)
  let rszTimer = null;
  const scheduleRefresh = () => {
    clearTimeout(rszTimer);
    rszTimer = setTimeout(() => {
      refreshImages(DOC_META.left);
      if (DOC_META.right) refreshImages(DOC_META.right);
      if (document.getElementById('editor').style.display === 'flex') refreshPreviewImages();
    }, 200);
  };
  if (window.ResizeObserver) {
    panes.forEach(p => new ResizeObserver(scheduleRefresh).observe(p));
    new ResizeObserver(scheduleRefresh).observe(document.getElementById('ed-preview'));
  }
  window.addEventListener('resize', scheduleRefresh);

  panes.forEach(p => p.addEventListener('scroll', () => {
    if (!document.getElementById('sync').checked) return;
    if (!DOC_META.right) return;
    const other = p.id === 'pane-' + DOC_META.left
      ? document.getElementById('pane-' + DOC_META.right)
      : document.getElementById('pane-' + DOC_META.left);
    if (!other) return;
    const frac = p.scrollTop / Math.max(1, p.scrollHeight - p.clientHeight);
    const ofrac = other.scrollTop / Math.max(1, other.scrollHeight - other.clientHeight);
    if (Math.abs(frac - ofrac) > 0.004) {
      other.scrollTop = frac * Math.max(1, other.scrollHeight - other.clientHeight);
    }
  }));

  document.getElementById('annmode').addEventListener('change', e => { annotateMode = e.target.checked; });
  document.getElementById('ann-filter').addEventListener('change', renderAnnList);
  document.getElementById('btn-side').addEventListener('click', () => {
    const s = document.getElementById('side');
    s.classList.toggle('hidden');
    if (!s.classList.contains('hidden')) renderAnnList();
  });
  document.getElementById('btn-side-close').addEventListener('click', () => {
    document.getElementById('side').classList.add('hidden');
  });
  document.getElementById('btn-export').addEventListener('click', () => { window.open('/api/annotations.md'); });
  document.getElementById('pop-cancel').addEventListener('click', closePopup);
  document.getElementById('pop-save').addEventListener('click', saveAnnotation);
  document.getElementById('pop').addEventListener('click', e => { if (e.target.id === 'pop') closePopup(); });

  document.getElementById('btn-editor').addEventListener('click', () => openEditor());
  document.getElementById('ed-close').addEventListener('click', () => {
    document.getElementById('editor').style.display = 'none';
  });
  document.querySelectorAll('#editor .tab').forEach(t => t.addEventListener('click', async () => {
    if (edDirty) await saveTex();
    setTab(t.dataset.tab);
    await loadTex();
    await loadPreviewFor(edTab);
  }));
  document.getElementById('ed-save').addEventListener('click', saveTex);
  document.getElementById('ed-compile-en').addEventListener('click', async () => {
    await saveTex(); await startCompile('en', false);
  });
  document.getElementById('ed-compile-zh').addEventListener('click', async () => {
    await saveTex(); await startCompile('zh', false);
  });
  document.getElementById('ed-compile-all').addEventListener('click', async () => {
    await saveTex(); await startCompile('all', false);
  });
  document.getElementById('ed-text').addEventListener('input', () => {
    edDirty = true;
    document.getElementById('status').textContent = '未保存…';
    clearTimeout(compileTimer);
    compileTimer = setTimeout(autoPulse, 1200);
  });

  document.getElementById('btn-reload').addEventListener('click', async () => {
    await api('/api/reload', { method: 'POST' });
    location.reload();
  });

  window.addEventListener('beforeunload', e => {
    if (edDirty) { e.preventDefault(); e.returnValue = ''; }
  });
}

boot();
</script>
</body>
</html>

"""

# Apply the default paper once at import so every route has globals populated.
apply_paper(DEFAULT_PAPER)


if __name__ == "__main__":
    print(f"[paper-editor] {NAME} on http://0.0.0.0:{PORT}")
    print(f"[paper-editor] base={BASE}")
    for d in DOCS:
        print(f"[paper-editor]   {d['key']}: pdf={d['_pdf'].name} "
              f"tex={d['_tex'].name if d['_tex'] else '-'}")
    print(f"[paper-editor] papers: {', '.join(PAPERS.keys())}")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
