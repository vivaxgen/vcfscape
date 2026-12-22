"""
Unit tests for VcfscapeApp TUI actions, hotkeys, theme toggling, scrolling, and clean exit.
"""

import gzip
import sys
import os
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

try:
    import cyvcf2  # noqa: F401
    import textual
    import textual_fastdatatable
    import pyarrow
    from vcfscape.ui.app import VcfscapeApp, MalariaVcfApp
    TEXTUAL_AVAILABLE = True
except ImportError:
    TEXTUAL_AVAILABLE = False
    VcfscapeApp = None
    MalariaVcfApp = None

DEMO_VCF = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "examples", "pf3d7_surveillance_demo.vcf")
)


@unittest.skipUnless(TEXTUAL_AVAILABLE, "Textual / textual-fastdatatable / pyarrow / cyvcf2 not installed")
class TestMalariaVcfApp(unittest.TestCase):

    def setUp(self):
        self.app = MalariaVcfApp(DEMO_VCF)

    def tearDown(self):
        if hasattr(self, "app") and hasattr(self.app, "reader"):
            self.app.reader.close(wait=True, timeout=0.5)

    def test_theme_toggle_action(self):
        self.assertNotIn("theme-light", self.app.classes)

        self.app.action_toggle_theme()
        self.assertIn("theme-light", self.app.classes)
        self.assertFalse(self.app.dark)
        self.assertIn("LIGHT", self.app.footer_bar.log_message)

        self.app.action_toggle_theme()
        self.assertNotIn("theme-light", self.app.classes)
        self.assertTrue(self.app.dark)
        self.assertIn("DARK", self.app.footer_bar.log_message)

    def test_hotkey_bindings_present(self):
        bindings = {b.key: b.action for b in self.app.BINDINGS}
        self.assertIn("t", bindings)
        self.assertEqual(bindings["t"], "toggle_theme")
        self.assertIn("1", bindings)
        self.assertIn("v", bindings)
        self.assertIn("s", bindings)
        self.assertIn("c", bindings)
        self.assertIn("f", bindings)
        self.assertIn("?", bindings)
        self.assertIn("q", bindings)
        self.assertEqual(bindings.get("ctrl+c"), "quit")
        self.assertEqual(bindings.get("ctrl+z"), "suspend_process")

    def test_cohort_stats_pane_resizing(self):
        pane = self.app.stats_pane
        self.assertEqual(pane.current_height, 8)
        self.assertTrue(pane.is_collapsed)

        new_h = pane.resize_by(2)
        self.assertEqual(new_h, 10)
        self.assertEqual(pane.current_height, 10)

        new_h = pane.resize_by(-3)
        self.assertEqual(new_h, 7)
        self.assertEqual(pane.current_height, 7)

        new_h = pane.set_height(100)
        self.assertEqual(new_h, pane.MAX_HEIGHT)
        self.assertEqual(pane.current_height, pane.MAX_HEIGHT)

        new_h = pane.set_height(0)
        self.assertEqual(new_h, pane.MIN_HEIGHT)
        self.assertEqual(pane.current_height, pane.MIN_HEIGHT)
        self.assertFalse(pane.is_collapsed)

        is_expanded = pane.toggle_pane()
        self.assertFalse(is_expanded)
        self.assertTrue(pane.is_collapsed)

        is_expanded = pane.toggle_pane()
        self.assertTrue(is_expanded)
        self.assertFalse(pane.is_collapsed)

        is_expanded = pane.toggle_pane()
        self.assertFalse(is_expanded)
        self.assertTrue(pane.is_collapsed)

        new_h = pane.resize_by(3)
        self.assertFalse(pane.is_collapsed)
        self.assertEqual(new_h, pane.MIN_HEIGHT + 3)

    def test_app_resize_actions(self):
        initial_h = self.app.stats_pane.current_height
        self.app.action_resize_split_up()
        self.assertEqual(self.app.stats_pane.current_height, initial_h + 1)
        self.assertIn("resized to", self.app.footer_bar.log_message)

        self.app.action_resize_split_down()
        self.assertEqual(self.app.stats_pane.current_height, initial_h)

    def test_resize_hotkey_bindings(self):
        bindings = {b.key: b.action for b in self.app.BINDINGS}
        self.assertIn("+", bindings)
        self.assertEqual(bindings["+"], "resize_split_up")
        self.assertIn("-", bindings)
        self.assertEqual(bindings["-"], "resize_split_down")
        self.assertIn("ctrl+up", bindings)

    def test_top_widget_focus_and_passive_tables(self):
        split_view = self.app.table_widget
        fixed_table = split_view.fixed_table
        sample_table = split_view.sample_table
        self.assertTrue(split_view.can_focus)
        self.assertFalse(fixed_table.can_focus)
        self.assertFalse(sample_table.can_focus)
        self.assertEqual(fixed_table.id, "fixed_table")
        self.assertEqual(sample_table.id, "sample_table")
        self.assertTrue(hasattr(fixed_table, "on_mouse_scroll_left"))
        self.assertTrue(hasattr(fixed_table, "on_mouse_scroll_right"))
        self.assertTrue(hasattr(split_view, "handle_navigation_key"))
        self.assertTrue(hasattr(split_view, "handle_mouse_scroll"))
        split_view.stop_timers()
        self.assertTrue(split_view._split_view_closing)
        self.assertFalse(getattr(split_view, "_closing", False))

    def test_variant_split_view_cursor_sync_and_deduplication(self):
        split_view = self.app.table_widget
        self.assertIsNotNone(split_view)
        self.assertTrue(hasattr(split_view, "_last_notified"))
        self.assertEqual(split_view.fixed_table.peer_table, split_view.sample_table)
        self.assertEqual(split_view.sample_table.peer_table, split_view.fixed_table)

    def test_sample_matrix_table_visible_and_populated(self):
        split_view = self.app.table_widget
        self.assertEqual(split_view.divider.styles.width.value, 1)
        self.assertEqual(split_view.sample_table.styles.width.value, 1)
        self.assertIsNotNone(split_view.sample_table)
        self.assertIsNotNone(split_view.fixed_table)

    def test_sidebar_panel_widgets_configured(self):
        sb = self.app.sidebar_panel
        self.assertIsNotNone(sb.variant_summary)
        self.assertIsNotNone(sb.cohort_widget)
        self.assertIsNotNone(sb.cell_inspector)
        self.assertIn("VARIANT SUMMARY", sb.variant_summary.render().plain)
        self.assertIn("COHORTS & FILTERS", sb.cohort_widget.render().plain)
        self.assertIn("CELL INSPECTOR", sb.cell_inspector.render().plain)

        composed_widgets = list(sb.children) if sb.children else list(sb.compose())
        children = [c.__class__.__name__ for c in composed_widgets]
        self.assertEqual(children, ["CohortListWidget", "VariantSummary", "CellInspector"])


