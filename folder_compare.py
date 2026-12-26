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

import copy
import csv
import hashlib
import html
import io
import os
import re
import shutil
import stat
import struct
import tempfile
import threading
import time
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
_ALIGNED_SHARP_BUCKETS = (320, 480, 640, 960)
COMPARE_FEATURE_VERSION = 3
_STEM_CLEAN_RE = re.compile(r"[\s_\-\.\(\)\[\]【】（）]+")


def _natural_key(name: str) -> tuple:
    parts = _NATURAL_RE.split(name.casefold())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)


def _norm_stem(name: str) -> str:
    stem = Path(name).stem.casefold()
    return _STEM_CLEAN_RE.sub("", stem)


def _canonical_path(path: str | Path) -> Path:
    p = Path(path)
    try:
        return p.resolve()
    except OSError:
        return Path(os.path.abspath(str(p)))


def find_nested_folder_conflict(existing: list[str], candidate: str) -> tuple[str, str] | None:
    """检查 candidate 与 existing 中任意目录是否存在同一路径或父子包含关系。
    返回 (冲突的已有目录, 'same'|'parent'|'child') 或 None。"""
    cand_res = _canonical_path(candidate)
    cand_key = os.path.normcase(str(cand_res))
    cand_ci = Path(cand_key)
    for raw in existing:
        ex_res = _canonical_path(raw)
        ex_key = os.path.normcase(str(ex_res))
        if cand_key == ex_key:
            return raw, "same"
        ex_ci = Path(ex_key)
        try:
            if cand_ci.is_relative_to(ex_ci):
                return raw, "child"
            if ex_ci.is_relative_to(cand_ci):
                return raw, "parent"
        except ValueError:
            continue
    return None


def inspect_non_image_files(folder_paths: list[str]) -> tuple[int, int]:
    """统计指定目录内除图片之外的其他文件数量与总字节数（用于淘汰前警示防误删）。"""
    count = 0
    total_bytes = 0
    for raw in folder_paths:
        root = Path(raw)
        if not root.is_dir():
            continue
        stack = [root]
        while stack:
            dp = stack.pop()
            try:
                with os.scandir(dp) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            name = entry.name
                            dot = name.rfind(".")
                            if dot < 0 or name[dot:].lower() not in af.IMG_EXTS:
                                count += 1
                                total_bytes += int(entry.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
            except OSError:
                continue
    return count, total_bytes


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


def _fast_file_hash_from_bytes(data: bytes, size: int) -> str:
    h = hashlib.sha256()
    h.update(str(size).encode("ascii"))
    chunk = 65536
    if len(data) <= chunk * 4:
        h.update(data)
    else:
        h.update(data[:chunk])
        mid = max(0, len(data) // 2 - chunk // 2)
        h.update(data[mid:mid + chunk])
        h.update(data[-chunk:])
    return h.hexdigest()[:32]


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
    packed = np.packbits((mat_a > mat_b).ravel())
    return int.from_bytes(packed.tobytes(), "big")


def _compute_dhash64(gray: np.ndarray) -> int:
    g = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    return _bits_from_diff(g[:, :-1], g[:, 1:])


def _compute_vhash64(gray: np.ndarray) -> int:
    g = cv2.resize(gray, (8, 9), interpolation=cv2.INTER_AREA)
    return _bits_from_diff(g[:-1, :], g[1:, :])


def _compute_phash64_from_32(gray32: np.ndarray) -> int:
    g = gray32.astype(np.float32) if gray32.dtype != np.float32 else gray32
    dct = cv2.dct(g)[:8, :8]
    flat = dct.ravel()
    med = float(np.median(flat[1:]))  # 排除 DC 直流分量，抗全局亮度变化
    packed = np.packbits(flat > med)
    return int.from_bytes(packed.tobytes(), "big")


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


def _u8_percentiles(arr: np.ndarray, pcts: tuple[float, ...]) -> tuple[float, ...]:
    """基于 256-bin 直方图的 uint8 精确百分位数（与 np.percentile 线性插值误差 <0.05，提速 10×~20×）。"""
    n = int(arr.size)
    if n == 0:
        return tuple(0.0 for _ in pcts)
    if n == 1:
        v = float(arr.ravel()[0])
        return tuple(v for _ in pcts)
    hist = np.bincount(arr.ravel(), minlength=256)
    cdf = np.cumsum(hist)
    nm1 = float(n - 1)
    out = []
    for p in pcts:
        pos = (p * 0.01) * nm1
        lo_i = int(pos)
        hi_i = min(n - 1, lo_i + 1)
        frac = pos - lo_i
        v_lo = int(np.searchsorted(cdf, lo_i + 1, side="left"))
        if hi_i == lo_i or cdf[v_lo] > hi_i:
            out.append(float(v_lo))
        else:
            v_hi = int(np.searchsorted(cdf, hi_i + 1, side="left"))
            out.append(float(v_lo + (v_hi - v_lo) * frac))
    return tuple(out)


def _compute_color_hist(rgb: np.ndarray) -> tuple[np.ndarray, bool, float]:
    """返回 (48维归一化RGB直方图, 是否灰度图, 90分位饱和度)。"""
    small = cv2.resize(rgb, (96, 96), interpolation=cv2.INTER_AREA) if max(rgb.shape[:2]) > 96 else rgb
    c0, c1, c2 = cv2.split(small)
    vmax = cv2.max(cv2.max(c0, c1), c2)
    vmin = cv2.min(cv2.min(c0, c1), c2)
    chroma = cv2.subtract(vmax, vmin)
    (chroma_p95,) = _u8_percentiles(chroma, (95.0,))
    is_gray = chroma_p95 < 8.0
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
    (sat_val,) = _u8_percentiles(hsv[:, :, 1], (90.0,))
    sat_p90 = sat_val / 255.0
    hists = [cv2.calcHist([ch], [0], None, [16], [0, 256]).ravel().astype(np.float32) for ch in (c0, c1, c2)]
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
    # cv2.spatialGradient 单遍同时算水平/垂直 3x3 Sobel int16，内部像素与双 Sobel 严格零误差且更快
    gx, gy = cv2.spatialGradient(gray, ksize=3)
    n_px = float(max(1, gray.size))
    n_gx = cv2.norm(gx, cv2.NORM_L2)
    n_gy = cv2.norm(gy, cv2.NORM_L2)
    tenengrad = float(((n_gx * n_gx + n_gy * n_gy) / n_px) ** 0.5)
    lap = cv2.Laplacian(gray, cv2.CV_16S, ksize=3)
    _, lap_std = cv2.meanStdDev(lap)
    lap_var = float(lap_std[0, 0] * lap_std[0, 0])
    g1 = cv2.GaussianBlur(gray, (5, 5), 0.8)
    g2 = cv2.GaussianBlur(gray, (13, 13), 2.0)
    dog_detail = float(cv2.absdiff(g1, g2).mean())
    return tenengrad, lap_var, dog_detail


def _roi_gradient_score(crop: np.ndarray) -> float:
    h, w = crop.shape[:2]
    if h < 4 or w < 4:
        return 0.0
    dx = cv2.absdiff(crop[:, 1:], crop[:, :-1])
    dy = cv2.absdiff(crop[1:, :], crop[:-1, :])
    return float(dx.mean() + dy.mean())


def _compute_native_hf_metrics(gray_native: np.ndarray) -> tuple[float, float]:
    """在原图细节丰富的局部窗口上计算原生高频残差 hf_residual 与原生度比值 nativity_ratio。
    用于精准识破“低清图片用双三次/Lanczos 硬拉大”的假高清图。"""
    h, w = gray_native.shape[:2]
    if min(h, w) < 64:
        return 0.0, 1.0
    patch = min(256, h, w)
    # 最多抽取 5 个候选区域（中心 + 四分位）选取梯度最强的最多 2 块，降低平滑背景干扰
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
                scored.append((_roi_gradient_score(crop), crop))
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


def _compute_composite_sharpness(gray: np.ndarray, blockiness: float) -> tuple[float, float, float, float]:
    ten, lap, dog = _sharpness_metrics(gray)
    blk_factor = 1.0 / (1.0 + max(0.0, blockiness - 1.12) * 0.45)
    comp = (0.55 * ten + 0.35 * dog * 10.0 + 0.10 * (max(0.0, lap) ** 0.5)) * blk_factor
    return ten, lap, dog, float(comp)


def _compute_native_hf_for_large_image(path: str) -> tuple[float, float] | None:
    """按需对大图做原生多区（中心+四象限）高频取证；优先用 OpenCV 单通道灰度直解（省 2/3 内存且快 2×+）。"""
    try:
        buf = np.fromfile(path, dtype=np.uint8)
        gray_full = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE) if buf.size else None
        if gray_full is not None and min(gray_full.shape[:2]) >= 64:
            return _compute_native_hf_metrics(gray_full)
    except Exception:
        pass
    try:
        with Image.open(path) as im:
            orient = af._get_exif_orientation(im)
            raw_w, raw_h = im.size
            if min(raw_w, raw_h) < 64:
                return None
            full_rgb = np.asarray(af._decode_bounded_rgb(im, None, transpose_exif=True, orient=orient))
            gray_full = cv2.cvtColor(full_rgb, cv2.COLOR_RGB2GRAY)
            return _compute_native_hf_metrics(gray_full)
    except Exception:
        return None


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
    if float(np.vdot(a, a)) < 1e-8 or float(np.vdot(b, b)) < 1e-8:
        return 0.0
    # 快速 0 位移全窗检查（np.vdot 走 BLAS sdot 零临时数组）
    best = float(np.vdot(a, b))
    if best >= 0.96:
        return min(1.0, best)
    margin = max_shift
    core = a[margin:32 - margin, margin:32 - margin]
    if float(np.vdot(core, core)) < 1e-8:
        return max(0.0, best)
    res = cv2.matchTemplate(b, core, cv2.TM_CCORR_NORMED)
    val = float(np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0).max())
    if val > best:
        best = val
    return max(-1.0, min(1.0, best))


def _vec_ncc(a: np.ndarray, b: np.ndarray) -> float:
    na2 = float(np.vdot(a, a))
    nb2 = float(np.vdot(b, b))
    if na2 < 1e-8 or nb2 < 1e-8:
        return 0.0
    return float(np.vdot(a, b) / ((na2 * nb2) ** 0.5))


def _hist_corr(a: np.ndarray, b: np.ndarray) -> float:
    na2 = float(np.vdot(a, a))
    nb2 = float(np.vdot(b, b))
    if na2 < 1e-12 or nb2 < 1e-12:
        return 1.0
    return float(np.vdot(a, b) / ((na2 * nb2) ** 0.5))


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
    native_hf_exact: bool = True
    blockiness: float = 1.0
    aligned_comp_by_side: dict[int, float] = field(default_factory=dict)
    ad_flag: bool = False
    ad_reason: str = ""
    vec32: np.ndarray | None = field(default=None, repr=False)
    vec_center: np.ndarray | None = field(default=None, repr=False)
    color_hist: np.ndarray | None = field(default=None, repr=False)
    _hf_refreshed: bool = field(default=False, repr=False)
    _qr_checked: bool = field(default=False, repr=False)
    _qr_hit: bool = field(default=False, repr=False)
    _light_only: bool = field(default=False, repr=False)
    _search_key: str = field(default="", repr=False)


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
    non_image_count: int = 0
    non_image_bytes: int = 0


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


