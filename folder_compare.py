# -*- coding: utf-8 -*-
"""高精准度多文件夹图片画质与内容对比引擎（纯本地、无 Qt 依赖）。

面向同内容不同画质的图片集合（如同一套写真或漫画的多个版本）：
1. 单次打开 + EXIF 转正 + 受限解码，提取多重感知指纹（dHash / pHash / 垂直 dHash / 中心裁切 dHash）
   与结构特征（位移容忍 NCC、RGB 色彩直方图、边界留白比例、饱和度）。
2. 四级精准匹配：精确文件哈希 → 三重分段哈希索引召回 → 自然序近邻补充召回 → 精验与带单目录互斥约束的
   全局一对一聚合，并单独检测目录内重复图片。
3. 防“假高清拉伸”客观画质评估：同组统一基准尺度对齐清晰度（Tenengrad / DoG / Laplacian）+
   原图多块高频细节残差与原生度比值（nativity_ratio）+ JPEG 8×8 块效应指数 + BPP 与编码格式纯净度。
4. 严谨置信度与风险预警：低重合度绝不自动推荐淘汰；缺页互补、局部画质倒挂、假放大、色差、损坏图与
   疑似广告污染全部结构化披露，支持 HTML / Markdown / CSV 报告导出及安全隔离/补全复制。
"""
from __future__ import annotations

import base64
import copy
import csv
import hashlib
import html
import io
import json
import os
import re
import shutil
import stat
import threading
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
from PIL import Image

import ad_filter as af

_NATURAL_RE = re.compile(r"(\d+)")
_SENSITIVITY_PROFILES = {
    "strict": {
        "label": "精准严格",
        "dhash_thr": 6,
        "phash_thr": 6,
        "cdhash_thr": 8,
        "verify_dhash": 10,
        "verify_phash": 10,
        "min_ncc": 0.88,
        "min_sim": 0.86,
        "min_aspect_ncc_center": 0.92,
    },
    "standard": {
        "label": "标准推荐",
        "dhash_thr": 10,
        "phash_thr": 10,
        "cdhash_thr": 12,
        "verify_dhash": 14,
        "verify_phash": 14,
        "min_ncc": 0.80,
        "min_sim": 0.78,
        "min_aspect_ncc_center": 0.86,
    },
    "loose": {
        "label": "宽松容错",
        "dhash_thr": 14,
        "phash_thr": 14,
        "cdhash_thr": 16,
        "verify_dhash": 18,
        "verify_phash": 18,
        "min_ncc": 0.72,
        "min_sim": 0.72,
        "min_aspect_ncc_center": 0.80,
    },
}

_SENS_TIE_BONUS_MAX = 0.02
_GROUP_TIE_MARGIN = 2.5
_SAMPLE_THRESHOLD = 150
_SAMPLE_SIZE = 120
_SUPPORTED_FORMATS_LOSSLESS = {"PNG", "BMP", "TIFF", "TIF"}
COMPARE_FEATURE_VERSION = 1


def _natural_key(name: str) -> tuple:
    parts = _NATURAL_RE.split(name.casefold())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)


def _norm_stem(name: str) -> str:
    stem = Path(name).stem.casefold()
    return re.sub(r"[\s_\-\.\(\)\[\]【】（）]+", "", stem)


def _stem_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # 简短公共前缀/子串 + 字符二元组 Dice 系数，无需重型依赖
    if len(a) >= 2 and len(b) >= 2:
        ba = {a[i:i + 2] for i in range(len(a) - 1)}
        bb = {b[i:i + 2] for i in range(len(b) - 1)}
        if ba and bb:
            return 2.0 * len(ba & bb) / (len(ba) + len(bb))
    return 0.0