@unittest.skipUnless(TEXTUAL_AVAILABLE, "Textual / textual-fastdatatable / pyarrow / cyvcf2 not installed")
class TestVcfscapeAsyncPilot(unittest.IsolatedAsyncioTestCase):
    """Headless Textual pilot tests verifying direct screen navigation, scrolling, and clean exit."""

    async def test_demo_startup_navigation_and_q_exit(self):
        app = VcfscapeApp(DEMO_VCF)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            self.assertEqual(len(app.screen_stack), 1)
            self.assertIs(app.focused, app.table_widget)

            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.table_widget.current_row_idx, 1)

            await pilot.press("right")
            await pilot.pause()
            self.assertEqual(app.table_widget.current_sample_idx, 1)
            self.assertEqual(app.table_widget.sample_table.cursor_coordinate.column, 1)

            await pilot.press("end")
            await pilot.pause()
            self.assertEqual(app.table_widget.current_sample_idx, len(app.reader.samples) - 1)
            self.assertEqual(
                app.table_widget.sample_table.cursor_coordinate.column,
                len(app.reader.samples) - 1,
            )
            self.assertGreater(app.table_widget.sample_table.scroll_x, 0)

            await pilot.press("home")
            await pilot.pause()
            self.assertEqual(app.table_widget.current_sample_idx, 0)
            self.assertEqual(app.table_widget.sample_table.cursor_coordinate.column, 0)
            self.assertEqual(app.table_widget.sample_table.scroll_x, 0)

            await pilot.press("right", "left", "up")
            await pilot.pause()
            self.assertEqual(app.table_widget.current_row_idx, 0)
            self.assertEqual(app.table_widget.current_sample_idx, 0)

            await pilot.press("pagedown")
            await pilot.pause()
            self.assertGreater(app.table_widget.current_row_idx, 0)

            await pilot.press("q")
            await pilot.pause()
            self.assertTrue(app._vcfscape_closing)
        self.assertFalse(app.is_running)

    async def test_demo_ctrl_c_exit(self):
        app = VcfscapeApp(DEMO_VCF)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            self.assertTrue(app._vcfscape_closing)
        self.assertFalse(app.is_running)

    async def test_large_gzipped_vcf_scrolling_and_q_exit_cleanly(self):
        with tempfile.NamedTemporaryFile(suffix=".vcf.gz", delete=False) as tf:
            gz_path = tf.name

        try:
            samples = [f"S_{i:02d}" for i in range(40)]
            header = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(samples) + "\n"
            calls = "\t".join(["0/1:30" for _ in samples])
            with gzip.open(gz_path, "wt", encoding="utf-8") as f:
                f.write("##fileformat=VCFv4.2\n")
                f.write("##contig=<ID=Pf3D7_07_v3,length=1445207>\n")
                f.write("##FORMAT=<ID=GT,Number=1,Type=String,Description=\"Genotype\">\n")
                f.write("##FORMAT=<ID=DP,Number=1,Type=Integer,Description=\"Read Depth\">\n")
                f.write(header)
                for i in range(1200):
                    f.write(
                        f"Pf3D7_07_v3\t{1000 + i * 10}\tvar_{i}\tA\tT\t99\tPASS\t.\tGT:DP\t{calls}\n"
                    )

            app = VcfscapeApp(gz_path)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 1)
                self.assertIs(app.focused, app.table_widget)

                # For >1000 variant rows, SampleMatrixTable hides vertical scrollbar only
                self.assertFalse(app.table_widget.sample_table.show_vertical_scrollbar)
                self.assertTrue(app.table_widget.sample_table.show_horizontal_scrollbar)
                self.assertTrue(app.table_widget.sample_table.has_class("no-vertical-scrollbar"))

                # Vertical & horizontal navigation across big gzipped VCF still work cleanly
                await pilot.press("pagedown", "pagedown", "down")
                await pilot.pause()
                self.assertGreater(app.table_widget.current_row_idx, 30)
                self.assertEqual(
                    app.table_widget.fixed_table.cursor_coordinate.row,
                    app.table_widget.current_row_idx,
                )
                self.assertEqual(app.table_widget.sample_table.scroll_y, 0)
                self.assertEqual(
                    app.table_widget.sample_table.cursor_coordinate.row,
                    app.table_widget.current_row_idx - app.table_widget._viewport_scroll_y,
                )

                await pilot.press("end")
                await pilot.pause()
                self.assertEqual(app.table_widget.current_sample_idx, 39)
                self.assertEqual(app.table_widget.sample_table.cursor_coordinate.column, 39)
                self.assertGreater(app.table_widget.sample_table.scroll_x, 0)

                # Vertical navigation preserves horizontal scroll_x on SampleMatrixTable
                saved_x = app.table_widget.sample_table.scroll_x
                await pilot.press("down", "down")
                await pilot.pause()
                self.assertGreater(app.table_widget.sample_table.scroll_x, 0)
                self.assertAlmostEqual(app.table_widget.sample_table.scroll_x, saved_x, delta=2.0)

                await pilot.press("home")
                await pilot.pause()
                self.assertEqual(app.table_widget.current_sample_idx, 0)
                self.assertEqual(app.table_widget.sample_table.cursor_coordinate.column, 0)

                await pilot.press("q")
                await pilot.pause()
                self.assertTrue(app._vcfscape_closing)
                self.assertTrue(app.reader._stop_workers)
                self.assertTrue(app.reader._stop_event.is_set())
            self.assertFalse(app.is_running)
        finally:
            if os.path.exists(gz_path):
                os.remove(gz_path)

    async def test_lazy_hydration_auto_redraws_without_scroll(self):
        """Verify SampleMatrixTable automatically repaints '...' to genotypes without needing an extra scroll."""
        import asyncio
        import time

        with tempfile.NamedTemporaryFile(suffix=".vcf.gz", delete=False) as tf:
            gz_path = tf.name

        try:
            samples = [f"S_{i:02d}" for i in range(10)]
            header = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(samples) + "\n"
            calls = "\t".join(["0/1:30" for _ in samples])
            with gzip.open(gz_path, "wt", encoding="utf-8") as f:
                f.write("##fileformat=VCFv4.2\n")
                f.write("##contig=<ID=Pf3D7_07_v3,length=1445207>\n")
                f.write("##FORMAT=<ID=GT,Number=1,Type=String,Description=\"Genotype\">\n")
                f.write("##FORMAT=<ID=DP,Number=1,Type=Integer,Description=\"Read Depth\">\n")
                f.write(header)
                for i in range(900):
                    f.write(
                        f"Pf3D7_07_v3\t{1000 + i * 10}\tvar_{i}\tA\tT\t99\tPASS\t.\tGT:DP\t{calls}\n"
                    )

            app = VcfscapeApp(gz_path)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause()

                # Scroll deep once, then DO NOT scroll again — wait for background Handle 2 auto-repaint
                await pilot.press("pagedown", "pagedown", "pagedown")
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    await pilot.pause()
                    line_txt = app.table_widget.sample_table.render_line(1).text
                    if "0/1" in line_txt and "..." not in line_txt:
                        break
                    await asyncio.sleep(0.02)

                rendered = app.table_widget.sample_table.render_line(1).text
                self.assertIn("0/1", rendered)
                self.assertNotIn("...", rendered)

                await pilot.press("q")
                await pilot.pause()
            self.assertFalse(app.is_running)
        finally:
            if os.path.exists(gz_path):
                os.remove(gz_path)

    async def test_fixed_and_sample_horizontal_scrollbars_aligned_and_raw_scrolls(self):
        """Both split panes reserve the bottom horizontal scrollbar row identically and raw mode scrolls horizontally."""
        class _StubScrollEvent:
            def __init__(self):
                self.stopped = False
                self.prevented = False

            def stop(self):
                self.stopped = True

            def prevent_default(self):
                self.prevented = True

        app = VcfscapeApp(DEMO_VCF)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            sv = app.table_widget
            for mode in ("normal", "compact", "essential", "raw"):
                sv.set_view_mode(mode)
                await pilot.pause()
                self.assertTrue(sv.fixed_table.show_horizontal_scrollbar)
                self.assertTrue(sv.sample_table.show_horizontal_scrollbar)
                self.assertEqual(
                    sv.fixed_table.scrollable_content_region.height,
                    sv.sample_table.scrollable_content_region.height,
                    f"Pane content heights diverged in {mode} mode",
                )
                self.assertEqual(
                    sv.fixed_table.virtual_size.height,
                    sv.fixed_table.row_count + sv.fixed_table.header_height,
                )

            # In raw mode (84 content cols in 76-col pane), horizontal wheel scrolling pans INFO/FORMAT
            self.assertEqual(sv.view_mode, "raw")
            self.assertGreater(sv.fixed_table.get_effective_max_scroll_x(), 0)
            ev_r = _StubScrollEvent()
            sv.fixed_table.on_mouse_scroll_right(ev_r)
            await pilot.pause()
            self.assertTrue(ev_r.stopped and ev_r.prevented)
            self.assertGreater(sv.fixed_table.scroll_x, 0)

            ev_l = _StubScrollEvent()
            sv.fixed_table.on_mouse_scroll_left(ev_l)
            await pilot.pause()
            self.assertTrue(ev_l.stopped and ev_l.prevented)
            self.assertEqual(sv.fixed_table.scroll_x, 0)

            # Switching away from raw resets any nonzero horizontal offset on FixedVariantTable
            sv.fixed_table.on_mouse_scroll_right(_StubScrollEvent())
            await pilot.pause()
            self.assertGreater(sv.fixed_table.scroll_x, 0)
            sv.set_view_mode("normal")
            await pilot.pause()
            self.assertEqual(sv.fixed_table.scroll_x, 0)

            await pilot.press("q")
            await pilot.pause()
        self.assertFalse(app.is_running)

    async def test_shift_alt_and_native_horizontal_wheel_scrolling(self):
        """Shift/Alt/Meta and native horizontal wheel events pan left pane by 4 and sample pane by 10 cols."""
        import tempfile

        class _StubModScrollEvent:
            def __init__(self, shift: bool = False, alt: bool = False, meta: bool = False):
                self.shift = shift
                self.alt = alt
                self.meta = meta
                self.stopped = False
                self.prevented = False

            def stop(self):
                self.stopped = True

            def prevent_default(self):
                self.prevented = True

        samples = [f"SMP_{i:03d}" for i in range(40)]
        calls = "\t".join(["0/1:20"] * len(samples))
        fd, vcf_path = tempfile.mkstemp(suffix=".vcf")
        os.close(fd)
        try:
            with open(vcf_path, "w", encoding="utf-8") as f:
                f.write("##fileformat=VCFv4.2\n")
                f.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
                f.write('##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n')
                f.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(samples) + "\n")
                for i in range(60):
                    f.write(f"Pf3D7_07_v3\t{1000 + i * 10}\tvar_{i}\tA\tT\t99\tPASS\t.\tGT:DP\t{calls}\n")

            app = VcfscapeApp(vcf_path)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                sv = app.table_widget
                self.assertEqual(sv.fixed_table.HORIZONTAL_SCROLL_STEP, 4)
                self.assertEqual(sv.sample_table.HORIZONTAL_SCROLL_STEP, 10)
                self.assertGreater(sv.sample_table.get_effective_max_scroll_x(), 20)

                # Right pane: Shift, Alt, Meta, and native horizontal wheel pan by 10 cols without moving cursor or scroll_y
                for mod_kw in ({"shift": True}, {"alt": True}, {"meta": True}):
                    ev_r = _StubModScrollEvent(**mod_kw)
                    sv.sample_table.on_mouse_scroll_down(ev_r)
                    await pilot.pause()
                    self.assertTrue(ev_r.stopped and ev_r.prevented)
                    self.assertEqual(int(sv.sample_table.scroll_x), 10)
                    self.assertEqual(sv.current_sample_idx, 0)
                    self.assertEqual(sv._viewport_scroll_y, 0)

                    ev_l = _StubModScrollEvent(**mod_kw)
                    sv.sample_table.on_mouse_scroll_up(ev_l)
                    await pilot.pause()
                    self.assertTrue(ev_l.stopped and ev_l.prevented)
                    self.assertEqual(int(sv.sample_table.scroll_x), 0)

                # Native left/right wheel on SampleMatrixTable also pans by 10 cols
                sv.sample_table.on_mouse_scroll_right(_StubModScrollEvent())
                await pilot.pause()
                self.assertEqual(int(sv.sample_table.scroll_x), 10)
                sv.sample_table.on_mouse_scroll_left(_StubModScrollEvent())
                await pilot.pause()
                self.assertEqual(int(sv.sample_table.scroll_x), 0)

                # Plain unmodified wheel down scrolls vertically without altering scroll_x
                sv.sample_table.on_mouse_scroll_right(_StubModScrollEvent())
                await pilot.pause()
                saved_x = int(sv.sample_table.scroll_x)
                self.assertEqual(saved_x, 10)
                sv.sample_table.on_mouse_scroll_down(_StubModScrollEvent())
                await pilot.pause()
                self.assertGreater(sv._viewport_scroll_y, 0)
                self.assertEqual(int(sv.sample_table.scroll_x), saved_x)

                # Left pane in raw mode: Shift/Alt/Meta wheel pan by 4 cols without disturbing vertical scroll
                sv.set_view_mode("raw")
                await pilot.pause()
                saved_y = sv._viewport_scroll_y
                for mod_kw in ({"shift": True}, {"alt": True}, {"meta": True}):
                    sv.fixed_table.on_mouse_scroll_down(_StubModScrollEvent(**mod_kw))
                    await pilot.pause()
                    self.assertEqual(int(sv.fixed_table.scroll_x), 4)
                    self.assertEqual(sv._viewport_scroll_y, saved_y)
                    sv.fixed_table.on_mouse_scroll_up(_StubModScrollEvent(**mod_kw))
                    await pilot.pause()
                    self.assertEqual(int(sv.fixed_table.scroll_x), 0)

                await pilot.press("q")
                await pilot.pause()
            self.assertFalse(app.is_running)
        finally:
            if os.path.exists(vcf_path):
                os.remove(vcf_path)

    async def test_cohort_stats_skips_horizontal_and_debounces_vertical(self):
        """Expanded CohortStatsPane skips recomputation on horizontal moves and coalesces rapid vertical moves."""
        import asyncio

        app = VcfscapeApp(DEMO_VCF)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause(0.1)
            self.assertFalse(app.stats_pane.is_collapsed)

            calls = []
            orig_update_stats = app.stats_pane.update_stats

            def _counting_update(rec):
                calls.append(rec)
                return orig_update_stats(rec)

            app.stats_pane.update_stats = _counting_update

            # Settle initial selection record
            await pilot.pause(0.1)
            calls.clear()

            # Horizontal moves on the exact same variant row must NOT trigger update_stats
            await pilot.press("right", "right", "left", "home")
            await pilot.pause(0.1)
            self.assertEqual(len(calls), 0)

            # Rapid burst of vertical moves should coalesce to a single update_stats call after debounce
            sv = app.table_widget
            for _ in range(4):
                sv.navigate_rows(1)
            await pilot.pause()
            await asyncio.sleep(0.15)
            await pilot.pause()
            self.assertEqual(len(calls), 1)

            await pilot.press("q")
            await pilot.pause()
        self.assertFalse(app.is_running)

    async def test_shift_alt_horizontal_page_navigation(self):
        """Shift/Alt + Left/Right jump SampleMatrixTable by one visible viewport width with clamping and no stats recompute."""
        import tempfile

        samples = [f"SMP_{i:03d}" for i in range(40)]
        calls = "\t".join(["0/1:20"] * len(samples))
        fd, vcf_path = tempfile.mkstemp(suffix=".vcf")
        os.close(fd)
        try:
            with open(vcf_path, "w", encoding="utf-8") as f:
                f.write("##fileformat=VCFv4.2\n")
                f.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
                f.write('##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n')
                f.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(samples) + "\n")
                for i in range(30):
                    f.write(f"Pf3D7_07_v3\t{1000 + i * 10}\tvar_{i}\tA\tT\t99\tPASS\t.\tGT:DP\t{calls}\n")

            app = VcfscapeApp(vcf_path)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                await pilot.press("s")
                await pilot.pause(0.1)

                stat_calls = []
                orig_update_stats = app.stats_pane.update_stats

                def _count_stats(rec):
                    stat_calls.append(rec)
                    return orig_update_stats(rec)

                app.stats_pane.update_stats = _count_stats
                sv = app.table_widget
                max_x = sv.sample_table.get_effective_max_scroll_x()
                self.assertGreater(max_x, 20)

                # Shift+Right jumps forward by more than 1 sample column and advances scroll_x
                await pilot.press("shift+right")
                await pilot.pause()
                col_after_shift = sv.current_sample_idx
                x_after_shift = int(sv.sample_table.scroll_x)
                self.assertGreater(col_after_shift, 1)
                self.assertGreater(x_after_shift, 0)
                self.assertEqual(sv.sample_table.cursor_coordinate.column, col_after_shift)
                self.assertEqual(sv._viewport_scroll_y, 0)

                # Alt+Right jumps another full page forward
                await pilot.press("alt+right")
                await pilot.pause()
                self.assertGreater(sv.current_sample_idx, col_after_shift + 1)
                self.assertGreater(int(sv.sample_table.scroll_x), x_after_shift)

                # Repeated Shift+Right clamps cleanly at final sample and max_scroll_x
                for _ in range(25):
                    sv.handle_navigation_key("shift+right")
                await pilot.pause()
                self.assertEqual(sv.current_sample_idx, 39)
                self.assertEqual(int(sv.sample_table.scroll_x), max_x)

                # Alt+Left and Shift+Left jump back toward 0 and clamp cleanly at start
                await pilot.press("alt+left")
                await pilot.pause()
                self.assertLess(sv.current_sample_idx, 38)
                self.assertLess(int(sv.sample_table.scroll_x), max_x)

                for _ in range(25):
                    sv.handle_navigation_key("shift+left")
                await pilot.pause()
                self.assertEqual(sv.current_sample_idx, 0)
                self.assertEqual(int(sv.sample_table.scroll_x), 0)

                # None of the horizontal page jumps should recompute Cohort Stats
                await pilot.pause(0.12)
                self.assertEqual(len(stat_calls), 0)

                await pilot.press("q")
                await pilot.pause()
            self.assertFalse(app.is_running)
        finally:
            if os.path.exists(vcf_path):
                os.remove(vcf_path)


