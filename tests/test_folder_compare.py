# -*- coding: utf-8 -*-
"""高精准度多文件夹画质与内容对比引擎及界面回归测试（全独立临时目录）。"""
import copy
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ad_filter as af
import folder_compare as fc


def _make_rich_scene(w: int, h: int, seed: int) -> Image.Image:
    """生成富含边缘、纹理、线条与色彩差异的合成写真/漫画测试图。"""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base = np.zeros((h, w, 3), dtype=np.float32)
    c1 = rng.integers(30, 210, size=3).astype(np.float32)
    c2 = rng.integers(30, 210, size=3).astype(np.float32)
    t = (xx / max(1, w) * 0.6 + yy / max(1, h) * 0.4)
    for ch in range(3):
        base[:, :, ch] = c1[ch] * (1.0 - t) + c2[ch] * t
    # 细密网格纹理与几何线条（真实高清保留高频细节，缩放拉大后高频明显衰减）
    pattern = np.sin(xx * (0.18 + (seed % 5) * 0.03)) * np.cos(yy * (0.14 + (seed % 7) * 0.02)) * 26.0
    base += pattern[:, :, None]
    base += rng.normal(0, 6.0, size=(h, w, 3))
    im = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))
    d = ImageDraw.Draw(im)
    for k in range(14):
        x0 = int(rng.integers(0, max(2, w - 80)))
        y0 = int(rng.integers(0, max(2, h - 80)))
        rw = int(rng.integers(30, max(40, w // 4)))
        rh = int(rng.integers(30, max(40, h // 4)))
        col = tuple(int(v) for v in rng.integers(10, 245, size=3))
        if k % 3 == 0:
            d.ellipse((x0, y0, x0 + rw, y0 + rh), fill=col, outline=(255, 255, 255), width=2)
        elif k % 3 == 1:
            d.rectangle((x0, y0, x0 + rw, y0 + rh), outline=col, width=3)
        else:
            d.line((x0, y0, x0 + rw, y0 + rh), fill=col, width=2)
    return im


class FolderCompareEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ad_fc_test_")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_true_hd_beats_compressed_and_fake_upscale(self):
        dir_hd = self.root / "原画版"
        dir_low = self.root / "压缩版"
        dir_fake = self.root / "假高清拉伸版"
        for d in (dir_hd, dir_low, dir_fake):
            d.mkdir()

        for i in range(6):
            hd = _make_rich_scene(1200, 900, 100 + i * 17)
            hd.save(dir_hd / f"orig_{i:02d}.png")
            # 低清重度有损压缩版（改用不同文件名检验跨命名匹配）
            low = hd.resize((600, 450), Image.Resampling.LANCZOS)
            low.save(dir_low / f"page_{i + 1}.jpg", quality=32)
            # 假高清拉伸版：先缩到 400×300 再双三次拉回 1600×1200（像素面积最大但高频信息丢失！）
            fake = hd.resize((400, 300), Image.Resampling.LANCZOS).resize((1600, 1200), Image.Resampling.BICUBIC)
            fake.save(dir_fake / f"upscaled_{i}.jpg", quality=92)

        rep = fc.compare_folders(
            [str(dir_hd), str(dir_low), str(dir_fake)],
            options=fc.CompareOptions(sensitivity="standard", quality_mode="full", check_ads=True),
        )
        self.assertEqual(len(rep.matched_groups), 6)
        self.assertEqual(rep.confidence_level, "high")
        self.assertGreater(rep.overall_overlap, 0.95)
        ranked = sorted(rep.folders, key=lambda s: s.rank)
        # 必须由真实原画版夺冠，而不是像素更大的假高清拉伸版！
        self.assertEqual(ranked[0].name, "原画版")
        fake_summary = next(s for s in rep.folders if s.name == "假高清拉伸版")
        self.assertGreaterEqual(fake_summary.upscale_count, 3)
        self.assertTrue(any(w["code"] == "upscale_suspect" for w in rep.warnings))

    def test_low_overlap_keeps_all_folders_and_warns(self):
        d1 = self.root / "图集A"
        d2 = self.root / "完全不同图集B"
        d1.mkdir()
        d2.mkdir()
        for i in range(4):
            _make_rich_scene(640, 480, 1 + i).save(d1 / f"a_{i}.jpg", quality=88)
            _make_rich_scene(640, 480, 500 + i * 31).save(d2 / f"b_{i}.jpg", quality=88)
        rep = fc.compare_folders([str(d1), str(d2)])
        self.assertEqual(rep.confidence_level, "low")
        self.assertLess(rep.overall_overlap, 0.30)
        self.assertCountEqual(rep.recommended_indices, [0, 1])
        self.assertTrue(any(w["code"] == "low_overlap" for w in rep.warnings))

    def test_missing_pages_color_diff_internal_dup_corrupt_and_ads(self):
        d_main = self.root / "高清主版"
        d_alt = self.root / "黑白多一页版"
        d_main.mkdir()
        d_alt.mkdir()

        for i in range(4):
            im = _make_rich_scene(900, 650, 200 + i * 19)
            im.save(d_main / f"{i + 1:03d}.png")
            if i == 0:
                # 转为黑白灰度版本测试色差检测
                im.convert("L").convert("RGB").resize((720, 520), Image.Resampling.LANCZOS).save(d_alt / f"p{i + 1}.jpg", quality=75)
            else:
                # 加一点白边留白测试抗边框匹配
                padded = Image.new("RGB", (980, 710), (255, 255, 255))
                padded.paste(im, (40, 30))
                padded.save(d_alt / f"p{i + 1}.jpg", quality=80)

        # d_alt 额外独有页 + 内部重复 + 损坏图 + 广告文件名图片
        extra = _make_rich_scene(800, 600, 999)
        extra.save(d_alt / "special_bonus.jpg", quality=85)
        extra.save(d_alt / "special_bonus_copy.jpg", quality=85)
        (d_alt / "broken.jpg").write_bytes(b"corrupt data")
        _make_rich_scene(800, 600, 777).save(d_alt / "推广图_banner.jpg", quality=80)

        rep = fc.compare_folders([str(d_main), str(d_alt)], cfg=copy.deepcopy(af.DEFAULT_CONFIG))
        alt_s = next(s for s in rep.folders if s.name == "黑白多一页版")
        self.assertEqual(alt_s.corrupt_count, 1)
        self.assertGreaterEqual(alt_s.internal_dup_pairs, 1)
        self.assertGreaterEqual(alt_s.ad_count, 1)
        self.assertGreaterEqual(alt_s.unique_non_ad_count, 1)
        self.assertTrue(any(g.color_diff for g in rep.matched_groups))
        self.assertTrue(any(w["code"] == "corrupt_files" for w in rep.warnings))
        self.assertTrue(any(w["code"] == "missing_pages" for w in rep.warnings))

    def test_copy_unique_and_report_exports_and_quarantine_restore(self):
        d1 = self.root / "保留版"
        d2 = self.root / "淘汰版"
        qroot = self.root / "隔离区"
        d1.mkdir()
        d2.mkdir()
        for i in range(3):
            im = _make_rich_scene(900, 600, 300 + i * 11)
            im.save(d1 / f"img_{i}.png")
            im.resize((450, 300), Image.Resampling.LANCZOS).save(d2 / f"img_{i}.jpg", quality=40)
        uniq = _make_rich_scene(800, 600, 888)
        uniq.save(d2 / "img_0_extra.jpg", quality=85)
        # 故意放同名文件检验不覆盖
        uniq_same = d2 / "img_0.jpg"
        rep = fc.compare_folders([str(d1), str(d2)])

        # 导出三种报告
        html_p = self.root / "report.html"
        md_p = self.root / "report.md"
        csv_p = self.root / "report.csv"
        fc.export_report_html(rep, html_p)
        fc.export_report_markdown(rep, md_p)
        fc.export_report_csv(rep, csv_p)
        self.assertIn("文件夹画质与内容对比报告", html_p.read_text(encoding="utf-8"))
        self.assertIn("评分口径说明", md_p.read_text(encoding="utf-8"))
        self.assertIn("文件夹汇总", csv_p.read_text(encoding="utf-8-sig"))

        # 独有图补全复制不覆盖
        u_recs = rep.unique_by_folder[1]
        self.assertTrue(u_recs)
        copied, errs = fc.copy_unique_images_to_folder(u_recs, d1)
        self.assertEqual((copied, errs), (len(u_recs), []))
        # 再次复制应自动重命名不覆盖
        copied2, errs2 = fc.copy_unique_images_to_folder(u_recs, d1)
        self.assertEqual((copied2, errs2), (len(u_recs), []))
        self.assertTrue(any("_补全1" in p.name for p in d1.iterdir()))

        # 整目录安全隔离与完整还原
        done, derrs, ok = fc.dispose_folders([str(d2)], "quarantine", qroot, lambda _: None)
        self.assertEqual((done, derrs, ok), (1, [], [str(d2)]))
        self.assertTrue((qroot / "manifest.json").exists())
        self.assertFalse(d2.exists())
        restored, rerrs = af.restore_quarantine(qroot, lambda _: None)
        self.assertGreaterEqual(restored, 4)
        self.assertEqual(rerrs, [])
        self.assertTrue(uniq_same.exists())

        # 拒绝操作危险根目录
        done_bad, errs_bad, _ = fc.dispose_folders([str(Path(self.root.anchor))], "delete", None, lambda _: None)
        self.assertEqual(done_bad, 0)
        self.assertTrue(errs_bad)

    def test_compare_feature_cache_isolation_and_dup_excess_and_exports(self):
        d1 = self.root / "dir_cache_A"
        d2 = self.root / "dir_cache_B"
        d1.mkdir()
        d2.mkdir()
        base = _make_rich_scene(960, 640, 612)
        for i in range(4):
            base.save(d1 / f"same_{i}.png")
        base.resize((720, 480), Image.Resampling.LANCZOS).save(d2 / "only_one.jpg", quality=80)

        cache_path = self.root / "isolated_cmp.db"
        with af.Cache(cache_path) as cache:
            rep1 = fc.compare_folders([str(d1), str(d2)], cache=cache)
            # 确认主扫描 hashes 表未被污染
            n_hashes = cache.conn.execute("SELECT COUNT(*) FROM hashes").fetchone()[0]
            n_cf = cache.conn.execute("SELECT COUNT(*) FROM compare_features").fetchone()[0]
            self.assertEqual(n_hashes, 0)
            self.assertEqual(n_cf, 5)
            # 4 张相同图共有 6 对重复，但多余副本数应为 3（连通分量冗余），重合度为 1.0 而非虚高被夹紧前除 1
            self.assertEqual(len(rep1.internal_dups[0]), 6)
            self.assertEqual(fc._count_dup_excess(rep1.internal_dups[0]), 3)
            self.assertAlmostEqual(rep1.overall_overlap, 1.0, places=3)

            # 二次缓存命中结果一致
            rep2 = fc.compare_folders([str(d1), str(d2)], cache=cache)
            self.assertEqual(len(rep1.matched_groups), len(rep2.matched_groups))
            self.assertAlmostEqual(rep1.overall_overlap, rep2.overall_overlap, places=4)
            self.assertEqual(rep1.folders[0].total_score, rep2.folders[0].total_score)

            # Markdown 转义与 CSV 原子导出
            self.assertEqual(fc._md_cell("a|b\nc"), "a\\|b c")
            csv_p = self.root / "atomic.csv"
            fc.export_report_csv(rep2, csv_p)
            raw_bytes = csv_p.read_bytes()
            self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertIn("文件夹汇总", raw_bytes.decode("utf-8-sig"))

    def test_v115_nested_conflict_non_image_empty_disambiguate_preserve_sub_and_protected(self):
        # 1) 父子嵌套与同名目录检测
        parent_d = self.root / "ParentAlbum"
        child_d = parent_d / "SubAlbum"
        other_d = self.root / "OtherAlbum"
        child_d.mkdir(parents=True)
        other_d.mkdir(parents=True)
        self.assertIsNotNone(fc.find_nested_folder_conflict([str(parent_d)], str(child_d)))
        self.assertIsNotNone(fc.find_nested_folder_conflict([str(parent_d)], str(parent_d)))
        self.assertIsNone(fc.find_nested_folder_conflict([str(parent_d)], str(other_d)))

        # 2) 非图片文件检测
        (other_d / "readme.txt").write_text("hello world", encoding="utf-8")
        (other_d / "video.mp4").write_bytes(b"0" * 1024)
        cnt, total_sz = fc.inspect_non_image_files([str(other_d)])
        self.assertEqual(cnt, 2)
        self.assertGreaterEqual(total_sz, 1024)

        # 3) 空目录对比得分严格为 0，且空目录拒绝静默删壳
        empty_a = self.root / "EmptyA"
        empty_b = self.root / "EmptyB"
        empty_a.mkdir()
        empty_b.mkdir()
        _make_rich_scene(640, 480, 701).save(empty_a / "only.png")
        rep_empty = fc.compare_folders([str(empty_a), str(empty_b)])
        s_empty = next(s for s in rep_empty.folders if s.name == "EmptyB")
        self.assertEqual(s_empty.valid_count, 0)
        self.assertEqual(s_empty.total_score, 0.0)
        d_cnt, d_errs, _ = fc.dispose_folders([str(empty_b)], "quarantine", self.root / "q_empty", lambda _: None)
        self.assertEqual(d_cnt, 0)
        self.assertTrue(d_errs)
        self.assertTrue(empty_b.exists())

        # 4) protected_folders 父子防线拦截保留目录或其父/子目录
        d_cnt_p, d_errs_p, _ = fc.dispose_folders(
            [str(child_d)], "delete", None, lambda _: None, protected_folders=[str(parent_d)]
        )
        self.assertEqual(d_cnt_p, 0)
        self.assertTrue(any("受保护" in e or "父子" in e or "保留" in e for e in d_errs_p))
        self.assertTrue(child_d.exists())

        # 5) 同名目录自动附加父目录名消歧 + 独有图按子目录补全 + HTML/MD/CSV 含独有与异常清单
        dup_a = self.root / "SetOne" / "Photos"
        dup_b = self.root / "SetTwo" / "Photos"
        (dup_a / "ch1").mkdir(parents=True)
        (dup_b / "ch2").mkdir(parents=True)
        base = _make_rich_scene(800, 600, 811)
        base.save(dup_a / "ch1" / "01.png")
        base.resize((400, 300), Image.Resampling.LANCZOS).save(dup_b / "ch2" / "01.jpg", quality=50)
        uniq = _make_rich_scene(800, 600, 812)
        uniq.save(dup_b / "ch2" / "bonus.jpg", quality=85)
        rep_dup = fc.compare_folders([str(dup_a), str(dup_b)])
        names = [s.name for s in rep_dup.folders]
        self.assertIn("SetOne/Photos", names)
        self.assertIn("SetTwo/Photos", names)

        u_recs = rep_dup.unique_by_folder[1]
        self.assertEqual(len(u_recs), 1)
        copied, errs = fc.copy_unique_images_to_folder(u_recs, dup_a, preserve_structure=True)
        self.assertEqual((copied, errs), (1, []))
        self.assertTrue((dup_a / "ch2" / "bonus.jpg").exists())

        html_out = self.root / "full_v115.html"
        md_out = self.root / "full_v115.md"
        fc.export_report_html(rep_dup, html_out)
        fc.export_report_markdown(rep_dup, md_out)
        self.assertIn("bonus.jpg", html_out.read_text(encoding="utf-8"))
        self.assertIn("bonus.jpg", md_out.read_text(encoding="utf-8"))

        # 6) V3 定长二进制紧凑特征缓存（含 aligned_sharp、自动清理旧版行与按需高频回写）
        self.assertEqual(fc.COMPARE_FEATURE_VERSION, 3)
        with af.Cache(self.root / "cmp_v3.db") as cache:
            # 预先写入一条旧版本(v2)缓存记录，确认启动对比后自动清理
            cache.put_compare_features_batch([
                (str(dup_a / "legacy_old.jpg"), 123, 1.0, 2, b"legacy_v2_blob"),
            ])
            cache.commit()
            rep_c1 = fc.compare_folders([str(dup_a), str(dup_b)], cache=cache)
            old_rows = cache.conn.execute("SELECT COUNT(*) FROM compare_features WHERE version < ?", (fc.COMPARE_FEATURE_VERSION,)).fetchone()[0]
            self.assertEqual(old_rows, 0)
            raw_blobs = cache.conn.execute("SELECT payload FROM compare_features").fetchall()
            self.assertGreaterEqual(len(raw_blobs), 2)
            # 校验 V3 紧凑二进制魔数头
            self.assertTrue(all(bytes(r[0]).startswith(b"FC3\x00") for r in raw_blobs))
            rep_c2 = fc.compare_folders([str(dup_a), str(dup_b)], cache=cache)
            self.assertEqual(len(rep_c1.matched_groups), len(rep_c2.matched_groups))
            self.assertEqual(rep_c1.folders[0].total_score, rep_c2.folders[0].total_score)

    def test_v116_partial_copy_ok_paths_multilevel_dispose_dup_matched_and_whitelist_cache(self):
        # 1) copy_unique_images_to_folder 通过 ok_paths_out 精确报告成功项（不受盘符冒号误判）
        src_dir = self.root / "src_copy"
        dst_dir = self.root / "dst_copy"
        src_dir.mkdir()
        dst_dir.mkdir()
        p_ok = src_dir / "valid.jpg"
        _make_rich_scene(400, 300, 1234).save(p_ok, quality=85)
        p_miss = src_dir / "missing.jpg"
        recs = [
            fc.ImageRecord(path=str(p_ok), folder_idx=0, rel_path="valid.jpg", name="valid.jpg"),
            fc.ImageRecord(path=str(p_miss), folder_idx=0, rel_path="missing.jpg", name="missing.jpg"),
        ]
        ok_out: list[str] = []
        copied, errs = fc.copy_unique_images_to_folder(recs, dst_dir, ok_paths_out=ok_out)
        self.assertEqual(copied, 1)
        self.assertEqual(len(errs), 1)
        self.assertEqual(ok_out, [str(p_ok)])

        # 2) 多级子目录隔离后彻底清除全部嵌套空壳目录
        nested = self.root / "NestedDispose"
        deep = nested / "a" / "b" / "c"
        deep.mkdir(parents=True)
        _make_rich_scene(320, 240, 222).save(deep / "leaf.jpg", quality=80)
        qdir = self.root / "q_nested"
        done, derrs, ok_dirs = fc.dispose_folders([str(nested)], "quarantine", qdir, lambda _: None)
        self.assertEqual((done, derrs, ok_dirs), (1, [], [str(nested)]))
        self.assertFalse(nested.exists())

        # 3) 内重复图与跨目录匹配交错时，已匹配连通分量的未匹配多余副本不应计入独有非广告页
        da = self.root / "DupMatchA"
        db = self.root / "DupMatchB"
        da.mkdir()
        db.mkdir()
        scene = _make_rich_scene(640, 480, 333)
        scene.save(da / "01_a.png")
        scene.save(da / "02_b.png")  # 与 01_a 完全相同，若 02_b 先匹配，01_a 仍属多余副本
        scene.resize((520, 390), Image.Resampling.LANCZOS).save(db / "only.jpg", quality=82)
        rep_dm = fc.compare_folders([str(da), str(db)])
        sa = next(s for s in rep_dm.folders if s.name == "DupMatchA")
        self.assertEqual(sa.unique_non_ad_count, 0)

        # 4) 白名单文件即使缓存里标记了 qr_hit 也不被标为广告
        rec_wl = fc.ImageRecord(path=str(p_ok), folder_idx=0, rel_path="valid.jpg", name="valid.jpg", width=400, height=300, pixels=120000)
        rec_wl.vec32 = np.zeros((32, 32), dtype=np.float32)
        rec_wl.vec_center = np.zeros((32, 32), dtype=np.float32)
        rec_wl.color_hist = np.zeros(48, dtype=np.float32)
        blob = fc._serialize_record_features(rec_wl, True, True)
        cfg_wl = copy.deepcopy(af.DEFAULT_CONFIG)
        cfg_wl["whitelist_rules"] = [{"pattern": "valid", "label": "白名单"}]
        rec_out = fc.ImageRecord(path=str(p_ok), folder_idx=0, rel_path="valid.jpg", name="valid.jpg")
        ok_deser, qh = fc._deserialize_record_features(blob, rec_out, cfg_wl, fc.CompareOptions(check_ads=True, check_qr_in_ads=True))
        self.assertTrue(ok_deser)
        self.assertTrue(qh)
        self.assertFalse(rec_out.ad_flag)


class FolderCompareDialogUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        import ad_filter_gui as gui
        self.gui = gui
        self.temp = tempfile.TemporaryDirectory(prefix="ad_fc_ui_")
        self.root = Path(self.temp.name)
        self.names = ("CONFIG_PATH", "CACHE_PATH", "LOG_PATH", "HISTORY_PATH")
        self.orig = [getattr(af, n) for n in self.names]
        for n in self.names:
            setattr(af, n, self.root / n.lower())
        self.app = gui.App(copy.deepcopy(af.DEFAULT_CONFIG))
        self.app._quarantine_override = self.root / "isolated"
        self.app._toast = self.app._info = lambda *a, **k: None
        self.app._ask = lambda *a, **k: True

    def tearDown(self):
        self.app.close()
        self.qt.processEvents()
        for n, v in zip(self.names, self.orig):
            setattr(af, n, v)
        self.temp.cleanup()

    def _pump_until(self, cond, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.qt.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_compare_dialog_workflow_and_theme(self):
        from compare_ui import FolderCompareDialog
        d1 = self.root / "版本A_高清"
        d2 = self.root / "版本B_压缩"
        d1.mkdir()
        d2.mkdir()
        for i in range(3):
            im = _make_rich_scene(960, 640, 400 + i * 23)
            im.save(d1 / f"hd_{i}.png")
            im.resize((480, 320), Image.Resampling.LANCZOS).save(d2 / f"cp_{i}.jpg", quality=35)

        dlg = FolderCompareDialog(self.app, initial_dirs=[str(d1), str(d2)])
        try:
            dlg.show()
            dlg.start_compare()
            self.assertTrue(self._pump_until(lambda: dlg._report is not None, timeout=20))
            self.assertEqual(dlg.overview_table.rowCount(), 2)
            self.assertIn("版本A_高清", dlg.lbl_headline.text())
            self.assertTrue(dlg.btn_export_rep.isEnabled())
            # 切换 PK 视图与独有图视图
            dlg.tabs.set_index(1)
            self.assertTrue(self._pump_until(lambda: dlg.pk_canvas.pane_left._pix is not None, timeout=10))
            dlg.pk_canvas.set_zoom(2.0)
            self.assertAlmostEqual(dlg.pk_canvas.zoom, 2.0)
            dlg.tabs.set_index(2)
            # 深浅主题切换不崩溃
            self.app.toggle_theme()
            dlg.refresh_custom_theme()
            self.qt.processEvents()
            # 增删目录自动清理过期报告
            d3 = self.root / "版本C_新增"
            d3.mkdir()
            dlg.add_folders([str(d3)])
            self.assertIsNone(dlg._report)
            self.assertEqual(dlg.overview_table.rowCount(), 0)
            self.assertFalse(dlg.btn_export_rep.isEnabled())
            # 过期代次消息被丢弃，不会污染当前视图
            dlg._run_gen = 5
            dlg._event_q.put(("error", (4, "stale error")))
            dlg._poll_events()
            self.qt.processEvents()
            self.assertFalse(dlg._running)
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_sync_canvas_lru_cache_and_anchor_zoom(self):
        from compare_ui import SyncCompareCanvas
        p1 = self.root / "lru_1.png"
        p2 = self.root / "lru_2.png"
        _make_rich_scene(640, 480, 11).save(p1)
        _make_rich_scene(640, 480, 22).save(p2)
        canvas = SyncCompareCanvas()
        try:
            canvas.resize(900, 460)
            canvas.show()
            canvas.load_pair(str(p1), str(p2))
            self.assertTrue(self._pump_until(lambda: canvas.pane_left._pix is not None and canvas.pane_right._pix is not None, timeout=10))
            self.assertIn(str(p1), canvas._pix_cache)
            self.assertIn(str(p2), canvas._pix_cache)
            # 再次加载直接命中 LRU 缓存，无需等待加载中状态
            canvas.load_pair(str(p1), str(p2))
            self.assertFalse(canvas.pane_left._loading)
            self.assertFalse(canvas.pane_right._loading)
            canvas.set_zoom(3.0)
            cx, cy = canvas.pane_left._clamp_center(0.0, 0.0, 3.0)
            self.assertGreater(cx, 0.0)
            self.assertLess(cx, 0.5)
            # 加载后空闲时自动停表，不空转 CPU
            self.assertTrue(self._pump_until(lambda: not canvas._poll.isActive(), timeout=5))
        finally:
            canvas.stop()
            canvas.close()
            canvas.deleteLater()

    def test_v115_dialog_reject_cleanup_swap_keep_zoom_and_nested_guard(self):
        from compare_ui import FolderCompareDialog
        d_parent = self.root / "NestedParent"
        d_child = d_parent / "NestedChild"
        d_peer = self.root / "PeerAlbum"
        d_child.mkdir(parents=True)
        d_peer.mkdir(parents=True)
        for i in range(2):
            im = _make_rich_scene(720, 480, 910 + i * 7)
            im.save(d_parent / f"p_{i}.png")
            im.resize((360, 240), Image.Resampling.LANCZOS).save(d_peer / f"p_{i}.jpg", quality=45)
        # 在 d_parent 中放一对内重复图验证 PK 画布跳转
        _make_rich_scene(720, 480, 950).save(d_parent / "dup_1.png")
        _make_rich_scene(720, 480, 950).save(d_parent / "dup_2.png")

        dlg = FolderCompareDialog(self.app, initial_dirs=[str(d_parent)])
        try:
            # 1) 不使用外层双滚动条
            self.assertFalse(getattr(dlg, "use_outer_scroll", True))
            # 2) 添加父子嵌套目录被拦截
            dlg.add_folders([str(d_child)])
            self.assertEqual(len(dlg._folders), 1)
            # 3) 添加正常同级目录并对比
            dlg.add_folders([str(d_peer)])
            self.assertEqual(len(dlg._folders), 2)
            dlg.show()
            dlg.start_compare()
            self.assertTrue(self._pump_until(lambda: dlg._report is not None, timeout=20))
            # 4) 保持缩放与左右互换
            dlg.tabs.set_index(1)
            self.assertTrue(self._pump_until(lambda: dlg.pk_canvas.pane_left._pix is not None, timeout=10))
            dlg.pk_canvas.cb_keep_zoom.setChecked(True)
            dlg.pk_canvas.set_zoom(2.5)
            old_l, old_r = dlg.pk_canvas.cb_left.currentIndex(), dlg.pk_canvas.cb_right.currentIndex()
            dlg.pk_canvas.btn_swap.click()
            self.qt.processEvents()
            self.assertEqual((dlg.pk_canvas.cb_left.currentIndex(), dlg.pk_canvas.cb_right.currentIndex()), (old_r, old_l))
            self.assertAlmostEqual(dlg.pk_canvas.zoom, 2.5)
            # 5) 独有/内重复页签：校验按文件夹筛选 userData 真正生效 + 双击内重复图跳转 PK 并支持互换
            dlg.tabs.set_index(2)
            dlg.cb_uniq_kind.setCurrentIndex(2)
            self.qt.processEvents()
            self.assertGreaterEqual(dlg.unique_table.rowCount(), 1)
            # 筛选到没有内重复图的目录 PeerAlbum（索引 2）应变为 0 行
            peer_pos = dlg.cb_uniq_folder.findData(1)
            self.assertGreater(peer_pos, 0)
            dlg.cb_uniq_folder.setCurrentIndex(peer_pos)
            self.qt.processEvents()
            self.assertEqual(dlg.unique_table.rowCount(), 0)
            dlg.cb_uniq_folder.setCurrentIndex(0)
            self.qt.processEvents()
            self.assertGreaterEqual(dlg.unique_table.rowCount(), 1)
            dlg._open_unique_item(0, 0)
            self.qt.processEvents()
            self.assertEqual(dlg.stack.currentIndex(), 1)
            self.assertIn("内重复", dlg.pk_canvas.pane_left._title)
            dup_left_path, dup_right_path = dlg.pk_canvas._left_path, dlg.pk_canvas._right_path
            dlg.pk_canvas.btn_swap.click()
            self.qt.processEvents()
            self.assertEqual((dlg.pk_canvas._left_path, dlg.pk_canvas._right_path), (dup_right_path, dup_left_path))
            # 6) reject() 自动清理画布线程与轮询表
            dlg.reject()
            self.qt.processEvents()
            self.assertTrue(dlg.pk_canvas._stopped)
            self.assertFalse(dlg._poll_timer.isActive())
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_v116_mixed_aspect_pan_and_three_folder_pk_slot_switch(self):
        from compare_ui import SyncCompareCanvas, FolderCompareDialog
        # 1) 异画幅（极横图 vs 极竖图）放大时 _clamp_unified 不双轴锁死，允许平移查看两侧内容
        p_wide = self.root / "wide.png"
        p_tall = self.root / "tall.png"
        _make_rich_scene(960, 240, 51).save(p_wide)
        _make_rich_scene(240, 960, 52).save(p_tall)
        canvas = SyncCompareCanvas()
        try:
            canvas.resize(900, 460)
            canvas.show()
            canvas.load_pair(str(p_wide), str(p_tall))
            self.assertTrue(self._pump_until(lambda: canvas.pane_left._pix is not None and canvas.pane_right._pix is not None, timeout=10))
            canvas.set_zoom(3.0)
            cx_min, cy_min = canvas._clamp_unified(0.0, 0.0, 3.0)
            cx_max, cy_max = canvas._clamp_unified(1.0, 1.0, 3.0)
            self.assertLess(cx_min, 0.45)
            self.assertGreater(cx_max, 0.55)
            self.assertLess(cy_min, 0.45)
            self.assertGreater(cy_max, 0.55)
        finally:
            canvas.stop()
            canvas.close()
            canvas.deleteLater()

        # 2) 3 文件夹对比中把左槽切到右槽已选文件夹时自动补位不撞车
        dirs = []
        for idx, name in enumerate(("三目录A", "三目录B", "三目录C")):
            d = self.root / name
            d.mkdir()
            dirs.append(d)
        im = _make_rich_scene(800, 600, 615)
        im.save(dirs[0] / "p1.png")
        im.resize((600, 450), Image.Resampling.LANCZOS).save(dirs[1] / "p1.jpg", quality=75)
        im.resize((400, 300), Image.Resampling.LANCZOS).save(dirs[2] / "p1.jpg", quality=50)
        dlg = FolderCompareDialog(self.app, initial_dirs=[str(d) for d in dirs])
        try:
            dlg.show()
            dlg.start_compare()
            self.assertTrue(self._pump_until(lambda: dlg._report is not None, timeout=20))
            dlg.tabs.set_index(1)
            self.qt.processEvents()
            r_idx = dlg.pk_canvas.cb_right.currentIndex()
            dlg.pk_canvas.cb_left.setCurrentIndex(r_idx)
            self.qt.processEvents()
            self.assertNotEqual(dlg.pk_canvas.cb_left.currentIndex(), dlg.pk_canvas.cb_right.currentIndex())
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_v117_single_max_button_keep_zoom_center_theme_refresh_and_fast_sample(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtCore import QEvent
        from compare_ui import FolderCompareDialog
        import folder_compare as fc

        # 1) 轻提取模式（_light_only）序列化往返与升级补全完整缓存
        d_a = self.root / "v117_A"
        d_b = self.root / "v117_B"
        d_a.mkdir()
        d_b.mkdir()
        p_a = d_a / "scene_01.png"
        p_b = d_b / "scene_01.jpg"
        p_extra = d_a / "scene_02.png"
        _make_rich_scene(900, 680, 701).save(p_a)
        _make_rich_scene(900, 680, 701).save(p_b, quality=72)
        _make_rich_scene(900, 680, 702).save(p_extra)

        rec_light, _, raw_light = fc._extract_image_record_ex(p_a, 0, d_a, self.app.cfg, fc.CompareOptions(quality_mode="fast_sample"), light_only=True)
        self.assertTrue(rec_light._light_only)
        self.assertIsNotNone(raw_light)
        rec_back = fc.ImageRecord(path=str(p_a), folder_idx=0, rel_path="scene_01.png", name="scene_01.png", file_size=p_a.stat().st_size)
        ok_l, _ = fc._deserialize_record_features(raw_light, rec_back, self.app.cfg, fc.CompareOptions(quality_mode="fast_sample"), allow_light=True)
        self.assertTrue(ok_l)
        self.assertTrue(rec_back._light_only)
        # full 模式下遇到 light_only 缓存应拒绝命中，强制重算完整画质
        rec_full = fc.ImageRecord(path=str(p_a), folder_idx=0, rel_path="scene_01.png", name="scene_01.png", file_size=p_a.stat().st_size)
        ok_f, _ = fc._deserialize_record_features(raw_light, rec_full, self.app.cfg, fc.CompareOptions(quality_mode="full"), allow_light=False)
        self.assertFalse(ok_f)
        fc._hydrate_light_record_quality(rec_back)
        self.assertFalse(rec_back._light_only)
        self.assertGreater(rec_back.hf_residual, 0.0)

        # 2) 对比弹窗：无重复最大化按钮、刷新主题不自锁、保持缩放切图不归零且 Esc 优先复位缩放
        dlg = FolderCompareDialog(self.app, initial_dirs=[str(d_a), str(d_b)])
        try:
            dlg.show()
            max_btns = [w for w in dlg._header_frame.findChildren(type(dlg.maxButton)) if w.objectName() == "dialogMax"]
            self.assertEqual(len(max_btns), 1)
            dlg.start_compare()
            self.assertTrue(self._pump_until(lambda: dlg._report is not None, timeout=20))
            # 主题刷新不应被 _in_theme_refresh 自锁跳过
            dlg._in_theme_refresh = False
            dlg.refresh_custom_theme()
            self.assertFalse(dlg._in_theme_refresh)
            # PK 页保持缩放切未缓存图保留归一化视口中心，且 Esc 先复原缩放不关窗
            dlg.tabs.set_index(1)
            self.assertTrue(self._pump_until(lambda: dlg.pk_canvas.pane_left._pix is not None, timeout=10))
            dlg.pk_canvas.cb_keep_zoom.setChecked(True)
            dlg.pk_canvas.set_zoom(4.0)
            dlg.pk_canvas.center_norm = (0.32, 0.68)
            dlg.pk_canvas.load_pair(str(p_extra), str(p_b))
            self.assertAlmostEqual(dlg.pk_canvas.zoom, 4.0, places=2)
            self.assertLess(dlg.pk_canvas.center_norm[0], 0.42)
            self.assertGreater(dlg.pk_canvas.center_norm[1], 0.58)
            # 放大态按 Esc 复位至 1.0x 而弹窗仍保持打开
            dlg._on_escape()
            self.assertAlmostEqual(dlg.pk_canvas.zoom, 1.0, places=2)
            self.assertTrue(dlg.isVisible())
        finally:
            dlg.close()
            dlg.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