def _fast_file_hash(path: Path, size: int) -> str:
    """快速可靠文件内容哈希：<=256KB 全量 SHA-256；大文件取头/中/尾各 64KB + 文件长度。"""
    h = hashlib.sha256()
    h.update(str(size).encode("ascii"))
    chunk = 65536
    with open(path, "rb") as f:
        if size <= chunk * 4:
            while True:
                buf = f.read(chunk)
                if not buf:
                    break
                h.update(buf)
        else:
            h.update(f.read(chunk))
            f.seek(max(0, size // 2 - chunk // 2))
            h.update(f.read(chunk))
            f.seek(max(0, size - chunk))
            h.update(f.read(chunk))
    return h.hexdigest()[:32]


def _bits_from_diff(mat_a: np.ndarray, mat_b: np.ndarray) -> int:
    diff = (mat_a > mat_b).ravel()
    bits = 0
    for b in diff:
        bits = (bits << 1) | int(b)
    return bits


def _compute_dhash64(gray: np.ndarray) -> int:
    g = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    return _bits_from_diff(g[:, :-1], g[:, 1:])


def _compute_vhash64(gray: np.ndarray) -> int:
    g = cv2.resize(gray, (8, 9), interpolation=cv2.INTER_AREA)
    return _bits_from_diff(g[:-1, :], g[1:, :])


def _compute_phash64_from_32(gray32: np.ndarray) -> int:
    g = gray32.astype(np.float32) if gray32.dtype != np.float32 else gray32
    dct = cv2.dct(g)[:8, :8]
    vals = dct.ravel()[1:]  # 排除 DC 直流分量，抗全局亮度变化
    med = float(np.median(vals))
    bits = 0
    for v in dct.ravel():
        bits = (bits << 1) | (1 if float(v) > med else 0)
    return bits


def _compute_phash64(gray: np.ndarray) -> int:
    g = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    return _compute_phash64_from_32(g)


def _compute_vec32_from_32(gray32: np.ndarray) -> np.ndarray:
    g = gray32.astype(np.float32)
    g -= float(g.mean())
    norm = float(np.linalg.norm(g))
    if norm < 1e-3:
        return np.zeros((32, 32), dtype=np.float32)
    return g / norm


def _compute_vec32(gray: np.ndarray) -> np.ndarray:
    g = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    return _compute_vec32_from_32(g)


def _compute_center_crop(arr: np.ndarray, ratio: float = 0.80) -> np.ndarray:
    h, w = arr.shape[:2]
    if min(h, w) < 16:
        return arr
    my = int(round(h * (1.0 - ratio) * 0.5))
    mx = int(round(w * (1.0 - ratio) * 0.5))
    y1 = max(my + 8, h - my)
    x1 = max(mx + 8, w - mx)
    return arr[my:y1, mx:x1]


def _compute_center_square(arr: np.ndarray, ratio: float = 0.78) -> np.ndarray:
    h, w = arr.shape[:2]
    side = int(round(min(h, w) * ratio))
    if side < 16:
        return arr
    y0 = (h - side) // 2
    x0 = (w - side) // 2
    return arr[y0:y0 + side, x0:x0 + side]


def _compute_color_hist(rgb: np.ndarray) -> tuple[np.ndarray, bool, float]:
    """返回 (48维归一化RGB直方图, 是否灰度图, 90分位饱和度)。"""
    small = cv2.resize(rgb, (96, 96), interpolation=cv2.INTER_AREA) if max(rgb.shape[:2]) > 96 else rgb
    r, g, b = small[:, :, 0].astype(np.int16), small[:, :, 1].astype(np.int16), small[:, :, 2].astype(np.int16)
    chroma = np.maximum(np.maximum(np.abs(r - g), np.abs(g - b)), np.abs(r - b))
    is_gray = float(np.percentile(chroma, 95)) < 8.0
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
    sat_p90 = float(np.percentile(hsv[:, :, 1], 90)) / 255.0
    hists = []
    for ch in range(3):
        hist = cv2.calcHist([small], [ch], None, [16], [0, 256]).ravel().astype(np.float32)
        hists.append(hist)
    vec = np.concatenate(hists)
    norm = float(np.linalg.norm(vec))
    if norm > 1e-6:
        vec /= norm
    return vec, is_gray, sat_p90


def _estimate_border_ratio(gray: np.ndarray) -> float:
    """估计四周边框纯白/纯黑均匀留白占画面比例（0~1）。"""
    h, w = gray.shape[:2]
    if min(h, w) < 32:
        return 0.0
    small = cv2.resize(gray, (min(w, 256), min(h, 256)), interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    row_std = small.std(axis=1)
    row_mean = small.mean(axis=1)
    col_std = small.std(axis=0)
    col_mean = small.mean(axis=0)

    def _is_pad(std_arr, mean_arr):
        return (std_arr < 4.5) & ((mean_arr < 18.0) | (mean_arr > 238.0))

    rp = _is_pad(row_std, row_mean)
    cp = _is_pad(col_std, col_mean)
    top = int(np.argmax(~rp)) if not rp.all() else sh // 2
    bot = int(np.argmax(~rp[::-1])) if not rp.all() else sh // 2
    left = int(np.argmax(~cp)) if not cp.all() else sw // 2
    right = int(np.argmax(~cp[::-1])) if not cp.all() else sw // 2
    top = min(top, sh // 3)
    bot = min(bot, sh // 3)
    left = min(left, sw // 3)
    right = min(right, sw // 3)
    inner_area = max(0, sh - top - bot) * max(0, sw - left - right)
    return float(1.0 - inner_area / max(1, sh * sw))


def _sharpness_metrics(gray: np.ndarray) -> tuple[float, float, float]:
    """返回 (tenengrad, laplacian_var, dog_detail)。输入 uint8 灰度图。"""
    # uint8 输入下 3x3 Sobel/Laplacian 极值远低于 int16 上限，使用 CV_16S 与 CV_32F 精确等价且更快
    gx = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_16S, 0, 1, ksize=3)
    gxf = gx.astype(np.float32)
    gyf = gy.astype(np.float32)
    tenengrad = float(np.mean(gxf * gxf + gyf * gyf)) ** 0.5
    lap = cv2.Laplacian(gray, cv2.CV_16S, ksize=3)
    lap_var = float(lap.astype(np.float32).var())
    g1 = cv2.GaussianBlur(gray, (5, 5), 0.8)
    g2 = cv2.GaussianBlur(gray, (13, 13), 2.0)
    dog_detail = float(cv2.absdiff(g1, g2).mean())
    return tenengrad, lap_var, dog_detail


def _compute_native_hf_metrics(gray_native: np.ndarray) -> tuple[float, float]:
    """在原图细节丰富的局部窗口上计算原生高频残差 hf_residual 与原生度比值 nativity_ratio。
    用于精准识破“低清图片用双三次/Lanczos 硬拉大”的假高清图。"""
    h, w = gray_native.shape[:2]
    if min(h, w) < 64:
        return 0.0, 1.0
    patch = min(256, h, w)
    # 最多抽取 4 个候选区域（中心 + 四分位）选取梯度最强的最多 2 块，降低平滑背景干扰
    if max(h, w) <= 640:
        rois = [gray_native]
    else:
        coords = [
            (max(0, (h - patch) // 2), max(0, (w - patch) // 2)),
            (max(0, h // 4 - patch // 2), max(0, w // 4 - patch // 2)),
            (max(0, h // 4 - patch // 2), max(0, min(w - patch, 3 * w // 4 - patch // 2))),
            (max(0, min(h - patch, 3 * h // 4 - patch // 2)), max(0, w // 4 - patch // 2)),
            (max(0, min(h - patch, 3 * h // 4 - patch // 2)), max(0, min(w - patch, 3 * w // 4 - patch // 2))),
        ]
        scored = []
        for y0, x0 in coords:
            crop = gray_native[y0:y0 + patch, x0:x0 + patch]
            if crop.shape[0] >= 32 and crop.shape[1] >= 32:
                sc = float(np.abs(np.diff(crop.astype(np.float32), axis=1)).mean())
                scored.append((sc, crop))
        scored.sort(key=lambda x: x[0], reverse=True)
        rois = [c for _, c in scored[:2]] if scored else [gray_native]

    hf_vals = []
    ratios = []
    for roi in rois:
        rh, rw = roi.shape[:2]
        if min(rh, rw) < 32:
            continue
        rf = roi.astype(np.float32)
        d1 = cv2.resize(rf, (max(8, rw // 2), max(8, rh // 2)), interpolation=cv2.INTER_AREA)
        u1 = cv2.resize(d1, (rw, rh), interpolation=cv2.INTER_CUBIC)
        hf_high = float(np.mean(np.abs(rf - u1)))
        d2 = cv2.resize(d1, (max(4, d1.shape[1] // 2), max(4, d1.shape[0] // 2)), interpolation=cv2.INTER_AREA)
        u2 = cv2.resize(d2, (d1.shape[1], d1.shape[0]), interpolation=cv2.INTER_CUBIC)
        hf_mid = float(np.mean(np.abs(d1 - u2)))
        hf_vals.append(hf_high)
        if hf_mid > 0.35:
            ratios.append(hf_high / hf_mid)
    hf_res = float(np.mean(hf_vals)) if hf_vals else 0.0
    nativity = float(np.mean(ratios)) if ratios else (1.0 if hf_res >= 2.0 else 0.5)
    return hf_res, nativity


def _estimate_blockiness(gray: np.ndarray) -> float:
    """估计 JPEG 8×8 网格块效应指数（≈1.0 无明显块效应，>1.15 明显二次压缩块状涂抹）。"""
    h, w = gray.shape[:2]
    if h < 64 or w < 64:
        return 1.0
    dx = cv2.absdiff(gray[:, 1:], gray[:, :-1])
    dy = cv2.absdiff(gray[1:, :], gray[:-1, :])
    bx = dx[:, 7::8]
    by = dy[7::8, :]
    sx_tot = int(dx.sum(dtype=np.uint64))
    sx_b = int(bx.sum(dtype=np.uint64))
    cnt_bx = bx.size
    cnt_ix = dx.size - cnt_bx
    mean_ix = (sx_tot - sx_b) / cnt_ix if cnt_ix > 0 else 0.0
    sy_tot = int(dy.sum(dtype=np.uint64))
    sy_b = int(by.sum(dtype=np.uint64))
    cnt_by = by.size
    cnt_iy = dy.size - cnt_by
    mean_iy = (sy_tot - sy_b) / cnt_iy if cnt_iy > 0 else 0.0
    if mean_ix < 0.8 and mean_iy < 0.8:
        return 1.0
    rx = ((sx_b / cnt_bx) / mean_ix) if (cnt_bx and mean_ix >= 0.8) else 1.0
    ry = ((sy_b / cnt_by) / mean_iy) if (cnt_by and mean_iy >= 0.8) else 1.0
    return float(max(0.8, min(3.5, 0.5 * (rx + ry))))


def _shift_tolerant_ncc(a: np.ndarray, b: np.ndarray, max_shift: int = 2) -> float:
    """在 32×32 零均值归一化灰度矩阵上做 ±max_shift 像素偏移搜索，返回最大 NCC。"""
    if a.shape != (32, 32) or b.shape != (32, 32):
        return 0.0
    if float(np.sum(a * a)) < 1e-8 or float(np.sum(b * b)) < 1e-8:
        return 0.0
    # 快速 0 位移全窗检查
    best = float(np.sum(a * b))
    if best >= 0.96:
        return min(1.0, best)
    margin = max_shift
    core = a[margin:32 - margin, margin:32 - margin]
    if float(np.sum(core * core)) < 1e-8:
        return max(0.0, best)
    res = cv2.matchTemplate(b, core, cv2.TM_CCORR_NORMED)
    val = float(np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0).max())
    if val > best:
        best = val
    return max(-1.0, min(1.0, best))


def _vec_ncc(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-4 or nb < 1e-4:
        return 0.0
    return float(np.sum(a * b) / (na * nb))


def _hist_corr(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-6 or nb < 1e-6:
        return 1.0
    return float(np.sum(a * b) / (na * nb))


def _purity_score_of(rec: "ImageRecord") -> float:
    """单图压缩纯净度分（0–100）：结合 JPEG 块效应、格式无损性与像素比特率 BPP。"""
    fmt = rec.fmt.upper()
    block_pen = max(0.0, (rec.blockiness - 1.02) * 72.0)
    if fmt in _SUPPORTED_FORMATS_LOSSLESS:
        base = 98.0
        block_pen *= 0.25  # 若由有损转无损仍可能残留块效应，保留适度惩罚
    elif fmt == "WEBP":
        # WebP 编码效率更高，相同 bpp 质量更优
        base = 92.0
        if rec.bpp < 0.22:
            base -= (0.22 - rec.bpp) * 110.0
    elif fmt == "GIF":
        base = 76.0
    else:
        # JPEG
        base = 90.0
        if rec.bpp < 0.45:
            base -= (0.45 - rec.bpp) * 68.0
        elif rec.bpp > 1.8:
            base += 4.0
    return float(max(5.0, min(100.0, base - block_pen)))


@dataclass
class CompareOptions:
    sensitivity: str = "standard"          # strict | standard | loose
    quality_mode: str = "full"             # full | fast_sample
    check_ads: bool = True                 # 复用主引擎规则快速识别疑似广告图
    check_qr_in_ads: bool = False          # 可选同时跑二维码检测统计广告图
    workers: int = 4


@dataclass
class ImageRecord:
    path: str
    folder_idx: int
    rel_path: str
    name: str
    order_idx: int = 0
    file_size: int = 0
    fmt: str = ""
    width: int = 0
    height: int = 0
    pixels: int = 0
    aspect_ratio: float = 1.0
    bpp: float = 0.0
    corrupt: bool = False
    error: str = ""
    fast_hash: str = ""
    dhash64: int = 0
    phash64: int = 0
    vhash64: int = 0
    cdhash64: int = 0
    is_gray: bool = False
    is_monotone: bool = False
    sat_p90: float = 0.0
    border_ratio: float = 0.0
    luma_range: float = 0.0
    tenengrad: float = 0.0
    laplacian_var: float = 0.0
    dog_detail: float = 0.0
    hf_residual: float = 0.0
    nativity_ratio: float = 1.0
    blockiness: float = 1.0
    ad_flag: bool = False
    ad_reason: str = ""
    vec32: np.ndarray | None = field(default=None, repr=False)
    vec_center: np.ndarray | None = field(default=None, repr=False)
    color_hist: np.ndarray | None = field(default=None, repr=False)


@dataclass
class MatchedGroup:
    group_id: int
    members: dict[int, ImageRecord]
    confidence: str = "high"               # exact | high | medium
    avg_sim: float = 1.0
    min_ncc: float = 1.0
    color_diff: bool = False
    aspect_diff: bool = False
    border_diff: bool = False
    quality_evaluated: bool = False
    aligned_ref_side: int = 0
    aligned_sharpness: dict[int, float] = field(default_factory=dict)
    upscale_suspect: dict[int, bool] = field(default_factory=dict)
    res_scores: dict[int, float] = field(default_factory=dict)
    sharp_scores: dict[int, float] = field(default_factory=dict)
    purity_scores: dict[int, float] = field(default_factory=dict)
    total_scores: dict[int, float] = field(default_factory=dict)
    winners: list[int] = field(default_factory=list)
    is_tie: bool = False
    margin: float = 0.0


@dataclass
class FolderSummary:
    folder_idx: int
    path: str
    name: str
    total_files: int = 0
    valid_count: int = 0
    corrupt_count: int = 0
    internal_dup_pairs: int = 0
    ad_count: int = 0
    total_bytes: int = 0
    avg_bytes: float = 0.0
    median_bytes: float = 0.0
    format_counts: dict[str, int] = field(default_factory=dict)
    avg_width: float = 0.0
    avg_height: float = 0.0
    median_width: int = 0
    median_height: int = 0
    p10_megapixels: float = 0.0
    median_megapixels: float = 0.0
    p90_megapixels: float = 0.0
    sharpness_p10: float = 0.0
    sharpness_median: float = 0.0
    sharpness_p90: float = 0.0
    blockiness_mean: float = 1.0
    blockiness_median: float = 1.0
    upscale_count: int = 0
    matched_count: int = 0
    evaluated_count: int = 0
    wins: int = 0
    ties: int = 0
    losses: int = 0
    win_rate: float = 0.0
    unique_count: int = 0
    unique_non_ad_count: int = 0
    coverage_ratio: float = 0.0
    score_resolution: float = 0.0          # 0–30
    score_sharpness: float = 0.0           # 0–35
    score_purity: float = 0.0              # 0–15
    score_completeness: float = 0.0        # 0–20
    total_score: float = 0.0               # 0–100
    rank: int = 1
    tags: list[str] = field(default_factory=list)


@dataclass
class CompareReport:
    created_at: str
    options: CompareOptions
    duration_sec: float
    folders: list[FolderSummary]
    matched_groups: list[MatchedGroup]
    unique_by_folder: dict[int, list[ImageRecord]]
    corrupt_by_folder: dict[int, list[ImageRecord]]
    internal_dups: dict[int, list[tuple[ImageRecord, ImageRecord, float]]]
    pairwise_overlap: dict[tuple[int, int], float]
    overall_overlap: float
    union_content_count: int
    evaluated_group_count: int
    confidence_level: str                  # high | medium | low
    recommended_indices: list[int]
    summary_headline: str
    summary_detail: str
    warnings: list[dict]
    scoring_formula: str


def _apply_fast_ad_rules(rec: ImageRecord, name: str, cfg: dict | None, options: CompareOptions) -> None:
    """按实时 cfg 重新判定文件名与尺寸形状广告规则（不受特征缓存影响）。"""
    rec.ad_flag = False
    rec.ad_reason = ""
    if not (options.check_ads and cfg is not None):
        return
    wl = af.match_rules(name, cfg.get("whitelist_rules", []))
    if wl:
        return
    fr = af.match_rules(name, cfg.get("filename_rules", []))
    if fr:
        rec.ad_flag = True
        rec.ad_reason = f"文件名：{fr[0].get('label', '推广词')}"
        return
    if rec.width > 0 and rec.height > 0:
        shape_cfg = cfg.get("shape", {})
        ratio = max(rec.width, rec.height) / max(1.0, float(min(rec.width, rec.height)))
        if rec.width >= rec.height and ratio >= float(shape_cfg.get("max_ratio_hard", 8.0)):
            rec.ad_flag = True
            rec.ad_reason = f"极端横条 {rec.width}x{rec.height}"
        elif min(rec.width, rec.height) < int(shape_cfg.get("min_side", 300)):
            rec.ad_flag = True
            rec.ad_reason = f"分辨率过小 {rec.width}x{rec.height}"


def _serialize_record_features(rec: ImageRecord, qr_ad_checked: bool, qr_ad_hit: bool) -> bytes:
    data = {
        "fmt": rec.fmt,
        "w": rec.width,
        "h": rec.height,
        "px": rec.pixels,
        "ar": rec.aspect_ratio,
        "bpp": rec.bpp,
        "fh": rec.fast_hash,
        "dh": str(rec.dhash64),
        "ph": str(rec.phash64),
        "vh": str(rec.vhash64),
        "ch": str(rec.cdhash64),
        "ig": rec.is_gray,
        "im": rec.is_monotone,
        "sp": rec.sat_p90,
        "br": rec.border_ratio,
        "lr": rec.luma_range,
        "ten": rec.tenengrad,
        "lap": rec.laplacian_var,
        "dog": rec.dog_detail,
        "hfr": rec.hf_residual,
        "nat": rec.nativity_ratio,
        "blk": rec.blockiness,
        "qc": bool(qr_ad_checked),
        "qh": bool(qr_ad_hit),
        "v32": base64.b64encode(np.asarray(rec.vec32, dtype=np.float32).tobytes()).decode("ascii"),
        "vc": base64.b64encode(np.asarray(rec.vec_center, dtype=np.float32).tobytes()).decode("ascii"),
        "hist": base64.b64encode(np.asarray(rec.color_hist, dtype=np.float32).tobytes()).decode("ascii"),
    }
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode("utf-8"), level=1)


def _deserialize_record_features(payload: bytes, rec: ImageRecord, cfg: dict | None,
                                 options: CompareOptions) -> tuple[bool, bool]:
    """还原特征缓存并按当前 cfg 实时判定广告标记。返回 (是否成功还原, 是否命中过二维码广告)。"""
    try:
        data = json.loads(zlib.decompress(payload).decode("utf-8"))
        if not isinstance(data, dict):
            return False, False
        qc = bool(data.get("qc", False))
        qh = bool(data.get("qh", False))
        # 若用户开启二维码广告检测但缓存未曾检测二维码，回退重算以保精度
        if options.check_ads and options.check_qr_in_ads and not qc:
            return False, False
        v32_b = base64.b64decode(data["v32"])
        vc_b = base64.b64decode(data["vc"])
        hist_b = base64.b64decode(data["hist"])
        if len(v32_b) != 32 * 32 * 4 or len(vc_b) != 32 * 32 * 4 or len(hist_b) != 48 * 4:
            return False, False
        rec.fmt = str(data["fmt"])
        rec.width = int(data["w"])
        rec.height = int(data["h"])
        rec.pixels = int(data["px"])
        rec.aspect_ratio = float(data["ar"])
        rec.bpp = float(data["bpp"])
        rec.fast_hash = str(data["fh"])
        rec.dhash64 = int(data["dh"])
        rec.phash64 = int(data["ph"])
        rec.vhash64 = int(data["vh"])
        rec.cdhash64 = int(data["ch"])
        rec.is_gray = bool(data["ig"])
        rec.is_monotone = bool(data["im"])
        rec.sat_p90 = float(data["sp"])
        rec.border_ratio = float(data["br"])
        rec.luma_range = float(data["lr"])
        rec.tenengrad = float(data["ten"])
        rec.laplacian_var = float(data["lap"])
        rec.dog_detail = float(data["dog"])
        rec.hf_residual = float(data["hfr"])
        rec.nativity_ratio = float(data["nat"])
        rec.blockiness = float(data["blk"])
        rec.vec32 = np.frombuffer(v32_b, dtype=np.float32).reshape((32, 32)).copy()
        rec.vec_center = np.frombuffer(vc_b, dtype=np.float32).reshape((32, 32)).copy()
        rec.color_hist = np.frombuffer(hist_b, dtype=np.float32).copy()
        _apply_fast_ad_rules(rec, rec.name, cfg, options)
        if options.check_ads and options.check_qr_in_ads and not rec.ad_flag and qh:
            rec.ad_flag = True
            rec.ad_reason = "二维码含引流链接"
        return True, qh
    except Exception:
        return False, False


def _extract_image_record_ex(
    path: Path,
    folder_idx: int,
    root_path: Path,
    cfg: dict | None,
    options: CompareOptions,
    *,
    file_stat: tuple[int, float] | None = None,
    keep_aligned_gray: bool = False,
) -> tuple[ImageRecord, np.ndarray | None, bytes | None]:
    p_str = str(path)
    try:
        rel = str(path.relative_to(root_path)).replace("\\", "/")
    except ValueError:
        rel = path.name
    rec = ImageRecord(path=p_str, folder_idx=folder_idx, rel_path=rel, name=path.name)
    if file_stat is not None:
        rec.file_size = int(file_stat[0])
    else:
        try:
            st = path.stat()
            rec.file_size = int(st.st_size)
        except OSError as exc:
            rec.corrupt = True
            rec.error = f"无法读取文件信息：{exc}"
            return rec, None, None

    _apply_fast_ad_rules(rec, path.name, cfg, options)

    try:
        rec.fast_hash = _fast_file_hash(path, rec.file_size)
    except OSError as exc:
        rec.corrupt = True
        rec.error = f"读取文件失败：{exc}"
        return rec, None, None

    qr_ad_checked = False
    qr_ad_hit = False
    aligned_gray_1200 = None
    try:
        with Image.open(path) as im:
            rec.fmt = str(im.format or path.suffix.lstrip(".")).upper()
            orient = af._get_exif_orientation(im)
            raw_w, raw_h = im.size
            if orient in (5, 6, 7, 8):
                rec.width, rec.height = int(raw_h), int(raw_w)
            else:
                rec.width, rec.height = int(raw_w), int(raw_h)
            rec.pixels = max(0, rec.width * rec.height)
            rec.aspect_ratio = rec.width / max(1.0, float(rec.height))
            rec.bpp = (rec.file_size * 8.0) / max(1.0, float(rec.pixels))

            if not rec.ad_flag:
                _apply_fast_ad_rules(rec, path.name, cfg, options)

            # 单次解码路径：4800px 以内直接解码一次并从内存切片取原生 512×512 块，消除二次解码与 draft 破坏
            native_sample = None
            raw_long = max(raw_w, raw_h)
            if raw_long > 1600 and im.mode in ("RGB", "L", "RGBA", "LA"):
                if raw_long <= 4800:
                    full_rgb_pil = af._decode_bounded_rgb(im, None, transpose_exif=True, orient=orient)
                    full_rgb = np.asarray(full_rgb_pil)
                    fh, fw = full_rgb.shape[:2]
                    cw, ch = min(512, fw), min(512, fh)
                    x0, y0 = (fw - cw) // 2, (fh - ch) // 2
                    native_sample = cv2.cvtColor(full_rgb[y0:y0 + ch, x0:x0 + cw], cv2.COLOR_RGB2GRAY)
                    scale = 1600.0 / float(max(fh, fw))
                    rgb = cv2.resize(
                        full_rgb,
                        (max(1, int(round(fw * scale))), max(1, int(round(fh * scale)))),
                        interpolation=cv2.INTER_AREA,
                    )
                else:
                    if orient == 1:
                        try:
                            cw, ch = min(512, raw_w), min(512, raw_h)
                            x0, y0 = (raw_w - cw) // 2, (raw_h - ch) // 2
                            crop_rgb = af._pil_to_rgb(im.crop((x0, y0, x0 + cw, y0 + ch)))
                            native_sample = cv2.cvtColor(np.asarray(crop_rgb), cv2.COLOR_RGB2GRAY)
                        except Exception:
                            native_sample = None
                    rgb_pil = af._decode_bounded_rgb(im, 1600, transpose_exif=True, orient=orient)
                    rgb = np.asarray(rgb_pil)
            else:
                rgb_pil = af._decode_bounded_rgb(im, 1600, transpose_exif=True, orient=orient)
                rgb = np.asarray(rgb_pil)

            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

            if options.check_ads and options.check_qr_in_ads and not rec.ad_flag:
                qr_ad_checked = True
                try:
                    texts = af.decode_qr_texts(gray)
                    if af._qr_link(texts):
                        rec.ad_flag = True
                        rec.ad_reason = "二维码含引流链接"
                        qr_ad_hit = True
                except Exception:
                    pass
    except Exception as exc:
        rec.corrupt = True
        rec.error = f"解码失败：{exc}"
        return rec, None, None

    gh, gw = gray.shape[:2]
    # 共享缩放底图 gray_256 与 gray_32，避免重复对整图做 8 次 resize
    if max(gh, gw) > 256:
        s256 = 256.0 / float(max(gh, gw))
        gray_256 = cv2.resize(
            gray,
            (max(16, int(round(gw * s256))), max(16, int(round(gh * s256)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        gray_256 = gray
    gray_32 = cv2.resize(gray_256, (32, 32), interpolation=cv2.INTER_AREA)

    rec.dhash64 = _compute_dhash64(gray_256)
    rec.phash64 = _compute_phash64_from_32(gray_32)
    rec.vhash64 = _compute_vhash64(gray_256)
    rec.cdhash64 = _compute_dhash64(_compute_center_crop(gray_256, 0.80))
    rec.vec32 = _compute_vec32_from_32(gray_32)
    rec.vec_center = _compute_vec32(_compute_center_square(gray_256, 0.78))
    rec.color_hist, rec.is_gray, rec.sat_p90 = _compute_color_hist(rgb)
    rec.border_ratio = _estimate_border_ratio(gray_256)
    p01, p99 = np.percentile(gray_256, [1, 99])
    rec.luma_range = float(p99 - p01)
    rec.is_monotone = float(gray_256.std()) < 2.0

    # 提取阶段统计用清晰度在长边上限 960px 的灰度图上计算，降低带宽并保持分位统计公平
    if max(gh, gw) > 960:
        s960 = 960.0 / float(max(gh, gw))
        gray_sharp = cv2.resize(
            gray,
            (max(16, int(round(gw * s960))), max(16, int(round(gh * s960)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        gray_sharp = gray
    rec.tenengrad, rec.laplacian_var, rec.dog_detail = _sharpness_metrics(gray_sharp)
    hf_source = native_sample if (native_sample is not None and min(native_sample.shape[:2]) >= 64) else gray
    rec.hf_residual, rec.nativity_ratio = _compute_native_hf_metrics(hf_source)
    rec.blockiness = _estimate_blockiness(gray)

    if keep_aligned_gray:
        if max(gh, gw) > 1200:
            s1200 = 1200.0 / float(max(gh, gw))
            aligned_gray_1200 = cv2.resize(
                gray,
                (max(16, int(round(gw * s1200))), max(16, int(round(gh * s1200)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            aligned_gray_1200 = gray

    payload = _serialize_record_features(rec, qr_ad_checked, qr_ad_hit)
    return rec, aligned_gray_1200, payload


def _extract_image_record(
    path: Path,
    folder_idx: int,
    root_path: Path,
    cfg: dict | None,
    options: CompareOptions,
    cached_dhash: int | None = None,
) -> ImageRecord:
    rec, _, _ = _extract_image_record_ex(path, folder_idx, root_path, cfg, options, keep_aligned_gray=False)
    if cached_dhash is not None and not rec.corrupt:
        rec.dhash64 = cached_dhash
    return rec


def _build_band_index(records: list[ImageRecord], attr: str, threshold: int) -> tuple[list[tuple[int, int]], list[dict[int, list[int]]]]:
    parts = min(11, max(1, threshold + 1))
    blocks = [(64 * i // parts, 64 * (i + 1) // parts - 64 * i // parts) for i in range(parts)]
    indexes: list[dict[int, list[int]]] = [{} for _ in blocks]
    for pos, rec in enumerate(records):
        h = getattr(rec, attr)
        for idx_map, (shift, width) in zip(indexes, blocks):
            key = (h >> shift) & ((1 << width) - 1)
            idx_map.setdefault(key, []).append(pos)
    return blocks, indexes


def _query_band_index(h: int, blocks: list[tuple[int, int]], indexes: list[dict[int, list[int]]]) -> set[int]:
    cands: set[int] = set()
    for idx_map, (shift, width) in zip(indexes, blocks):
        key = (h >> shift) & ((1 << width) - 1)
        hit = idx_map.get(key)
        if hit:
            cands.update(hit)
    return cands


def _verify_pair(a: ImageRecord, b: ImageRecord, profile: dict) -> tuple[bool, float, float, str, bool, bool, bool]:
    """核验两张图片是否同一画面。
    返回: (是否匹配, 相似度, ncc, 置信度, 色差, 画幅差, 边框差)。"""
    if a.fast_hash and a.fast_hash == b.fast_hash and a.file_size == b.file_size:
        return True, 1.0, 1.0, "exact", False, False, False
    if a.is_monotone or b.is_monotone:
        # 纯色空白页禁止按感知相似度宽松匹配，防止误把不同空白转场页强行合并
        same_size = (a.width == b.width and a.height == b.height)
        same_luma = abs(a.luma_range - b.luma_range) < 1.0 and abs(a.sat_p90 - b.sat_p90) < 0.05
        if same_size and same_luma and _hist_corr(a.color_hist, b.color_hist) >= 0.995:
            return True, 0.95, 1.0, "high", False, False, False
        return False, 0.0, 0.0, "", False, False, False

    ar_ratio = max(a.aspect_ratio / max(1e-5, b.aspect_ratio), b.aspect_ratio / max(1e-5, a.aspect_ratio))
    ncc_shift = _shift_tolerant_ncc(a.vec32, b.vec32, max_shift=2)
    ncc_center = _vec_ncc(a.vec_center, b.vec_center) if (ar_ratio > 1.12 or abs(a.border_ratio - b.border_ratio) > 0.05) else ncc_shift
    ncc = max(ncc_shift, ncc_center)

    dhash_d = (a.dhash64 ^ b.dhash64).bit_count()
    cdhash_d = (a.cdhash64 ^ b.cdhash64).bit_count()
    phash_d = (a.phash64 ^ b.phash64).bit_count()
    vhash_d = (a.vhash64 ^ b.vhash64).bit_count()

    d_sim = 1.0 - min(dhash_d, 64) / 64.0
    c_sim = 1.0 - min(cdhash_d, 64) / 64.0
    p_sim = 1.0 - min(phash_d, 64) / 64.0
    v_sim = 1.0 - min(vhash_d, 64) / 64.0
    hash_sim = max(0.50 * d_sim + 0.50 * p_sim, 0.45 * c_sim + 0.35 * p_sim + 0.20 * v_sim)
    sim = 0.45 * max(0.0, ncc) + 0.55 * hash_sim

    if ar_ratio > 1.65 and ncc_center < profile["min_aspect_ncc_center"]:
        return False, sim, ncc, "", False, False, False

    best_d = min(dhash_d, cdhash_d)
    if not (
        ncc >= profile["min_ncc"]
        and sim >= profile["min_sim"]
        and best_d <= profile["verify_dhash"]
        and phash_d <= profile["verify_phash"]
    ):
        return False, sim, ncc, "", False, False, False

    conf = "high" if (sim >= 0.90 and ncc >= 0.90) else "medium"
    hist_sim = _hist_corr(a.color_hist, b.color_hist)
    color_diff = (a.is_gray != b.is_gray) or (hist_sim < 0.65 and ncc >= 0.84)
    aspect_diff = ar_ratio > 1.12
    border_diff = abs(a.border_ratio - b.border_ratio) > 0.05
    return True, float(sim), float(ncc), conf, bool(color_diff), bool(aspect_diff), bool(border_diff)


def _detect_internal_dups(records: list[ImageRecord], cancel: threading.Event | None) -> list[tuple[ImageRecord, ImageRecord, float]]:
    if len(records) < 2:
        return []
    out: list[tuple[ImageRecord, ImageRecord, float]] = []
    seen_pairs: set[tuple[int, int]] = set()
    by_hash: dict[str, list[int]] = {}
    for i, rec in enumerate(records):
        if rec.fast_hash:
            by_hash.setdefault(rec.fast_hash, []).append(i)
    for idxs in by_hash.values():
        if len(idxs) >= 2:
            base = idxs[0]
            for other in idxs[1:]:
                pair = (min(base, other), max(base, other))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    out.append((records[pair[0]], records[pair[1]], 1.0))
    d_blocks, d_idx = _build_band_index(records, "dhash64", 4)
    for i, rec in enumerate(records):
        if cancel is not None and cancel.is_set():
            return out
        if rec.is_monotone:
            continue
        for j in _query_band_index(rec.dhash64, d_blocks, d_idx):
            if j <= i:
                continue
            pair = (i, j)
            if pair in seen_pairs:
                continue
            other = records[j]
            if other.is_monotone:
                continue
            if (rec.dhash64 ^ other.dhash64).bit_count() <= 4 and (rec.phash64 ^ other.phash64).bit_count() <= 4:
                ncc = _shift_tolerant_ncc(rec.vec32, other.vec32, max_shift=1)
                if ncc >= 0.965:
                    seen_pairs.add(pair)
                    out.append((rec, other, float(ncc)))
    return out


def _match_folder_pair(
    recs_a: list[ImageRecord],
    recs_b: list[ImageRecord],
    profile: dict,
    cancel: threading.Event | None,
) -> list[tuple[int, int, float, float, str, bool, bool, bool]]:
    """对两目录执行多索引召回 + 精验 + 全局降序一对一配对。
    返回 [(idx_a, idx_b, sim, ncc, conf, color_diff, aspect_diff, border_diff), ...]。"""
    if not recs_a or not recs_b:
        return []
    # 构建 B 侧索引
    b_by_hash: dict[str, list[int]] = {}
    for j, rb in enumerate(recs_b):
        if rb.fast_hash:
            b_by_hash.setdefault(rb.fast_hash, []).append(j)
    d_blk, d_idx = _build_band_index(recs_b, "dhash64", profile["dhash_thr"])
    p_blk, p_idx = _build_band_index(recs_b, "phash64", profile["phash_thr"])
    c_blk, c_idx = _build_band_index(recs_b, "cdhash64", profile["cdhash_thr"])

    na, nb = len(recs_a), len(recs_b)
    stems_b = [_norm_stem(rb.name) for rb in recs_b]
    edges = []
    for i, ra in enumerate(recs_a):
        if cancel is not None and cancel.is_set():
            return []
        cands: set[int] = set()
        if ra.fast_hash and ra.fast_hash in b_by_hash:
            cands.update(b_by_hash[ra.fast_hash])
        cands.update(_query_band_index(ra.dhash64, d_blk, d_idx))
        cands.update(_query_band_index(ra.phash64, p_blk, p_idx))
        cands.update(_query_band_index(ra.cdhash64, c_blk, c_idx))
        # 自然序近邻补充召回（处理轻度裁切/加水印导致 hash 偏移的情况）
        if na > 1 and nb > 1:
            rel_pos = int(round((i / (na - 1)) * (nb - 1)))
            for j in range(max(0, rel_pos - 3), min(nb, rel_pos + 4)):
                cands.add(j)
        elif nb <= 6:
            cands.update(range(nb))

        stem_a = _norm_stem(ra.name)
        for j in cands:
            rb = recs_b[j]
            ok, sim, ncc, conf, col_d, asp_d, brd_d = _verify_pair(ra, rb, profile)
            if not ok:
                continue
            # 仅用于几乎同分平局（连拍帧/重复构图）的微小消歧权重，上限 0.02
            ord_dist = abs((i / max(1, na - 1)) - (j / max(1, nb - 1))) if (na > 1 and nb > 1) else 0.0
            ord_bonus = max(0.0, 1.0 - ord_dist * 4.0) * 0.012
            name_bonus = _stem_similarity(stem_a, stems_b[j]) * 0.008
            rank_score = sim + min(_SENS_TIE_BONUS_MAX, ord_bonus + name_bonus)
            edges.append((rank_score, i, j, sim, ncc, conf, col_d, asp_d, brd_d))

    edges.sort(key=lambda e: e[0], reverse=True)
    used_a: set[int] = set()
    used_b: set[int] = set()
    matched = []
    for _, i, j, sim, ncc, conf, col_d, asp_d, brd_d in edges:
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        matched.append((i, j, sim, ncc, conf, col_d, asp_d, brd_d))
    return matched


def _select_eval_groups(groups: list[MatchedGroup], mode: str) -> list[MatchedGroup]:
    if mode != "fast_sample" or len(groups) <= _SAMPLE_THRESHOLD:
        return list(groups)
    # 均匀覆盖首、中、尾全集
    step = (len(groups) - 1) / max(1, _SAMPLE_SIZE - 1)
    idxs = sorted({min(len(groups) - 1, int(round(k * step))) for k in range(_SAMPLE_SIZE)})
    return [groups[i] for i in idxs]


def _load_aligned_gray(path: str, target_long: int) -> np.ndarray | None:
    try:
        im, _ = af.load_display_image(Path(path), target_long)
        arr = np.asarray(im)
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY) if arr.ndim == 3 else arr
        h, w = gray.shape[:2]
        long_side = max(h, w)
        if long_side > target_long:
            scale = target_long / float(long_side)
            gray = cv2.resize(
                gray,
                (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        return gray
    except Exception:
        return None


def _count_dup_excess(dups: list[tuple[ImageRecord, ImageRecord, float]]) -> int:
    """统计目录内重复连通分量中的多余副本数（总参与节点数 - 连通分量数）。"""
    if not dups:
        return 0
    parent: dict[str, str] = {}

    def _find(x: str) -> str:
        if x not in parent:
            parent[x] = x
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r1, r2, _ in dups:
        ra, rb = _find(r1.path), _find(r2.path)
        if ra != rb:
            parent[rb] = ra
    roots = {_find(k) for k in parent}
    return max(0, len(parent) - len(roots))


def _evaluate_group_quality(
    group: MatchedGroup,
    cancel: threading.Event | None,
    aligned_gray_cache: dict[str, np.ndarray] | None = None,
) -> None:
    if len(group.members) < 2 or (cancel is not None and cancel.is_set()):
        return
    f_indices = sorted(group.members.keys())
    recs = [group.members[fi] for fi in f_indices]
    min_long = min(max(r.width, r.height) for r in recs)
    ref_long = max(320, min(1200, min_long))
    group.aligned_ref_side = int(ref_long)

    # 并排对齐至同一基准长边，公平对比清晰度（优先复用提取阶段暂存的 <=1200px 内存灰度图）
    aligned_raw: dict[int, tuple[float, float, float, float]] = {}
    aligned_grays: dict[int, np.ndarray] = {}
    for fi, rec in zip(f_indices, recs):
        gray_a = None
        if aligned_gray_cache is not None:
            cached_g = aligned_gray_cache.get(rec.path)
            if cached_g is not None:
                ch, cw = cached_g.shape[:2]
                clong = max(ch, cw)
                if clong > ref_long:
                    sc = ref_long / float(clong)
                    gray_a = cv2.resize(
                        cached_g,
                        (max(16, int(round(cw * sc))), max(16, int(round(ch * sc)))),
                        interpolation=cv2.INTER_AREA,
                    )
                else:
                    gray_a = cached_g
        if gray_a is None:
            gray_a = _load_aligned_gray(rec.path, ref_long)
        if gray_a is None:
            blk_factor = 1.0 / (1.0 + max(0.0, rec.blockiness - 1.12) * 0.45)
            comp = (0.55 * rec.tenengrad + 0.35 * rec.dog_detail * 10.0 + 0.10 * (max(0.0, rec.laplacian_var) ** 0.5)) * blk_factor
            aligned_raw[fi] = (rec.tenengrad, rec.laplacian_var, rec.dog_detail, comp)
            group.aligned_sharpness[fi] = float(comp)
            continue
        aligned_grays[fi] = gray_a
        ten, lap, dog = _sharpness_metrics(gray_a)
        # 温和扣除极端 JPEG 块效应导致的假高频噪声边缘
        blk_factor = 1.0 / (1.0 + max(0.0, rec.blockiness - 1.12) * 0.45)
        comp = (0.55 * ten + 0.35 * dog * 10.0 + 0.10 * (lap ** 0.5)) * blk_factor
        aligned_raw[fi] = (ten, lap, dog, comp)
        group.aligned_sharpness[fi] = float(comp)

    # 假高清放大取证：结合同组高频残差对比、对齐尺度清晰度及结构保真度三重证据（同时覆盖 JPEG 与转存 PNG）
    min_rec = min(recs, key=lambda r: r.pixels)
    min_area = max(1, min_rec.pixels)
    min_fi = min_rec.folder_idx
    min_comp = aligned_raw[min_fi][3] if min_fi in aligned_raw else min_rec.tenengrad
    min_hf = max(0.01, min_rec.hf_residual)
    min_gray = aligned_grays.get(min_fi)
    best_group_hf = max((r.hf_residual for r in recs), default=0.01)
    best_group_comp = max((aligned_raw[fi][3] for fi in f_indices), default=0.01)

    eff_pixels: dict[int, float] = {}
    for fi, rec in zip(f_indices, recs):
        is_upscale = False
        my_comp = aligned_raw[fi][3]
        if rec.pixels >= min_area * 1.45:
            my_gray = aligned_grays.get(fi)
            psnr_close = False
            if min_gray is not None and my_gray is not None:
                th, tw = min(min_gray.shape[0], my_gray.shape[0]), min(min_gray.shape[1], my_gray.shape[1])
                if th >= 32 and tw >= 32:
                    g1 = cv2.resize(min_gray, (tw, th), interpolation=cv2.INTER_AREA).astype(np.float32)
                    g2 = cv2.resize(my_gray, (tw, th), interpolation=cv2.INTER_AREA).astype(np.float32)
                    mse = float(np.mean((g1 - g2) ** 2))
                    psnr = 99.0 if mse < 1e-4 else (20.0 * np.log10(255.0 / (mse ** 0.5)))
                    psnr_close = psnr >= 28.0
            # 证据 A：像素更大，但原生高频残差明显低于同组小图（真实高清不可能高频低于小图 62%）且对齐清晰度不占优
            ev_vs_small = (rec.hf_residual < min_hf * 0.62 and my_comp <= max(0.01, min_comp * 0.96))
            # 证据 B：像素最大/偏大，但相对同组最佳原生高频不足 45% 且对齐清晰度明显落后
            ev_vs_peer = (best_group_hf >= 0.8 and rec.hf_residual < best_group_hf * 0.45 and my_comp <= best_group_comp * 0.93)
            # 证据 C：原图高频绝对值极低（< 0.95）且与小图高度一致（典型双三次/Lanczos 纯插值拉伸）
            ev_absolute = (rec.hf_residual < 0.95 and psnr_close and my_comp <= max(0.01, min_comp * 0.97))
            # 证据 D：经典 2× 轻度插值（比值很低且细节未领先）
            ev_classic = (rec.nativity_ratio < 0.34 and rec.hf_residual < 2.2 and my_comp <= max(0.01, min_comp * 1.02))
            if ev_vs_small or ev_vs_peer or ev_absolute or ev_classic:
                is_upscale = True

        group.upscale_suspect[fi] = is_upscale
        eff_pixels[fi] = float(min_area * 1.02) if is_upscale else float(max(1, rec.pixels))

    max_eff_px = max(eff_pixels.values())
    max_comp = max((aligned_raw[fi][3] for fi in f_indices), default=1.0)
    if max_comp < 1e-4:
        max_comp = 1.0

    for fi, rec in zip(f_indices, recs):
        r_sc = 100.0 * (eff_pixels[fi] / max(1.0, max_eff_px)) ** 0.5
        s_sc = 100.0 * (aligned_raw[fi][3] / max_comp)
        p_sc = _purity_score_of(rec)
        if group.upscale_suspect[fi]:
            # 被证实疑似假放大（哪怕另存为 PNG），不给无损纯净度满分红利
            p_sc = min(p_sc, 68.0)
        t_sc = 0.42 * r_sc + 0.43 * s_sc + 0.15 * p_sc
        group.res_scores[fi] = float(round(r_sc, 2))
        group.sharp_scores[fi] = float(round(s_sc, 2))
        group.purity_scores[fi] = float(round(p_sc, 2))
        group.total_scores[fi] = float(round(t_sc, 2))

    ordered = sorted(group.total_scores.items(), key=lambda kv: kv[1], reverse=True)
    top_score = ordered[0][1]
    second_score = ordered[1][1] if len(ordered) >= 2 else top_score
    margin = round(top_score - second_score, 2)
    group.margin = float(margin)
    if margin < _GROUP_TIE_MARGIN:
        group.is_tie = True
        group.winners = [fi for fi, sc in ordered if top_score - sc < _GROUP_TIE_MARGIN]
    else:
        group.is_tie = False
        group.winners = [ordered[0][0]]
    group.quality_evaluated = True


def _percentiles(vals: list[float]) -> tuple[float, float, float]:
    if not vals:
        return 0.0, 0.0, 0.0
    p10, p50, p90 = np.percentile(np.asarray(vals, dtype=np.float64), [10, 50, 90])
    return float(p10), float(p50), float(p90)


def compare_folders(
    folder_paths: list[str],
    cfg: dict | None = None,
    options: CompareOptions | None = None,
    cache: af.Cache | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    cancel: threading.Event | None = None,
) -> CompareReport:
    """执行多文件夹画质与内容全面对比，返回结构化 CompareReport。"""
    t0 = time.perf_counter()
    opts = options or CompareOptions()
    profile = _SENSITIVITY_PROFILES.get(opts.sensitivity, _SENSITIVITY_PROFILES["standard"])
    clean_paths: list[str] = []
    seen_p: set[str] = set()
    for p in folder_paths:
        norm = af._norm_root(p)
        key = os.path.normcase(norm)
        if key not in seen_p:
            seen_p.add(key)
            clean_paths.append(norm)
    if len(clean_paths) < 2:
        raise ValueError("请至少选择 2 个不同的文件夹进行对比。")
    for p in clean_paths:
        if not Path(p).is_dir():
            raise OSError(f"文件夹不存在或无法访问：{p}")

    def emit(stage: str, done: int, total: int):
        if progress_cb is not None:
            try:
                progress_cb(stage, done, total)
            except Exception:
                pass

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise InterruptedError("对比已取消")

    # 1) 递归收集图片（排除隔离目录）
    emit("正在扫描文件夹图片清单…", 0, len(clean_paths))
    scan_cfg = copy.deepcopy(cfg) if cfg is not None else copy.deepcopy(af.DEFAULT_CONFIG)
    files_by_folder: list[list[Path]] = []
    for fi, fp in enumerate(clean_paths):
        check_cancel()
        paths = af.gather_images([fp], scan_cfg, cancel=cancel)

        def _rel_nat_key(p: Path, _fp: str = fp) -> tuple:
            try:
                rel = str(p.relative_to(_fp))
            except ValueError:
                rel = p.name
            return _natural_key(rel)

        paths.sort(key=_rel_nat_key)
        files_by_folder.append(paths)
        emit("正在扫描文件夹图片清单…", fi + 1, len(clean_paths))

    total_imgs = sum(len(lst) for lst in files_by_folder)
    # 批量收集文件 stat 并预读独立对比特征缓存（不读写主扫描 hashes 表）
    stat_map: dict[str, tuple[int, float]] = {}
    cached_features: dict[str, bytes] = {}
    if total_imgs > 0:
        infos = []
        for lst in files_by_folder:
            for p in lst:
                try:
                    st = p.stat()
                    pair_st = (int(st.st_size), float(st.st_mtime))
                    p_str = str(p)
                    stat_map[p_str] = pair_st
                    infos.append((p_str, pair_st[0], pair_st[1]))
                except OSError:
                    continue
        if cache is not None and infos and hasattr(cache, "get_compare_features_batch"):
            try:
                cached_features = cache.get_compare_features_batch(infos, COMPARE_FEATURE_VERSION)
            except Exception:
                cached_features = {}

    # 2) 多线程提取特征与画质指纹
    workers = max(1, min(int(opts.workers or 4), os.cpu_count() or 4, 8))
    records_by_folder: list[list[ImageRecord]] = [[] for _ in clean_paths]
    corrupt_by_folder: dict[int, list[ImageRecord]] = {i: [] for i in range(len(clean_paths))}
    valid_by_folder: list[list[ImageRecord]] = [[] for _ in clean_paths]
    new_features: list[tuple[str, int, float, int, bytes]] = []
    feat_lock = threading.Lock()
    keep_aligned_gray = (total_imgs <= 240)
    aligned_gray_cache: dict[str, np.ndarray] = {}
    gray_cache_lock = threading.Lock()
    done_cnt = 0

    emit("正在提取视觉指纹与画质特征…", 0, max(1, total_imgs))
    tasks = []
    for fi, lst in enumerate(files_by_folder):
        root_p = Path(clean_paths[fi])
        for ord_i, p in enumerate(lst):
            tasks.append((fi, ord_i, p, root_p))

    def _run_extract(job):
        fi, ord_i, p, root_p = job
        if cancel is not None and cancel.is_set():
            return None
        p_str = str(p)
        st_pair = stat_map.get(p_str)
        cf_blob = cached_features.get(p_str)
        if cf_blob is not None and st_pair is not None:
            try:
                rel = str(p.relative_to(root_p)).replace("\\", "/")
            except ValueError:
                rel = p.name
            rec = ImageRecord(path=p_str, folder_idx=fi, rel_path=rel, name=p.name, order_idx=ord_i, file_size=st_pair[0])
            ok, _ = _deserialize_record_features(cf_blob, rec, scan_cfg, opts)
            if ok:
                return rec
        rec, g1200, payload = _extract_image_record_ex(
            p, fi, root_p, scan_cfg, opts,
            file_stat=st_pair,
            keep_aligned_gray=keep_aligned_gray,
        )
        rec.order_idx = ord_i
        if g1200 is not None and not rec.corrupt:
            with gray_cache_lock:
                aligned_gray_cache[p_str] = g1200
        if cache is not None and not rec.corrupt and payload is not None and st_pair is not None:
            with feat_lock:
                new_features.append((p_str, st_pair[0], st_pair[1], COMPARE_FEATURE_VERSION, payload))
        return rec

    with af._limit_cv2_threads(workers >= 2):
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_extract, t) for t in tasks]
            for fut in as_completed(futs):
                check_cancel()
                rec = fut.result()
                done_cnt += 1
                if done_cnt % 4 == 0 or done_cnt == total_imgs:
                    emit("正在提取视觉指纹与画质特征…", done_cnt, max(1, total_imgs))
                if rec is None:
                    continue
                records_by_folder[rec.folder_idx].append(rec)
                if rec.corrupt:
                    corrupt_by_folder[rec.folder_idx].append(rec)
                else:
                    valid_by_folder[rec.folder_idx].append(rec)

    if cache is not None and new_features and hasattr(cache, "put_compare_features_batch"):
        try:
            cache.put_compare_features_batch(new_features)
            cache.commit()
        except Exception:
            pass

    for fi in range(len(clean_paths)):
        valid_by_folder[fi].sort(key=lambda r: r.order_idx)
        for idx_o, rec in enumerate(valid_by_folder[fi]):
            rec.order_idx = idx_o

    # 3) 目录内重复检测 & 跨目录精准匹配（多于 2 个目录时并行执行跨目录配对）
    emit("正在进行跨目录内容精准匹配…", 0, max(1, len(clean_paths)))
    internal_dups: dict[int, list[tuple[ImageRecord, ImageRecord, float]]] = {}
    for fi in range(len(clean_paths)):
        check_cancel()
        internal_dups[fi] = _detect_internal_dups(valid_by_folder[fi], cancel)

    num_f = len(clean_paths)
    pairwise_overlap: dict[tuple[int, int], float] = {}
    all_edges = []
    pairs = [(i, j) for i in range(num_f) for j in range(i + 1, num_f)]

    def _record_pair_result(i: int, j: int, matched_ij):
        eff_i = max(1, len(valid_by_folder[i]) - _count_dup_excess(internal_dups[i]))
        eff_j = max(1, len(valid_by_folder[j]) - _count_dup_excess(internal_dups[j]))
        ov = (2.0 * len(matched_ij)) / (eff_i + eff_j) if (valid_by_folder[i] or valid_by_folder[j]) else 0.0
        pairwise_overlap[(i, j)] = float(min(1.0, ov))
        for ia, jb, sim, ncc, conf, col_d, asp_d, brd_d in matched_ij:
            all_edges.append((sim, i, ia, j, jb, ncc, conf, col_d, asp_d, brd_d))

    if len(pairs) >= 2:
        pair_workers = min(workers, len(pairs))
        with ThreadPoolExecutor(max_workers=pair_workers) as ex:
            fut_map = {
                ex.submit(_match_folder_pair, valid_by_folder[i], valid_by_folder[j], profile, cancel): (i, j)
                for i, j in pairs
            }
            done_p = 0
            for fut in as_completed(fut_map):
                check_cancel()
                i, j = fut_map[fut]
                _record_pair_result(i, j, fut.result())
                done_p += 1
                emit("正在进行跨目录内容精准匹配…", done_p, max(1, len(pairs)))
    else:
        for pi, (i, j) in enumerate(pairs):
            check_cancel()
            matched_ij = _match_folder_pair(valid_by_folder[i], valid_by_folder[j], profile, cancel)
            _record_pair_result(i, j, matched_ij)
            emit("正在进行跨目录内容精准匹配…", pi + 1, max(1, len(pairs)))

    # 带单目录互斥约束的并查集聚合：绝不把同一目录的两张不同图并进同一组
    all_edges.sort(key=lambda e: e[0], reverse=True)
    parent: dict[tuple[int, int], tuple[int, int]] = {}
    comp_folders: dict[tuple[int, int], set[int]] = {}
    comp_stats: dict[tuple[int, int], list[tuple]] = {}

    def _find(x):
        if x not in parent:
            parent[x] = x
            comp_folders[x] = {x[0]}
            comp_stats[x] = []
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for sim, fi, ia, fj, jb, ncc, conf, col_d, asp_d, brd_d in all_edges:
        ra = _find((fi, ia))
        rb = _find((fj, jb))
        if ra == rb:
            comp_stats[ra].append((sim, ncc, conf, col_d, asp_d, brd_d))
            continue
        if comp_folders[ra] & comp_folders[rb]:
            continue  # 互斥约束：禁止同一组出现两个来自相同文件夹的成员
        if len(comp_folders[ra]) < len(comp_folders[rb]):
            ra, rb = rb, ra
        parent[rb] = ra
        comp_folders[ra].update(comp_folders[rb])
        comp_stats[ra].extend(comp_stats[rb])
        comp_stats[ra].append((sim, ncc, conf, col_d, asp_d, brd_d))
        comp_folders.pop(rb, None)
        comp_stats.pop(rb, None)

    comp_members: dict[tuple[int, int], dict[int, ImageRecord]] = {}
    for fi in range(num_f):
        for idx_r, rec in enumerate(valid_by_folder[fi]):
            root_k = _find((fi, idx_r))
            comp_members.setdefault(root_k, {})[fi] = rec

    matched_groups: list[MatchedGroup] = []
    unique_by_folder: dict[int, list[ImageRecord]] = {i: [] for i in range(num_f)}
    for root_k, members in comp_members.items():
        if len(members) >= 2:
            stats = comp_stats.get(root_k, [])
            avg_sim = float(np.mean([s[0] for s in stats])) if stats else 1.0
            min_ncc = float(min([s[1] for s in stats])) if stats else 1.0
            confs = {s[2] for s in stats}
            if confs == {"exact"}:
                g_conf = "exact"
            elif "medium" in confs:
                g_conf = "medium"
            else:
                g_conf = "high"
            mg = MatchedGroup(
                group_id=0,
                members=members,
                confidence=g_conf,
                avg_sim=round(avg_sim, 4),
                min_ncc=round(min_ncc, 4),
                color_diff=any(s[3] for s in stats),
                aspect_diff=any(s[4] for s in stats),
                border_diff=any(s[5] for s in stats),
            )
            matched_groups.append(mg)
        else:
            fi_only, rec_only = next(iter(members.items()))
            unique_by_folder[fi_only].append(rec_only)

    # 按组内最小目录的顺序号稳定排序
    matched_groups.sort(key=lambda g: (min(g.members.keys()), g.members[min(g.members.keys())].order_idx))
    for gi, mg in enumerate(matched_groups, start=1):
        mg.group_id = gi

    # 4) 组内同尺度对齐画质精算 + 假高清取证
    eval_groups = _select_eval_groups(matched_groups, opts.quality_mode)
    emit("正在进行同组对齐画质精算与假放大检测…", 0, max(1, len(eval_groups)))
    try:
        if eval_groups:
            done_g = 0
            with af._limit_cv2_threads(workers >= 2):
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_evaluate_group_quality, mg, cancel, aligned_gray_cache) for mg in eval_groups]
                    for fut in as_completed(futs):
                        check_cancel()
                        fut.result()
                        done_g += 1
                        if done_g % 4 == 0 or done_g == len(eval_groups):
                            emit("正在进行同组对齐画质精算与假放大检测…", done_g, max(1, len(eval_groups)))
    finally:
        aligned_gray_cache.clear()

    # 5) 汇总每个文件夹全维度统计与得分
    union_content = len(matched_groups) + sum(len(u) for u in unique_by_folder.values())
    summaries: list[FolderSummary] = []
    # 当无共有组时用于自身横向归一化的基准
    max_self_mp = max((float(np.median([r.pixels for r in lst])) for lst in valid_by_folder if lst), default=1.0)
    max_self_sharp = max((float(np.median([r.tenengrad for r in lst])) for lst in valid_by_folder if lst), default=1.0)

    for fi, fp in enumerate(clean_paths):
        v_recs = valid_by_folder[fi]
        c_recs = corrupt_by_folder[fi]
        u_recs = unique_by_folder[fi]
        all_sizes = [r.file_size for r in v_recs + c_recs]
        fmt_counter = Counter(r.fmt or "未知" for r in v_recs)
        mps = [r.pixels / 1_000_000.0 for r in v_recs]
        shps = [r.tenengrad for r in v_recs]
        blks = [r.blockiness for r in v_recs]
        p10_mp, med_mp, p90_mp = _percentiles(mps)
        p10_sh, med_sh, p90_sh = _percentiles(shps)
        _, med_blk, _ = _percentiles(blks)

        res_list, shp_list, pur_list = [], [], []
        wins = ties = losses = upscale_cnt = matched_cnt = 0
        for mg in matched_groups:
            if fi in mg.members:
                matched_cnt += 1
                if mg.quality_evaluated and fi in mg.total_scores:
                    res_list.append(mg.res_scores[fi])
                    shp_list.append(mg.sharp_scores[fi])
                    pur_list.append(mg.purity_scores[fi])
                    if mg.upscale_suspect.get(fi, False):
                        upscale_cnt += 1
                    if mg.is_tie and fi in mg.winners:
                        ties += 1
                    elif fi in mg.winners:
                        wins += 1
                    else:
                        losses += 1
        eval_cnt = len(res_list)
        if eval_cnt > 0:
            s_res = float(np.mean(res_list)) * 0.30
            s_shp = float(np.mean(shp_list)) * 0.35
            s_pur = float(np.mean(pur_list)) * 0.15
        elif v_recs:
            s_res = (float(np.median([r.pixels for r in v_recs])) / max(1.0, max_self_mp)) ** 0.5 * 30.0
            s_shp = (float(np.median([r.tenengrad for r in v_recs])) / max(1e-4, max_self_sharp)) * 35.0
            s_pur = float(np.mean([_purity_score_of(r) for r in v_recs])) * 0.15
        else:
            s_res = s_shp = s_pur = 0.0

        # 内容覆盖度：扣除疑似广告与内部重复后的相对唯一覆盖率
        dup_cnt = len(internal_dups[fi])
        ad_cnt = sum(1 for r in v_recs if r.ad_flag)
        uniq_non_ad = sum(1 for r in u_recs if not r.ad_flag)
        coverage = ((matched_cnt + uniq_non_ad) / max(1, union_content)) if union_content > 0 else 0.0
        cov_score = min(14.0, coverage * 14.0)
        health_score = max(0.0, 6.0 - min(4.0, len(c_recs) * 1.5) - min(3.0, ad_cnt * 0.5))
        s_comp = cov_score + health_score
        total_sc = round(max(0.0, min(100.0, s_res + s_shp + s_pur + s_comp)), 1)

        summaries.append(FolderSummary(
            folder_idx=fi,
            path=fp,
            name=Path(fp).name or fp,
            total_files=len(v_recs) + len(c_recs),
            valid_count=len(v_recs),
            corrupt_count=len(c_recs),
            internal_dup_pairs=dup_cnt,
            ad_count=ad_cnt,
            total_bytes=sum(all_sizes),
            avg_bytes=float(np.mean(all_sizes)) if all_sizes else 0.0,
            median_bytes=float(np.median(all_sizes)) if all_sizes else 0.0,
            format_counts=dict(fmt_counter.most_common()),
            avg_width=float(np.mean([r.width for r in v_recs])) if v_recs else 0.0,
            avg_height=float(np.mean([r.height for r in v_recs])) if v_recs else 0.0,
            median_width=int(round(np.median([r.width for r in v_recs]))) if v_recs else 0,
            median_height=int(round(np.median([r.height for r in v_recs]))) if v_recs else 0,
            p10_megapixels=round(p10_mp, 2),
            median_megapixels=round(med_mp, 2),
            p90_megapixels=round(p90_mp, 2),
            sharpness_p10=round(p10_sh, 1),
            sharpness_median=round(med_sh, 1),
            sharpness_p90=round(p90_sh, 1),
            blockiness_mean=round(float(np.mean(blks)), 3) if blks else 1.0,
            blockiness_median=round(med_blk, 3),
            upscale_count=upscale_cnt,
            matched_count=matched_cnt,
            evaluated_count=eval_cnt,
            wins=wins,
            ties=ties,
            losses=losses,
            win_rate=round((wins / eval_cnt) * 100.0, 1) if eval_cnt else 0.0,
            unique_count=len(u_recs),
            unique_non_ad_count=uniq_non_ad,
            coverage_ratio=round(min(1.0, coverage), 4),
            score_resolution=round(s_res, 1),
            score_sharpness=round(s_shp, 1),
            score_purity=round(s_pur, 1),
            score_completeness=round(s_comp, 1),
            total_score=total_sc,
        ))

    # 排序并确定排名
    ranked = sorted(summaries, key=lambda s: (s.total_score, s.win_rate, s.median_megapixels, -s.corrupt_count), reverse=True)
    for rank_i, s in enumerate(ranked, start=1):
        s.rank = rank_i
    best = ranked[0]
    overall_overlap = float(np.mean(list(pairwise_overlap.values()))) if pairwise_overlap else 0.0

    # 6) 严谨风险预警与推荐决策
    warnings: list[dict] = []
    if overall_overlap < 0.30 or not matched_groups:
        conf_level = "low"
        recommended = [s.folder_idx for s in summaries]  # 低重合度绝不自动单选淘汰！
        warnings.append({
            "level": "danger",
            "code": "low_overlap",
            "title": "内容重合度过低，可能不是同一套图集",
            "detail": f"平均内容重合度仅 {overall_overlap * 100:.1f}%（共有 {len(matched_groups)} 组同画面）。为防误删，已默认全部勾选保留，请先人工核对。",
        })
    elif overall_overlap < 0.70:
        conf_level = "medium"
        recommended = [best.folder_idx]
        warnings.append({
            "level": "warn",
            "code": "medium_overlap",
            "title": "内容部分重合，可能存在较大缺页或版本差异",
            "detail": f"平均内容重合度为 {overall_overlap * 100:.1f}%。处置前请重点检查「独有/异常图」页签。",
        })
    else:
        conf_level = "high"
        recommended = [best.folder_idx]

    # 若高/中置信度，检查推荐目录是否缺失其它目录的非广告独有图
    missing_from_best = sum(
        s.unique_non_ad_count for s in summaries if s.folder_idx != best.folder_idx
    )
    if conf_level != "low" and missing_from_best > 0:
        warnings.append({
            "level": "warn",
            "code": "missing_pages",
            "title": f"推荐保留的「{best.name}」可能缺少 {missing_from_best} 张独有图片",
            "detail": "其他文件夹存在未匹配到的非疑似广告图（可能为特典/缺页/重绘页）。建议先在「独有/异常图」页签补全复制后再处置旧目录。",
        })

    # 检查分数接近
    if conf_level != "low" and len(ranked) >= 2 and abs(ranked[0].total_score - ranked[1].total_score) < 3.0:
        warnings.append({
            "level": "info",
            "code": "close_call",
            "title": "前两名画质综合分非常接近",
            "detail": f"「{ranked[0].name}」（{ranked[0].total_score} 分）与「{ranked[1].name}」（{ranked[1].total_score} 分）差距不足 3 分，建议在「逐图画质 PK」抽看细节后决定。",
        })

    # 检查假放大
    for s in summaries:
        if s.upscale_count > 0:
            s.tags.append(f"疑似假放大 {s.upscale_count} 张")
            warnings.append({
                "level": "warn",
                "code": "upscale_suspect",
                "title": f"「{s.name}」检出 {s.upscale_count} 张疑似低清拉伸放大图",
                "detail": "其分辨率显著高于参照图，但原生高频细节不足，有效分辨率已按参照基准折算，未虚高加分。",
            })

    # 检查局部画质倒挂（落败目录在部分图组领先推荐目录 >= 8 分）
    if conf_level != "low":
        reversals = 0
        for mg in eval_groups:
            if not mg.quality_evaluated or best.folder_idx not in mg.total_scores:
                continue
            b_sc = mg.total_scores[best.folder_idx]
            for fi, sc in mg.total_scores.items():
                if fi != best.folder_idx and sc - b_sc >= 8.0:
                    reversals += 1
                    break
        if reversals > 0:
            warnings.append({
                "level": "info",
                "code": "quality_reversal",
                "title": f"存在 {reversals} 组局部画质倒挂",
                "detail": f"其余文件夹在 {reversals} 组同内容画面中得分高于推荐目录 ≥8 分，可在「逐图画质 PK」筛选“推荐目录未胜出”查看。",
            })

    # 色差 / 画幅 / 边框 / 损坏 / 内重复 / 广告污染提示
    col_diff_n = sum(1 for mg in matched_groups if mg.color_diff)
    if col_diff_n > 0:
        warnings.append({
            "level": "warn",
            "code": "color_diff",
            "title": f"发现 {col_diff_n} 组存在明显色彩/黑白差异",
            "detail": "可能混入了彩色版与黑白版，或经过滤镜调色处理，请注意按个人偏好保留。",
        })
    asp_diff_n = sum(1 for mg in matched_groups if mg.aspect_diff or mg.border_diff)
    if asp_diff_n > 0:
        warnings.append({
            "level": "info",
            "code": "aspect_border_diff",
            "title": f"发现 {asp_diff_n} 组存在画幅裁切或留白边框差异",
            "detail": "已通过中心裁切特征与位移对齐完成匹配，建议抽看裁剪边缘是否完整。",
        })
    for s in summaries:
        if s.corrupt_count > 0:
            s.tags.append(f"损坏 {s.corrupt_count} 张")
            warnings.append({
                "level": "warn",
                "code": "corrupt_files",
                "title": f"「{s.name}」包含 {s.corrupt_count} 张无法解码的损坏图片",
                "detail": "损坏文件已在综合评分中扣分，可在「独有/异常图」页签核查。",
            })
        if s.internal_dup_pairs > 0:
            s.tags.append(f"内重复 {s.internal_dup_pairs} 对")
            warnings.append({
                "level": "info",
                "code": "internal_duplicates",
                "title": f"「{s.name}」内部存在 {s.internal_dup_pairs} 对高度重复图片",
                "detail": "重复图可能无谓占用空间。",
            })
        if s.ad_count > 0:
            s.tags.append(f"疑似广告 {s.ad_count} 张")
            warnings.append({
                "level": "info",
                "code": "ad_pollution",
                "title": f"「{s.name}」检出 {s.ad_count} 张疑似广告/低清贴片",
                "detail": "统计基于文件名规则、尺寸比例" + ("及二维码链接" if opts.check_qr_in_ads else "") + "。",
            })
        if s.unique_non_ad_count > 0:
            s.tags.append(f"独有 {s.unique_non_ad_count} 张")

    if len(eval_groups) < len(matched_groups):
        warnings.append({
            "level": "info",
            "code": "sampled_mode",
            "title": f"当前采用快速均匀抽样评估（{len(eval_groups)} / {len(matched_groups)} 组）",
            "detail": "已均匀覆盖首/中/尾画面；如需逐张百分百精算，请切换为「全量精算」重新对比。",
        })

    if conf_level == "low":
        headline = f"⚠ 内容重合度仅 {overall_overlap * 100:.1f}% —— 请勿直接淘汰任意文件夹"
        detail = f"所选 {num_f} 个文件夹仅匹配到 {len(matched_groups)} 组同内容画面，可能属于不同图集；综合分最高的「{best.name}」（{best.total_score} 分）仅供参考。"
    else:
        best.tags.insert(0, "推荐保留")
        headline = f"推荐保留：{best.name}（综合 {best.total_score} 分 · 置信度{'高' if conf_level == 'high' else '中'}）"
        runner = ranked[1]
        px_ratio = (best.median_megapixels / max(0.01, runner.median_megapixels)) if runner.median_megapixels > 0 else 1.0
        reclaim_mb = sum(s.total_bytes for s in summaries if s.folder_idx != best.folder_idx) / 1048576.0
        detail = (
            f"平均内容重合度 {overall_overlap * 100:.1f}%，共有 {len(matched_groups)} 组同内容画面（已精算 {len(eval_groups)} 组）。"
            f"「{best.name}」逐图胜率 {best.win_rate:.1f}%（胜 {best.wins} / 平 {best.ties} / 负 {best.losses}），"
            f"中位像素为「{runner.name}」的 {px_ratio:.2f}×，处置其余 {num_f - 1} 个文件夹预计释放 {reclaim_mb:.1f} MB。"
        )

    duration = round(time.perf_counter() - t0, 2)
    scoring_formula = (
        "综合分（100）= 有效分辨率 30%（同组对比，假放大按参照基准折算）+ 同图清晰度 35%"
        "（同组对齐尺度 Tenengrad/DoG/Laplacian 并抑制块效应伪锐度）+ 压缩纯净度 15%"
        "（JPEG 8×8 块效应、格式无损度与 BPP）+ 完整度与健康度 20%"
        "（扣除疑似广告后的覆盖率 14 分 + 损坏/广告健康分 6 分）。"
    )
    emit("对比完成", 1, 1)
    return CompareReport(
        created_at=time.strftime("%F %T"),
        options=opts,
        duration_sec=duration,
        folders=summaries,
        matched_groups=matched_groups,
        unique_by_folder=unique_by_folder,
        corrupt_by_folder=corrupt_by_folder,
        internal_dups=internal_dups,
        pairwise_overlap=pairwise_overlap,
        overall_overlap=round(overall_overlap, 4),
        union_content_count=union_content,
        evaluated_group_count=len(eval_groups),
        confidence_level=conf_level,
        recommended_indices=recommended,
        summary_headline=headline,
        summary_detail=detail,
        warnings=warnings,
        scoring_formula=scoring_formula,
    )


def _fmt_mb(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1048576:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / 1048576:.2f} MB"


def _md_cell(val) -> str:
    return str(val).replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def export_report_markdown(report: CompareReport, out_path: Path) -> None:
    lines = [
        "# 文件夹画质与内容对比报告",
        "",
        f"- **生成时间**：{report.created_at}",
        f"- **分析耗时**：{report.duration_sec:.2f}s",
        f"- **匹配精度**：{_SENSITIVITY_PROFILES.get(report.options.sensitivity, {}).get('label', report.options.sensitivity)}",
        f"- **画质评估模式**：{'全量精算' if report.options.quality_mode == 'full' else '超大集均匀抽样'}（已评估 {report.evaluated_group_count} / {len(report.matched_groups)} 组共有画面）",
        f"- **平均内容重合度**：{report.overall_overlap * 100:.1f}%（置信度：{report.confidence_level.upper()}）",
        "",
        "## 对比结论",
        "",
        f"**{report.summary_headline}**",
        "",
        report.summary_detail,
        "",
    ]
    if report.warnings:
        lines += ["## 风险与核查提醒", ""]
        for w in report.warnings:
            icon = {"danger": "🛑", "warn": "⚠️", "info": "ℹ️"}.get(w["level"], "•")
            lines.append(f"- {icon} **{w['title']}**：{w['detail']}")
        lines.append("")

    lines += [
        "## 文件夹综合指标对比",
        "",
        "| 排名 | 文件夹 | 综合分 | 分辨率(30) | 清晰度(35) | 纯净度(15) | 完整健康(20) | 有效/损坏 | 总体积 | 中位分辨率 | 胜/平/负(胜率) | 独有非广告 | 假放大 | 疑似广告 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- | --- | ---: | ---: | ---: |",
    ]
    for s in sorted(report.folders, key=lambda x: x.rank):
        lines.append(
            f"| #{s.rank} | {_md_cell(s.name)} | **{s.total_score}** | {s.score_resolution} | {s.score_sharpness} | "
            f"{s.score_purity} | {s.score_completeness} | {s.valid_count}/{s.corrupt_count} | {_fmt_mb(s.total_bytes)} | "
            f"{s.median_width}×{s.median_height} | {s.wins}/{s.ties}/{s.losses} ({s.win_rate:.1f}%) | "
            f"{s.unique_non_ad_count} | {s.upscale_count} | {s.ad_count} |"
        )
    lines += ["", "## 文件夹完整路径", ""]
    for s in report.folders:
        lines.append(f"- **#{s.rank} {_md_cell(s.name)}**：`{s.path}`")
    lines += ["", "## 评分口径说明", "", report.scoring_formula, ""]

    # 仅列前 50 组差异最大的样本，避免报告过度冗长
    diff_groups = sorted(
        [mg for mg in report.matched_groups if mg.quality_evaluated],
        key=lambda g: g.margin,
        reverse=True,
    )[:50]
    if diff_groups:
        lines += ["## 差异最大的共有画面（Top 50）", "", "| 组号 | 置信度 | 相似度 | 胜出 | 分差 | 成员详情 |", "| ---: | --- | ---: | --- | ---: | --- |"]
        name_map = {s.folder_idx: s.name for s in report.folders}
        for mg in diff_groups:
            win_str = "平局" if mg.is_tie else "、".join(_md_cell(name_map[fi]) for fi in mg.winners)
            detail_parts = []
            for fi in sorted(mg.members):
                r = mg.members[fi]
                flag = "[疑似假放大]" if mg.upscale_suspect.get(fi) else ""
                detail_parts.append(f"{_md_cell(name_map[fi])}:{r.width}×{r.height}/{_fmt_mb(r.file_size)}/{mg.total_scores.get(fi, 0):.1f}分{flag}")
            lines.append(f"| #{mg.group_id} | {mg.confidence} | {mg.avg_sim * 100:.1f}% | {win_str} | {mg.margin:.1f} | {'；'.join(detail_parts)} |")
        lines.append("")

    af._write_text_atomic(Path(out_path), "\n".join(lines))


def export_report_html(report: CompareReport, out_path: Path) -> None:
    esc = html.escape
    ranked = sorted(report.folders, key=lambda x: x.rank)
    conf_label = {"high": "高置信度", "medium": "中等置信度", "low": "低置信度（请谨慎）"}.get(report.confidence_level, report.confidence_level)
    conf_col = {"high": "#1E8454", "medium": "#AD6B10", "low": "#C9342C"}.get(report.confidence_level, "#5A554E")

    warn_html = ""
    if report.warnings:
        items = []
        for w in report.warnings:
            col = {"danger": "#C9342C", "warn": "#AD6B10", "info": "#2563B8"}.get(w["level"], "#5A554E")
            bg = {"danger": "rgba(201,52,44,.08)", "warn": "rgba(173,107,16,.08)", "info": "rgba(37,99,184,.08)"}.get(w["level"], "#f4f2ee")
            items.append(
                f'<div class="warn" style="border-left:4px solid {col};background:{bg}">'
                f'<strong>{esc(w["title"])}</strong><div class="muted">{esc(w["detail"])}</div></div>'
            )
        warn_html = "<h2>风险与核查提醒</h2>" + "".join(items)

    rows_html = []
    for s in ranked:
        badge = " 🏆" if (s.rank == 1 and report.confidence_level != "low") else ""
        tags = "".join(f'<span class="tag">{esc(t)}</span>' for t in s.tags)
        rows_html.append(
            f"<tr><td>#{s.rank}{badge}</td><td><strong>{esc(s.name)}</strong><div class='path'>{esc(s.path)}</div></td>"
            f"<td><strong>{s.total_score}</strong></td><td>{s.score_resolution} / {s.score_sharpness} / {s.score_purity} / {s.score_completeness}</td>"
            f"<td>{s.valid_count}（坏 {s.corrupt_count}）</td><td>{_fmt_mb(s.total_bytes)}</td>"
            f"<td>{s.median_width}×{s.median_height}</td><td>{s.wins}/{s.ties}/{s.losses}（{s.win_rate:.1f}%）</td>"
            f"<td>{s.unique_non_ad_count}</td><td>{s.upscale_count}</td><td>{s.ad_count}</td><td>{tags}</td></tr>"
        )

    diff_groups = sorted(
        [mg for mg in report.matched_groups if mg.quality_evaluated],
        key=lambda g: g.margin,
        reverse=True,
    )[:50]
    name_map = {s.folder_idx: s.name for s in report.folders}
    group_rows = []
    for mg in diff_groups:
        win_str = "平局" if mg.is_tie else "、".join(name_map[fi] for fi in mg.winners)
        parts = []
        for fi in sorted(mg.members):
            r = mg.members[fi]
            up = " <em>(疑似假放大)</em>" if mg.upscale_suspect.get(fi) else ""
            parts.append(f"{esc(name_map[fi])}: {r.width}×{r.height} · {_fmt_mb(r.file_size)} · {mg.total_scores.get(fi, 0):.1f}分{up}")
        flags = []
        if mg.color_diff:
            flags.append("色差")
        if mg.aspect_diff:
            flags.append("画幅差")
        if mg.border_diff:
            flags.append("留白差")
        group_rows.append(
            f"<tr><td>#{mg.group_id}</td><td>{esc(mg.confidence)}</td><td>{mg.avg_sim * 100:.1f}%</td>"
            f"<td>{esc(win_str)}</td><td>{mg.margin:.1f}</td><td>{' / '.join(flags) or '—'}</td>"
            f"<td>{'<br>'.join(parts)}</td></tr>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>文件夹画质与内容对比报告 · {esc(report.created_at)}</title>
<style>
body{{font-family:"Microsoft YaHei UI",system-ui,sans-serif;background:#f6f4f0;color:#1d1b18;margin:0;padding:28px;line-height:1.6}}
.wrap{{max-width:1240px;margin:0 auto}}
.card{{background:#fff;border:1px solid rgba(28,24,20,.10);border-radius:14px;padding:20px 24px;margin-bottom:16px;box-shadow:0 4px 16px rgba(24,18,12,.04)}}
h1{{margin:0 0 6px;font-size:22px}}h2{{margin:20px 0 10px;font-size:16px}}
.meta{{color:#5a554e;font-size:13px}}.pill{{display:inline-block;padding:2px 10px;border-radius:12px;font-size:12px;font-weight:600;color:{conf_col};border:1px solid {conf_col};margin-left:8px}}
.warn{{padding:10px 14px;border-radius:8px;margin-bottom:8px;font-size:13px}}.muted{{color:#5a554e;font-size:12px}}
table{{width:100%;border-collapse:collapse;font-size:13px;background:#fff;border-radius:12px;overflow:hidden;border:1px solid rgba(28,24,20,.10)}}
th,td{{padding:9px 10px;border-bottom:1px solid rgba(28,24,20,.07);text-align:left;vertical-align:top}}
th{{background:#f1efea;color:#5a554e;font-weight:600;white-space:nowrap}}
.path{{color:#837c73;font-size:11px;word-break:break-all;margin-top:2px}}
.tag{{display:inline-block;background:#ece8e1;color:#1d1b18;border-radius:6px;padding:1px 6px;font-size:11px;margin:1px 3px 1px 0}}
</style></head><body><div class="wrap">
<div class="card">
<h1>文件夹画质与内容对比报告 <span class="pill">{esc(conf_label)} · 重合度 {report.overall_overlap * 100:.1f}%</span></h1>
<div class="meta">生成时间：{esc(report.created_at)} · 耗时：{report.duration_sec:.2f}s · 精度：{_SENSITIVITY_PROFILES.get(report.options.sensitivity, {}).get('label', report.options.sensitivity)} · 已评估：{report.evaluated_group_count} / {len(report.matched_groups)} 组共有画面</div>
<h2 style="margin-top:14px;color:{conf_col}">{esc(report.summary_headline)}</h2>
<p style="margin:6px 0 0">{esc(report.summary_detail)}</p>
</div>
{warn_html}
<h2>文件夹综合对比</h2>
<div style="overflow-x:auto"><table><thead><tr>
<th>排名</th><th>文件夹</th><th>综合分</th><th>分项(分/清/纯/完)</th><th>有效图</th><th>总体积</th><th>中位分辨率</th><th>胜/平/负(胜率)</th><th>独有</th><th>假放大</th><th>广告</th><th>标注</th>
</tr></thead><tbody>{''.join(rows_html)}</tbody></table></div>
<div class="card" style="margin-top:16px"><strong>评分口径说明：</strong><span class="muted">{esc(report.scoring_formula)}</span></div>
{('<h2>差异最大的共有画面（Top 50）</h2><div style="overflow-x:auto"><table><thead><tr><th>组号</th><th>置信度</th><th>相似度</th><th>胜出</th><th>分差</th><th>差异</th><th>成员详情</th></tr></thead><tbody>' + ''.join(group_rows) + '</tbody></table></div>') if group_rows else ''}
</div></body></html>"""
    af._write_text_atomic(Path(out_path), doc)


def _csv_safe(val) -> str:
    s = str(val).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return ("'" + s) if s.lstrip(" \t").startswith(("=", "+", "-", "@")) else s


def export_report_csv(report: CompareReport, out_path: Path) -> None:
    name_map = {s.folder_idx: s.name for s in report.folders}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["类型", "组号/排名", "文件夹", "文件名/路径", "宽度", "高度", "体积(Bytes)", "格式", "综合分", "清晰度分", "纯净度分", "块效应", "疑似假放大", "疑似广告", "备注"])
    for s in sorted(report.folders, key=lambda x: x.rank):
        w.writerow([
            "文件夹汇总", f"#{s.rank}", _csv_safe(s.name), _csv_safe(s.path),
            s.median_width, s.median_height, s.total_bytes,
            _csv_safe("/".join(f"{k}:{v}" for k, v in s.format_counts.items())),
            s.total_score, s.score_sharpness, s.score_purity, s.blockiness_median,
            s.upscale_count, s.ad_count, _csv_safe("; ".join(s.tags)),
        ])
    for mg in report.matched_groups:
        win_str = "平局" if mg.is_tie else "、".join(name_map[fi] for fi in mg.winners)
        for fi in sorted(mg.members):
            r = mg.members[fi]
            w.writerow([
                "共有组明细", f"#{mg.group_id}", _csv_safe(name_map[fi]), _csv_safe(r.path),
                r.width, r.height, r.file_size, r.fmt,
                mg.total_scores.get(fi, ""), mg.sharp_scores.get(fi, ""), mg.purity_scores.get(fi, ""),
                round(r.blockiness, 3), "是" if mg.upscale_suspect.get(fi) else "否",
                "是" if r.ad_flag else "否",
                _csv_safe(f"置信度:{mg.confidence} 相似度:{mg.avg_sim:.3f} 胜出:{win_str}"),
            ])
    for fi, recs in report.unique_by_folder.items():
        for r in recs:
            w.writerow([
                "独有图片", "", _csv_safe(name_map[fi]), _csv_safe(r.path),
                r.width, r.height, r.file_size, r.fmt, "", "", "",
                round(r.blockiness, 3), "否", "是" if r.ad_flag else "否",
                _csv_safe(r.ad_reason),
            ])
    af._write_text_atomic(Path(out_path), "\ufeff" + buf.getvalue())


def copy_unique_images_to_folder(records: list[ImageRecord], target_dir: Path) -> tuple[int, list[str]]:
    """安全补全复制独有图片到目标保留目录；遇同名自动加 _补全N 绝不覆盖。"""
    target = Path(target_dir)
    if not target.is_dir():
        return 0, [f"目标保留文件夹不存在：{target}"]
    copied = 0
    errors: list[str] = []
    for rec in records:
        src = Path(rec.path)
        if not src.exists():
            errors.append(f"源文件不存在：{src}")
            continue
        try:
            dst = af._unique_destination(target / src.name, "补全")
            shutil.copy2(str(src), str(dst))
            copied += 1
        except Exception as exc:
            errors.append(f"{src}: {exc}")
    return copied, errors


def _is_unsafe_delete_root(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return True
    if resolved == Path(resolved.anchor):
        return True
    try:
        if resolved == Path.home().resolve():
            return True
    except OSError:
        pass
    return False


def dispose_folders(
    folder_paths: list[str],
    mode: str,
    quarantine_root: Path | None,
    log_fn: Callable[[dict], None],
    *,
    quarantine_resolver: Callable[[Path], Path] | None = None,
    used_quarantines_out: list[str] | None = None,
) -> tuple[int, list[str], list[str]]:
    """处置待淘汰的文件夹（隔离/回收站/永久删除）。
    隔离模式下会按主隔离区兼容清单 manifest.json 逐文件登记，确保后续可在隔离区管理中还原。"""
    if mode not in ("quarantine", "recycle", "delete"):
        return 0, [f"不支持的处置方式：{mode}"], []
    ok_dirs: list[str] = []
    errors: list[str] = []
    done = 0

    for raw in folder_paths:
        src_dir = Path(raw)
        if _is_unsafe_delete_root(src_dir):
            errors.append(f"拒绝操作危险根目录：{raw}")
            continue
        if not src_dir.is_dir():
            errors.append(f"文件夹不存在或已移动：{raw}")
            continue
        try:
            if mode == "quarantine":
                target_q = quarantine_resolver(src_dir) if quarantine_resolver is not None else quarantine_root
                if target_q is None:
                    raise ValueError("未指定隔离区目录")
                qroot = Path(target_q).resolve()
                if qroot == src_dir.resolve() or qroot.is_relative_to(src_dir.resolve()):
                    raise ValueError("隔离目录不能位于待处置文件夹内部")
                # 逐文件归档写入主隔离区 manifest.json，确保隔离区管理器 100% 兼容还原
                all_files = [p for p in src_dir.rglob("*") if p.is_file()]
                if all_files:
                    items = [{"path": str(p), "reasons": [{"type": "compare", "label": "画质对比淘汰目录"}]} for p in all_files]
                    moved_n, errs, _ = af.apply_quarantine(items, [str(src_dir.parent)], qroot, log_fn)
                    if moved_n > 0 and used_quarantines_out is not None:
                        q_str = str(qroot)
                        if q_str not in used_quarantines_out:
                            used_quarantines_out.append(q_str)
                    if errs:
                        errors.extend(errs)
                        if moved_n == 0:
                            continue
                # 若文件夹已清空则删除空壳目录（兼容只读属性）
                try:
                    for dp, dns, fns in os.walk(src_dir, topdown=False):
                        if not dns and not fns:
                            try:
                                os.chmod(dp, stat.S_IWRITE | stat.S_IREAD)
                            except OSError:
                                pass
                            Path(dp).rmdir()
                    if src_dir.exists() and not any(src_dir.iterdir()):
                        try:
                            os.chmod(src_dir, stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                        src_dir.rmdir()
                except OSError:
                    pass
                log_fn({"action": "compare_quarantine", "src": str(src_dir), "dst": str(qroot)})
            elif mode == "recycle":
                from send2trash import send2trash
                send2trash(os.path.normpath(str(src_dir)))
                log_fn({"action": "compare_recycle", "src": str(src_dir)})
            else:
                def _on_rm_err(func, p, _exc_info):
                    try:
                        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
                        func(p)
                    except OSError:
                        pass
                shutil.rmtree(src_dir, onerror=_on_rm_err)
                log_fn({"action": "compare_delete", "src": str(src_dir)})
            done += 1
            ok_dirs.append(raw)
        except Exception as exc:
            errors.append(f"{raw}: {exc}")
    return done, errors, ok_dirs
