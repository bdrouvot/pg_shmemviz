import os
import unittest

from pg_shmemviz.server import parse_range, viewer_directory


class RangeTest(unittest.TestCase):
    def test_closed_range(self):
        self.assertEqual(parse_range("bytes=10-19", 100), (10, 19))

    def test_open_range(self):
        self.assertEqual(parse_range("bytes=90-", 100), (90, 99))

    def test_suffix_range(self):
        self.assertEqual(parse_range("bytes=-8", 100), (92, 99))

    def test_rejects_range_outside_snapshot(self):
        with self.assertRaises(IndexError):
            parse_range("bytes=100-110", 100)


class ViewerAssetTest(unittest.TestCase):
    def test_resize_controls_are_packaged_and_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        self.assertEqual(markup.count('role="separator"'), 4)
        for identifier in (
            "left-resizer",
            "overview-resizer",
            "bytes-resizer",
            "right-resizer",
        ):
            self.assertIn('id="%s"' % identifier, markup)
        for storage_key in (
            "pg_shmemviz.leftPaneWidth",
            "pg_shmemviz.rightPaneWidth",
            "pg_shmemviz.overviewPaneHeight",
            "pg_shmemviz.bytesPaneHeight",
        ):
            self.assertIn('"%s"' % storage_key, script)

    def test_segment_and_map_zoom_controls_are_packaged_and_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        for identifier in (
            "segment-select",
            "map-zoom-out",
            "map-zoom-full",
        ):
            self.assertIn('id="%s"' % identifier, markup)
        for function in (
            "setSegment",
            "setMapRange",
            "zoomMapOut",
            "setupMemoryMapEvents",
        ):
            self.assertIn("function %s" % function, script)
        self.assertIn("metadata.schema_version === 1", script)
        self.assertIn("metadata.segments = [{", script)

    def test_allocation_and_numa_map_tabs_are_packaged_and_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "style.css"),
            encoding="utf-8",
        ) as stream:
            stylesheet = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        self.assertIn('id="map-mode-tabs"', markup)
        self.assertIn('data-map-mode="allocations"', markup)
        self.assertIn('data-map-mode="numa"', markup)
        self.assertIn('role="tablist"', markup)
        self.assertIn(".map-mode-tabs", stylesheet)
        self.assertIn(".memory-overview.has-map-tabs", stylesheet)
        for function in (
            "drawAllocationMap",
            "drawNumaMap",
            "renderMapModeControls",
            "setMapMode",
        ):
            self.assertIn("function %s" % function, script)
        self.assertIn('state.mapMode === "numa"', script)
        self.assertIn("Outside captured NUMA scope", script)

    def test_byte_selection_tracks_collapsed_field_ancestry(self):
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        self.assertIn("function rowAncestry", script)
        self.assertIn("function visibleActiveField", script)
        self.assertIn('item.setAttribute("aria-current", "true")', script)
        self.assertIn('activeItem?.scrollIntoView({ block: "nearest" })', script)

    def test_physical_bytes_has_explicit_scroll_controls(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "style.css"),
            encoding="utf-8",
        ) as stream:
            stylesheet = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        self.assertIn('id="bytes-scroll-up"', markup)
        self.assertIn('id="bytes-scroll-down"', markup)
        self.assertIn("overflow-y: scroll", stylesheet)
        self.assertIn("scrollbar-gutter: stable", stylesheet)
        self.assertIn(".bytes-scroll-controls", stylesheet)
        self.assertIn("function scrollPhysicalBytes", script)
        self.assertIn(
            '$(".bytes-scroll").addEventListener("scroll", '
            "updateBytesScrollControls)",
            script,
        )

    def test_referenced_regions_are_packaged_and_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "style.css"),
            encoding="utf-8",
        ) as stream:
            stylesheet = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        self.assertIn('id="reference-section"', markup)
        self.assertIn("<details", markup)
        self.assertIn("Referenced Regions", markup)
        for function in (
            "referenceByPath",
            "activateReference",
            "renderReferences",
        ):
            self.assertIn("function %s" % function, script)
        self.assertIn("state.activeReference", script)
        self.assertIn("state.detail.references", script)
        self.assertIn('layoutRow.kind === "reference"', script)
        self.assertIn(".reference-row.active", stylesheet)
        self.assertIn(".hex-byte.reference", stylesheet)
        self.assertIn("--reference: #2d6f91", stylesheet)

    def test_snapshot_comparison_controls_and_highlights_are_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()
        with open(
            os.path.join(viewer_directory(), "comparison.css"),
            encoding="utf-8",
        ) as stream:
            stylesheet = stream.read()

        for identifier in (
            "comparison-controls",
            "change-filter",
            "comparison-summary",
            "selection-change",
        ):
            self.assertIn('id="%s"' % identifier, markup)
        for function in (
            "setupComparisonMaps",
            "loadByteDiff",
            "switchSnapshotSide",
            "normalizeSnapshot",
        ):
            self.assertIn("function %s" % function, script)
        self.assertIn("/api/layout-diff", script)
        self.assertIn("/api/diff", script)
        self.assertIn("byte-changed", script)
        self.assertIn("state.activeReference === layoutRow", script)
        self.assertIn('node.classList.add("active-start")', script)
        self.assertIn('node.classList.add("active-end")', script)
        self.assertIn('element("span", `summary-${status}`)', script)
        for status in ("changed", "added", "removed", "unchanged"):
            self.assertIn(".summary-%s" % status, stylesheet)
        self.assertIn(".comparison-summary > span", stylesheet)
        self.assertIn(".field-row.active", stylesheet)
        self.assertIn(".field-row.diff-changed", stylesheet)
        self.assertIn("--diff-changed: #7043a5", stylesheet)
        self.assertIn("--diff-changed-soft: #efe7f7", stylesheet)
        self.assertNotIn("color: #76570d", stylesheet)
        self.assertIn(".hex-byte.active.active-start", stylesheet)

    def test_navigation_history_controls_are_packaged_and_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "style.css"),
            encoding="utf-8",
        ) as stream:
            stylesheet = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        self.assertIn('id="history-back"', markup)
        self.assertIn('id="history-forward"', markup)
        self.assertIn('aria-keyshortcuts="Alt+ArrowLeft"', markup)
        self.assertIn(".history-controls", stylesheet)
        for function in (
            "captureLocation",
            "restoreLocation",
            "navigate",
            "navigateHistory",
            "updateHistoryControls",
        ):
            self.assertIn("function %s" % function, script)
        self.assertIn("state.forwardHistory = []", script)

    def test_buffercache_summary_and_selected_slot_are_wired(self):
        with open(
            os.path.join(viewer_directory(), "index.html"),
            encoding="utf-8",
        ) as stream:
            markup = stream.read()
        with open(
            os.path.join(viewer_directory(), "style.css"),
            encoding="utf-8",
        ) as stream:
            stylesheet = stream.read()
        with open(
            os.path.join(viewer_directory(), "app.js"),
            encoding="utf-8",
        ) as stream:
            script = stream.read()

        for identifier in (
            "buffercache-summary-section",
            "buffercache-section",
            "open-buffer-descriptor",
            "open-buffer-page",
        ):
            self.assertIn('id="%s"' % identifier, markup)
        for function in (
            "renderBufferCache",
            "fetchBufferCache",
            "bufferForkName",
            "resolvedOidLabel",
        ):
            self.assertIn("function %s" % function, script)
        self.assertIn("/api/buffercache", script)
        self.assertIn(".buffercache-actions", stylesheet)


if __name__ == "__main__":
    unittest.main()
