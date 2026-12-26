#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
广告图过滤小工具（纯本地）
================================
扫描本地文件夹中的图片，按多层信号识别疑似广告图：
  1. 文件名规则（关键词/正则，可编辑）
  2. 形状规则（极端长宽比 / 过小分辨率，只读文件头）
  3. 二维码检测（opencv，本地）
  4. OCR 文字识别（rapidocr 本地模型；上下条带裁切 + 原图/亮通两遍识别，
     专治半透明空心水印字），按推广词库聚合计分

命中的图列进审查列表，人工勾选后处置：
  隔离目录（可一键恢复，默认） / 系统回收站 / 直接删除（二次确认）

用法：
  python ad_filter.py                    # 启动 GUI
  python ad_filter.py --make-fixtures    # 生成测试样本到 testdata/
  python ad_filter.py --selftest         # 无界面跑识别引擎自测
  python ad_filter.py --smoke            # GUI 冒烟（起 2 秒自动退出）
  python ad_filter.py --bench            # 性能基准
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import queue
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import tempfile
import math
import hashlib
from contextlib import contextmanager
from functools import lru_cache, wraps
import unicodedata
from pathlib import Path

# 单文件打包时，资源位于模块旁的解包目录，用户数据则仍在 EXE 旁。
APP_VERSION = Path(__file__).with_name('VERSION').read_text(encoding='utf-8').strip()

if getattr(sys, "frozen", False):
    # PyInstaller 打包后 __file__ 指向临时解压目录，配置/缓存要放 exe 旁边
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "ad_filter_config.json"
CACHE_PATH = APP_DIR / "ad_filter_cache.db"
LOG_PATH = APP_DIR / "ad_filter_log.jsonl"
HISTORY_PATH = APP_DIR / "ad_filter_history.json"
QUARANTINE_NAME = "_广告隔离"

IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps

    Image.MAX_IMAGE_PIXELS = None  # 本地可信文件，放开 DecompressionBomb 限制
except ImportError:
    print("缺少 pillow：pip install pillow")
    raise

DEFAULT_CONFIG = {
    "filename_rules": [
        {"pattern": r"电报群@|TG@|tg@|t\.me|telegraph", "label": "文件名TG渠道"},
        {"pattern": r"@[A-Za-z0-9_]{4,}", "label": "文件名@渠道号"},
        {"pattern": r"预览_|宣传图|推广图|广告图|banner", "label": "文件名推广词"},
    ],
    "ocr_keywords": [
        {"pattern": r"t\.me|telegram|https?://|www\.[a-z0-9]|(?:\.com|\.net|\.cc|\.vip|\.xyz)(?![a-z])", "weight": 3, "label": "链接"},
        {"pattern": r"免费发布|免费领取|免费看|资源由|不收费|没有门槛|无门槛|浏览器搜|进我的频道|我的频道|关注公众号|加微信|加QQ|扫码关注|独家首发|入群|粉丝群|投稿", "weight": 3, "label": "推广话术"},
        {"pattern": r"@[A-Za-z0-9_]{4,}", "weight": 2, "label": "@渠道号"},
        {"pattern": r"频道", "weight": 1, "label": "弱词"},  # “免费/发布”实测在正常图高频误伤，只留“频道”
    ],
    "whitelist_rules": [],
    "shape": {"max_ratio_hard": 8.0, "min_side": 300},
    "qr": {"enabled": True},
    "ocr": {
        "enabled": False,
        "strip_ratio": 0.25,
        "full_image_if_nothing": True,
        "bright_thresholds": [200],  # 单提亮：实测较 [200,170] 提速 47% 且 17 张样本零漏检
        "max_dim": 1600,  # OCR 输入缩放上限；2200 太慢，1600 精度损失可控、提速约 30%
        "score_high": 6,
    },
    "workers": 4,
    "disposal": "quarantine",
    "quarantine_dir": "",
    "quarantine_locations": [],
    "phash": {"enabled": True, "threshold": 6},
    "ui_palette": "atelier",
    "ui_density": "compact",
}


def normalize_config(user: dict) -> dict:
    """配置导入和启动共用的类型边界；先验证副本，再交给界面和引擎。"""
    if not isinstance(user, dict):
        raise ValueError('配置须为 JSON 对象')
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    for key, value in user.items():
        if isinstance(cfg.get(key), dict):
            if not isinstance(value, dict):
                raise ValueError(f'{key} 须为配置对象')
            cfg[key].update(value)
        else:
            cfg[key] = copy.deepcopy(value)

    def number(container, key, low, high, integer=False):
        raw = container[key]
        if isinstance(raw, bool):
            raise ValueError(f'{key} 须为数字')
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{key} 须为数字') from exc
        if not math.isfinite(value) or not low <= value <= high or (integer and not value.is_integer()):
            raise ValueError(f'{key} 超出允许范围 {low}–{high}')
        container[key] = int(value) if integer else value

    def boolean(container, key):
        if not isinstance(container[key], bool):
            raise ValueError(f'{key} 须为 true 或 false')

    number(cfg, 'workers', 1, 256, True)
    number(cfg['phash'], 'threshold', 0, 64, True)
    number(cfg['shape'], 'min_side', 1, 100000, True)
    number(cfg['shape'], 'max_ratio_hard', 1, 100000)
    if 'max_ratio' in cfg['shape']:
        number(cfg['shape'], 'max_ratio', 1, 100000)
        cfg['shape'].pop('max_ratio', None)
    for key, low, high, integer in (
            ('strip_ratio', .001, 1, False), ('max_dim', 32, 100000, True),
            ('score_high', .001, 1000000, False)):
        number(cfg['ocr'], key, low, high, integer)
    if 'score_low' in cfg['ocr']:
        number(cfg['ocr'], 'score_low', .001, 1000000)
        cfg['ocr'].pop('score_low', None)
    thresholds = cfg['ocr']['bright_thresholds']
    if not isinstance(thresholds, list):
        raise ValueError('bright_thresholds 须为数字列表')
    cfg['ocr']['bright_thresholds'] = list(thresholds)
    for i in range(len(thresholds)):
        number(cfg['ocr']['bright_thresholds'], i, 0, 255, True)
    for section in ('ocr', 'qr', 'phash'):
        boolean(cfg[section], 'enabled')
    boolean(cfg['ocr'], 'full_image_if_nothing')
    for key in ('_enable_filename', '_enable_shape'):
        if key in cfg:
            boolean(cfg, key)
    for key in ('filename_rules', 'ocr_keywords', 'whitelist_rules'):
        rules = cfg[key]
        if not isinstance(rules, list):
            raise ValueError(f'{key} 须为规则列表')
        for rule in rules:
            if not isinstance(rule, dict) or not isinstance(rule.get('pattern'), str):
                raise ValueError(f'{key} 包含无效规则')
            if not rule['pattern'].strip():
                raise ValueError(f'{key} 不能包含空正则表达式')
            try:
                re.compile(rule['pattern'])
            except re.error as exc:
                raise ValueError(f'{key} 包含无效正则表达式：{exc}') from exc
            if 'label' in rule and not isinstance(rule['label'], str):
                raise ValueError('规则名称须为文本')
            if key == 'ocr_keywords':
                rule.setdefault('weight', 1)
                number(rule, 'weight', 1, 10000, True)
    if cfg['disposal'] not in ('quarantine', 'recycle', 'delete'):
        raise ValueError('处置方式无效')
    qdir = cfg['quarantine_dir']
    if not isinstance(qdir, str) or '\x00' in qdir:
        raise ValueError('隔离目录须为路径文本')
    qdir_clean = qdir.strip()
    if qdir_clean and not Path(qdir_clean).expanduser().is_absolute():
        raise ValueError('隔离目录须为完整路径')
    cfg['quarantine_dir'] = qdir_clean
    locations = cfg['quarantine_locations']
    if not isinstance(locations, list):
        raise ValueError('隔离区历史目录须为完整路径列表')
    cleaned_locs = []
    for p in locations:
        if not isinstance(p, str) or '\x00' in p or not p.strip():
            raise ValueError('隔离区历史目录须为完整路径列表')
        loc_clean = p.strip()
        if not Path(loc_clean).expanduser().is_absolute():
            raise ValueError('隔离区历史目录须为完整路径列表')
        cleaned_locs.append(loc_clean)
    cfg['quarantine_locations'] = cleaned_locs
    if cfg.get('ui_palette', 'atelier') not in ('atelier', 'slate', 'sage', 'obsidian'):
        raise ValueError('主题色盘无效')
    if cfg.get('ui_density', 'compact') not in ('compact', 'standard', 'large'):
        raise ValueError('卡片密度无效')
    if 'ui_theme' in cfg and cfg['ui_theme'] not in ('light', 'dark'):
        raise ValueError('主题明暗模式无效')
    return cfg


def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    loaded_user = False
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cfg = normalize_config(user)
            loaded_user = True
        except Exception as e:
            print(f"配置读取失败，使用默认配置：{e}")
            try:
                backup = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.corrupt.{int(time.time())}")
                if not backup.exists():
                    shutil.copy2(CONFIG_PATH, backup)
            except OSError:
                pass
    if loaded_user:
        # —— 旧配置迁移：历史版本默认把 max_dim 写成 2200，比现默认 1600 慢一倍多；
        #    仅迁移历史默认值 2200，保留用户显式设定的其他合法数值。
        try:
            ocr_cfg = cfg.get("ocr", {})
            default_max = DEFAULT_CONFIG["ocr"]["max_dim"]
            if int(ocr_cfg.get("max_dim", default_max)) == 2200:
                ocr_cfg["max_dim"] = default_max
            # 线程数超过 CPU 核数没有收益（超订阅反而更慢），但至少保留默认值 4 以兼容低核环境预期
            cpu = max(4, min(16, os.cpu_count() or 4))
            if int(cfg.get("workers", 4)) > cpu:
                cfg["workers"] = cpu
        except Exception:
            pass
    return cfg


def result_signature(cfg, enable=None):
    keys = ('filename_rules', 'ocr_keywords', 'whitelist_rules', 'shape', 'qr', 'ocr')
    if enable is not None:
        switches = dict(
            filename=bool(enable.get('filename', True)),
            shape=bool(enable.get('shape', True)),
            qr=bool(enable.get('qr', False)),
            ocr=bool(enable.get('ocr', False)),
        )
    else:
        switches = dict(
            filename=bool(cfg.get('_enable_filename', True)),
            shape=bool(cfg.get('_enable_shape', True)),
            qr=bool(cfg['qr']['enabled']),
            ocr=bool(cfg['ocr']['enabled']),
        )
    conf = {k: copy.deepcopy(cfg.get(k)) for k in keys}
    if isinstance(conf.get('shape'), dict):
        conf['shape'].pop('max_ratio', None)
        if 'min_side' in conf['shape']:
            conf['shape']['min_side'] = int(conf['shape']['min_side'])
        if 'max_ratio_hard' in conf['shape']:
            conf['shape']['max_ratio_hard'] = float(conf['shape']['max_ratio_hard'])
    if isinstance(conf.get('qr'), dict):
        conf['qr'].pop('enabled', None)
    if isinstance(conf.get('ocr'), dict):
        conf['ocr'].pop('enabled', None)
        conf['ocr'].pop('score_low', None)
        if 'max_dim' in conf['ocr']:
            conf['ocr']['max_dim'] = int(conf['ocr']['max_dim'])
        if 'strip_ratio' in conf['ocr']:
            conf['ocr']['strip_ratio'] = float(conf['ocr']['strip_ratio'])
        if 'score_high' in conf['ocr']:
            conf['ocr']['score_high'] = float(conf['ocr']['score_high'])
    blob = dict(
        config=conf,
        enable=switches,
        revision=6 if switches['qr'] else 2,
    )
    if switches['qr']:
        blob['pyzbar'] = _get_pyzbar() is not None
    return hashlib.sha256(json.dumps(blob, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def save_config(cfg: dict) -> None:
    """原子写：先写临时文件再 os.replace，避免写一半崩溃导致配置损坏。"""
    _write_json_atomic(CONFIG_PATH, cfg)


def _write_text_atomic(path: Path, text: str) -> None:
    tmp = None
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        last_err = None
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except PermissionError as err:
                last_err = err
                if attempt < 4:
                    time.sleep(0.015 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _write_json_atomic(path: Path, data) -> None:
    _write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


_WS_RE = re.compile(r"\s+")
_HWS_MULTI_RE = re.compile(r"[^\S\n]+")
_ASCII_GAP_RE = re.compile(r"(?<=[A-Za-z0-9]) (?=[A-Za-z0-9])")
_DOT_GAP_RE = re.compile(r"([A-Za-z]{2,}\.) (?=[A-Za-z])")
_QR_LINK_RE = re.compile(
    r"t\.me|https?://|telegram|(?:weixin|wxp|mqqapi|alipays)://|www\.[a-z0-9-]+"
    r"|(?:^|[^a-z0-9@])[a-z0-9-]+\.(?:com|net|org|cn|cc|vip|xyz|top|me|io|tv|gg|app|club|site|online|link|work|shop)(?:[/\?#:\s]|$)",
    re.I,
)
_QR_COMPACT_LINK_RE = re.compile(r"t\.me|https?://|telegram")


@lru_cache(maxsize=512)
def _compile_rule_re(pattern: str):
    return re.compile(pattern, re.I)


def _normalize_line(line: str) -> str:
    line = _HWS_MULTI_RE.sub(" ", line).strip()
    if not line:
        return ""
    # 保留两个 ASCII 词及“英文单词+句点+英文单词”间的空格，避免跨词粘连引发 .com 误报或漏检
    line = _ASCII_GAP_RE.sub("\x00", line)
    line = _DOT_GAP_RE.sub("\\1\x00", line)
    return line.replace(" ", "").replace("\x00", " ").lower()


def normalize_text(s: str) -> str:
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    if "\n" not in s:
        return _normalize_line(s)
    lines = [part for raw in s.splitlines() if (part := _normalize_line(raw))]
    return "\n".join(lines)


# ---------------------------------------------------------------- 缓存
class Cache:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._is_memory = (str(path) == ':memory:')
        self._closed = False
        self.lock = threading.Lock()
        self.result_version = ''
        self._writes_since_prune = 0
        self.conn = None
        try:
            self._open_and_init()
        except sqlite3.DatabaseError as err:
            msg = str(err).lower()
            is_corrupt = any(k in msg for k in (
                'malformed', 'not a database', 'corrupt', 'encrypted', 'file is not a database'
            ))
            if self._is_memory or not is_corrupt:
                raise
            self._recover_corrupt_db()
            self._open_and_init()

    def _open_and_init(self):
        # GUI 扫描在多线程里写缓存，允许跨线程 + 程序内锁串行化
        self.conn = sqlite3.connect(str(self._path) if not self._is_memory else ':memory:',
                                    timeout=15.0, check_same_thread=False)
        try:
            self.conn.execute("PRAGMA busy_timeout=15000")
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
                self.conn.execute("PRAGMA temp_store=MEMORY")
                self.conn.execute("PRAGMA cache_size=-16000")
            except sqlite3.OperationalError:
                pass
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS results(
                    path TEXT, size INTEGER, mtime REAL,
                    verdict TEXT, score REAL, reasons TEXT, ocr_text TEXT, ts REAL,
                    cfg_hash TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (path, cfg_hash))"""
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS hashes(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, hash INTEGER)"
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS compare_features(
                    path TEXT PRIMARY KEY, size INTEGER, mtime REAL,
                    version INTEGER, payload BLOB, ts REAL)"""
            )
            self.conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
            cols = list(self.conn.execute("PRAGMA table_info(results)"))
            col_names = {row[1] for row in cols}
            pk_cols = {row[1] for row in cols if row[5] > 0}
            if 'cfg_hash' not in col_names:
                try:
                    self.conn.execute("ALTER TABLE results ADD COLUMN cfg_hash TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    cols = list(self.conn.execute("PRAGMA table_info(results)"))
                    col_names = {row[1] for row in cols}
                    if 'cfg_hash' not in col_names:
                        raise
            if cols and pk_cols != {'path', 'cfg_hash'}:
                self.conn.execute("DROP TABLE IF EXISTS results_v2")
                self.conn.execute(
                    """CREATE TABLE results_v2(
                        path TEXT, size INTEGER, mtime REAL,
                        verdict TEXT, score REAL, reasons TEXT, ocr_text TEXT, ts REAL,
                        cfg_hash TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (path, cfg_hash))"""
                )
                self.conn.execute(
                    """INSERT OR REPLACE INTO results_v2(path, size, mtime, verdict, score, reasons, ocr_text, ts, cfg_hash)
                       SELECT path, size, mtime, verdict, score, reasons, ocr_text, ts, cfg_hash FROM results"""
                )
                self.conn.execute("DROP TABLE results")
                self.conn.execute("ALTER TABLE results_v2 RENAME TO results")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_results_ts ON results(ts)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_compare_features_ts ON compare_features(ts)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_compare_features_ver ON compare_features(version)")
            self.conn.commit()
            self._prune_unlocked()
        except Exception:
            if self.conn is not None:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = None
            raise

    def _recover_corrupt_db(self):
        stamp = int(time.time())
        backup = self._path.with_name(f"{self._path.name}.corrupt.{stamp}")
        idx = 1
        while backup.exists():
            backup = self._path.with_name(f"{self._path.name}.corrupt.{stamp}.{idx}")
            idx += 1
        try:
            if self._path.exists():
                try:
                    os.replace(self._path, backup)
                except OSError:
                    self._path.unlink(missing_ok=True)
        except OSError:
            pass
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self._path) + suffix)
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _parse_cached_reasons(reasons_raw):
        if reasons_raw == "[]":
            return []
        if not isinstance(reasons_raw, str) or not reasons_raw:
            return None
        try:
            parsed = json.loads(reasons_raw)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, list) else None

    def close(self):
        with self.lock:
            if not self._closed:
                self._closed = True
                if self.conn is not None:
                    try:
                        self.conn.commit()
                    except Exception:
                        pass
                    self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def _prune_unlocked(self, max_rows: int = 80000, keep_rows: int = 60000):
        n_res = self.conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        changed = False
        if n_res > max_rows:
            drop_n = max(0, n_res - keep_rows)
            if drop_n:
                self.conn.execute(
                    "DELETE FROM results WHERE rowid IN (SELECT rowid FROM results ORDER BY ts ASC LIMIT ?)",
                    (drop_n,),
                )
                changed = True
        n_hash = self.conn.execute("SELECT COUNT(*) FROM hashes").fetchone()[0]
        if n_hash > max_rows:
            drop_h = max(0, n_hash - keep_rows)
            if drop_h:
                self.conn.execute(
                    "DELETE FROM hashes WHERE rowid IN (SELECT rowid FROM hashes ORDER BY rowid ASC LIMIT ?)",
                    (drop_h,),
                )
                changed = True
        cf_max = min(max_rows, 60000)
        cf_keep = min(keep_rows, 45000)
        n_cf = self.conn.execute("SELECT COUNT(*) FROM compare_features").fetchone()[0]
        if n_cf > cf_max:
            drop_cf = max(0, n_cf - cf_keep)
            if drop_cf:
                self.conn.execute(
                    "DELETE FROM compare_features WHERE rowid IN (SELECT rowid FROM compare_features ORDER BY ts ASC LIMIT ?)",
                    (drop_cf,),
                )
                changed = True
        if changed:
            self.conn.commit()

    def prune(self, max_rows: int = 80000, keep_rows: int = 60000):
        """超出容量上限时按时间/写入顺序淘汰最旧缓存，防止本地缓存无限膨胀。"""
        with self.lock:
            if self._closed:
                return
            self._prune_unlocked(max_rows=max_rows, keep_rows=keep_rows)

    def check_config_version(self, cfg: dict, enable=None) -> bool:
        """比对当前配置签名，支持多配置签名并存缓存，不互相破坏历史结果。
        返回 True=当前签名与上次一致，False=配置已变更（已切换当前签名）。"""
        h = result_signature(cfg, enable)
        with self.lock:
            if self._closed:
                return False
            self.result_version = h
            row = self.conn.execute("SELECT value FROM meta WHERE key='cfg_hash'").fetchone()
            if row and row[0] == h:
                return True
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES('cfg_hash', ?)", (h,))
            self.conn.commit()
        return False

    def get(self, path: str, size: int, mtime: float, version=None):
        ver = self.result_version if version is None else version
        norm_p = os.path.normcase(path)
        with self.lock:
            if self._closed:
                return None
            if norm_p == path:
                row = self.conn.execute(
                    "SELECT verdict, score, reasons, ocr_text FROM results WHERE path=? AND size=? AND mtime=? AND cfg_hash=?",
                    (norm_p, size, mtime, ver),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT verdict, score, reasons, ocr_text FROM results WHERE path IN (?,?) AND size=? AND mtime=? AND cfg_hash=?"
                    " ORDER BY CASE WHEN path=? THEN 0 ELSE 1 END LIMIT 1",
                    (norm_p, path, size, mtime, ver, norm_p),
                ).fetchone()
        if row and row[0] != 'error':
            reasons = self._parse_cached_reasons(row[2])
            if reasons is None:
                return None
            return {"verdict": row[0], "score": row[1],
                    "reasons": reasons,
                    "ocr_text": row[3], "_stat": (size, mtime)}
        return None

    def get_batch(self, file_infos: list[tuple[str, int, float]], version=None) -> dict[str, dict]:
        """批量查询缓存：path+size+mtime 命中则返回 {path: result}（兼容 Windows 盘符与路径大小写差异）。
        分批查询：SQLite 的 SQL 变量数上限（32766）在大目录（数万张图）会被突破，
        一旦 OperationalError 冒出去整个扫描线程就崩了。"""
        if not file_infos:
            return {}
        ver = self.result_version if version is None else version
        want_by_norm: dict[str, list[tuple[str, int, float]]] = {}
        for p, s, m in file_infos:
            want_by_norm.setdefault(os.path.normcase(p), []).append((p, s, m))
        out: dict[str, dict] = {}
        matched_norm: set[str] = set()
        BATCH = 400
        for i in range(0, len(file_infos), BATCH):
            query_keys = list(dict.fromkeys(
                k for p, _, _ in file_infos[i:i + BATCH] for k in (os.path.normcase(p), p)
            ))
            ph = ",".join("?" * len(query_keys))
            with self.lock:
                if self._closed:
                    return out
                rows = self.conn.execute(
                    f"SELECT path, size, mtime, verdict, score, reasons, ocr_text FROM results WHERE path IN ({ph}) AND cfg_hash=?",
                    query_keys + [ver],
                ).fetchall()
            for r in rows:
                if r[3] == 'error':
                    continue
                reasons = self._parse_cached_reasons(r[5])
                if reasons is None:
                    continue
                r_norm = os.path.normcase(r[0])
                is_canonical = (r[0] == r_norm)
                candidates = want_by_norm.get(r_norm)
                if not candidates:
                    continue
                for orig_p, s, m in candidates:
                    if r[1] == s and r[2] == m:
                        if orig_p in matched_norm and not is_canonical:
                            continue
                        out[orig_p] = {"verdict": r[3], "score": r[4],
                                       "reasons": reasons,
                                       "ocr_text": r[6], "_stat": (r[1], r[2])}
                        if is_canonical:
                            matched_norm.add(orig_p)
        return out

    def clear_results(self):
        """清空分析结果缓存（识别方式开关变化时必须全量重判，缓存键不含 enable）。"""
        with self.lock:
            if self._closed:
                return
            self.conn.execute("DELETE FROM results")
            self.conn.commit()

    def put_hash(self, path: str, size: int, mtime: float, hash_val: int):
        """dHash 指纹缓存（相似聚类用，normcase(path)+size+mtime 键）。"""
        norm_p = os.path.normcase(path)
        with self.lock:
            if self._closed:
                return
            self.conn.execute(
                "INSERT OR REPLACE INTO hashes VALUES(?,?,?,?)",
                (norm_p, size, mtime, hash_val if hash_val < (1 << 63) else hash_val - (1 << 64)),
            )
            self._writes_since_prune += 1
            if self._writes_since_prune >= 2000:
                self._writes_since_prune = 0
                self._prune_unlocked()

    def put_hashes_batch(self, entries: list[tuple[str, int, float, int]]):
        if not entries:
            return
        rows = [(os.path.normcase(p), s, m, h if h < (1 << 63) else h - (1 << 64)) for p, s, m, h in entries]
        with self.lock:
            if self._closed:
                return
            self.conn.executemany("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?)", rows)
            self._writes_since_prune += len(rows)
            if self._writes_since_prune >= 2000:
                self._writes_since_prune = 0
                self._prune_unlocked()

    def get_hash(self, path: str, size: int, mtime: float):
        norm_p = os.path.normcase(path)
        with self.lock:
            if self._closed:
                return None
            if norm_p == path:
                row = self.conn.execute(
                    "SELECT hash FROM hashes WHERE path=? AND size=? AND mtime=?",
                    (norm_p, size, mtime),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT hash FROM hashes WHERE path IN (?,?) AND size=? AND mtime=?"
                    " ORDER BY CASE WHEN path=? THEN 0 ELSE 1 END LIMIT 1",
                    (norm_p, path, size, mtime, norm_p),
                ).fetchone()
        return (row[0] & ((1 << 64) - 1)) if row else None

    def get_hashes_batch(self, file_infos: list[tuple[str, int, float]]) -> dict[str, int]:
        if not file_infos:
            return {}
        want_by_norm: dict[str, list[tuple[str, int, float]]] = {}
        for p, s, m in file_infos:
            want_by_norm.setdefault(os.path.normcase(p), []).append((p, s, m))
        out: dict[str, int] = {}
        matched_norm: set[str] = set()
        mask64 = (1 << 64) - 1
        BATCH = 400
        for i in range(0, len(file_infos), BATCH):
            query_keys = list(dict.fromkeys(
                k for p, _, _ in file_infos[i:i + BATCH] for k in (os.path.normcase(p), p)
            ))
            ph = ",".join("?" * len(query_keys))
            with self.lock:
                if self._closed:
                    return out
                rows = self.conn.execute(
                    f"SELECT path, size, mtime, hash FROM hashes WHERE path IN ({ph})", query_keys
                ).fetchall()
            for r in rows:
                r_norm = os.path.normcase(r[0])
                is_canonical = (r[0] == r_norm)
                candidates = want_by_norm.get(r_norm)
                if not candidates:
                    continue
                for orig_p, s, m in candidates:
                    if r[1] == s and r[2] == m:
                        if orig_p in matched_norm and not is_canonical:
                            continue
                        out[orig_p] = r[3] & mask64
                        if is_canonical:
                            matched_norm.add(orig_p)
        return out

    def get_compare_features_batch(self, file_infos: list[tuple[str, int, float]], version: int) -> dict[str, bytes]:
        """批量读取画质对比独立特征缓存，与主扫描 hashes 表完全隔离（统一 normcase 单键查询）。"""
        if not file_infos:
            return {}
        want_by_norm: dict[str, list[tuple[str, int, float]]] = {}
        for p, s, m in file_infos:
            want_by_norm.setdefault(os.path.normcase(p), []).append((p, s, m))
        norm_keys = list(want_by_norm.keys())
        out: dict[str, bytes] = {}
        BATCH = 800
        for i in range(0, len(norm_keys), BATCH):
            query_keys = norm_keys[i:i + BATCH]
            ph = ",".join("?" * len(query_keys))
            with self.lock:
                if self._closed:
                    return out
                rows = self.conn.execute(
                    f"SELECT path, size, mtime, payload FROM compare_features WHERE path IN ({ph}) AND version=?",
                    query_keys + [int(version)],
                ).fetchall()
            for r in rows:
                if r[3] is None:
                    continue
                candidates = want_by_norm.get(r[0])
                if not candidates:
                    continue
                payload_b = bytes(r[3])
                for orig_p, s, m in candidates:
                    if r[1] == s and r[2] == m:
                        out[orig_p] = payload_b
        return out

    def purge_old_compare_features(self, min_version: int):
        """清理历史版本的过期画质对比特征行，避免挤占缓存配额。"""
        with self.lock:
            if self._closed:
                return
            self.conn.execute("DELETE FROM compare_features WHERE version < ?", (int(min_version),))
            self.conn.commit()

    def put_compare_features_batch(self, entries: list[tuple[str, int, float, int, bytes]], *, auto_prune: bool = True):
        """批量写入画质对比独立特征缓存：(path, size, mtime, version, payload_bytes)。"""
        if not entries:
            return
        now_ts = time.time()
        rows = [(os.path.normcase(p), s, m, int(ver), payload, now_ts) for p, s, m, ver, payload in entries]
        with self.lock:
            if self._closed:
                return
            self.conn.executemany("INSERT OR REPLACE INTO compare_features VALUES(?,?,?,?,?,?)", rows)
            if auto_prune:
                self._writes_since_prune += len(rows)
                if self._writes_since_prune >= 2000:
                    self._writes_since_prune = 0
                    self._prune_unlocked()

    def put(self, path: str, size: int, mtime: float, verdict: str, score: float, reasons: list, ocr_text: str, version=None):
        reasons_str = "[]" if not reasons else json.dumps(reasons, ensure_ascii=False)
        norm_p = os.path.normcase(path)
        with self.lock:
            if self._closed:
                return
            self.conn.execute(
                "INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                (norm_p, size, mtime, verdict, score, reasons_str, ocr_text, time.time(),
                 self.result_version if version is None else version),
            )
            self._writes_since_prune += 1
            if self._writes_since_prune >= 2000:
                self._writes_since_prune = 0
                self._prune_unlocked()

    def put_batch(self, entries: list[tuple]):
        """批量写入分析结果：(path, size, mtime, verdict, score, reasons, ocr_text, version)。"""
        if not entries:
            return
        rows = [
            (os.path.normcase(p), s, m, v, sc,
             "[]" if not rs else json.dumps(rs, ensure_ascii=False),
             ot, time.time(), ver)
            for p, s, m, v, sc, rs, ot, ver in entries
        ]
        with self.lock:
            if self._closed:
                return
            self.conn.executemany(
                "INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                rows,
            )
            self._writes_since_prune += len(rows)
            if self._writes_since_prune >= 2000:
                self._writes_since_prune = 0
                self._prune_unlocked()

    def commit(self):
        with self.lock:
            if self._closed:
                return
            self.conn.commit()


