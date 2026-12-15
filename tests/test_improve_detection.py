"""Recovery runs inside the existing detection job, before review."""
from dataclasses import replace
import os
import time
import unittest
from unittest.mock import patch

import cv2 as cv
import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from app.imaging.alternative import _supported, recover_layout, _misassigned_strip
from app.imaging.detector import DetectorSettings, DetectionResult, MotifCandidate, MotifDetector
from app.imaging.panel_grid import PanelGrid
from app.imaging.run_diagnostics import image_identity, result_identity
from app.ui.main_window import MainWindow


def sample_result():
    grid = PanelGrid.regular(600, 400, 3, 2, confidence=.95, source="reference")
    return DetectionResult(tuple(MotifCandidate((x, y), (x-20, y-20, 40, 40), .9, 1600)
                                 for y in (100, 300) for x in (100, 300, 500)), grid)


class AlternativeDetectionTests(unittest.TestCase):
    def setUp(self):
        grid = PanelGrid.regular(700, 500, 6, 3, bounds_px=(50, 100, 650, 400),
                                 confidence=.94, source="reference")
        motifs = tuple(MotifCandidate((x, y), (x-20, y-20, 40, 40), .9, 1600)
                       for y in (150, 250, 350) for x in range(100, 601, 100))
        self.strip = DetectionResult(motifs, grid)
        self.image = np.zeros((500, 700, 3), np.uint8)

    def test_registered_evidence_is_scoped_to_one_detection(self):
        from app.imaging.alternative import _RegisteredContrast
        from app.imaging.bed_reference import FabricEvidence
        first = MotifDetector()
        second = _RegisteredContrast()
        first.bed_reference = second.bed_reference = self.image
        first._registered_pass = {}
        identity = {"input_sha256": "same"}
        evidence = FabricEvidence(np.full(self.image.shape[:2], 255, np.uint8), "matched")
        settings = DetectorSettings()
        with patch("app.imaging.bed_reference.locate_fabric", return_value=evidence) as locate, \
                patch.object(MotifDetector, "_detect_layout", return_value=self.strip) as fit, \
                patch.object(second, "_coordinate_appearance", return_value=(self.strip, True)) as check:
            first._reference_evidence(self.image, identity)
            first._registered_layout(self.image, settings, evidence.mask)
            second.registered = first._registered_pass
            second._reference_evidence(self.image, identity)
            second._registered_layout(self.image, settings, evidence.mask)
            locate.assert_called_once()
            fit.assert_called_once()
            check.assert_called_once_with(self.image, settings, self.strip, evidence.mask)
            second._reference_evidence(self.image, {"input_sha256": "changed"})
            second._registered_layout(self.image, settings, evidence.mask)
            self.assertEqual((locate.call_count, fit.call_count), (2, 2))
        with patch.object(first, "_detect_primary", side_effect=ValueError("incomplete")):
            with self.assertRaises(ValueError):
                first.detect_with_layout(self.image, settings)
        self.assertIsNone(first._registered_pass)

    def test_only_discarded_merged_grid_skips_outline_review(self):
        from app.imaging.bed_reference import FabricEvidence
        image = np.full((400, 600, 3), 210, np.uint8)
        mask = np.full(image.shape[:2], 255, np.uint8)
        settings = DetectorSettings()
        for top, accepted in ((-5, True), (-5, False), (0, False)):
            detector = MotifDetector()
            detector.bed_reference = image
            grid = PanelGrid.regular(600, 400, 3, 2, bounds_px=(0, top, 600, top+400),
                                     confidence=.95, source="reference")
            fit = replace(sample_result(), panel_grid=grid)
            with self.subTest(top=top, accepted=accepted), \
                    patch("app.imaging.bed_reference.locate_fabric",
                          return_value=FabricEvidence(mask, "matched")), \
                    patch("app.imaging.bed_reference.extend_to_fabric", return_value=grid), \
                    patch.object(detector, "_detect_layout", return_value=fit) as layout:
                original = detector._detect_primary(image, settings)
                layout.reset_mock()

                def recover(*args, **kwargs):
                    self.assertEqual(review.call_count, int(top == 0))
                    return (self.strip, {"timings_seconds": {}}) if accepted else None
                with patch.object(detector, "_review_observed_outlines",
                                  wraps=detector._review_observed_outlines) as review, \
                        patch("app.imaging.alternative.recover_layout", side_effect=recover) as retry:
                    result = detector.detect_with_layout(image, settings)
                    retry.assert_called_once()
                    layout.assert_called_once()
                    self.assertEqual(review.call_count, int(not accepted))
                    self.assertEqual(result, self.strip if accepted else original)
                    self.assertIsNone(detector._registered_pass)

    def test_confirmation_retains_full_outline_check_at_image_edge(self):
        from app.imaging.alternative import _RegisteredContrast
        detector = _RegisteredContrast()
        detector.confirm_only = True
        with patch("app.imaging.printed_composition.segment_printed_composition",
                   return_value=None) as segment:
            detector._review_observed_outlines(self.image, self.strip.candidates, self.strip.panel_grid)
            segment.assert_not_called()
            grid = PanelGrid.regular(700, 500, 6, 3, source="reference", confidence=.94)
            detector._review_observed_outlines(self.image, self.strip.candidates, grid)
            self.assertGreater(segment.call_count, 0)

    def test_parallel_outline_review_matches_serial_order_and_support(self):
        image = np.full_like(self.image, 210)
        for i, c in enumerate(self.strip.candidates):
            cv.circle(image, c.center_px, 12+i, (40, 35, 80), -1)
        detector = MotifDetector()
        args = image, self.strip.candidates, self.strip.panel_grid
        serial = detector._review_observed_outlines(*args)
        detector.parallel_outlines = True
        with patch("cv2.getNumThreads", return_value=2):
            self.assertEqual(serial, detector._review_observed_outlines(*args))

    def test_connected_parts_keep_grid_and_all_artwork_evidence(self):
        image = np.full_like(self.image, 210)
        cv.rectangle(image, (80, 120), (120, 180), (40, 50, 80), -1)
        upper = MotifCandidate((100, 130), (80, 120, 40, 20), .9, 800,
                               review_reasons=("check top",))
        lower = MotifCandidate((100, 165), (80, 155, 40, 25), .9, 1000)
        for source in ("verified_print", "reference"):
            grid = replace(self.strip.panel_grid, source=source)
            original = DetectionResult((upper, lower) + self.strip.candidates[1:], grid)
            detector = MotifDetector()
            detector.last_diagnostics = {"reference_applied": source == "reference",
                                         "timings_seconds": {}}
            with patch.object(detector, "_detect_primary", return_value=original):
                result = detector.detect_with_layout(image, DetectorSettings())
            self.assertIs(result.panel_grid, grid)
            self.assertEqual(result.candidates[1:], self.strip.candidates[1:])
            merged = result.candidates[0]
            self.assertEqual(merged.bounding_box_px, (80, 120, 40, 60))
            self.assertEqual(merged.review_reasons, upper.review_reasons)
            self.assertEqual(merged.artwork_support_boxes_px,
                             (upper.bounding_box_px, lower.bounding_box_px))
            self.assertEqual(detector.last_diagnostics["result_sha256"],
                             result_identity(result.candidates, grid))

    def test_distinct_drawings_or_incomplete_cell_are_never_combined(self):
        image = np.full_like(self.image, 210)
        a = MotifCandidate((100, 130), (80, 120, 40, 20), .9, 800)
        b = replace(a, center_px=(100, 170), bounding_box_px=(80, 160, 40, 20))
        for y in (120, 160):
            cv.rectangle(image, (80, y), (120, y+20), (40, 50, 80), -1)
        def verify(first, rest):
            original = replace(self.strip, candidates=(first, b) + rest)
            self.assertIsNone(recover_layout(image, image, DetectorSettings(), lambda _: None,
                                             original, {"reference_applied": True}))
        verify(a, self.strip.candidates[1:])
        cv.rectangle(image, (80, 130), (120, 170), (40, 50, 80), -1)
        verify(replace(a, source_incomplete=True), self.strip.candidates[1:])
        verify(a, self.strip.candidates[2:])

    def check_strip(self, candidates, second):
        second.accepted = True
        second.mask = np.full(self.image.shape[:2], 255, np.uint8)
        second.last_diagnostics = {"grid_notes": [], "timings_seconds": {}}
        second._detect_primary.return_value = replace(self.strip, candidates=tuple(
            replace(c, center_px=(c.center_px[0]+2, c.center_px[1])) for c in self.strip.candidates))
        return recover_layout(self.image, self.image, DetectorSettings(), lambda _: None,
                              replace(self.strip, candidates=candidates), {"reference_applied": True})

    def test_tab_removal_preserves_original_candidates_and_requires_confirmation(self):
        tab = MotifCandidate((150, 85), (145, 80, 10, 10), .9, 100)
        with patch("app.imaging.alternative._RegisteredContrast") as cls:
            motifs = self.strip.candidates
            for other in (replace(tab, center_px=(100, 85)), replace(tab, bounding_box_px=(90, 0, 120, 90))):
                self.assertIsNone(self.check_strip((other,) + motifs, cls.return_value))
            self.assertIsNone(self.check_strip((tab,) + motifs[1:], cls.return_value))
            cls.assert_not_called()
            result, _ = self.check_strip((tab,) + motifs, cls.return_value)
            self.assertEqual(result, self.strip)
            cls.return_value._detect_primary.side_effect = [replace(self.strip, candidates=motifs[:-1])]
            self.assertIsNone(self.check_strip((tab,) + motifs, cls.return_value))

    def test_fused_strip_fills_only_missing_positions(self):
        giant = MotifCandidate((350, 250), (25, 50, 650, 400), .9, 260000)
        known = tuple(c for c in self.strip.candidates if c.center_px[0] >= 400)
        with patch("app.imaging.alternative._RegisteredContrast") as cls:
            smaller = replace(giant, bounding_box_px=(290, 190, 120, 120))
            self.assertIsNone(self.check_strip(known + (smaller,), cls.return_value))
            self.assertIsNone(self.check_strip(known, cls.return_value))
            cls.assert_not_called()
            result, _ = self.check_strip(known + (giant,), cls.return_value)
            self.assertEqual(result.panel_grid.cell_centers_px,
                             tuple(c.center_px for c in self.strip.candidates))
            self.assertEqual(len(result.candidates), 18)
            for c in known:
                self.assertIn(c, result.candidates)
            # A second fit can place all motifs but disagree with existing centres.
            grid = self.strip.panel_grid
            shifted = replace(grid, x_lines_px=tuple(x+6 for x in grid.x_lines_px))
            cls.return_value._detect_primary.side_effect = [replace(self.strip, panel_grid=shifted)]
            self.assertIsNone(self.check_strip(known + (giant,), cls.return_value))

    def test_wide_camera_cells_need_poor_evidence_and_aligned_colour_pairs(self):
        old = PanelGrid.regular(700, 500, 3, 3, bounds_px=(50, 100, 650, 400),
                                confidence=.94, source="camera")
        fit = dict(route="camera", columns=3, rows=3, evidence_source="primary",
                   evidence_count=7, occupied_fraction=.22, aligned_fraction=.33,
                   outside_fraction=.57, seam_support=1.)
        previous = dict(layout_needs_review=True, detection_plans=[
            dict(stage="grid", selected_route="camera", hypotheses=[fit])])
        args = (self.image, None, DetectorSettings(), lambda _: None,
                DetectionResult(self.strip.candidates[::2], old), previous)
        grid = replace(self.strip.panel_grid, source="verified_print")
        with patch("app.imaging.alternative.detect_colour_divisions") as colour:
            colour.return_value = replace(self.strip, panel_grid=grid)
            result, _ = recover_layout(*args)
            self.assertEqual(result, colour.return_value)
            shifted = replace(grid, x_lines_px=tuple(x+25 for x in grid.x_lines_px))
            colour.return_value = replace(self.strip, panel_grid=shifted)
            self.assertIsNone(recover_layout(*args))
            colour.reset_mock()
            fit["outside_fraction"] = .1
            self.assertIsNone(recover_layout(*args))
            colour.assert_not_called()

    def test_registered_fabric_veto_in_working_pixels(self):
        result = sample_result()
        mask = np.full((200, 300), 255, np.uint8)
        self.assertTrue(_supported(result, (400, 600), mask))
        mask[:7] = 0
        self.assertFalse(_supported(result, (400, 600), mask))
        self.assertFalse(_supported(replace(result, candidates=result.candidates[:-1]),
                                    (400, 600), None))
        self.assertFalse(_supported(result, (400, 575), None))

    def test_plain_image_has_no_proposal(self):
        blank = np.full((400, 600, 3), 230, np.uint8)
        self.assertIsNone(recover_layout(blank, None, DetectorSettings(), lambda _: None,
                                         DetectionResult(sample_result().candidates * 2),
                                         {"layout_needs_review": True}))

    def test_rotated_colour_divisions_return_source_geometry(self):
        image = np.full((600, 900, 3), 215, np.uint8)
        rng = np.random.default_rng(42)
        centers = []
        for row in range(4):
            for col in range(6):
                x, y = 60+130*col, 40+130*row
                image[y:y+130, x:x+130] = [(130, 155, 205), (200, 180, 140)][(col+row) % 2]
                centers.append((x+65, y+65))
                cv.circle(image, centers[-1], int(rng.integers(16, 43)), (40, 50, 80), -1)
        rotation = cv.getRotationMatrix2D((449.5, 299.5), -1.5, 1)
        image = cv.warpAffine(image, rotation, (900, 600), borderMode=cv.BORDER_REFLECT)
        identity = image_identity(image)
        # Simulate the primary segmentation splitting two of the motifs.
        original = tuple(MotifCandidate(p, (*p, 10, 10), .9, 100) for p in centers)
        fragments = DetectionResult(original + original[:2])
        detector = MotifDetector()
        detector.last_diagnostics = {"layout_needs_review": True}
        with patch.object(detector, "_detect_primary", return_value=fragments):
            result = detector.detect_with_layout(image, DetectorSettings())
        diagnostics = detector.last_diagnostics
        self.assertIsNotNone(result)
        self.assertEqual(image_identity(image), identity)
        self.assertEqual(diagnostics["identity"]["image"], identity)
        self.assertEqual(diagnostics["identity"]["route"], "colour_divisions")
        grid = result.panel_grid
        self.assertEqual(diagnostics["result_sha256"], result_identity(result.candidates, grid))
        self.assertEqual((grid.columns, grid.rows, len(result.candidates)), (6, 4, 24))
        expected = cv.transform(np.array([centers], dtype=float), rotation)[0]
        np.testing.assert_allclose(grid.cell_centers_px, expected, atol=1.5)
        for candidate in result.candidates:
            x, y, w, h = candidate.bounding_box_px
            self.assertLess(np.linalg.norm(expected - [x+w/2, y+h/2], axis=1).min(), 4)


    def test_confirmed_guides_and_fixed_modes_skip_recovery(self):
        image = np.zeros((400, 600, 3), np.uint8)
        detector = MotifDetector()
        result = sample_result()
        with patch.object(detector, "_detect_primary", return_value=result), \
                patch("app.imaging.alternative.recover_layout") as recover:
            detector.detect_with_guides(image, DetectorSettings(), result.panel_grid)
            for settings in (DetectorSettings(layout_mode="free"),
                             DetectorSettings(layout_mode="panels"),
                             DetectorSettings(adaptive_planning=False)):
                self.assertIs(detector.detect_with_layout(image, settings), result)
            recover.assert_not_called()

    def test_complete_grid_or_missing_evidence_keeps_original(self):
        detector = MotifDetector()
        detector.last_diagnostics = {"reference_applied": True}
        image = np.zeros((400, 600, 3), np.uint8)
        detector.bed_reference = image
        result = sample_result()
        with patch.object(detector, "_detect_primary", return_value=result), \
                patch("app.imaging.alternative._RegisteredContrast._detect_primary") as second:
            self.assertIs(detector.detect_with_layout(image, DetectorSettings()), result)
            second.assert_not_called()
        self.assertEqual(detector.last_diagnostics, {"reference_applied": True})

    def test_bad_secondary_fit_keeps_original_and_does_not_swallow_cancellation(self):
        from app.ui.detection_worker import DetectionCancelled
        image = np.zeros((400, 600, 3), np.uint8)
        detector = MotifDetector()
        original = DetectionResult(sample_result().candidates[:1])
        with patch.object(detector, "_detect_primary", return_value=original), \
                patch("app.diagnostics_log.get_logger"), \
                patch("app.imaging.alternative.recover_layout",
                      side_effect=[ValueError("ambiguous fit"), DetectionCancelled()]):
            self.assertIs(detector.detect_with_layout(image, DetectorSettings()), original)
            with self.assertRaises(DetectionCancelled):
                detector.detect_with_layout(image, DetectorSettings())

    def test_strip_repair_preserves_old_grid_and_skips_clean_strip(self):
        image = np.zeros((450, 600, 3), np.uint8)
        grid = PanelGrid.regular(600, 450, 4, 3, bounds_px=(20, 15, 580, 435),
                                 confidence=.94, source="reference")
        motifs = tuple(MotifCandidate((x, y), (x-20, y-20, 40, 40), .9, 1600)
                       for y in (85, 225, 365) for x in (90, 230, 370, 510))
        clean = DetectionResult(motifs, grid)
        noise = tuple(MotifCandidate((x, 5), (x-2, 3, 4, 4), .5, 16) for x in (90, 230))
        duplicate = replace(clean, candidates=motifs + noise + motifs[:1])
        shifted = replace(grid, x_lines_px=tuple(x+3 for x in grid.x_lines_px))
        prior = {"reference_applied": True}
        with patch("app.imaging.alternative._RegisteredContrast") as cls:
            self.assertIsNone(recover_layout(image, image, DetectorSettings(), lambda _: None,
                                              clean, prior))
            cls.assert_not_called()
            second = cls.return_value
            second.accepted = True
            second.last_diagnostics = {"grid_notes": [], "timings_seconds": {}}
            second._detect_primary.return_value = replace(clean, panel_grid=shifted)
            second.mask = np.full(image.shape[:2], 255, np.uint8)
            repaired, _ = recover_layout(image, image, DetectorSettings(), lambda _: None,
                                          duplicate, prior)
            self.assertIs(repaired.panel_grid, grid)
            self.assertEqual(repaired.candidates, motifs)

    def test_regular_artwork_is_not_replaced_by_a_colour_fit_without_duplicates(self):
        image = np.zeros((400, 600, 3), np.uint8)
        grid = PanelGrid.regular(600, 400, 3, 3, confidence=.9, source="verified_print")
        regular = tuple(MotifCandidate((x, y), (x-20, y-20, 40, 40), .9, 1600)
                        for y in (70, 200, 330) for x in (100, 300, 500))
        with patch("app.imaging.alternative.detect_colour_divisions",
                   return_value=DetectionResult(regular, grid)):
            self.assertIsNone(recover_layout(image, None, DetectorSettings(), lambda _: None,
                                              DetectionResult(regular), {"layout_needs_review": True}))

    def test_coarse_camera_grid_requires_both_poor_ownership_and_repeated_divisions(self):
        image = np.zeros((400, 600, 3), np.uint8)
        grid = PanelGrid.regular(600, 400, 3, 2, confidence=.9, source="camera")
        primary = replace(sample_result(), panel_grid=grid)
        fit = dict(route="camera", columns=3, rows=2, evidence_source="primary",
                   evidence_count=24, unique_assignment_fraction=.25, aligned_fraction=.9,
                   occupied_fraction=1., seam_support=.7)
        previous = {"detection_plans": [{"stage": "grid", "selected_route": "camera",
                                         "hypotheses": [fit]}]}
        args = image, None, DetectorSettings(), lambda _: None, primary, previous
        with patch("app.imaging.alternative.detect_colour_divisions") as colour:
            self.assertIsNone(recover_layout(*args))
            colour.assert_not_called()
            fit["aligned_fraction"] = .25
            colour.return_value = primary
            self.assertIsNone(recover_layout(*args))
            colour.assert_called_once()
            measured = PanelGrid.regular(600, 400, 6, 4, confidence=.9, source="verified_print")
            motifs = tuple(MotifCandidate((x, y), (x-20, y-20, 40, 40), .9, 1600)
                           for y in range(50, 400, 100) for x in range(50, 600, 100))
            colour.return_value = DetectionResult(motifs, measured)
            result, _ = recover_layout(*args)
            self.assertEqual(len(result.candidates), 24)

    def test_registered_recovery_needs_more_cells_and_fabric_support(self):
        image = np.zeros((400, 600, 3), np.uint8)
        detector = MotifDetector()
        detector.bed_reference = image
        detector.last_diagnostics = {"reference_applied": True}
        grid = PanelGrid.regular(600, 400, 3, 3, confidence=.9, source="reference")
        regular = tuple(MotifCandidate((x, y), (x-20, y-20, 40, 40), .9, 1600)
                        for y in (70, 200, 330) for x in (100, 300, 500))
        result = DetectionResult(regular, grid)
        primary = DetectionResult(regular[:1])
        with patch.object(detector, "_detect_primary", return_value=primary), \
                patch("app.imaging.alternative._RegisteredContrast") as cls:
            second = cls.return_value
            second.accepted = True
            second.last_diagnostics = {"grid_notes": [], "timings_seconds": {}}
            second._detect_primary.return_value = result
            second.mask = np.zeros(image.shape[:2], np.uint8)
            self.assertIs(detector.detect_with_layout(image, DetectorSettings()), primary)
            second.mask[:] = 255
            self.assertIs(detector.detect_with_layout(image, DetectorSettings()), result)
            self.assertEqual(detector.last_diagnostics["recovery"]["previous_count"], 1)
        self.assertFalse(_misassigned_strip(result))


class DetectionFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_one_click_one_result_then_normal_review_and_undo(self):
        window = MainWindow()
        self.addCleanup(window.close)
        window._load_image(np.full((400, 600, 3), 230, np.uint8), "test")
        window.show()
        self.assertNotIn("Improve detection", [b.text() for b in window.findChildren(QPushButton)])
        primary = DetectionResult(sample_result().candidates[:1])
        diagnostics = {"timings_seconds": {}, "layout_needs_review": True}
        with patch.object(MotifDetector, "_detect_primary", return_value=primary), \
                patch("app.imaging.alternative.recover_layout",
                      return_value=(sample_result(), diagnostics)) as recover:
            window.workflow_detect_button.click()
            deadline = time.monotonic() + 8
            while window._detection_worker is not None and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertIsNone(window._detection_worker)
            recover.assert_called_once()
        self.assertIsNone(self.application.activeModalWidget())
        self.assertEqual(len(window.detections), 6)
        self.assertEqual(len(window._undo_stack), 1)
        self.assertFalse(window._detection_review_complete)
        self.assertFalse(window.workflow_export_button.isEnabled())
        window.panel.confirm_detection_button.click()
        self.assertEqual(window._workflow_phase, "review")
        window.undo()
        self.assertEqual(window.detections, [])
