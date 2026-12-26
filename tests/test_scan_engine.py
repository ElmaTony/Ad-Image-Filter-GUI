# -*- coding: utf-8 -*-
"""扫描调度、OCR 复用与文件恢复回归；所有文件写入均在临时隔离目录。"""
import copy
import json
import queue
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw
import ad_filter as af


class ScanEngineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='ad_engine_regression_')
        self.root = Path(self.temporary.name)
        self.cache = af.Cache(self.root / 'cache.db')
        self.cfg = copy.deepcopy(af.DEFAULT_CONFIG)
        self.cfg['workers'] = 2
        self.enable = dict(filename=True, shape=False, qr=False, ocr=False)
        self.out = queue.Queue()
        self.cancel, self.pause = threading.Event(), threading.Event()

    def tearDown(self):
        self.cancel.set()
        self.pause.clear()
        self.cache.conn.close()
        self.temporary.cleanup()

    def files(self, count=4):
        paths = []
        for index in range(count):
            path = self.root / f'image_{index}.png'
            image = Image.new('RGB', (900, 650), '#404050')
            ImageDraw.Draw(image).text((40, 40), 'ABC', fill='white')
            ImageDraw.Draw(image).rectangle((100, 100, 500, 350), fill='#807060')
            image.save(path)
            paths.append(path)
        return paths

    def worker(self):
        af.scan_worker([str(self.root)], self.cfg, self.enable, self.cache,
                       self.out, self.cancel, self.pause)

    def test_unsigned_hash_roundtrip_and_threshold_does_not_clear_results(self):
        for index, value in enumerate((0, 1 << 63, (1 << 64) - 1)):
            self.cache.put_hash(str(index), 123, 1.0, value)
            self.assertEqual(self.cache.get_hash(str(index), 123, 1.0), value)
        self.cache.check_config_version(self.cfg)
        self.cache.put('one', 1, 1, 'ad', 99, [], '')
        self.cfg['phash']['threshold'] = 10
        self.assertTrue(self.cache.check_config_version(self.cfg))
        self.assertEqual(self.cache.get('one', 1, 1)['verdict'], 'ad')
        self.cfg['ocr']['score_high'] += 1
        self.assertFalse(self.cache.check_config_version(self.cfg))
        self.assertIsNone(self.cache.get('one', 1, 1))

    def test_small_image_reuses_inference_but_deduplicates_accumulated_text(self):
        path = self.files(1)[0]
        self.enable['ocr'] = True
        self.cfg['ocr']['bright_thresholds'] = []
        with patch.object(af, '_ocr_ndarray', return_value=['频道']) as inference:
            result = af.analyze_file(path, self.cfg, self.cache, self.enable)
        self.assertEqual(inference.call_count, 1)
        self.assertEqual(result['verdict'], 'suspect')
        self.assertEqual(result['ocr_text'], '频道')
        self.assertEqual(result['score'], 1)

    def test_inference_failure_is_visible_and_never_cached_as_clean(self):
        path = self.files(1)[0]
        self.enable['ocr'] = True
        with patch.object(af, '_ocr_ndarray', side_effect=RuntimeError('test inference error')):
            result = af.analyze_file(path, self.cfg, self.cache, self.enable)
        self.assertEqual(result['verdict'], 'error')
        self.assertEqual(result['reasons'][-1]['type'], 'error')
        with patch.object(af, '_ocr_ndarray', return_value=[]) as retry:
            result = af.analyze_file(path, self.cfg, self.cache, self.enable)
        self.assertTrue(retry.called)
        self.assertEqual(result['verdict'], 'clean')

    def test_ocr_thread_facades_share_sessions_without_shared_preprocessor(self):
        import types
        prototype = types.SimpleNamespace(text_det=types.SimpleNamespace(preprocess_op=None, infer=object()))
        barrier = threading.Barrier(2)
        def inspect(index):
            engine = af.get_ocr()
            engine.text_det.preprocess_op = index
            barrier.wait(timeout=3)
            return engine.text_det.preprocess_op, engine.text_det.infer
        with patch.object(af, '_OCR_SINGLETON', prototype):
            with ThreadPoolExecutor(2) as pool:
                values = list(pool.map(inspect, (1, 2)))
        self.assertEqual([v[0] for v in values], [1, 2])
        self.assertTrue(all(v[1] is prototype.text_det.infer for v in values))

    def test_slow_first_image_does_not_block_refilling_other_worker(self):
        paths = self.files(3)
        first_started, third_started, release = (threading.Event() for _ in range(3))
        def analyze(path, *_):
            if path == paths[0]:
                first_started.set()
                release.wait(3)
            if path == paths[2]:
                third_started.set()
            return dict(path=str(path), verdict='clean', score=0, reasons=[], ocr_text='')
        with patch.object(af, 'gather_images', return_value=paths), patch.object(af, 'analyze_file', side_effect=analyze):
            worker = threading.Thread(target=self.worker)
            worker.start()
            try:
                self.assertTrue(first_started.wait(2))
                self.assertTrue(third_started.wait(2), 'free worker waited for the slow image')
            finally:
                release.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(sum(k == 'item' for k, _ in self.out.queue), 3)

    def test_cancel_waits_for_running_jobs_before_sending_terminal_event(self):
        paths = self.files(4)
        started, release = threading.Event(), threading.Event()
        def analyze(path, *_):
            started.set()
            release.wait(3)
            return dict(path=str(path), verdict='clean', score=0, reasons=[], ocr_text='')
        with patch.object(af, 'gather_images', return_value=paths), patch.object(af, 'analyze_file', side_effect=analyze):
            worker = threading.Thread(target=self.worker)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                self.cancel.set()
                time.sleep(.1)
                self.assertTrue(worker.is_alive())
                self.assertFalse(any(k == 'cancelled' for k, _ in self.out.queue))
            finally:
                release.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(list(self.out.queue)[-1][0], 'cancelled')
        self.assertFalse(any(k == 'done' for k, _ in self.out.queue))
        count = self.out.qsize()
        time.sleep(.1)
        self.assertEqual(self.out.qsize(), count)

    def test_pause_stops_submitting_new_jobs(self):
        paths = self.files(4)
        started = []
        release = threading.Event()
        def analyze(path, *_):
            started.append(path)
            self.pause.set()
            release.wait(3)
            return dict(path=str(path), verdict='clean', score=0, reasons=[], ocr_text='')
        with patch.object(af, 'gather_images', return_value=paths), patch.object(af, 'analyze_file', side_effect=analyze):
            worker = threading.Thread(target=self.worker)
            worker.start()
            try:
                self.assertTrue(self.pause.wait(2))
                release.set()
                time.sleep(.15)
                self.assertLessEqual(len(started), 2)
                self.pause.clear()
                # Following jobs also pause themselves: cancel and drain cleanly.
                self.cancel.set()
            finally:
                self.pause.clear()
                release.set()
                self.cancel.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())

    def test_initialization_failure_finishes_with_error(self):
        self.files(1)
        self.enable['ocr'] = True
        with patch.object(af, 'get_ocr', side_effect=RuntimeError('missing model')):
            self.worker()
        self.assertEqual(list(self.out.queue)[-1], ('scan_error', 'missing model'))

    def test_quarantine_and_restore_name_collisions_never_overwrite(self):
        photos, quarantine = self.root / 'photos', self.root / 'isolated'
        photos.mkdir()
        path = photos / 'same.jpg'
        payloads = []
        for index in range(4):
            payload = f'image {index}'.encode()
            path.write_bytes(payload)
            payloads.append(payload)
            moved, errors, _ = af.apply_quarantine([dict(path=str(path))], [str(photos)], quarantine, lambda _: None)
            self.assertEqual((moved, errors), (1, []))
        entries = af.list_quarantine(quarantine)
        self.assertEqual(len({item['dst'] for item in entries}), 4)
        self.assertEqual({Path(item['dst']).read_bytes() for item in entries}, set(payloads))
        path.write_bytes(b'existing original')
        restored, errors = af.restore_quarantine(quarantine, lambda _: None)
        self.assertEqual((restored, errors), (4, []))
        self.assertEqual(path.read_bytes(), b'existing original')
        self.assertEqual({p.read_bytes() for p in photos.iterdir()}, set(payloads + [b'existing original']))

    def test_corrupt_manifest_preserves_source_and_manifest(self):
        path = self.files(1)[0]
        quarantine = self.root / 'isolated'
        quarantine.mkdir()
        manifest = quarantine / 'manifest.json'
        for content in ('{broken', '{"items":null}', '{"items":[{}]}'):
            manifest.write_text(content, encoding='utf-8')
            moved, errors, paths = af.apply_quarantine([dict(path=str(path))], [str(self.root)], quarantine, lambda _: None)
            self.assertEqual((moved, paths), (0, []))
            self.assertTrue(errors)
            self.assertTrue(path.exists())
            self.assertEqual(manifest.read_text(encoding='utf-8'), content)

    def test_manifest_write_failure_rolls_back_quarantine_move(self):
        path = self.files(1)[0]
        original = path.read_bytes()
        quarantine = self.root / 'isolated'
        with patch.object(af, '_write_json_atomic', side_effect=OSError('test disk full')):
            moved, errors, paths = af.apply_quarantine([dict(path=str(path))], [str(self.root)], quarantine, lambda _: None)
        self.assertEqual((moved, paths), (0, []))
        self.assertTrue(errors)
        self.assertEqual(path.read_bytes(), original)

    def test_quarantine_lock_reentrant_fixed_size_and_readonly_list(self):
        missing = self.root / 'never-created'
        self.assertEqual(af.list_quarantine(missing), [])
        self.assertFalse(missing.exists())

        qdir = self.root / 'locked-q'
        for _ in range(5):
            with af.quarantine_lock(qdir, timeout=1):
                # 同线程嵌套重入不应自死锁
                with af.quarantine_lock(qdir, timeout=0.2):
                    pass
        lock_file = qdir / '.ad-filter.lock'
        self.assertTrue(lock_file.exists())
        self.assertEqual(lock_file.stat().st_size, 1)

    def test_drive_root_path_matching_and_default_quarantine_skip(self):
        self.assertEqual(af._norm_root('D:\\'), 'D:\\')
        self.assertTrue(af._path_is_within('d:\\Album\\pic.jpg', 'D:\\'))
        self.assertFalse(af._path_is_within('D:\\ab\\pic.jpg', 'D:\\a'))
        self.assertEqual(af._root_of('d:\\Album\\pic.jpg', ['D:\\', 'D:\\Album']), 'D:\\Album')
        self.assertEqual(af._root_of('d:\\top.jpg', ['D:\\']), 'D:\\')

        default_q = self.root / af.QUARANTINE_NAME
        default_q.mkdir()
        Image.new('RGB', (400, 300), (80, 90, 100)).save(default_q / 'inside.jpg')
        self.assertEqual(af.gather_images([str(default_q)], copy.deepcopy(af.DEFAULT_CONFIG)), [])

    def test_blank_long_banner_retains_shape_suspect_with_qr_ocr_enabled(self):
        strip_img = self.root / 'plain_strip.png'
        Image.new('RGB', (1600, 80), (240, 240, 240)).save(strip_img)
        cfg = copy.deepcopy(af.DEFAULT_CONFIG)
        with af.Cache(self.root / 'blank.db') as cache:
            cache.check_config_version(cfg, {'filename': True, 'shape': True, 'qr': True, 'ocr': True})
            result = af.analyze_file(strip_img, cfg, cache, {'filename': True, 'shape': True, 'qr': True, 'ocr': True})
        self.assertEqual(result['verdict'], 'suspect')
        self.assertEqual(result['score'], 30)

    def test_load_display_image_tolerates_corrupt_exif(self):
        photo = self.root / 'bad_exif.jpg'
        Image.new('RGB', (120, 80), (60, 120, 180)).save(photo)
        with patch.object(Image.Image, 'getexif', side_effect=OSError('corrupt exif')):
            image, original = af.load_display_image(photo, max_dim=100)
        self.assertEqual(original, (120, 80))
        self.assertLessEqual(max(image.size), 100)

    def test_normalize_config_rejects_bad_regex_and_invalid_quarantine_paths(self):
        with self.assertRaises(Exception):
            af.normalize_config({'filename_rules': [{'pattern': '([bad', 'label': 'x'}]})
        with self.assertRaises(ValueError):
            af.normalize_config({'quarantine_dir': 'relative/path'})
        with self.assertRaises(ValueError):
            af.normalize_config({'quarantine_dir': 'C:\\bad\x00dir'})

    def test_recycle_delete_cluster_dedup_and_history_keep_zero(self):
        import types
        a = self.root / 'del_a.jpg'
        b = self.root / 'rec_b.jpg'
        Image.new('RGB', (400, 300), (10, 20, 30)).save(a)
        Image.new('RGB', (400, 300), (40, 50, 60)).save(b)
        missing = self.root / 'missing.jpg'

        trashed = []
        fake_mod = types.SimpleNamespace(send2trash=lambda p: trashed.append(p))
        with patch.dict(sys.modules, {'send2trash': fake_mod}):
            moved, errors, ok = af.apply_recycle([{'path': str(b)}], lambda _: None)
        self.assertEqual((moved, errors, ok), (1, [], [str(b)]))
        self.assertEqual(trashed, [str(b)])

        moved, errors, ok = af.apply_delete([{'path': str(a)}, {'path': str(missing)}], lambda _: None)
        self.assertEqual((moved, ok), (1, [str(a)]))
        self.assertEqual(len(errors), 1)
        self.assertFalse(a.exists())

        # 重复路径不应自成相似组
        self.assertEqual(af.cluster_similar([str(b), str(b)], threshold=6), [])

        orig_hist = af.HISTORY_PATH
        try:
            af.HISTORY_PATH = self.root / 'hist.json'
            af.append_history({'total': 1}, keep=10)
            self.assertEqual(len(af.load_history()), 1)
            af.append_history({'total': 2}, keep=0)
            self.assertEqual(af.load_history(), [])
        finally:
            af.HISTORY_PATH = orig_hist

    def test_bright_stroke_mask_and_dilate_match_pillow_reference(self):
        import numpy as np
        from PIL import ImageFilter
        rng = np.random.default_rng(2026)
        arr = rng.integers(0, 256, size=(120, 160, 3), dtype=np.uint8)
        arr[10:25, 20:80] = 245  # 高亮低饱和笔画块，确保超过 0.05% 门控
        reg = Image.fromarray(arr)
        hsv = np.asarray(reg.convert('HSV'))
        for thr in (200, 170, 0):
            ref_mask = (hsv[:, :, 2] >= thr) & (hsv[:, :, 1] <= 70)
            fast_mask, _, _ = af._bright_stroke_mask(arr, thr)
            self.assertIsNotNone(fast_mask)
            self.assertTrue(np.array_equal(ref_mask, fast_mask))
            ref_img = Image.fromarray(np.where(ref_mask, 0, 255).astype('uint8')).convert('RGB').filter(ImageFilter.MaxFilter(3))
            fast_img = af._bright_from_mask(fast_mask).convert('RGB')
            self.assertTrue(np.array_equal(np.asarray(ref_img), np.asarray(fast_img)))
        # 全暗图：低于 0.05% 门控直接返回 None
        dark = np.zeros((100, 100, 3), dtype=np.uint8)
        mask_none, _, _ = af._bright_stroke_mask(dark, 200)
        self.assertIsNone(mask_none)

    def test_single_open_preserves_error_labels_and_skips_decode_on_small_shape(self):
        bad = self.root / 'corrupt.jpg'
        bad.write_bytes(b'not an image')
        r_shape = af.analyze_file(bad, self.cfg, self.cache, dict(filename=False, shape=True, qr=True, ocr=False))
        self.assertEqual(r_shape['verdict'], 'error')
        self.assertTrue(r_shape['reasons'][0]['label'].startswith('读取失败'))
        r_decode = af.analyze_file(bad, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))
        self.assertEqual(r_decode['verdict'], 'error')
        self.assertTrue(r_decode['reasons'][0]['label'].startswith('解码失败'))

        tiny = self.root / 'tiny.png'
        Image.new('RGB', (120, 120), (80, 90, 100)).save(tiny)
        with patch.object(af, 'decode_qr_texts', side_effect=AssertionError('should not decode pixels')):
            r_tiny = af.analyze_file(tiny, self.cfg, self.cache, dict(filename=False, shape=True, qr=True, ocr=False))
        self.assertEqual((r_tiny['verdict'], r_tiny['score']), ('suspect', 20))

    def test_batch_hash_cache_and_parallel_cluster_similar_equivalence(self):
        imgs = []
        base = Image.new('RGB', (480, 360), (40, 80, 120))
        ImageDraw.Draw(base).rectangle((60, 60, 300, 240), fill=(230, 180, 70))
        for i in range(6):
            p = self.root / f'sim_{i}.png'
            if i < 4:
                base.save(p)
            else:
                Image.new('RGB', (480, 360), (i * 30, 200 - i * 20, 90)).save(p)
            imgs.append(str(p))
        ref_groups = af.cluster_similar(imgs, threshold=6, cache=None)
        cached_groups_1 = af.cluster_similar(imgs, threshold=6, cache=self.cache)
        cached_groups_2 = af.cluster_similar(imgs, threshold=6, cache=self.cache)
        self.assertEqual(ref_groups, cached_groups_1)
        self.assertEqual(ref_groups, cached_groups_2)
        self.cache.put_hashes_batch([('high_bit', 10, 2.0, (1 << 64) - 3)])
        self.cache.commit()
        self.assertEqual(self.cache.get_hashes_batch([('high_bit', 10, 2.0)]), {'high_bit': (1 << 64) - 3})

    def test_cache_stat_tuple_and_nested_or_stale_roots_in_quarantine(self):
        # 缓存读取直接附带 _stat，且空 reasons 走快速分支不破坏返回结构
        self.cache.put('clean_one', 4096, 1234.5, 'clean', 0, [], '')
        self.cache.put('hit_one', 8192, 5678.0, 'ad', 95, [{'type': 'qr', 'label': '二维码'}], 'wx')
        self.cache.commit()
        got = self.cache.get('clean_one', 4096, 1234.5)
        self.assertEqual((got['reasons'], got['_stat']), ([], (4096, 1234.5)))
        batch = self.cache.get_batch([('clean_one', 4096, 1234.5), ('hit_one', 8192, 5678.0)])
        self.assertEqual(batch['clean_one']['_stat'], (4096, 1234.5))
        self.assertEqual(batch['hit_one']['_stat'], (8192, 5678.0))
        self.assertEqual(batch['hit_one']['reasons'][0]['type'], 'qr')

        # 嵌套目录（外层盘/父目录在前，子目录在后）应匹配最具体的子目录名；且失效盘符不中断隔离
        outer = self.root / 'outer'
        inner = outer / 'album_sub'
        inner.mkdir(parents=True)
        pic = inner / 'ad_pic.jpg'
        pic.write_bytes(b'nested-image')
        qdir = self.root / 'quarantine_nested'
        stale_root = 'Z:\\__definitely_unmounted__\\ghost\x00bad'
        moved, errors, ok = af.apply_quarantine(
            [dict(path=str(pic))],
            [stale_root, str(outer), str(inner)],
            qdir,
            lambda _: None,
        )
        self.assertEqual((moved, errors, ok), (1, [], [str(pic)]))
        entries = af.list_quarantine(qdir)
        self.assertEqual(len(entries), 1)
        dst_rel = Path(entries[0]['dst']).relative_to(qdir)
        self.assertEqual(dst_rel.parts[0], 'album_sub')

    def test_transparent_qr_16bit_image_case_cache_readonly_ops_and_log_cap(self):
        import stat
        import numpy as np
        import qrcode

        # 1) 透明背景黑色二维码 PNG：旧版直接 convert('RGB') 会变全黑漏检
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data('https://t.me/transparent_qr_demo')
        qr.make(fit=True)
        qr_mask = np.asarray(qr.make_image(fill_color='black', back_color='white').convert('L'))
        h, w = qr_mask.shape
        rgba = np.zeros((max(360, h + 40), max(360, w + 40), 4), dtype=np.uint8)
        # 黑色模块 Alpha=255，背景完全透明 (0,0,0,0)
        dark_mod = qr_mask < 128
        ys, xs = np.where(dark_mod)
        rgba[ys + 20, xs + 20] = (0, 0, 0, 255)
        trans_qr_path = self.root / 'transparent_qr.png'
        Image.fromarray(rgba).save(trans_qr_path)
        res_qr = af.analyze_file(trans_qr_path, self.cfg, self.cache,
                                 dict(filename=False, shape=True, qr=True, ocr=False))
        self.assertEqual(res_qr['verdict'], 'ad')

        # 2) 16-bit 灰度 PNG（I;16）：线性映射保留层次，不会截断成纯白空图
        arr16 = np.full((320, 320), 12000, dtype=np.uint16)
        arr16[80:200, 60:260] = 56000
        p16 = self.root / 'gray16.png'
        Image.fromarray(arr16).save(p16)
        rgb16 = af.load_pixel_image(p16, 800)
        self.assertFalse(af.is_blank_image(rgb16))

        # 3) Windows 大小写路径缓存命中
        up_path = 'D:\\MixedCase\\Album\\Pic01.JPG'
        lo_path = up_path.lower()
        self.cache.check_config_version(self.cfg, self.enable)
        self.cache.put(up_path, 2048, 99.5, 'ad', 99, [{'type': 'filename', 'label': '渠道'}], '')
        self.cache.put_hash(up_path, 2048, 99.5, 0x123456789ABCDEF0)
        self.cache.commit()
        if af.os.name == 'nt':
            self.assertEqual(self.cache.get(lo_path, 2048, 99.5)['verdict'], 'ad')
            self.assertIn(lo_path, self.cache.get_batch([(lo_path, 2048, 99.5)]))
            self.assertEqual(self.cache.get_hash(lo_path, 2048, 99.5), 0x123456789ABCDEF0)
            self.assertIn(lo_path, self.cache.get_hashes_batch([(lo_path, 2048, 99.5)]))

        # 4) 只读属性图片：隔离、还原、隔离区删除与直接删除均不抛 PermissionError
        ro_a = self.root / 'readonly_q.jpg'
        ro_b = self.root / 'readonly_del.jpg'
        ro_a.write_bytes(b'readonly-quarantine')
        ro_b.write_bytes(b'readonly-delete')
        af.os.chmod(ro_a, stat.S_IREAD)
        af.os.chmod(ro_b, stat.S_IREAD)
        qdir = self.root / 'ro_isolated'
        moved, errors, _ = af.apply_quarantine([{'path': str(ro_a)}], [str(self.root)], qdir, lambda _: None)
        self.assertEqual((moved, errors), (1, []))
        restored, r_err = af.restore_quarantine(qdir, lambda _: None)
        self.assertEqual((restored, r_err), (1, []))
        self.assertTrue(ro_a.exists())
        del_n, d_err, _ = af.apply_delete([{'path': str(ro_b)}], lambda _: None)
        self.assertEqual((del_n, d_err), (1, []))
        self.assertFalse(ro_b.exists())

        # 5) 日志文件超过上限自动滚动截断且保持逐行有效 JSON
        log_file = self.root / 'bounded.jsonl'
        with patch.object(af, 'LOG_PATH', log_file), \
                patch.object(af, '_LOG_MAX_BYTES', 600), \
                patch.object(af, '_LOG_KEEP_BYTES', 260):
            for idx in range(20):
                af.log_jsonl({'action': 'test', 'idx': idx, 'pad': 'x' * 30})
        self.assertLessEqual(log_file.stat().st_size, 750)
        lines = log_file.read_text(encoding='utf-8').splitlines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[-1])['idx'], 19)

    def test_tall_comic_strip_animated_gif_and_naked_domain_qr(self):
        import qrcode
        # 1) 竖长图（900x12000）底部附带二维码，缩放整图后若不抽首尾必漏检，首尾高清保护应命中
        tall = Image.new('RGB', (900, 12000), 'white')
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data('www.example.com/join')
        qr.make(fit=True)
        qimg = qr.make_image(fill_color='black', back_color='white').convert('RGB').resize((300, 300))
        tall.paste(qimg, (300, 11600))
        tall_path = self.root / 'tall_comic.png'
        tall.save(tall_path)
        res_tall = af.analyze_file(tall_path, self.cfg, self.cache, dict(filename=False, shape=True, qr=True, ocr=False))
        self.assertEqual(res_tall['verdict'], 'ad')

        # 2) 多帧 GIF：首帧全黑、末帧藏有推广二维码
        f0 = Image.new('RGB', (400, 400), (0, 0, 0))
        f1 = Image.new('RGB', (400, 400), (255, 255, 255))
        f1.paste(qimg.resize((260, 260)), (70, 70))
        gif_path = self.root / 'anim_ad.gif'
        f0.save(gif_path, save_all=True, append_images=[f1], duration=100, loop=0)
        res_gif = af.analyze_file(gif_path, self.cfg, self.cache, dict(filename=False, shape=True, qr=True, ocr=False))
        self.assertEqual(res_gif['verdict'], 'ad')

        # 3) 普通文本码保留 suspect 并附带明文 detail
        qr_txt = qrcode.QRCode(border=2, box_size=8)
        qr_txt.add_data('GroupID-8899')
        qr_txt.make(fit=True)
        txt_path = self.root / 'plain_qr.png'
        qr_txt.make_image(fill_color='black', back_color='white').convert('RGB').resize((320, 320)).save(txt_path)
        res_txt = af.analyze_file(txt_path, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))
        self.assertEqual(res_txt['verdict'], 'suspect')
        self.assertEqual(res_txt['reasons'][0].get('detail'), 'GroupID-8899')

    def test_ocr_sentence_boundary_and_cross_box_isolation(self):
        hits_en, score_en, _ = af.score_ocr_texts(['Wait. Come here', 'Hello. Net guide'], self.cfg['ocr_keywords'])
        self.assertEqual((hits_en, score_en), ([], 0.0))

        hits_cross, score_cross, _ = af.score_ocr_texts(['欢迎进入', '人群之中'], self.cfg['ocr_keywords'])
        self.assertEqual((hits_cross, score_cross), ([], 0.0))

        hits_domain, score_domain, _ = af.score_ocr_texts(['Visit example.com now'], self.cfg['ocr_keywords'])
        self.assertEqual(score_domain, 3.0)
        self.assertTrue(hits_domain)

    def test_multi_config_cache_coexistence_prune_and_partial_quarantine_resilience(self):
        p = self.files(1)[0]
        sw_a = dict(filename=True, shape=False, qr=False, ocr=False)
        sw_b = dict(filename=True, shape=False, qr=False, ocr=True)
        self.cache.check_config_version(self.cfg, sw_a)
        self.cache.put(str(p), 100, 1.0, 'clean', 0, [], '', af.result_signature(self.cfg, sw_a))
        self.cache.commit()
        self.cache.check_config_version(self.cfg, sw_b)
        self.cache.put(str(p), 100, 1.0, 'ad', 90, [{'type': 'ocr', 'label': 'OCR'}], 't.me',
                       af.result_signature(self.cfg, sw_b))
        self.cache.commit()
        # 切换回配置 A 仍保留缓存命中
        self.assertIsNotNone(self.cache.get(str(p), 100, 1.0, af.result_signature(self.cfg, sw_a)))
        self.assertIsNotNone(self.cache.get(str(p), 100, 1.0, af.result_signature(self.cfg, sw_b)))

        # prune 容量裁剪
        for i in range(10):
            self.cache.put(f'row_{i}', 1, float(i), 'clean', 0, [], '')
        self.cache.commit()
        self.cache.prune(max_rows=5, keep_rows=4)
        cnt = self.cache.conn.execute('SELECT COUNT(*) FROM results').fetchone()[0]
        self.assertLessEqual(cnt, 4)

        # 单条半截冲突不阻断同批其他已隔离条目读写
        photos = self.root / 'q_src'
        photos.mkdir()
        ok_file = photos / 'ok.jpg'
        bad_file = photos / 'bad.jpg'
        ok_file.write_bytes(b'good')
        bad_file.write_bytes(b'bad')
        qdir = self.root / 'q_partial'
        real_move = af._safe_move

        def flaky_move(src, dst):
            if src.name == 'bad.jpg':
                dst.write_bytes(b'half')
                raise OSError('simulated cross-volume error')
            return real_move(src, dst)

        with patch.object(af, '_safe_move', side_effect=flaky_move):
            moved, errors, ok_paths = af.apply_quarantine(
                [{'path': str(ok_file)}, {'path': str(bad_file)}], [str(photos)], qdir, lambda _: None
            )
        self.assertEqual((moved, ok_paths), (1, [str(ok_file)]))
        self.assertTrue(errors)
        entries = af.list_quarantine(qdir)
        self.assertEqual(len(entries), 1)
        self.assertEqual(af.restore_quarantine(qdir, lambda _: None), (1, []))
        self.assertTrue(ok_file.exists())

    def test_unresolved_journal_survives_subsequent_quarantine_and_restore(self):
        src = self.root / 'src_journal'
        src.mkdir()
        qdir = self.root / 'q_journal'
        qdir.mkdir()
        conflict_src = src / 'conflict.jpg'
        conflict_src.write_bytes(b'src_payload')
        conflict_dst = qdir / 'src_journal' / 'conflict.jpg'
        conflict_dst.parent.mkdir(parents=True)
        conflict_dst.write_bytes(b'half')
        af._journal_quarantine_move(
            qdir,
            {'src': str(conflict_src.resolve()), 'dst': str(conflict_dst.resolve()),
             'dst_rel': 'src_journal/conflict.jpg'},
            len(b'src_payload'),
        )
        new_src = src / 'ok2.jpg'
        new_src.write_bytes(b'ok2_payload')
        ok_dsts = []
        moved, errors, _ = af.apply_quarantine(
            [{'path': str(new_src)}], [str(src)], qdir, lambda _: None, dst_out=ok_dsts
        )
        self.assertEqual((moved, errors), (1, []))
        journal = qdir / '.ad-filter-journal.jsonl'
        self.assertTrue(journal.exists(), '未决冲突日志不得被后续隔离清零')
        self.assertIn('conflict.jpg', journal.read_text(encoding='utf-8'))

        restored, r_errs = af.restore_quarantine_items(qdir, ok_dsts, lambda _: None)
        self.assertEqual((restored, r_errs), (1, []))
        self.assertTrue(journal.exists(), '未决冲突日志不得在后续还原时丢失')
        self.assertIn('conflict.jpg', journal.read_text(encoding='utf-8'))

    def test_exif_rotated_image_matches_flat_copy_in_dhash_and_clusters(self):
        im = Image.new('RGB', (2000, 1000), (20, 40, 60))
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, 900, 1000), fill=(230, 80, 40))
        d.rectangle((1100, 100, 1900, 900), fill=(40, 200, 120))
        p_exif = self.root / 'exif_rot.jpg'
        p_flat = self.root / 'flat_rot.jpg'
        exif = im.getexif()
        exif[274] = 6
        im.save(p_exif, exif=exif, quality=92)
        im.transpose(Image.Transpose.ROTATE_270).save(p_flat, quality=92)

        h1 = af.dhash_bits(p_exif)
        h2 = af.dhash_bits(p_flat)
        self.assertIsNotNone(h1)
        self.assertIsNotNone(h2)
        self.assertLessEqual((h1 ^ h2).bit_count(), 2)
        groups = af.cluster_similar([str(p_exif), str(p_flat)], threshold=6)
        self.assertEqual(len(groups), 1)
        self.assertEqual(set(groups[0]), {str(p_exif), str(p_flat)})

    def test_plain_http_text_qr_and_animated_blank_tail_frame_ocr(self):
        import qrcode
        self.assertIsNone(af._qr_link(['HTTP Error 404']))
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data('HTTP Error 404')
        qr.make(fit=True)
        p_qr = self.root / 'http_err_qr.png'
        qr.make_image(fill_color='black', back_color='white').convert('RGB').resize((320, 320)).save(p_qr)
        res = af.analyze_file(p_qr, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))
        self.assertEqual(res['verdict'], 'suspect')

        # 动图首帧提取了普通文字，第二帧为空白时不应把首帧 ocr_text 覆盖清空
        f0 = Image.new('RGB', (400, 400), (245, 245, 245))
        ImageDraw.Draw(f0).text((40, 40), '普通风景照', fill=(20, 20, 20))
        f1 = Image.new('RGB', (400, 400), (255, 255, 255))
        gif_p = self.root / 'anim_ocr.gif'
        f0.save(gif_p, save_all=True, append_images=[f1], duration=100, loop=0)
        with patch.object(af, '_ocr_ndarray', return_value=['普通风景照']):
            res_gif = af.analyze_file(gif_p, self.cfg, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertEqual(res_gif['verdict'], 'clean')
        self.assertIn('普通风景照', res_gif['ocr_text'])

    def test_gather_images_skips_win_root_protected_dirs_and_non_file_entries(self):
        class FakeEntry:
            def __init__(self, name, *, is_dir=False, is_file=True, is_symlink=False, size=10, mtime=1.0):
                self.name = name
                self._is_dir = is_dir
                self._is_file = is_file
                self._is_symlink = is_symlink
                self._size = size
                self._mtime = mtime

            def is_dir(self, follow_symlinks=False):
                return self._is_dir

            def is_file(self, follow_symlinks=True):
                return self._is_file

            def is_symlink(self):
                return self._is_symlink

            def stat(self, follow_symlinks=False):
                return type('Stat', (), {'st_size': self._size, 'st_mtime': self._mtime})()

        class FakeScandir:
            def __init__(self, entries):
                self._entries = entries
            def __enter__(self):
                return iter(self._entries)
            def __exit__(self, *a):
                return False

        drive_root = 'Z:\\' if af.os.name == 'nt' else '/'
        entries = [
            FakeEntry('$RECYCLE.BIN', is_dir=True),
            FakeEntry('System Volume Information', is_dir=True),
            FakeEntry('dir_link.jpg', is_dir=False, is_file=False, is_symlink=True),
            FakeEntry('valid.jpg', is_dir=False, is_file=True),
        ]
        with patch.object(Path, 'is_dir', return_value=True), \
                patch.object(af.os, 'scandir', return_value=FakeScandir(entries)):
            files = af.gather_images([drive_root], self.cfg)
        self.assertEqual([f.name for f in files], ['valid.jpg'])

    def test_normalize_config_rejects_empty_pattern_and_trims_quarantine(self):
        for bad_pat in ('', '   '):
            with self.assertRaises(ValueError):
                af.normalize_config({'filename_rules': [{'pattern': bad_pat, 'label': 'empty'}]})
        qpath = str(self.root / 'trimmed_q')
        cfg = af.normalize_config({'quarantine_dir': '   ', 'quarantine_locations': [f'  {qpath}  ']})
        self.assertEqual(cfg['quarantine_dir'], '')
        self.assertEqual(cfg['quarantine_locations'], [qpath])

    def test_gather_images_and_scan_worker_cancel_during_enumeration(self):
        sub = self.root / 'enum_cancel'
        sub.mkdir()
        for i in range(5):
            Image.new('RGB', (100, 100), 'white').save(sub / f'img_{i}.png')
        cancel_ev = threading.Event()
        cancel_ev.set()
        self.assertEqual(af.gather_images([str(sub)], self.cfg, cancel=cancel_ev), [])
        out = queue.Queue()
        af.scan_worker([str(sub)], self.cfg, self.enable, self.cache, out, cancel_ev)
        self.assertEqual(list(out.queue)[-1][0], 'cancelled')

    def test_detect_qr_unicode_decode_error_falls_back_to_detect_multi(self):
        import cv2
        import qrcode
        qr = qrcode.QRCode(version=4, border=4, error_correction=qrcode.constants.ERROR_CORRECT_H)
        qr.add_data('https://t.me/fallback_test')
        qr.make(fit=False)
        image = qr.make_image(fill_color='black', back_color='white').convert('RGB').resize((320, 320))
        real_det = cv2.QRCodeDetector()

        class FakeDetector:
            def detectAndDecodeMulti(self, gray):
                raise UnicodeDecodeError('utf-8', b'\xb0\xa1', 0, 1, 'invalid start byte')

            def detectMulti(self, gray):
                return real_det.detectMulti(gray)

        with patch.object(af._QR_LOCAL, 'detector', FakeDetector(), create=True):
            texts, verified = af.detect_qr(image)
        self.assertEqual(texts, [])
        self.assertTrue(verified)

    def test_multi_channel_combined_score_for_shape_or_qr_plus_weak_ocr(self):
        banner = self.root / 'wide_weak.png'
        im = Image.new('RGB', (1600, 80), (245, 245, 245))
        ImageDraw.Draw(im).text((20, 20), 'channel sample', fill=(30, 30, 30))
        im.save(banner)
        with patch.object(af, '_ocr_ndarray', return_value=['频道']):
            res = af.analyze_file(banner, self.cfg, self.cache, dict(filename=False, shape=True, qr=False, ocr=True))
        self.assertEqual(res['verdict'], 'suspect')
        self.assertEqual(res['score'], 31.0)

        qr_img = self.root / 'qr_weak.png'
        im2 = Image.new('RGB', (400, 400), (245, 245, 245))
        ImageDraw.Draw(im2).rectangle((40, 40, 200, 200), fill=(20, 20, 20))
        im2.save(qr_img)
        with patch.object(af, 'decode_qr_texts', return_value=['GroupID-123']), \
                patch.object(af, '_ocr_ndarray', return_value=['频道']):
            res2 = af.analyze_file(qr_img, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=True))
        self.assertEqual(res2['verdict'], 'suspect')
        self.assertEqual(res2['score'], 31.0)

    def test_restore_and_delete_quarantine_do_not_create_missing_dir(self):
        missing_q = self.root / 'never_created_q'
        self.assertEqual(af.restore_quarantine(missing_q, lambda _: None), (0, []))
        self.assertEqual(af.restore_quarantine_items(missing_q, [str(missing_q / 'a.jpg')], lambda _: None), (0, []))
        self.assertEqual(af.delete_quarantine_items(missing_q, [str(missing_q / 'a.jpg')], lambda _: None), (0, []))
        self.assertFalse(missing_q.exists())

    def test_safe_move_preserves_source_on_content_mismatch_and_samefile(self):
        src = self.root / 'src.bin'
        dst = self.root / 'dst.bin'
        src.write_bytes(b'AAAA')
        dst.write_bytes(b'BBBB')  # 同长度但内容不同
        real_move = af.shutil.move
        calls = []

        def flaky_move(s, d):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError('readonly')
            return real_move(s, d)

        with patch.object(af.shutil, 'move', side_effect=flaky_move):
            af._safe_move(src, dst)
        self.assertFalse(src.exists())
        self.assertEqual(dst.read_bytes(), b'AAAA')

        # 同文件不应被误删
        with patch.object(af.shutil, 'move', side_effect=PermissionError('same')):
            af._safe_move(dst, dst)
        self.assertTrue(dst.exists())
        self.assertEqual(dst.read_bytes(), b'AAAA')

    def test_log_jsonl_creates_missing_parent_directory(self):
        nested_log = self.root / 'nested' / 'sub' / 'op.jsonl'
        with patch.object(af, 'LOG_PATH', nested_log):
            af.log_jsonl({'action': 'test_create_parent'})
        self.assertTrue(nested_log.exists())
        self.assertEqual(json.loads(nested_log.read_text(encoding='utf-8').splitlines()[-1])['action'], 'test_create_parent')

    def test_cache_recovers_corrupt_db_ignores_bad_rows_and_guards_closed(self):
        db_path = self.root / 'corrupt_cache.db'
        db_path.write_bytes(b'NOT A SQLITE DATABASE HEADER')
        wal_path = Path(str(db_path) + '-wal')
        shm_path = Path(str(db_path) + '-shm')
        wal_path.write_bytes(b'stale wal')
        shm_path.write_bytes(b'stale shm')
        cache = af.Cache(db_path)
        try:
            self.assertTrue(any(p.name.startswith('corrupt_cache.db.corrupt.') for p in self.root.iterdir()))
            self.assertTrue(not wal_path.exists() or wal_path.read_bytes() != b'stale wal')
            self.assertTrue(not shm_path.exists() or shm_path.read_bytes() != b'stale shm')
            cache.check_config_version(self.cfg, self.enable)
            cache.put('ok.jpg', 100, 1.0, 'ad', 90, [{'type': 'filename', 'label': '规则'}], '')
            cache.conn.execute(
                "INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                (af.os.path.normcase('bad_json.jpg'), 100, 1.0, 'ad', 90, '{broken', '', time.time(), cache.result_version),
            )
            cache.conn.execute(
                "INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                (af.os.path.normcase('bad_type.jpg'), 100, 1.0, 'ad', 90, '{"not":"list"}', '', time.time(), cache.result_version),
            )
            cache.commit()
            self.assertIsNotNone(cache.get('ok.jpg', 100, 1.0))
            self.assertIsNone(cache.get('bad_json.jpg', 100, 1.0))
            self.assertIsNone(cache.get('bad_type.jpg', 100, 1.0))
            batch = cache.get_batch([('ok.jpg', 100, 1.0), ('bad_json.jpg', 100, 1.0), ('bad_type.jpg', 100, 1.0)])
            self.assertEqual(list(batch.keys()), ['ok.jpg'])
        finally:
            cache.close()
        self.assertFalse(wal_path.exists())
        cache.close()
        self.assertIsNone(cache.get('ok.jpg', 100, 1.0))
        self.assertEqual(cache.get_batch([('ok.jpg', 100, 1.0)]), {})
        self.assertIsNone(cache.get_hash('ok.jpg', 100, 1.0))
        self.assertEqual(cache.get_hashes_batch([('ok.jpg', 100, 1.0)]), {})
        self.assertFalse(cache.check_config_version(self.cfg, self.enable))
        cache.put('after_close.jpg', 10, 1.0, 'clean', 0, [], '')
        cache.put_hash('after_close.jpg', 10, 1.0, 123)
        cache.put_hashes_batch([('after_close.jpg', 10, 1.0, 123)])
        cache.clear_results()
        cache.prune()
        cache.commit()

    def test_safe_move_cleans_orphan_copy_when_locked_without_second_copy(self):
        src = self.root / 'locked_src.bin'
        dst = self.root / 'orphan_dst.bin'
        src.write_bytes(b'locked-payload')
        calls = []

        def copy_then_fail(s, d):
            calls.append((s, d))
            Path(d).write_bytes(Path(s).read_bytes())
            raise PermissionError('source file in use')

        orig_remove = af.os.remove

        def remove_fail_src_only(target, *args, **kwargs):
            if Path(target) == src:
                raise PermissionError('locked')
            return orig_remove(target, *args, **kwargs)

        with patch.object(af.shutil, 'move', side_effect=copy_then_fail), \
                patch.object(af.os, 'remove', side_effect=remove_fail_src_only):
            with self.assertRaises(PermissionError):
                af._safe_move(src, dst)
        self.assertEqual(len(calls), 1)
        self.assertTrue(src.exists())
        self.assertFalse(dst.exists())

    def test_quarantine_disambiguates_duplicate_roots_preserves_ok_paths_and_cleans_empty_dirs(self):
        root_a = self.root / 'GroupA' / 'Photos'
        root_b = self.root / 'GroupB' / 'Photos'
        (root_a / 'sub').mkdir(parents=True)
        (root_b / 'sub').mkdir(parents=True)
        pa = root_a / 'sub' / 'a.jpg'
        pb = root_b / 'sub' / 'b.jpg'
        pa.write_bytes(b'aaa')
        pb.write_bytes(b'bbb')
        qdir = self.root / 'q_dedup'
        dst_out = []
        raw_paths = [str(pa), str(pb)]
        moved, errors, ok_paths = af.apply_quarantine(
            [{'path': raw_paths[0]}, {'path': raw_paths[1]}],
            [str(root_a), str(root_b)],
            qdir,
            lambda _: None,
            dst_out=dst_out,
        )
        self.assertEqual((moved, errors), (2, []))
        self.assertEqual(ok_paths, raw_paths)
        rel_parents = {Path(d).relative_to(qdir).parts[0] for d in dst_out}
        self.assertEqual(rel_parents, {'GroupA_Photos', 'GroupB_Photos'})

        self.assertEqual(af.restore_quarantine_items(qdir, [dst_out[0]], lambda _: None), (1, []))
        self.assertTrue(pa.exists())
        self.assertFalse((qdir / 'GroupA_Photos').exists())
        self.assertEqual(af.delete_quarantine_items(qdir, [dst_out[1]], lambda _: None), (1, []))
        self.assertFalse((qdir / 'GroupB_Photos').exists())
        self.assertTrue(qdir.exists())

    def test_dhash_skips_reduce_on_thin_banner_log_truncates_single_long_line_and_bad_regex_raises_value_error(self):
        banner = self.root / 'thin_banner.png'
        im = Image.new('RGB', (1600, 20), (40, 60, 80))
        ImageDraw.Draw(im).rectangle((0, 0, 700, 20), fill=(220, 210, 180))
        im.save(banner)
        bits = af.dhash_bits(banner)
        self.assertIsNotNone(bits)
        with patch.object(Image.Image, 'reduce', side_effect=AssertionError('thin banner must not reduce')):
            bits_no_reduce = af.dhash_bits(banner)
        self.assertEqual(bits, bits_no_reduce)

        log_file = self.root / 'long_single.jsonl'
        log_file.write_bytes(b'x' * 500)  # 无换行符
        with patch.object(af, 'LOG_PATH', log_file), \
                patch.object(af, '_LOG_MAX_BYTES', 200), \
                patch.object(af, '_LOG_KEEP_BYTES', 100):
            af.log_jsonl({'action': 'clean_after_long'})
        lines = log_file.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])['action'], 'clean_after_long')

        with self.assertRaises(ValueError):
            af.normalize_config({'filename_rules': [{'pattern': '([bad', 'label': 'x'}]})

    def test_scan_worker_emits_folders_for_empty_and_mixed_roots(self):
        empty_dir = self.root / 'empty_only'
        mixed_nonempty = self.root / 'mixed_nonempty'
        mixed_empty = self.root / 'mixed_empty'
        empty_dir.mkdir()
        mixed_nonempty.mkdir()
        mixed_empty.mkdir()
        Image.new('RGB', (400, 400), (20, 40, 60)).save(mixed_nonempty / 'pic.jpg')

        enable = {'filename': True, 'shape': False, 'qr': False, 'ocr': False}
        out_empty = queue.Queue()
        af.scan_worker([str(empty_dir)], self.cfg, enable, self.cache, out_empty, threading.Event())
        ev_empty = list(out_empty.queue)
        folders_empty = [p for k, p in ev_empty if k == 'folders']
        self.assertEqual(len(folders_empty), 1)
        self.assertEqual(folders_empty[0], {af._norm_root(empty_dir): 0})
        self.assertEqual(ev_empty[-1][0], 'done')

        out_mixed = queue.Queue()
        af.scan_worker([str(mixed_nonempty), str(mixed_empty)], self.cfg, enable, self.cache, out_mixed, threading.Event())
        ev_mixed = list(out_mixed.queue)
        folders_mixed = [p for k, p in ev_mixed if k == 'folders']
        self.assertEqual(len(folders_mixed), 1)
        self.assertEqual(
            folders_mixed[0],
            {af._norm_root(mixed_nonempty): 1, af._norm_root(mixed_empty): 0},
        )
        self.assertEqual(ev_mixed[-1][0], 'done')

    def test_short_banner_not_split_and_default_full_fallback_avoids_duplicate_ocr(self):
        # 短高广告横条在关闭全图兜底时也必须整图识别，不得被腰斩插入白缝
        banner = self.root / 'short_banner.png'
        im = Image.new('RGB', (1600, 60), (216, 216, 216))
        ImageDraw.Draw(im).text((14, 10), '本资源由 https://t.me/demo 免费发布 不收费没有门槛',
                                font=af._load_font(36), fill=(70, 70, 70))
        im.save(banner)
        cfg_strip = copy.deepcopy(self.cfg)
        cfg_strip['ocr']['enabled'] = True
        cfg_strip['ocr']['full_image_if_nothing'] = False
        sizes_seen = []
        real_ocr = af._ocr_ndarray

        def spy_ocr(target):
            h, w = target.shape[:2] if hasattr(target, 'shape') else (target.height, target.width)
            sizes_seen.append((w, h))
            return real_ocr(target)

        with patch.object(af, '_ocr_ndarray', side_effect=spy_ocr):
            res_b = af.analyze_file(banner, cfg_strip, self.cache, dict(filename=False, shape=True, qr=False, ocr=True))
        self.assertEqual(res_b['verdict'], 'ad', f'res_b={res_b}, sizes={sizes_seen}')
        self.assertEqual(sizes_seen[0], (1600, 60))

        # 默认 full_image_if_nothing=True 下，1400x900 普通图只做单区域直扫（<=2 次推理而非 4 次）
        normal = self.root / 'normal_1400.jpg'
        import numpy as np
        arr = np.zeros((900, 1400, 3), dtype=np.uint8)
        arr[:, :, 0] = np.linspace(40, 235, 900, dtype=np.uint8)[:, None]
        arr[:, :, 1] = np.linspace(60, 230, 900, dtype=np.uint8)[:, None]
        arr[:, :, 2] = np.linspace(80, 225, 900, dtype=np.uint8)[:, None]
        Image.fromarray(arr).save(normal, quality=88)
        cfg_full = copy.deepcopy(self.cfg)
        cfg_full['ocr']['enabled'] = True
        cfg_full['ocr']['full_image_if_nothing'] = True
        call_cnt = [0]

        def count_ocr(target):
            call_cnt[0] += 1
            return []

        with patch.object(af, '_ocr_ndarray', side_effect=count_ocr):
            res_n = af.analyze_file(normal, cfg_full, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertEqual(res_n['verdict'], 'clean')
        self.assertLessEqual(call_cnt[0], 2)

        # 20px 边缘小字与中央透明水印仍可准确命中
        edge_txt = self.root / 'edge_20px.png'
        im_e = Image.new('RGB', (1600, 1200), 'white')
        ImageDraw.Draw(im_e).text((40, 40), 'https://t.me/demo', font=af._load_font(20), fill='black')
        im_e.save(edge_txt)
        res_e = af.analyze_file(edge_txt, cfg_full, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertIn(res_e['verdict'], ('ad', 'suspect'))

        wm = self.root / 'center_wm.png'
        base = Image.new('RGB', (1600, 1200), (60, 70, 90)).convert('RGBA')
        ov = Image.new('RGBA', base.size, (0, 0, 0, 0))
        ImageDraw.Draw(ov).text((500, 580), 'https://t.me/demo 免费发布',
                                font=af._load_font(32), fill=(255, 255, 255, 50),
                                stroke_width=2, stroke_fill=(255, 255, 255, 190))
        Image.alpha_composite(base, ov).convert('RGB').save(wm)
        res_w = af.analyze_file(wm, cfg_full, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertEqual(res_w['verdict'], 'ad')

    def test_bright_dilated_all_white_or_all_black_short_circuits_ocr(self):
        import numpy as np
        # 纯白底图：反色膨胀后几乎全黑（>99.8%），应跳过提亮分支 OCR
        white = self.root / 'almost_white.png'
        im = Image.new('RGB', (600, 400), (255, 255, 255))
        ImageDraw.Draw(im).point((10, 10), fill=(10, 10, 10))
        im.save(white)
        cfg_o = copy.deepcopy(self.cfg)
        cfg_o['ocr']['enabled'] = True
        calls = []

        def spy(target):
            calls.append(getattr(target, 'ndim', 0))
            return []

        with patch.object(af, '_ocr_ndarray', side_effect=spy):
            af.analyze_file(white, cfg_o, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertEqual(calls, [3])

    def test_qr_ndarray_matches_pil_and_cluster_similar_without_cache_parallel(self):
        import cv2
        import numpy as np
        import qrcode
        qr = qrcode.QRCode(border=4, box_size=8)
        qr.add_data('https://t.me/ndarray_test')
        qr.make(fit=True)
        pil_im = qr.make_image(fill_color='black', back_color='white').convert('RGB').resize((320, 320))
        gray_arr = cv2.cvtColor(np.asarray(pil_im), cv2.COLOR_RGB2GRAY)
        self.assertEqual(af.decode_qr_texts(pil_im), af.decode_qr_texts(gray_arr))
        self.assertEqual(af.detect_qr(pil_im), af.detect_qr(gray_arr))

        paths = []
        base = Image.new('RGB', (320, 240), (30, 60, 90))
        ImageDraw.Draw(base).rectangle((40, 40, 200, 180), fill=(240, 180, 60))
        for i in range(6):
            p = self.root / f'par_sim_{i}.png'
            if i in (0, 2, 4):
                base.save(p)
            else:
                distinct = Image.new('RGB', (320, 240), (20, 20, 20))
                draw = ImageDraw.Draw(distinct)
                for k in range(i):
                    draw.rectangle((k * 45, 20, k * 45 + 30, 220), fill=(230, 230, 230))
                distinct.save(p)
            paths.append(str(p))
        groups = af.cluster_similar(paths, threshold=6, cache=None)
        self.assertEqual(groups, [[paths[0], paths[2], paths[4]]])

    def test_v112_inverted_qr_det_lut_bright_roi_and_tall_mid_fallback(self):
        import numpy as np
        import qrcode
        from rapidocr_onnxruntime.ch_ppocr_det.utils import DetPreProcess

        # 1) 暗底反色二维码（黑底白码）可检出且判为 ad，普通亮图无额外误报
        qr = qrcode.QRCode(border=3, box_size=6)
        qr.add_data('https://t.me/inverted_v112')
        qr.make(fit=True)
        dark_poster = Image.new('RGB', (600, 500), (16, 20, 28))
        inv_qr = qr.make_image(fill_color='white', back_color='#10141c').convert('RGB').resize((260, 260))
        dark_poster.paste(inv_qr, (170, 120))
        inv_path = self.root / 'dark_inv_qr.png'
        dark_poster.save(inv_path)
        res_inv = af.analyze_file(inv_path, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))
        self.assertEqual(res_inv['verdict'], 'ad')
        self.assertIn('t.me/inverted_v112', res_inv['reasons'][0]['label'])

        bright_plain = self.root / 'bright_plain.png'
        Image.new('RGB', (600, 500), (240, 240, 245)).save(bright_plain)
        res_bp = af.analyze_file(bright_plain, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))
        self.assertEqual(res_bp['verdict'], 'clean')

        # 2) RapidOCR DetPreProcess LUT 与原始预处理数值误差 < 1e-6，且 limit_side_len=1200 生效
        ocr = af.get_ocr()
        dp_fast = ocr.text_det.get_preprocess(1600)
        dp_ref = DetPreProcess(1200, 'max', ocr.text_det.mean, ocr.text_det.std)
        rng = np.random.default_rng(112)
        sample = rng.integers(0, 256, size=(1200, 1600, 3), dtype=np.uint8)
        got = dp_fast(sample)
        ref = dp_ref(sample)
        self.assertEqual(got.dtype, np.float32)
        self.assertEqual(got.shape, ref.shape)
        self.assertLess(float(np.max(np.abs(got - ref))), 1e-6)

        # 3) _crop_bright_roi 紧致裁剪局部水印并保留白边 padding，全白返回 None
        all_white = np.full((300, 400), 255, dtype=np.uint8)
        self.assertIsNone(af._crop_bright_roi(all_white))
        canvas = np.full((600, 800), 255, dtype=np.uint8)
        canvas[200:240, 300:460] = 0
        roi = af._crop_bright_roi(canvas, pad=32)
        self.assertIsNotNone(roi)
        self.assertEqual(roi.shape, (40 + 64, 160 + 64))

        # 4) 竖长图首尾干净、仅中段夹带推广文案时，开启全图兜底可检出
        tall = Image.new('RGB', (900, 12000), (245, 245, 245))
        draw = ImageDraw.Draw(tall)
        draw.text((80, 5900), 'https://t.me/mid_banner 免费发布', font=af._load_font(42), fill=(20, 20, 20))
        tall_path = self.root / 'tall_mid_ad.png'
        tall.save(tall_path)
        cfg_tall = copy.deepcopy(self.cfg)
        cfg_tall['ocr']['enabled'] = True
        cfg_tall['ocr']['full_image_if_nothing'] = True
        res_tall = af.analyze_file(tall_path, cfg_tall, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertEqual(res_tall['verdict'], 'ad')
        self.assertIn('t.me/mid_banner', res_tall['ocr_text'])

    def test_v114_thin_banner_qr_small_dark_qr_blank_bright_and_compare_cache(self):
        import cv2
        import numpy as np
        import qrcode

        # 1) 短高横条图内嵌可解码引流二维码（is_thin_banner=True + QR + OCR）应判 ad 80 分而非 suspect
        qr = qrcode.QRCode(version=1, border=2, box_size=3)
        qr.add_data('https://t.me/b')
        qr.make(fit=True)
        q_im = qr.make_image(fill_color='black', back_color='white').convert('RGB').resize((88, 88), Image.Resampling.NEAREST)
        banner = Image.new('RGB', (720, 96), (255, 255, 255))
        banner.paste(q_im, (12, 4))
        ImageDraw.Draw(banner).text((120, 26), '欢迎参观风景图集', font=af._load_font(28), fill=(40, 40, 40))
        b_path = self.root / 'thin_banner_qr.png'
        banner.save(b_path)
        res_b = af.analyze_file(b_path, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=True))
        self.assertEqual((res_b['verdict'], res_b['score']), ('ad', 80))
        self.assertIn('t.me/b', res_b['reasons'][0]['label'])

        # 2) 大图（1200×900）小面积暗底白码（<1% 面积）可精准检出，柔和暗景图零误报
        qr2 = qrcode.QRCode(version=2, border=2, box_size=4)
        qr2.add_data('https://t.me/tinyinv')
        qr2.make(fit=True)
        dark_bg = Image.new('RGB', (1200, 900), (18, 22, 28))
        inv_q = qr2.make_image(fill_color='white', back_color='#12161c').convert('RGB').resize((116, 116), Image.Resampling.NEAREST)
        dark_bg.paste(inv_q, (80, 60))
        tiny_inv_path = self.root / 'tiny_dark_inv.png'
        dark_bg.save(tiny_inv_path)
        res_ti = af.analyze_file(tiny_inv_path, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))
        self.assertEqual((res_ti['verdict'], res_ti['score']), ('ad', 80))
        self.assertIn('t.me/tinyinv', res_ti['reasons'][0]['label'])

        rng = np.random.default_rng(114)
        night = np.clip(np.linspace(15, 95, 900)[:, None] + rng.normal(0, 8, (900, 1200)), 0, 255).astype(np.uint8)
        cv2.circle(night, (900, 180), 110, 220, -1)
        night = cv2.GaussianBlur(night, (15, 15), 4.0)
        night_p = self.root / 'soft_night.png'
        Image.fromarray(np.stack([night, night, night], axis=-1)).save(night_p)
        roi_box, try_inv, _, _ = af._find_dark_qr_roi(night)
        self.assertIsNone(roi_box)
        self.assertFalse(try_inv)
        self.assertEqual(af.analyze_file(night_p, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=False))['verdict'], 'clean')

        # 3) is_blank_image 快速路径与 _bright_stroke_mask / _bright_dilated_array 像素级等价性
        blank = Image.new('RGB', (400, 300), (120, 130, 140))
        self.assertTrue(af.is_blank_image(blank))
        dot_im = blank.copy()
        dot_im.putpixel((399, 299), (121, 130, 140))
        self.assertFalse(af.is_blank_image(dot_im))
        rgb_arr = rng.integers(100, 255, size=(128, 160, 3), dtype=np.uint8)
        mask, vmax, vmin = af._bright_stroke_mask(rgb_arr, 200)
        self.assertIsNotNone(mask)
        v16 = vmax.astype(np.uint16)
        ref_mask = (vmax >= 200) & ((vmax == 0) | ((vmax - vmin).astype(np.uint16) * 255 < 71 * v16))
        self.assertTrue(np.array_equal(mask, ref_mask))
        ref_dil = cv2.dilate(np.where(mask, np.uint8(0), np.uint8(255)), np.ones((3, 3), dtype=np.uint8))
        self.assertTrue(np.array_equal(af._bright_dilated_array(mask), ref_dil))

        # 4) Cache.compare_features 读写、版本隔离与容量裁剪
        with af.Cache(self.root / 'cf_test.db') as c2:
            c2.put_compare_features_batch([
                ('a.jpg', 100, 1.0, 1, b'p1'),
                ('b.jpg', 200, 2.0, 1, b'p2'),
                ('c.jpg', 300, 3.0, 2, b'p3'),
            ])
            c2.commit()
            got_v1 = c2.get_compare_features_batch([('A.JPG', 100, 1.0), ('b.jpg', 200, 2.0), ('c.jpg', 300, 3.0)], 1)
            self.assertEqual(got_v1, {'A.JPG': b'p1', 'b.jpg': b'p2'})
            c2.prune(max_rows=2, keep_rows=1)
            n_left = c2.conn.execute('SELECT COUNT(*) FROM compare_features').fetchone()[0]
            self.assertEqual(n_left, 1)

    def test_v115_qr_prefilter_cancel_dhash_vector_and_history_undo(self):
        import cv2
        import numpy as np
        import qrcode

        # 1) _has_qr_edge_activity 对纯柔和渐变大图跳过，但短边 <160 或含二维码结构绝不跳过
        grad = np.tile(np.linspace(60, 180, 900, dtype=np.uint8)[:, None], (1, 1200))
        self.assertFalse(af._has_qr_edge_activity(grad))
        small_grad = np.tile(np.linspace(60, 180, 120, dtype=np.uint8)[:, None], (1, 120))
        self.assertTrue(af._has_qr_edge_activity(small_grad))
        qr = qrcode.QRCode(version=2, border=2, box_size=4)
        qr.add_data('https://t.me/v115_edge')
        qr.make(fit=True)
        q_gray = np.asarray(qr.make_image(fill_color='black', back_color='white').convert('L'))
        canvas = np.full((600, 800), 240, dtype=np.uint8)
        qh, qw = q_gray.shape
        canvas[50:50 + qh, 60:60 + qw] = q_gray
        self.assertTrue(af._has_qr_edge_activity(canvas))

        # 2) _find_dark_qr_roi 排除单轴孤立亮线，同时为暗底真白码锁定紧致 ROI
        dark_line = np.full((800, 1000), 18, dtype=np.uint8)
        cv2.line(dark_line, (40, 400), (960, 400), 235, 3)
        roi_b, try_b, _, _ = af._find_dark_qr_roi(dark_line)
        self.assertIsNone(roi_b)
        self.assertFalse(try_b)
        dark_with_qr = np.full((800, 1000), 18, dtype=np.uint8)
        inv_q = np.asarray(qr.make_image(fill_color='white', back_color='#121212').convert('L').resize((140, 140), Image.Resampling.NEAREST))
        dark_with_qr[60:200, 80:220] = inv_q
        roi_q, try_q, _, _ = af._find_dark_qr_roi(dark_with_qr)
        self.assertTrue(try_q)
        self.assertIsNotNone(roi_q)

        # 3) analyze_file 收到已置位 _cancel 立即中断，不调用 OCR 且不污染 SQLite 缓存
        sample = self.root / 'cancel_target.png'
        im_c = Image.new('RGB', (480, 360), (240, 240, 240))
        ImageDraw.Draw(im_c).text((40, 40), 'sample text', fill=(20, 20, 20))
        im_c.save(sample)
        cancel_ev = threading.Event()
        cancel_ev.set()
        with patch.object(af, '_ocr_ndarray', side_effect=AssertionError('cancelled must not run ocr')):
            res_c = af.analyze_file(sample, self.cfg, self.cache, dict(filename=False, shape=False, qr=True, ocr=True), _cancel=cancel_ev)
        self.assertEqual(res_c['verdict'], 'clean')
        st = sample.stat()
        self.assertIsNone(self.cache.get(str(sample), st.st_size, st.st_mtime))

        # 4) 短高横条 OCR 异常（verdict == 'error'）时不被兜底逻辑覆盖
        banner = self.root / 'thin_err.png'
        im = Image.new('RGB', (1200, 72), (240, 240, 240))
        ImageDraw.Draw(im).text((20, 18), 'hello', fill=(20, 20, 20))
        im.save(banner)
        with patch.object(af, '_ocr_ndarray', side_effect=RuntimeError('ocr boom')):
            res_err = af.analyze_file(banner, self.cfg, self.cache, dict(filename=False, shape=False, qr=False, ocr=True))
        self.assertEqual(res_err['verdict'], 'error')

        # 5) 向量化 dhash_bits 与逐像素参考实现完全一致
        img_d = Image.new('RGB', (320, 240), (30, 50, 70))
        ImageDraw.Draw(img_d).rectangle((20, 20, 180, 200), fill=(210, 190, 100))
        p_d = self.root / 'dhash_vec.png'
        img_d.save(p_d)
        got_bits = af.dhash_bits(p_d)
        px = np.asarray(img_d.convert('L').resize((9, 8)), dtype=np.uint8)
        ref_bits = 0
        for row in range(8):
            for col in range(8):
                ref_bits = (ref_bits << 1) | int(px[row, col] > px[row, col + 1])
        self.assertEqual(got_bits, ref_bits)

        # 6) update_history_disposal 支持负值回退计数且下限为 0
        with patch.object(af, 'HISTORY_PATH', self.root / 'hist_undo.json'):
            af.save_history([{
                'id': 'undo_rec', 'time': '2026-12-26 00:00:00', 'roots': ['A'],
                'total': 10, 'hits': 3, 'ad': 3, 'suspect': 0, 'error': 0,
                'disposed': {'quarantine': 3, 'recycle': 0, 'delete': 0},
            }])
            self.assertTrue(af.update_history_disposal('undo_rec', 'quarantine', -2))
            self.assertEqual(af.load_history()[0]['disposed']['quarantine'], 1)
            self.assertTrue(af.update_history_disposal('undo_rec', 'quarantine', -5))
            self.assertEqual(af.load_history()[0]['disposed']['quarantine'], 0)

    def test_v117_corrupt_config_backup_gray_ocr_direct_and_compare_index(self):
        import numpy as np
        # 1) 损坏配置自动备份为 .corrupt.* 且返回完整默认配置
        bad_cfg = self.root / 'bad_cfg.json'
        bad_cfg.write_text('{corrupt json', encoding='utf-8')
        with patch.object(af, 'CONFIG_PATH', bad_cfg):
            loaded = af.load_config()
        self.assertEqual(loaded, af.DEFAULT_CONFIG)
        backups = list(self.root.glob('bad_cfg.json.corrupt.*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding='utf-8'), '{corrupt json')

        # 2) RapidOCR 2D 灰度直通与 3 通道 BGR 输入检测预处理数值逐像素一致
        ocr = af.get_ocr()
        dp = ocr.text_det.get_preprocess(400)
        rng = np.random.default_rng(117)
        gray = rng.integers(0, 256, size=(240, 320), dtype=np.uint8)
        bgr = np.stack([gray, gray, gray], axis=-1)
        out_gray = dp(gray)
        out_bgr = dp(bgr)
        self.assertEqual(out_gray.shape, out_bgr.shape)
        self.assertLess(float(np.max(np.abs(out_gray - out_bgr))), 1e-6)

        # 3) _wrap_rgb_array 共享零拷贝视图可正常供 PIL 与 numpy 读取
        rgb = np.zeros((32, 48, 3), dtype=np.uint8)
        rgb[:, :, 0] = 200
        im = af._wrap_rgb_array(rgb)
        self.assertEqual(im.size, (48, 32))
        self.assertIs(getattr(im, '_rgb_arr', None), rgb)
        self.assertEqual(im.getpixel((0, 0)), (200, 0, 0))

        # 4) SQLite compare_features 具备 version 索引
        idx_names = [
            row[1]
            for row in self.cache.conn.execute("PRAGMA index_list('compare_features')").fetchall()
        ]
        self.assertIn('idx_compare_features_ver', idx_names)


if __name__ == '__main__':
    unittest.main(verbosity=2)