# ---------------------------------------------------------------- OCR
# GPU 加速开关。实测（RTX 5070 / DirectML）：透明水印类大图全图 OCR 快 2.6 倍，
# 但日常扫描以小条带推理为主，整体反而比 CPU 慢约 11%，故默认关。
# 要开：pip install onnxruntime-directml 后把这里改成 True；GPU 不可用时自动回退 CPU。
USE_GPU = False
USING_GPU = False  # get_ocr 实际启用 GPU 后置 True（供 scan_worker 决定线程数）

_OCR_SINGLETON = None
_OCR_INIT_LOCK = threading.Lock()  # 多线程同时首次加载模型会互相抢磁盘/CPU，串行化
_OCR_LOCAL = threading.local()


def get_ocr():
    """共享单实例：onnxruntime 的 session.run 可被多线程并发调用（实测 200 张 8 线程 0 错误、
    吞吐比每线程一实例快 37%），并且只需加载一次模型（8 线程 = 原来 8 次加载 ≈ 12 秒启动）。"""
    global _OCR_SINGLETON
    ocr = _OCR_SINGLETON
    if ocr is None:
        with _OCR_INIT_LOCK:
            if _OCR_SINGLETON is None:
                _OCR_SINGLETON = _create_ocr()
            ocr = _OCR_SINGLETON
    # RapidOCR 的 detector 在每次调用时会改写 preprocess_op。只隔离这个
    # 可变外壳，底层 ONNX 会话仍共享；不同尺寸图片并行时不会串用预处理参数。
    if getattr(_OCR_LOCAL, 'source', None) is not ocr:
        local = copy.copy(ocr)
        local.text_det = copy.copy(ocr.text_det)
        _OCR_LOCAL.source, _OCR_LOCAL.engine = ocr, local
    return _OCR_LOCAL.engine


def _patch_ocr_det_preprocess(ocr, det_limit_side_len: int = 1200):
    """修复 RapidOCR max 模式下忽略 limit_side_len 的问题，并用 float32 LUT / blobFromImage 零误差加速归一化。
    支持 _OCR_LOCAL.input_is_rgb 标志：当输入为 RGB ndarray 时免费在 blobFromImage 中 swapRB=True，
    正常无字图无需对整图执行 cv2.cvtColor(RGB2BGR)。"""
    text_det = getattr(ocr, "text_det", None)
    if text_det is None or not hasattr(text_det, "get_preprocess"):
        return False
    if getattr(text_det, "limit_type", None) != "max":
        return False
    try:
        import cv2
        import numpy as np
        from rapidocr_onnxruntime.ch_ppocr_det.utils import DetPreProcess
    except Exception:
        return False
    mean = getattr(text_det, "mean", None)
    std = getattr(text_det, "std", None)
    if mean is None or std is None or len(mean) != 3 or len(std) != 3:
        return False
    try:
        vals = np.arange(256, dtype=np.float32) * np.float32(1.0 / 255.0)
        mean_f32 = [np.float32(m) for m in mean]
        std_f32 = [np.float32(s) for s in std]
        if not all(s != 0 for s in std_f32):
            return False
        cap = int(getattr(text_det, "limit_side_len", det_limit_side_len) or det_limit_side_len)
        cap = max(32, cap)
        dp_inst = DetPreProcess(cap, "max", mean, std)
        uniform = (mean_f32[0] == mean_f32[1] == mean_f32[2]
                   and std_f32[0] == std_f32[1] == std_f32[2])
        supports_rgb = False
        if uniform:
            scale_f = float(1.0 / (255.0 * float(std_f32[0])))
            mean_val = float(mean_f32[0]) * 255.0
            mean_tuple = (mean_val, mean_val, mean_val)
            lut_1d = ((vals - mean_f32[0]) / std_f32[0]).astype(np.float32)
            try:
                def _fast_preprocess(img, _dp=dp_inst, _cv=cv2, _sf=scale_f, _mt=mean_tuple, _lut=lut_1d):
                    resized = _dp.resize(img)
                    if resized is None:
                        return None
                    if resized.ndim == 2:
                        plane = _lut[resized]
                        out = np.empty((1, 3, plane.shape[0], plane.shape[1]), dtype=np.float32)
                        out[0, 0] = plane
                        out[0, 1] = plane
                        out[0, 2] = plane
                        return out
                    swap = bool(getattr(_OCR_LOCAL, "input_is_rgb", False))
                    return _cv.dnn.blobFromImage(
                        resized, scalefactor=_sf, mean=_mt, swapRB=swap, crop=False
                    )
                supports_rgb = True
            except Exception:
                def _fast_preprocess(img, _dp=dp_inst, _lut=lut_1d):
                    resized = _dp.resize(img)
                    if resized is None:
                        return None
                    if resized.ndim == 2:
                        plane = _lut[resized]
                        out = np.empty((1, 3, plane.shape[0], plane.shape[1]), dtype=np.float32)
                        out[0, 0] = plane
                        out[0, 1] = plane
                        out[0, 2] = plane
                        return out
                    if getattr(_OCR_LOCAL, "input_is_rgb", False):
                        resized = resized[:, :, ::-1]
                    return np.ascontiguousarray(_lut[resized].transpose((2, 0, 1))[np.newaxis, :])
                supports_rgb = True
        else:
            luts = [((vals - mean_f32[c]) / std_f32[c]).astype(np.float32) for c in range(3)]

            def _fast_preprocess(img, _dp=dp_inst, _luts=luts, _cv=cv2):
                resized = _dp.resize(img)
                if resized is None:
                    return None
                if resized.ndim == 2:
                    out = np.empty((1, 3, resized.shape[0], resized.shape[1]), dtype=np.float32)
                    np.take(_luts[0], resized, out=out[0, 0])
                    np.take(_luts[1], resized, out=out[0, 1])
                    np.take(_luts[2], resized, out=out[0, 2])
                    return out
                swap = bool(getattr(_OCR_LOCAL, "input_is_rgb", False))
                c0, c1, c2 = _cv.split(resized)
                out = np.empty((1, 3, resized.shape[0], resized.shape[1]), dtype=np.float32)
                if swap:
                    np.take(_luts[0], c2, out=out[0, 0])
                    np.take(_luts[1], c1, out=out[0, 1])
                    np.take(_luts[2], c0, out=out[0, 2])
                else:
                    np.take(_luts[0], c0, out=out[0, 0])
                    np.take(_luts[1], c1, out=out[0, 1])
                    np.take(_luts[2], c2, out=out[0, 2])
                return out
            supports_rgb = True

        # 冒烟校验一次（含 RGB、BGR 与单通道灰度逐像素等价验证），失败时保持原始 get_preprocess
        probe_bgr = np.arange(64 * 64 * 3, dtype=np.uint8).reshape(64, 64, 3)
        probe = _fast_preprocess(probe_bgr)
        if probe is None or probe.dtype != np.float32 or probe.ndim != 4 or probe.shape[1] != 3:
            return False
        if supports_rgb:
            _OCR_LOCAL.input_is_rgb = True
            try:
                probe_rgb = _fast_preprocess(np.ascontiguousarray(probe_bgr[:, :, ::-1]))
            finally:
                _OCR_LOCAL.input_is_rgb = False
            if probe_rgb is None or not np.allclose(probe, probe_rgb, atol=1e-6):
                supports_rgb = False
        # 验证 2D 灰度图直通（免除无字亮通图的整图 GRAY2BGR 扩展）
        supports_gray = False
        try:
            probe_g = np.arange(64 * 64, dtype=np.uint8).reshape(64, 64)
            ref_g3 = _fast_preprocess(cv2.cvtColor(probe_g, cv2.COLOR_GRAY2BGR))
            got_g2 = _fast_preprocess(probe_g)
            if ref_g3 is not None and got_g2 is not None and np.allclose(ref_g3, got_g2, atol=1e-6):
                supports_gray = True
        except Exception:
            supports_gray = False
        text_det.get_preprocess = lambda _max_wh, _fn=_fast_preprocess: _fn
        text_det._supports_gray_2d = supports_gray
        return supports_rgb
    except Exception:
        return False


def _patch_ocr_pipeline(ocr, det_rgb_direct: bool):
    """对 RapidOCR 的裁片、方向分类与文字识别做 100% 数值等价加速（零拷贝 + float32 LUT）。"""
    import math
    import cv2
    import numpy as np

    lut_norm = ((np.arange(256, dtype=np.float32) / np.float32(255.0)) - np.float32(0.5)) / np.float32(0.5)
    rgb_direct_ok = False

    # 1) 加速 get_crop_img_list（去除 copy.deepcopy(box)，且在 RGB 直通模式下仅对极小裁片转 BGR）
    if hasattr(ocr, "get_crop_img_list"):
        def _fast_get_crop_img_list(img, dt_boxes):
            is_rgb = bool(getattr(_OCR_LOCAL, "input_is_rgb", False))
            img_crop_list = []
            for box in dt_boxes:
                pts = np.asarray(box, dtype=np.float32)
                img_crop_width = int(max(
                    np.linalg.norm(pts[0] - pts[1]),
                    np.linalg.norm(pts[2] - pts[3]),
                ))
                img_crop_height = int(max(
                    np.linalg.norm(pts[0] - pts[3]),
                    np.linalg.norm(pts[1] - pts[2]),
                ))
                pts_std = np.array(
                    [[0, 0], [img_crop_width, 0], [img_crop_width, img_crop_height], [0, img_crop_height]],
                    dtype=np.float32,
                )
                M = cv2.getPerspectiveTransform(pts, pts_std)
                dst_img = cv2.warpPerspective(
                    img, M, (img_crop_width, img_crop_height),
                    borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC,
                )
                if dst_img.ndim == 2:
                    dst_img = cv2.cvtColor(dst_img, cv2.COLOR_GRAY2BGR)
                elif is_rgb and dst_img.ndim == 3 and dst_img.shape[2] == 3:
                    dst_img = cv2.cvtColor(dst_img, cv2.COLOR_RGB2BGR)
                if dst_img.shape[0] * 1.0 / max(1, dst_img.shape[1]) >= 1.5:
                    dst_img = np.rot90(dst_img)
                img_crop_list.append(dst_img)
            return img_crop_list

        ocr.get_crop_img_list = _fast_get_crop_img_list
        rgb_direct_ok = bool(det_rgb_direct)
        if getattr(getattr(ocr, "text_det", None), "_supports_gray_2d", False) and hasattr(ocr, "load_img"):
            orig_load_img = ocr.load_img
            def _fast_load_img(img_content, _orig=orig_load_img):
                if (getattr(_OCR_LOCAL, "input_is_gray", False)
                        and isinstance(img_content, np.ndarray)
                        and img_content.ndim == 2 and img_content.dtype == np.uint8):
                    return img_content
                return _orig(img_content)
            ocr.load_img = _fast_load_img
            ocr._gray_direct = True

    # 2) 加速 TextClassifier（去 deepcopy + 预分配 batch + LUT）
    text_cls = getattr(ocr, "text_cls", None)
    if text_cls is not None and all(
        hasattr(text_cls, attr) for attr in ("cls_image_shape", "cls_batch_num", "cls_thresh", "infer", "postprocess_op", "resize_norm_img")
    ):
        try:
            img_c, img_h, img_w = text_cls.cls_image_shape
            probe_in = np.arange(32 * 96 * 3, dtype=np.uint8).reshape(32, 96, 3)
            ref_cls = text_cls.resize_norm_img(probe_in)

            def _fast_cls_norm_into(img, dst_slice, _c=img_c, _h=img_h, _w=img_w, _lut=lut_norm):
                h, w = img.shape[:2]
                ratio = w / float(h)
                resized_w = _w if math.ceil(_h * ratio) > _w else int(math.ceil(_h * ratio))
                resized = cv2.resize(img, (resized_w, _h))
                if _c == 1:
                    dst_slice[0, :, :resized_w] = _lut[resized]
                else:
                    dst_slice[:, :, :resized_w] = _lut[resized].transpose((2, 0, 1))

            probe_out = np.zeros((img_c, img_h, img_w), dtype=np.float32)
            _fast_cls_norm_into(probe_in, probe_out)
            if np.array_equal(ref_cls, probe_out):
                class _FastTextClsProxy:
                    def __init__(self, inner):
                        self._inner = inner

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                    def __call__(self, img_list):
                        inner = self._inner
                        if isinstance(img_list, np.ndarray):
                            imgs = [img_list]
                        else:
                            imgs = list(img_list)
                        img_num = len(imgs)
                        if img_num == 0:
                            return imgs, [], 0.0
                        width_list = [im.shape[1] / float(im.shape[0]) for im in imgs]
                        indices = np.argsort(np.array(width_list))
                        cls_res = [["", 0.0]] * img_num
                        batch_num = inner.cls_batch_num
                        c_, h_, w_ = inner.cls_image_shape
                        elapse = 0.0
                        for beg in range(0, img_num, batch_num):
                            end = min(img_num, beg + batch_num)
                            bsz = end - beg
                            batch = np.zeros((bsz, c_, h_, w_), dtype=np.float32)
                            for b_i, ino in enumerate(range(beg, end)):
                                _fast_cls_norm_into(imgs[indices[ino]], batch[b_i])
                            t0 = time.time()
                            prob_out = inner.infer(batch)[0]
                            cls_result = inner.postprocess_op(prob_out)
                            elapse += time.time() - t0
                            for rno, (label, score) in enumerate(cls_result):
                                idx_orig = indices[beg + rno]
                                cls_res[idx_orig] = [label, score]
                                if "180" in label and score > inner.cls_thresh:
                                    imgs[idx_orig] = cv2.rotate(imgs[idx_orig], 1)
                        return imgs, cls_res, elapse

                ocr.text_cls = _FastTextClsProxy(text_cls)
        except Exception:
            pass

    # 3) 加速 TextRecognizer（预分配 batch + float32 LUT 零冗余拷贝）
    text_rec = getattr(ocr, "text_rec", None)
    if text_rec is not None and all(
        hasattr(text_rec, attr) for attr in ("rec_image_shape", "rec_batch_num", "session", "postprocess_op", "resize_norm_img")
    ):
        try:
            rc, rh, rw = text_rec.rec_image_shape[:3]
            probe_in = np.arange(32 * 96 * 3, dtype=np.uint8).reshape(32, 96, 3)
            max_r = max(rw / rh, 96 / 32.0)
            ref_rec = text_rec.resize_norm_img(probe_in, max_r)
            out_w_probe = int(rh * max_r)

            def _fast_rec_norm_into(img, dst_slice, target_w, _h=rh, _lut=lut_norm):
                h, w = img.shape[:2]
                ratio = w / float(h)
                resized_w = target_w if math.ceil(_h * ratio) > target_w else int(math.ceil(_h * ratio))
                resized = cv2.resize(img, (resized_w, _h))
                dst_slice[:, :, :resized_w] = _lut[resized].transpose((2, 0, 1))

            probe_out = np.zeros((rc, rh, out_w_probe), dtype=np.float32)
            _fast_rec_norm_into(probe_in, probe_out, out_w_probe)
            if np.array_equal(ref_rec, probe_out):
                class _FastTextRecProxy:
                    def __init__(self, inner):
                        self._inner = inner

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                    def __call__(self, img_list, return_word_box: bool = False):
                        inner = self._inner
                        if isinstance(img_list, np.ndarray):
                            imgs = [img_list]
                        else:
                            imgs = img_list
                        img_num = len(imgs)
                        if img_num == 0:
                            return [], 0.0
                        width_list = [im.shape[1] / float(im.shape[0]) for im in imgs]
                        indices = np.argsort(np.array(width_list))
                        rec_res = [("", 0.0)] * img_num
                        batch_num = inner.rec_batch_num
                        imgC, imgH, imgW = inner.rec_image_shape[:3]
                        base_ratio = imgW / imgH
                        elapse = 0.0
                        for beg in range(0, img_num, batch_num):
                            end = min(img_num, beg + batch_num)
                            max_wh_ratio = base_ratio
                            wh_ratio_list = []
                            for ino in range(beg, end):
                                h, w = imgs[indices[ino]].shape[0:2]
                                wh_ratio = w * 1.0 / h
                                if wh_ratio > max_wh_ratio:
                                    max_wh_ratio = wh_ratio
                                wh_ratio_list.append(wh_ratio)
                            target_w = int(imgH * max_wh_ratio)
                            bsz = end - beg
                            batch = np.zeros((bsz, imgC, imgH, target_w), dtype=np.float32)
                            for b_i, ino in enumerate(range(beg, end)):
                                _fast_rec_norm_into(imgs[indices[ino]], batch[b_i], target_w)
                            t0 = time.time()
                            preds = inner.session(batch)[0]
                            rec_result = inner.postprocess_op(
                                preds, return_word_box,
                                wh_ratio_list=wh_ratio_list, max_wh_ratio=max_wh_ratio,
                            )
                            for rno, one_res in enumerate(rec_result):
                                rec_res[indices[beg + rno]] = one_res
                            elapse += time.time() - t0
                        return rec_res, elapse

                ocr.text_rec = _FastTextRecProxy(text_rec)
        except Exception:
            pass

    ocr._rgb_direct = rgb_direct_ok