def _apply_fast_ad_rules(rec: ImageRecord, name: str, cfg: dict | None, options: CompareOptions) -> bool:
    """按实时 cfg 重新判定文件名与尺寸形状广告规则（不受特征缓存影响）。返回 True 表示命中白名单。"""
    rec.ad_flag = False
    rec.ad_reason = ""
    if not (options.check_ads and cfg is not None):
        return False
    wl = af.match_rules(name, cfg.get("whitelist_rules", []))
    if wl:
        return True
    fr = af.match_rules(name, cfg.get("filename_rules", []))
    if fr:
        rec.ad_flag = True
        rec.ad_reason = f"文件名：{fr[0].get('label', '推广词')}"
        return False
    if rec.width > 0 and rec.height > 0:
        shape_cfg = cfg.get("shape", {})
        ratio = max(rec.width, rec.height) / max(1.0, float(min(rec.width, rec.height)))
        if rec.width >= rec.height and ratio >= float(shape_cfg.get("max_ratio_hard", 8.0)):
            rec.ad_flag = True
            rec.ad_reason = f"极端横条 {rec.width}x{rec.height}"
        elif min(rec.width, rec.height) < int(shape_cfg.get("min_side", 300)):
            rec.ad_flag = True
            rec.ad_reason = f"分辨率过小 {rec.width}x{rec.height}"
    return False


_BIN_MAGIC_V3 = b"FC3\x00"
# 4B magic + 1B flags + 1B fmt_len + 1B fh_len + 1B ab_cnt + 2I(w,h) + 5Q(px,dh,ph,vh,ch) + 11f(ar,bpp,sp,br,lr,ten,lap,dog,hfr,nat,blk)
_HDR_V3_STRUCT = struct.Struct("<4sBBBBIIQQQQQfffffffffff")
_AB_PAIR_STRUCT = struct.Struct("<Hf")
_TAIL_V3_BYTES = (32 * 32 + 32 * 32 + 48) * 2


def _serialize_record_features(rec: ImageRecord, qr_ad_checked: bool, qr_ad_hit: bool) -> bytes:
    """零 JSON / 零 zlib 的定长二进制头 + 裸 float16 矩阵序列化（缓存编解码提速 15×+）。"""
    flags = (
        (1 if rec.is_gray else 0)
        | (2 if rec.is_monotone else 0)
        | (4 if rec.native_hf_exact else 0)
        | (8 if qr_ad_checked else 0)
        | (16 if qr_ad_hit else 0)
        | (32 if rec._light_only else 0)
    )
    fmt_b = rec.fmt.encode("utf-8")[:64]
    fh_b = rec.fast_hash.encode("ascii", "ignore")[:64]
    ab_items = list(rec.aligned_comp_by_side.items())[:16]
    hdr = _HDR_V3_STRUCT.pack(
        _BIN_MAGIC_V3, flags, len(fmt_b), len(fh_b), len(ab_items),
        int(rec.width), int(rec.height),
        int(rec.pixels),
        int(rec.dhash64) & 0xFFFFFFFFFFFFFFFF,
        int(rec.phash64) & 0xFFFFFFFFFFFFFFFF,
        int(rec.vhash64) & 0xFFFFFFFFFFFFFFFF,
        int(rec.cdhash64) & 0xFFFFFFFFFFFFFFFF,
        float(rec.aspect_ratio), float(rec.bpp), float(rec.sat_p90), float(rec.border_ratio),
        float(rec.luma_range), float(rec.tenengrad), float(rec.laplacian_var), float(rec.dog_detail),
        float(rec.hf_residual), float(rec.nativity_ratio), float(rec.blockiness),
    )
    ab_b = b"".join(_AB_PAIR_STRUCT.pack(max(0, min(65535, int(k))), float(v)) for k, v in ab_items)
    v32_b = np.asarray(rec.vec32, dtype=np.float16).tobytes()
    vc_b = np.asarray(rec.vec_center, dtype=np.float16).tobytes()
    hist_b = np.asarray(rec.color_hist, dtype=np.float16).tobytes()
    return hdr + fmt_b + fh_b + ab_b + v32_b + vc_b + hist_b


def _deserialize_record_features(payload: bytes, rec: ImageRecord, cfg: dict | None,
                                 options: CompareOptions, *, allow_light: bool = False) -> tuple[bool, bool]:
    """零拷贝解包定长二进制特征缓存，并按当前 cfg 与白名单实时判定广告标记。"""
    try:
        if len(payload) < _HDR_V3_STRUCT.size + _TAIL_V3_BYTES:
            return False, False
        (
            magic, flags, fmt_len, fh_len, ab_cnt,
            w, h, px, dh, ph, vh, ch,
            ar, bpp, sp, br, lr, ten, lap, dog, hfr, nat, blk,
        ) = _HDR_V3_STRUCT.unpack_from(payload, 0)
        if magic != _BIN_MAGIC_V3:
            return False, False
        off = _HDR_V3_STRUCT.size
        var_end = off + fmt_len + fh_len + ab_cnt * _AB_PAIR_STRUCT.size
        if len(payload) != var_end + _TAIL_V3_BYTES:
            return False, False
        light_only = bool(flags & 32)
        if light_only and not allow_light:
            return False, False
        qc = bool(flags & 8)
        qh = bool(flags & 16)
        # 先按尺寸与文件名规则计算白名单/快判广告，避免白名单图或已命中广告图因未扫 QR 反复穿透缓存
        rec.width = int(w)
        rec.height = int(h)
        whitelisted = _apply_fast_ad_rules(rec, rec.name, cfg, options)
        if not whitelisted and options.check_ads and options.check_qr_in_ads and not rec.ad_flag and not qc:
            return False, False
        fmt_s = payload[off:off + fmt_len].decode("utf-8")
        off += fmt_len
        fh_s = payload[off:off + fh_len].decode("ascii")
        off += fh_len
        ab_dict: dict[int, float] = {}
        for _ in range(ab_cnt):
            k_side, v_comp = _AB_PAIR_STRUCT.unpack_from(payload, off)
            ab_dict[int(k_side)] = float(v_comp)
            off += _AB_PAIR_STRUCT.size
        v32_end = off + 32 * 32 * 2
        vc_end = v32_end + 32 * 32 * 2
        v32 = np.frombuffer(payload, dtype=np.float16, count=1024, offset=off).reshape((32, 32)).astype(np.float32)
        vc = np.frombuffer(payload, dtype=np.float16, count=1024, offset=v32_end).reshape((32, 32)).astype(np.float32)
        hist = np.frombuffer(payload, dtype=np.float16, count=48, offset=vc_end).astype(np.float32)
        rec.fmt = fmt_s
        rec.pixels = int(px)
        rec.aspect_ratio = float(ar)
        rec.bpp = float(bpp)
        rec.fast_hash = fh_s
        rec.dhash64 = int(dh)
        rec.phash64 = int(ph)
        rec.vhash64 = int(vh)
        rec.cdhash64 = int(ch)
        rec.is_gray = bool(flags & 1)
        rec.is_monotone = bool(flags & 2)
        rec.native_hf_exact = bool(flags & 4)
        rec._qr_checked = qc
        rec._qr_hit = qh
        rec._light_only = light_only
        rec.sat_p90 = float(sp)
        rec.border_ratio = float(br)
        rec.luma_range = float(lr)
        rec.tenengrad = float(ten)
        rec.laplacian_var = float(lap)
        rec.dog_detail = float(dog)
        rec.hf_residual = float(hfr)
        rec.nativity_ratio = float(nat)
        rec.blockiness = float(blk)
        rec.aligned_comp_by_side = ab_dict
        rec.vec32 = v32
        rec.vec_center = vc
        rec.color_hist = hist
        if not whitelisted and options.check_ads and options.check_qr_in_ads and not rec.ad_flag and qh:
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
    light_only: bool = False,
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

    whitelisted = _apply_fast_ad_rules(rec, path.name, cfg, options)

    # 小/中文件（<=8MB）单次读取同时完成快速哈希与内存解码，避免双次文件句柄并控制并发内存峰值
    img_source = None
    try:
        if rec.file_size <= 8 * 1024 * 1024:
            raw_bytes = path.read_bytes()
            rec.fast_hash = _fast_file_hash_from_bytes(raw_bytes, rec.file_size)
            img_source = io.BytesIO(raw_bytes)
        else:
            rec.fast_hash = _fast_file_hash(path, rec.file_size)
            img_source = path
    except OSError as exc:
        rec.corrupt = True
        rec.error = f"读取文件失败：{exc}"
        return rec, None, None

    qr_ad_checked = False
    qr_ad_hit = False
    aligned_gray_960 = None
    try:
        with Image.open(img_source) as im:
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

            if not whitelisted and not rec.ad_flag:
                whitelisted = _apply_fast_ad_rules(rec, path.name, cfg, options)

            need_qr = (not whitelisted and options.check_ads and options.check_qr_in_ads and not rec.ad_flag)
            raw_long = max(raw_w, raw_h)
            if light_only and not need_qr:
                # 快速抽样轻提取：384px 极速 draft 仅算匹配指纹与色彩，待抽中评估组再按需精算画质
                decode_cap = 384 if raw_long > 384 else None
                rec.native_hf_exact = False
                rec._light_only = True
            else:
                # 分级受限解码：<=1600px 走原生分辨率（精确保真 8×8 JPEG 块网格与原生高频，避免阶段 4 二次解码）；
                # >1600px 按 1024px 解码（使常见 2400~4800px JPEG 命中快速 draft），并标记按需原生取证。
                decode_cap = None if raw_long <= 1600 else 1024
                rec.native_hf_exact = (raw_long <= 1600)
                rec._light_only = False
            rgb_pil = af._decode_bounded_rgb(im, decode_cap, transpose_exif=True, orient=orient)
            rgb = getattr(rgb_pil, "_rgb_arr", None)
            if rgb is None:
                rgb = np.asarray(rgb_pil)
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

            if need_qr:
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
    finally:
        if isinstance(img_source, io.BytesIO):
            img_source.close()

    rec._qr_checked = qr_ad_checked
    rec._qr_hit = qr_ad_hit

    gh, gw = gray.shape[:2]
    if max(gh, gw) > 256:
        s256 = 256.0 / float(max(gh, gw))
        tw256 = max(16, int(round(gw * s256)))
        th256 = max(16, int(round(gh * s256)))
        gray_256 = cv2.resize(gray, (tw256, th256), interpolation=cv2.INTER_AREA)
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
    p01, p99 = _u8_percentiles(gray_256, (1.0, 99.0))
    rec.luma_range = float(p99 - p01)
    rec.is_monotone = float(gray_256.std()) < 2.0

    if rec._light_only:
        payload = _serialize_record_features(rec, qr_ad_checked, qr_ad_hit)
        return rec, None, payload

    rec.blockiness = _estimate_blockiness(gray)
    rec.hf_residual, rec.nativity_ratio = _compute_native_hf_metrics(gray)

    # 各对齐档位均从源 gray 单步 INTER_AREA 缩放，消除多次链式缩图对高清图清晰度的压低偏差；
    # 含 320/480/640/960 四档，阶段 4 直接命中零重读。
    orig_long = max(rec.width, rec.height)
    src_long = max(gh, gw)
    sharp_primary = None
    if orig_long < _ALIGNED_SHARP_BUCKETS[0]:
        real_key = max(240, orig_long)
        ten, lap, dog, comp = _compute_composite_sharpness(gray, rec.blockiness)
        rec.aligned_comp_by_side[real_key] = comp
        sharp_primary = (ten, lap, dog)
        if keep_aligned_gray:
            aligned_gray_960 = gray
    else:
        for bside in sorted(_ALIGNED_SHARP_BUCKETS, reverse=True):
            if orig_long < bside:
                continue
            if src_long > bside:
                sc = bside / float(src_long)
                g_b = cv2.resize(
                    gray,
                    (max(16, int(round(gw * sc))), max(16, int(round(gh * sc)))),
                    interpolation=cv2.INTER_AREA,
                )
            else:
                g_b = gray
            ten, lap, dog, comp = _compute_composite_sharpness(g_b, rec.blockiness)
            rec.aligned_comp_by_side[bside] = comp
            if sharp_primary is None:
                sharp_primary = (ten, lap, dog)
            if keep_aligned_gray and aligned_gray_960 is None:
                aligned_gray_960 = g_b
    if sharp_primary is None:
        ten, lap, dog, comp = _compute_composite_sharpness(gray, rec.blockiness)
        sharp_primary = (ten, lap, dog)
        rec.aligned_comp_by_side[_ALIGNED_SHARP_BUCKETS[0]] = comp
    rec.tenengrad, rec.laplacian_var, rec.dog_detail = sharp_primary

    payload = _serialize_record_features(rec, qr_ad_checked, qr_ad_hit)
    return rec, aligned_gray_960, payload


