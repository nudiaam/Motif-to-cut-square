import unittest
from dataclasses import replace

import cv2
import numpy as np

from app.export.epilog_dashboard import _outline
from app.export.verifier import verify_export_geometry
from app.geometry.coordinate_mapper import CoordinateMapper
from app.geometry.cut_presentation import present_cut
from app.geometry.units import LengthUnit
from app.imaging.grid_review import review_grid
from app.imaging.logical_layout import LayoutObservation, layout_from_panel_grid
from app.imaging.panel_grid import PanelGrid
from app.models import Detection, apply_logical_layout, recalculate_cut_overlaps


class PrintAlignmentTests(unittest.TestCase):
    def test_cloth_margin_and_competing_closing_rules(self):
        mapper = CoordinateMapper(1200, 800)
        grid = PanelGrid.regular(1200, 800, 6, 4, bounds_px=(45, 25, 1155, 775),
                                 source="printed", confidence=.91)
        image = np.full((800, 1200, 3), 30, np.uint8)
        image[25:776, 45:1156] = (206, 228, 238)
        for x in range(240, 1141, 180):
            image[40:761, x] = 255
        for y in range(40, 761, 180):
            image[y, 60:1141] = 255
        ink = [LayoutObservation(1, (158, 126)), LayoutObservation(2, (327, 125))]
        for rules in ((60,), (57, 63), ()):
            with self.subTest(left=rules):
                photo = image.copy()
                for x in rules:
                    photo[40:761, x] = 255
                result = review_grid(photo, grid)
                self.assertEqual(result.source, 'verified_print')
                self.assertEqual(result.ambiguous_edges, () if len(rules) == 1 else ('left',))
                cuts = [Detection.from_pixel_center(1, (158, 126), mapper),
                        Detection.from_pixel_center(2, (327, 125), mapper)]
                apply_logical_layout(cuts, mapper, layout_from_panel_grid(ink, result))
                np.testing.assert_allclose(cuts[0].center_px, (150, 130), atol=1.)
                self.assertEqual(present_cut(cuts[0], mapper).state,
                                 'READY' if len(rules) == 1 else 'POSSIBLE CROSSING')
                self.assertEqual(present_cut(cuts[1], mapper).state, 'READY')
                manual = result.with_dimensions(1200, 800, 6, 4)
                apply_logical_layout(cuts, mapper, layout_from_panel_grid(ink, manual))
                self.assertEqual(present_cut(cuts[0], mapper).state, 'READY')

    def test_shifted_grid_and_offcentre_ink_follow_print_in_both_directions(self):
        image = np.full((800, 1200, 3), 130, np.uint8)
        xs = tuple(range(100, 1101, 200))
        ys = tuple(range(100, 701, 200))
        for x in xs:
            cv2.line(image, (x, ys[0]), (x, ys[-1]), (235, 235, 235), 2)
        for y in ys:
            cv2.line(image, (xs[0], y), (xs[-1], y), (235, 235, 235), 2)
        grid = PanelGrid(tuple(x-32 for x in xs), tuple(y-38 for y in ys), .90)
        mapper = CoordinateMapper(1200, 800)
        for angle in (-2., 0., 2.):
            with self.subTest(angle=angle):
                turn = cv2.getRotationMatrix2D((600, 400), angle, 1.)
                photo = cv2.warpAffine(image, turn, (1200,800), borderMode=cv2.BORDER_REPLICATE)
                expected = turn @ (200, 200, 1)
                ink = turn @ (230, 185, 1)
                cv2.circle(photo, tuple(np.rint(ink).astype(int)), 20, (20, 70, 180), -1)
                result = review_grid(photo, grid)
                self.assertEqual(result.source, 'verified_print')
                layout = layout_from_panel_grid([LayoutObservation(1, tuple(ink))], result)
                cut = Detection.from_pixel_center(1, tuple(ink), mapper)
                apply_logical_layout([cut], mapper, layout)
                np.testing.assert_allclose(cut.center_px, expected, atol=2.)
                self.assertAlmostEqual(cut.angle_degrees, -angle, delta=.25)
                for unit in (LengthUnit.INCHES, LengthUnit.MILLIMETRES):
                    check = verify_export_geometry(mapper, [cut], unit)
                    self.assertLess(max(check.maximum_error_x_px,check.maximum_error_y_px), 1.e-7)
                corners = np.array(cut.square_inches.corners())
                np.testing.assert_allclose(np.linalg.norm(corners-np.roll(corners,1,axis=0),axis=1),5.)
                dots = _outline(cut.square_inches,600,300,12,8)
                np.testing.assert_allclose((np.array(dots[:4])+[12,8])/[600,300],corners,atol=.5/300)
                self.assertEqual(dots[0],dots[-1])

    def test_blank_photo_and_manual_guides_preserve_input_geometry(self):
        image = np.full((500,600,3),200,np.uint8)
        grid = PanelGrid.regular(600,500,4,3,source='automatic')
        self.assertIs(review_grid(image,grid),grid)
        manual = replace(grid,source='manual')
        self.assertIs(review_grid(image,manual),manual)

    def test_colour_boundaries_confirm_rotation_on_an_already_localised_panel(self):
        image = np.full((800, 1200, 3), 220, np.uint8)
        grid = PanelGrid.regular(1200, 800, 5, 3, bounds_px=(100, 100, 1100, 700),
                                 confidence=.9, source="local_contrast")
        layout = layout_from_panel_grid([], grid)
        regions = tuple(layout.cell_polygon(c, r) for r in range(3) for c in range(5))
        colours = ((100, 140, 180), (160, 185, 90), (190, 110, 150))
        for r in range(3):
            for c in range(5):
                image[100+200*r:300+200*r, 100+200*c:300+200*c] = colours[(c+r) % 3]
        turn = cv2.getRotationMatrix2D((600, 400), 1.5, 1)
        photo = cv2.warpAffine(image, turn, (1200, 800), borderMode=cv2.BORDER_REPLICATE)
        self.assertIs(review_grid(photo, grid), grid)
        measured = replace(grid, cell_regions_px=regions)
        result = review_grid(photo, measured)
        self.assertEqual(result.source, "verified_print")
        np.testing.assert_allclose(result.cell_centers_px[0], turn @ (200, 200, 1), atol=3.)

    def test_rotation_changes_overlap_and_bed_clearance(self):
        mapper = CoordinateMapper(1800,1200)
        left = Detection.from_pixel_center(1,(400,400),mapper)
        right = Detection.from_pixel_center(2,(652,400),mapper)
        recalculate_cut_overlaps([left,right])
        self.assertFalse(left.overlaps_cut)
        left.angle_degrees = 5.
        recalculate_cut_overlaps([left,right])
        self.assertTrue(left.overlaps_cut)
        at_edge = Detection.from_pixel_center(3,(125,300),mapper)
        at_edge.angle_degrees = 5.
        self.assertFalse(at_edge.square_inches.is_valid(36.,24.))
