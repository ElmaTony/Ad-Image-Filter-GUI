# -*- coding: utf-8 -*-
"""暖陶工作台回归：真实 Qt 组件，文件操作只访问临时目录。"""
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PySide6.QtWidgets import QApplication, QFileDialog
from PySide6.QtCore import Qt
from PIL import Image
import ad_filter as af
import ad_filter_gui as gui


class WorkbenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='ad_workbench_')
        self.root = Path(self.temp.name)
        self.original = af.CACHE_PATH, af.CONFIG_PATH, af.LOG_PATH, af.HISTORY_PATH
        af.CACHE_PATH, af.CONFIG_PATH = self.root / 'cache.db', self.root / 'config.json'
        af.LOG_PATH, af.HISTORY_PATH = self.root / 'log.jsonl', self.root / 'history.json'
        cfg = copy.deepcopy(af.DEFAULT_CONFIG)
        cfg['ui_theme'] = 'light'
        cfg['phash']['enabled'] = False
        self.app = gui.App(cfg)
        self.app._quarantine_override = self.root / 'quarantine'
        self.app._toast = lambda *a, **kw: None
        self.app._info = lambda *a, **kw: None
        self.app._ask = lambda *a, **kw: True
        self.app.show()
        self.app.resize(1280, 800)
        self.pump(.1)
        self.rows = []
        for i, verdict in enumerate(('ad', 'suspect', 'error', 'ad')):
            p = self.root / f'Image_{i}.jpg'
            Image.new('RGB', (900, 600), (90 + i * 30, 120, 110)).save(p)
            self.rows.append(dict(path=str(p), verdict=verdict, score=99-i,
                                  reasons=[{'type': 'filename', 'label': f'规则 {i}'}],
                                  ocr_text='本地 OCR 文本 ' * 30))
        self.app.items = list(self.rows)
        self.app.refresh()
        self.pump(.2)

    def pump(self, seconds=0, until=None, timeout=10):
        start = time.monotonic()
        while time.monotonic() - start < (timeout if until else seconds):
            self.qt.processEvents()
            if until and until():
                return True
            time.sleep(.01)
        return not until

    def tearDown(self):
        self.app.close()
        self.app.deleteLater()
        self.qt.processEvents()
        self.pump(.05)
        if self.app._cache:
            self.app._cache.conn.close()
        af.CACHE_PATH, af.CONFIG_PATH, af.LOG_PATH, af.HISTORY_PATH = self.original
        self.temp.cleanup()

    def test_verdicts_and_case_insensitive_search(self):
        for index, verdict, n in ((1, 'ad', 2), (2, 'suspect', 1), (3, 'error', 1)):
            self.app.f_verdict.setCurrentIndex(index)
            self.assertEqual(len(self.app.model.items), n)
            self.assertTrue(all(it['verdict'] == verdict for it in self.app.model.items))
        self.app.f_verdict.setCurrentIndex(0)
        self.app.f_search.setText('image_2')
        self.app.refresh()
        self.assertEqual([it['path'] for it in self.app.model.items], [self.rows[2]['path']])

    def test_hidden_selection_and_visible_toggle(self):
        self.app.toggle_check(0)
        hidden = self.rows[0]['path']
        self.app.f_verdict.setCurrentIndex(2)
        self.assertIn('隐藏 1', self.app.selection_scope.text())
        self.app.select_all()
        self.assertEqual(self.app.checked, {hidden, self.rows[1]['path']})
        self.app.select_all()
        self.assertEqual(self.app.checked, {hidden})
        self.assertEqual(self.app.btn_dispose.text(), '隔离 1 张')
        self.app.invert_sel()
        self.assertEqual(len(self.app.checked), 2)
        self.app.clear_sel()
        self.assertFalse(self.app.btn_dispose.isEnabled())

    def test_confirmations_include_hidden_selection(self):
        self.app.select_all()
        self.app.f_verdict.setCurrentIndex(2)
        captured = []
        self.app._ask = lambda title, content: captured.append((title, content)) or False
        for index in range(3):
            self.app.seg_disposal.set_index(index)
            self.app.execute_disposal()
        self.assertEqual(len(captured), 3)
        for title, content in captured:
            self.assertIn('3 张被当前筛选隐藏', content)
            self.assertIn('异常 1', content)
        self.assertTrue(all(Path(it['path']).exists() for it in self.rows))

    def test_quarantine_and_undo_are_isolated(self):
        self.app._roots = [str(self.root)]
        self.app.toggle_check(0)
        self.app.execute_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertFalse(Path(self.rows[0]['path']).exists())
        self.assertTrue((self.root / 'quarantine' / 'manifest.json').exists())
        self.assertTrue(self.app.btn_undo.isEnabled())
        self.app.undo_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertTrue(Path(self.rows[0]['path']).exists())

    def test_delete_only_checked_temporary_file(self):
        self.app.toggle_check(2)
        self.app.seg_disposal.set_index(2)
        self.assertIn('永久删除 1', self.app.btn_dispose.text())
        self.app.execute_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertFalse(Path(self.rows[2]['path']).exists())
        self.assertTrue(Path(self.rows[0]['path']).exists())
        self.assertEqual(len(self.app.items), 3)

    def test_import_updates_form_and_preserves_defaults(self):
        data = {'ocr_keywords': [{'pattern': 'demo', 'weight': 3, 'label': '测试'}],
                'workers': 2, 'qr': {'enabled': False}, 'phash': {'threshold': 4}}
        filename = self.root / 'import.json'
        filename.write_text(json.dumps(data), encoding='utf-8')
        dialog = self.app.build_config()
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(filename), 'json')):
            dialog._import_cfg()
        self.assertFalse(dialog.cb_qr.isChecked())
        self.assertEqual(dialog.cb_workers.currentIndex(), 1)
        self.assertEqual(dialog.sim_threshold.value(), 4)
        self.assertIn('max_dim', self.app.cfg['ocr'])
        dialog.validate()
        self.assertFalse(self.app.cfg['qr']['enabled'])
        self.assertEqual(self.app.cfg['phash']['threshold'], 4)

    def test_full_ocr_and_preview_anchor(self):
        self.app.grid.setCurrentIndex(self.app.model.index(1, 0))
        self.app._flush_preview()
        self.assertTrue(self.pump(until=lambda: bool(self.app.preview.pixmap())))
        self.assertIn(self.rows[1]['ocr_text'], self.app.info.toPlainText())
        self.assertIn('Image_1', self.app.detail_filename.text())
        self.app.f_sort.setCurrentIndex(4)
        self.assertEqual(self.app._current_item()['path'], self.rows[1]['path'])
        self.app.items = []
        self.app.refresh()
        self.assertFalse(self.app.info.toPlainText())
        self.assertEqual(self.app.preview_index.text(), '— / —')

    def test_lightbox_photo_edges_zoom_panning_and_clean_view(self):
        from PySide6.QtTest import QTest
        from PySide6.QtCore import QPointF
        from PIL import ImageDraw
        for size in ((900, 1600), (1700, 650), (1000, 1000)):
            path = self.root / 'edge_check.png'
            image = Image.new('RGB', size, '#546868')
            ImageDraw.Draw(image).rectangle((0, 0, size[0]-1, size[1]-1), outline='#ff0000', width=25)
            image.save(path)
            viewer = gui.Lightbox(self.app, str(path), self.app)
            viewer.resize(1080, 680)
            self.pump(.3)
            viewer._fit()
            viewport = viewer._image_rect()
            self.assertLessEqual(viewer._fit_w, viewport.width() + .01)
            self.assertLessEqual(viewer._fit_h, viewport.height() + .01)
            screenshot = viewer.grab().toImage()
            dpr = screenshot.devicePixelRatio()
            cx = viewport.x() + viewport.width()/2
            cy = viewport.y() + viewport.height()/2
            for x, y in ((cx, cy-viewer._fit_h/2+2), (cx, cy+viewer._fit_h/2-3),
                         (cx-viewer._fit_w/2+2, cy), (cx+viewer._fit_w/2-3, cy)):
                pixel = screenshot.pixelColor(int(x*dpr), int(y*dpr))
                self.assertGreater(pixel.red(), 200, 'photo edge hidden by controls')
                self.assertLess(pixel.green(), 40)
            viewer.scale = 3
            viewer.tx = viewer.ty = 100000
            viewer._clamp_translate()
            self.assertAlmostEqual(viewer.ty, max(0, (viewer._fit_h*3-viewport.height())/2))
            self.assertAlmostEqual(viewer.tx, max(0, (viewer._fit_w*3-viewport.width())/2))
            QTest.keyClick(viewer, Qt.Key_F)
            self.assertEqual(viewer._image_rect(), viewer.rect())
            self.assertFalse(viewer.btn_keep.isVisible())
            QTest.keyClick(viewer, Qt.Key_F)
            self.assertTrue(viewer.btn_keep.isVisible())
            viewer.close()
            self.pump(.05)
        missing = gui.Lightbox(self.app, str(self.root / 'missing.png'), self.app)
        class Wheel:
            def position(self): return QPointF(200, 200)
        missing.wheelEvent(Wheel())  # 无效图片不再因访问 _pix.width() 崩溃。
        missing.close()

    def test_scan_error_recovers_controls_without_recording_history(self):
        self.app.scan_q.put(('scan_error', '测试模型加载失败'))
        self.app._poll_queue()
        self.assertIn('扫描失败', self.app.status.text())
        self.assertTrue(self.app.btn_scan.isEnabled())
        self.assertEqual(af.load_history(), [])

    def test_keep_retains_next_photo_and_late_similarity_ignores_removed_paths(self):
        self.app.grid.setCurrentIndex(self.app.model.index(2, 0))
        self.app.mark_current(False)
        self.assertEqual(self.app._current_item()['path'], self.rows[3]['path'])
        self.app._apply_similar([[self.rows[2]['path'], self.rows[3]['path']]])
        self.assertEqual(self.app.similar_groups, [])
        self.app.items = []
        self.app._apply_similar([[self.rows[0]['path'], self.rows[1]['path']]])
        self.assertEqual(self.app.similar_groups, [])
        self.assertFalse(self.app.model.sim_map)

    def test_rule_tester_low_score_matches_scan_and_nonfinite_weight_rejected(self):
        from PySide6.QtWidgets import QTableWidgetItem
        dialog = self.app.build_rule_editor()
        dialog.show_errors = False
        dialog.t_in.setPlainText('频道')
        dialog._run_test()
        self.assertIn('疑似', dialog.t_out.toPlainText())
        table = dialog._pages['ocr_keywords']['table']
        table.setItem(0, 2, QTableWidgetItem('inf'))
        self.assertFalse(dialog.do_save())
        dialog.close()

    def test_thumbnail_reset_retries_failures_and_ignores_old_scan_results(self):
        thumbs = self.app.thumbs
        old_generation = thumbs._generation
        path = self.rows[0]['path']
        thumbs._mark_failed(path)
        self.assertIn(path, thumbs._failed)
        thumbs.clear()
        self.assertNotIn(path, thumbs._failed)
        thumbs._on_store((old_generation, path, None, 0, 0, True))
        self.assertNotIn(path, thumbs._failed)
        thumbs.get(path)
        self.assertTrue(self.pump(until=lambda: path in thumbs._cache))

    def test_theme_and_task_controls(self):
        self.app.toggle_theme()
        self.pump(.4)
        self.assertEqual(self.app.theme, 'dark')
        self.assertEqual(self.app.cfg['ui_theme'], 'dark')
        self.app.open_palette()
        self.assertTrue(self.app._palette.dark)
        self.app._palette.close()
        self.app._file_busy = True
        self.app._sync_actions()
        self.assertFalse(self.app.btn_scan.isEnabled())
        self.assertFalse(self.app.btn_dispose.isEnabled())
        self.app._file_busy = False

    def test_small_window_and_many_folders(self):
        self.app.add_folders([str(self.root / ('长目录名称' + str(i))) for i in range(12)])
        self.app.resize(1080, 680)
        self.pump(.3)
        self.assertEqual((self.app.width(), self.app.height()), (1080, 680))
        self.assertEqual(len(self.app.folder_bar._chips), 12)
        for widget in (self.app.bot, self.app.footer, self.app.detail, self.app.filter_bar):
            point = widget.mapTo(self.app, widget.rect().bottomRight())
            self.assertLess(point.x(), self.app.width())
            self.assertLess(point.y(), self.app.height())

    def test_palette_keyboard_and_repeated_button_toggle(self):
        from PySide6.QtTest import QTest
        self.app.open_palette()
        palette = self.app._palette
        palette.edit.setText('隔离')
        QTest.keyClick(palette.edit, Qt.Key_Escape)
        self.pump(.1)
        self.assertFalse(palette.isVisible())
        self.app.btn_palette.click()
        self.pump(.1)
        self.assertTrue(self.app._palette.isVisible())
        self.app.btn_palette.click()
        self.assertFalse(self.app._palette.isVisible())
        self.app.open_palette()
        palette = self.app._palette
        QTest.keyClick(palette.edit, Qt.Key_K, Qt.ControlModifier)
        self.assertFalse(palette.isVisible())
        self.app.open_palette()
        palette = self.app._palette
        QTest.keyClick(palette.edit, Qt.Key_Down)
        self.assertEqual(palette.list.currentRow(), 1)
        called = []
        palette.cmds = [('演示命令', lambda: called.append(True))]
        palette.edit.setText('演示')
        QTest.keyClick(palette.edit, Qt.Key_Return)
        self.assertEqual(called, [True])
        self.assertFalse(palette.isVisible())

    def test_custom_quarantine_save_scan_exclusion_and_restore(self):
        self.app._quarantine_override = None
        self.app._roots = [str(self.root)]
        custom = self.root / '自定义存储'
        dialog = self.app.build_config()
        dialog.quarantine_path.setText(str(custom))
        self.assertTrue(dialog.validate())
        self.assertEqual(self.app._quarantine_root(), custom)
        self.assertEqual(af.load_config()['quarantine_dir'], str(custom))
        self.app.toggle_check(0)
        self.app.execute_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertTrue((custom / 'manifest.json').exists())
        files = af.gather_images([str(self.root)], self.app.cfg)
        self.assertFalse(any(custom in p.parents for p in files))
        self.assertEqual(af.gather_images([str(custom)], self.app.cfg), [])
        other = self.root / '新的隔离区'
        dialog = self.app.build_config()
        dialog.quarantine_path.setText(str(other))
        dialog.validate()
        self.assertIn(str(custom), self.app.cfg['quarantine_locations'])
        self.assertFalse(any(custom in p.parents for p in af.gather_images([str(self.root)], self.app.cfg)))
        manager = gui.QuarantineDialog(self.app, custom)
        self.app._qdlg = manager
        manager.table.selectRow(0)
        self.assertTrue(manager.btn_rs.isEnabled())
        manager._restore_selected()
        self.assertTrue(self.pump(until=lambda: not self.app._file_busy))
        self.assertTrue(Path(self.rows[0]['path']).exists())
        self.assertEqual(manager.table.rowCount(), 0)
        self.assertFalse(manager.btn_rs.isEnabled())
        self.app._qdlg = None
        manager.close()

    def test_quarantine_setting_validation_and_import(self):
        dialog = self.app.build_config()
        original = copy.deepcopy(self.app.cfg)
        for path in ('relative/path', str(Path(self.root.anchor)), self.rows[0]['path']):
            dialog.quarantine_path.setText(path)
            self.assertFalse(dialog.validate())
            self.assertEqual(self.app.cfg, original)
        data = copy.deepcopy(af.DEFAULT_CONFIG)
        custom = self.root / '导入的隔离目录'
        data['quarantine_dir'] = str(custom)
        filename = self.root / 'custom.json'
        filename.write_text(json.dumps(data), encoding='utf-8')
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(filename), 'json')):
            dialog._import_cfg()
        self.assertEqual(dialog.quarantine_path.text(), str(custom))
        self.app._quarantine_override = None
        self.assertEqual(self.app._quarantine_root(), custom)
        dialog.quarantine_path.clear()
        self.assertTrue(dialog.validate())
        self.assertEqual(self.app.cfg['quarantine_dir'], '')
        self.assertIn(str(custom), self.app.cfg['quarantine_locations'])

    def test_dialog_navigation_history_search_and_escape(self):
        from PySide6.QtTest import QTest
        from dialog_ui import NoticeDialog
        af.append_history(dict(time='2026-10-30 10:00', roots=['演示目录'], total=10, hits=2))
        dialogs = [self.app.build_config(), self.app.build_rule_editor(),
                   gui.HistoryDialog(self.app), gui.QuarantineDialog(self.app, self.root / 'quarantine'),
                   NoticeDialog(self.app, '隔离确认', '示例内容\n' * 25)]
        for theme in ('light', 'dark'):
            if self.app.theme != theme:
                self.app.toggle_theme()
            for dialog in dialogs:
                dialog.show()
                self.pump(.1)
                self.assertTrue(dialog.closeButton.isVisible())
                self.assertTrue(dialog.cancelButton.isVisible() or dialog.yesButton.isVisible())
                for button in (dialog.cancelButton, dialog.yesButton):
                    if button.isVisible():
                        self.assertLessEqual(button.mapTo(dialog, button.rect().bottomRight()).y(), dialog.height())
                QTest.keyClick(dialog, Qt.Key_Escape)
                self.assertFalse(dialog.isVisible())
        settings, rules, history = dialogs[:3]
        settings.navigation.setCurrentRow(2)
        self.assertEqual(settings.page_stack.currentIndex(), 2)
        rules.pivot.setCurrentItem('tester')
        self.assertEqual(rules.navigation.currentRow(), 3)
        self.assertIs(rules.stack.currentWidget(), rules._pages['tester']['page'])
        history.search.setText('不存在')
        self.assertTrue(history.table.isRowHidden(0))
        history.search.setText('演示')
        self.assertFalse(history.table.isRowHidden(0))
        for dialog in dialogs:
            dialog.deleteLater()

    def test_visible_categories_sync_with_compatible_filter_and_global_counts(self):
        for index, label, expected in ((0, '全部待审', 4), (1, '广告', 2), (2, '疑似', 1), (3, '异常', 1)):
            button = self.app.verdict_tabs.buttons[index]
            button.click()
            self.assertEqual(self.app.f_verdict.currentIndex(), index)
            self.assertEqual(self.app.f_verdict.currentText(), label)
            self.assertTrue(button.isChecked())
            self.assertEqual(button.text(), f'{label} {expected}')
            self.assertEqual(self.app.results_scope.text(), f'显示 {expected} / 待审 4')
        self.app.f_verdict.setCurrentIndex(1)
        self.assertTrue(self.app.verdict_tabs.buttons[1].isChecked())
        self.assertEqual(self.app.pill_hit.text(), '待审 4')
        self.assertEqual(self.app.verdict_tabs.buttons[3].text(), '异常 1')

    def test_view_all_checked_then_restore_original_filters(self):
        selected = {self.rows[0]['path'], self.rows[2]['path']}
        self.app.checked.update(selected)
        self.app.f_verdict.setCurrentIndex(2)
        self.app.f_sort.setCurrentIndex(4)
        self.app.f_search.setText('Image')
        self.app.refresh()
        self.assertIn('隐藏 2', self.app.selection_scope.text())
        self.app.btn_selected.click()
        self.assertTrue(self.app._selected_only)
        self.assertEqual({it['path'] for it in self.app.model.items}, selected)
        self.assertEqual(self.app.checked, selected)
        self.assertEqual(self.app.btn_selected.text(), '返回筛选')
        self.app.btn_selected.click()
        self.assertEqual(self.app.f_verdict.currentIndex(), 2)
        self.assertEqual(self.app.f_search.text(), 'Image')
        self.assertEqual(self.app.f_sort.currentIndex(), 4)
        self.assertEqual(self.app.checked, selected)
        self.assertEqual([it['path'] for it in self.app.model.items], [self.rows[1]['path']])

    def test_uncheck_inside_selected_view_removes_only_that_item(self):
        self.app.checked.update((self.rows[0]['path'], self.rows[2]['path']))
        self.app.set_selected_only(True)
        self.app.toggle_check(0)
        self.assertEqual(self.app.checked, {self.rows[2]['path']})
        self.assertEqual([it['path'] for it in self.app.model.items], [self.rows[2]['path']])
        self.app.clear_sel()
        self.assertFalse(self.app.model.items)
        self.assertEqual(self.app._empty.title.text(), '当前没有已选图片')
        self.assertTrue(self.app.btn_selected.isVisible())
        self.app.clear_filters()
        self.assertEqual(len(self.app.model.items), 4)
        self.assertFalse(self.app.checked)

    def test_reset_empty_filters_preserves_selection_and_sort(self):
        self.app.toggle_check(0)
        self.app.f_verdict.setCurrentIndex(3)
        self.app.f_search.setText('does-not-exist')
        self.app.f_sort.setCurrentIndex(1)
        self.app.refresh()
        self.assertEqual(self.app.results_scope.text(), '显示 0 / 待审 4')
        self.assertTrue(self.app.btn_reset_filters.isEnabled())
        self.app.btn_reset_filters.click()
        self.assertEqual(self.app.f_verdict.currentIndex(), 0)
        self.assertEqual(self.app.f_search.text(), '')
        self.assertEqual(self.app.f_sort.currentIndex(), 1)
        self.assertEqual(self.app.checked, {self.rows[0]['path']})
        self.assertEqual(len(self.app.model.items), 4)

    def test_keyboard_selection_is_limited_to_visible_category(self):
        from PySide6.QtTest import QTest
        self.app.toggle_check(0)
        self.app.verdict_tabs.buttons[3].click()
        self.app.grid.setFocus()
        QTest.keyClick(self.app.grid, Qt.Key_A, Qt.ControlModifier)
        self.assertEqual(self.app.checked, {self.rows[0]['path'], self.rows[2]['path']})
        self.assertEqual(self.app.btn_all.text(), '取消全选')
        QTest.keyClick(self.app.grid, Qt.Key_A, Qt.ControlModifier)
        self.assertEqual(self.app.checked, {self.rows[0]['path']})
        QTest.keyClick(self.app.grid, Qt.Key_Space)
        self.assertIn(self.rows[2]['path'], self.app.checked)

    def test_folder_overflow_lists_all_paths_progress_and_safe_removal(self):
        roots = [str(self.root / f'来源相册_{i}') for i in range(12)]
        self.app.add_folders(roots)
        self.app.resize(1080, 680)
        self.pump(.1)
        bar = self.app.folder_bar
        self.assertEqual(len(bar._chips), 12)
        self.assertLessEqual(sum(chip.isVisible() for chip in bar._chips.values()), 3)
        self.assertTrue(bar.btn_more.isVisible())
        dialog = bar.build_more()
        self.assertEqual(dialog.table.rowCount(), 12)
        self.app._folder_totals[roots[0]] = 5
        self.app._folder_done[roots[0]] = 5
        dialog.refresh_sources()
        self.assertEqual(dialog.table.item(0, 0).text(), roots[0])
        self.assertEqual(dialog.table.item(0, 1).text(), '✓ 5/5')
        self.app._scan_active = True
        dialog.refresh_sources()
        self.assertFalse(dialog.remove_buttons[0].isEnabled())
        self.app.remove_folder(roots[0])
        self.assertEqual(len(self.app.get_roots()), 12)
        self.app._scan_active = False
        dialog.refresh_sources()
        dialog.remove_buttons[0].click()
        self.pump(0.05)
        self.assertEqual(len(self.app.get_roots()), 11)
        self.assertEqual(dialog.table.rowCount(), 11)
        dialog.close()
        dialog.deleteLater()

    def test_partial_quarantine_keeps_failed_item_selected(self):
        missing = Path(self.rows[1]['path'])
        missing.unlink()
        self.app._roots = [str(self.root)]
        self.app.checked.update((self.rows[0]['path'], str(missing)))
        errors = []
        self.app._info = lambda title, content: errors.append(content)
        self.app.execute_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertEqual(self.app.checked, {str(missing)})
        self.assertTrue(any(item['path'] == str(missing) for item in self.app.items))
        self.assertFalse(any(item['path'] == self.rows[0]['path'] for item in self.app.items))
        self.assertIn('1 张失败', self.app.status.text())
        self.assertTrue(errors)

    def test_streaming_errors_have_their_own_category_and_reason(self):
        self.app.items = []
        self.app.refresh()
        self.app.scan_q.put(('item', {**self.rows[2], 'reasons': [{'type': 'error', 'label': '解码失败 示例'}]}))
        self.app._poll_queue()
        self.assertEqual(self.app.verdict_tabs.buttons[3].text(), '异常 1')
        self.assertEqual(self.app.verdict_tabs.buttons[2].text(), '疑似 0')
        self.assertGreaterEqual(self.app.f_reason.findText('解码失败'), 0)
        self.app.verdict_tabs.buttons[3].click()
        self.app._flush_preview()
        self.assertIn('解码失败 示例', self.app.info.toPlainText())

    def test_empty_scan_cancel_and_failure_states_are_distinct(self):
        self.app.items = []
        self.app.total_files = 0
        self.app.scan_q.put(('done', None))
        self.app._poll_queue()
        self.assertEqual(self.app._empty.title.text(), '本次扫描没有待审图片')
        self.app.scan_q.put(('cancelled', None))
        self.app._poll_queue()
        self.assertEqual(self.app._empty.title.text(), '扫描已取消')
        self.app.scan_q.put(('scan_error', '目录不可访问'))
        self.app._poll_queue()
        self.assertEqual(self.app._empty.title.text(), '扫描未完成')

    def test_available_logical_screen_and_compact_actions_fit(self):
        from PySide6.QtCore import QRect
        from types import SimpleNamespace
        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 960, 540))
        with patch.object(gui.App, 'screen', return_value=screen):
            compact = gui.App(copy.deepcopy(self.app.cfg))
        compact._quarantine_override = self.root / 'compact-quarantine'
        compact._toast = compact._info = lambda *a, **k: None
        try:
            compact.show()
            self.pump(.2)
            self.assertLessEqual(compact.width(), 960)
            self.assertLessEqual(compact.height(), 540)
            self.assertTrue(compact.btn_more_actions.isVisible())
            for name in ('top_bar', 'bot', 'footer', 'btn_dispose', 'btn_mark', 'btn_keep', 'btn_big'):
                widget = getattr(compact, name)
                p = widget.mapTo(compact, widget.rect().bottomRight())
                self.assertLess(p.x(), compact.width(), name)
                self.assertLess(p.y(), compact.height(), name)
        finally:
            compact.close()
            self.qt.processEvents()

    def test_poll_queue_handles_concurrent_scan_and_disposal_events(self):
        self.app._scan_active = True
        self.app._disposing = True
        self.app.scan_q.put(('cancelled', None))
        self.app.scan_q.put(('disposed', ('quarantine', 1, [], [self.rows[0]['path']],
                                          str(self.app._quarantine_root()), [])))
        self.app._poll_queue()
        self.assertFalse(self.app._scan_active)
        self.assertFalse(self.app._disposing)
        self.assertFalse(any(it['path'] == self.rows[0]['path'] for it in self.app.items))

    def test_theme_toggle_refreshes_segmented_button_text_contrast(self):
        from qfluentwidgets import isDarkTheme
        import cds_tokens as CDST
        self.app.seg_disposal.set_index(0, animate=False)
        before_dark = isDarkTheme()
        before_qss = self.app.btn_dq.styleSheet()
        self.app.toggle_theme()
        self.pump(.1)
        after_dark = isDarkTheme()
        after_qss = self.app.btn_dq.styleSheet()
        self.assertNotEqual(before_dark, after_dark)
        expected_color = CDST.c(after_dark, CDST.T.text)
        self.assertIn(expected_color, after_qss)
        self.assertNotEqual(before_qss, after_qss)

    def test_checkbox_click_with_small_drag_does_not_recheck_card(self):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtCore import QEvent
        path0 = self.app.model.items[0]['path']
        self.app.toggle_check(0)
        self.assertIn(path0, self.app.checked)
        vr = self.app.grid.visualRect(self.app.model.index(0, 0))
        start = QPointF(vr.left() + 20, vr.top() + 20)
        end = QPointF(start.x() + 10, start.y() + 10)
        vp = self.app.grid.viewport()
        self.app.eventFilter(vp, QMouseEvent(QEvent.MouseButtonPress, start, start, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        self.app.eventFilter(vp, QMouseEvent(QEvent.MouseMove, end, end, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        self.app.eventFilter(vp, QMouseEvent(QEvent.MouseButtonRelease, end, end, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.assertNotIn(path0, self.app.checked)
        self.assertFalse(self.app._sel_band.isVisible())

    def test_lightbox_wheel_zoom_direction_and_close_clears_reference(self):
        from PySide6.QtCore import QPoint, QPointF
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        viewer = self.app._big_win
        self.assertTrue(self.pump(until=lambda: viewer._pix is not None, timeout=5))
        center = QPointF(viewer.width() / 2, viewer.height() / 2)

        class Wheel:
            def __init__(self, dy): self._dy = dy
            def angleDelta(self): return QPoint(0, self._dy)
            def position(self): return center

        s0 = viewer.scale
        viewer.wheelEvent(Wheel(120))
        self.assertGreater(viewer.scale, s0)
        s1 = viewer.scale
        viewer.wheelEvent(Wheel(-120))
        self.assertLess(viewer.scale, s1)
        viewer.close()
        self.pump(.05)
        self.assertIsNone(self.app._big_win)

    def test_export_report_handles_oserror_without_crashing(self):
        from PySide6.QtWidgets import QFileDialog
        errors = []
        self.app._info = lambda title, content: errors.append((title, content))
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(self.root / 'locked.csv'), 'csv')), \
                patch('builtins.open', side_effect=PermissionError('file in use')):
            self.app.export_report()
        self.assertTrue(errors and errors[0][0] == '导出失败')

    def test_undo_only_restores_latest_batch_not_older_same_src_and_retries_on_failure(self):
        q_root = self.app._quarantine_root()
        target = Path(self.rows[0]['path'])
        # 第一批：先隔离一次，然后在原位置再放一张同名新图
        old_bytes = target.read_bytes()
        moved, errors, _ = af.apply_quarantine([{'path': str(target)}], [str(self.root)], q_root, lambda _: None)
        self.assertEqual((moved, errors), (1, []))
        Image.new('RGB', (400, 300), (200, 40, 40)).save(target)
        new_bytes = target.read_bytes()
        self.assertNotEqual(old_bytes, new_bytes)

        # 第二批通过工作台隔离，再执行撤销：应只还原第二批，第一批仍保留在隔离区
        self.app._roots = [str(self.root)]
        self.app.checked = {str(target)}
        self.app.model.checked = self.app.checked
        self.app.execute_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertEqual(len(af.list_quarantine(q_root)), 2)

        # 模拟第一次撤销失败 -> 保留 _undo_batch 可重试
        with patch.object(af, 'restore_quarantine_items', return_value=(0, ['占用失败'])):
            self.app.undo_disposal()
            self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertIsNotNone(self.app._undo_batch)
        self.assertTrue(self.app.btn_undo.isEnabled())

        # 第二次真实撤销 -> 仅恢复第二批，第一批历史文件不误还原
        self.app.undo_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing))
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), new_bytes)
        self.assertEqual(len(af.list_quarantine(q_root)), 1)

    def test_remove_folder_clears_items_and_add_folders_dedups_case_insensitive(self):
        sub_a = self.root / 'FolderA'
        sub_b = self.root / 'FolderB'
        sub_a.mkdir()
        sub_b.mkdir()
        pa = sub_a / 'a.jpg'
        pb = sub_b / 'b.jpg'
        Image.new('RGB', (320, 240), (10, 20, 30)).save(pa)
        Image.new('RGB', (320, 240), (30, 20, 10)).save(pb)
        self.app.add_folders([str(sub_a), str(sub_a).lower() + '\\', str(sub_b)])
        self.assertEqual(len(self.app.get_roots()), 2)
        self.app.items = [
            {'path': str(pa), 'verdict': 'ad', 'score': 90, 'reasons': [], 'ocr_text': ''},
            {'path': str(pb), 'verdict': 'ad', 'score': 90, 'reasons': [], 'ocr_text': ''},
        ]
        self.app.checked = {str(pa), str(pb)}
        self.app.model.checked = self.app.checked
        self.app.refresh()
        self.app.remove_folder(str(sub_a))
        self.assertEqual([it['path'] for it in self.app.items], [str(pb)])
        self.assertEqual(self.app.checked, {str(pb)})

    def test_rule_editor_rejects_nonpositive_weight_and_deletes_multiple_rows(self):
        from PySide6.QtWidgets import QTableWidgetItem
        dlg = self.app.build_rule_editor()
        dlg.show_errors = False
        try:
            tbl = dlg._pages['ocr_keywords']['table']
            before_rows = tbl.rowCount()
            dlg._add_row(tbl, True)
            r = tbl.rowCount() - 1
            tbl.setItem(r, 0, QTableWidgetItem('test_kw'))
            tbl.setItem(r, 2, QTableWidgetItem('0'))
            self.assertFalse(dlg.do_save())
            tbl.setItem(r, 2, QTableWidgetItem('1.5'))
            self.assertFalse(dlg.do_save())
            # 选中最后两行验证批量删除
            tbl.clearSelection()
            tbl.selectRow(r)
            tbl.item(r - 1, 0).setSelected(True)
            tbl.item(r, 0).setSelected(True)
            del_btn = next(b for b in dlg._pages['ocr_keywords']['page'].findChildren(gui.TransparentPushButton)
                           if '删除' in b.text())
            del_btn.click()
            self.assertEqual(tbl.rowCount(), before_rows - 1)
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_real_toast_and_compact_command_palette_fit_window(self):
        from cds_widgets import CDSToast, CDSCommandPalette
        CDSToast._stack.clear()
        self.app.resize(640, 480)
        self.pump(.1)
        toast = CDSToast.show(self.app, '一条很长的提示消息用于验证窄窗下不会被裁切出左边界', 'ok')
        self.pump(.05)
        self.assertGreaterEqual(toast.x(), 0)
        self.assertLessEqual(toast.x() + toast.width(), self.app.width())
        self.assertIsNotNone(toast.graphicsEffect())
        toast._done()
        self.pump(.05)
        self.assertNotIn(toast, CDSToast._stack)

        ran = []
        pal = CDSCommandPalette.popup(self.app, [('执行示例', lambda: ran.append(True))])
        self.pump(.05)
        self.assertGreaterEqual(pal.x(), 0)
        self.assertGreaterEqual(pal.y(), 0)
        self.assertLessEqual(pal.x() + pal.width(), self.app.width())
        self.assertLessEqual(pal.y() + pal.height(), self.app.height())
        pal.list.itemClicked.emit(pal.list.item(0))
        self.assertEqual(ran, [True])

    def test_multi_palette_and_three_density_modes_persist(self):
        import cds_tokens as CDST
        from PySide6.QtCore import QSize
        # 默认：宣纸暖陶 2.0 + 紧凑密度
        self.assertEqual(self.app.palette_name, 'atelier')
        self.assertEqual(self.app.density, 'compact')
        self.assertEqual(self.app.grid.gridSize(), QSize(172, 200))

        # 依次切换全部 4 套主题色盘
        for key in CDST.PALETTE_ORDER:
            self.app.set_palette(key)
            self.pump(.05)
            self.assertEqual(CDST.get_palette(), key)
            self.assertEqual(self.app.cfg['ui_palette'], key)
            r, g, b = CDST.accent_rgb(self.app.theme == 'dark')
            self.assertIn(f'{r},{g},{b}', self.app._sel_band.styleSheet())

        # 依次通过 UI 切换三档密度并验证网格和委托尺寸
        for key, expected in (('standard', QSize(204, 242)), ('large', QSize(260, 294)), ('compact', QSize(172, 200))):
            self.app.density_tabs.buttons[key].click()
            self.pump(.05)
            self.assertEqual(self.app.density, key)
            self.assertEqual(self.app.cfg['ui_density'], key)
            self.assertEqual(self.app.grid.gridSize(), expected)
            self.assertTrue(self.app.density_tabs.buttons[key].isChecked())

        # 通过设置弹窗「外观与主题」页修改并保存
        dlg = self.app.build_config()
        try:
            self.assertEqual(dlg.navigation.count(), 4)
            dlg.navigation.setCurrentRow(3)
            dlg.cb_palette.setCurrentIndex(1)  # slate
            dlg.cb_density.setCurrentIndex(1)  # standard
            self.assertTrue(dlg.validate())
            self.assertEqual(self.app.palette_name, 'slate')
            self.assertEqual(self.app.density, 'standard')
            reloaded = af.load_config()
            self.assertEqual(reloaded['ui_palette'], 'slate')
            self.assertEqual(reloaded['ui_density'], 'standard')
        finally:
            dlg.close()
            dlg.deleteLater()
            self.app.set_palette('atelier', save=False)
            self.app.set_density('compact', save=False)

    def test_folder_labels_populated_across_large_done_batch_and_drive_roots(self):
        self.app.items.clear()
        self.app._pending_rows.clear()
        album = self.root / 'AlbumOne'
        sub = album / 'Sub'
        sub.mkdir(parents=True)
        self.app.add_folders([str(album), 'D:\\'])
        self.app.f_verdict.setCurrentIndex(1)  # 扫描中切到「广告」，验证被过滤的「疑似」同样获得 _folder
        for i in range(45):
            verdict = 'ad' if i < 5 else 'suspect'
            p = str(sub / f'img_{i:02d}.jpg')
            self.app.scan_q.put(('item', {'path': p, 'verdict': verdict, 'score': 50,
                                          'reasons': [{'type': 'qr', 'label': '二维码无链接内容'}], 'ocr_text': ''}))
        self.app.scan_q.put(('item', {'path': 'd:\\TopSub\\drive_pic.jpg', 'verdict': 'ad', 'score': 80,
                                      'reasons': [{'type': 'qr', 'label': '二维码含链接 x'}], 'ocr_text': ''}))
        self.app.scan_q.put(('done', None))
        self.app._poll_queue()
        self.assertEqual(len(self.app.items), 46)
        self.assertTrue(all(bool(it.get('_folder')) for it in self.app.items))
        self.assertEqual(self.app.items[0]['_folder'], 'AlbumOne/Sub')
        self.assertEqual(self.app.items[-1]['_folder'], '盘_D/TopSub')

    def test_config_dialog_prunes_removed_folders_and_scan_keeps_valid_cache(self):
        dir_a = self.root / 'KeepDir'
        dir_b = self.root / 'DropDir'
        dir_a.mkdir()
        dir_b.mkdir()
        img_a = dir_a / 'normal_a.jpg'
        img_b = dir_b / 'ad_b.jpg'
        Image.new('RGB', (400, 300), (60, 70, 80)).save(img_a)
        Image.new('RGB', (400, 300), (90, 70, 60)).save(img_b)
        self.app.add_folders([str(dir_a), str(dir_b)])
        self.app.items = [
            {'path': str(img_a), 'verdict': 'suspect', 'score': 30, 'reasons': [{'type': 'qr', 'label': '原因A'}], 'ocr_text': ''},
            {'path': str(img_b), 'verdict': 'ad', 'score': 90, 'reasons': [{'type': 'filename', 'label': '原因B'}], 'ocr_text': ''},
        ]
        self.app.checked = {str(img_a), str(img_b)}
        self.app.model.checked = self.app.checked
        self.app.refresh()
        self.app._reload_reason_filter()

        dlg = self.app.build_config()
        try:
            # 在设置弹窗内移除第二个目录并保存，应自动清理该目录残留结果与勾选
            for i in range(dlg.folder_list.count() - 1, -1, -1):
                if 'DropDir' in dlg.folder_list.item(i).text():
                    dlg.folder_list.takeItem(i)
            self.assertTrue(dlg.validate())
        finally:
            dlg.close()
            dlg.deleteLater()
        self.assertEqual([it['path'] for it in self.app.items], [str(img_a)])
        self.assertEqual(self.app.checked, {str(img_a)})
        self.assertNotIn('原因B', [self.app.f_reason.itemText(i) for i in range(self.app.f_reason.count())])

        # 验证缺少 _last_enable（模拟导入同规则配置后）首次扫描不会误清空签名匹配的缓存
        enable = {'filename': self.app.cfg.get('_enable_filename', True),
                  'shape': self.app.cfg.get('_enable_shape', True),
                  'qr': self.app.cfg['qr']['enabled'],
                  'ocr': self.app.cfg['ocr']['enabled']}
        self.app.cfg.pop('_last_enable', None)
        cache = af.Cache(af.CACHE_PATH)
        self.app._cache = cache
        cache.check_config_version(self.app.cfg, enable)
        st = img_a.stat()
        cache.put(str(img_a), st.st_size, st.st_mtime, 'ad', 88, [{'type': 'filename', 'label': '缓存命中验证'}], '')
        cache.commit()
        self.app.start_scan()
        self.assertTrue(self.pump(until=lambda: not self.app._scan_running(), timeout=5))
        self.assertEqual(self.app._cached_count, 1)
        self.assertEqual(len(self.app.items), 1)
        self.assertEqual(self.app.items[0]['reasons'][0]['label'], '缓存命中验证')

    def test_lightbox_keep_reloads_reasons_and_palette_guards_double_trigger(self):
        from cds_widgets import CDSCommandPalette
        p1 = self.root / 'keep_me.jpg'
        p2 = self.root / 'stay.jpg'
        Image.new('RGB', (400, 300), (20, 40, 60)).save(p1)
        Image.new('RGB', (400, 300), (60, 40, 20)).save(p2)
        self.app.items = [
            {'path': str(p1), 'verdict': 'suspect', 'score': 30, 'reasons': [{'type': 'qr', 'label': '独有原因X'}], 'ocr_text': ''},
            {'path': str(p2), 'verdict': 'ad', 'score': 80, 'reasons': [{'type': 'qr', 'label': '保留原因Y'}], 'ocr_text': ''},
        ]
        self.app.refresh()
        self.app._reload_reason_filter()
        self.assertIn('独有原因X', [self.app.f_reason.itemText(i) for i in range(self.app.f_reason.count())])
        self.app.mark_path(str(p1), False)
        self.assertNotIn('独有原因X', [self.app.f_reason.itemText(i) for i in range(self.app.f_reason.count())])

        calls = []
        pal = CDSCommandPalette.popup(self.app, [('单次触发', lambda: calls.append(1))])
        self.pump(.05)
        item = pal.list.item(0)
        pal.list.itemClicked.emit(item)
        pal.list.itemActivated.emit(item)
        self.assertEqual(calls, [1])

    def test_csv_formula_escape_rule_editor_commit_and_lightbox_state(self):
        import csv
        from PySide6.QtWidgets import QLineEdit
        csv_out = self.root / 'safe_export.csv'
        formula_img = self.root / '=cmd_danger.jpg'
        Image.new('RGB', (360, 260), (80, 40, 40)).save(formula_img)
        self.app.items = [{
            'path': str(formula_img),
            'verdict': 'ad',
            'score': 88,
            'reasons': [{'type': 'ocr', 'label': '@promo\nsecond_line'}],
            'ocr_text': '',
        }]
        self.app.refresh()
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(csv_out), 'csv')):
            self.app.export_report()
        rows = list(csv.reader(csv_out.read_text(encoding='utf-8-sig').splitlines()))
        self.assertEqual(rows[1][0], "'=cmd_danger.jpg")
        self.assertEqual(rows[1][5], "'@promo second_line")

        # 规则管理：单元格处于编辑态尚未按回车时直接点保存，修改不丢失
        dlg = self.app.build_rule_editor()
        try:
            dlg.show()
            self.pump(.05)
            tbl = dlg._pages['filename_rules']['table']
            dlg._add_row(tbl, False)
            last_r = tbl.rowCount() - 1
            cell = tbl.item(last_r, 0)
            tbl.setCurrentItem(cell)
            tbl.editItem(cell)
            self.pump(.05)
            editor = tbl.focusWidget()
            if isinstance(editor, QLineEdit):
                editor.setText('uncommitted_live_pattern')
            else:
                cell.setText('uncommitted_live_pattern')
            self.assertTrue(dlg.do_save())
            self.assertTrue(any(r['pattern'] == 'uncommitted_live_pattern' for r in self.app.cfg['filename_rules']))
        finally:
            dlg.close()
            dlg.deleteLater()

        # Lightbox 按钮状态随标记切换，且 ThumbCache.invalidate 精确驱逐
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        self.pump(.1)
        self.assertEqual(lb.btn_ad.text(), '标记广告 (A)')
        lb._mark(True)
        self.assertEqual(lb.btn_ad.text(), '✓ 已标广告 (A)')
        lb.close()
        self.pump(.05)
        p_str = str(formula_img)
        self.app.thumbs.get(p_str)
        self.assertTrue(self.pump(until=lambda: p_str in self.app.thumbs._cache))
        self.app.thumbs.invalidate([p_str])
        self.assertNotIn(p_str, self.app.thumbs._cache)

    def test_disposal_persistence_clear_sel_sync_and_similar_status_role(self):
        # 1) 分段按钮 setChecked 真正切换模式并持久化，新实例启动自动恢复
        self.app.btn_dr.setChecked(True)
        self.assertEqual(self.app._current_disposal(), 'recycle')
        self.assertEqual(af.load_config()['disposal'], 'recycle')
        app2 = gui.App(af.load_config())
        try:
            self.assertEqual(app2._current_disposal(), 'recycle')
            self.assertTrue(app2.btn_dr.isChecked())
        finally:
            app2.close()
            self.qt.processEvents()
        self.app.btn_dq.setChecked(True)

        # 2) clear_sel 清理 QListView selectionModel，防止 Ctrl 加选重勾旧项
        from PySide6.QtCore import QItemSelection, QItemSelectionModel
        sm = self.app.grid.selectionModel()
        sm.select(QItemSelection(self.app.model.index(0, 0), self.app.model.index(1, 0)),
                  QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        self.assertEqual(len(self.app.checked), 2)
        self.app.clear_sel()
        self.assertFalse(self.app.checked)
        self.assertFalse(sm.selectedRows())

        # 3) _apply_similar 完成后保持 ok 态而非 running 态
        self.app._apply_similar([[self.rows[0]['path'], self.rows[1]['path']]])
        self.assertEqual(self.app._status_role, 'ok')
        self.assertFalse(self.app.dot._timer.isActive())

    def test_cross_machine_import_exact_reason_filter_duplicate_folders_and_lightbox(self):
        from PySide6.QtCore import QPoint, QPointF
        # 1) 跨机不存在盘符的隔离目录配置导入自动回退默认并成功
        foreign_cfg = copy.deepcopy(af.DEFAULT_CONFIG)
        foreign_cfg['quarantine_dir'] = 'Z:\\__missing_drive__\\Isolated'
        foreign_cfg['ui_theme'] = 'dark' if self.app.theme == 'light' else 'light'
        cfg_file = self.root / 'foreign.json'
        cfg_file.write_text(json.dumps(foreign_cfg), encoding='utf-8')
        dlg = self.app.build_config()
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(cfg_file), 'json')):
            dlg._import_cfg()
        self.assertEqual(self.app.cfg['quarantine_dir'], '')
        self.assertEqual(self.app.theme, foreign_cfg['ui_theme'])
        dlg.close()
        dlg.deleteLater()

        # 2) 同名扫描目录自动消歧 & 原因筛选精确匹配（短标签不误筛长标签，OCR 开头规则名正常）
        d1 = self.root / 'GroupA' / 'Photos'
        d2 = self.root / 'GroupB' / 'Photos'
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)
        p1, p2 = d1 / 'a.jpg', d2 / 'b.jpg'
        Image.new('RGB', (400, 300), (80, 90, 100)).save(p1)
        Image.new('RGB', (400, 300), (100, 90, 80)).save(p2)
        self.app._roots = []
        self.app.add_folders([str(d1), str(d2)])
        chip_texts = sorted(c.text() for c in self.app.folder_bar._chips.values())
        self.assertEqual(chip_texts, ['GroupA/Photos', 'GroupB/Photos'])

        self.app.items = [
            {'path': str(p1), 'verdict': 'ad', 'score': 99, 'reasons': [{'type': 'filename', 'label': '推广'}], 'ocr_text': ''},
            {'path': str(p2), 'verdict': 'ad', 'score': 99, 'reasons': [{'type': 'filename', 'label': '推广图'}], 'ocr_text': ''},
        ]
        self.app.refresh()
        self.app._reload_reason_filter()
        self.app.f_reason.setCurrentIndex(self.app.f_reason.findText('推广'))
        self.assertEqual([it['path'] for it in self.app.model.items], [str(p1)])
        self.app.clear_filters()

        # 3) Lightbox 缩小到 < 1.0 与重复按 A 取消标记
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
        center = QPointF(lb.width() / 2, lb.height() / 2)

        class Wheel:
            def __init__(self, dy): self._dy = dy
            def angleDelta(self): return QPoint(0, self._dy)
            def position(self): return center

        lb.wheelEvent(Wheel(-240))
        self.assertLess(lb.scale, 1.0)
        lb._mark(True)
        self.assertIn(str(p1), self.app.checked)
        lb._mark(True)
        self.assertNotIn(str(p1), self.app.checked)
        lb.close()
        self.pump(.05)

    def test_command_palette_closes_on_child_click_and_reopens_cleanly(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent
        self.app.open_palette()
        pal = self.app._palette
        self.pump(.05)
        self.assertTrue(pal.isVisible())
        vp = self.app.grid.viewport()
        pt = QPointF(12, 12)
        ev = QMouseEvent(QEvent.MouseButtonPress, pt, vp.mapToGlobal(pt.toPoint()), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        self.qt.sendEvent(vp, ev)
        self.pump(.05)
        self.assertFalse(pal.isVisible())
        self.app.btn_palette.click()
        self.pump(.05)
        self.assertTrue(self.app._palette.isVisible())
        self.app.btn_palette.click()
        self.assertFalse(self.app._palette.isVisible())

    def test_grid_shortcuts_a_k_and_ctrl_z_respects_text_inputs(self):
        from PySide6.QtTest import QTest
        self.app.grid.setFocus()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        QTest.keyClick(self.app.grid, Qt.Key_A)
        self.pump(.05)
        self.assertIn(self.rows[0]['path'], self.app.checked)
        self.assertEqual(self.app.grid.currentIndex().row(), 1)
        row1_path = self.rows[1]['path']
        QTest.keyClick(self.app.grid, Qt.Key_K)
        self.pump(.05)
        self.assertTrue(all(it['path'] != row1_path for it in self.app.items))

        # Ctrl+Z 在输入框聚焦时不触发隔离撤销，在网格聚焦时触发撤销
        self.app._undo_batch = (str(self.root / 'quarantine'), [self.rows[0]['path']])
        self.app._sync_actions()
        with patch.object(self.app, 'undo_disposal') as undo_mock:
            self.app.f_search.setFocus()
            self.app._shortcut_undo()
            undo_mock.assert_not_called()
            self.app.grid.setFocus()
            self.app._shortcut_undo()
            undo_mock.assert_called_once()

    def test_failure_status_role_logging_and_restore_preserves_ok_role(self):
        self.app.scan_q.put(('disposed', ('quarantine', 0, ['权限不足_A', '文件被占用_B'], [], str(self.app._quarantine_root()), [])))
        self.app._poll_queue()
        self.assertEqual(self.app._status_role, 'danger')
        self.assertIn('权限不足_A', self.app.log.toPlainText())

        self.app.scan_q.put(('disposed', ('quarantine', 1, ['部分失败_C'], [self.rows[0]['path']], str(self.app._quarantine_root()), [])))
        self.app._poll_queue()
        self.assertEqual(self.app._status_role, 'warn')
        self.assertIn('部分失败_C', self.app.log.toPlainText())

        self.app.scan_q.put(('restored', (1, [], None, None, [self.rows[0]['path']])))
        self.app._poll_queue()
        self.assertEqual(self.app._status_role, 'ok')
        self.assertIn('恢复完成', self.app.status.text())

    def test_context_menu_open_big_selects_clicked_row_and_overlays_sync(self):
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        vr2 = self.app.grid.visualRect(self.app.model.index(2, 0))
        from PySide6.QtWidgets import QMenu
        captured_menus = []

        class FakeMenu(QMenu):
            def exec(self, *a, **k):
                captured_menus.append(self)
                return None

        with patch('ad_filter_gui.QMenu', FakeMenu):
            self.app._on_context_menu(vr2.center())
        self.assertTrue(captured_menus)
        act_big = next(a for a in captured_menus[0].actions() if a.text() == '打开大图')
        act_big.trigger()
        self.pump(.1)
        self.assertIsNotNone(self.app._big_win)
        self.assertEqual(self.app._big_win.path, self.app.model.items[2]['path'])
        self.app._big_win.close()
        self.pump(.05)

        # 触发 viewport resize，验证遮罩和空状态几何同步
        self.app.splitter.setSizes([720, 420])
        self.pump(.1)
        vp = self.app.grid.viewport()
        self.assertEqual(self.app._fade_bottom.width(), vp.width())
        self.assertEqual(self.app._fade_bottom.y(), max(0, vp.height() - 28))
        self.assertEqual(self.app._empty.geometry(), self.app.grid.geometry())

    def test_lightbox_rapid_nav_error_message_and_keyboard_zoom(self):
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
        lb._nav(1)
        lb._nav(-1)
        self.assertEqual(lb._enter_anim.duration(), 80)
        self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
        s0 = lb.scale
        lb.keyPressEvent(type('K', (), {'key': lambda s: Qt.Key_Plus})())
        self.assertGreater(lb.scale, s0)
        lb.keyPressEvent(type('K', (), {'key': lambda s: Qt.Key_Minus})())
        self.assertAlmostEqual(lb.scale, s0, places=2)
        lb.keyPressEvent(type('K', (), {'key': lambda s: Qt.Key_Plus})())
        lb.keyPressEvent(type('K', (), {'key': lambda s: Qt.Key_0})())
        self.assertEqual(lb.scale, 1.0)
        lb.close()
        self.pump(.05)

        bad_lb = gui.Lightbox(self.app, str(self.root / 'no_such_image.png'), self.app)
        self.assertTrue(self.pump(until=lambda: bad_lb._load_error is not None, timeout=5))
        bad_lb.grab()  # 触发带错误文本的 paintEvent 不报错
        bad_lb.close()
        self.pump(.05)

    def test_rule_validation_navigates_to_error_config_all_off_and_history_clear(self):
        from PySide6.QtWidgets import QTableWidgetItem
        dlg_r = self.app.build_rule_editor()
        dlg_r.show_errors = False
        try:
            tbl = dlg_r._pages['ocr_keywords']['table']
            tbl.setItem(0, 0, QTableWidgetItem('([broken_regex'))
            self.assertFalse(dlg_r.do_save())
            self.assertIs(dlg_r.stack.currentWidget(), dlg_r._pages['ocr_keywords']['page'])
        finally:
            dlg_r.close()
            dlg_r.deleteLater()

        dlg_c = self.app.build_config()
        try:
            for cb in (dlg_c.cb_fn, dlg_c.cb_shape, dlg_c.cb_qr, dlg_c.cb_ocr):
                cb.setChecked(False)
            self.assertFalse(dlg_c.validate())
        finally:
            dlg_c.close()
            dlg_c.deleteLater()

        af.append_history({'time': '2026-12-13 12:00:00', 'roots': ['测试相册'], 'total': 5, 'hits': 1, 'ad': 1, 'suspect': 0, 'error': 0, 'duration': 0.2})
        dlg_h = gui.HistoryDialog(self.app)
        try:
            dlg_h.search.setText('不存在的关键词')
            self.assertIn('匹配 0 / 共', dlg_h._summary_lbl.text())
            dlg_h._clear_history()
            self.assertEqual(af.load_history(), [])
            self.assertEqual(dlg_h.table.rowCount(), 0)
            self.assertFalse(dlg_h.btn_clear_history.isEnabled())
        finally:
            dlg_h.close()
            dlg_h.deleteLater()

        # 隔离成功且非测试覆盖目录时自动记入 quarantine_locations
        self.app._quarantine_override = None
        custom_q = str(self.root / 'AutoRememberQ')
        self.app.scan_q.put(('disposed', ('quarantine', 1, [], [self.rows[0]['path']], custom_q, [])))
        self.app._poll_queue()
        self.assertIn(custom_q, self.app.cfg['quarantine_locations'])

    def test_command_palette_ignores_disabled_items_and_toast_handles_destroyed_host(self):
        from PySide6.QtWidgets import QWidget
        from cds_widgets import CDSCommandPalette, CDSToast
        CDSToast._stack.clear()
        calls = []
        pal = CDSCommandPalette.popup(self.app, [
            ('可用项', lambda: calls.append('ok'), True),
            ('禁用项', lambda: calls.append('bad'), False),
        ])
        self.pump(.05)
        disabled_item = pal.list.item(1)
        pal.list.itemClicked.emit(disabled_item)
        pal.list.itemActivated.emit(disabled_item)
        self.assertEqual(calls, [])
        self.assertTrue(pal.isVisible())
        pal.close()

        pal_all_disabled = CDSCommandPalette.popup(self.app, [('仅禁用', lambda: None, False)])
        self.assertEqual(pal_all_disabled.list.currentRow(), -1)
        pal_all_disabled.close()

        host = QWidget()
        host.resize(500, 400)
        for i in range(6):
            CDSToast.show(host, f'msg {i}', 'ok')
        active_cnt = sum(1 for t in CDSToast._stack if not t._closing)
        self.assertLessEqual(active_cnt, 4)
        host.deleteLater()
        self.qt.processEvents()
        CDSToast._layout_stack(host)  # 宿主已销毁不应抛 RuntimeError
        CDSToast._stack.clear()

    def test_disposal_preserves_remaining_similar_groups_and_scan_completion_releases_controls(self):
        p0, p1, p2 = self.rows[0]['path'], self.rows[1]['path'], self.rows[2]['path']
        self.app._apply_similar([[p0, p1, p2]])
        self.assertEqual(len(self.app.similar_groups), 1)
        self.app.scan_q.put(('disposed', ('quarantine', 1, [], [p0], str(self.app._quarantine_root()), [])))
        self.app._poll_queue()
        self.assertEqual(self.app.similar_groups, [[p1, p2]])
        self.assertIn(p1, self.app.model.sim_map)
        self.assertIn(p2, self.app.model.sim_map)

        class FinishedThread:
            def is_alive(self): return False
            def join(self, timeout=None): pass

        self.app._scan_active = True
        self.app.scan_thread = FinishedThread()
        self.app.scan_q.put(('done', None))
        self.app._poll_queue()
        self.assertIsNone(self.app.scan_thread)
        self.assertFalse(self.app._scan_running())
        self.assertTrue(self.app.btn_scan.isEnabled())

    def test_preview_switch_clears_stale_pixmap_and_lightbox_has_page_without_topmost(self):
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app._flush_preview()
        self.assertTrue(self.pump(until=lambda: self.app.preview.pixmap() is not None and not self.app.preview.pixmap().isNull()))
        self.app.thumbs.clear()
        with patch.object(self.app._preview_loader, 'request'):
            self.app._pending_preview = self.rows[1]['path']
            self.app._flush_preview()
        pm = self.app.preview.pixmap()
        self.assertTrue(pm is None or pm.isNull())
        self.assertIn('加载', self.app.preview.text())

        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertFalse(bool(lb.windowFlags() & Qt.WindowStaysOnTopHint))
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            lb.grab()
        finally:
            lb.close()
            self.pump(.05)

    def test_quarantine_dialog_search_browse_persist_and_restore_skips_missing(self):
        qdir = self.root / 'q_search'
        qdir.mkdir()
        keep_dst = qdir / 'keep_item.jpg'
        keep_dst.write_bytes(b'keep')
        gone_dst = qdir / 'gone_item.jpg'
        keep_src = self.root / 'orig_keep.jpg'
        gone_src = self.root / 'orig_gone.jpg'
        (qdir / 'manifest.json').write_text(json.dumps({
            'items': [
                {'src': str(keep_src), 'dst': str(keep_dst), 'dst_rel': 'keep_item.jpg', 'time': '2026-12-01 00:00:00'},
                {'src': str(gone_src), 'dst': str(gone_dst), 'dst_rel': 'gone_item.jpg', 'time': '2026-12-01 00:00:01'},
            ]
        }, ensure_ascii=False), encoding='utf-8')

        ext_q = self.root / 'external_q'
        ext_q.mkdir()
        (ext_q / 'manifest.json').write_text(json.dumps({'items': []}), encoding='utf-8')

        dlg = gui.QuarantineDialog(self.app, qdir)
        self.app._qdlg = dlg
        try:
            dlg.table.selectRow(1)
            dlg.search.setText('keep')
            self.assertFalse(dlg.table.isRowHidden(0))
            self.assertTrue(dlg.table.isRowHidden(1))
            self.assertIn('匹配 1 / 共 2', dlg.selection_info.text())
            self.assertEqual(dlg._selected_dsts(), [])  # 被隐藏行已取消选中

            called_dsts = []
            with patch.object(af, 'restore_quarantine_items', side_effect=lambda r, d, l: (called_dsts.extend(d), (1, []))[1]):
                dlg._restore_all()
                self.assertTrue(self.pump(until=lambda: not self.app._file_busy))
            self.assertEqual(called_dsts, [str(keep_dst.resolve())])

            with patch.object(QFileDialog, 'getExistingDirectory', return_value=str(ext_q)):
                dlg._browse_location()
            self.assertIn(str(ext_q.resolve()), self.app.cfg['quarantine_locations'])
        finally:
            self.app._qdlg = None
            dlg.close()
            dlg.deleteLater()

    def test_config_export_validation_and_quarantine_locations_dedup(self):
        dlg = self.app.build_config()
        try:
            dlg.quarantine_path.setText('relative/invalid_q')
            bad_out = self.root / 'bad_export.json'
            with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(bad_out), 'json')):
                dlg._export_cfg()
            self.assertFalse(bad_out.exists())

            dlg.quarantine_path.clear()
            self.app._quarantine_override = None
            self.app.cfg['quarantine_locations'] = [str(self.root / 'Q_Case')]
            dlg.cb_palette.setCurrentIndex(1)
            self.assertTrue(dlg.validate())
            self.assertEqual(len(self.app.cfg['quarantine_locations']), 1)
        finally:
            self.app.set_palette('atelier', save=False)
            dlg.close()
            dlg.deleteLater()

    def test_refresh_clears_pending_rows_and_flush_preserves_sort_focus_and_page_index(self):
        extra = self.root / 'Extra_9.jpg'
        Image.new('RGB', (400, 300), (80, 90, 100)).save(extra)
        extra_item = {'path': str(extra), 'verdict': 'ad', 'score': 50,
                      'reasons': [{'type': 'filename', 'label': '新增'}], 'ocr_text': ''}
        self.app._pending_rows.append(extra_item)
        self.app.refresh()
        self.assertEqual(self.app._pending_rows, [])
        self.assertEqual(len(self.app.model.items), 4)

        self.app.f_sort.setCurrentIndex(4)  # 按分数降序
        self.app.grid.setCurrentIndex(self.app.model.index(1, 0))
        keep_path = self.app._current_item()['path']
        self.app._flush_preview()
        self.app.items.append(extra_item)
        self.app._rebuild_item_index()
        self.app._pending_rows.append(extra_item)
        self.assertTrue(self.app._flush_rows())
        self.assertEqual(self.app._current_item()['path'], keep_path)
        self.assertTrue(self.app.preview_index.text().endswith('/ 5'))

    def test_quarantine_dialog_hidden_rows_not_deleted_and_busy_disables_close(self):
        import threading
        qdir = self.root / 'q_hidden'
        qdir.mkdir()
        alpha_dst = qdir / 'alpha.jpg'
        beta_dst = qdir / 'beta.jpg'
        alpha_dst.write_bytes(b'a')
        beta_dst.write_bytes(b'b')
        (qdir / 'manifest.json').write_text(json.dumps({
            'items': [
                {'src': str(self.root / 'a.jpg'), 'dst': str(alpha_dst), 'dst_rel': 'alpha.jpg', 'time': '2026-12-17 00:00:00'},
                {'src': str(self.root / 'b.jpg'), 'dst': str(beta_dst), 'dst_rel': 'beta.jpg', 'time': '2026-12-17 00:00:01'},
            ]
        }, ensure_ascii=False), encoding='utf-8')
        dlg = gui.QuarantineDialog(self.app, qdir)
        self.app._qdlg = dlg
        try:
            dlg.table.selectAll()
            dlg.search.setText('alpha')
            self.assertEqual(dlg._selected_dsts(), [str(alpha_dst.resolve())])

            gate = threading.Event()
            entered = threading.Event()

            def slow_restore(*_args):
                entered.set()
                gate.wait(2)
                return 0, []

            with patch.object(af, 'restore_quarantine_items', side_effect=slow_restore):
                dlg._restore_selected()
                self.assertTrue(entered.wait(1))
                self.assertFalse(dlg.cancelButton.isEnabled())
                self.assertFalse(dlg.closeButton.isEnabled())
                gate.set()
                self.assertTrue(self.pump(until=lambda: not self.app._file_busy))
            self.assertTrue(dlg.cancelButton.isEnabled())
            self.assertTrue(dlg.closeButton.isEnabled())
        finally:
            self.app._qdlg = None
            dlg.close()
            dlg.deleteLater()

    def test_lightbox_busy_guard_and_selected_only_uncheck_navigation(self):
        p0, p1 = self.rows[0]['path'], self.rows[1]['path']
        self.app.checked.update((p0, p1))
        self.app.set_selected_only(True)
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            self.app._file_busy = True
            lb._mark(True)
            self.assertIn(p0, self.app.checked)
            self.app._file_busy = False
            lb._mark(True)
            self.assertNotIn(p0, self.app.checked)
            self.assertEqual(lb.path, p1)
            lb._mark(True)
            self.pump(.05)
            self.assertIsNone(self.app._big_win)
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(.05)

    def test_card_elide_bidir_detail_metadata_config_thresholds_and_rule_reset(self):
        from PySide6.QtGui import QFont, QFontMetrics
        from PySide6.QtWidgets import QTableWidgetItem
        from PySide6.QtTest import QTest
        fm = QFontMetrics(QFont('Microsoft YaHei UI', 10))
        elided = gui.CardDelegate._elide_bidir('very_long_promotional_banner_image_filename_20261217.jpeg', fm, 110)
        self.assertNotIn('……', elided)
        self.assertLessEqual(fm.horizontalAdvance(elided), 110)
        narrow = gui.CardDelegate._elide_bidir('abcdefg_long_name.png', fm, 50)
        self.assertLessEqual(fm.horizontalAdvance(narrow), 50)

        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app._flush_preview()
        self.assertTrue(self.pump(until=lambda: self.rows[0]['path'] in self.app._dim_cache, timeout=5))
        detail_text = self.app.info.toPlainText()
        self.assertIn('文件信息', detail_text)
        self.assertIn('900 × 600', detail_text)

        dlg = self.app.build_config()
        try:
            dlg.shape_min_side.setValue(420)
            dlg.shape_max_ratio.setValue(10.5)
            dlg.ocr_score_high.setValue(4.5)
            self.assertTrue(dlg.validate())
            self.assertEqual(self.app.cfg['shape']['min_side'], 420)
            self.assertEqual(self.app.cfg['shape']['max_ratio_hard'], 10.5)
            self.assertEqual(self.app.cfg['ocr']['score_high'], 4.5)

            dlg2 = self.app.build_config()
            try:
                it = gui.QListWidgetItem(str(self.root))
                dlg2.folder_list.addItem(it)
                dlg2.folder_list.setCurrentItem(it)
                it.setSelected(True)
                dlg2.folder_list.setFocus()
                QTest.keyClick(dlg2.folder_list, Qt.Key_Delete)
                self.assertEqual(dlg2.folder_list.count(), 0)
            finally:
                dlg2.close()
                dlg2.deleteLater()
        finally:
            dlg.close()
            dlg.deleteLater()

        rdlg = self.app.build_rule_editor()
        try:
            tbl = rdlg._pages['filename_rules']['table']
            tbl.removeRow(0)
            self.assertLess(tbl.rowCount(), len(af.DEFAULT_CONFIG['filename_rules']))
            reset_btn = next(b for b in rdlg._pages['filename_rules']['page'].findChildren(gui.TransparentPushButton)
                             if '恢复默认' in b.text())
            reset_btn.click()
            self.assertEqual(tbl.rowCount(), len(af.DEFAULT_CONFIG['filename_rules']))

            self.app.cfg['ocr']['score_high'] = 2.5
            rdlg.t_in.setPlainText('频道')
            rdlg._run_test()
            self.assertIn('2.5', rdlg.t_out.toPlainText())
        finally:
            rdlg.close()
            rdlg.deleteLater()

    def test_toast_unelide_palette_empty_placeholder_notice_narrow_and_ro_config_save(self):
        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QWidget
        from types import SimpleNamespace
        from cds_widgets import CDSToast, CDSCommandPalette
        from dialog_ui import NoticeDialog

        CDSToast._stack.clear()
        host = QWidget()
        host.resize(260, 320)
        long_msg = '这是一条非常长的提示消息用于检验窄窗口省略与拉宽恢复完整显示效果'
        toast = CDSToast.show(host, long_msg, 'ok')
        self.assertIn('…', toast.lbl.text())
        host.resize(960, 480)
        CDSToast._layout_stack(host)
        self.assertEqual(toast.lbl.text(), long_msg)
        CDSToast.close_for_host(host)
        host.deleteLater()

        pal = CDSCommandPalette.popup(self.app, [('扫描设置', lambda: None)])
        try:
            pal.edit.setText('__no_such_command__')
            self.assertEqual(pal.list.count(), 1)
            self.assertEqual(pal.list.item(0).text(), '未找到匹配命令')
            self.assertEqual(pal.list.currentRow(), -1)
            pal.list.itemClicked.emit(pal.list.item(0))
            self.assertTrue(pal.isVisible())
        finally:
            pal.close()

        narrow_screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 400, 500))
        with patch.object(NoticeDialog, 'screen', return_value=narrow_screen):
            nd = NoticeDialog(None, '窄屏提示', '长文本内容 ' * 20, confirmation=False)
        try:
            self.assertLessEqual(nd.width(), 360)
        finally:
            nd.close()
            nd.deleteLater()

        with patch.object(af, 'save_config', side_effect=PermissionError('read only')):
            self.app.toggle_theme()
            self.app.set_palette('slate')
            self.app.set_density('standard')
            self.app.set_palette('atelier', save=False)
            self.app.set_density('compact', save=False)

    def test_dialogs_enter_key_safety_and_notice_confirm_defaults(self):
        from PySide6.QtWidgets import QDialog
        from PySide6.QtTest import QTest
        from dialog_ui import NoticeDialog, AboutDialog

        qdir = self.root / 'q_enter'
        qdir.mkdir()
        (qdir / 'a.jpg').write_bytes(b'1')
        (qdir / 'manifest.json').write_text(json.dumps({
            'items': [{'src': str(self.root / 'a.jpg'), 'dst': str(qdir / 'a.jpg'), 'time': '2026-12-18 00:00:00'}],
        }), encoding='utf-8')
        qd = gui.QuarantineDialog(self.app, qdir)
        self.app._qdlg = qd
        try:
            qd.show()
            self.qt.processEvents()
            qd.search.setFocus()
            self.qt.processEvents()
            QTest.keyClick(qd.search, Qt.Key_Return)
            self.qt.processEvents()
            self.assertTrue(qd.isVisible())
        finally:
            self.app._qdlg = None
            qd.close()
            qd.deleteLater()

        af.append_history({'time': '2026-12-18 00:00:00', 'roots': ['测试'], 'total': 2, 'hits': 1, 'ad': 1, 'suspect': 0, 'error': 0, 'duration': 0.1})
        hd = gui.HistoryDialog(self.app)
        try:
            hd.show()
            self.qt.processEvents()
            hd.search.setFocus()
            self.qt.processEvents()
            QTest.keyClick(hd.search, Qt.Key_Return)
            self.qt.processEvents()
            self.assertTrue(hd.isVisible())
            hd.search.setText('不存在的历史')
            self.qt.processEvents()
            self.assertTrue(hd._empty_hist_lbl.isVisible())
            self.assertIn('没有匹配', hd._empty_hist_lbl.text())
            hd._clear_history()
            self.assertEqual(hd.search.text(), '')
            self.assertTrue(hd._empty_hist_lbl.isVisible())
            self.assertIn('还没有扫描记录', hd._empty_hist_lbl.text())
        finally:
            hd.close()
            hd.deleteLater()

        cd = self.app.build_config()
        try:
            cd.show()
            self.qt.processEvents()
            self.assertFalse(cd.btn_rm.isEnabled())
            it = gui.QListWidgetItem(str(self.root))
            it.setData(Qt.UserRole, str(self.root))
            it.setToolTip(str(self.root))
            cd.folder_list.addItem(it)
            it.setSelected(True)
            self.assertTrue(cd.btn_rm.isEnabled())
            cd.navigation.setCurrentRow(2)
            self.qt.processEvents()
            cd.quarantine_path.setFocus()
            self.qt.processEvents()
            QTest.keyClick(cd.quarantine_path, Qt.Key_Return)
            self.qt.processEvents()
            self.assertTrue(cd.isVisible())
            cd.navigation.setCurrentRow(1)
            self.qt.processEvents()
            cd.shape_min_side.setFocus()
            self.qt.processEvents()
            QTest.keyClick(cd.shape_min_side, Qt.Key_Return)
            self.qt.processEvents()
            self.assertTrue(cd.isVisible())
        finally:
            cd.close()
            cd.deleteLater()

        rd = self.app.build_rule_editor()
        try:
            rd.show()
            self.qt.processEvents()
            tbl = rd._pages['filename_rules']['table']
            self.assertTrue(tbl.item(0, 0).toolTip())
            tbl.setCurrentCell(0, 0)
            tbl.editItem(tbl.item(0, 0))
            self.qt.processEvents()
            eds = tbl.viewport().findChildren(gui.QLineEdit) if hasattr(gui, 'QLineEdit') else tbl.viewport().findChildren(__import__('PySide6.QtWidgets', fromlist=['QLineEdit']).QLineEdit)
            if eds:
                eds[0].setText('custom_keep_pattern')
            rd._add_row(tbl, False)
            self.qt.processEvents()
            self.assertEqual(tbl.item(0, 0).text(), 'custom_keep_pattern')
            rd.pivot.setCurrentItem('tester')
            self.qt.processEvents()
            rd.t_name.setText('预览_@DemoChannel.jpg')
            rd.t_name.setFocus()
            self.qt.processEvents()
            QTest.keyClick(rd.t_name, Qt.Key_Return)
            self.qt.processEvents()
            self.assertTrue(rd.isVisible())
            self.assertIn('广告', rd.t_out.toPlainText())
        finally:
            rd.close()
            rd.deleteLater()

        nd_ok = NoticeDialog(self.app, '隔离确认', '确认隔离？', confirmation=True)
        try:
            nd_ok.show()
            self.qt.processEvents()
            QTest.keyClick(nd_ok, Qt.Key_Return)
            self.qt.processEvents()
            self.assertEqual(nd_ok.result(), QDialog.Accepted)
        finally:
            nd_ok.deleteLater()

        nd_danger = NoticeDialog(self.app, '彻底删除', '不可恢复，确认删除？', confirmation=True)
        try:
            nd_danger.show()
            self.qt.processEvents()
            QTest.keyClick(nd_danger, Qt.Key_Return)
            self.qt.processEvents()
            self.assertNotEqual(nd_danger.result(), QDialog.Accepted)
        finally:
            nd_danger.close()
            nd_danger.deleteLater()

        ad_dlg = AboutDialog(self.app, af.APP_VERSION)
        try:
            self.assertGreaterEqual(ad_dlg.copy_version_button.minimumWidth(), 84)
        finally:
            ad_dlg.close()
            ad_dlg.deleteLater()

    def test_workbench_checkbox_dblclick_search_pause_selected_exit_and_lightbox_sync(self):
        import threading
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtTest import QTest
        from cds_widgets import CDSCommandPalette

        self.app.show()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.qt.processEvents()
        vr = self.app.grid.visualRect(self.app.model.index(0, 0))
        pt = QPointF(vr.left() + 20, vr.top() + 20)
        vp = self.app.grid.viewport()
        gp = vp.mapToGlobal(pt.toPoint())
        self.qt.sendEvent(vp, QMouseEvent(QEvent.MouseButtonPress, pt, gp, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        self.qt.sendEvent(vp, QMouseEvent(QEvent.MouseButtonRelease, pt, gp, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.qt.sendEvent(vp, QMouseEvent(QEvent.MouseButtonDblClick, pt, gp, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        self.qt.sendEvent(vp, QMouseEvent(QEvent.MouseButtonRelease, pt, gp, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.qt.processEvents()
        self.assertIsNone(self.app._big_win)
        self.assertNotIn(self.rows[0]['path'], self.app.checked)

        # 搜索后按 Enter 立即过滤且 250ms 内 select_all 仅勾选命中项
        self.app.clear_sel()
        self.app.f_search.setText(Path(self.rows[1]['path']).stem)
        self.app.f_search.setFocus()
        self.qt.processEvents()
        QTest.keyClick(self.app.f_search, Qt.Key_Return)
        self.qt.processEvents()
        self.assertFalse(self.app._search_timer.isActive())
        self.app.select_all()
        self.assertEqual(self.app.checked, {self.rows[1]['path']})
        self.app.clear_filters()
        self.app.clear_sel()

        # 空闲态 cancel_scan 不篡改状态；暂停期间状态栏不被日志覆盖且 wave 隐藏
        self.app.set_status('扫描完成')
        self.app.cancel_scan()
        self.assertEqual(self.app.status.text(), '扫描完成')
        self.assertFalse(self.app.cancel.is_set())

        gate = threading.Event()
        dummy_thread = threading.Thread(target=lambda: gate.wait(2), daemon=True)
        dummy_thread.start()
        try:
            self.app.scan_thread = dummy_thread
            self.app._scan_active = True
            self.app.total_files = 10
            self.app._last_progress = 4
            self.app._current_file = self.rows[0]['path']
            self.app._current_root = str(self.root)
            self.app.folder_bar.update_progress()
            self.app.toggle_pause()
            self.assertIn('已暂停', self.app.status.text())
            self.assertEqual(self.app._status_role, 'warn')
            self.assertFalse(self.app.folder_bar.wave.isVisible())
            self.assertEqual(self.app.folder_bar.lbl_current.text(), '已暂停')
        finally:
            gate.set()
            dummy_thread.join(1)
            self.app.scan_thread = None
            self.app._scan_active = False
            self.app.pause.clear()
            self.app.folder_bar.update_progress()

        # 保留当前图片后，详情区立即同步（不残留被移除图片名称）
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app._flush_preview()
        removed_name = Path(self.rows[0]['path']).name
        self.app.mark_current(False)
        self.assertNotEqual(self.app.detail_filename.text(), removed_name)

        # Lightbox 按钮 NoFocus、边界 _can_nav、主窗保留联动以及查看已选处置后自动退回
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            self.assertEqual(lb.btn_keep.focusPolicy(), Qt.NoFocus)
            self.assertEqual(lb.btn_clean.focusPolicy(), Qt.NoFocus)
            self.assertFalse(lb._can_nav(-1))
            self.assertTrue(lb._can_nav(1))
            old_path = lb.path
            self.app.mark_path(old_path, False)
            self.assertNotEqual(lb.path, old_path)
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(.05)

        p_sel = self.app.items[0]['path']
        self.app.checked.clear()
        self.app.checked.add(p_sel)
        self.app.set_selected_only(True)
        self.app.scan_q.put(('disposed', ('quarantine', 1, [], [p_sel], str(self.app._quarantine_root()), [])))
        self.app._poll_queue()
        self.assertFalse(self.app._selected_only)
        self.assertGreater(len(self.app.model.items), 0)

        # 空已选态点击「全部待审」胶囊可直接脱离空视图
        self.app.checked.clear()
        self.app.set_selected_only(True)
        self.assertEqual(self.app.model.rowCount(), 0)
        self.app.verdict_tabs._on_clicked(0)
        self.assertFalse(self.app._selected_only)
        self.assertGreater(self.app.model.rowCount(), 0)

        # 命令面板方向键循环跳过禁用项 + 列表聚焦打字回流
        pal = CDSCommandPalette.popup(self.app, [
            ('命令1', lambda: None, True),
            ('禁用2', lambda: None, False),
            ('命令3', lambda: None, True),
        ])
        try:
            self.pump(.05)
            QTest.keyClick(pal.edit, Qt.Key_Down)
            self.assertEqual(pal.list.currentRow(), 2)
            QTest.keyClick(pal.edit, Qt.Key_Down)
            self.assertEqual(pal.list.currentRow(), 0)
            pal.list.setFocus()
            self.qt.processEvents()
            QTest.keyClick(pal.list, Qt.Key_C)
            self.qt.processEvents()
            self.assertIn('c', pal.edit.text().lower())
        finally:
            pal.close()

        # 隔离区 reload 清旧选区与去重标准化、空搜索提示
        qdir2 = self.root / 'q_reload'
        qdir2.mkdir()
        (qdir2 / 'a.jpg').write_bytes(b'1')
        (qdir2 / 'b.jpg').write_bytes(b'2')
        (qdir2 / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(self.root / 'a.jpg'), 'dst': str(qdir2 / 'a.jpg'), 'time': '2026-12-18 00:00:00'},
            {'src': str(self.root / 'b.jpg'), 'dst': str(qdir2 / 'b.jpg'), 'time': '2026-12-18 00:00:01'},
        ]}), encoding='utf-8')
        qd2 = gui.QuarantineDialog(self.app, Path(str(qdir2) + '\\'))
        self.app._qdlg = qd2
        try:
            qd2.show()
            self.qt.processEvents()
            qd2.table.selectRow(0)
            (qdir2 / 'manifest.json').write_text(json.dumps({'items': [
                {'src': str(self.root / 'b.jpg'), 'dst': str(qdir2 / 'b.jpg'), 'time': '2026-12-18 00:00:01'},
            ]}), encoding='utf-8')
            qd2.reload()
            self.assertEqual(qd2._selected_dsts(), [])
            qd2.search.setText('__not_found__')
            self.assertTrue(qd2._empty_q_lbl.isVisible())
            self.assertIn('没有匹配', qd2._empty_q_lbl.text())
        finally:
            self.app._qdlg = None
            qd2.close()
            qd2.deleteLater()

    def test_lightbox_keep_single_step_and_selected_only_sync(self):
        # 3 图列表保留第 0 张时，仅跳到第 1 张（不双跳）
        p0, p1, p2 = self.rows[0]['path'], self.rows[1]['path'], self.rows[2]['path']
        self.app.items = list(self.rows[:3])
        self.app.refresh()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            lb._mark(False)
            self.pump(0.1)
            self.assertEqual(lb.path, p1)
            # 再保留第 1 张，只剩 p2 时不得提前关闭
            lb._mark(False)
            self.pump(0.1)
            self.assertIsNotNone(self.app._big_win)
            self.assertEqual(lb.path, p2)
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)

        # 查看已选模式下，主窗取消勾选某项，Lightbox 自动同步切到剩余已选项
        self.app.items = list(self.rows[:3])
        self.app.checked.clear()
        self.app.checked.update({p0, p1})
        self.app.set_selected_only(True)
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb2 = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb2._pix is not None, timeout=5))
            self.assertEqual(lb2.path, p0)
            self.app.mark_path(p0, False, toggle_check=True)
            self.pump(0.1)
            self.assertEqual(lb2.path, p1)
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)
            self.app.set_selected_only(False)

    def test_rule_editor_esc_cancels_cell_edit_and_rejects_blank_pattern_with_label(self):
        from PySide6.QtWidgets import QLineEdit, QTableWidgetItem
        from PySide6.QtTest import QTest
        rd = self.app.build_rule_editor()
        try:
            rd.show()
            self.qt.processEvents()
            tbl = rd._pages['filename_rules']['table']
            orig = tbl.item(0, 0).text()
            tbl.setCurrentCell(0, 0)
            tbl.editItem(tbl.item(0, 0))
            self.qt.processEvents()
            eds = tbl.viewport().findChildren(QLineEdit)
            if eds:
                eds[0].setText('temp_unsaved_edit')
            # 编辑态按 Esc 仅取消编辑，不关闭弹窗
            rd._on_escape()
            self.qt.processEvents()
            self.assertTrue(rd.isVisible())
            self.assertEqual(tbl.item(0, 0).text(), orig)
            # 非编辑态按 Esc 正常关闭
            rd._on_escape()
            self.qt.processEvents()
            self.assertFalse(rd.isVisible())
        finally:
            rd.close()
            rd.deleteLater()

        rd2 = self.app.build_rule_editor()
        rd2.show_errors = False
        try:
            tbl2 = rd2._pages['filename_rules']['table']
            r = tbl2.rowCount()
            tbl2.setRowCount(r + 1)
            tbl2.setItem(r, 0, QTableWidgetItem(''))
            tbl2.setItem(r, 1, QTableWidgetItem('有标签无正则'))
            self.assertFalse(rd2.do_save())
        finally:
            rd2.close()
            rd2.deleteLater()

    def test_selected_only_exit_boundary_nav_selection_deselect_config_and_quarantine(self):
        from PySide6.QtTest import QTest
        from PySide6.QtCore import QItemSelection, QItemSelectionModel

        # 查看已选模式下保留最后一张自动退回原筛选
        p0 = self.rows[0]['path']
        self.app.checked.clear()
        self.app.checked.add(p0)
        self.app.f_verdict.setCurrentIndex(1)
        self.app.set_selected_only(True)
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.mark_current(False)
        self.assertFalse(self.app._selected_only)
        self.assertEqual(self.app.f_verdict.currentIndex(), 1)
        self.app.f_verdict.setCurrentIndex(0)

        # 上一张 / 下一张按钮边界禁用
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.assertFalse(self.app.btn_prev.isEnabled())
        self.assertTrue(self.app.btn_next.isEnabled())
        self.app.grid.setCurrentIndex(self.app.model.index(len(self.rows) - 1, 0))
        self.assertTrue(self.app.btn_prev.isEnabled())
        self.assertFalse(self.app.btn_next.isEnabled())

        # 取消全选与反选清理 Qt 选中高亮
        sm = self.app.grid.selectionModel()
        sel = QItemSelection(self.app.model.index(0, 0), self.app.model.index(1, 0))
        sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        self.app.select_all()
        self.assertEqual(len(self.app.checked), len(self.rows))
        self.app.select_all()
        self.assertEqual(len(self.app.checked), 0)
        self.assertEqual(len(sm.selectedRows()), 0)
        self.app.select_all()
        self.app.invert_sel()
        self.assertEqual(len(sm.selectedRows()), 0)

        # ConfigDialog 开关联动禁用与导入不污染不存在的默认隔离目录
        cd = self.app.build_config()
        try:
            cd.cb_shape.setChecked(False)
            cd.cb_ocr.setChecked(False)
            cd.cb_sim.setChecked(False)
            self.assertFalse(cd.shape_min_side.isEnabled())
            self.assertFalse(cd.shape_max_ratio.isEnabled())
            self.assertFalse(cd.ocr_scope.isEnabled())
            self.assertFalse(cd.ocr_score_high.isEnabled())
            self.assertFalse(cd.sim_threshold.isEnabled())
            imp_file = self.root / 'imp_no_q.json'
            imp_file.write_text(json.dumps({'ocr_keywords': [{'pattern': 'demo', 'weight': 1, 'label': '测'}]}), encoding='utf-8')
            fake_missing = self.root / 'never_created_default_q'
            self.app._quarantine_override = fake_missing
            with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(imp_file), 'json')):
                cd._import_cfg()
            self.assertNotIn(af._norm_root(fake_missing), self.app.cfg.get('quarantine_locations', []))
            self.app._quarantine_override = self.root / 'quarantine'
        finally:
            cd.close()
            cd.deleteLater()

        # QuarantineDialog：切目录清搜索、Ctrl+A 不选隐藏行、全丢失还原友好提示、打开目录按钮存在
        qa = self.root / 'qa_dir'
        qb = self.root / 'qb_dir'
        qa.mkdir(); qb.mkdir()
        (qa / 'live.jpg').write_bytes(b'1')
        (qa / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(self.root / 'live.jpg'), 'dst': str(qa / 'live.jpg'), 'time': '2026-12-20 00:00:00'},
            {'src': str(self.root / 'gone.jpg'), 'dst': str(qa / 'gone.jpg'), 'time': '2026-12-20 00:00:01'},
        ]}), encoding='utf-8')
        (qb / 'other.jpg').write_bytes(b'2')
        (qb / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(self.root / 'other.jpg'), 'dst': str(qb / 'other.jpg'), 'time': '2026-12-20 00:00:02'},
        ]}), encoding='utf-8')
        qd = gui.QuarantineDialog(self.app, qa)
        try:
            self.assertTrue(hasattr(qd, 'btn_open_dir'))
            qd.search.setText('gone')
            self.qt.processEvents()
            qd.table.setFocus()
            QTest.keyClick(qd.table, Qt.Key_A, Qt.ControlModifier)
            self.qt.processEvents()
            self.assertEqual([Path(d).name for d in qd._selected_dsts()], ['gone.jpg'])
            infos = []
            orig_info = self.app._info
            self.app._info = lambda t, c: infos.append((t, c))
            try:
                qd._restore_selected()
            finally:
                self.app._info = orig_info
            self.assertTrue(any('已丢失' in c for _, c in infos))
            qd._switch_location(str(qb))
            self.assertEqual(qd.search.text(), '')
            self.assertEqual(qd.table.rowCount(), 1)
            self.assertFalse(qd.table.isRowHidden(0))
        finally:
            qd.close()
            qd.deleteLater()

        # FolderBar 「更多文件夹」全删空提示
        d1 = self.root / 'fb_dir'
        d1.mkdir()
        self.app._roots = [str(d1)]
        self.app.folder_bar.rebuild()
        more_dlg = self.app.folder_bar.build_more()
        try:
            more_dlg.show()
            self.qt.processEvents()
            self.assertFalse(more_dlg.empty_label.isVisible())
            self.app.remove_folder(str(d1))
            more_dlg.refresh_sources()
            self.qt.processEvents()
            self.assertTrue(more_dlg.empty_label.isVisible())
        finally:
            more_dlg.close()
            more_dlg.deleteLater()

    def test_thumb_cache_lifo_eviction(self):
        tc = gui.ThumbCache(max_items=10)
        try:
            tc.stop()  # 停掉工作线程，直接检验队列顺序与上限淘汰
            tc._max_queue = 3
            for i in range(5):
                tc.get(f'img_{i}.jpg')
            queued = [item[2] for item in tc._q]
            self.assertEqual(queued, ['img_2.jpg', 'img_3.jpg', 'img_4.jpg'])
            self.assertNotIn('img_0.jpg', tc._pending)
            self.assertIn('img_4.jpg', tc._pending)
        finally:
            tc.stop()

    def test_glass_engine_blur_refract_ambient_and_surface(self):
        import glass_engine as GE
        from PySide6.QtCore import QPointF, QRectF
        from PySide6.QtGui import QColor, QImage, QPainter

        src = QImage(160, 96, QImage.Format_RGBA8888)
        src.fill(QColor(220, 120, 80))
        p_src = QPainter(src)
        p_src.fillRect(0, 0, 80, 96, QColor(40, 110, 220))
        p_src.end()

        pm = GE.blur_and_refract(src, radius=18.0, saturate=1.32, refract_px=4.5,
                                 tint=QColor(255, 255, 255, 120), corner_radius=14.0)
        self.assertFalse(pm.isNull())
        self.assertEqual((pm.width(), pm.height()), (160, 96))
        # 验证模糊后边界处存在颜色混合过渡（既不是纯蓝也不是纯橙）
        mid_col = pm.toImage().pixelColor(80, 48)
        self.assertGreater(mid_col.red(), 60)
        self.assertGreater(mid_col.blue(), 60)

        # 验证空图与 offscreen DWM 调用安全降级
        self.assertTrue(GE.blur_and_refract(QImage()).isNull())
        self.assertIsInstance(GE.apply_window_glass(self.app, True, backdrop=True), bool)

        # 验证环境光网画布缓存与含光标动态高光的玻璃表面绘制
        for dark in (False, True):
            canvas = QImage(240, 160, QImage.Format_ARGB32_Premultiplied)
            cp = QPainter(canvas)
            GE.paint_ambient_canvas(cp, QRectF(0, 0, 240, 160), dark)
            GE.paint_glass_surface(
                cp, QRectF(16, 16, 208, 128), dark,
                radius=14.0, cursor_pos=QPointF(90, 60),
                accent_rgb=(220, 110, 72), backdrop_pix=pm, elevated=True,
            )
            cp.end()
            self.assertFalse(canvas.isNull())

    def test_v111_interaction_fixes_workbench_dialogs_and_safe_move(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtTest import QTest
        from cds_widgets import CDSCommandPalette

        # 1) 查看已选非空态下点击「全部待审」或「疑似」均立即退出查看已选并切换目标分类
        p0, p1 = self.rows[0]['path'], self.rows[1]['path']
        self.app.checked.clear()
        self.app.checked.add(p0)
        self.app.set_selected_only(True)
        self.assertEqual(self.app.model.rowCount(), 1)
        self.app.verdict_tabs._on_clicked(0)
        self.assertFalse(self.app._selected_only)
        self.assertEqual(self.app.model.rowCount(), len(self.rows))
        self.app.checked.add(p0)
        self.app.set_selected_only(True)
        self.app.verdict_tabs._on_clicked(2)
        self.assertFalse(self.app._selected_only)
        self.assertEqual(self.app.f_verdict.currentIndex(), 2)
        self.assertTrue(all(it['verdict'] == 'suspect' for it in self.app.model.items))
        self.app.clear_filters()

        # 2) 文件忙态拒绝打开大图；mark_current(True) 同步 Lightbox 按钮文案
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app._file_busy = True
        self.app.open_big()
        self.assertIsNone(self.app._big_win)
        self.app._file_busy = False

        # 3) mark_current(False) 同步在 refresh 前清理过期相似组
        self.app._apply_similar([[p0, p1]])
        self.assertEqual(len(self.app.similar_groups), 1)
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.mark_current(False)
        self.assertEqual(self.app.similar_groups, [])
        self.assertEqual(self.app.model.sim_map, {})
        self.app.items = list(self.rows)
        self.app.refresh()

        # 4) _refresh_detail_text 文本不变时不重置用户选区
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app._refresh_detail_text(self.rows[0])
        cur = self.app.info.textCursor()
        cur.setPosition(0)
        cur.movePosition(cur.MoveOperation.Right, cur.MoveMode.KeepAnchor, 4)
        self.app.info.setTextCursor(cur)
        self.app._refresh_detail_text(self.rows[0])
        self.assertEqual(self.app.info.textCursor().selectedText(), cur.selectedText())

        # 5) 搜索框按 Esc 清空，空时交还焦点给 grid
        self.app.f_search.setText('Image_1')
        self.app.f_search.setFocus()
        self.qt.processEvents()
        QTest.keyClick(self.app.f_search, Qt.Key_Escape)
        self.qt.processEvents()
        self.assertEqual(self.app.f_search.text(), '')
        QTest.keyClick(self.app.f_search, Qt.Key_Escape)
        self.qt.processEvents()
        self.assertTrue(self.app.grid.hasFocus())

        # 6) FolderBar 空闲隐藏 lbl_current；扫描中 _scroll 保持可用而禁用 chip.btn_x
        d_fb = self.root / 'fb_keep'
        d_fb.mkdir()
        self.app.add_folders([str(d_fb)])
        self.app.folder_bar.update_progress()
        self.assertFalse(self.app.folder_bar.lbl_current.isVisible())
        self.app._scan_active = True
        self.app._sync_actions()
        self.assertTrue(self.app.folder_bar._scroll.isEnabled())
        self.assertTrue(all(not chip.btn_x.isEnabled() for chip in self.app.folder_bar._chips.values()))
        self.app._scan_active = False
        self.app._sync_actions()

        # 7) Lightbox：非热区按下移入边缘松开不误翻页、纯净模式触发 _ensure_detail、btn_ad >= 132
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            self.assertGreaterEqual(lb.btn_ad.width(), 132)
            orig_path = lb.path
            # 在中央按下，移动小于死区后在右热区松开，不应触发翻页
            mid = QPointF(lb.width() / 2, lb.height() / 2)
            edge = QPointF(lb.width() - 10, lb.height() / 2)
            lb.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, mid, mid, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            lb.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, edge, edge, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
            self.assertEqual(lb.path, orig_path)
            with patch.object(lb, '_ensure_detail') as ensure_mock:
                lb.toggle_controls()
                ensure_mock.assert_called_once()
                lb.toggle_controls()
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)

        # 8) ConfigDialog 自动剥离 Windows 双引号路径 + FolderDropList Delete 同步 btn_rm
        quoted_q = self.root / 'quoted_qdir'
        data_q = {'quarantine_dir': f'"{quoted_q}"'}
        gui.ConfigDialog._validate_quarantine(data_q)
        self.assertEqual(data_q['quarantine_dir'], str(quoted_q.resolve()))

        cd = self.app.build_config()
        try:
            it_q = gui.QListWidgetItem(str(d_fb))
            it_q.setData(Qt.UserRole, str(d_fb))
            cd.folder_list.addItem(it_q)
            it_q.setSelected(True)
            self.assertTrue(cd.btn_rm.isEnabled())
            cd.folder_list.setFocus()
            QTest.keyClick(cd.folder_list, Qt.Key_Delete)
            self.qt.processEvents()
            self.assertFalse(cd.btn_rm.isEnabled())
        finally:
            cd.close()
            cd.deleteLater()

        # 9) RuleEditorLite 切页前自动提交单元格编辑
        rd = self.app.build_rule_editor()
        try:
            rd.show()
            self.qt.processEvents()
            tbl = rd._pages['filename_rules']['table']
            tbl.setCurrentCell(0, 0)
            tbl.editItem(tbl.item(0, 0))
            self.qt.processEvents()
            from PySide6.QtWidgets import QLineEdit
            eds = tbl.viewport().findChildren(QLineEdit)
            if eds:
                eds[0].setText('committed_on_tab_switch')
            rd.navigation.setCurrentRow(1)
            self.qt.processEvents()
            self.assertEqual(tbl.item(0, 0).text(), 'committed_on_tab_switch')
        finally:
            rd.close()
            rd.deleteLater()

        # 10) QuarantineDialog 同目录浏览清旧搜索 + 双击丢失项安全提示
        qa = self.root / 'q_same_dir'
        qa.mkdir()
        (qa / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(self.root / 'lost.jpg'), 'dst': str(qa / 'lost.jpg'), 'time': '2026-12-20 00:00:00'},
        ]}), encoding='utf-8')
        qd = gui.QuarantineDialog(self.app, qa)
        try:
            qd.search.setText('old_query')
            with patch.object(QFileDialog, 'getExistingDirectory', return_value=str(qa)):
                qd._browse_location()
            self.assertEqual(qd.search.text(), '')
            toasts = []
            orig_toast = self.app._toast
            self.app._toast = lambda msg, ok=True: toasts.append((msg, ok))
            try:
                qd._open_entry_file(0)
            finally:
                self.app._toast = orig_toast
            self.assertTrue(any('丢失' in m and not ok for m, ok in toasts))
        finally:
            qd.close()
            qd.deleteLater()

        # 11) 命令面板空格分词匹配 + 外部点击吞掉事件防穿透 + 关闭后归还焦点
        self.app.activateWindow()
        self.app.grid.setFocus()
        self.qt.processEvents()
        pal = CDSCommandPalette.popup(self.app, [
            ('扫描设置', lambda: None, True, ''),
            ('全选 / 取消全选', lambda: None, True, 'Ctrl+A'),
        ])
        try:
            pal.edit.setText('扫 设')
            self.assertEqual(pal.list.count(), 1)
            self.assertEqual(pal.list.item(0).text(), '扫描设置')
            vp = self.app.grid.viewport()
            pt = QPointF(10, 10)
            ev = QMouseEvent(QEvent.MouseButtonPress, pt, vp.mapToGlobal(pt.toPoint()),
                             Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            consumed = pal.eventFilter(vp, ev)
            self.assertTrue(consumed)
            self.assertFalse(pal.isVisible())
        finally:
            pal.close()
        self.qt.processEvents()
        self.assertTrue(self.app.grid.hasFocus())

        # 12) ad_filter._safe_move 通用异常不得误删原本存在的目标文件
        s_file = self.root / 'sm_src.jpg'
        d_file = self.root / 'sm_dst.jpg'
        s_file.write_bytes(b'src_data')
        d_file.write_bytes(b'existing_dst_data')
        with patch.object(af.shutil, 'move', side_effect=OSError('simulated failure')):
            with self.assertRaises(OSError):
                af._safe_move(s_file, d_file)
        self.assertTrue(d_file.exists())
        self.assertEqual(d_file.read_bytes(), b'existing_dst_data')

    def test_v111_1_glass_and_interaction_fixes(self):
        from PySide6.QtCore import QEvent, QItemSelection, QItemSelectionModel, QPointF
        from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent, QPainter, QPixmap
        from PySide6.QtTest import QTest
        import glass_engine as GE
        from dialog_ui import AboutDialog

        # 1) paint_glass_surface 有 backdrop_pix 时不再叠加二次不透明 fill_color（透光融合真实背景）
        bp = QPixmap(120, 60)
        bp.fill(QColor(24, 180, 96))
        out = QImage(120, 60, QImage.Format_ARGB32_Premultiplied)
        out.fill(QColor(0, 0, 0))
        painter = QPainter(out)
        GE.paint_glass_surface(
            painter, out.rect(), False, radius=8.0,
            fill_color=QColor(250, 20, 20, 255),  # 若被二次覆盖，中心将变成纯红
            backdrop_pix=bp, top_specular=False, draw_border=False,
        )
        painter.end()
        mid_c = out.pixelColor(60, 30)
        self.assertGreater(mid_c.green(), 140)
        self.assertLess(mid_c.red(), 100)

        # 2) GlassPointerTracker 跨子控件同步高光 + glass_menu_qss 有效
        self.assertIn('QMenu::item:selected', GE.glass_menu_qss(True))
        self.assertIn('QMenu::item:selected', GE.glass_menu_qss(False))
        child_btn = self.app.btn_add
        gp = child_btn.mapToGlobal(child_btn.rect().center())
        self.app._glass_tracker._dispatch_global(QPointF(gp))
        self.assertIsNotNone(self.app.top_bar._cursor_pos)
        self.app._glass_tracker._clear_all()
        self.assertEqual(self.app.top_bar._glow_target, 0.0)

        # 3) start_scan 重置 total_files（收集阶段不残留旧总数）
        scan_dir = self.root / 'scan_reset_dir'
        scan_dir.mkdir()
        self.app._roots = [str(scan_dir)]
        self.app.total_files = 999
        orig_worker = af.scan_worker
        gate = __import__('threading').Event()
        def _blocked_worker(roots, cfg, enable, cache, out_q, cancel, pause=None):
            gate.wait(2.0)
            out_q.put(('cancelled', None))
        with patch.object(af, 'scan_worker', _blocked_worker):
            self.app.start_scan()
            self.assertEqual(self.app.total_files, 0)
            # 4) 扫描暂停且无 _current_file 时 FolderBar 仍显示「已暂停」
            self.app._current_file = None
            self.app.pause.set()
            self.app.folder_bar.update_progress()
            self.assertEqual(self.app.folder_bar.lbl_current.text(), '已暂停')
            self.assertTrue(self.app.folder_bar.lbl_current.isVisible())
            self.app.pause.clear()
            gate.set()
            self.pump(until=lambda: not self.app._scan_running(), timeout=5)
        self.assertIs(af.scan_worker, orig_worker)

        # 5) 重复移除已不存在的目录不重复弹 Toast
        d_rm = self.root / 'dup_rm_dir'
        d_rm.mkdir()
        self.app._roots = [str(d_rm)]
        toasts = []
        orig_toast = self.app._toast
        self.app._toast = lambda msg, ok=True: toasts.append((msg, ok))
        try:
            self.app.remove_folder(str(d_rm))
            self.app.remove_folder(str(d_rm))
        finally:
            self.app._toast = orig_toast
        self.assertEqual(len(toasts), 1)

        # 6) _flush_rows 首批到达自动选中第 0 项
        self.app.items = []
        self.app.model.reset_items([])
        self.app.refresh()
        self.app._pending_rows = list(self.rows[:2])
        self.app._flush_rows()
        self.assertEqual(self.app.grid.currentIndex().row(), 0)

        # 7) 框选拖拽途中不提前写入 checked
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.clear_sel()
        self.app._band_dragging = True
        sm = self.app.grid.selectionModel()
        sel = QItemSelection(self.app.model.index(0, 0), self.app.model.index(1, 0))
        sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        self.assertEqual(len(self.app.checked), 0)
        self.app._band_dragging = False
        self.app.clear_sel()

        # 8) 搜索框 Ctrl+Z 触发 ShortcutOverride 放行文本撤销
        ov = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Z, Qt.ControlModifier)
        handled = self.app._search_esc_filter.eventFilter(self.app.f_search, ov)
        self.assertTrue(handled)
        self.assertTrue(ov.isAccepted())

        # 9) 「查看已选」态隐藏 ReviewCategories 滑块，退出后恢复
        self.app.checked.add(self.rows[0]['path'])
        self.app.set_selected_only(True)
        self.pump(0.05)
        self.assertFalse(self.app.verdict_tabs._indicator.isVisible())
        self.assertFalse(any(b.isChecked() for b in self.app.verdict_tabs.buttons))
        self.app.verdict_tabs._on_clicked(0)
        self.pump(0.05)
        self.assertFalse(self.app._selected_only)
        self.assertTrue(self.app.verdict_tabs._indicator.isVisible())
        self.assertTrue(self.app.verdict_tabs.buttons[0].isChecked())

        # 10) Lightbox：普通筛选隐藏当前图自动切换 + scale<=1 拖拽不锁抓手 + Home 边界不重载
        self.app.f_verdict.setCurrentIndex(0)
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            # rows[0] 是 ad，切到 suspect 分类后自动切至 rows[1]
            self.app.f_verdict.setCurrentIndex(2)
            self.pump(0.05)
            self.assertEqual(lb.path, self.rows[1]['path'])
            # scale == 1.0 时中央按下不进入平移拖拽
            mid = QPointF(lb.width() / 2, lb.height() / 2)
            lb.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, mid, mid, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            self.assertIsNone(lb._drag_start)
            # 已在首张按 Home 不重载
            with patch.object(lb, '_load') as load_mock:
                lb.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Home, Qt.NoModifier))
                load_mock.assert_not_called()
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)
            self.app.f_verdict.setCurrentIndex(0)

        # 11) ConfigDialog 关闭相似聚类清空主界面残留相似组 + 重复添加目录提示
        self.app._apply_similar([[self.rows[0]['path'], self.rows[3]['path']]], update_status=False)
        self.assertEqual(len(self.app.similar_groups), 1)
        cd = self.app.build_config()
        try:
            cd_toasts = []
            cd.show_toast = lambda txt, kind='ok': cd_toasts.append((txt, kind))
            dup_dir = self.root / 'dup_cfg_dir'
            dup_dir.mkdir()
            with patch.object(QFileDialog, 'getExistingDirectory', return_value=str(dup_dir)):
                cd._add()
                cd._add()
            self.assertTrue(any('已在列表中' in t for t, _ in cd_toasts))
            cd.cb_sim.setChecked(False)
            self.assertTrue(cd.validate())
            self.assertEqual(self.app.similar_groups, [])
        finally:
            cd.close()
            cd.deleteLater()

        # 12) RuleEditorLite 切页无重复提交、切到 tester 自动重算、删除按钮随选区联动
        rd = self.app.build_rule_editor()
        try:
            rd.show()
            self.qt.processEvents()
            pg = rd._pages['filename_rules']
            tbl = pg['table']
            tbl.clearSelection()
            tbl.setCurrentCell(-1, -1)
            pg['sync_del']()
            self.assertFalse(pg['btn_del'].isEnabled())
            tbl.selectRow(0)
            self.qt.processEvents()
            self.assertTrue(pg['btn_del'].isEnabled())
            with patch.object(rd, '_commit_all_edits', wraps=rd._commit_all_edits) as c_mock:
                rd.navigation.setCurrentRow(1)
                self.assertEqual(c_mock.call_count, 1)
            rd.t_in.setPlainText('免费发布 关注我的频道 t.me/demo')
            rd.navigation.setCurrentRow(3)
            self.assertIn('广告', rd.t_out.toPlainText())
        finally:
            rd.close()
            rd.deleteLater()

        # 13) HistoryDialog / QuarantineDialog 搜索框 Esc 优先清空 + History Ctrl+C + 隔离区隐藏项提示
        af.append_history(dict(time='2026-12-21 12:00:00', roots=['相册A'], total=12, hits=3, ad=2, suspect=1, error=0, duration=True))
        hd = gui.HistoryDialog(self.app)
        try:
            hd.show()
            self.qt.processEvents()
            self.assertEqual(hd.table.item(0, 4).text(), 'True')
            hd.search.setText('相册A')
            hd.search.setFocus()
            self.qt.processEvents()
            hd._on_escape()
            self.assertTrue(hd.isVisible())
            self.assertEqual(hd.search.text(), '')
            hd.table.selectRow(0)
            hd.table.setCurrentCell(0, 0)
            hd.eventFilter(hd.table, QKeyEvent(QEvent.KeyPress, Qt.Key_C, Qt.ControlModifier))
            self.assertIn('相册A', QApplication.clipboard().text())
            hd._on_escape()
            self.assertFalse(hd.isVisible())
        finally:
            hd.close()
            hd.deleteLater()

        qh = self.root / 'q_hidden_hint'
        qh.mkdir()
        (qh / 'alpha.jpg').write_bytes(b'1')
        (qh / 'beta.jpg').write_bytes(b'2')
        (qh / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(self.root / 'alpha.jpg'), 'dst': str(qh / 'alpha.jpg'), 'time': '2026-12-21 00:00:00'},
            {'src': str(self.root / 'beta.jpg'), 'dst': str(qh / 'beta.jpg'), 'time': '2026-12-21 00:00:01'},
        ]}), encoding='utf-8')
        qd = gui.QuarantineDialog(self.app, qh)
        try:
            qd.show()
            self.qt.processEvents()
            qd.search.setText('alpha')
            self.qt.processEvents()
            self.assertEqual(qd.btn_ra.text(), '全部还原 (2)')
            asks = []
            orig_ask = self.app._ask
            self.app._ask = lambda t, c: asks.append((t, c)) or False
            try:
                qd._restore_all()
            finally:
                self.app._ask = orig_ask
            self.assertTrue(any('搜索隐藏的 1 项' in c for _, c in asks))
        finally:
            qd.close()
            qd.deleteLater()

        # 14) AboutDialog 切换主题同步超链接颜色
        ab = AboutDialog(self.app, af.APP_VERSION)
        try:
            ab._last_link_info = ('https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases', '查看新版发行页')
            ab.update_link.show()
            self.app.toggle_theme()
            ab.refresh_custom_theme()
            expected_col = gui.CDST.c(gui.isDarkTheme(), gui.CDSTT.clay)
            self.assertIn(expected_col, ab.update_link.text())
        finally:
            ab.close()
            ab.deleteLater()
            if self.app.theme != 'light':
                self.app.toggle_theme()

        # 15) toggle_check 在搜索防抖未触发时，已过滤出的旧行不误勾新行，仍可见的项精准勾选
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.clear_sel()
        self.app.f_search.setText('Image_2')
        self.app._search_timer.start()
        target_p = self.rows[0]['path']
        self.app.toggle_check(0)
        self.assertNotIn(self.rows[2]['path'], self.app.checked)
        self.assertNotIn(target_p, self.app.checked)
        self.app.clear_filters()
        self.app.f_search.setText('Image_')
        self.app._search_timer.start()
        self.app.toggle_check(0)
        self.assertIn(target_p, self.app.checked)
        self.app.clear_filters()
        self.app.clear_sel()

        # 16) qfluentwidgets 样式表管理器防嵌套崩溃与弱引用防泄漏
        from qfluentwidgets.common import style_sheet as _ss
        def _compose_depth(obj):
            if isinstance(obj, _ss.StyleSheetCompose):
                return 1 + max((_compose_depth(s) for s in obj.sources), default=0)
            return 0
        for _ in range(10):
            gui.setThemeColor('#C85A34')
        max_depth = max((_compose_depth(v) for v in _ss.styleSheetManager.widgets.values()), default=0)
        self.assertLessEqual(max_depth, 1)
        import gc, weakref
        from PySide6.QtCore import QCoreApplication
        tmp_dlg = gui.WorkbenchDialog(self.app)
        tmp_refs = [weakref.ref(w) for w in [tmp_dlg] + list(tmp_dlg.findChildren(gui.QWidget))]
        tmp_dlg.close()
        tmp_dlg.deleteLater()
        del tmp_dlg
        self.qt.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        gc.collect()
        mgr_keys = list(_ss.styleSheetManager.widgets.keys())
        self.assertFalse(any((r() is not None and r() in mgr_keys) for r in tmp_refs))

    def test_v111_2_ui_polish_empty_state_lightbox_and_uniform_styles(self):
        import re
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QImage, QPainter
        import cds_tokens as CDST
        import glass_engine as GE
        from cds_widgets import CDSToast
        from dialog_ui import AboutDialog

        # 1) 空状态文案在各常见宽度下绝不裁切
        cases = [
            ('开始一次图片审查', '添加本地文件夹，或把文件夹拖入窗口。\n所有识别均在本机完成。'),
            ('没有符合筛选条件的图片', '调整判定、命中原因或路径搜索。\n隐藏的已选图片仍保留在待处置集合中。'),
            ('本次扫描没有待审图片', '本次扫描 1234 张图片。可重新扫描或添加其他文件夹。'),
            ('扫描已取消', '已处理 120/500 张，已产生的待审结果和勾选予以保留。'),
            ('扫描未完成', '检查扫描目录和错误提示后重试；已产生的结果仍可审查。'),
            ('已添加 3 个文件夹', '点击“开始扫描”，广告、疑似和异常图片会显示在这里。'),
        ]
        self.app.items = []
        self.app.refresh()
        self.app.show()
        for width in (920, 1280, 1440):
            self.app.resize(width, 760)
            self.pump(0.08)
            for title, desc in cases:
                self.app._empty.show()
                self.app._empty.title.setText(title)
                self.app._empty.desc.setText(desc)
                self.app._empty.sync_layout()
                self.qt.processEvents()
                dw = self.app._empty.desc.width()
                dh = self.app._empty.desc.height()
                need_h = self.app._empty.desc.heightForWidth(dw)
                self.assertGreaterEqual(dh, need_h, f'w={width} desc={desc!r} dh={dh} need={need_h}')
                self.assertLessEqual(self.app._empty.desc.geometry().bottom(), self.app._empty._card.height())

        # 2) Lightbox._draw_chrome 绘制带证据图片时无 NameError 且成功画出证据胶囊
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            img = QImage(lb.width(), lb.height(), QImage.Format_ARGB32_Premultiplied)
            img.fill(0)
            p = QPainter(img)
            lb._draw_chrome(p)
            p.end()
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)

        # 3) 胶囊徽标圆角 <= 高度一半（杜绝 Qt 退化为直角方框）
        for name in ('status_pill', 'pill_hit', 'pill_sel', 'detail_badge'):
            w = getattr(self.app, name)
            m = re.search(r'border-radius:\s*(\d+(?:\.\d+)?)px', w.styleSheet())
            self.assertIsNotNone(m, f'{name} 缺少 border-radius')
            self.assertLessEqual(float(m.group(1)), w.height() / 2.0 + 0.01,
                                 f'{name} radius={m.group(1)} h={w.height()}')

        # 4) 4 套色盘 × 深/浅 × 删除态 PrimaryPushButton 图标色与文字色同步
        for pal in CDST.PALETTE_ORDER:
            self.app.set_palette(pal, save=False)
            for dark in (False, True):
                if (self.app.theme == 'dark') != dark:
                    self.app.toggle_theme()
                    self.pump(0.05)
                expected_fg = CDST.c(dark, CDST.T.text_on_clay)
                self.assertEqual(self.app.btn_scan.property('adIconColor'), expected_fg)
                self.app.seg_disposal.set_index(0, animate=False)
                self.app._update_count_label()
                self.assertEqual(self.app.btn_dispose.property('adIconColor'), expected_fg)
                self.app.seg_disposal.set_index(2, animate=False)
                self.app._update_count_label()
                self.assertEqual(self.app.btn_dispose.property('adIconColor'), '#ffffff')
        if self.app.theme != 'light':
            self.app.toggle_theme()
        self.app.set_palette('atelier', save=False)
        self.app.seg_disposal.set_index(0, animate=False)

        # 5) 展开操作日志时 CDSToast 自动避让 footer 与 log 区域
        CDSToast.close_for_host(self.app)
        self.app.resize(1280, 800)
        self.app.btn_log.setChecked(True)
        self.pump(0.08)
        toast = CDSToast.show(self.app, '避让测试提示', 'ok')
        self.pump(0.05)
        self.assertLessEqual(toast.y() + toast.height(), self.app.footer.y())
        CDSToast.close_for_host(self.app)
        self.app.btn_log.setChecked(False)

        # 6) 关键按钮与弹窗无异色 border-top + border-radius 混用且统一 8px 圆角
        for w in (self.app.btn_scan, self.app.btn_dispose, self.app.btn_mark, self.app.btn_keep, self.app.btn_big):
            qss = (w.property('lightCustomQss') or '') + (w.styleSheet() or '')
            self.assertNotIn('border-top:', qss, w.objectName())
            self.assertIn('border-radius: 8px', qss.replace('border-radius:8px', 'border-radius: 8px'))
        for name in ('status_pill', 'pill_hit', 'pill_sel', 'detail_badge'):
            self.assertNotIn('border-top:', getattr(self.app, name).styleSheet(), name)
        dlg = AboutDialog(self.app, af.APP_VERSION)
        try:
            self.assertTrue(dlg.testAttribute(Qt.WA_TranslucentBackground))
            self.assertNotIn('border-top:', (dlg.check_button.property('lightCustomQss') or ''))
        finally:
            dlg.close()
            dlg.deleteLater()
        self.assertIn('QMenu {', GE.glass_menu_qss(False))
        self.assertNotIn('border-top:', GE.glass_menu_qss(False))
        self.assertNotIn('border-top:', GE.glass_menu_qss(True))
        self.assertNotIn('border-top:', CDST.glass_pill_qss(False, 'ok'))
        self.assertNotIn('border-top:', CDST.glass_pill_qss(True, 'danger'))

    def test_v112_interaction_and_performance_fixes(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QKeyEvent, QMouseEvent
        from PySide6.QtWidgets import QApplication
        from cds_widgets import CDSToast
        from dialog_ui import AboutDialog

        # 1) 浅色主题下弹窗内 CDSToast 自动使用浅色外观，且 app._toast 路由至当前可见模态弹窗
        if self.app.theme != 'light':
            self.app.toggle_theme()
            self.pump(0.1)
        dlg = AboutDialog(self.app, af.APP_VERSION)
        try:
            dlg.show()
            self.qt.processEvents()
            t = dlg.show_toast('浅色提示', 'ok')
            self.assertFalse(t.dark)
            CDSToast.close_for_host(dlg)
            with patch.object(QApplication, 'activeModalWidget', return_value=dlg):
                gui.App._toast(self.app, '路由至弹窗提示', ok=True)
            self.assertTrue(any(item.parent() is dlg for item in CDSToast._stack))
            CDSToast.close_for_host(dlg)
        finally:
            dlg.close()
            dlg.deleteLater()

        # 2) Lightbox 左右翻页热区连续双击连续翻页且不误缩放
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            mid_y = lb.height() / 2.0
            right_pt = QPointF(lb.width() - 20.0, mid_y)
            lb.mouseDoubleClickEvent(QMouseEvent(
                QEvent.MouseButtonDblClick, right_pt, right_pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
            ))
            self.assertEqual(lb.path, self.rows[1]['path'])
            self.assertEqual(lb.scale, 1.0)
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)

        # 3) _sim_generation 隔离延迟旧聚类结果
        self.app._apply_similar([], update_status=False)
        old_gen = self.app._sim_generation
        cd = self.app.build_config()
        try:
            cd.cb_sim.setChecked(False)
            cd._sync_similar_after_change({'enabled': True, 'threshold': 6}, {'enabled': False, 'threshold': 6})
            self.assertGreater(self.app._sim_generation, old_gen)
            self.app.scan_q.put(('similar', (old_gen, [[self.rows[0]['path'], self.rows[1]['path']]])))
            self.app._poll_queue()
            self.assertEqual(self.app.similar_groups, [])
        finally:
            cd.close()
            cd.deleteLater()

        # 4) 移除全部扫描文件夹后重置 _scan_outcome 与 total_files
        only_dir = self.root / 'only_root_v112'
        only_dir.mkdir()
        self.app._roots = [str(only_dir)]
        self.app._scan_outcome = 'complete'
        self.app._had_review_hits = True
        self.app.total_files = 42
        self.app._last_progress = 42
        self.app.remove_folder(str(only_dir))
        self.assertIsNone(self.app._scan_outcome)
        self.assertFalse(self.app._had_review_hits)
        self.assertEqual(self.app.total_files, 0)
        self.assertEqual(self.app._last_progress, 0)

        # 5) 取消扫描途中 toggle_pause 不置位暂停
        import threading
        gate = threading.Event()
        self.app.scan_thread = threading.Thread(target=gate.wait, args=(2.0,), daemon=True)
        self.app.scan_thread.start()
        try:
            self.app.cancel.set()
            self.app.pause.clear()
            self.app.toggle_pause()
            self.assertFalse(self.app.pause.is_set())
        finally:
            self.app.cancel.clear()
            gate.set()
            self.app.scan_thread.join(timeout=2.0)
            self.app.scan_thread = None

        # 6) undo_disposal 遇物理丢失隔离文件不再保留死循环 retry_batch
        q_lost = self.root / 'q_lost_v112'
        q_lost.mkdir()
        lost_src = self.root / 'orig_lost.jpg'
        lost_dst = q_lost / 'orig_lost.jpg'
        (q_lost / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(lost_src), 'dst': str(lost_dst), 'dst_rel': 'orig_lost.jpg', 'time': '2026-12-24 00:00:00'}
        ]}), encoding='utf-8')
        self.app._undo_batch = (str(q_lost), [str(lost_src)])
        self.app._undo_dsts = [str(lost_dst)]
        self.app._ask = lambda *_a, **_k: True
        self.app.undo_disposal()
        self.assertTrue(self.pump(until=lambda: not self.app._disposing, timeout=5))
        self.assertIsNone(self.app._undo_batch)

        # 7) HistoryDialog._filter 隐藏行同步取消选区
        af.append_history(dict(time='2026-12-24 10:00:00', roots=['相册甲'], total=5, hits=1, ad=1, suspect=0, error=0, duration=0.5))
        af.append_history(dict(time='2026-12-24 10:01:00', roots=['相册乙'], total=8, hits=2, ad=1, suspect=1, error=0, duration=1.0))
        hd = gui.HistoryDialog(self.app)
        try:
            hd.table.selectRow(0)
            hd._filter('相册甲')
            for r in range(hd.table.rowCount()):
                if hd.table.isRowHidden(r):
                    self.assertFalse(any(hd.table.item(r, c).isSelected() for c in range(hd.table.columnCount())))
        finally:
            hd.close()
            hd.deleteLater()

        # 8) RuleEditorLite 校验失败显示内联错误条，测试器支持 Ctrl+Enter 快速计算
        rd = self.app.build_rule_editor()
        try:
            rd.show()
            self.qt.processEvents()
            t0 = rd._pages['filename_rules']['table']
            t0.setItem(0, 0, __import__('PySide6.QtWidgets', fromlist=['QTableWidgetItem']).QTableWidgetItem('([bad'))
            self.assertFalse(rd.do_save())
            self.assertTrue(rd._err_banner.isVisible())
            self.assertIn('无效', rd._err_banner.text())
            rd.navigation.setCurrentRow(3)
            rd.t_in.setPlainText('免费发布 关注我的频道 t.me/demo')
            rd.t_out.clear()
            rd.eventFilter(rd.t_in, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.ControlModifier))
            self.assertIn('广告', rd.t_out.toPlainText())
        finally:
            rd.close()
            rd.deleteLater()

        # 9) QuarantineDialog _run 显示忙碌文案 + Enter 键预览 + restore_ui 自动回退有效历史隔离区
        q_hist = self.root / 'q_hist_v112'
        q_hist.mkdir()
        pic_q = q_hist / 'item.jpg'
        pic_q.write_bytes(b'123')
        (q_hist / 'manifest.json').write_text(json.dumps({'items': [
            {'src': str(self.root / 'item.jpg'), 'dst': str(pic_q), 'dst_rel': 'item.jpg', 'time': '2026-12-24 00:00:00'}
        ]}), encoding='utf-8')
        qd = gui.QuarantineDialog(self.app, q_hist)
        try:
            qd.table.selectRow(0)
            qd.table.setCurrentCell(0, 0)
            opened = []
            with patch.object(gui.QDesktopServices, 'openUrl', side_effect=lambda u: opened.append(u.toLocalFile())):
                qd.eventFilter(qd.table, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
            self.assertEqual(len(opened), 1)
            done_ev = threading.Event()
            qd._run(lambda *_a: (done_ev.wait(2.0), (0, []))[1], [str(pic_q)], '还原')
            self.assertIn('正在还原 1 项', qd.selection_info.text())
            done_ev.set()
            self.assertTrue(self.pump(until=lambda: not self.app._file_busy, timeout=5))
        finally:
            qd.close()
            qd.deleteLater()

        # restore_ui 在默认隔离区为空时自动定位到最近有记录的历史隔离区
        empty_root = self.root / 'empty_album_root'
        empty_root.mkdir()
        self.app._quarantine_override = None
        self.app.cfg['quarantine_dir'] = ''
        self.app.cfg['quarantine_locations'] = [str(q_hist)]
        self.app._roots = [str(empty_root)]
        captured_q = []

        class _CaptureQDialog:
            def __init__(self, _app, qroot):
                captured_q.append(Path(qroot))

            def exec(self):
                return 0

            def deleteLater(self):
                pass

        with patch.object(gui, 'QuarantineDialog', _CaptureQDialog), \
                patch.object(self.app, '_quarantine_root', return_value=self.root / 'missing_default_q'):
            self.app.restore_ui()
        self.assertEqual(captured_q, [q_hist])
        self.app._quarantine_override = self.root / 'isolated'

        # 10) GlassPointerTracker 面板缓存可用
        tracker = self.app._glass_tracker
        self.assertGreater(len(tracker._get_panels()), 0)
        tracker._dispatch_global(QPointF(self.app.btn_add.mapToGlobal(self.app.btn_add.rect().center())))
        self.assertIsNotNone(self.app.top_bar._cursor_pos)
        tracker._clear_all()
        self.assertEqual(self.app.top_bar._glow_target, 0.0)

    def test_v113_fixes_history_center_and_compare_entry(self):
        import queue as _q
        import threading as _th
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtCore import QEvent

        # 1) BUG-01: 非输入操作按钮 NoFocus 且主窗 keyPressEvent 支持 Space/Enter
        for btn_name in ('btn_prev', 'btn_next', 'btn_mark', 'btn_keep', 'btn_big', 'btn_all', 'btn_compare', 'btn_history'):
            self.assertEqual(getattr(self.app, btn_name).focusPolicy(), Qt.NoFocus, btn_name)
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.clear_sel()
        self.app.setFocus()
        self.app.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier))
        self.assertIn(self.rows[0]['path'], self.app.checked)
        self.app.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
        self.assertIsNotNone(self.app._big_win)
        if self.app._big_win is not None:
            # 2) BUG-05: Lightbox 纯净模式提示倒计时 + contextMenuEvent
            self.app._big_win.toggle_controls()
            self.assertGreater(self.app._big_win._clean_hint_until, time.monotonic())
            self.assertTrue(hasattr(self.app._big_win, 'contextMenuEvent'))
            self.app._big_win.close()
            self.qt.processEvents()

        # 3) BUG-02: step() 立即刷清防抖搜索
        self.app.f_search.setText('Image_2')
        self.app._search_timer.start()
        self.app.step(1)
        self.assertEqual(len(self.app.model.items), 1)
        self.app.clear_filters()

        # 4) BUG-06: 配置缺省 ocr.enabled 与 DEFAULT_CONFIG 一致
        self.assertFalse(af.DEFAULT_CONFIG['ocr']['enabled'])
        dlg_cfg = gui.ConfigDialog(self.app, {'ocr': {}, 'qr': {}, 'phash': {}, 'shape': {}})
        try:
            self.assertFalse(dlg_cfg.cb_ocr.isChecked())
        finally:
            dlg_cfg.close()
            dlg_cfg.deleteLater()

        # 5) BUG-08: RuleEditorLite score_high_override 与恢复默认清错横幅
        rd = self.app.build_rule_editor(score_high_override=12.0)
        try:
            rd._err_banner.setText('测试错误')
            rd._err_banner.show()
            rd.t_in.setPlainText('t.me/demo 免费发布')
            rd._run_test()
            self.assertIn('12', rd.t_out.toPlainText())
            self.assertIn('疑似', rd.t_out.toPlainText())
            orig_ask = self.app._ask
            self.app._ask = lambda *a, **k: True
            try:
                rd._reset_rule_page(rd._pages['filename_rules']['table'], False, '文件名规则', 'filename_rules')
            finally:
                self.app._ask = orig_ask
            self.assertFalse(rd._err_banner.isVisible())
        finally:
            rd.close()
            rd.deleteLater()

        # 6) BUG-09: FolderBar.build_more() 空目录隐藏表格
        self.app._roots = []
        md = self.app.folder_bar.build_more()
        try:
            md.show()
            self.qt.processEvents()
            self.assertFalse(md.table.isVisible())
            self.assertTrue(md.empty_label.isVisible())
        finally:
            md.close()
            md.deleteLater()

        # 7) BUG-10: QuarantineDialog 清理失效记录
        q_miss = self.root / 'q_missing'
        q_miss.mkdir()
        (q_miss / 'manifest.json').write_text(
            json.dumps({'items': [{'src': str(self.root / 'gone.jpg'), 'dst': str(q_miss / 'gone.jpg'), 'time': '2026-01-01'}]}),
            encoding='utf-8',
        )
        qd = gui.QuarantineDialog(self.app, q_miss)
        self.app._qdlg = qd
        try:
            self.assertTrue(qd.btn_clean_missing.isEnabled())
            qd._clean_missing()
            self.assertTrue(self.pump(until=lambda: not self.app._file_busy))
            self.assertEqual(qd.table.rowCount(), 0)
            self.assertFalse(qd.btn_clean_missing.isEnabled())
        finally:
            self.app._qdlg = None
            qd.close()
            qd.deleteLater()

        # 8) BUG-11: CDSCommandPalette 宿主失焦自动关闭
        self.app.open_palette()
        pal = self.app._palette
        self.assertTrue(pal.isVisible())
        pal.eventFilter(self.app, QEvent(QEvent.WindowDeactivate))
        self.assertFalse(pal.isVisible())

        # 9) BUG-12 & _GenQueue clean 过滤
        ev = _th.Event()
        ev.set()
        self.assertEqual(af.cluster_similar([self.rows[0]['path'], self.rows[1]['path']], cancel=ev), [])
        base_q = _q.Queue()
        clean_counts = {}
        gq = gui._GenQueue(base_q, 1, lambda: 1, roots_norm=[str(self.root)], clean_counts=clean_counts, clean_lock=_th.Lock())
        gq.put(('item', {'path': self.rows[0]['path'], 'verdict': 'clean'}))
        gq.put(('item', {'path': self.rows[1]['path'], 'verdict': 'ad'}))
        self.assertEqual(base_q.qsize(), 1)
        self.assertEqual(sum(clean_counts.values()), 1)

        # 10) HistoryDialog 双视图、处置回写、删除单条、文件夹台账聚合
        d1 = self.root / 'hist_album_a'
        d2 = self.root / 'hist_album_b'
        d1.mkdir()
        d2.mkdir()
        af.save_history([])
        af.append_history({
            'id': 'rec_001',
            'time': '2026-12-25 10:00:00',
            'roots': ['hist_album_a', 'hist_album_b'],
            'root_paths': [str(d1), str(d2)],
            'folder_stats': [
                {'path': str(d1), 'name': 'hist_album_a', 'total': 20, 'hits': 2, 'ad': 2, 'suspect': 0, 'error': 0, 'clean': 18},
                {'path': str(d2), 'name': 'hist_album_b', 'total': 30, 'hits': 1, 'ad': 0, 'suspect': 1, 'error': 0, 'clean': 29},
            ],
            'total': 50, 'cached': 10, 'hits': 3, 'ad': 2, 'suspect': 1, 'error': 0,
            'enable': {'filename': True, 'shape': True, 'qr': True, 'ocr': False},
            'disposed': {'quarantine': 0, 'recycle': 0, 'delete': 0},
            'hit_samples': [{'path': self.rows[0]['path'], 'verdict': 'ad', 'score': 99, 'reason': '测试广告'}],
            'duration': 12.3,
        })
        self.assertTrue(af.update_history_disposal('rec_001', 'quarantine', 2))
        hd = gui.HistoryDialog(self.app)
        try:
            self.assertEqual(hd.table.rowCount(), 1)
            self.assertIn('2 个', hd._kpi_labels['folders'][1].text())
            hd.view_tabs.set_index(1)
            self.assertEqual(hd.folder_table.rowCount(), 2)
            hd.folder_table.selectAll()
            hd._sync_ledger_buttons()
            self.assertTrue(hd.btn_fld_compare.isEnabled())
            # 切回批次页删除该记录
            hd.view_tabs.set_index(0)
            hd.table.selectRow(0)
            hd._delete_selected()
            self.assertEqual(hd.table.rowCount(), 0)
            self.assertEqual(af.load_history(), [])
        finally:
            hd.close()
            hd.deleteLater()

        # 11) 顶栏画质对比按钮可见且命令面板已收录
        self.assertTrue(hasattr(self.app, 'btn_compare'))
        self.app.open_palette()
        names = [self.app._palette.list.item(i).text() for i in range(self.app._palette.list.count())]
        self.assertTrue(any('画质对比' in n for n in names))
        self.assertTrue(any('扫描记录' in n for n in names))
        self.app._palette.close()

    def test_v114_keyboard_nav_sim_cancel_history_export_and_detail_html(self):
        from unittest.mock import patch
        from PySide6.QtCore import Qt, QEvent
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtWidgets import QFileDialog
        import ad_filter_gui as gui

        # 1) 主窗口非输入框焦点下 Up / Down / Home / End 导航
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.btn_add.setFocus()
        self.qt.processEvents()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_End, Qt.NoModifier))
        self.assertEqual(self.app.grid.currentIndex().row(), len(self.app.model.items) - 1)
        self.app.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Home, Qt.NoModifier))
        self.assertEqual(self.app.grid.currentIndex().row(), 0)
        self.app.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier))
        self.assertGreaterEqual(self.app.grid.currentIndex().row(), 1)
        self.app.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Up, Qt.NoModifier))
        self.assertEqual(self.app.grid.currentIndex().row(), 0)

        # 2) ConfigDialog 关闭相似聚类触发 _sim_cancel
        import threading
        self.app._sim_cancel = threading.Event()
        cd = self.app.build_config()
        try:
            cd._sync_similar_after_change({'enabled': True, 'threshold': 6}, {'enabled': False, 'threshold': 6})
            self.assertTrue(self.app._sim_cancel.is_set())
        finally:
            cd.close()
            cd.deleteLater()

        # 3) HistoryDialog 仅导出筛选可见记录、台账搜索清选与空提示、无重复 Toast
        d_a = self.root / 'v114_alpha'
        d_b = self.root / 'v114_beta'
        d_a.mkdir()
        d_b.mkdir()
        af.save_history([
            {'id': 'h1', 'time': '2026-12-25 10:00:00', 'roots': ['v114_alpha'], 'root_paths': [str(d_a)],
             'total': 10, 'hits': 2, 'ad': 2, 'suspect': 0, 'error': 0, 'duration': 1.0},
            {'id': 'h2', 'time': '2026-12-25 11:00:00', 'roots': ['v114_beta'], 'root_paths': [str(d_b)],
             'total': 20, 'hits': 0, 'ad': 0, 'suspect': 0, 'error': 0, 'duration': 2.0},
        ])
        hd = gui.HistoryDialog(self.app)
        try:
            hd.search.setText('v114_alpha')
            out_csv = self.root / 'hist_filtered.csv'
            with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(out_csv), 'csv')):
                hd._export_history_csv()
            lines = out_csv.read_text(encoding='utf-8-sig').strip().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn('v114_alpha', lines[1])

            hd.view_tabs.set_index(1)
            hd.folder_table.selectAll()
            hd.folder_search.setText('no_such_dir_xyz')
            self.assertFalse(hd._empty_folder_lbl.isHidden())
            self.assertEqual(hd._selected_ledger_rows(), [])

            hd.folder_search.clear()
            hd.folder_table.selectRow(0)
            toasts = []
            orig_toast = self.app._toast
            hd.show_toast = lambda msg, *a, **k: toasts.append(('dlg', msg))
            self.app._toast = lambda msg, *a, **k: toasts.append(('app', msg))
            try:
                hd._add_selected_ledger_to_scan()
            finally:
                self.app._toast = orig_toast
            self.assertEqual(len(toasts), 1)
        finally:
            hd.close()
            hd.deleteLater()

        # 4) 详情区富文本渲染保持 toPlainText() 关键内容及选区不被重置
        self.app._refresh_detail_text(self.rows[1])
        plain = self.app.info.toPlainText()
        self.assertIn('OCR 识别文本', plain)
        self.assertIn(self.rows[1]['ocr_text'], plain)
        cur = self.app.info.textCursor()
        cur.setPosition(0)
        cur.movePosition(cur.MoveOperation.Right, cur.MoveMode.KeepAnchor, 4)
        self.app.info.setTextCursor(cur)
        self.app._refresh_detail_text(self.rows[1])
        self.assertEqual(self.app.info.textCursor().selectedText(), cur.selectedText())

    def test_v115_interaction_fixes_lightbox_thumb_palette_history_and_config(self):
        from PySide6.QtCore import Qt, QEvent
        from PySide6.QtGui import QKeyEvent
        from cds_widgets import CDSCommandPalette

        # 1) Lightbox 原图失败置位 _full_failed 终止重试死循环，忙碌态禁用标记按钮
        self.app.items = list(self.rows)
        self.app.refresh()
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app.open_big()
        lb = self.app._big_win
        try:
            self.assertTrue(self.pump(until=lambda: lb._pix is not None, timeout=5))
            lb._full_failed = False
            lb._full_loaded = False
            lb._loaded((lb._loader.generation, lb.path, None, 0, 0, (0, 0), True, 'corrupt full'))
            self.assertTrue(lb._full_failed)
            with patch.object(lb._loader, 'request') as req_mock:
                lb.scale = 4.0
                lb._ensure_detail()
                req_mock.assert_not_called()
            self.app._file_busy = True
            self.app._sync_actions()
            self.assertFalse(lb.btn_ad.isEnabled())
            self.assertFalse(lb.btn_keep.isEnabled())
            self.app._file_busy = False
            self.app._sync_actions()
            self.assertTrue(lb.btn_ad.isEnabled())
        finally:
            if self.app._big_win is not None:
                self.app._big_win.close()
                self.pump(0.05)

        # 2) ThumbCache invalidate 竞态保护：旧代次 _on_store 不得误删新代次 _pending
        tc = self.app.thumbs
        p0 = self.rows[0]['path']
        tc._pending[p0] = (tc._generation, 1)
        tc.invalidate([p0])
        new_pgen = tc._path_gen.get(p0, 0)
        tc._pending[p0] = (tc._generation, new_pgen)
        tc._on_store((tc._generation, p0, None, 0, 0, False, 1))
        self.assertIn(p0, tc._pending)
        tc._pending.pop(p0, None)

        # 3) 切主题自动刷新右侧详情 HTML 文本配色
        self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
        self.app._refresh_detail_text(self.rows[0])
        html_before = self.app.info.toHtml()
        self.app.toggle_theme()
        self.pump(0.1)
        html_after = self.app.info.toHtml()
        self.assertNotEqual(html_before, html_after)
        self.app.toggle_theme()
        self.pump(0.1)

        # 4) CDSCommandPalette 执行无弹窗命令后焦点归还而非被搜索框劫持；支持 Ctrl+Z 拦截
        self.app.grid.setFocus()
        self.qt.processEvents()
        ran = []
        pal = CDSCommandPalette.popup(self.app, [('静默操作', lambda: ran.append(1))])
        self.pump(0.05)
        undo_ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Z, Qt.ControlModifier)
        self.assertTrue(pal.eventFilter(pal.edit, undo_ev))
        self.assertTrue(undo_ev.isAccepted())
        pal._run_current()
        self.pump(0.05)
        self.assertEqual(ran, [1])
        self.assertNotIsInstance(self.qt.focusWidget(), type(self.app.f_search))

        # 5) 取消扫描后残余进度不覆盖“正在取消…”
        self.app._scan_active = True
        self.app._current_file = self.rows[0]['path']
        self.app.cancel.set()
        self.app.folder_bar.update_progress()
        self.assertIn('取消', self.app.folder_bar.lbl_current.text())
        self.app.cancel.clear()
        self.app._scan_active = False
        self.app._current_file = None

        # 6) _apply_similar 在“扫描完成”后保留统计追加相似组，不覆盖其他明确状态
        self.app.set_status('扫描完成：10 张，命中 4', role='ok')
        self.app._apply_similar([[self.rows[0]['path'], self.rows[1]['path']]])
        self.assertTrue(self.app.status.text().startswith('扫描完成：10 张，命中 4 · 相似 1 组'))
        self.app.set_status('处置完成：隔离 2 张', role='ok')
        self.app._apply_similar([[self.rows[0]['path'], self.rows[1]['path']]])
        self.assertEqual(self.app.status.text(), '处置完成：隔离 2 张')

        # 7) ConfigDialog 非法隔离路径 OSError 捕获与参数变更重扫提醒
        dlg_c = self.app.build_config()
        try:
            dlg_c.quarantine_path.setText('C:\\invalid\x00path')
            self.assertFalse(dlg_c.validate())
            dlg_c.quarantine_path.clear()
            toasts = []
            orig_toast = self.app._toast
            self.app._toast = lambda m, *a, **k: toasts.append(m)
            try:
                dlg_c.cb_ocr.setChecked(not dlg_c.cb_ocr.isChecked())
                self.assertTrue(dlg_c.validate())
            finally:
                self.app._toast = orig_toast
            self.assertTrue(any('重新扫描' in m for m in toasts))
        finally:
            dlg_c.close()
            dlg_c.deleteLater()

        # 8) HistoryDialog Ctrl+A 仅全选可见行 + 台账跳转清命中筛选 + 右键保留多选
        d1 = self.root / 'v115_dir1'
        d2 = self.root / 'v115_dir2'
        d1.mkdir()
        d2.mkdir()
        af.save_history([
            {'id': 'v115_1', 'time': '2026-12-26 01:00:00', 'roots': ['v115_dir1'], 'root_paths': [str(d1)],
             'folder_stats': [{'path': str(d1), 'name': 'v115_dir1', 'total': 5, 'hits': 0, 'ad': 0, 'suspect': 0, 'error': 0, 'clean': 5}],
             'total': 5, 'hits': 0, 'ad': 0, 'suspect': 0, 'error': 0, 'duration': 0.5},
            {'id': 'v115_2', 'time': '2026-12-26 02:00:00', 'roots': ['v115_dir2'], 'root_paths': [str(d2)],
             'folder_stats': [{'path': str(d2), 'name': 'v115_dir2', 'total': 6, 'hits': 2, 'ad': 2, 'suspect': 0, 'error': 0, 'clean': 4}],
             'total': 6, 'hits': 2, 'ad': 2, 'suspect': 0, 'error': 0, 'duration': 0.6},
        ])
        hd = gui.HistoryDialog(self.app)
        try:
            hd.cb_hit_filter.setCurrentIndex(1)  # 仅看有命中
            hd.eventFilter(hd.table, QKeyEvent(QEvent.KeyPress, Qt.Key_A, Qt.ControlModifier))
            sel_rows = sorted({ix.row() for ix in hd.table.selectedIndexes()})
            self.assertEqual(len(sel_rows), 1)
            self.assertFalse(hd.table.isRowHidden(sel_rows[0]))
            # 台账切回批次查看零命中目录时应自动重置命中筛选，避免空表
            hd.view_tabs.set_index(1)
            target_r = next(i for i, row in enumerate(hd._folder_rows) if row['name'] == 'v115_dir1')
            hd.folder_table.selectRow(target_r)
            hd._filter_runs_by_ledger()
            self.assertEqual(hd.view_tabs.current_index(), 0)
            self.assertEqual(hd.cb_hit_filter.currentIndex(), 0)
            vis_rows = [r for r in range(hd.table.rowCount()) if not hd.table.isRowHidden(r)]
            self.assertEqual(len(vis_rows), 1)
        finally:
            hd.close()
            hd.deleteLater()

    def test_v117_band_drag_release_folderbar_rebuild_toast_slot_and_dialog_resize(self):
        from PySide6.QtCore import QEvent, QPoint, QPointF
        from PySide6.QtGui import QMouseEvent
        from cds_widgets import CDSToast

        # 1) 框选拖出图片墙外后在别处释放鼠标不会永久锁死 _band_dragging 或残留选框
        vp = self.app.grid.viewport()
        self.app.eventFilter(vp, QMouseEvent(QEvent.MouseButtonPress, QPointF(10, 10), QPointF(10, 10), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        self.app.eventFilter(vp, QMouseEvent(QEvent.MouseMove, QPointF(80, 80), QPointF(80, 80), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        self.assertTrue(self.app._band_dragging)
        self.assertTrue(self.app._sel_band.isVisible())
        # 模拟松手后无按键再移入视口
        self.app.eventFilter(vp, QMouseEvent(QEvent.MouseMove, QPointF(90, 90), QPointF(90, 90), Qt.NoButton, Qt.NoButton, Qt.NoModifier))
        self.assertFalse(self.app._band_dragging)
        self.assertFalse(self.app._sel_band.isVisible())

        # 2) FolderBar.rebuild() 强制重置布局签名，增删文件夹立即重算不溢出
        self.app.folder_bar._last_prog_sig = ('stale',)
        self.app.add_folders([str(self.root / f'v117_dir_{i}') for i in range(5)])
        self.assertNotEqual(self.app.folder_bar._last_prog_sig, ('stale',))
        self.assertTrue(self.app.folder_bar.btn_more.isVisible())

        # 3) 多条 CDSToast 在淡出并新弹时槽位不互相重叠
        CDSToast.close_for_host(self.app)
        t1 = CDSToast.show(self.app, '第一条通知', 'ok')
        t2 = CDSToast.show(self.app, '第二条通知', 'ok')
        t1._fade_out()
        t3 = CDSToast.show(self.app, '第三条通知', 'ok')
        self.qt.processEvents()
        self.assertFalse(t2.geometry().intersects(t3.geometry()))
        self.assertFalse(t1.geometry().intersects(t3.geometry()))
        CDSToast.close_for_host(self.app)

        # 4) HistoryDialog 无选中行时不回退 currentRow()，避免误删
        af.save_history([
            {'id': 'v117_h1', 'time': '2026-12-26 10:00:00', 'roots': ['A'], 'total': 3, 'hits': 1, 'ad': 1, 'suspect': 0, 'error': 0, 'duration': 0.2},
        ])
        hd = gui.HistoryDialog(self.app)
        try:
            hd.table.clearSelection()
            self.assertEqual(hd._selected_run_rows(), [])
        finally:
            hd.close()
            hd.deleteLater()

        # 5) 图标工厂生成多尺寸 QIcon 且 WorkbenchDialog 支持 6px 边缘热区判定
        import icon_embed
        app_ico = icon_embed.get_app_icon()
        self.assertFalse(app_ico.isNull())
        self.assertGreaterEqual(len(app_ico.availableSizes()), 6)
        cfg_dlg = self.app.build_config()
        try:
            cfg_dlg.show()
            self.qt.processEvents()
            self.assertEqual(cfg_dlg._hit_resize_edges(QPoint(2, 2)), Qt.LeftEdge | Qt.TopEdge)
            self.assertEqual(cfg_dlg._hit_resize_edges(QPoint(cfg_dlg.width() - 2, cfg_dlg.height() - 2)), Qt.RightEdge | Qt.BottomEdge)
        finally:
            cfg_dlg.close()
            cfg_dlg.deleteLater()


if __name__ == '__main__':
    unittest.main(verbosity=2)