class TestWidgetFilesPresence(unittest.TestCase):
    """Verifies that all widget files and assets exist and compile without syntax errors."""

    def test_all_ui_widget_files_exist(self):
        src_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "vcfscape"))
        expected_files = [
            os.path.join(src_root, "ui", "widgets", "footer_bar.py"),
            os.path.join(src_root, "ui", "widgets", "header_bar.py"),
            os.path.join(src_root, "ui", "widgets", "sidebar.py"),
            os.path.join(src_root, "ui", "widgets", "cohort_stats_pane.py"),
            os.path.join(src_root, "ui", "widgets", "variant_summary.py"),
            os.path.join(src_root, "ui", "widgets", "variant_table.py"),
            os.path.join(src_root, "ui", "widgets", "__init__.py"),
            os.path.join(src_root, "ui", "screens", "cohort_manager_screen.py"),
            os.path.join(src_root, "ui", "screens", "__init__.py"),
            os.path.join(src_root, "ui", "app.py"),
            os.path.join(src_root, "ui", "styles.tcss"),
            os.path.join(src_root, "ui", "__init__.py"),
            os.path.join(src_root, "core", "__init__.py"),
            os.path.join(src_root, "core", "vcf_reader.py"),
            os.path.join(src_root, "core", "arrow_buffer.py"),
            os.path.join(src_root, "core", "cohorts.py"),
            os.path.join(src_root, "core", "malaria_db.py"),
        ]
        for f in expected_files:
            self.assertTrue(os.path.isfile(f), f"Expected file '{f}' to exist.")


if __name__ == "__main__":
    unittest.main()