def _create_ocr():
    from rapidocr_onnxruntime import RapidOCR
    try:
        from rapidocr_onnxruntime.utils.infer_engine import OrtInferSession
    except Exception:
        OrtInferSession = None

    # 默认 limit_type='min' 会把宽条带放大到 736px 高，慢数倍；
    # 用 max 限制长边，广告水印字足够大，精度够用。
    # 实测：单会话配合 allow_spinning=0 及自适应 intra 线程（4 核用 2，8+ 核用 4），
    # 既避免多线程并发自旋争抢 CPU，又显著提升单图与并发吞吐，且逐字输出 100% 一致。
    cpu_cnt = os.cpu_count() or 4
    intra_threads = max(2, min(4, cpu_cnt // 2))
    common = dict(det_limit_type="max", det_limit_side_len=1200,
                  intra_op_num_threads=intra_threads, inter_op_num_threads=1)
    # 装了 onnxruntime-directml 时 GPU 跑 OCR（RTX 5070 实测约 2.6 倍提速）；
    # 关闭或异常时回退 CPU。GPU 不生效/报错时把 USE_GPU 改为 False 即可。
    ocr = None
    if USE_GPU:
        try:
            import numpy as np
            ocr = RapidOCR(**common, det_use_dml=True, cls_use_dml=True, rec_use_dml=True)
            ocr(np.zeros((32, 32, 3), dtype="uint8"))  # 试跑一次，构造成功但推理崩溃也算失败
            global USING_GPU
            USING_GPU = True
        except Exception:
            ocr = None
    if ocr is None:
        # RapidOCR 默认关闭了 ONNX Runtime 的 CPU 内存池（enable_cpu_mem_arena=False），
        # 每次推理都会对中间张量频繁向系统申请/释放大块内存，拖慢 2~3 倍；
        # 启用内存池与内存模式复用完全不改变模型权重与算子数值（实测逐字 100% 一致）。
        orig_desc = OrtInferSession.__dict__.get("_init_sess_opts") if OrtInferSession is not None else None
        orig_opts = getattr(OrtInferSession, "_init_sess_opts", None) if OrtInferSession is not None else None
        if orig_opts is not None:
            def _arena_opts(config):
                so = orig_opts(config)
                so.enable_cpu_mem_arena = True
                so.enable_mem_pattern = True
                try:
                    import onnxruntime as _ort
                    so.graph_optimization_level = _ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                except Exception:
                    pass
                try:
                    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
                    so.add_session_config_entry("session.set_denormal_as_zero", "1")
                except Exception:
                    pass
                return so
            OrtInferSession._init_sess_opts = staticmethod(_arena_opts)
        try:
            try:
                ocr = RapidOCR(**common)
            except Exception:
                ocr = RapidOCR()
        finally:
            if OrtInferSession is not None and orig_opts is not None:
                if orig_desc is not None:
                    OrtInferSession._init_sess_opts = orig_desc
                else:
                    OrtInferSession._init_sess_opts = staticmethod(orig_opts)
    for sub in (getattr(ocr, "text_det", None), getattr(ocr, "text_cls", None), getattr(ocr, "text_rec", None)):
        sess = getattr(sub, "infer", None) or getattr(sub, "session", None)
        if sess is not None and hasattr(sess, "get_input_names") and hasattr(sess, "get_output_names"):
            try:
                in_names = list(sess.get_input_names())
                out_names = list(sess.get_output_names())
                sess.get_input_names = lambda _n=in_names: _n
                sess.get_output_names = lambda _n=out_names: _n
            except Exception:
                pass
    det_rgb_direct = _patch_ocr_det_preprocess(ocr, common["det_limit_side_len"])
    _patch_ocr_pipeline(ocr, det_rgb_direct)
    return ocr


def _ocr_ndarray(img) -> list[str]:
    """img: PIL.Image 或 np.ndarray（RGB/GRAY）→ RapidOCR 文本列表（识别失败返回空）"""
    import cv2
    import numpy as np

    engine = get_ocr()
    rgb_direct = bool(getattr(engine, "_rgb_direct", False))
    gray_direct = bool(getattr(engine, "_gray_direct", False))
    use_rgb_flag = False
    use_gray_flag = False
    if isinstance(img, np.ndarray):
        if img.ndim == 2:
            if gray_direct and img.dtype == np.uint8:
                arr = img if img.flags["C_CONTIGUOUS"] else np.ascontiguousarray(img)
                use_gray_flag = True
            else:
                arr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif rgb_direct and img.ndim == 3 and img.shape[2] == 3:
            arr = img if img.flags["C_CONTIGUOUS"] else np.ascontiguousarray(img)
            use_rgb_flag = True
        else:
            arr = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
    else:
        mode = getattr(img, "mode", None)
        if mode == "RGB":
            raw = np.asarray(img)
            if rgb_direct:
                arr = raw if raw.flags["C_CONTIGUOUS"] else np.ascontiguousarray(raw)
                use_rgb_flag = True
            else:
                arr = cv2.cvtColor(raw, cv2.COLOR_RGB2BGR)
        elif mode == "L":
            raw = np.asarray(img)
            if gray_direct and raw.ndim == 2 and raw.dtype == np.uint8:
                arr = raw if raw.flags["C_CONTIGUOUS"] else np.ascontiguousarray(raw)
                use_gray_flag = True
            else:
                arr = cv2.cvtColor(raw, cv2.COLOR_GRAY2BGR)
        else:
            raw = np.asarray(img.convert("RGB"))
            if rgb_direct:
                arr = raw if raw.flags["C_CONTIGUOUS"] else np.ascontiguousarray(raw)
                use_rgb_flag = True
            else:
                arr = cv2.cvtColor(raw, cv2.COLOR_RGB2BGR)
    prev_flag = getattr(_OCR_LOCAL, "input_is_rgb", False)
    prev_gray = getattr(_OCR_LOCAL, "input_is_gray", False)
    _OCR_LOCAL.input_is_rgb = use_rgb_flag
    _OCR_LOCAL.input_is_gray = use_gray_flag
    try:
        result, _elapse = engine(arr)
    except Exception as e:
        raise RuntimeError(f'OCR 推理失败：{e}') from e
    finally:
        _OCR_LOCAL.input_is_rgb = prev_flag
        _OCR_LOCAL.input_is_gray = prev_gray
    if not result:
        return []
    return [str(item[1]) for item in result]


def _bright_dilated_array(mask):
    import cv2
    import numpy as np

    # 对 bool 掩码（True=黑字前景, False=白底背景）执行 erode 与原 dilate(where(mask, 0, 255), 3x3) 逐像素等价
    eroded = cv2.erode(mask.view(np.uint8) if mask.dtype == np.bool_ else mask.astype(np.uint8, copy=False),
                       np.ones((3, 3), dtype=np.uint8))
    return cv2.threshold(eroded, 0, 255, cv2.THRESH_BINARY_INV)[1]


def _bright_from_mask(mask) -> Image.Image:
    return Image.fromarray(_bright_dilated_array(mask))


def _bright_prepare_ocr_roi(mask, ksize: int = 41, pad: int = 32):
    """单链路 0/1 uint8 亮通水印预处理（与 _bright_dilated_array -> _strip_large_solid_bright -> _crop_bright_roi 逐像素等价）：
    全程免除整图 0/255 分配与重复 bool 扫描，仅在通过门控后对紧致小 ROI 转为 0/255 灰度图。"""
    import cv2
    import numpy as np

    eroded = cv2.erode(mask.view(np.uint8) if mask.dtype == np.bool_ else mask.astype(np.uint8, copy=False),
                       np.ones((3, 3), dtype=np.uint8))
    h, w = eroded.shape[:2]
    if min(h, w) >= ksize:
        factor = 4 if min(h, w) >= ksize * 2 else 2
        sh, sw = max(1, h // factor), max(1, w // factor)
        fg_s = cv2.resize(eroded, (sw, sh), interpolation=cv2.INTER_AREA)
        fg_bin = (fg_s > 0).view(np.uint8)
        k = max(3, (ksize // factor) | 1)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
        opened = cv2.morphologyEx(fg_bin, cv2.MORPH_OPEN, kernel)
        if cv2.countNonZero(opened) > 0:
            solid = cv2.dilate(opened, np.ones((3, 3), dtype=np.uint8))
            solid_full = cv2.resize(solid, (w, h), interpolation=cv2.INTER_NEAREST) > 0
            eroded[solid_full] = 0
    n_black = int(cv2.countNonZero(eroded))
    total_px = h * w
    if n_black < total_px * 0.0005 or n_black > total_px * 0.998:
        return None
    bx, by, bw, bh = cv2.boundingRect(eroded)
    if bw <= 0 or bh <= 0:
        return None
    y0 = max(0, by - pad)
    y1 = min(h, by + bh + pad)
    x0 = max(0, bx - pad)
    x1 = min(w, bx + bw + pad)
    if (y1 - y0) * (x1 - x0) < total_px * 0.78:
        sub = eroded[y0:y1, x0:x1]
    else:
        sub = eroded
    return cv2.threshold(sub, 0, 255, cv2.THRESH_BINARY_INV)[1]


def _crop_bright_roi(dilated, pad: int = 32):
    """裁剪亮通二值图（黑字 0 / 白底 255）的紧致外接框，保留白边以提速 OCR。"""
    import cv2
    import numpy as np

    fg_u8 = (dilated == 0).view(np.uint8)
    bx, by, bw, bh = cv2.boundingRect(fg_u8)
    if bw <= 0 or bh <= 0:
        return None
    h, w = dilated.shape[:2]
    y0 = max(0, by - pad)
    y1 = min(h, by + bh + pad)
    x0 = max(0, bx - pad)
    x1 = min(w, bx + bw + pad)
    if (y1 - y0) * (x1 - x0) < dilated.size * 0.78:
        return np.ascontiguousarray(dilated[y0:y1, x0:x1])
    return dilated


def _strip_large_solid_bright(dilated, ksize: int = 41):
    """剔除亮通二值图（0=亮笔画前景, 255=背景）中宽于 ksize 的大块连续实心亮白背景。
    专治漫画白底/对话框/高光墙面导致的无效二次 OCR，完整保留细小半透明水印文字笔画。"""
    import cv2
    import numpy as np

    h, w = dilated.shape[:2]
    if min(h, w) < ksize:
        return dilated
    # 大图使用 4× 降采样提速形态学开运算，小图保持 2× 确保细小背景也能精准剔除
    factor = 4 if min(h, w) >= ksize * 2 else 2
    fg_u8 = (dilated == 0).view(np.uint8)
    sh, sw = max(1, h // factor), max(1, w // factor)
    fg_s = cv2.resize(fg_u8, (sw, sh), interpolation=cv2.INTER_AREA)
    fg_bin = (fg_s > 0).view(np.uint8)
    k = max(3, (ksize // factor) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
    opened = cv2.morphologyEx(fg_bin, cv2.MORPH_OPEN, kernel)
    if cv2.countNonZero(opened) == 0:
        return dilated
    solid = cv2.dilate(opened, np.ones((3, 3), dtype=np.uint8))
    solid_full = cv2.resize(solid, (w, h), interpolation=cv2.INTER_NEAREST) > 0
    cleaned = dilated.copy()
    cleaned[solid_full] = 255
    return cleaned


def is_blank_image(img) -> bool:
    """只有每个 RGB 通道均完全一致时才跳过；稀疏文字和等亮度色差不能跳过。
    兼容 PIL.Image 与 RGB/GRAY np.ndarray（避免热路径反复 PIL↔NumPy 拷贝）。"""
    import numpy as np
    if isinstance(img, np.ndarray):
        if img.size == 0:
            return True
        h, w = img.shape[:2]
        if w >= 32 and h >= 32:
            sample = img[::16, ::16]
            if not np.all(sample == sample[0, 0]):
                return False
        if img.ndim == 2:
            return bool(img.min() == img.max())
        first = img[0, 0]
        return bool(np.all(img == first))
    rgb = img if img.mode == 'RGB' else img.convert('RGB')
    w, h = rgb.size
    if w >= 32 and h >= 32:
        sample = np.asarray(rgb)[::16, ::16]
        if not np.all(sample == sample[0, 0]):
            return False
    return all(low == high for low, high in rgb.getextrema())


def _wrap_rgb_array(arr) -> Image.Image:
    """将独占 C 连续 RGB uint8 ndarray 零拷贝封装为 PIL.Image，避免整图二次 memcpy。"""
    import numpy as np
    if not arr.flags["C_CONTIGUOUS"]:
        arr = np.ascontiguousarray(arr)
    h, w = int(arr.shape[0]), int(arr.shape[1])
    res = Image.frombuffer("RGB", (w, h), arr, "raw", "RGB", 0, 1)
    res.readonly = 0
    res._rgb_arr = arr
    return res


def _pil_to_rgb(im: Image.Image) -> Image.Image:
    """无损安全转 8-bit RGB：
    1) 普通不透明 RGB/L/CMYK/YCbCr 保持原生快速路径，零额外整图二次拷贝；
    2) 16-bit / 浮点灰度图（I;16 / I / F）按动态范围线性映射到 0..255，避免 Pillow 直接截断成全白；
    3) 含透明通道的贴纸/水印/二维码（RGBA / LA / PA / P+transparency）按前景明度合成到对比衬底，
       避免黑字透明底或白字透明底在丢弃 Alpha 后变成纯黑/纯白导致漏检与黑块预览。"""
    mode = im.mode
    if mode == "RGB":
        import numpy as np
        arr = np.array(im, copy=True)
        return _wrap_rgb_array(arr)
    if mode.startswith("I;16") or mode in ("I", "F"):
        import numpy as np
        arr = np.asarray(im, dtype=np.float32)
        if arr.size:
            finite = np.nan_to_num(arr, nan=0.0, posinf=65535.0, neginf=0.0)
            hi = float(finite.max())
            if mode.startswith("I;16") or hi > 255.0:
                scale = (255.0 / 65535.0) if hi <= 65535.0 else (255.0 / hi)
                finite = finite * scale
            elif mode == "F" and 0.0 < hi <= 1.0:
                finite = finite * 255.0
            u8 = np.clip(finite, 0.0, 255.0).astype(np.uint8)
        else:
            u8 = arr.astype(np.uint8)
        return Image.fromarray(u8).convert("RGB")
    if mode in ("RGBA", "LA", "PA") or (mode == "P" and "transparency" in im.info):
        import numpy as np
        rgba = im if mode == "RGBA" else im.convert("RGBA")
        arr = np.asarray(rgba)
        alpha = arr[:, :, 3]
        if int(alpha.min()) < 255:
            sample = arr[::4, ::4] if min(arr.shape[:2]) >= 64 else arr
            fg = sample[:, :, :3][sample[:, :, 3] > 16]
            if fg.size == 0:
                # 极细或极低透明度白字水印被 1/16 抽样漏过时，退回全图低阈值检测防白底隐身
                fg = arr[:, :, :3][alpha > 4]
            use_dark_bg = bool(fg.size and float(fg.mean()) > 220.0)
            bg_rgb = np.array((48, 48, 52) if use_dark_bg else (255, 255, 255), dtype=np.uint16)
            a16 = alpha.astype(np.uint16)[:, :, None]
            out = ((arr[:, :, :3].astype(np.uint16) * a16 + bg_rgb * (np.uint16(255) - a16) + np.uint16(127)) // np.uint16(255)).astype(np.uint8)
            return _wrap_rgb_array(out)
        out = np.ascontiguousarray(arr[:, :, :3])
        return _wrap_rgb_array(out)
    return im.convert("RGB")


_ORIENTATION_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def _get_exif_orientation(im: Image.Image) -> int:
    try:
        return int(im.getexif().get(274, 1) or 1)
    except Exception:
        return 1


def _apply_orientation(im: Image.Image, orient: int) -> Image.Image:
    """按已知 EXIF Orientation 几何转正，不依赖降采样后是否仍保留 EXIF 元数据。"""
    method = _ORIENTATION_TRANSPOSE.get(orient)
    if method is None:
        return im
    try:
        return im.transpose(method)
    except Exception:
        return im


def _resize_rgb_bounded(img: Image.Image, max_dim: int) -> Image.Image:
    w, h = img.size
    long_side = max(w, h)
    if long_side <= max_dim:
        return img
    scale = max_dim / long_side
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    try:
        import cv2
        import numpy as np
        src_arr = getattr(img, "_rgb_arr", None)
        if src_arr is None or src_arr.shape[:2] != (h, w):
            src_arr = np.asarray(img)
        resized = cv2.resize(src_arr, (nw, nh), interpolation=cv2.INTER_AREA)
        return _wrap_rgb_array(resized)
    except Exception:
        return ImageOps.contain(img, (max_dim, max_dim))


def _decode_bounded_rgb(im: Image.Image, max_dim: int | None, transpose_exif: bool = False,
                        orient: int | None = None) -> Image.Image:
    """在安全内存边界内将图像转为 8-bit RGB（按需先做 JPEG draft 与快速整数降采样再转正/合成）。"""
    if transpose_exif and orient is None:
        orient = _get_exif_orientation(im)
    if max_dim is not None:
        try:
            im.draft("RGB", (max_dim, max_dim))
        except Exception:
            pass
        w, h = im.size
        long_side = max(w, h)
        if long_side >= max_dim * 2 and im.mode in ("RGB", "RGBA", "L", "LA"):
            factor = max(1, long_side // (max_dim * 2))
            if factor >= 2 and min(w, h) // factor >= 32:
                try:
                    im = im.reduce(factor)
                except Exception:
                    pass
    if transpose_exif and orient and orient != 1:
        im = _apply_orientation(im, orient)
    # RGB 大图直接缩小并生成新数组，省去 _pil_to_rgb 内多余的整图 copy
    if max_dim is not None and im.mode == "RGB" and max(im.size) > max_dim:
        return _resize_rgb_bounded(im, max_dim)
    img = _pil_to_rgb(im)
    if max_dim is not None and max(img.size) > max_dim:
        img = _resize_rgb_bounded(img, max_dim)
    return img


def load_pixel_image(path: Path, max_dim: int) -> Image.Image:
    """为 QR/OCR 加载像素；JPEG 走 draft 快速降采样，非 JPEG 大图整数缩减防内存暴涨。
    必须 with：Image.open 持有文件句柄，扫描几千张不关闭会耗尽句柄/锁住文件。"""
    with Image.open(path) as im:
        return _decode_bounded_rgb(im, max_dim, transpose_exif=False)


def load_display_image(path: Path, max_dim=None):
    """显示专用方向处理；不更改识别通道的像素、尺寸或算法。"""
    with Image.open(path) as im:
        original = im.size
        orient = _get_exif_orientation(im)
        if orient in (5, 6, 7, 8):
            original = original[::-1]
        image = _decode_bounded_rgb(im, max_dim, transpose_exif=True, orient=orient)
    return image, original


def _qr_format_word(value: int) -> int:
    """QR 格式信息的 5 位内容、10 位 BCH 校验及固定掩码。"""
    remainder = value << 10
    for shift in range(4, -1, -1):
        if remainder & (1 << (shift + 10)):
            remainder ^= 0x537 << shift
    return ((value << 10) | remainder) ^ 0x5412


_QR_FORMAT_WORDS = tuple(_qr_format_word(value) for value in range(32))


def _has_qr_structure(gray, corners) -> bool:
    """无法解码时，核对定位图案、双轴时序及两份格式信息。"""
    import cv2
    import numpy as np

    quad = np.asarray(corners, dtype=np.float32).reshape(4, 2)
    if not np.isfinite(quad).all() or not cv2.isContourConvex(quad):
        return False
    edges = np.linalg.norm(quad - np.roll(quad, 1, axis=0), axis=1)
    min_edge = float(edges.min())
    max_edge = float(edges.max())
    if min_edge < 21 or max_edge / max(min_edge, 1e-5) > 3.2:
        return False
    side = 354  # QR 最多 177×177 个模块，每个模块至少两点用于采样。
    target = np.float32([(0, 0), (side-1, 0), (side-1, side-1), (0, side-1)])
    warp = cv2.warpPerspective(gray, cv2.getPerspectiveTransform(quad, target), (side, side))
    _, binary = cv2.threshold(warp, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    # 8×8 模板包含 7×7 定位图案以及内侧的浅色分隔边。
    finder = np.zeros((8, 8), dtype=bool)
    finder[:7, :7] = True
    finder[1:6, 1:6] = False
    finder[2:5, 2:5] = True
    for size in range(21, min(177, int(min_edge)) + 1, 4):
        centers = ((np.arange(size) + .5) * side / size).astype(int)
        c_head, c_tail = centers[:8], centers[-8:]
        # 先只采样三个 8×8 角点，不通过则无需分配完整 size×size 模块网格
        if (np.count_nonzero((binary[np.ix_(c_head, c_head)] == 0) != finder) > 6
                or np.count_nonzero((binary[np.ix_(c_head, c_tail)] == 0)[:, ::-1] != finder) > 6
                or np.count_nonzero((binary[np.ix_(c_tail, c_head)] == 0)[::-1] != finder) > 6):
            continue
        grid = binary[np.ix_(centers, centers)] == 0
        timing = np.arange(8, size - 8) % 2 == 0
        if ((grid[6, 8:-8] == timing).mean() < .8 or (grid[8:-8, 6] == timing).mean() < .8):
            continue
        for modules in (grid, grid.T):  # 镜像图的格式信息沿对角线翻转。
            first = [*modules[:6, 8], modules[7, 8], modules[8, 8], modules[8, 7], *modules[8, :6][::-1]]
            second = [*modules[8, -8:][::-1], *modules[-7:, 8]]
            a, b = (sum(int(bit) << i for i, bit in enumerate(bits)) for bits in (first, second))
            if any((a ^ word).bit_count() <= 2 and (b ^ word).bit_count() <= 2 for word in _QR_FORMAT_WORDS):
                return True
    return False


_QR_LOCAL = threading.local()


def detect_qr(img, *, retry_image=None) -> tuple[list[str], bool]:
    """返回已解码的内容及可信二维码证据，候选轮廓本身不计入。支持 PIL.Image 或 2D ndarray 灰度图。"""
    import cv2
    import numpy as np

    verified = False
    detector = getattr(_QR_LOCAL, "detector", None)
    if detector is None:
        detector = cv2.QRCodeDetector()
        _QR_LOCAL.detector = detector
    for pass_idx, image in enumerate((img, retry_image)):
        if image is None:
            break
        if isinstance(image, np.ndarray):
            gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
        elif image.mode == "L":
            gray = np.asarray(image)
        else:
            rgb = image if image.mode == "RGB" else image.convert("RGB")
            gray = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2GRAY)
        if min(gray.shape[:2]) < 21:
            return [], verified
        try:
            _, decoded, points, _ = detector.detectAndDecodeMulti(gray)
        except cv2.error:
            break
        except UnicodeDecodeError:
            decoded = ()
            try:
                _, points = detector.detectMulti(gray)
            except cv2.error:
                points = None
        texts = [text for text in (decoded or ()) if text and text.strip()]
        if texts:
            return texts, True
        if points is None or not len(points):
            break
        # 缩图识别出的候选若具备定位结构或尺寸过小（21<=min_edge<100 且边长比合法），才在更大图上重试解码；
        # 大尺寸非二维码矩形框（漫画分格/窗框）或极端狭长假框（文字噪点）无需重复全图检测。
        has_small = False
        for corners in points:
            quad = np.asarray(corners, dtype=np.float32).reshape(4, 2)
            if not np.isfinite(quad).all():
                continue
            edges = np.linalg.norm(quad - np.roll(quad, 1, axis=0), axis=1)
            min_e = float(edges.min())
            max_e = float(edges.max())
            if min_e < 21 or max_e / max(min_e, 1e-5) > 3.2:
                continue
            if min_e < 100:
                has_small = True
            if _has_qr_structure(gray, corners):
                verified = True
        if pass_idx == 0 and not verified and not has_small:
            break
    return [], verified


_PYZBAR_SENTINEL = object()
_PYZBAR_CACHE = _PYZBAR_SENTINEL
_PYZBAR_LOCK = threading.Lock()
_PYZBAR_FAST_LOCAL = threading.local()


class _ZBarQRScanner:
    """线程局部复用的 ZBar QR 专用扫描器，避免每张图重复创建/配置/销毁扫描器及整图 tobytes() 拷贝。"""

    def __init__(self, mod_bundle):
        self._bundle = mod_bundle
        self._scanner = mod_bundle["create_scanner"]()
        if not self._scanner:
            raise RuntimeError("zbar_image_scanner_create failed")
        ZBarSymbol = mod_bundle["ZBarSymbol"]
        ZBarConfig = mod_bundle["ZBarConfig"]
        set_cfg = mod_bundle["set_config"]
        for sym in ZBarSymbol:
            if sym != ZBarSymbol.QRCODE:
                set_cfg(self._scanner, sym, ZBarConfig.CFG_ENABLE, 0)
        set_cfg(self._scanner, ZBarSymbol.QRCODE, ZBarConfig.CFG_ENABLE, 1)

    def scan_gray(self, arr) -> list[str]:
        import ctypes
        b = self._bundle
        h, w = int(arr.shape[0]), int(arr.shape[1])
        ptr = arr.ctypes.data_as(ctypes.c_void_p)
        with b["image_ctx"]() as img:
            b["set_format"](img, b["fourcc_l800"])
            b["set_size"](img, w, h)
            b["set_data"](img, ptr, int(arr.nbytes), None)
            decoded = b["scan_image"](self._scanner, img)
            if decoded < 0:
                raise RuntimeError("zbar_scan_image error")
            res = list(b["decode_symbols"](b["symbols_for_image"](img)))
        out = []
        for r in res:
            try:
                t = r.data.decode("utf-8", "replace").strip()
            except Exception:
                continue
            if t:
                out.append(t)
        return out

    def __del__(self):
        sc = getattr(self, "_scanner", None)
        b = getattr(self, "_bundle", None)
        if sc and b:
            try:
                b["destroy_scanner"](sc)
            except Exception:
                pass
            self._scanner = None


def _get_pyzbar():
    """进程级缓存 pyzbar 模块引用，避免无库环境下每张图重复 import。"""
    global _PYZBAR_CACHE
    if _PYZBAR_CACHE is _PYZBAR_SENTINEL:
        with _PYZBAR_LOCK:
            if _PYZBAR_CACHE is _PYZBAR_SENTINEL:
                try:
                    from pyzbar import pyzbar as _pz_mod
                    from pyzbar import wrapper as _pz_wrap
                    fast_bundle = None
                    try:
                        fast_bundle = {
                            "ZBarSymbol": _pz_mod.ZBarSymbol,
                            "ZBarConfig": _pz_wrap.ZBarConfig,
                            "create_scanner": _pz_wrap.zbar_image_scanner_create,
                            "destroy_scanner": _pz_wrap.zbar_image_scanner_destroy,
                            "set_config": _pz_wrap.zbar_image_scanner_set_config,
                            "image_ctx": _pz_mod._image,
                            "fourcc_l800": _pz_mod._FOURCC["L800"],
                            "set_format": _pz_wrap.zbar_image_set_format,
                            "set_size": _pz_wrap.zbar_image_set_size,
                            "set_data": _pz_wrap.zbar_image_set_data,
                            "scan_image": _pz_wrap.zbar_scan_image,
                            "decode_symbols": _pz_mod._decode_symbols,
                            "symbols_for_image": _pz_mod._symbols_for_image,
                        }
                    except Exception:
                        fast_bundle = None
                    _PYZBAR_CACHE = (_pz_mod.ZBarSymbol, _pz_mod.decode, fast_bundle)
                except Exception:
                    _PYZBAR_CACHE = None
    return _PYZBAR_CACHE


def decode_qr_texts(img) -> list[str]:
    """pyzbar 主解码通道：实测对 OpenCV 解不出的真实二维码（带 logo 的低清贴片）
    也能解出 t.me 链接，且仅 10~20ms/张，不比 OpenCV 慢。
    pyzbar 未安装或解码失败时返回 []（调用方回退 OpenCV 行为）。"""
    mod = _get_pyzbar()
    if mod is None:
        return []
    ZBarSymbol, _zb_decode = mod[0], mod[1]
    fast_bundle = mod[2] if len(mod) > 2 else None
    try:
        import numpy as np
        gray = None
        if isinstance(img, np.ndarray) and img.ndim == 2 and img.dtype == np.uint8:
            gray = img if img.flags["C_CONTIGUOUS"] else np.ascontiguousarray(img)
        elif fast_bundle is not None and isinstance(img, Image.Image):
            im_l = img if img.mode == "L" else img.convert("L")
            arr_l = np.asarray(im_l)
            if arr_l.ndim == 2 and arr_l.dtype == np.uint8:
                gray = arr_l if arr_l.flags["C_CONTIGUOUS"] else np.ascontiguousarray(arr_l)
        if fast_bundle is not None and gray is not None and gray.size > 0:
            scanner = getattr(_PYZBAR_FAST_LOCAL, "scanner", None)
            if scanner is None or getattr(_PYZBAR_FAST_LOCAL, "bundle", None) is not fast_bundle:
                scanner = _ZBarQRScanner(fast_bundle)
                _PYZBAR_FAST_LOCAL.scanner = scanner
                _PYZBAR_FAST_LOCAL.bundle = fast_bundle
            return scanner.scan_gray(gray)
    except Exception:
        pass
    target = img
    try:
        import numpy as np
        if isinstance(img, np.ndarray) and img.ndim == 2 and img.dtype == np.uint8:
            arr = img if img.flags["C_CONTIGUOUS"] else np.ascontiguousarray(img)
            target = (arr.tobytes(), int(arr.shape[1]), int(arr.shape[0]))
    except Exception:
        target = img
    try:
        res = _zb_decode(target, symbols=[ZBarSymbol.QRCODE])
    except Exception:
        return []
    out = []
    for r in res:
        try:
            t = r.data.decode("utf-8", "replace").strip()
        except Exception:
            continue
        if t:
            out.append(t)
    return out


def _analyze_gray_qr_features(gray_arr):
    """一次降采样同步完成暗底白码 ROI 检测与 OpenCV QR 边缘活动度检测，避免对 gray[::4, ::4] 重复做两次差分。
    返回 (roi_box_or_None, should_try_inverted, sample_mean, bright_ratio, has_edge_activity)。"""
    import cv2
    import numpy as np

    gh, gw = gray_arr.shape[:2]
    if gh < 21 or gw < 21:
        return None, False, 255.0, 0.0, True
    min_side = min(gh, gw)
    step = 4 if min_side >= 64 else (2 if min_side >= 32 else 1)
    sample = gray_arr[::step, ::step]
    if sample.size == 0:
        return None, False, 255.0, 0.0, True
    sample_mean = float(sample.mean())
    dark_ratio = float(np.count_nonzero(sample < 80)) / sample.size
    bright_ratio = float(np.count_nonzero(sample > 175)) / sample.size
    sh, sw = sample.shape[:2]

    # 预先复用单次 SIMD uint8 absdiff（当 min_side >= 160 时 step 必为 4，直接复用于 edge activity）
    need_edge_check = (min_side >= 160 and sh >= 8 and sw >= 8)
    need_dark_check = ((sample_mean < 125.0 or dark_ratio >= 0.20) and bright_ratio >= 0.0008)
    has_edge = True
    if not need_dark_check and not need_edge_check:
        return None, False, sample_mean, bright_ratio, True

    hdiff = cv2.absdiff(sample[:, 1:], sample[:, :-1]) if sw >= 2 else None
    vdiff = cv2.absdiff(sample[1:, :], sample[:-1, :]) if sh >= 2 else None

    if need_edge_check and hdiff is not None and vdiff is not None:
        has_edge = (
            int(cv2.countNonZero((hdiff >= 24).view(np.uint8))) >= 12
            and int(cv2.countNonZero((vdiff >= 24).view(np.uint8))) >= 12
        )

    if not need_dark_check:
        return None, False, sample_mean, bright_ratio, has_edge
    if sh < 4 or sw < 4 or hdiff is None or vdiff is None:
        return None, True, sample_mean, bright_ratio, has_edge

    hjump = hdiff >= 90
    vjump = vdiff >= 90
    if int(cv2.countNonZero(hjump.view(np.uint8))) < 10 or int(cv2.countNonZero(vjump.view(np.uint8))) < 10:
        return None, False, sample_mean, bright_ratio, has_edge

    h_u8 = np.zeros((sh, sw), dtype=np.uint8)
    v_u8 = np.zeros((sh, sw), dtype=np.uint8)
    h_u8[:, :-1] = hjump
    v_u8[:-1, :] = vjump
    win = max(5, min(11, min(sh, sw) // 2 | 1))
    h_cnt = cv2.boxFilter(h_u8, cv2.CV_16U, (win, win), normalize=False)
    v_cnt = cv2.boxFilter(v_u8, cv2.CV_16U, (win, win), normalize=False)
    dense = (h_cnt >= 6) & (v_cnt >= 6)
    if int(cv2.countNonZero(dense.view(np.uint8))) < 8:
        return None, False, sample_mean, bright_ratio, has_edge
    bx, by, bw, bh = cv2.boundingRect(dense.view(np.uint8))
    pad = max(48, win * step)
    y0 = max(0, by * step - pad)
    y1 = min(gh, (by + bh) * step + pad)
    x0 = max(0, bx * step - pad)
    x1 = min(gw, (bx + bw) * step + pad)
    if (y1 - y0) >= 40 and (x1 - x0) >= 40 and (y1 - y0) * (x1 - x0) < gray_arr.size * 0.65:
        return (x0, y0, x1, y1), True, sample_mean, bright_ratio, has_edge
    return None, True, sample_mean, bright_ratio, has_edge


def _find_dark_qr_roi(gray_arr):
    """检测暗底高对比反色白码候选区域。
    返回 (roi_box_or_None, should_try_inverted, sample_mean, bright_ratio)。"""
    roi_box, try_inv, sample_mean, bright_ratio, _ = _analyze_gray_qr_features(gray_arr)
    return roi_box, try_inv, sample_mean, bright_ratio


def _has_qr_edge_activity(gray_arr) -> bool:
    """极保守的 OpenCV QR 前置活动检测：仅跳过几乎没有任何双轴明暗跳变的柔和渐变/纯背景图。
    小图（短边 < 160）始终不跳过，跳变阈值极低（>= 24）以完整覆盖模糊、低对比度及受损二维码。"""
    import cv2
    import numpy as np

    gh, gw = gray_arr.shape[:2]
    if min(gh, gw) < 160:
        return True
    sample = gray_arr[::4, ::4]
    if sample.shape[0] < 8 or sample.shape[1] < 8:
        return True
    if int(cv2.countNonZero((cv2.absdiff(sample[:, 1:], sample[:, :-1]) >= 24).view(np.uint8))) < 12:
        return False
    if int(cv2.countNonZero((cv2.absdiff(sample[1:, :], sample[:-1, :]) >= 24).view(np.uint8))) < 12:
        return False
    return True


def _qr_link(texts):
    """返回实际命中的链接/裸域名，保留链接和 Telegram/微信等引流信号。"""
    for text in texts:
        raw = str(text or "").strip()
        if not raw:
            continue
        if _QR_LINK_RE.search(raw) or _QR_COMPACT_LINK_RE.search(normalize_text(raw)):
            return raw
    return None


# ---------------------------------------------------------------- 逐图分析
def match_rules(text: str, rules: list[dict]) -> list[dict]:
    if not rules:
        return []
    t = normalize_text(text)
    hits = []
    for rule in rules:
        try:
            m = _compile_rule_re(rule["pattern"]).search(t)
        except re.error:
            continue
        if m:
            hits.append({"label": rule.get("label", "规则"), "detail": m.group(0), "type": "rule"})
    return hits


def score_ocr_texts(texts: list[str], kw_rules: list[dict]) -> tuple[list[dict], float, str]:
    lines: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        norm = normalize_text(str(raw))
        for part in norm.split("\n"):
            if part and part not in seen:
                seen.add(part)
                lines.append(part)
    joined = "\n".join(lines)
    hits: list[dict] = []
    total = 0.0
    for rule in kw_rules:
        try:
            m = _compile_rule_re(rule["pattern"]).search(joined)
        except re.error:
            continue
        if m:
            hits.append({"label": f"OCR[{rule.get('label','')}] {m.group(0)}", "detail": m.group(0), "type": "ocr"})
            total += float(rule.get("weight", 1))
    return hits, total, joined[:500]


_LOW_SAT_LUT = None
_LOW_SAT_MIN_V_LUT = None


def _get_low_sat_lut():
    global _LOW_SAT_LUT
    if _LOW_SAT_LUT is None:
        import numpy as np
        v = np.arange(256, dtype=np.uint16)[:, None]
        m = np.arange(256, dtype=np.uint16)[None, :]
        # 与 (V == 0) | ((V - min) * 255 < 71 * V) 在全部 256×256 组合上位级等价
        _LOW_SAT_LUT = (v == 0) | ((np.maximum(v, m) - m) * 255 < 71 * v)
    return _LOW_SAT_LUT


def _get_low_sat_min_v_lut():
    """1D 精确等价查表：对任意 vmax ∈ [0,255] 与 vmin <= vmax，
    (vmin >= lut[vmax]) 与 (vmax == 0) | ((vmax - vmin)*255 < 71*vmax) 100% 逐位等价，
    走 cv2.LUT AVX2 SIMD 比 2D 索引快 4× 以上。"""
    global _LOW_SAT_MIN_V_LUT
    if _LOW_SAT_MIN_V_LUT is None:
        import numpy as np
        tbl = np.zeros(256, dtype=np.uint8)
        for v in range(1, 256):
            tbl[v] = v - ((71 * v - 1) // 255)
        _LOW_SAT_MIN_V_LUT = tbl
    return _LOW_SAT_MIN_V_LUT


def _bright_stroke_mask(rgb_arr, thr: int, vmax=None, vmin=None):
    """与 Pillow convert('HSV') 后 `(V >= thr) & (S <= 70)` 在全部 256^3 RGB 颜色上位级 100% 等价，
    单次 cv2.split 解交织 + SIMD 比较，跳过无用色相计算与非连续通道拷贝；高亮占比不足 0.05% 时直接短路。"""
    import cv2

    min_pixels = rgb_arr.shape[0] * rgb_arr.shape[1] * 0.0005
    channels = None
    if vmax is None:
        channels = cv2.split(rgb_arr)
        vmax = cv2.max(cv2.max(channels[0], channels[1]), channels[2])
    bright_u8 = cv2.compare(vmax, int(thr), cv2.CMP_GE)
    if float(cv2.countNonZero(bright_u8)) < min_pixels:
        return None, vmax, vmin
    if vmin is None:
        if channels is None:
            channels = cv2.split(rgb_arr)
        vmin = cv2.min(cv2.min(channels[0], channels[1]), channels[2])
    thresh_min = cv2.LUT(vmax, _get_low_sat_min_v_lut())
    low_sat_u8 = cv2.compare(vmin, thresh_min, cv2.CMP_GE)
    mask_u8 = cv2.bitwise_and(bright_u8, low_sat_u8)
    if float(cv2.countNonZero(mask_u8)) < min_pixels:
        return None, vmax, vmin
    return mask_u8.astype(bool, copy=False), vmax, vmin


def _extract_frame_inputs_with_mid(im: Image.Image, orient: int, max_dim: int, strip_ratio: float,
                                   *, extract_mid: bool = False):
    """从当前帧提取缩放整图；仅真正的竖长图才先转正切首尾高清拼图，按需顺手缓存居中段避免二次开文件解码。"""
    raw_w, raw_h = im.size
    eff_w, eff_h = (raw_h, raw_w) if orient in (5, 6, 7, 8) else (raw_w, raw_h)
    src = im
    transposed = False
    edge_combo = None
    mid_part = None
    if eff_h > eff_w * 2.5 and eff_h > max_dim:
        src = _apply_orientation(im, orient)
        transposed = True
        fw, fh = src.size
        edge_h = min(fh // 2, max(fw, int(fh * strip_ratio)), fw * 2)
        if edge_h >= 24:
            part_cap = max(max_dim // 2, 780)
            top_part = _decode_bounded_rgb(src.crop((0, 0, fw, edge_h)), part_cap, transpose_exif=False)
            bot_part = _decode_bounded_rgb(src.crop((0, fh - edge_h, fw, fh)), part_cap, transpose_exif=False)
            gap = 16
            cw = max(top_part.width, bot_part.width)
            edge_combo = Image.new("RGB", (cw, top_part.height + gap + bot_part.height), (255, 255, 255))
            edge_combo.paste(top_part, (0, 0))
            edge_combo.paste(bot_part, (0, top_part.height + gap))
        if extract_mid and fw > 0 and fh > 0:
            est_scale = 1100.0 / max(fw, fh)
            if min(fw, fh) * est_scale < 220:
                mid_h = min(fh, max(int(fw * 2.5), 1000))
                y0 = max(0, (fh - mid_h) // 2)
                y1 = min(fh, y0 + mid_h)
                if y1 - y0 >= 24:
                    mid_part = _decode_bounded_rgb(src.crop((0, y0, fw, y1)), max_dim, transpose_exif=False)
    img = _decode_bounded_rgb(src, max_dim, transpose_exif=(not transposed and orient != 1), orient=orient)
    return img, edge_combo, mid_part


def _extract_frame_inputs(im: Image.Image, orient: int, max_dim: int, strip_ratio: float):
    """兼容既有双返回值签名：从当前帧提取缩放整图与可选头尾高清拼图。"""
    img, edge_combo, _ = _extract_frame_inputs_with_mid(im, orient, max_dim, strip_ratio, extract_mid=False)
    return img, edge_combo


def analyze_file(path: Path, cfg: dict, cache: Cache, enable: dict,
                 _stat: tuple[int, float] | None = None,
                 _version: str | None = None,
                 _skip_cache_get: bool = False,
                 _defer_cache_put: list | None = None,
                 _cancel: threading.Event | None = None) -> dict:
    """单图全流程分析。verdict: ad / suspect / clean / error"""
    path_str = str(path)
    if _stat is not None:
        size, mtime = _stat
    else:
        try:
            stat = path.stat()
            size, mtime = stat.st_size, stat.st_mtime
        except OSError as e:
            return {"path": path_str, "verdict": "error", "score": 0,
                    "reasons": [{"type": "error", "label": f"读取失败 {e}"}], "ocr_text": ""}

    version = _version if _version is not None else result_signature(cfg, enable)
    if not _skip_cache_get:
        cached = cache.get(path_str, size, mtime, version)
        if cached is not None:
            cached["path"] = path_str
            return cached

    reasons: list[dict] = []
    verdict = "clean"
    score = 0.0
    ocr_text = ""

    # 白名单：直接放行
    wl = match_rules(path.name, cfg.get("whitelist_rules", []))
    if wl:
        result = {"path": path_str, "verdict": "clean", "score": 0,
                  "reasons": [{"type": "whitelist", "label": "白名单"}], "ocr_text": "",
                  "_stat": (size, mtime)}
        if _defer_cache_put is not None:
            _defer_cache_put.append((path_str, size, mtime, result["verdict"], 0, result["reasons"], "", version))
        else:
            cache.put(path_str, size, mtime, result["verdict"], 0, result["reasons"], "", version)
        return result

    # 1) 文件名规则（受 enable 开关控制）
    fr = match_rules(path.name, cfg.get("filename_rules", [])) if enable.get("filename", True) else []
    if fr:
        reasons += [{"type": "filename", **{k: v for k, v in h.items() if k != "type"}} for h in fr]
        verdict = "ad"
        score = 99

    # 2) 形状规则 + 像素解码合并为单次文件打开（命中过小尺寸直接提前结束，不解码像素）
    shape_long = False
    need_shape = verdict == "clean" and enable.get("shape", True)
    need_pixels = bool(enable.get("qr") or enable.get("ocr"))
    img = None
    edge_combo = None
    mid_cached = None
    is_anim = False
    n_frames = 1
    orient = 1
    if verdict == "clean" and (need_shape or need_pixels):
        opened = False
        max_dim = cfg["ocr"]["max_dim"]
        strip_ratio = cfg["ocr"]["strip_ratio"]
        want_mid = bool(enable.get("ocr") and cfg["ocr"].get("full_image_if_nothing", False))
        try:
            with Image.open(path) as im:
                opened = True
                orient = _get_exif_orientation(im)
                n_frames = int(getattr(im, "n_frames", 1) or 1)
                is_anim = bool(getattr(im, "is_animated", False) and n_frames > 1)
                if need_shape:
                    w, h = im.size
                    if orient in (5, 6, 7, 8):
                        w, h = h, w
                    ratio = max(w, h) / max(1, min(w, h))
                    ratio_hard = float(cfg["shape"].get("max_ratio_hard", 8.0))
                    if w >= h and ratio >= ratio_hard:
                        reasons.append({"type": "shape", "label": f"极端横条 {w}x{h}（{ratio:.1f}:1）"})
                        shape_long = True      # 只记疑，继续走 QR/OCR 找内容证据
                    elif min(w, h) < cfg["shape"]["min_side"]:
                        reasons.append({"type": "shape", "label": f"分辨率过小 {w}x{h}"})
                        verdict, score = "suspect", 20
                if verdict == "clean" and need_pixels:
                    img, edge_combo, mid_cached = _extract_frame_inputs_with_mid(
                        im, orient, max_dim, strip_ratio, extract_mid=want_mid
                    )
        except Exception as e:
            prefix = "读取失败" if (need_shape and not opened) else ("解码失败" if need_pixels else "读取失败")
            reasons.append({"type": "error", "label": f"{prefix} {e}"})
            verdict, score = "error", 0

    def _analyze_frame(frame_img: Image.Image, frame_edge: Image.Image | None, mid_loader=None):
        nonlocal verdict, score
        frame_reasons: list[dict] = []
        frame_ocr = ""
        qr_suspect = False

        small_1100 = None
        # 保存 (对象引用, ndarray) 以防止临时对象被 GC 后地址复用导致串缓存
        rgb_cache: dict[int, tuple[object, object]] = {}

        def _get_rgb_arr(pil_im: Image.Image):
            import numpy as np
            key = id(pil_im)
            hit = rgb_cache.get(key)
            if hit is not None and hit[0] is pil_im:
                return hit[1]
            attached = getattr(pil_im, "_rgb_arr", None)
            if attached is not None and attached.shape[:2] == (pil_im.height, pil_im.width):
                rgb_cache[key] = (pil_im, attached)
                return attached
            rgb_im = pil_im if pil_im.mode == "RGB" else pil_im.convert("RGB")
            arr = np.asarray(rgb_im)
            rgb_cache[key] = (pil_im, arr)
            return arr

        frame_rgb = _get_rgb_arr(frame_img)
        if is_blank_image(frame_rgb):
            if frame_edge is None or is_blank_image(_get_rgb_arr(frame_edge)):
                return False, [], ""

        def _get_1100():
            nonlocal small_1100
            if small_1100 is None:
                small_1100 = ImageOps.contain(frame_img, (1100, 1100)) if max(frame_img.size) > 1100 else frame_img
            return small_1100

        ocr_ran = False

        def _run_ocr_channel():
            nonlocal verdict, score, frame_ocr, frame_reasons, ocr_ran
            ocr_ran = True
            if _cancel is not None and _cancel.is_set():
                return
            try:
                full_fallback = bool(cfg["ocr"]["full_image_if_nothing"])
                already_full = False
                fallback_crop_box = None
                if frame_edge is not None:
                    regions = [frame_edge]
                else:
                    W, H = frame_img.size
                    strip = int(H * cfg["ocr"]["strip_ratio"])
                    band = max(24, strip)
                    # 小图、短高横条（上下条带覆盖全高避免腰斩插白缝）以及开启全图兜底且长边 <= 1600 的普通图，直接一次整图扫完
                    if max(W, H) <= 1000 or H <= max(band * 2, 128) or (full_fallback and max(W, H) <= 1600):
                        regions = [frame_img]
                        already_full = True
                    else:
                        top = frame_img.crop((0, 0, W, min(H, band)))
                        bot = frame_img.crop((0, max(0, H - band), W, H))
                        gap = 16
                        combo = Image.new("RGB", (W, top.height + gap + bot.height), (255, 255, 255))
                        combo.paste(top, (0, 0))
                        combo.paste(bot, (0, top.height + gap))
                        regions = [combo]
                        if full_fallback:
                            overlap = max(48, int(H * 0.05))
                            y0, y1 = max(0, band - overlap), min(H, H - band + overlap)
                            if y1 - y0 >= 24:
                                fallback_crop_box = (0, y0, W, y1)
                texts: list[str] = []
                hits_left: list[dict] = []
                ocr_score, joined = 0.0, ""
                scored_once = False
                region_results = {}
                keep_alive_refs = []

                def _rescore_if_needed(new_items):
                    nonlocal hits_left, ocr_score, joined, scored_once
                    if new_items or not scored_once:
                        if new_items:
                            texts.extend(new_items)
                        hits_left, ocr_score, joined = score_ocr_texts(texts, cfg["ocr_keywords"])
                        scored_once = True

                def _scan_region(reg):
                    if _cancel is not None and _cancel.is_set():
                        return True
                    keep_alive_refs.append(reg)
                    rgb_arr = _get_rgb_arr(reg) if getattr(reg, "mode", None) == "RGB" else None
                    key = (id(reg), None)
                    if key not in region_results:
                        region_results[key] = _ocr_ndarray(rgb_arr if rgb_arr is not None else reg)
                    _rescore_if_needed(region_results[key])
                    if ocr_score >= cfg["ocr"]["score_high"]:
                        return True
                    vmax = vmin = None
                    for thr in cfg["ocr"]["bright_thresholds"]:
                        if _cancel is not None and _cancel.is_set():
                            return True
                        key = (id(reg), thr)
                        if key not in region_results:
                            if rgb_arr is None:
                                rgb_arr = _get_rgb_arr(reg)
                            mask, vmax, vmin = _bright_stroke_mask(rgb_arr, thr, vmax, vmin)
                            if mask is None:
                                region_results[key] = []
                            else:
                                roi = _bright_prepare_ocr_roi(mask)
                                region_results[key] = [] if roi is None else _ocr_ndarray(roi)
                        _rescore_if_needed(region_results[key])
                        if ocr_score >= cfg["ocr"]["score_high"]:
                            return True
                    return False

                scanned_ids = {id(reg) for reg in regions}
                for reg in regions:
                    if _scan_region(reg):
                        break
                if (ocr_score < cfg["ocr"]["score_high"] and full_fallback and not already_full
                        and not (_cancel is not None and _cancel.is_set())):
                    extra = None
                    if fallback_crop_box is not None:
                        extra = _resize_rgb_bounded(frame_img.crop(fallback_crop_box), 1100)
                    elif frame_edge is not None:
                        fb = _get_1100()
                        if min(fb.size) < 220:
                            # 竖长图整图缩到 1100 后短边过窄时，仅在首尾未达高分时使用已缓存或按需截取的居中段
                            if mid_loader is not None:
                                extra = mid_loader()
                            if extra is None:
                                fw, fh = frame_img.size
                                mid_h = min(fh, max(int(fh * 0.34), int(fw * 2.5)))
                                y0 = max(0, (fh - mid_h) // 2)
                                y1 = min(fh, y0 + mid_h)
                                if y1 - y0 >= 24:
                                    extra = frame_img.crop((0, y0, fw, y1))
                    if extra is None:
                        extra = _get_1100()
                    if id(extra) not in scanned_ids:
                        _scan_region(extra)
                frame_ocr = joined
                if hits_left:
                    frame_reasons += hits_left
                    score = ocr_score
                    verdict = "ad" if score >= cfg["ocr"]["score_high"] else "suspect"
            except Exception as e:
                frame_reasons.append({"type": "error", "label": f"OCR失败 {e}"})
                verdict, score = "error", 0

        def _prepare_qr_targets():
            if frame_edge is not None and min(frame_img.size) < 180:
                return [frame_edge, frame_img]
            return [frame_img] + ([frame_edge] if frame_edge is not None else [])

        fw_f, fh_f = frame_img.size
        is_thin_banner = (
            enable.get("qr") and enable.get("ocr")
            and frame_edge is None
            and min(fw_f, fh_f) < 110
            and max(fw_f, fh_f) / max(1, min(fw_f, fh_f)) >= 5.0
        )
        qr_pyzbar_done = []

        if enable.get("qr"):
            try:
                import cv2
                import numpy as np
                qr_targets = _prepare_qr_targets()
                all_texts: list[str] = []
                link = None
                structure = False
                qr_link_recorded = False
                for qtarget in qr_targets:
                    if _cancel is not None and _cancel.is_set():
                        return False, [], ""
                    if qtarget.mode == "L":
                        gray_arr = np.asarray(qtarget)
                    else:
                        gray_arr = cv2.cvtColor(_get_rgb_arr(qtarget), cv2.COLOR_RGB2GRAY)
                    # 先用极轻量 0.2ms 降采样特征检查：柔和纯渐变大图直接跳过 pyzbar 与 OpenCV，保留一切有效边缘图
                    roi_box, try_inv, sample_mean, bright_ratio, has_edge = _analyze_gray_qr_features(gray_arr)
                    if not has_edge and not try_inv:
                        continue
                    texts = decode_qr_texts(gray_arr)
                    all_texts.extend(texts)
                    link = _qr_link(texts)
                    if link:
                        break
                    inv_target = None
                    inv_is_roi = False
                    if try_inv:
                        if roi_box is not None:
                            x0, y0, x1, y1 = roi_box
                            inv_target = cv2.bitwise_not(gray_arr[y0:y1, x0:x1])
                            inv_is_roi = True
                        else:
                            inv_target = cv2.bitwise_not(gray_arr)
                        inv_texts = decode_qr_texts(inv_target)
                        all_texts.extend(inv_texts)
                        link = _qr_link(inv_texts)
                        if link:
                            break
                    if is_thin_banner:
                        qr_pyzbar_done.append((gray_arr, inv_target, inv_is_roi, sample_mean, bright_ratio))
                        continue
                    if not has_edge:
                        continue
                    if _cancel is not None and _cancel.is_set():
                        return False, [], ""
                    gh, gw = gray_arr.shape[:2]
                    if max(gh, gw) > 880 and min(gh, gw) >= 120:
                        scale = 880.0 / max(gh, gw)
                        qr_arr = cv2.resize(
                            gray_arr,
                            (max(1, int(round(gw * scale))), max(1, int(round(gh * scale)))),
                            interpolation=cv2.INTER_AREA,
                        )
                    else:
                        qr_arr = gray_arr
                    decoded, st_hit = detect_qr(qr_arr, retry_image=gray_arr if qr_arr is not gray_arr else None)
                    all_texts.extend(decoded)
                    structure = structure or st_hit
                    link = _qr_link(decoded)
                    if link:
                        break
                    # 高对比深暗整图或已锁定的紧致局部黑底白码 ROI，在正常检测未命中时尝试反色 OpenCV 兜底
                    allow_inv_cv = (inv_target is not None and not decoded and not st_hit
                                    and (inv_is_roi or (sample_mean < 105.0 and bright_ratio >= 0.002)))
                    if allow_inv_cv:
                        if _cancel is not None and _cancel.is_set():
                            return False, [], ""
                        ih, iw = inv_target.shape[:2]
                        if (not inv_is_roi) and max(ih, iw) > 880 and min(ih, iw) >= 120:
                            inv_scale = 880.0 / max(ih, iw)
                            inv_small = cv2.resize(
                                inv_target,
                                (max(1, int(round(iw * inv_scale))), max(1, int(round(ih * inv_scale)))),
                                interpolation=cv2.INTER_AREA,
                            )
                        else:
                            inv_small = inv_target
                        inv_dec, inv_st = detect_qr(
                            inv_small,
                            retry_image=inv_target if inv_small is not inv_target else None,
                        )
                        all_texts.extend(inv_dec)
                        structure = structure or inv_st
                        link = _qr_link(inv_dec)
                        if link:
                            break
                if is_thin_banner and not link:
                    # 短高横条图：先跑 OCR，若已达到广告高分直接跳过耗时的 OpenCV 二维码兜底；未达高分且未出错则照常补跑
                    _run_ocr_channel()
                    if verdict not in ("ad", "error"):
                        for gray_arr, inv_target, inv_is_roi, sample_mean, bright_ratio in qr_pyzbar_done:
                            if _cancel is not None and _cancel.is_set():
                                break
                            decoded, st_hit = detect_qr(gray_arr, retry_image=None)
                            all_texts.extend(decoded)
                            structure = structure or st_hit
                            link = _qr_link(decoded)
                            if link:
                                break
                            allow_inv_cv = (inv_target is not None and not decoded and not st_hit
                                            and (inv_is_roi or (sample_mean < 105.0 and bright_ratio >= 0.002)))
                            if allow_inv_cv:
                                ih, iw = inv_target.shape[:2]
                                if (not inv_is_roi) and max(ih, iw) > 880 and min(ih, iw) >= 120:
                                    inv_scale = 880.0 / max(ih, iw)
                                    inv_small = cv2.resize(
                                        inv_target,
                                        (max(1, int(round(iw * inv_scale))), max(1, int(round(ih * inv_scale)))),
                                        interpolation=cv2.INTER_AREA,
                                    )
                                else:
                                    inv_small = inv_target
                                inv_dec, inv_st = detect_qr(inv_small, retry_image=None)
                                all_texts.extend(inv_dec)
                                structure = structure or inv_st
                                link = _qr_link(inv_dec)
                                if link:
                                    break
                        if link:
                            # OCR 已命中但未达 ad，此处 QR 解出链接应升级为 ad（与原逻辑完全等价）
                            frame_reasons[:] = [{"type": "qr", "label": f"二维码含链接 {link[:60]}"}] + frame_reasons
                            verdict, score = "ad", 80
                            qr_link_recorded = True
                all_texts = list(dict.fromkeys(t.strip() for t in all_texts if t and t.strip()))
                if link and not qr_link_recorded:
                    frame_reasons.append({"type": "qr", "label": f"二维码含链接 {link[:60]}"})
                    verdict, score = "ad", 80
                elif (all_texts or structure) and verdict not in ("ad", "error"):
                    label = '二维码无链接内容' if all_texts else '疑似二维码图形（未能解码）'
                    reason_item = {"type": "qr", "label": label}
                    if all_texts:
                        reason_item["detail"] = all_texts[0][:120]
                    frame_reasons.append(reason_item)
                    qr_suspect = True
            except Exception:
                pass

        if verdict == "clean" and enable.get("ocr") and not ocr_ran:
            _run_ocr_channel()

        return qr_suspect, frame_reasons, frame_ocr

    def _load_tall_mid():
        if mid_cached is not None:
            return mid_cached
        try:
            with Image.open(path) as mid_im:
                src_m = _apply_orientation(mid_im, orient) if orient != 1 else mid_im
                fw, fh = src_m.size
                mid_h = min(fh, max(int(fw * 2.5), 1000))
                y0 = max(0, (fh - mid_h) // 2)
                y1 = min(fh, y0 + mid_h)
                if y1 - y0 < 24:
                    return None
                return _decode_bounded_rgb(src_m.crop((0, y0, fw, y1)), cfg["ocr"]["max_dim"], transpose_exif=False)
        except Exception:
            return None

    # 3) 二维码 + 4) OCR（需要像素，前面的强命中就不必再跑）
    qr_suspect = False
    if verdict == "clean" and need_pixels and img is not None:
        qr_suspect, frame_reasons, frame_ocr = _analyze_frame(
            img, edge_combo, mid_loader=_load_tall_mid if edge_combo is not None else None
        )
        reasons.extend(frame_reasons)
        if frame_ocr:
            ocr_text = frame_ocr
        # GIF / 动态 WebP：首帧未命中广告时抽检中帧与末帧（最多 2 帧），仅在达到 ad 时早停，避免中帧 suspect 漏过末帧真广告码
        if verdict == "clean" and not qr_suspect and is_anim and n_frames > 1:
            sample_indices = sorted({n_frames // 2, n_frames - 1} - {0})
            max_dim = cfg["ocr"]["max_dim"]
            strip_ratio = cfg["ocr"]["strip_ratio"]
            best_verdict = verdict
            best_score = score
            best_qr_suspect = qr_suspect
            best_reasons: list[dict] = []
            try:
                with Image.open(path) as anim_im:
                    for fidx in sample_indices:
                        if _cancel is not None and _cancel.is_set():
                            break
                        try:
                            anim_im.seek(fidx)
                            f_img, f_edge = _extract_frame_inputs(anim_im.copy(), orient, max_dim, strip_ratio)
                        except Exception:
                            continue
                        verdict, score = "clean", 0.0
                        f_qr_sus, extra_reasons, extra_ocr = _analyze_frame(f_img, f_edge)
                        if extra_ocr and (verdict != "clean" or f_qr_sus or not ocr_text):
                            ocr_text = extra_ocr
                        if verdict == "ad":
                            best_verdict, best_score, best_qr_suspect = verdict, score, f_qr_sus
                            best_reasons = extra_reasons
                            break
                        if verdict == "error" and best_verdict != "ad":
                            best_verdict, best_score, best_qr_suspect = "error", 0.0, False
                            best_reasons = extra_reasons
                            continue
                        if (verdict != "clean" or f_qr_sus) and best_verdict == "clean" and not best_qr_suspect:
                            best_verdict, best_score, best_qr_suspect = verdict, score, f_qr_sus
                            best_reasons = extra_reasons
            except Exception:
                pass
            verdict, score, qr_suspect = best_verdict, best_score, best_qr_suspect
            if best_reasons:
                reasons.extend(best_reasons)
    if _cancel is not None and _cancel.is_set():
        return {"path": path_str, "verdict": "clean", "score": 0, "reasons": [], "ocr_text": "", "_stat": (size, mtime)}
    if verdict == "clean" and (qr_suspect or shape_long):
        verdict, score = "suspect", 30
    elif verdict == "suspect" and (qr_suspect or shape_long) and score < 30:
        score = 30.0 + score

    result = {"path": path_str, "verdict": verdict, "score": score, "reasons": reasons,
              "ocr_text": ocr_text, "_stat": (size, mtime)}
    if verdict != "error":
        if _defer_cache_put is not None:
            _defer_cache_put.append((path_str, size, mtime, verdict, score, reasons, ocr_text, version))
        else:
            cache.put(path_str, size, mtime, verdict, score, reasons, ocr_text, version)
    return result


_ORIG_ANALYZE_CODE = analyze_file.__code__


# ---------------------------------------------------------------- 扫描编排
def _norm_root(root) -> str:
    """规范化扫描根目录字符串：保留盘符根目录（如 D:\\），其余去除尾部分隔符。"""
    p = Path(root)
    text = str(p)
    anchor = p.anchor
    if anchor and os.path.normcase(text) == os.path.normcase(anchor):
        return text
    stripped = text.rstrip("\\/")
    return stripped or text


def _path_is_within(path_str: str, root_str: str) -> bool:
    p_norm = os.path.normcase(path_str)
    r_norm = os.path.normcase(root_str)
    if p_norm == r_norm:
        return True
    prefix = r_norm if r_norm.endswith(os.sep) else r_norm + os.sep
    return p_norm.startswith(prefix)


_GATHER_STAT_TLS = threading.local()
_ORIG_OS_WALK = os.walk
_WIN_ROOT_SKIP_DIRS = {"$recycle.bin", "system volume information"}
_CV2_THREAD_LOCK = threading.Lock()
_CV2_THREAD_DEPTH = 0
_CV2_ORIG_THREADS = None


@contextmanager
def _limit_cv2_threads(enable: bool):
    """多线程扫描期间临时将 OpenCV 内部线程数限为 1，防止与工作池/ONNX 过订阅竞争。"""
    global _CV2_THREAD_DEPTH, _CV2_ORIG_THREADS
    if not enable:
        yield
        return
    cv2_mod = None
    try:
        import cv2 as cv2_mod
    except Exception:
        cv2_mod = None
    if cv2_mod is None:
        yield
        return
    with _CV2_THREAD_LOCK:
        if _CV2_THREAD_DEPTH == 0:
            try:
                _CV2_ORIG_THREADS = cv2_mod.getNumThreads()
                cv2_mod.setNumThreads(1)
            except Exception:
                _CV2_ORIG_THREADS = None
        _CV2_THREAD_DEPTH += 1
    try:
        yield
    finally:
        with _CV2_THREAD_LOCK:
            _CV2_THREAD_DEPTH = max(0, _CV2_THREAD_DEPTH - 1)
            if _CV2_THREAD_DEPTH == 0 and _CV2_ORIG_THREADS is not None:
                try:
                    cv2_mod.setNumThreads(_CV2_ORIG_THREADS)
                except Exception:
                    pass
                _CV2_ORIG_THREADS = None


def gather_images(roots: list[str], cfg: dict, *,
                  cancel: threading.Event | None = None,
                  pause: threading.Event | None = None) -> list[Path]:
    files: list[Path] = []
    stats_cache: dict[str, tuple[int, float]] = {}
    symlinks_set: set[str] | None = set() if os.walk is _ORIG_OS_WALK else None

    def _is_cancelled() -> bool:
        while pause is not None and pause.is_set() and (cancel is None or not cancel.is_set()):
            if cancel is not None:
                cancel.wait(0.05)
            else:
                time.sleep(0.05)
        return bool(cancel is not None and cancel.is_set())

    excluded = []
    for p in [cfg.get('quarantine_dir', '')] + cfg.get('quarantine_locations', []):
        if p:
            try:
                excluded.append(Path(p).expanduser().resolve())
            except OSError:
                continue
    resolved_dirs: dict[str, Path | None] = {}

    def _resolve_dir(path: Path) -> Path | None:
        key = os.path.normcase(str(path))
        if key not in resolved_dirs:
            try:
                resolved_dirs[key] = path.resolve()
            except OSError:
                resolved_dirs[key] = None
        return resolved_dirs[key]

    def is_quarantined(path: Path) -> bool:
        if any(part.startswith(QUARANTINE_NAME) for part in path.parts):
            return True
        if not excluded:
            return False
        resolved = _resolve_dir(path)
        if resolved is None:
            return False
        return any(resolved == q or q in resolved.parents for q in excluded)

    for root in roots:
        if _is_cancelled():
            _GATHER_STAT_TLS.stats = None
            _GATHER_STAT_TLS.symlinks = None
            return []
        rootp = Path(root)
        if is_quarantined(rootp):
            continue
        if not rootp.is_dir():
            raise OSError(f'扫描目录不存在或无法访问：{rootp}')
        if os.walk is not _ORIG_OS_WALK:
            def walk_error(error):
                raise OSError(f'无法读取扫描目录：{error.filename}：{error}') from error
            for dirpath, dirnames, filenames in os.walk(rootp, onerror=walk_error):
                if _is_cancelled():
                    _GATHER_STAT_TLS.stats = None
                    _GATHER_STAT_TLS.symlinks = None
                    return []
                dp = Path(dirpath)
                is_drive_root = os.name == 'nt' and bool(dp.anchor) and os.path.normcase(str(dp)) == os.path.normcase(dp.anchor)
                dirnames[:] = [
                    d for d in dirnames
                    if not d.startswith(QUARANTINE_NAME)
                    and not (is_drive_root and os.path.normcase(d) in _WIN_ROOT_SKIP_DIRS)
                    and not is_quarantined(dp / d)
                ]
                for fn in filenames:
                    dot = fn.rfind(".")
                    if dot >= 0 and fn[dot:].lower() in IMG_EXTS:
                        fp = dp / fn
                        if not fp.is_dir():
                            files.append(fp)
            continue
        stack = [rootp]
        visited_dirs: set[str] = set()
        root_res = _resolve_dir(rootp)
        if root_res is not None:
            visited_dirs.add(os.path.normcase(str(root_res)))
        while stack:
            if _is_cancelled():
                _GATHER_STAT_TLS.stats = None
                _GATHER_STAT_TLS.symlinks = None
                _GATHER_STAT_TLS.resolved_dirs = None
                return []
            dp = stack.pop()
            is_drive_root = os.name == 'nt' and bool(dp.anchor) and os.path.normcase(str(dp)) == os.path.normcase(dp.anchor)
            try:
                with os.scandir(dp) as entries:
                    subdirs: list[Path] = []
                    for idx, entry in enumerate(entries):
                        if idx and idx % 256 == 0 and _is_cancelled():
                            _GATHER_STAT_TLS.stats = None
                            _GATHER_STAT_TLS.symlinks = None
                            _GATHER_STAT_TLS.resolved_dirs = None
                            return []
                        name = entry.name
                        if is_drive_root and os.path.normcase(name) in _WIN_ROOT_SKIP_DIRS:
                            continue
                        try:
                            is_junc = bool(getattr(entry, "is_junction", lambda: False)())
                        except OSError:
                            is_junc = False
                        if is_junc:
                            continue
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False
                        if is_dir:
                            if not name.startswith(QUARANTINE_NAME):
                                sub_path = getattr(entry, "path", None)
                                sub = Path(sub_path) if sub_path else (dp / name)
                                if not is_quarantined(sub):
                                    sub_res = _resolve_dir(sub) if excluded else None
                                    if sub_res is not None:
                                        sub_key = os.path.normcase(str(sub_res))
                                        if sub_key in visited_dirs:
                                            continue
                                        visited_dirs.add(sub_key)
                                    subdirs.append(sub)
                            continue
                        dot = name.rfind(".")
                        if dot >= 0 and name[dot:].lower() in IMG_EXTS:
                            try:
                                is_sym = entry.is_symlink()
                                if is_sym:
                                    if not entry.is_file(follow_symlinks=True):
                                        continue
                                elif not entry.is_file(follow_symlinks=False):
                                    continue
                            except OSError:
                                continue
                            fp_path = getattr(entry, "path", None)
                            fp = Path(fp_path) if fp_path else (dp / name)
                            fp_str = str(fp)
                            files.append(fp)
                            try:
                                if is_sym:
                                    if symlinks_set is not None:
                                        symlinks_set.add(fp_str)
                                else:
                                    st = entry.stat(follow_symlinks=False)
                                    stats_cache[fp_str] = (st.st_size, st.st_mtime)
                            except OSError:
                                pass
                    if subdirs:
                        stack.extend(reversed(subdirs))
            except OSError as error:
                raise OSError(f'无法读取扫描目录：{dp}：{error}') from error
    _GATHER_STAT_TLS.stats = stats_cache
    _GATHER_STAT_TLS.symlinks = symlinks_set
    _GATHER_STAT_TLS.resolved_dirs = {k: str(v) for k, v in resolved_dirs.items() if v is not None}
    return files


def _root_of(path_str: str, roots: list[str]) -> str:
    """文件归属到最近的导入根目录（用路径前缀 + 分隔符边界，兼容盘符根与 Windows 大小写）。"""
    best = ""
    for r in roots:
        rr = _norm_root(r)
        if _path_is_within(path_str, rr):
            if len(rr) > len(best):
                best = rr
    return best or str(Path(path_str).parent)


def _prepare_root_matchers(roots: list[str]) -> list[tuple[str, str, str]]:
    """预计算按长度降序的 (normcase_root, normcase_prefix, orig_root)，加速大目录归属匹配。"""
    entries: list[tuple[str, str, str]] = []
    for r in roots:
        rr = _norm_root(r)
        rn = os.path.normcase(rr)
        prefix = rn if rn.endswith(os.sep) else rn + os.sep
        entries.append((rn, prefix, rr))
    entries.sort(key=lambda x: len(x[2]), reverse=True)
    return entries


def _root_of_fast(path_str: str, matchers: list[tuple[str, str, str]]) -> str:
    pn = os.path.normcase(path_str)
    for rn, prefix, rr in matchers:
        if pn == rn or pn.startswith(prefix):
            return rr
    return str(Path(path_str).parent)


def scan_worker(roots: list[str], cfg: dict, enable: dict, cache: Cache,
                out_q: queue.Queue, cancel: threading.Event, pause: threading.Event | None = None):
    """异常也发送结束状态；取消后等在途任务结束再允许开始下一次扫描。"""
    try:
        _scan_worker(roots, cfg, enable, cache, out_q, cancel, pause)
    except Exception as e:
        out_q.put(('scan_error', str(e)))


def _scan_worker(roots, cfg, enable, cache, out_q, cancel, pause):
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

    def stopped():
        while pause is not None and pause.is_set() and not cancel.is_set():
            cancel.wait(.05)
        return cancel.is_set()

    if stopped():
        out_q.put(('cancelled', None))
        return

    # 文件收集放后台线程：大目录收集会卡住 UI
    _GATHER_STAT_TLS.stats = None
    _GATHER_STAT_TLS.symlinks = None
    _GATHER_STAT_TLS.resolved_dirs = None
    files = gather_images(roots, cfg, cancel=cancel, pause=pause)
    pre_stats = getattr(_GATHER_STAT_TLS, 'stats', None) or {}
    pre_symlinks = getattr(_GATHER_STAT_TLS, 'symlinks', None)
    pre_resolved_dirs = getattr(_GATHER_STAT_TLS, 'resolved_dirs', None) or {}
    _GATHER_STAT_TLS.stats = None
    _GATHER_STAT_TLS.symlinks = None
    _GATHER_STAT_TLS.resolved_dirs = None
    if stopped():
        out_q.put(('cancelled', None))
        return
    seen_files: set[str] = set()
    unique_files: list[Path] = []
    resolved_parents: dict[str, str] = dict(pre_resolved_dirs)
    for idx, p in enumerate(files):
        if idx and idx % 256 == 0 and stopped():
            out_q.put(('cancelled', None))
            return
        try:
            is_sym = (str(p) in pre_symlinks) if pre_symlinks is not None else p.is_symlink()
            if is_sym:
                key = os.path.normcase(str(p.resolve()))
            else:
                parent_str = str(p.parent)
                parent_key = os.path.normcase(parent_str)
                if parent_key not in resolved_parents:
                    try:
                        resolved_parents[parent_key] = str(p.parent.resolve())
                    except OSError:
                        resolved_parents[parent_key] = parent_str
                key = os.path.normcase(os.path.join(resolved_parents[parent_key], p.name))
        except OSError:
            key = os.path.normcase(str(p))
        if key not in seen_files:
            seen_files.add(key)
            unique_files.append(p)
    files = unique_files
    roots_list = [_norm_root(r) for r in roots]
    empty_totals = {r: 0 for r in roots_list}
    if not files:
        out_q.put(("folders", empty_totals))
        out_q.put(("total", 0))
        out_q.put(("done", None))
        return

    # 先确认文件仍可访问，避免目录进度把已消失的文件算进总数。
    infos, valid_files = [], []
    stat_by_path: dict[str, tuple[int, float]] = {}
    for p in files:
        if stopped():
            out_q.put(('cancelled', None))
            return
        p_str = str(p)
        cached_st = pre_stats.get(p_str)
        if cached_st is not None:
            infos.append((p_str, cached_st[0], cached_st[1]))
            stat_by_path[p_str] = cached_st
            valid_files.append(p)
            continue
        try:
            st = p.stat()
            infos.append((p_str, st.st_size, st.st_mtime))
            stat_by_path[p_str] = (st.st_size, st.st_mtime)
            valid_files.append(p)
        except OSError:
            continue
    files = valid_files

    # —— 文件夹级进度：按导入根聚合，UI 实时显示每个文件夹 已完成/总数 ——
    root_matchers = _prepare_root_matchers(roots_list)
    file_root = {str(p): _root_of_fast(str(p), root_matchers) for p in files}
    folder_total: dict[str, int] = {r: 0 for r in roots_list}
    for r in file_root.values():
        folder_total[r] = folder_total.get(r, 0) + 1
    folder_done: dict[str, int] = {r: 0 for r in folder_total}
    out_q.put(("folders", folder_total))

    def _bump(p_str, *, emit=True):
        r = file_root.get(p_str)
        if r is None:
            return
        folder_done[r] += 1
        if emit:
            out_q.put(("folder_progress", (r, folder_done[r], folder_total[r])))

    # —— 缓存秒开：先批量查缓存，命中直接上表，未命中才进分析 ——
    out_q.put(("total", len(files)))
    if not files:
        out_q.put(("done", None))
        return
    sig = result_signature(cfg, enable)
    cached = cache.get_batch(infos, sig)
    files_to_scan = [p for p in files if str(p) not in cached]
    out_q.put(("cached", len(cached)))  # 通知 UI 缓存命中数
    done = 0
    dirty_roots: set[str] = set()
    for p in files:
        if pause is not None and pause.is_set() and dirty_roots:
            out_q.put(("progress", done))
            for dr in dirty_roots:
                out_q.put(("folder_progress", (dr, folder_done[dr], folder_total[dr])))
            dirty_roots.clear()
        if stopped():
            out_q.put(('cancelled', None))
            return
        p_str = str(p)
        if p_str in cached:
            res = cached[p_str]
            res["path"] = p_str
            out_q.put(("item", res))
            done += 1
            _bump(p_str, emit=False)
            r = file_root.get(p_str)
            if r is not None:
                dirty_roots.add(r)
            if done % 64 == 0:
                out_q.put(("progress", done))
                for dr in dirty_roots:
                    out_q.put(("folder_progress", (dr, folder_done[dr], folder_total[dr])))
                dirty_roots.clear()
            if cancel.is_set():
                out_q.put(("cancelled", None))
                return
    if done:
        if done % 64 != 0:
            out_q.put(("progress", done))
        for dr in dirty_roots:
            out_q.put(("folder_progress", (dr, folder_done[dr], folder_total[dr])))
        dirty_roots.clear()
    if not files_to_scan:
        cache.commit()
        out_q.put(("done", None))
        return

    workers = max(1, int(cfg.get("workers", 4)))
    workers = min(workers, os.cpu_count() or 4, 16)
    if enable.get("ocr"):
        get_ocr()  # 提前初始化，确定实际是否用上 GPU
        if stopped():
            out_q.put(('cancelled', None))
            return
        if USING_GPU:
            workers = 1
    ex = ThreadPoolExecutor(max_workers=workers)
    cancelled_scan = False
    pending = iter(files_to_scan)
    futs = {}
    exhausted = False
    paused_committed = False
    cur_lock = threading.Lock()
    last_cur_emit = [0.0]

    pending_cache: list[tuple] = []
    last_cache_flush = [time.monotonic()]

    def _flush_pending_cache(force: bool = False):
        if not pending_cache:
            return
        now_m = time.monotonic()
        if not force and len(pending_cache) < 64 and (now_m - last_cache_flush[0]) < 0.6:
            return
        batch_rows = list(pending_cache)
        pending_cache.clear()
        last_cache_flush[0] = now_m
        try:
            cache.put_batch(batch_rows)
            cache.commit()
        except Exception:
            pass

    def _analyze(p_):
        p_str = str(p_)
        try:
            now = time.monotonic()
            emit_cur = False
            with cur_lock:
                if last_cur_emit[0] == 0.0 or now - last_cur_emit[0] >= 0.04:
                    last_cur_emit[0] = now
                    emit_cur = True
            if emit_cur:
                out_q.put(("current", (file_root.get(p_str), Path(p_).name)))
        except Exception:
            pass
        # 仅当 analyze_file 未被外部测试 monkeypatch 替换时才传内部批量缓存与取消参数；
        # 缓存记录返回给单一调度线程集中批写，工作线程零 SQLite 锁竞争。
        if getattr(analyze_file, "__code__", None) is _ORIG_ANALYZE_CODE:
            local_buf: list[tuple] = []
            res = analyze_file(p_, cfg, cache, enable, stat_by_path.get(p_str), sig, True, local_buf, cancel)
            return res, local_buf
        return analyze_file(p_, cfg, cache, enable, stat_by_path.get(p_str), sig, True), None

    with _limit_cv2_threads(workers >= 2):
        try:
            while futs or not exhausted:
                if cancel.is_set():
                    cancelled_scan = True
                    break
                if pause is None or not pause.is_set():
                    paused_committed = False
                    while len(futs) < workers and not exhausted and not cancel.is_set():
                        if pause is not None and pause.is_set():
                            break
                        p_ = next(pending, None)
                        if p_ is None:
                            exhausted = True
                            break
                        futs[ex.submit(_analyze, p_)] = p_
                if not futs:
                    if not paused_committed:
                        _flush_pending_cache(force=True)
                        cache.commit()  # 暂停期间主动释放写事务锁，避免阻塞其他进程
                        paused_committed = True
                    cancel.wait(.05)
                    continue
                completed, _ = wait(futs, timeout=.05, return_when=FIRST_COMPLETED)
                batch_dirty_roots: set[str] = set()
                batch_progressed = False
                for fut in completed:
                    p_ = futs.pop(fut)
                    if cancel.is_set():
                        cancelled_scan = True
                        break
                    done += 1
                    local_buf = None
                    try:
                        res, local_buf = fut.result()
                    except Exception as e:
                        res = {"path": str(p_), "verdict": "error", "score": 0,
                               "reasons": [{"type": "error", "label": f"分析异常 {e}"}], "ocr_text": ""}
                    if local_buf and not cancel.is_set():
                        pending_cache.extend(local_buf)
                    out_q.put(("item", res))
                    _bump(res["path"], emit=False)
                    r_key = file_root.get(res["path"])
                    if r_key is not None:
                        batch_dirty_roots.add(r_key)
                    batch_progressed = True
                    _flush_pending_cache(force=False)
                    if cancel.is_set():
                        cancelled_scan = True
                        break
                if batch_progressed:
                    out_q.put(("progress", done))
                    for dr in batch_dirty_roots:
                        out_q.put(("folder_progress", (dr, folder_done[dr], folder_total[dr])))
        finally:
            ex.shutdown(wait=True, cancel_futures=True)
    _flush_pending_cache(force=True)
    cache.commit()
    if cancelled_scan or cancel.is_set():
        out_q.put(('cancelled', None))
    else:
        out_q.put(("done", None))


# ---------------------------------------------------------------- 处置
def _unique_destination(path: Path, label: str) -> Path:
    """同一秒多次同名冲突也不覆盖已有文件（含断链符号链接）。"""
    if not os.path.lexists(path):
        return path
    number = 1
    while True:
        candidate = path.with_name(f'{path.stem}_{label}{number}{path.suffix}')
        if not os.path.lexists(candidate):
            return candidate
        number += 1


def _load_manifest(path: Path) -> dict:
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or not isinstance(manifest.get('items'), list):
        raise ValueError('隔离清单格式无效，已停止操作以保留原文件')
    if not all(isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k]
                                             for k in ('src', 'dst')) for item in manifest['items']):
        raise ValueError('隔离清单包含无效文件记录，已停止操作')
    return manifest


_QUARANTINE_LOCKS = {}
_QUARANTINE_LOCKS_GUARD = threading.Lock()
_QUARANTINE_LOCK_DEPTH = threading.local()


def _quarantine_control(root, name):
    path = Path(root) / name
    if path.is_symlink():
        raise ValueError(f'隔离区控制文件不能是符号链接：{name}')
    return path


@contextmanager
def quarantine_lock(root, timeout=30):
    """同目录的线程锁 + 系统文件锁；支持同线程重入，异常退出后系统自动释放。"""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(str(root))
    with _QUARANTINE_LOCKS_GUARD:
        lock = _QUARANTINE_LOCKS.setdefault(key, threading.RLock())
    depths = getattr(_QUARANTINE_LOCK_DEPTH, 'counts', None)
    if depths is None:
        depths = {}
        _QUARANTINE_LOCK_DEPTH.counts = depths
    with lock:
        if depths.get(key, 0) > 0:
            depths[key] += 1
            try:
                yield root
            finally:
                depths[key] -= 1
            return
        fd = os.open(str(_quarantine_control(root, '.ad-filter.lock')), os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'r+b') as stream:
            if os.fstat(stream.fileno()).st_size == 0:
                try:
                    stream.write(b'0')
                    stream.flush()
                except OSError:
                    pass
            deadline = time.monotonic() + timeout
            while True:
                try:
                    stream.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise OSError('该隔离区正被其他窗口使用，请稍后重试')
                    time.sleep(.05)
            if os.fstat(stream.fileno()).st_size == 0:
                stream.seek(0)
                stream.write(b'0')
                stream.flush()
            depths[key] = 1
            try:
                yield root
            finally:
                depths[key] -= 1
                if depths[key] <= 0:
                    depths.pop(key, None)
                stream.seek(0)
                try:
                    if os.name == 'nt':
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(stream, fcntl.LOCK_UN)
                except OSError:
                    pass


def _quarantine_serialized(root_index, timeout=30):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            root = args[root_index] if len(args) > root_index else kwargs['quarantine_root']
            with quarantine_lock(root, timeout):
                return fn(*args, **kwargs)
        return wrapped
    return decorate


def _safe_quarantine_item(item, root):
    root = Path(root).resolve()
    if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k] for k in ('src', 'dst')):
        raise ValueError('隔离记录格式无效')
    entry = dict(item)
    if not Path(entry['src']).is_absolute():
        raise ValueError('隔离清单中的原始位置不是完整路径')
    if 'dst_rel' in entry:
        if not isinstance(entry['dst_rel'], str) or not entry['dst_rel']:
            raise ValueError('隔离记录中的相对位置无效')
        relative = Path(entry['dst_rel'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('隔离清单包含越界路径，已停止操作')
        dst = (root / relative).resolve()
    else:
        dst = Path(entry['dst']).resolve()
    if dst == root or not dst.is_relative_to(root):
        raise ValueError('清单引用了当前隔离区以外的文件。旧版清单请在原隔离目录打开。')
    entry['dst'] = str(dst)
    entry['dst_rel'] = dst.relative_to(root).as_posix()
    return entry


def _load_quarantine(root):
    """快照 + 移动前持久化的小日志；复制新清单时按相对位置安全重定位。"""
    root = Path(root).resolve()
    path = _quarantine_control(root, 'manifest.json')
    manifest = _load_manifest(path) if path.exists() else {'items': []}
    manifest['items'] = [_safe_quarantine_item(item, root) for item in manifest['items']]
    known = {os.path.normcase(item['dst']) for item in manifest['items']}
    journal = _quarantine_control(root, '.ad-filter-journal.jsonl')
    if journal.exists():
        lines = journal.read_text(encoding='utf-8').splitlines(keepends=True)
        for index, line in enumerate(lines):
            try:
                record = json.loads(line)
            except ValueError:
                if index == len(lines) - 1 and not line.endswith('\n'):
                    break  # 写入中断；此条意图尚未持久化，文件也尚未移动。
                raise ValueError('隔离恢复日志损坏，已停止操作以保留文件')
            if not isinstance(record, dict) or not isinstance(record.get('size'), int) or record['size'] < 0:
                raise ValueError('隔离恢复日志格式无效')
            item = _safe_quarantine_item(record.get('item'), root)
            dst_key = os.path.normcase(item['dst'])
            if dst_key in known:
                continue  # 快照成功、日志清理前中断，幂等重放。
            src, dst = Path(item['src']), Path(item['dst'])
            sizes = {record['size']}
            if isinstance(record.get('lstat_size'), int) and record['lstat_size'] >= 0:
                sizes.add(record['lstat_size'])
            src_exists = os.path.lexists(src)
            dst_exists = os.path.lexists(dst)
            if dst_exists and not src_exists:
                try:
                    dst_sz = dst.lstat().st_size if dst.is_symlink() else dst.stat().st_size
                except OSError:
                    dst_sz = -1
                if dst_sz in sizes or (dst.exists() and dst.stat().st_size in sizes):
                    manifest['items'].append(item)
                    known.add(dst_key)
                else:
                    manifest.setdefault('_unresolved_journal', []).append(line if line.endswith('\n') else line + '\n')
            elif src_exists and not dst_exists:
                continue  # 意图已保存，但移动尚未开始或已回退。
            elif not src_exists and not dst_exists:
                continue  # 源与目标均已不存在，清除幽灵 journal 记录避免永久滞留
            else:
                # 仅保留真正未决冲突记录，不阻断同批次已成功移动条目的读取与还原
                manifest.setdefault('_unresolved_journal', []).append(line if line.endswith('\n') else line + '\n')
    return manifest


def _save_quarantine(root, manifest):
    root = Path(root).resolve()
    unresolved = list(manifest.get('_unresolved_journal') or [])
    clean_manifest = {k: v for k, v in manifest.items() if k != '_unresolved_journal'}
    clean_manifest['items'] = [_safe_quarantine_item(item, root) for item in clean_manifest['items']]
    clean_manifest['version'] = 2
    _write_json_atomic(root / 'manifest.json', clean_manifest)
    journal_path = root / '.ad-filter-journal.jsonl'
    if unresolved:
        _write_text_atomic(journal_path, ''.join(unresolved))
    else:
        journal_path.unlink(missing_ok=True)


def _journal_quarantine_move(root, item, size, lstat_size=None):
    payload = {'item': item, 'size': size}
    if lstat_size is not None and lstat_size != size:
        payload['lstat_size'] = lstat_size
    with open(_quarantine_control(root, '.ad-filter-journal.jsonl'), 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(payload, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def _clear_readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _safe_unlink(path: str | Path) -> None:
    try:
        os.remove(path)
    except PermissionError:
        _clear_readonly(Path(path))
        os.remove(path)


def _files_identical(a: Path, b: Path) -> bool:
    """大小一致后分块核对字节内容，确认跨盘移动残留场景下目标确为完整副本。"""
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        with open(a, 'rb') as fa, open(b, 'rb') as fb:
            while True:
                ca = fa.read(65536)
                cb = fb.read(65536)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def _safe_move(src: Path, dst: Path) -> None:
    dst_existed = dst.exists()
    try:
        shutil.move(str(src), str(dst))
    except PermissionError:
        _clear_readonly(src)
        if dst.exists() and src.exists():
            # 跨盘移动已完成复制但因源文件只读/占用未能删除源文件，或残留半截目标文件
            try:
                if os.path.samefile(src, dst):
                    return
            except OSError:
                if dst.exists() and src.exists():
                    raise
            if _files_identical(src, dst):
                try:
                    os.remove(src)
                    return
                except OSError:
                    if not dst_existed:
                        try:
                            _safe_unlink(dst)
                        except OSError:
                            pass
                    raise
            try:
                _safe_unlink(dst)
            except OSError:
                if dst.exists() and src.exists():
                    raise
        try:
            shutil.move(str(src), str(dst))
        except Exception:
            if not dst_existed and dst.exists() and src.exists():
                try:
                    if not os.path.samefile(src, dst):
                        _safe_unlink(dst)
                except OSError:
                    pass
            raise
    except Exception:
        if not dst_existed and dst.exists() and src.exists():
            try:
                if not os.path.samefile(src, dst) and not _files_identical(src, dst):
                    _safe_unlink(dst)
            except OSError:
                pass
        raise


def _root_label(root_path: Path) -> str:
    if root_path.name:
        return root_path.name
    drive = root_path.drive.rstrip(":\\/")
    return f"盘_{drive}" if drive else "根目录"


def _sanitize_dir_component(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]', '_', name).strip(' .')
    return cleaned or '根目录'


def _cleanup_empty_quarantine_dirs(start_dir: Path, quarantine_root: Path) -> None:
    """还原或删除隔离条目后，逐级清理隔离区内部空目录（绝不删除隔离根目录本身）。"""
    try:
        qroot = Path(quarantine_root).resolve()
        cur = Path(start_dir).resolve()
    except OSError:
        return
    while cur != qroot and cur.is_relative_to(qroot):
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


@_quarantine_serialized(2)
def apply_quarantine(items: list[dict], roots: list[str], quarantine_root: Path, log_fn,
                     *, dst_out: list[str] | None = None) -> tuple[int, list[str], list[str]]:
    """移动到隔离目录，保留 相对扫描根/相对路径；写恢复清单 manifest.json。返回 (成功数, 错误, 成功路径)"""
    quarantine_root = Path(quarantine_root).resolve()
    try:
        manifest = _load_quarantine(quarantine_root)
        # 先确认快照可写并清理已恢复的日志，失败时不开始移动。
        _save_quarantine(quarantine_root, manifest)
    except Exception as e:
        return 0, [f'隔离清单读取或保存失败：{e}'], []
    errors = []
    moved = 0
    ok_paths: list[str] = []
    unresolved_lines: list[str] = list(manifest.get('_unresolved_journal') or [])
    resolved_roots: list[tuple[str, Path, str]] = []
    seen_roots: set[str] = set()
    label_counts: dict[str, int] = {}
    for r in roots:
        try:
            rp = Path(r).resolve()
        except (OSError, ValueError):
            clean_r = str(r).replace("\x00", "").strip()
            if not clean_r:
                continue
            rp = Path(os.path.abspath(clean_r))
        nr = _norm_root(rp)
        nr_ci = os.path.normcase(nr)
        if nr_ci in seen_roots:
            continue
        seen_roots.add(nr_ci)
        base = _root_label(rp)
        resolved_roots.append((nr, rp, base))
        bkey = os.path.normcase(base)
        label_counts[bkey] = label_counts.get(bkey, 0) + 1
    root_names = {}
    used_labels: set[str] = set()
    for nr, rp, base in resolved_roots:
        if label_counts[os.path.normcase(base)] <= 1 or not rp.name:
            label = _sanitize_dir_component(base)
        else:
            parent_lbl = rp.parent.name or _root_label(rp.parent)
            candidate = f"{parent_lbl}_{base}" if parent_lbl else base
            label = _sanitize_dir_component(candidate)
        if os.path.normcase(label) in used_labels:
            idx = 2
            while os.path.normcase(f"{label}_{idx}") in used_labels:
                idx += 1
            label = f"{label}_{idx}"
        used_labels.add(os.path.normcase(label))
        root_names[nr] = label
    sorted_roots = sorted(root_names.items(), key=lambda kv: len(kv[0]), reverse=True)
    for it in items:
        src = Path(it["path"])
        dst = None
        entry = None
        st_size = 0
        lst_size = None
        try:
            if src.is_symlink():
                try:
                    src_abs = src.parent.resolve() / src.name
                except OSError:
                    src_abs = Path(os.path.abspath(str(src)))
            else:
                src_abs = src.resolve()
            src_res = str(src_abs)
            root_for = None
            for rp, name in sorted_roots:
                if _path_is_within(src_res, rp):
                    root_for = name
                    rel = src_res[len(rp):].lstrip("\\/") or src.name
                    break
            if root_for is None:
                root_for, rel = "未识别根", src.name
            dst = quarantine_root / root_for / rel
            if src_abs.is_relative_to(quarantine_root):
                raise ValueError('文件已经位于当前隔离区中')
            _safe_quarantine_item({'src': src_res, 'dst': str(dst)}, quarantine_root)
            dst = _unique_destination(dst, '冲突')
            dst.parent.mkdir(parents=True, exist_ok=True)
            entry = _safe_quarantine_item({'src': src_res, 'dst': str(dst),
                'time': time.strftime('%F %T'), 'reasons': it.get('reasons', [])}, quarantine_root)
            if src.is_symlink():
                lst_size = src.lstat().st_size
                st_size = src.stat().st_size if src.exists() else lst_size
            else:
                st_size = src.stat().st_size
            _journal_quarantine_move(quarantine_root, entry, st_size, lst_size)
            _safe_move(src, dst)
            manifest['items'].append(entry)
            moved += 1
            ok_paths.append(it["path"])
            if dst_out is not None:
                dst_out.append(entry['dst'])
            try:
                log_fn({"action": "quarantine", "src": str(src), "dst": str(dst)})
            except Exception:
                pass
        except Exception as e:
            errors.append(f"{src}: {e}")
            if dst is not None and entry is not None and dst.exists() and src.exists():
                rec = {'item': entry, 'size': st_size}
                if lst_size is not None and lst_size != st_size:
                    rec['lstat_size'] = lst_size
                unresolved_lines.append(json.dumps(rec, ensure_ascii=False) + '\n')
    if unresolved_lines:
        manifest['_unresolved_journal'] = unresolved_lines
    try:
        _save_quarantine(quarantine_root, manifest)
    except OSError as e:
        errors.append(f'文件已隔离，恢复记录保存在日志中，下次打开会自动恢复：{e}')
    return moved, errors, ok_paths


def apply_recycle(items: list[dict], log_fn) -> tuple[int, list[str], list[str]]:
    from send2trash import send2trash

    errors, moved, ok_paths = [], 0, []
    for it in items:
        try:
            send2trash(os.path.normpath(str(Path(it["path"]))))
            log_fn({"action": "recycle", "src": it["path"]})
            moved += 1
            ok_paths.append(it["path"])
        except Exception as e:
            errors.append(f"{it['path']}: {e}")
    return moved, errors, ok_paths


def apply_delete(items: list[dict], log_fn) -> tuple[int, list[str], list[str]]:
    errors, moved, ok_paths = [], 0, []
    for it in items:
        try:
            _safe_unlink(it["path"])
            log_fn({"action": "delete", "src": it["path"]})
            moved += 1
            ok_paths.append(it["path"])
        except Exception as e:
            errors.append(f"{it['path']}: {e}")
    return moved, errors, ok_paths


def _quarantine_has_records(root: Path) -> bool:
    return root.is_dir() and (
        (root / 'manifest.json').exists() or (root / '.ad-filter-journal.jsonl').exists()
    )


def restore_quarantine(quarantine_root: Path, log_fn) -> tuple[int, list[str]]:
    qroot = Path(quarantine_root)
    if not _quarantine_has_records(qroot):
        return 0, []
    with quarantine_lock(qroot) as root:
        if not _quarantine_has_records(root):
            return 0, []
        try:
            manifest = _load_quarantine(root)
        except Exception as e:
            return 0, [f'读取清单失败：{e}']
        return restore_quarantine_items(root, [item['dst'] for item in manifest.get('items', [])], log_fn)


# ---------- 扫描历史 ----------
_HISTORY_LOCK = threading.Lock()


def _read_history_unlocked(*, backup_corrupt: bool = False) -> list[dict]:
    if not HISTORY_PATH.exists():
        return []
    raw = HISTORY_PATH.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except ValueError:
        if backup_corrupt:
            try:
                backup = HISTORY_PATH.with_name(f"{HISTORY_PATH.name}.corrupt.{int(time.time())}")
                if not backup.exists():
                    shutil.copy2(HISTORY_PATH, backup)
            except OSError:
                pass
            return []
        raise
    return data if isinstance(data, list) else []


def save_history(records: list[dict]) -> None:
    """原子覆盖保存扫描历史。"""
    with _HISTORY_LOCK:
        _write_json_atomic(HISTORY_PATH, list(records))


def append_history(entry: dict, keep: int = 300) -> None:
    """追加一条扫描历史（时间/根/完整路径/分目录统计/总数/命中/耗时/处置），最多保留 keep 条。"""
    with _HISTORY_LOCK:
        try:
            hist = _read_history_unlocked(backup_corrupt=True)
            hist.append(entry)
            trimmed = hist[-keep:] if keep > 0 else []
            _write_json_atomic(HISTORY_PATH, trimmed)
        except Exception:
            pass


def delete_history_records(ids_or_indices) -> int:
    """按记录 id 集合（优先）或倒序位置索引集合删除指定扫描历史。返回实际删除数。"""
    targets = list(ids_or_indices or [])
    if not targets:
        return 0
    with _HISTORY_LOCK:
        hist = _read_history_unlocked(backup_corrupt=False)
        id_set = {str(x) for x in targets if isinstance(x, str) and x}
        idx_set = {x for x in targets if isinstance(x, int) and not isinstance(x, bool)}
        kept = []
        removed = 0
        for i, rec in enumerate(hist):
            rid = str(rec.get("id", "")) if isinstance(rec, dict) else ""
            if (rid and rid in id_set) or (i in idx_set):
                removed += 1
            else:
                kept.append(rec)
        if removed:
            _write_json_atomic(HISTORY_PATH, kept)
        return removed


def update_history_disposal(record_id: str, mode: str, count: int) -> bool:
    """原子回写指定扫描记录的处置数量统计（支持负值用于撤销隔离回退计数，下限 0）。"""
    if not record_id or count == 0 or mode not in ("quarantine", "recycle", "delete"):
        return False
    with _HISTORY_LOCK:
        try:
            hist = _read_history_unlocked(backup_corrupt=False)
            updated = False
            for rec in reversed(hist):
                if isinstance(rec, dict) and rec.get("id") == record_id:
                    disp = rec.get("disposed")
                    if not isinstance(disp, dict):
                        disp = {"quarantine": 0, "recycle": 0, "delete": 0}
                    prev = int(disp.get(mode, 0) or 0)
                    nxt = max(0, prev + int(count))
                    if nxt == prev:
                        return False
                    disp[mode] = nxt
                    rec["disposed"] = disp
                    updated = True
                    break
            if updated:
                _write_json_atomic(HISTORY_PATH, hist)
            return updated
        except Exception:
            return False


def aggregate_history_folders(records: list[dict]) -> list[dict]:
    """从扫描历史聚合出「已扫描文件夹台账」（兼容仅含短名的早期记录）。"""
    agg: dict[str, dict] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rtime = str(rec.get("time", "") or "")
        disp = rec.get("disposed") if isinstance(rec.get("disposed"), dict) else {}
        disp_sum = sum(int(disp.get(k, 0) or 0) for k in ("quarantine", "recycle", "delete"))
        fstats = rec.get("folder_stats")
        if isinstance(fstats, list) and fstats:
            single_root = len(fstats) == 1
            for fs in fstats:
                if not isinstance(fs, dict):
                    continue
                fp = str(fs.get("path", "") or "").strip()
                name = str(fs.get("name", "") or (Path(fp).name if fp else ""))
                has_full = bool(fp and Path(fp).is_absolute())
                key = ("p:" + os.path.normcase(_norm_root(fp))) if has_full else ("n:" + name.casefold())
                slot = agg.get(key)
                if slot is None:
                    exists = False
                    if has_full:
                        try:
                            exists = Path(fp).is_dir()
                        except OSError:
                            exists = False
                    slot = {
                        "path": _norm_root(fp) if has_full else "",
                        "name": name or fp,
                        "has_full_path": has_full,
                        "exists": exists,
                        "scan_count": 0,
                        "last_time": "",
                        "last_total": 0,
                        "last_hits": 0,
                        "last_ad": 0,
                        "last_suspect": 0,
                        "last_error": 0,
                        "total_scanned": 0,
                        "total_hits": 0,
                        "total_disposed": 0,
                    }
                    agg[key] = slot
                ftotal = int(fs.get("total", 0) or 0)
                fhits = int(fs.get("hits", 0) or 0)
                fad = int(fs.get("ad", 0) or 0)
                fsu = int(fs.get("suspect", 0) or 0)
                fer = int(fs.get("error", 0) or 0)
                slot["scan_count"] += 1
                slot["total_scanned"] += ftotal
                slot["total_hits"] += fhits
                if single_root:
                    slot["total_disposed"] += disp_sum
                if rtime >= slot["last_time"]:
                    slot["last_time"] = rtime
                    slot["last_total"] = ftotal
                    slot["last_hits"] = fhits
                    slot["last_ad"] = fad
                    slot["last_suspect"] = fsu
                    slot["last_error"] = fer
            continue
        root_paths = rec.get("root_paths") if isinstance(rec.get("root_paths"), list) else []
        root_names = rec.get("roots") if isinstance(rec.get("roots"), list) else []
        items_src = root_paths if root_paths else root_names
        single = len(items_src) == 1
        for i, raw in enumerate(items_src):
            text = str(raw or "").strip()
            if not text:
                continue
            has_full = bool(root_paths and Path(text).is_absolute())
            name = (str(root_names[i]) if i < len(root_names) and root_names[i] else Path(text).name) if has_full else text
            key = ("p:" + os.path.normcase(_norm_root(text))) if has_full else ("n:" + name.casefold())
            slot = agg.get(key)
            if slot is None:
                exists = False
                if has_full:
                    try:
                        exists = Path(text).is_dir()
                    except OSError:
                        exists = False
                slot = {
                    "path": _norm_root(text) if has_full else "",
                    "name": name or text,
                    "has_full_path": has_full,
                    "exists": exists,
                    "scan_count": 0,
                    "last_time": "",
                    "last_total": 0,
                    "last_hits": 0,
                    "last_ad": 0,
                    "last_suspect": 0,
                    "last_error": 0,
                    "total_scanned": 0,
                    "total_hits": 0,
                    "total_disposed": 0,
                }
                agg[key] = slot
            slot["scan_count"] += 1
            if single:
                tot = int(rec.get("total", 0) or 0) if isinstance(rec.get("total"), (int, float)) else 0
                hits = int(rec.get("hits", 0) or 0) if isinstance(rec.get("hits"), (int, float)) else 0
                slot["total_scanned"] += tot
                slot["total_hits"] += hits
                slot["total_disposed"] += disp_sum
                if rtime >= slot["last_time"]:
                    slot["last_time"] = rtime
                    slot["last_total"] = tot
                    slot["last_hits"] = hits
                    slot["last_ad"] = int(rec.get("ad", 0) or 0)
                    slot["last_suspect"] = int(rec.get("suspect", 0) or 0)
                    slot["last_error"] = int(rec.get("error", 0) or 0)
            elif rtime >= slot["last_time"]:
                slot["last_time"] = rtime
    return sorted(agg.values(), key=lambda x: (x["last_time"], x["scan_count"]), reverse=True)


def load_history() -> list[dict]:
    with _HISTORY_LOCK:
        try:
            return _read_history_unlocked(backup_corrupt=False)
        except Exception:
            return []


# ---------- 隔离区条目化管理 ----------
def list_quarantine(quarantine_root: Path) -> list[dict]:
    """读 manifest.json，每条附 exists 标记；目录或清单不存在时直接返回空，不创建目录。"""
    quarantine_root = Path(quarantine_root)
    if not quarantine_root.exists():
        return []
    manifest_path = quarantine_root / "manifest.json"
    journal_path = quarantine_root / '.ad-filter-journal.jsonl'
    if not manifest_path.exists() and not journal_path.exists():
        return []
    with quarantine_lock(quarantine_root, timeout=.5) as root:
        if not (root / "manifest.json").exists() and not (root / '.ad-filter-journal.jsonl').exists():
            return []
        manifest = _load_quarantine(root)
        return [{**it, "exists": os.path.lexists(it.get("dst", ""))} for it in manifest.get("items", [])]


def _select_manifest(quarantine_root: Path, dsts: list[str]):
    """返回 (manifest, 选中条目, 剩余条目)。"""
    quarantine_root = Path(quarantine_root).resolve()
    manifest = _load_quarantine(quarantine_root)
    if (quarantine_root / '.ad-filter-journal.jsonl').exists():
        _save_quarantine(quarantine_root, manifest)
    want = set()
    for d in dsts:
        try:
            want.add(os.path.normcase(str(Path(d).resolve())))
        except OSError:
            want.add(os.path.normcase(str(d)))
    picked, rest = [], []
    for it in manifest.get("items", []):
        dst_key = os.path.normcase(str(it.get("dst", "")))
        if dst_key in want:
            picked.append(it)
        else:
            rest.append(it)
    return manifest, picked, rest


def restore_quarantine_items(quarantine_root: Path, dsts: list[str], log_fn) -> tuple[int, list[str]]:
    """按 dst 精确还原选中条目（manifest 中移除已还原项）。"""
    if not dsts:
        return 0, []
    qroot = Path(quarantine_root)
    if not _quarantine_has_records(qroot):
        return 0, []
    with quarantine_lock(qroot) as root:
        if not _quarantine_has_records(root):
            return 0, []
        try:
            manifest, picked, rest = _select_manifest(root, dsts)
        except Exception as e:
            return 0, [f"读取清单失败：{e}"]
        errors, restored = [], 0
        for it in picked:
            src, dst = Path(it["dst"]), Path(it["src"])
            try:
                if not os.path.lexists(src):
                    errors.append(f"隔离文件丢失 {src}")
                    rest.append(it)
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst = _unique_destination(dst, '还原')
                _safe_move(src, dst)
                _cleanup_empty_quarantine_dirs(src.parent, root)
                try:
                    log_fn({"action": "restore", "dst": str(dst)})
                except Exception:
                    pass
                restored += 1
            except Exception as e:
                errors.append(f"{src}: {e}")
                rest.append(it)
        if picked:
            manifest["items"] = rest
            try:
                _save_quarantine(root, manifest)
            except OSError as e:
                errors.append(f'文件已还原，但保存清单失败：{e}')
        return restored, errors


def delete_quarantine_items(quarantine_root: Path, dsts: list[str], log_fn) -> tuple[int, list[str]]:
    """按 dst 永久删除选中的隔离文件（manifest 中移除记录）。"""
    if not dsts:
        return 0, []
    qroot = Path(quarantine_root)
    if not _quarantine_has_records(qroot):
        return 0, []
    with quarantine_lock(qroot) as root:
        if not _quarantine_has_records(root):
            return 0, []
        try:
            manifest, picked, rest = _select_manifest(root, dsts)
        except Exception as e:
            return 0, [f"读取清单失败：{e}"]
        errors, deleted = [], 0
        for it in picked:
            try:
                p = Path(it["dst"])
                if os.path.lexists(p):
                    _safe_unlink(p)
                _cleanup_empty_quarantine_dirs(p.parent, root)
                try:
                    log_fn({"action": "quarantine_delete", "dst": it["dst"]})
                except Exception:
                    pass
                deleted += 1
            except Exception as e:
                errors.append(f"{it.get('dst')}: {e}")
                rest.append(it)
        if picked:
            manifest["items"] = rest
            try:
                _save_quarantine(root, manifest)
            except OSError as e:
                errors.append(f'文件已删除，但保存清单失败：{e}')
        return deleted, errors


_LOG_LOCK = threading.Lock()
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_KEEP_BYTES = 2 * 1024 * 1024


def log_jsonl(entry: dict):
    try:
        line = json.dumps({**entry, "ts": time.strftime("%F %T")}, ensure_ascii=False) + "\n"
        with _LOG_LOCK:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            try:
                if LOG_PATH.exists() and LOG_PATH.stat().st_size > _LOG_MAX_BYTES:
                    raw = LOG_PATH.read_bytes()
                    tail = raw[-_LOG_KEEP_BYTES:]
                    nl = tail.find(b"\n")
                    tail = tail[nl + 1:] if nl >= 0 else b""
                    tmp = None
                    try:
                        with tempfile.NamedTemporaryFile(mode='wb', dir=LOG_PATH.parent,
                                                         prefix=LOG_PATH.name + '.', suffix='.tmp',
                                                         delete=False) as stream:
                            tmp = Path(stream.name)
                            stream.write(tail)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(tmp, LOG_PATH)
                    finally:
                        if tmp is not None:
                            tmp.unlink(missing_ok=True)
            except OSError:
                pass  # 并发进程占用导致轮转失败时不影响追加新日志
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def collect_dirs(mime) -> list[str]:
    """从拖放 mime 数据里取本地文件夹路径列表（忽略文件/无效项）。"""
    dirs = []
    if mime is not None and mime.hasUrls():
        for u in mime.urls():
            if u.isLocalFile():
                p = Path(u.toLocalFile())
                if p.is_dir():
                    dirs.append(str(p))
    return dirs


# ---------------------------------------------------------------- 感知哈希相似聚类
def dhash_bits(path: Path, cache: Cache | None = None) -> int | None:
    """dHash：9x8 灰度右邻差分 → 64bit 感知指纹（同一图转发/重压缩后仍近似）。
    带缓存：二次扫描聚类零开销。"""
    try:
        st = path.stat()
        if cache is not None:
            h = cache.get_hash(str(path), st.st_size, st.st_mtime)
            if h is not None:
                return h
        with Image.open(path) as im:
            orient = _get_exif_orientation(im)
            try:
                im.draft("L", (9, 8))  # JPEG 快速降采样解码
            except Exception:
                pass
            w, h = im.size
            if im.mode in ("RGB", "L", "RGBA", "LA") and max(w, h) > 400 and min(w, h) >= 36:
                try:
                    factor = min(8, max(4, min(w, h) // 36))
                    if factor >= 2 and min(w, h) // factor >= 16:
                        im = im.reduce(factor)  # 块平均快速降采样：大图不必全尺寸参与 resize
                except Exception:
                    pass
            img = im.convert("L") if im.mode in ("RGB", "L") else _pil_to_rgb(im).convert("L")
        img = _apply_orientation(img, orient)
        g = img.resize((9, 8))
        import numpy as np
        arr = np.asarray(g, dtype=np.uint8)
        packed = np.packbits((arr[:, :-1] > arr[:, 1:]).ravel())
        bits = int.from_bytes(packed.tobytes(), "big")
        if cache is not None:
            cache.put_hash(str(path), st.st_size, st.st_mtime, bits)
        return bits
    except Exception:
        return None


_POPCOUNT_U16 = None


def _get_popcount_u16():
    global _POPCOUNT_U16
    if _POPCOUNT_U16 is None:
        import numpy as np
        arr = np.arange(65536, dtype=np.uint32)
        arr = arr - ((arr >> 1) & 0x55555555)
        arr = (arr & 0x33333333) + ((arr >> 2) & 0x33333333)
        _POPCOUNT_U16 = (((arr + (arr >> 4)) & 0x0F0F0F0F) * 0x01010101 >> 24).astype(np.uint8)
    return _POPCOUNT_U16


def cluster_similar(paths: list[str], threshold: int = 6, cache: Cache | None = None,
                    *, stats: dict[str, tuple[int, float]] | None = None,
                    cancel: threading.Event | None = None) -> list[list[str]]:
    """贪心代表聚类：与已有组代表指纹距离 ≤ 阈值入组，否则自成新组。
    只返回成员 ≥2 的组。贪心代表法不传递合并，避免链式漂移把不相似的串到一起。"""
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

    if cancel is not None and cancel.is_set():
        return []
    unique_paths: list[str] = []
    seen: set[str] = set()
    for p in paths:
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            unique_paths.append(p)
    if len(unique_paths) < 2:
        return []

    def _dhash_cancelable(p_):
        if cancel is not None and cancel.is_set():
            return None
        return dhash_bits(Path(p_), None)

    def _compute_hashes_parallel(target_paths: list[str]) -> list[int | None] | None:
        workers = min(len(target_paths), os.cpu_count() or 4, 8)
        if workers < 2 or len(target_paths) < 4:
            out_vals = []
            for p_ in target_paths:
                if cancel is not None and cancel.is_set():
                    return None
                out_vals.append(_dhash_cancelable(p_))
            return out_vals
        ex = ThreadPoolExecutor(max_workers=workers)
        results: list[int | None] = [None] * len(target_paths)
        idx_iter = iter(range(len(target_paths)))
        in_flight = {}
        exhausted = False
        max_inflight = workers * 2
        try:
            while in_flight or not exhausted:
                if cancel is not None and cancel.is_set():
                    return None
                while len(in_flight) < max_inflight and not exhausted:
                    if cancel is not None and cancel.is_set():
                        return None
                    i_next = next(idx_iter, None)
                    if i_next is None:
                        exhausted = True
                        break
                    in_flight[ex.submit(_dhash_cancelable, target_paths[i_next])] = i_next
                if not in_flight:
                    break
                done_futs, _ = wait(in_flight, timeout=0.05, return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    i_pos = in_flight.pop(fut)
                    if cancel is not None and cancel.is_set():
                        return None
                    try:
                        results[i_pos] = fut.result()
                    except Exception:
                        results[i_pos] = None
        finally:
            ex.shutdown(wait=True, cancel_futures=True)
        return None if (cancel is not None and cancel.is_set()) else results

    hash_map: dict[str, int | None] = {}
    if cache is not None:
        infos: list[tuple[str, int, float]] = []
        stat_map: dict[str, tuple[int, float]] = {}
        for p in unique_paths:
            if cancel is not None and cancel.is_set():
                return []
            known = stats.get(p) if stats else None
            if known is not None:
                p_str = str(Path(p))
                infos.append((p_str, known[0], known[1]))
                stat_map[p] = known
                continue
            try:
                st = Path(p).stat()
                p_str = str(Path(p))
                infos.append((p_str, st.st_size, st.st_mtime))
                stat_map[p] = (st.st_size, st.st_mtime)
            except OSError:
                hash_map[p] = None
        cached_hashes = cache.get_hashes_batch(infos)
        missing: list[str] = []
        for p in unique_paths:
            if p in hash_map:
                continue
            p_str = str(Path(p))
            if p_str in cached_hashes:
                hash_map[p] = cached_hashes[p_str]
            else:
                missing.append(p)
        if missing:
            computed = _compute_hashes_parallel(missing)
            if computed is None:
                return []
            to_store: list[tuple[str, int, float, int]] = []
            for p, h in zip(missing, computed):
                hash_map[p] = h
                if h is not None and p in stat_map:
                    sz, mt = stat_map[p]
                    to_store.append((str(Path(p)), sz, mt, h))
            cache.put_hashes_batch(to_store)
        cache.commit()
    else:
        computed = _compute_hashes_parallel(unique_paths)
        if computed is None:
            return []
        for p, h in zip(unique_paths, computed):
            hash_map[p] = h

    groups: list[tuple[int, list[str]]] = []
    # 汉明距离 <= t 的两个 64 位数，分成 t+1 段后至少一段完全相同；
    # 仅在 0<=t<=6（每段 >= 9 bit）启用多段索引，t>=7 或热点桶候选膨胀时切 16-bit LUT 分块向量化早停，
    # 严格按代表创建顺序取首个距离 <= threshold 的组，与贪心参考实现 100% 逐组一致。
    parts = threshold + 1 if 0 <= threshold <= 6 else 0
    blocks = [(64 * i // parts, 64 * (i + 1) // parts - 64 * i // parts) for i in range(parts)]
    indexes = [{} for _ in blocks]
    import numpy as np
    pop16 = _get_popcount_u16()
    reps_cap = min(max(64, len(unique_paths)), 1024)
    reps_np = np.empty(reps_cap, dtype=np.uint64)

    def _find_first_vec(h_val: int, n_g: int) -> int:
        if n_g < 48:
            for gi in range(n_g):
                if (h_val ^ groups[gi][0]).bit_count() <= threshold:
                    return gi
            return -1
        hv = np.uint64(h_val)
        CHUNK = 8192
        for start in range(0, n_g, CHUNK):
            end = min(n_g, start + CHUNK)
            xor_u16 = (reps_np[start:end] ^ hv).view(np.uint16).reshape(end - start, 4)
            dists = pop16[xor_u16].sum(axis=1)
            hits = np.flatnonzero(dists <= threshold)
            if hits.size:
                return start + int(hits[0])
        return -1

    for idx_p, p in enumerate(unique_paths):
        if idx_p and idx_p % 512 == 0 and cancel is not None and cancel.is_set():
            return []
        h = hash_map.get(p)
        if h is None:
            continue
        n_g = len(groups)
        matched_gi = -1
        if parts:
            # 若某些桶热点候选过多，直接走分块向量化扫描更快且语义等价
            est_cands = 0
            bucket_lists = []
            for index, (shift, width) in zip(indexes, blocks):
                lst = index.get((h >> shift) & ((1 << width) - 1))
                if lst:
                    bucket_lists.append(lst)
                    est_cands += len(lst)
            if est_cands == 0:
                matched_gi = -1
            elif est_cands > 256 and n_g >= 48:
                matched_gi = _find_first_vec(h, n_g)
            else:
                candidates = set()
                for lst in bucket_lists:
                    candidates.update(lst)
                for gi in sorted(candidates):
                    if (h ^ groups[gi][0]).bit_count() <= threshold:
                        matched_gi = gi
                        break
        else:
            matched_gi = _find_first_vec(h, n_g)

        if matched_gi >= 0:
            groups[matched_gi][1].append(p)
            continue

        if n_g >= reps_cap:
            reps_cap = max(reps_cap * 2, n_g + 64)
            grown = np.empty(reps_cap, dtype=np.uint64)
            grown[:n_g] = reps_np[:n_g]
            reps_np = grown
        reps_np[n_g] = np.uint64(h)
        groups.append((h, [p]))
        if parts:
            for index, (shift, width) in zip(indexes, blocks):
                index.setdefault((h >> shift) & ((1 << width) - 1), []).append(n_g)
    return [members for _, members in groups if len(members) >= 2]


# ---------------------------------------------------------------- 测试样本
def _load_font(size: int):
    for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc", "arial.ttf"):
        p = Path("C:/Windows/Fonts") / name
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except Exception:
                continue
    return ImageFont.load_default()


def _synth_photo(w=1200, h=800, seed=0, path=None):
    """合成一张'正常照片'：渐变背景 + 随机色块圆 + 噪点"""
    import random

    rnd = random.Random(seed)
    img = Image.new("RGB", (w, h))
    px = img.load()
    c1 = (rnd.randint(30, 200), rnd.randint(30, 200), rnd.randint(30, 200))
    c2 = (rnd.randint(30, 200), rnd.randint(30, 200), rnd.randint(30, 200))
    for y in range(h):
        t = y / h
        row = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))
        for x in range(w):
            px[x, y] = row
    d = ImageDraw.Draw(img)
    for _ in range(12):
        x0, y0 = rnd.randint(0, w - 60), rnd.randint(0, h - 60)
        col = (rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(0, 255))
        if rnd.random() < 0.5:
            d.ellipse([x0, y0, x0 + rnd.randint(40, 200), y0 + rnd.randint(40, 200)], fill=col)
        else:
            d.rectangle([x0, y0, x0 + rnd.randint(40, 200), y0 + rnd.randint(40, 200)], fill=col)
    img = img.filter(ImageFilter.GaussianBlur(1))
    if path:
        img.save(path, quality=88)
    return img


def make_fixtures(testdir: Path):
    testdir.mkdir(parents=True, exist_ok=True)
    font_big = _load_font(56)
    font_mid = _load_font(40)

    # 正常图
    for i in range(3):
        _synth_photo(seed=i, path=testdir / f"normal_{i+1:02d}.jpg")

    # —— 第一种：TG 引流拼图（左截图 + 右二维码卡 + 红字推广） ——
    import qrcode

    W, H = 1470, 810
    canvas = Image.new("RGB", (W, H), (18, 22, 34))
    left = _synth_photo(700, H, seed=99)
    canvas.paste(left, (0, 0))
    d = ImageDraw.Draw(canvas)
    d.text((20, 300), "免费 免费 免费", font=font_big, fill=(255, 220, 60))
    d.text((20, 380), "3D 韩漫 每日更新", font=font_mid, fill=(255, 255, 255))
    card = Image.new("RGB", (500, 500), (245, 248, 252))
    canvas.paste(card, (820, 60))
    qr = qrcode.QRCode(border=2, box_size=6)
    qr.add_data("https://t.me/demo")
    qr.make(fit=True)
    qimg = qr.make_image(fill_color="#1a6fc4", back_color="white").convert("RGB").resize((320, 320))
    canvas.paste(qimg, (910, 110))
    d = ImageDraw.Draw(canvas)
    d.text((960, 445), "@DemoChannel", font=font_mid, fill=(26, 111, 196))
    d.text((20, 680), "想看高清版 可以进我的频道 浏览器搜 https://t.me/demo", font=font_mid, fill=(230, 40, 40))
    canvas.save(testdir / "type1_拼图引流.jpg", quality=88)

    # —— 第二种：牛皮癣长条（独立贴图） ——
    strip_txt = "本资源由 https://t.me/demo 免费发布 不收费没有门槛 浏览器搜前面链接就可以进入"
    strip = Image.new("RGB", (1720, 82), (216, 216, 216))
    ImageDraw.Draw(strip).text((14, 12), strip_txt, font=_load_font(44), fill=(70, 70, 70))
    strip.save(testdir / "type2_长条贴图.png")

    # —— 第二种变体：长条贴在正常图上 ——
    photo = _synth_photo(1200, 800, seed=7)
    photo.paste(strip.resize((1200, int(82 * 1200 / 1720))), (0, 0))
    ImageDraw.Draw(photo).text((600, 740), strip_txt[:24], font=_load_font(30), fill=(90, 90, 90))
    photo.save(testdir / "type2_贴在图上.jpg", quality=88)

    # —— 第三种：半透明空心字压在图上（左上 + 右下） ——
    photo2 = _synth_photo(1200, 800, seed=13).convert("RGBA")
    ov = Image.new("RGBA", photo2.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    od.text((40, 30), "https://t.me/demo 免费发布", font=_load_font(58),
            fill=(255, 255, 255, 50), stroke_width=3, stroke_fill=(255, 255, 255, 210))
    od.text((430, 700), "本资源由 t.me/demo 免费发布 不收费", font=_load_font(36),
            fill=(255, 255, 255, 40), stroke_width=2, stroke_fill=(255, 255, 255, 190))
    out = Image.alpha_composite(photo2, ov).convert("RGB")
    out.save(testdir / "type3_透明字水印.jpg", quality=88)

    # —— 性能基准目录 ——
    bench = testdir / "bench"
    bench.mkdir(exist_ok=True)
    for i in range(400):
        _synth_photo(512, 340, seed=1000 + i, path=bench / f"bench_{i:04d}.jpg")
    print(f"测试样本已生成：{testdir}")


# ---------------------------------------------------------------- 自测
def selftest():
    with tempfile.TemporaryDirectory(prefix='ad_selftest_') as directory:
        root = Path(directory)
        cache = Cache(root / 'cache.db')
        try:
            return _selftest(cache, root)
        finally:
            cache.conn.close()


def _selftest(cache, temporary):
    testdir = APP_DIR / "testdata"
    if not (testdir / "type1_拼图引流.jpg").exists():
        testdir = temporary / 'fixtures'
        make_fixtures(testdir)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ocr"] = {**cfg["ocr"], "enabled": True, "full_image_if_nothing": False}

    expect_ad = [
        "type1_拼图引流.jpg", "type2_长条贴图.png", "type2_贴在图上.jpg", "type3_透明字水印.jpg",
    ]
    # 真实样本（不入库）：命名为 real*.png/jpg 放进 testdata/ 即参与自测，缺失自动跳过
    expect_ad_optional = sorted(str(x.name) for x in testdir.glob("real*")
                                if x.suffix.lower() in IMG_EXTS)
    expect_clean = [f"normal_{i+1:02d}.jpg" for i in range(3)]

    rows, ok = [], True
    for name in expect_ad + [x for x in expect_ad_optional if (testdir / x).exists()] + expect_clean:
        p = testdir / name
        if not p.exists():
            rows.append((name, "MISSING", "-", []))
            ok = False
            continue
        r = analyze_file(p, cfg, cache, {"qr": True, "ocr": True})
        rows.append((name, r["verdict"], f"{r['score']:.0f}", [h["label"] for h in r["reasons"]]))
        want_ad = name in expect_ad or name in expect_ad_optional
        got_hit = r["verdict"] in ("ad", "suspect")
        if want_ad != got_hit:
            ok = False

    print(f"{'文件':<28}{'结果':<10}{'分':<6}命中")
    for name, v, s, labels in rows:
        print(f"{name:<28}{v:<10}{s:<6}{'; '.join(labels)[:110]}")
    print("\n自测结果：", "全部通过 ✅" if ok else "存在失败 ❌")

    # —— 弱词误伤回归："发布"已从弱词移除，正常图文案不应命中 ——
    _, score_pub, _ = score_ocr_texts(["本作品发布于2024年1月"], cfg["ocr_keywords"])
    pub_ok = score_pub == 0
    print(f"弱词误伤：{'通过 ✅' if pub_ok else '失败 ❌'}（'发布'不命中={pub_ok}）")
    ok = ok and pub_ok

    # —— 缓存配置版本失效：规则变更后自动清空旧缓存 ——
    _cd = Path(tempfile.mkdtemp(prefix="adfilter_cachever_selftest_"))
    try:
        with Cache(_cd / "c.db") as c:
            same = c.check_config_version(cfg)          # 首次：无记录 → 清空并写入 hash，返回 False
            again = c.check_config_version(cfg)         # 同配置 → True
            cfg2 = dict(cfg)
            cfg2["ocr_keywords"] = cfg["ocr_keywords"] + [{"pattern": "x", "weight": 1, "label": "y"}]
            changed = c.check_config_version(cfg2)      # 规则变了 → False（已清空）
        ver_ok = (not same) and again and (not changed)
        print(f"缓存配置版本：{'通过 ✅' if ver_ok else '失败 ❌'}"
              f"（同配置保留={again}，规则变更清空={not changed}）")
        ok = ok and ver_ok
    finally:
        shutil.rmtree(_cd, ignore_errors=True)

    # —— 感知哈希聚类自测：同图两份（重编码一次）应聚成一组，不同图不聚 ——
    _td = Path(tempfile.mkdtemp(prefix="adfilter_phash_selftest_"))
    try:
        a = testdir / "type2_长条贴图.png"
        b = _td / "copy.png"
        c = testdir / "normal_01.jpg"
        with Image.open(a) as im:
            im.convert("RGB").save(b)
        groups = cluster_similar([str(a), str(b), str(c)], threshold=6)
        pair = [g for g in groups if str(a) in g and str(b) in g]
        mixed = [g for g in groups if str(c) in g]
        phash_ok = len(pair) == 1 and not mixed
        print(f"相似聚类：{'通过 ✅' if phash_ok else '失败 ❌'}"
              f"（同图重编码聚组={len(pair) == 1}，正常图未误聚={not mixed}）")
        ok = ok and phash_ok
    finally:
        shutil.rmtree(_td, ignore_errors=True)
    print("\n最终结果：", "全部通过 ✅" if ok else "存在失败 ❌")
    return 0 if ok else 1


def bench():
    with tempfile.TemporaryDirectory(prefix="adfilter_bench_") as directory:
        root = Path(directory)
        testdir = APP_DIR / "testdata" / "bench"
        if not testdir.exists() or len(list(testdir.glob("*.jpg"))) < 100:
            print("先生成临时测试样本…")
            make_fixtures(root / "fixtures")
            testdir = root / "fixtures" / "bench"
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        files = gather_images([str(testdir)], cfg)
        print(f"基准：{len(files)} 张")
        if not files:
            print("无可用基准图片。")
            return

        for label, enable in (("文件名+形状+二维码", {"filename": True, "shape": True, "qr": True, "ocr": False}),
                              ("再加OCR(仅条带)", {"filename": True, "shape": True, "qr": False, "ocr": True})):
            with Cache(root / "bench_cache.db") as cache:
                cache.conn.execute("DELETE FROM results")
                cache.conn.commit()
                t0 = time.time()
                n = 0
                for p in files if "OCR" not in label else files[:40]:
                    analyze_file(p, cfg, cache, enable)
                    n += 1
                cache.commit()
            dt = time.time() - t0
            print(f"{label:<22} {n} 张，共 {dt:.1f}s，平均 {dt / max(1, n) * 1000:.0f} ms/张")


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="广告图过滤（纯本地）")
    ap.add_argument("--make-fixtures", action="store_true", help="生成测试样本")
    ap.add_argument("--selftest", action="store_true", help="引擎自测（无界面）")
    ap.add_argument("--smoke", action="store_true", help="GUI 冒烟测试")
    ap.add_argument("--gui-test", action="store_true", help="GUI 功能自测（真界面+临时目录，不碰真实数据）")
    ap.add_argument("--bench", action="store_true", help="性能基准")
    args = ap.parse_args()

    if args.make_fixtures:
        make_fixtures(APP_DIR / "testdata")
        return
    if args.selftest:
        sys.exit(selftest())
    if args.bench:
        bench()
        return
    if args.gui_test:
        from ad_filter_gui import gui_func_test
        sys.exit(gui_func_test())
    if args.smoke:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        from ad_filter_gui import run_gui

        import ad_filter as engine
        names = ('CONFIG_PATH', 'CACHE_PATH', 'LOG_PATH', 'HISTORY_PATH')
        original = [getattr(engine, name) for name in names]
        with tempfile.TemporaryDirectory(prefix='ad_smoke_') as directory:
            root = Path(directory)
            win = None
            try:
                for name, filename in zip(names, ('cfg.json', 'cache.db', 'log.jsonl', 'history.json')):
                    setattr(engine, name, root / filename)
                qapp = QApplication.instance() or QApplication([])
                win = run_gui(return_app=True)
                win._quarantine_override = root / 'quarantine'
                win.show()
                QTimer.singleShot(3000, win.close)
                qapp.exec()
            finally:
                if win is not None:
                    try:
                        win._cache.close()
                    except Exception:
                        pass
                for name, filename in zip(names, original):
                    setattr(engine, name, filename)
        return
    from ad_filter_gui import run_gui
    run_gui()


if __name__ == "__main__":
    main()