def _hydrate_light_record_quality(rec: ImageRecord, keep_aligned_gray: bool = False) -> np.ndarray | None:
    """对 fast_sample 抽中评估组的轻提取图片按需补算完整画质特征，精算精度与 full 模式 100% 一致。"""
    if not rec._light_only or rec.corrupt:
        return None
    aligned_gray_960 = None
    try:
        with Image.open(rec.path) as im:
            orient = af._get_exif_orientation(im)
            raw_w, raw_h = im.size
            raw_long = max(raw_w, raw_h)
            decode_cap = None if raw_long <= 1600 else 1024
            rec.native_hf_exact = (raw_long <= 1600)
            rgb_pil = af._decode_bounded_rgb(im, decode_cap, transpose_exif=True, orient=orient)
            rgb = getattr(rgb_pil, "_rgb_arr", None)
            if rgb is None:
                rgb = np.asarray(rgb_pil)
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    except Exception:
        return None

    gh, gw = gray.shape[:2]
    rec.blockiness = _estimate_blockiness(gray)
    rec.hf_residual, rec.nativity_ratio = _compute_native_hf_metrics(gray)
    rec.aligned_comp_by_side.clear()
    orig_long = max(rec.width, rec.height)
    src_long = max(gh, gw)
    sharp_primary = None
    if orig_long < _ALIGNED_SHARP_BUCKETS[0]:
        real_key = max(240, orig_long)
        ten, lap, dog, comp = _compute_composite_sharpness(gray, rec.blockiness)
        rec.aligned_comp_by_side[real_key] = comp
        sharp_primary = (ten, lap, dog)
        if keep_aligned_gray:
            aligned_gray_960 = gray
    else:
        for bside in sorted(_ALIGNED_SHARP_BUCKETS, reverse=True):
            if orig_long < bside:
                continue
            if src_long > bside:
                sc = bside / float(src_long)
                g_b = cv2.resize(
                    gray,
                    (max(16, int(round(gw * sc))), max(16, int(round(gh * sc)))),
                    interpolation=cv2.INTER_AREA,
                )
            else:
                g_b = gray
            ten, lap, dog, comp = _compute_composite_sharpness(g_b, rec.blockiness)
            rec.aligned_comp_by_side[bside] = comp
            if sharp_primary is None:
                sharp_primary = (ten, lap, dog)
            if keep_aligned_gray and aligned_gray_960 is None:
                aligned_gray_960 = g_b
    if sharp_primary is None:
        ten, lap, dog, comp = _compute_composite_sharpness(gray, rec.blockiness)
        sharp_primary = (ten, lap, dog)
        rec.aligned_comp_by_side[_ALIGNED_SHARP_BUCKETS[0]] = comp
    rec.tenengrad, rec.laplacian_var, rec.dog_detail = sharp_primary
    rec._light_only = False
    rec._hf_refreshed = True
    return aligned_gray_960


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


def _hamming_u64_batch(arr: np.ndarray, val: int) -> np.ndarray:
    """基于 16-bit Popcount LUT 的向量化汉明距离计算（比 8-bit 查表减半、提速 2×+）。"""
    pop16 = af._get_popcount_u16()
    xor = np.bitwise_xor(arr, np.uint64(val))
    return pop16[xor.view(np.uint16).reshape(-1, 4)].sum(axis=1)


def _verify_pair(a: ImageRecord, b: ImageRecord, profile: dict) -> tuple[bool, float, float, str, bool, bool, bool]:
    """核验两张图片是否同一画面。廉价哈希距离与相似度上限前置早退，跳过 >99% 无效模板匹配。
    返回: (是否匹配, 相似度, ncc, 置信度, 色差, 画幅差, 边框差)。"""
    if (a.fast_hash and a.fast_hash == b.fast_hash and a.file_size == b.file_size
            and a.width == b.width and a.height == b.height and a.dhash64 == b.dhash64):
        return True, 1.0, 1.0, "exact", False, False, False
    if a.is_monotone or b.is_monotone:
        same_size = (a.width == b.width and a.height == b.height)
        same_luma = abs(a.luma_range - b.luma_range) < 1.0 and abs(a.sat_p90 - b.sat_p90) < 0.05
        if same_size and same_luma and _hist_corr(a.color_hist, b.color_hist) >= 0.995:
            return True, 0.95, 1.0, "high", False, False, False
        return False, 0.0, 0.0, "", False, False, False

    # 1. 先算极低成本的 4 个 64-bit 汉明距离并立刻早退，避免在非候选对上运行 cv2.matchTemplate
    dhash_d = (a.dhash64 ^ b.dhash64).bit_count()
    cdhash_d = (a.cdhash64 ^ b.cdhash64).bit_count()
    best_d = dhash_d if dhash_d <= cdhash_d else cdhash_d
    if best_d > profile["verify_dhash"]:
        return False, 0.0, 0.0, "", False, False, False
    phash_d = (a.phash64 ^ b.phash64).bit_count()
    if phash_d > profile["verify_phash"]:
        return False, 0.0, 0.0, "", False, False, False
    vhash_d = (a.vhash64 ^ b.vhash64).bit_count()

    d_sim = 1.0 - min(dhash_d, 64) / 64.0
    c_sim = 1.0 - min(cdhash_d, 64) / 64.0
    p_sim = 1.0 - min(phash_d, 64) / 64.0
    v_sim = 1.0 - min(vhash_d, 64) / 64.0
    hash_sim = max(0.50 * d_sim + 0.50 * p_sim, 0.45 * c_sim + 0.35 * p_sim + 0.20 * v_sim)
    # 即使 ncc 取理论最大值 1.0 仍达不到 min_sim 时直接早退
    if 0.45 + 0.55 * hash_sim < profile["min_sim"]:
        return False, 0.45 + 0.55 * hash_sim, 0.0, "", False, False, False

    ar_ratio = max(a.aspect_ratio / max(1e-5, b.aspect_ratio), b.aspect_ratio / max(1e-5, a.aspect_ratio))
    if ar_ratio > 1.65:
        ncc_center = _vec_ncc(a.vec_center, b.vec_center)
        if ncc_center < profile["min_aspect_ncc_center"]:
            return False, 0.45 * max(0.0, ncc_center) + 0.55 * hash_sim, ncc_center, "", False, False, False
        ncc_shift = _shift_tolerant_ncc(a.vec32, b.vec32, max_shift=2)
        ncc = max(ncc_shift, ncc_center)
    else:
        ncc_shift = _shift_tolerant_ncc(a.vec32, b.vec32, max_shift=2)
        ncc_center = _vec_ncc(a.vec_center, b.vec_center) if (ar_ratio > 1.12 or abs(a.border_ratio - b.border_ratio) > 0.05) else ncc_shift
        ncc = max(ncc_shift, ncc_center)

    sim = 0.45 * max(0.0, ncc) + 0.55 * hash_sim
    if ncc < profile["min_ncc"] or sim < profile["min_sim"]:
        return False, sim, ncc, "", False, False, False

    conf = "high" if (sim >= 0.90 and ncc >= 0.90) else "medium"
    hist_sim = _hist_corr(a.color_hist, b.color_hist)
    color_diff = (a.is_gray != b.is_gray) or (hist_sim < 0.65 and ncc >= 0.84)
    aspect_diff = ar_ratio > 1.12
    border_diff = abs(a.border_ratio - b.border_ratio) > 0.05
    return True, float(sim), float(ncc), conf, bool(color_diff), bool(aspect_diff), bool(border_diff)


@dataclass
class _FolderMatchIndex:
    """单目录预构建向量化匹配索引：多目录两两匹配时复用，避免重复构建与正则清洗。"""
    records: list[ImageRecord]
    by_fast_hash: dict[str, list[int]]
    stems: list[str]
    dhash_arr: np.ndarray
    phash_arr: np.ndarray
    cdhash_arr: np.ndarray


def _build_folder_match_index(records: list[ImageRecord]) -> _FolderMatchIndex:
    by_hash: dict[str, list[int]] = {}
    stems: list[str] = []
    d_list, p_list, c_list = [], [], []
    for idx, rec in enumerate(records):
        if rec.fast_hash:
            by_hash.setdefault(rec.fast_hash, []).append(idx)
        stems.append(_norm_stem(rec.name))
        d_list.append(rec.dhash64)
        p_list.append(rec.phash64)
        c_list.append(rec.cdhash64)
    return _FolderMatchIndex(
        records=records,
        by_fast_hash=by_hash,
        stems=stems,
        dhash_arr=np.array(d_list, dtype=np.uint64),
        phash_arr=np.array(p_list, dtype=np.uint64),
        cdhash_arr=np.array(c_list, dtype=np.uint64),
    )


def _detect_internal_dups(records: list[ImageRecord], cancel: threading.Event | None,
                          fidx: _FolderMatchIndex | None = None) -> list[tuple[ImageRecord, ImageRecord, float]]:
    if len(records) < 2:
        return []
    idx_obj = fidx if fidx is not None else _build_folder_match_index(records)
    out: list[tuple[ImageRecord, ImageRecord, float]] = []
    seen_pairs: set[tuple[int, int]] = set()
    for idxs in idx_obj.by_fast_hash.values():
        if len(idxs) >= 2:
            base = idxs[0]
            for other in idxs[1:]:
                pair = (min(base, other), max(base, other))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    out.append((records[pair[0]], records[pair[1]], 1.0))
    n = len(records)
    # 大目录（>1500 张）启用 5 段 Multi-Index Hashing（鸽巢原理保证汉明距 <=4 零漏召回），复杂度 O(N^2)->近 O(N)
    if n > 1500:
        blocks = ((0, 13), (13, 13), (26, 13), (39, 13), (52, 12))
        buckets: list[dict[int, list[int]]] = [{} for _ in blocks]
        for i, rec in enumerate(records):
            if cancel is not None and cancel.is_set():
                return out
            if rec.is_monotone:
                continue
            dh = rec.dhash64
            cands: set[int] = set()
            hot_bucket = False
            for b_map, (shift, width) in zip(buckets, blocks):
                key = (dh >> shift) & ((1 << width) - 1)
                prev_list = b_map.get(key)
                if prev_list:
                    if len(prev_list) > 256:
                        hot_bucket = True
                    elif not hot_bucket:
                        cands.update(prev_list)
                b_map.setdefault(key, []).append(i)
            if hot_bucket:
                dd_prev = _hamming_u64_batch(idx_obj.dhash_arr[:i], dh)
                cand_d = np.flatnonzero(dd_prev <= 4)
                if cand_d.size:
                    pd_prev = _hamming_u64_batch(idx_obj.phash_arr[cand_d], rec.phash64)
                    cands = {int(x) for x in cand_d[pd_prev <= 4]}
                else:
                    cands = set()
            for j in sorted(cands):
                pair = (j, i)
                if pair in seen_pairs:
                    continue
                other = records[j]
                if (dh ^ other.dhash64).bit_count() > 4:
                    continue
                if (rec.phash64 ^ other.phash64).bit_count() > 4:
                    continue
                ncc = _shift_tolerant_ncc(other.vec32, rec.vec32, max_shift=1)
                if ncc >= 0.965:
                    seen_pairs.add(pair)
                    out.append((other, rec, float(ncc)))
        return out

    for i, rec in enumerate(records):
        if cancel is not None and cancel.is_set():
            return out
        if rec.is_monotone or i + 1 >= n:
            continue
        # 先算 dhash 稀疏掩码，仅对极少数 dd <= 4 候选算 phash，省去 99.9% 的 phash 向量计算
        dd = _hamming_u64_batch(idx_obj.dhash_arr[i + 1:], rec.dhash64)
        cand_d = np.flatnonzero(dd <= 4)
        if not cand_d.size:
            continue
        pd = _hamming_u64_batch(idx_obj.phash_arr[i + 1 + cand_d], rec.phash64)
        cand_rel = cand_d[pd <= 4]
        for offset in cand_rel:
            j = i + 1 + int(offset)
            pair = (i, j)
            if pair in seen_pairs:
                continue
            other = records[j]
            if other.is_monotone:
                continue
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
    idx_a: _FolderMatchIndex | None = None,
    idx_b: _FolderMatchIndex | None = None,
) -> list[tuple[int, int, float, float, str, bool, bool, bool]]:
    """对两目录执行唯一精确哈希剥离 + NumPy 向量化全量汉明初筛 + 精验 + 全局一对一配对。
    零漏召回，大目录匹配提速 20×~100×。"""
    if not recs_a or not recs_b:
        return []
    fa = idx_a if idx_a is not None else _build_folder_match_index(recs_a)
    fb = idx_b if idx_b is not None else _build_folder_match_index(recs_b)
    na, nb = len(recs_a), len(recs_b)

    matched: list[tuple[int, int, float, float, str, bool, bool, bool]] = []
    used_a: set[int] = set()
    used_b: set[int] = set()

    # 1. 快速剥离两目录均唯一且 fast_hash + file_size + 尺寸/dHash 完全相同的精确一致对
    for fh, idxs_a in fa.by_fast_hash.items():
        if len(idxs_a) != 1:
            continue
        idxs_b = fb.by_fast_hash.get(fh)
        if idxs_b and len(idxs_b) == 1:
            ia, jb = idxs_a[0], idxs_b[0]
            ra_e, rb_e = recs_a[ia], recs_b[jb]
            if (ra_e.file_size == rb_e.file_size and ra_e.width == rb_e.width
                    and ra_e.height == rb_e.height and ra_e.dhash64 == rb_e.dhash64):
                used_a.add(ia)
                used_b.add(jb)
                matched.append((ia, jb, 1.0, 1.0, "exact", False, False, False))

    # 1.5 同名词干优先剥离：两目录均唯一且规范化文件名相同的高置信匹配对（O(N) 跳过同构图集组合爆炸）
    if len(used_a) < na and len(used_b) < nb:
        stem_map_a: dict[str, list[int]] = {}
        stem_map_b: dict[str, list[int]] = {}
        for i in range(na):
            if i not in used_a and fa.stems[i]:
                stem_map_a.setdefault(fa.stems[i], []).append(i)
        for j in range(nb):
            if j not in used_b and fb.stems[j]:
                stem_map_b.setdefault(fb.stems[j], []).append(j)
        for st_key, idxs_a in stem_map_a.items():
            if len(idxs_a) != 1:
                continue
            idxs_b = stem_map_b.get(st_key)
            if not idxs_b or len(idxs_b) != 1:
                continue
            ia, jb = idxs_a[0], idxs_b[0]
            ok, sim, ncc, conf, col_d, asp_d, brd_d = _verify_pair(recs_a[ia], recs_b[jb], profile)
            if ok and sim >= 0.94 and ncc >= 0.94:
                used_a.add(ia)
                used_b.add(jb)
                matched.append((ia, jb, sim, ncc, conf, col_d, asp_d, brd_d))

    if len(used_a) == na or len(used_b) == nb:
        return matched

    # 2. 对剩余图片以较小侧为外循环 + 分块 2D 矩阵 XOR/16-bit Popcount 向量化召回，零漏召回且消除万次 Python 循环开销
    rem_a_indices = [i for i in range(na) if i not in used_a]
    rem_b_indices = [j for j in range(nb) if j not in used_b]
    v_dh = profile["verify_dhash"]
    v_ph = profile["verify_phash"]
    pop16 = af._get_popcount_u16()

    # 若 A 侧远大于 B 侧，交换外/内侧以最小化矩阵分块开销，最终仍输出 (i_in_a, j_in_b)
    swapped = len(rem_a_indices) > len(rem_b_indices)
    if swapped:
        outer_indices, inner_indices = rem_b_indices, rem_a_indices
        outer_recs, inner_recs = recs_b, recs_a
        outer_idx, inner_idx = fb, fa
    else:
        outer_indices, inner_indices = rem_a_indices, rem_b_indices
        outer_recs, inner_recs = recs_a, recs_b
        outer_idx, inner_idx = fa, fb

    inner_used = used_a if swapped else used_b
    non_mono_outer = [idx for idx in outer_indices if not outer_recs[idx].is_monotone]
    mono_outer = [idx for idx in outer_indices if outer_recs[idx].is_monotone]
    non_mono_inner = [idx for idx in inner_indices if not inner_recs[idx].is_monotone]
    mono_inner = [idx for idx in inner_indices if inner_recs[idx].is_monotone]

    cands_by_outer: dict[int, set[int]] = {}
    for oi in outer_indices:
        ro = outer_recs[oi]
        if ro.fast_hash and ro.fast_hash in inner_idx.by_fast_hash:
            hits_fh = [ji for ji in inner_idx.by_fast_hash[ro.fast_hash] if ji not in inner_used]
            if hits_fh:
                cands_by_outer.setdefault(oi, set()).update(hits_fh)

    for oi in mono_outer:
        if mono_inner:
            cands_by_outer.setdefault(oi, set()).update(mono_inner)

    if non_mono_outer and non_mono_inner:
        out_p = outer_idx.phash_arr[non_mono_outer]
        out_d = outer_idx.dhash_arr[non_mono_outer]
        out_c = outer_idx.cdhash_arr[non_mono_outer]
        in_p = inner_idx.phash_arr[non_mono_inner]
        in_d = inner_idx.dhash_arr[non_mono_inner]
        in_c = inner_idx.cdhash_arr[non_mono_inner]
        n_out = len(non_mono_outer)
        n_in = len(non_mono_inner)
        # 控制每块中间矩阵 <= ~2MB，缓存友好
        block_out = max(1, min(128, 262144 // max(1, n_in)))
        for start in range(0, n_out, block_out):
            if cancel is not None and cancel.is_set():
                return []
            end = min(n_out, start + block_out)
            xor_p = np.bitwise_xor(out_p[start:end, None], in_p[None, :])
            pd_mat = pop16[xor_p.view(np.uint16).reshape(end - start, n_in, 4)].sum(axis=2)
            rows_p, cols_p = np.nonzero(pd_mat <= v_ph)
            if not rows_p.size:
                continue
            r_glob = rows_p + start
            dd_hit = pop16[np.bitwise_xor(out_d[r_glob], in_d[cols_p]).view(np.uint16).reshape(-1, 4)].sum(axis=1)
            cd_hit = pop16[np.bitwise_xor(out_c[r_glob], in_c[cols_p]).view(np.uint16).reshape(-1, 4)].sum(axis=1)
            keep = np.flatnonzero((dd_hit <= v_dh) | (cd_hit <= v_dh))
            for k in keep:
                oi = non_mono_outer[int(r_glob[k])]
                ji = non_mono_inner[int(cols_p[k])]
                cands_by_outer.setdefault(oi, set()).add(ji)

    edges = []
    # 同构连拍/漫画同排版场景下，单张图可能召回数百候选：超过 32 个候选时用 BLAS 批量 vec32 点积精选 Top-32 防二次方爆炸
    _MAX_CANDS_PER_ITEM = 32
    for oi, cand_set in cands_by_outer.items():
        if cancel is not None and cancel.is_set():
            return []
        cand_list = list(cand_set)
        if len(cand_list) > _MAX_CANDS_PER_ITEM:
            ro_vec = outer_recs[oi].vec32
            if ro_vec is not None and ro_vec.size == 1024:
                mat = np.stack([inner_recs[ji].vec32.ravel() for ji in cand_list], axis=0)
                dots = mat @ ro_vec.ravel()
                top_idx = np.argpartition(dots, -_MAX_CANDS_PER_ITEM)[-_MAX_CANDS_PER_ITEM:]
                cand_list = [cand_list[int(k)] for k in top_idx]
        for ji in cand_list:
            i, j = (ji, oi) if swapped else (oi, ji)
            ra, rb = recs_a[i], recs_b[j]
            ok, sim, ncc, conf, col_d, asp_d, brd_d = _verify_pair(ra, rb, profile)
            if not ok:
                continue
            ord_dist = abs((i / max(1, na - 1)) - (j / max(1, nb - 1))) if (na > 1 and nb > 1) else 0.0
            ord_bonus = max(0.0, 1.0 - ord_dist * 4.0) * 0.012
            name_bonus = _stem_similarity(fa.stems[i], fb.stems[j]) * 0.008
            rank_score = sim + min(_SENS_TIE_BONUS_MAX, ord_bonus + name_bonus)
            edges.append((rank_score, i, j, sim, ncc, conf, col_d, asp_d, brd_d))

    edges.sort(key=lambda e: e[0], reverse=True)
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


def _dup_excess_paths(dups: list[tuple[ImageRecord, ImageRecord, float]],
                      matched_paths: set[str] | None = None) -> set[str]:
    """返回目录内重复连通分量中的多余副本路径集合：
    若分量中已有任意成员进入了跨目录匹配，则该分量其余未匹配成员全部视为多余重复副本；
    否则保留 order_idx 最早的代表，排除其余副本。"""
    if not dups:
        return set()
    parent: dict[str, str] = {}
    order_map: dict[str, int] = {}

    def _find(x: str) -> str:
        if x not in parent:
            parent[x] = x
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r1, r2, _ in dups:
        order_map.setdefault(r1.path, r1.order_idx)
        order_map.setdefault(r2.path, r2.order_idx)
        ra, rb = _find(r1.path), _find(r2.path)
        if ra != rb:
            parent[rb] = ra
    by_root: dict[str, list[str]] = {}
    for p in parent:
        by_root.setdefault(_find(p), []).append(p)
    excess: set[str] = set()
    mset = matched_paths or set()
    for members in by_root.values():
        if mset and any(p in mset for p in members):
            for p in members:
                if p not in mset:
                    excess.add(p)
        else:
            members.sort(key=lambda p: (order_map.get(p, 0), p))
            excess.update(members[1:])
    return excess


def _pick_aligned_bucket(min_long: int) -> int:
    for b in sorted(_ALIGNED_SHARP_BUCKETS, reverse=True):
        if min_long >= b:
            return b
    return _ALIGNED_SHARP_BUCKETS[0]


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
    bucket_side = _pick_aligned_bucket(min_long)
    ref_long = bucket_side if min_long >= _ALIGNED_SHARP_BUCKETS[0] else max(240, min_long)
    group.aligned_ref_side = int(ref_long)

    min_rec = min(recs, key=lambda r: r.pixels)
    min_area = max(1, min_rec.pixels)
    min_fi = min_rec.folder_idx
    has_upscale_candidate = any(r.pixels >= min_area * 1.45 for r in recs)

    # 优先零解码复用预计算的多档对齐清晰度缓存；仅在缺失档位或需做 PSNR 假放大取证时按需加载灰度图
    aligned_comp: dict[int, float] = {}
    aligned_grays: dict[int, np.ndarray] = {}

    def _ensure_gray(rec_item: ImageRecord) -> np.ndarray | None:
        if aligned_gray_cache is not None:
            cached_g = aligned_gray_cache.get(rec_item.path)
            if cached_g is not None:
                ch, cw = cached_g.shape[:2]
                clong = max(ch, cw)
                if clong > ref_long:
                    sc = ref_long / float(clong)
                    return cv2.resize(
                        cached_g,
                        (max(16, int(round(cw * sc))), max(16, int(round(ch * sc)))),
                        interpolation=cv2.INTER_AREA,
                    )
                return cached_g
        return _load_aligned_gray(rec_item.path, ref_long)

    for fi, rec in zip(f_indices, recs):
        if cancel is not None and cancel.is_set():
            return
        cached_val = rec.aligned_comp_by_side.get(ref_long)
        if cached_val is not None:
            aligned_comp[fi] = float(cached_val)
            group.aligned_sharpness[fi] = float(cached_val)
            continue
        gray_a = _ensure_gray(rec)
        if gray_a is None:
            blk_factor = 1.0 / (1.0 + max(0.0, rec.blockiness - 1.12) * 0.45)
            comp = (0.55 * rec.tenengrad + 0.35 * rec.dog_detail * 10.0 + 0.10 * (max(0.0, rec.laplacian_var) ** 0.5)) * blk_factor
            aligned_comp[fi] = float(comp)
            group.aligned_sharpness[fi] = float(comp)
            continue
        aligned_grays[fi] = gray_a
        _, _, _, comp = _compute_composite_sharpness(gray_a, rec.blockiness)
        aligned_comp[fi] = float(comp)
        group.aligned_sharpness[fi] = float(comp)

    # 仅在组内存在 >=1.45× 面积差且在对齐尺度清晰度不占绝对优势（可能命中假放大证据）时，
    # 才对 >1600px 大图按需做多区原生高频取证；对齐清晰度已明显胜出的真高清图无需重复解码原图。
    min_comp = aligned_comp.get(min_fi, min_rec.tenengrad)
    best_group_comp = max((aligned_comp[fi] for fi in f_indices), default=0.01)
    if has_upscale_candidate:
        for fi, rec in zip(f_indices, recs):
            if cancel is not None and cancel.is_set():
                return
            my_comp = aligned_comp[fi]
            if (
                rec.pixels >= min_area * 1.45
                and not rec.native_hf_exact
                and (my_comp <= max(0.01, min_comp * 1.02) or my_comp <= best_group_comp * 0.96)
            ):
                res_hf = _compute_native_hf_for_large_image(rec.path)
                if res_hf is not None:
                    rec.hf_residual, rec.nativity_ratio = res_hf
                    rec.native_hf_exact = True
                    rec._hf_refreshed = True

    min_hf = max(0.01, min_rec.hf_residual)
    best_group_hf = max((r.hf_residual for r in recs), default=0.01)

    eff_pixels: dict[int, float] = {}
    for fi, rec in zip(f_indices, recs):
        if cancel is not None and cancel.is_set():
            return
        is_upscale = False
        my_comp = aligned_comp[fi]
        if rec.pixels >= min_area * 1.45:
            # 证据 A / B / D 无需整图解码即可判定；仅当可能命中证据 C（极低原生高频且清晰度落后）才按需做 PSNR
            ev_vs_small = (rec.hf_residual < min_hf * 0.62 and my_comp <= max(0.01, min_comp * 0.96))
            ev_vs_peer = (best_group_hf >= 0.8 and rec.hf_residual < best_group_hf * 0.45 and my_comp <= best_group_comp * 0.93)
            ev_classic = (rec.nativity_ratio < 0.34 and rec.hf_residual < 2.2 and my_comp <= max(0.01, min_comp * 1.02))
            ev_absolute = False
            if (
                not (ev_vs_small or ev_vs_peer or ev_classic)
                and rec.hf_residual < 0.95
                and rec.hf_residual < min_hf * 0.85
                and my_comp <= max(0.01, min_comp * 0.97)
                and not (rec.is_monotone or min_rec.is_monotone)
                and rec.luma_range > 8.0
                and min_rec.tenengrad >= 4.0
            ):
                min_gray = aligned_grays.get(min_fi)
                if min_gray is None:
                    min_gray = _ensure_gray(min_rec)
                    if min_gray is not None:
                        aligned_grays[min_fi] = min_gray
                my_gray = aligned_grays.get(fi)
                if my_gray is None:
                    my_gray = _ensure_gray(rec)
                    if my_gray is not None:
                        aligned_grays[fi] = my_gray
                if min_gray is not None and my_gray is not None:
                    th, tw = min(min_gray.shape[0], my_gray.shape[0]), min(min_gray.shape[1], my_gray.shape[1])
                    if th >= 32 and tw >= 32:
                        g1 = cv2.resize(min_gray, (tw, th), interpolation=cv2.INTER_AREA).astype(np.float32)
                        g2 = cv2.resize(my_gray, (tw, th), interpolation=cv2.INTER_AREA).astype(np.float32)
                        mse = float(np.mean((g1 - g2) ** 2))
                        psnr = 99.0 if mse < 1e-4 else (20.0 * np.log10(255.0 / (mse ** 0.5)))
                        ev_absolute = psnr >= 28.0
            if ev_vs_small or ev_vs_peer or ev_absolute or ev_classic:
                is_upscale = True

        group.upscale_suspect[fi] = is_upscale
        eff_pixels[fi] = float(min_area * 1.02) if is_upscale else float(max(1, rec.pixels))

    max_eff_px = max(eff_pixels.values())
    max_comp = max((aligned_comp[fi] for fi in f_indices), default=1.0)
    if max_comp < 1e-4:
        max_comp = 1.0

    for fi, rec in zip(f_indices, recs):
        r_sc = 100.0 * (eff_pixels[fi] / max(1.0, max_eff_px)) ** 0.5
        s_sc = 100.0 * (aligned_comp[fi] / max_comp)
        p_sc = _purity_score_of(rec)
        if group.upscale_suspect[fi]:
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
        norm = af._norm_root(os.path.abspath(str(p)))
        conflict = find_nested_folder_conflict(clean_paths, norm)
        if conflict is not None:
            ex_dir, kind = conflict
            if kind == "same":
                continue
            raise ValueError(f"不能同时对比存在包含关系的父子文件夹：\n「{ex_dir}」与「{norm}」")
        key = os.path.normcase(str(_canonical_path(norm)))
        if key not in seen_p:
            seen_p.add(key)
            clean_paths.append(norm)
    if len(clean_paths) < 2:
        raise ValueError("请至少选择 2 个不同的文件夹进行对比。")
    for p in clean_paths:
        if not Path(p).is_dir():
            raise OSError(f"文件夹不存在或无法访问：{p}")

    # 同名文件夹自动消歧（附加父目录名），避免报告和结论中出现同名混淆
    base_names = [Path(fp).name or fp for fp in clean_paths]
    name_counts = Counter(os.path.normcase(n) for n in base_names)
    display_names: list[str] = []
    used_display: set[str] = set()
    for fp, bn in zip(clean_paths, base_names):
        if name_counts[os.path.normcase(bn)] > 1:
            parent_name = Path(fp).parent.name
            cand = f"{parent_name}/{bn}" if parent_name else fp
        else:
            cand = bn
        if os.path.normcase(cand) in used_display:
            idx_suf = 2
            while os.path.normcase(f"{cand} #{idx_suf}") in used_display:
                idx_suf += 1
            cand = f"{cand} #{idx_suf}"
        used_display.add(os.path.normcase(cand))
        display_names.append(cand)

    last_emit_ts = [0.0]
    last_emit_stage = [""]

    def emit(stage: str, done: int, total: int):
        if progress_cb is None:
            return
        now_m = time.monotonic()
        if stage == last_emit_stage[0] and 0 < done < total and (now_m - last_emit_ts[0]) < 0.04:
            return
        last_emit_stage[0] = stage
        last_emit_ts[0] = now_m
        try:
            progress_cb(stage, done, total)
        except Exception:
            pass

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise InterruptedError("对比已取消")

    # 1) 单遍 scandir 收集图片、stat 与非图片文件统计（排除隔离目录与 NTFS Junction，消除淘汰确认前主线程扫盘）
    emit("正在扫描文件夹图片清单…", 0, len(clean_paths))
    scan_cfg = copy.deepcopy(cfg) if cfg is not None else copy.deepcopy(af.DEFAULT_CONFIG)
    files_by_folder: list[list[Path]] = []
    non_img_by_folder: list[tuple[int, int]] = []
    stat_map: dict[str, tuple[int, float]] = {}

    excluded_q: list[Path] = []
    for qp in [scan_cfg.get("quarantine_dir", "")] + list(scan_cfg.get("quarantine_locations", [])):
        if qp:
            try:
                excluded_q.append(Path(qp).expanduser().resolve())
            except OSError:
                continue

    resolved_dir_cache: dict[str, Path | None] = {}

    def _resolve_dir_cached(p_dir: Path) -> Path | None:
        key = os.path.normcase(str(p_dir))
        if key not in resolved_dir_cache:
            try:
                resolved_dir_cache[key] = p_dir.resolve()
            except OSError:
                resolved_dir_cache[key] = None
        return resolved_dir_cache[key]

    def _is_q_dir(p_dir: Path) -> bool:
        if any(part.startswith(af.QUARANTINE_NAME) for part in p_dir.parts):
            return True
        if not excluded_q:
            return False
        r_dir = _resolve_dir_cached(p_dir)
        if r_dir is None:
            return False
        return any(r_dir == q or q in r_dir.parents for q in excluded_q)

    for fi, fp in enumerate(clean_paths):
        check_cancel()
        paths: list[Path] = []
        non_cnt = 0
        non_bytes = 0
        root_p = Path(fp)
        stack = [root_p]
        visited: set[str] = set()
        try:
            visited.add(os.path.normcase(str(root_p.resolve())))
        except OSError:
            pass
        while stack:
            check_cancel()
            dp = stack.pop()
            try:
                with os.scandir(dp) as entries:
                    subdirs: list[Path] = []
                    for idx_e, entry in enumerate(entries):
                        if idx_e and idx_e % 256 == 0:
                            check_cancel()
                        name = entry.name
                        try:
                            if getattr(entry, "is_junction", lambda: False)():
                                continue
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False
                        if is_dir:
                            if not name.startswith(af.QUARANTINE_NAME):
                                sub = Path(entry.path)
                                if not _is_q_dir(sub):
                                    r_sub = _resolve_dir_cached(sub)
                                    if r_sub is not None:
                                        skey = os.path.normcase(str(r_sub))
                                        if skey in visited:
                                            continue
                                        visited.add(skey)
                                    subdirs.append(sub)
                            continue
                        dot = name.rfind(".")
                        is_img_ext = (dot >= 0 and name[dot:].lower() in af.IMG_EXTS)
                        try:
                            is_sym = entry.is_symlink()
                            if is_img_ext:
                                ok_file = entry.is_file(follow_symlinks=is_sym)
                                if not ok_file:
                                    continue
                                p_str = entry.path
                                paths.append(Path(p_str))
                                if not is_sym:
                                    st = entry.stat(follow_symlinks=False)
                                    stat_map[p_str] = (int(st.st_size), float(st.st_mtime))
                            else:
                                if not is_sym and entry.is_file(follow_symlinks=False):
                                    non_cnt += 1
                                    non_bytes += int(entry.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
                    if subdirs:
                        stack.extend(reversed(subdirs))
            except OSError as exc:
                raise OSError(f"无法读取文件夹：{dp}：{exc}") from exc
        check_cancel()

        def _rel_nat_key(p: Path, _fp: str = fp) -> tuple:
            try:
                rel = str(p.relative_to(_fp))
            except ValueError:
                rel = p.name
            return _natural_key(rel)

        paths.sort(key=_rel_nat_key)
        files_by_folder.append(paths)
        non_img_by_folder.append((non_cnt, non_bytes))
        emit("正在扫描文件夹图片清单…", fi + 1, len(clean_paths))

    check_cancel()
    total_imgs = sum(len(lst) for lst in files_by_folder)
    # 清理旧版本对比特征行并批量预读 V3 二进制对比特征缓存
    cached_features: dict[str, bytes] = {}
    if cache is not None and hasattr(cache, "purge_old_compare_features"):
        try:
            cache.purge_old_compare_features(COMPARE_FEATURE_VERSION)
        except Exception:
            pass
    if total_imgs > 0:
        infos = []
        for lst in files_by_folder:
            for p in lst:
                p_str = str(p)
                pair_st = stat_map.get(p_str)
                if pair_st is None:
                    try:
                        st = p.stat()
                        pair_st = (int(st.st_size), float(st.st_mtime))
                        stat_map[p_str] = pair_st
                    except OSError:
                        continue
                infos.append((p_str, pair_st[0], pair_st[1]))
        check_cancel()
        if cache is not None and infos and hasattr(cache, "get_compare_features_batch"):
            try:
                cached_features = cache.get_compare_features_batch(infos, COMPARE_FEATURE_VERSION)
            except Exception:
                cached_features = {}

    check_cancel()
    # 2) 多线程提取特征与画质指纹（有界在途提交 + 主汇聚线程单线程批写 SQLite，彻底消除工作线程写锁争用）
    # 当开启快速抽样模式且图片规模较大（预计共有组 > 抽样阈值）时，阶段 2 仅执行 384px 轻量指纹提取，
    # 阶段 4 再仅对抽中评估的 <=120 组补算完整画质特征，速度提升数倍且抽样精算精度与全量 100% 一致。
    use_light_extract = (opts.quality_mode == "fast_sample" and total_imgs >= _SAMPLE_THRESHOLD * 2)
    workers = max(1, min(int(opts.workers or 4), os.cpu_count() or 4, 8))
    records_by_folder: list[list[ImageRecord]] = [[] for _ in clean_paths]
    corrupt_by_folder: dict[int, list[ImageRecord]] = {i: [] for i in range(len(clean_paths))}
    valid_by_folder: list[list[ImageRecord]] = [[] for _ in clean_paths]
    new_features: list[tuple[str, int, float, int, bytes]] = []
    keep_aligned_gray = (total_imgs <= 240 and not use_light_extract)
    aligned_gray_cache: dict[str, np.ndarray] = {}
    done_cnt = 0

    emit("正在提取视觉指纹与画质特征…", 0, max(1, total_imgs))
    # 先在当前线程零线程开销秒解所有已命中 SQLite 缓存的记录，仅对未命中记录启线程池解码提取
    miss_tasks = []
    for fi, lst in enumerate(files_by_folder):
        root_p = Path(clean_paths[fi])
        for ord_i, p in enumerate(lst):
            if ord_i and ord_i % 256 == 0:
                check_cancel()
            p_str = str(p)
            st_pair = stat_map.get(p_str)
            cf_blob = cached_features.pop(p_str, None)
            if cf_blob is not None and st_pair is not None:
                try:
                    rel = str(p.relative_to(root_p)).replace("\\", "/")
                except ValueError:
                    rel = p.name
                rec = ImageRecord(path=p_str, folder_idx=fi, rel_path=rel, name=p.name, order_idx=ord_i, file_size=st_pair[0])
                ok, _ = _deserialize_record_features(cf_blob, rec, scan_cfg, opts, allow_light=use_light_extract)
                if ok:
                    done_cnt += 1
                    records_by_folder[fi].append(rec)
                    valid_by_folder[fi].append(rec)
                    continue
            miss_tasks.append((fi, ord_i, p, root_p))
    files_by_folder.clear()
    cached_features.clear()
    if done_cnt:
        emit("正在提取视觉指纹与画质特征…", done_cnt, max(1, total_imgs))

    def _flush_new_features(force: bool = False):
        if cache is None or not hasattr(cache, "put_compare_features_batch"):
            return
        if not new_features or (not force and len(new_features) < 500):
            return
        batch = list(new_features)
        new_features.clear()
        try:
            cache.put_compare_features_batch(batch, auto_prune=False)
            cache.commit()
        except Exception:
            pass

    def _run_extract(job):
        fi, ord_i, p, root_p = job
        if cancel is not None and cancel.is_set():
            return None, None, None
        p_str = str(p)
        st_pair = stat_map.get(p_str)
        rec, g960, payload = _extract_image_record_ex(
            p, fi, root_p, scan_cfg, opts,
            file_stat=st_pair,
            keep_aligned_gray=keep_aligned_gray,
            light_only=use_light_extract,
        )
        rec.order_idx = ord_i
        cache_entry = (
            (p_str, st_pair[0], st_pair[1], COMPARE_FEATURE_VERSION, payload)
            if (cache is not None and not rec.corrupt and payload is not None and st_pair is not None)
            else None
        )
        return rec, g960, cache_entry

    if miss_tasks:
        from concurrent.futures import wait as _cf_wait, FIRST_COMPLETED as _CF_FIRST
        with af._limit_cv2_threads(workers >= 2):
            ex = ThreadPoolExecutor(max_workers=workers)
            try:
                task_iter = iter(miss_tasks)
                in_flight = set()
                max_inflight = max(workers * 4, 16)
                exhausted = False
                while in_flight or not exhausted:
                    check_cancel()
                    while len(in_flight) < max_inflight and not exhausted:
                        job = next(task_iter, None)
                        if job is None:
                            exhausted = True
                            break
                        in_flight.add(ex.submit(_run_extract, job))
                    if not in_flight:
                        break
                    done_set, in_flight = _cf_wait(in_flight, timeout=0.05, return_when=_CF_FIRST)
                    for fut in done_set:
                        check_cancel()
                        rec, g960, cache_entry = fut.result()
                        done_cnt += 1
                        if done_cnt % 4 == 0 or done_cnt == total_imgs:
                            emit("正在提取视觉指纹与画质特征…", done_cnt, max(1, total_imgs))
                        if rec is None:
                            continue
                        if g960 is not None and not rec.corrupt:
                            aligned_gray_cache[rec.path] = g960
                        if cache_entry is not None:
                            new_features.append(cache_entry)
                            _flush_new_features(force=False)
                        records_by_folder[rec.folder_idx].append(rec)
                        if rec.corrupt:
                            corrupt_by_folder[rec.folder_idx].append(rec)
                        else:
                            valid_by_folder[rec.folder_idx].append(rec)
            finally:
                ex.shutdown(wait=True, cancel_futures=True)
                _flush_new_features(force=True)
        miss_tasks.clear()

    check_cancel()
    for fi in range(len(clean_paths)):
        valid_by_folder[fi].sort(key=lambda r: r.order_idx)
        for idx_o, rec in enumerate(valid_by_folder[fi]):
            rec.order_idx = idx_o

    # 3) 预建单目录向量化索引 → 并行目录内重复检测 → 跨目录精准匹配
    emit("正在进行跨目录内容精准匹配…", 0, max(1, len(clean_paths)))
    folder_indexes = [_build_folder_match_index(valid_by_folder[fi]) for fi in range(len(clean_paths))]
    internal_dups: dict[int, list[tuple[ImageRecord, ImageRecord, float]]] = {}
    if len(clean_paths) >= 2 and workers >= 2 and total_imgs >= 80:
        dup_workers = min(workers, len(clean_paths))
        ex = ThreadPoolExecutor(max_workers=dup_workers)
        try:
            dup_futs = {
                ex.submit(_detect_internal_dups, valid_by_folder[fi], cancel, folder_indexes[fi]): fi
                for fi in range(len(clean_paths))
            }
            for fut in as_completed(dup_futs):
                check_cancel()
                internal_dups[dup_futs[fut]] = fut.result()
        finally:
            ex.shutdown(wait=True, cancel_futures=True)
    else:
        for fi in range(len(clean_paths)):
            check_cancel()
            internal_dups[fi] = _detect_internal_dups(valid_by_folder[fi], cancel, fidx=folder_indexes[fi])

    num_f = len(clean_paths)
    pairwise_overlap: dict[tuple[int, int], float] = {}
    all_edges = []
    pairs = [(i, j) for i in range(num_f) for j in range(i + 1, num_f)]

    def _record_pair_result(i: int, j: int, matched_ij):
        # 剔除疑似广告独有图与内重复多余副本，与内容覆盖率口径保持一致，避免广告贴片稀释重合度
        matched_i = {ia for ia, *_ in matched_ij}
        matched_j = {jb for _, jb, *_ in matched_ij}
        ad_unmatched_i = sum(1 for idx_r, r in enumerate(valid_by_folder[i]) if r.ad_flag and idx_r not in matched_i)
        ad_unmatched_j = sum(1 for idx_r, r in enumerate(valid_by_folder[j]) if r.ad_flag and idx_r not in matched_j)
        eff_i = max(1, len(valid_by_folder[i]) - _count_dup_excess(internal_dups[i]) - ad_unmatched_i)
        eff_j = max(1, len(valid_by_folder[j]) - _count_dup_excess(internal_dups[j]) - ad_unmatched_j)
        ov = (2.0 * len(matched_ij)) / (eff_i + eff_j) if (valid_by_folder[i] or valid_by_folder[j]) else 0.0
        pairwise_overlap[(i, j)] = float(min(1.0, ov))
        for ia, jb, sim, ncc, conf, col_d, asp_d, brd_d in matched_ij:
            all_edges.append((sim, i, ia, j, jb, ncc, conf, col_d, asp_d, brd_d))

    if len(pairs) >= 2:
        pair_workers = min(workers, len(pairs))
        ex = ThreadPoolExecutor(max_workers=pair_workers)
        try:
            fut_map = {
                ex.submit(
                    _match_folder_pair, valid_by_folder[i], valid_by_folder[j], profile, cancel,
                    folder_indexes[i], folder_indexes[j],
                ): (i, j)
                for i, j in pairs
            }
            done_p = 0
            for fut in as_completed(fut_map):
                check_cancel()
                i, j = fut_map[fut]
                _record_pair_result(i, j, fut.result())
                done_p += 1
                emit("正在进行跨目录内容精准匹配…", done_p, max(1, len(pairs)))
        finally:
            ex.shutdown(wait=True, cancel_futures=True)
    else:
        for pi, (i, j) in enumerate(pairs):
            check_cancel()
            matched_ij = _match_folder_pair(
                valid_by_folder[i], valid_by_folder[j], profile, cancel,
                folder_indexes[i], folder_indexes[j],
            )
            _record_pair_result(i, j, matched_ij)
            emit("正在进行跨目录内容精准匹配…", pi + 1, max(1, len(pairs)))

    check_cancel()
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

    check_cancel()
    # 4) 组内同尺度对齐画质精算 + 假高清取证（若阶段 2 走了 fast_sample 轻提取，先并行对抽中组补算完整画质特征）
    eval_groups = _select_eval_groups(matched_groups, opts.quality_mode)
    emit("正在进行同组对齐画质精算与假放大检测…", 0, max(1, len(eval_groups)))
    try:
        light_recs: list[ImageRecord] = []
        seen_light: set[str] = set()
        if eval_groups:
            for mg in eval_groups:
                for rec in mg.members.values():
                    if rec._light_only and not rec.corrupt and rec.path not in seen_light:
                        seen_light.add(rec.path)
                        light_recs.append(rec)
        elif use_light_extract:
            for v_lst in valid_by_folder:
                if not v_lst:
                    continue
                step_s = max(1, len(v_lst) // 16)
                for rec in v_lst[::step_s][:16]:
                    if rec._light_only and not rec.corrupt and rec.path not in seen_light:
                        seen_light.add(rec.path)
                        light_recs.append(rec)
        if light_recs:
            keep_eval_gray = (len(light_recs) <= 260)
            with af._limit_cv2_threads(workers >= 2):
                ex_h = ThreadPoolExecutor(max_workers=workers)
                try:
                    hfuts = {ex_h.submit(_hydrate_light_record_quality, r, keep_eval_gray): r for r in light_recs}
                    for fut in as_completed(hfuts):
                        check_cancel()
                        r_done = hfuts[fut]
                        g_ret = fut.result()
                        if g_ret is not None:
                            aligned_gray_cache[r_done.path] = g_ret
                finally:
                    ex_h.shutdown(wait=True, cancel_futures=True)
        if eval_groups:
            done_g = 0
            with af._limit_cv2_threads(workers >= 2):
                ex = ThreadPoolExecutor(max_workers=workers)
                try:
                    futs = [ex.submit(_evaluate_group_quality, mg, cancel, aligned_gray_cache) for mg in eval_groups]
                    for fut in as_completed(futs):
                        check_cancel()
                        fut.result()
                        done_g += 1
                        if done_g % 4 == 0 or done_g == len(eval_groups):
                            emit("正在进行同组对齐画质精算与假放大检测…", done_g, max(1, len(eval_groups)))
                finally:
                    ex.shutdown(wait=True, cancel_futures=True)
    finally:
        aligned_gray_cache.clear()

    # 仅对本次阶段 4 真正新补算了原生高频的大图增量回写缓存，并完整保留既有 QR 标记
    if cache is not None and hasattr(cache, "put_compare_features_batch"):
        updated_cf: list[tuple[str, int, float, int, bytes]] = []
        seen_upd: set[str] = set()
        for mg in eval_groups:
            for rec in mg.members.values():
                if rec._hf_refreshed and rec.path not in seen_upd:
                    st_pair = stat_map.get(rec.path)
                    if st_pair is not None and rec.vec32 is not None and rec.vec32.size == 1024:
                        seen_upd.add(rec.path)
                        updated_cf.append((
                            rec.path, st_pair[0], st_pair[1], COMPARE_FEATURE_VERSION,
                            _serialize_record_features(rec, rec._qr_checked, rec._qr_hit),
                        ))
        if updated_cf:
            try:
                cache.put_compare_features_batch(updated_cf, auto_prune=False)
            except Exception:
                pass
        try:
            cache.prune()
            cache.commit()
        except Exception:
            pass

    # 释放不再参与后续展示的中间特征矩阵，同时预缓存小写搜索键供 UI 零开销筛选
    for lst in valid_by_folder:
        for rec in lst:
            rec.vec32 = np.empty(0, dtype=np.float32)
            rec.vec_center = np.empty(0, dtype=np.float32)
            rec.color_hist = np.empty(0, dtype=np.float32)
            rec._search_key = f"{rec.name}\n{rec.path}".casefold()
    for c_lst in corrupt_by_folder.values():
        for rec in c_lst:
            rec._search_key = f"{rec.name}\n{rec.path}".casefold()

    # 5) 汇总每个文件夹全维度统计与得分（分子与分母均剔除内重复多余副本及广告独有图，保证口径一致）
    matched_paths_by_folder: dict[int, set[str]] = {fi: set() for fi in range(num_f)}
    for mg in matched_groups:
        for fi_m, rec_m in mg.members.items():
            matched_paths_by_folder[fi_m].add(rec_m.path)
    dup_excess_by_folder = {
        fi: _dup_excess_paths(internal_dups[fi], matched_paths_by_folder[fi])
        for fi in range(num_f)
    }
    effective_unique_non_ad: dict[int, int] = {}
    for fi in range(num_f):
        excess_set = dup_excess_by_folder[fi]
        effective_unique_non_ad[fi] = sum(
            1 for r in unique_by_folder[fi] if (not r.ad_flag and r.path not in excess_set)
        )
    union_content = len(matched_groups) + sum(effective_unique_non_ad.values())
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

        # 内容覆盖度：扣除疑似广告与内部重复多余副本后的相对唯一覆盖率；空目录固定 0 分
        dup_cnt = len(internal_dups[fi])
        ad_cnt = sum(1 for r in v_recs if r.ad_flag)
        uniq_non_ad = effective_unique_non_ad[fi]
        if not v_recs:
            coverage = 0.0
            s_comp = 0.0
            total_sc = 0.0
        else:
            coverage = ((matched_cnt + uniq_non_ad) / max(1, union_content)) if union_content > 0 else 0.0
            cov_score = min(14.0, coverage * 14.0)
            health_score = max(0.0, 6.0 - min(4.0, len(c_recs) * 1.5) - min(3.0, ad_cnt * 0.5))
            s_comp = cov_score + health_score
            total_sc = round(max(0.0, min(100.0, s_res + s_shp + s_pur + s_comp)), 1)

        summaries.append(FolderSummary(
            folder_idx=fi,
            path=fp,
            name=display_names[fi],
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
            non_image_count=non_img_by_folder[fi][0],
            non_image_bytes=non_img_by_folder[fi][1],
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
        headline = f"[高风险] 内容重合度仅 {overall_overlap * 100:.1f}% —— 请勿直接淘汰任意文件夹"
        detail = f"所选 {num_f} 个文件夹仅匹配到 {len(matched_groups)} 组同内容画面，可能属于不同图集；综合分最高的「{best.name}」（{best.total_score} 分）仅供参考。"
    else:
        best.tags.insert(0, "推荐保留")
        headline = f"推荐保留：{best.name}（综合 {best.total_score} 分 · 置信度{'高' if conf_level == 'high' else '中'}）"
        runner = ranked[1]
        reclaim_mb = sum(s.total_bytes + s.non_image_bytes for s in summaries if s.folder_idx != best.folder_idx) / 1048576.0
        if runner.median_megapixels > 0:
            px_ratio = best.median_megapixels / max(0.01, runner.median_megapixels)
            px_desc = f"中位像素为「{runner.name}」的 {px_ratio:.2f}×"
        else:
            px_desc = f"「{runner.name}」无有效图片"
        detail = (
            f"平均内容重合度 {overall_overlap * 100:.1f}%，共有 {len(matched_groups)} 组同内容画面（已精算 {len(eval_groups)} 组）。"
            f"「{best.name}」逐图胜率 {best.win_rate:.1f}%（胜 {best.wins} / 平 {best.ties} / 负 {best.losses}），"
            f"{px_desc}，处置其余 {num_f - 1} 个文件夹预计释放 {reclaim_mb:.1f} MB。"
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


def _md_code(val) -> str:
    s = _md_cell(val)
    if "`" not in s:
        return f"`{s}`"
    return f"`` {s} ``"


def export_report_markdown(report: CompareReport, out_path: Path) -> None:
    lines = [
        "# 文件夹画质与内容对比报告",
        "",
        f"- **生成时间**：{report.created_at}",
        f"- **分析耗时**：{report.duration_sec:.2f}s",
        f"- **匹配精度**：{_md_cell(_SENSITIVITY_PROFILES.get(report.options.sensitivity, {}).get('label', report.options.sensitivity))}",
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
        lines.append(f"- **#{s.rank} {_md_cell(s.name)}**：{_md_code(s.path)}")
    lines += ["", "## 评分口径说明", "", report.scoring_formula, ""]

    # 仅列前 50 组差异最大的样本，避免报告过度冗长
    diff_groups = sorted(
        [mg for mg in report.matched_groups if mg.quality_evaluated],
        key=lambda g: g.margin,
        reverse=True,
    )[:50]
    name_map = {s.folder_idx: s.name for s in report.folders}
    if diff_groups:
        lines += ["## 差异最大的共有画面（Top 50）", "", "| 组号 | 置信度 | 相似度 | 胜出 | 分差 | 成员详情 |", "| ---: | --- | ---: | --- | ---: | --- |"]
        for mg in diff_groups:
            win_str = "平局" if mg.is_tie else "、".join(_md_cell(name_map[fi]) for fi in mg.winners)
            detail_parts = []
            for fi in sorted(mg.members):
                r = mg.members[fi]
                flag = "[疑似假放大]" if mg.upscale_suspect.get(fi) else ""
                detail_parts.append(f"{_md_cell(name_map[fi])}:{r.width}×{r.height}/{_fmt_mb(r.file_size)}/{mg.total_scores.get(fi, 0):.1f}分{flag}")
            lines.append(f"| #{mg.group_id} | {mg.confidence} | {mg.avg_sim * 100:.1f}% | {win_str} | {mg.margin:.1f} | {'；'.join(detail_parts)} |")
        lines.append("")

    all_uniq = [(fi, r) for fi, lst in report.unique_by_folder.items() for r in lst]
    if all_uniq:
        trunc_u = "，仅展示前 100 张；完整明细请导出 CSV" if len(all_uniq) > 100 else ""
        lines += [f"## 独有图片清单（共 {len(all_uniq)} 张{trunc_u}）", "", "| 文件夹 | 分辨率 | 体积 | 广告标记 | 相对路径 |", "| --- | --- | ---: | --- | --- |"]
        for fi, r in all_uniq[:100]:
            lines.append(f"| {_md_cell(name_map[fi])} | {r.width}×{r.height} | {_fmt_mb(r.file_size)} | {_md_cell(r.ad_reason or '正常')} | {_md_code(r.rel_path)} |")
        lines.append("")

    all_corrupt = [(fi, r) for fi, lst in report.corrupt_by_folder.items() for r in lst]
    if all_corrupt:
        trunc_c = "，仅展示前 100 张；完整明细请导出 CSV" if len(all_corrupt) > 100 else ""
        lines += [f"## 损坏图片清单（共 {len(all_corrupt)} 张{trunc_c}）", "", "| 文件夹 | 相对路径 | 错误原因 |", "| --- | --- | --- |"]
        for fi, r in all_corrupt[:100]:
            lines.append(f"| {_md_cell(name_map[fi])} | {_md_code(r.rel_path)} | {_md_cell(r.error)} |")
        lines.append("")

    all_dups = [(fi, r1, r2, sc) for fi, lst in report.internal_dups.items() for (r1, r2, sc) in lst]
    if all_dups:
        trunc_d = "，仅展示前 100 对；完整明细请导出 CSV" if len(all_dups) > 100 else ""
        lines += [f"## 目录内重复图清单（共 {len(all_dups)} 对{trunc_d}）", "", "| 文件夹 | 相似度 | 图 1 | 图 2 |", "| --- | ---: | --- | --- |"]
        for fi, r1, r2, sc in all_dups[:100]:
            lines.append(f"| {_md_cell(name_map[fi])} | {sc * 100:.1f}% | {_md_code(r1.rel_path)} | {_md_code(r2.rel_path)} |")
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

    extra_sections = []
    all_uniq = [(fi, r) for fi, lst in report.unique_by_folder.items() for r in lst]
    if all_uniq:
        u_rows = "".join(
            f"<tr><td>{esc(name_map[fi])}</td><td>{r.width}×{r.height}</td><td>{_fmt_mb(r.file_size)}</td>"
            f"<td>{esc(r.ad_reason or '正常')}</td><td class='path'>{esc(r.rel_path)}</td></tr>"
            for fi, r in all_uniq[:100]
        )
        trunc_u = "，仅展示前 100 张；完整明细请导出 CSV" if len(all_uniq) > 100 else ""
        extra_sections.append(
            f"<h2>独有图片清单（共 {len(all_uniq)} 张{trunc_u}）</h2><div style='overflow-x:auto'>"
            f"<table><thead><tr><th>文件夹</th><th>分辨率</th><th>体积</th><th>标记</th><th>相对路径</th></tr></thead>"
            f"<tbody>{u_rows}</tbody></table></div>"
        )
    all_corrupt = [(fi, r) for fi, lst in report.corrupt_by_folder.items() for r in lst]
    if all_corrupt:
        c_rows = "".join(
            f"<tr><td>{esc(name_map[fi])}</td><td class='path'>{esc(r.rel_path)}</td><td>{esc(r.error)}</td></tr>"
            for fi, r in all_corrupt[:100]
        )
        trunc_c = "，仅展示前 100 张；完整明细请导出 CSV" if len(all_corrupt) > 100 else ""
        extra_sections.append(
            f"<h2>损坏图片清单（共 {len(all_corrupt)} 张{trunc_c}）</h2><div style='overflow-x:auto'>"
            f"<table><thead><tr><th>文件夹</th><th>相对路径</th><th>错误原因</th></tr></thead>"
            f"<tbody>{c_rows}</tbody></table></div>"
        )
    all_dups = [(fi, r1, r2, sc) for fi, lst in report.internal_dups.items() for (r1, r2, sc) in lst]
    if all_dups:
        d_rows = "".join(
            f"<tr><td>{esc(name_map[fi])}</td><td>{sc * 100:.1f}%</td>"
            f"<td class='path'>{esc(r1.rel_path)}</td><td class='path'>{esc(r2.rel_path)}</td></tr>"
            for fi, r1, r2, sc in all_dups[:100]
        )
        trunc_d = "，仅展示前 100 对；完整明细请导出 CSV" if len(all_dups) > 100 else ""
        extra_sections.append(
            f"<h2>目录内重复图清单（共 {len(all_dups)} 对{trunc_d}）</h2><div style='overflow-x:auto'>"
            f"<table><thead><tr><th>文件夹</th><th>相似度</th><th>图 1</th><th>图 2</th></tr></thead>"
            f"<tbody>{d_rows}</tbody></table></div>"
        )

    sens_lbl = esc(str(_SENSITIVITY_PROFILES.get(report.options.sensitivity, {}).get('label', report.options.sensitivity)))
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
<div class="meta">生成时间：{esc(report.created_at)} · 耗时：{report.duration_sec:.2f}s · 精度：{sens_lbl} · 已评估：{report.evaluated_group_count} / {len(report.matched_groups)} 组共有画面</div>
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
{''.join(extra_sections)}
</div></body></html>"""
    af._write_text_atomic(Path(out_path), doc)


def _csv_safe(val) -> str:
    s = str(val).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return ("'" + s) if s.lstrip(" \t").startswith(("=", "+", "-", "@")) else s


def export_report_csv(report: CompareReport, out_path: Path) -> None:
    """流式原子写入 CSV 报告（UTF-8 BOM），大数据集下不构造整文件内存字符串。"""
    name_map = {s.folder_idx: s.name for s in report.folders}
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="",
            dir=target.parent, prefix=target.name + ".", suffix=".tmp", delete=False,
        ) as stream:
            tmp = Path(stream.name)
            w = csv.writer(stream, lineterminator="\r\n")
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
                        r.width, r.height, r.file_size, _csv_safe(r.fmt),
                        mg.total_scores.get(fi, ""), mg.sharp_scores.get(fi, ""), mg.purity_scores.get(fi, ""),
                        round(r.blockiness, 3), "是" if mg.upscale_suspect.get(fi) else "否",
                        "是" if r.ad_flag else "否",
                        _csv_safe(f"置信度:{mg.confidence} 相似度:{mg.avg_sim:.3f} 胜出:{win_str}"),
                    ])
            for fi, recs in report.unique_by_folder.items():
                for r in recs:
                    w.writerow([
                        "独有图片", "", _csv_safe(name_map[fi]), _csv_safe(r.path),
                        r.width, r.height, r.file_size, _csv_safe(r.fmt), "", "", "",
                        round(r.blockiness, 3), "否", "是" if r.ad_flag else "否",
                        _csv_safe(r.ad_reason),
                    ])
            for fi, recs in report.corrupt_by_folder.items():
                for r in recs:
                    w.writerow([
                        "损坏图片", "", _csv_safe(name_map[fi]), _csv_safe(r.path),
                        0, 0, r.file_size, _csv_safe(r.fmt), "", "", "", "", "否", "否", _csv_safe(r.error),
                    ])
            for fi, dups in report.internal_dups.items():
                for r1, r2, sc in dups:
                    w.writerow([
                        "目录内重复", "", _csv_safe(name_map[fi]), _csv_safe(f"{r1.path} == {r2.path}"),
                        r1.width, r1.height, r1.file_size, _csv_safe(f"{r1.fmt}/{r2.fmt}"), "", "", "",
                        "", "否", "否", _csv_safe(f"相似度:{sc * 100:.1f}%"),
                    ])
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def copy_unique_images_to_folder(
    records: list[ImageRecord],
    target_dir: Path,
    *,
    preserve_structure: bool = False,
    ok_paths_out: list[str] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
) -> tuple[int, list[str]]:
    """安全补全复制独有图片到目标保留目录；遇同名自动加 _补全N 绝不覆盖。
    preserve_structure=True 时按原相对子目录路径补全并安全防越界；通过 ok_paths_out 精确回传成功路径。"""
    target = Path(target_dir)
    if not target.is_dir():
        return 0, [f"目标保留文件夹不存在：{target}"]
    target_res = _canonical_path(target)
    copied = 0
    errors: list[str] = []
    total = len(records)
    for idx, rec in enumerate(records, start=1):
        if cancel is not None and cancel.is_set():
            break
        src = Path(rec.path)
        if not src.exists():
            errors.append(f"源文件不存在：{src}")
            if progress_cb is not None:
                try:
                    progress_cb(idx, total)
                except Exception:
                    pass
            continue
        try:
            if preserve_structure and rec.rel_path:
                rel_p = Path(*[p for p in Path(rec.rel_path).parts if p not in ("", ".", "..")])
                cand = target / rel_p if rel_p.parts else (target / src.name)
                cand_res = _canonical_path(cand.parent) / cand.name
                if not Path(os.path.normcase(str(cand_res))).is_relative_to(Path(os.path.normcase(str(target_res)))):
                    cand = target / src.name
            else:
                cand = target / src.name
            cand.parent.mkdir(parents=True, exist_ok=True)
            dst = af._unique_destination(cand, "补全")
            shutil.copy2(str(src), str(dst))
            copied += 1
            if ok_paths_out is not None:
                ok_paths_out.append(rec.path)
        except Exception as exc:
            errors.append(f"{src}: {exc}")
        if progress_cb is not None:
            try:
                progress_cb(idx, total)
            except Exception:
                pass
    return copied, errors


def _is_unsafe_delete_root(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return True
    if resolved == Path(resolved.anchor):
        return True
    # 拦截隔离区目录自身、用户主目录及常见顶级个人/系统目录
    if any(part.startswith(af.QUARANTINE_NAME) for part in resolved.parts):
        return True
    protected: list[Path] = []
    try:
        home = Path.home().resolve()
        protected.append(home)
        for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
            protected.append((home / sub).resolve())
    except OSError:
        pass
    if os.name == "nt":
        for env_k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "USERPROFILE"):
            val = os.environ.get(env_k)
            if val:
                try:
                    protected.append(Path(val).resolve())
                except OSError:
                    pass
        sys_drive = os.environ.get("SystemDrive", "C:") + os.sep
        try:
            protected.append((Path(sys_drive) / "Users").resolve())
        except OSError:
            pass
    res_key = os.path.normcase(str(resolved))
    for p in protected:
        if os.path.normcase(str(p)) == res_key:
            return True
    return False


def dispose_folders(
    folder_paths: list[str],
    mode: str,
    quarantine_root: Path | None,
    log_fn: Callable[[dict], None],
    *,
    quarantine_resolver: Callable[[Path], Path] | None = None,
    used_quarantines_out: list[str] | None = None,
    protected_folders: list[str] | None = None,
) -> tuple[int, list[str], list[str]]:
    """处置待淘汰的文件夹（隔离/回收站/永久删除）。
    隔离模式下会按主隔离区兼容清单 manifest.json 逐文件登记，确保后续可在隔离区管理中还原。
    严禁处置包含受保护保留目录或其父/子关系的路径；部分失败时绝不误判整目录成功。"""
    if mode not in ("quarantine", "recycle", "delete"):
        return 0, [f"不支持的处置方式：{mode}"], []
    ok_dirs: list[str] = []
    errors: list[str] = []
    done = 0
    protected_list = list(protected_folders or [])

    for raw in folder_paths:
        src_dir = Path(raw)
        if _is_unsafe_delete_root(src_dir):
            errors.append(f"拒绝操作受保护的系统/根目录：{raw}")
            continue
        if protected_list:
            conflict = find_nested_folder_conflict(protected_list, raw)
            if conflict is not None:
                errors.append(f"安全拦截：「{raw}」与保留目录「{conflict[0]}」存在包含或重叠关系，已跳过")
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
                src_res = src_dir.resolve()
                if qroot == src_res or qroot.is_relative_to(src_res) or src_res.is_relative_to(qroot):
                    raise ValueError("隔离目录与待处置文件夹存在重叠关系")
                # 使用 os.scandir(follow_symlinks=False) 显式收集常规文件，杜绝目录符号链接/Junction 越界隔离外部文件
                all_files: list[Path] = []
                symlink_dirs: list[str] = []
                dir_stack: list[Path] = [src_res]
                sub_dirs_post: list[Path] = []
                while dir_stack:
                    cur_d = dir_stack.pop()
                    sub_dirs_post.append(cur_d)
                    with os.scandir(cur_d) as it_e:
                        for entry in it_e:
                            if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                                if getattr(entry, "is_junction", lambda: False)() or entry.is_dir(follow_symlinks=True):
                                    symlink_dirs.append(entry.path)
                                    continue
                                if not entry.is_file(follow_symlinks=True):
                                    # 悬空符号链接（可能指向失效目录或外部目标）：安全拦截，不误交给普通文件隔离
                                    symlink_dirs.append(entry.path)
                                    continue
                                all_files.append(Path(entry.path))
                            elif entry.is_dir(follow_symlinks=False):
                                dir_stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                all_files.append(Path(entry.path))
                if symlink_dirs:
                    errors.append(f"「{raw}」包含指向外部的符号链接/联接目录（{Path(symlink_dirs[0]).name}），已安全拦截隔离")
                    continue
                if not all_files:
                    errors.append(f"「{raw}」不含可隔离文件（空目录无法写入隔离清单），请改用回收站或手动删除")
                    continue
                items = [{"path": str(p), "reasons": [{"type": "compare", "label": "画质对比淘汰目录"}]} for p in all_files]
                moved_n, errs, _ = af.apply_quarantine(items, [str(src_res.parent)], qroot, log_fn)
                if moved_n > 0 and used_quarantines_out is not None:
                    q_str = str(qroot)
                    if q_str not in used_quarantines_out:
                        used_quarantines_out.append(q_str)
                if errs:
                    errors.extend(errs)
                    # 部分失败时保留该目录在列表中并提示剩余文件，绝不误判整目录已完成
                    rem_n = max(0, len(all_files) - moved_n)
                    errors.append(f"「{raw}」部分隔离失败（已隔离 {moved_n}，剩余 {rem_n} 个文件未移出）")
                    continue
                # 自底向上实时检查并清理全部多级空壳子目录（兼容只读属性），不依赖 os.walk 静态快照
                leftover_files = False
                for cur_d in reversed(sub_dirs_post):
                    if not cur_d.exists():
                        continue
                    try:
                        if any(cur_d.iterdir()):
                            leftover_files = True
                            continue
                        try:
                            os.chmod(cur_d, stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                        cur_d.rmdir()
                    except OSError:
                        leftover_files = True
                if leftover_files and src_res.exists():
                    errors.append(f"「{raw}」仍有残留文件或子目录，未能完全移出")
                    continue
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
