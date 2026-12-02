"""Main window coordinating the image, domain logic, and exporters."""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from app import __version__

import cv2
import numpy as np
from PySide6.QtCore import Qt, Slot, QTimer
from PySide6.QtGui import QAction, QImage, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.config.machines import (
    EPILOG_FUSION_MAKER_36,
    MachineProfile,
    MachineRepository,
)
from app.demo.demo_image import create_demo_image
from app.config.bed_references import BedReferences
from app.diagnostics_log import get_logger
from app.export.debug_exporter import export_debug_json, export_detection_bundle
from app.export.alignment_check import export_alignment_check
from app.export.epilog_dashboard import send_to_dashboard
from app.export.svg_exporter import SVGExporter, cuts_for_output
from app.export.verifier import verify_export_geometry
from app.geometry.coordinate_mapper import CoordinateMapper
from app.geometry.units import LengthUnit
from app.imaging.detector import MotifDetector, infer_panel_grid
from app.imaging.panel_grid import PanelGrid
from app.imaging.logical_layout import LogicalLayout, LayoutObservation, fit_logical_layout, layout_from_panel_grid
from app.models import (
    Detection,
    apply_logical_layout,
    center_cuts_on_visual_anchors,
    recalculate_cut_overlaps,
    resolve_cut_overlaps,
)
from app.ui.canvas import BedCanvas
from app.ui.help_widgets import DelayedHelpToolBar
from app.ui.machine_dialog import AddMachineDialog
from app.ui.navigator import NavigatorPanel
from app.ui.side_panel import SidePanel
from app.ui.detection_worker import DetectionWorker


TOOLBAR_HELP = {
    "demo": (
        "Generate a self-contained full-bed test image with twelve different "
        "printed motifs, including one intentionally invalid edge case."
    ),
    "paste": (
        "Paste a full-bed image from the Windows clipboard. Use this after Copy "
        "Background Image in Epilog Dashboard. Shortcut: Ctrl+V."
    ),
    "open": "Open a full-bed PNG, JPG, JPEG, or BMP image from this computer.",
    "detect": (
        "Detect figures and infer the repeated layout automatically. Reliable grids "
        "determine cut centres. Review the result; manual grid editing is a fallback."
    ),
    "undo": "Undo the last edit, deletion, centering, or overlap fix. Shortcut: Ctrl+Z.",
    "fix": (
        "Establish a collision-free layout by moving cut "
        "shapes to the nearest feasible positions. Cut sizes are preserved."
    ),
    "center": (
        "Keep grid-assigned cuts inside their own cells. Where feasible, contain "
        "the whole artwork without changing the selected cut size."
    ),
    "preview": (
        "Preview the exported cut areas at normal brightness while dimming the "
        "rest of the bed. Checked warning cuts are included; disabled cuts stay dimmed."
    ),
    "add": (
        "Toggle manual cut-square placement. While active, click anywhere on the bed "
        "to create a new square using the current global width and height."
    ),
    "delete": "Delete every selected cut area. Shortcut: Delete.",
    "clear": "Remove all automatic and manual detections from the current image.",
    "verify": (
        "Reconstruct the exportable SVG geometry back into image pixels, draw it "
        "as a purple overlay, and report the maximum round-trip error."
    ),
    "export": (
        "Save checked cuts inside the machine bed, including confirmed warnings. "
        "The background image is never included. Shortcut: Ctrl+E."
    ),
}


@dataclass(slots=True)
class _HistorySnapshot:
    label: str
    detections: list[Detection]
    mapper: CoordinateMapper | None
    selected_ids: set[int]
    primary_id: int | None
    cut_width_inches: float
    cut_height_inches: float
    centering_complete: bool
    panel_grid: PanelGrid | None
    detection_panel_grid: PanelGrid | None
    grid_review_complete: bool
    detection_review_complete: bool
    suppressed_grid_cells: set[tuple[int, int]]
    detection_diagnostics: dict


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"Lalikul Cut Prep  v{__version__} — Laser Bed Prototype")
        self.resize(1420, 880)
        self.setMinimumSize(1080, 700)

        self.image_bgr: np.ndarray | None = None
        self.mapper: CoordinateMapper | None = None
        self.detections: list[Detection] = []
        self.panel_grid: PanelGrid | None = None
        self.detection_panel_grid: PanelGrid | None = None
        self.logical_layout = LogicalLayout()
        self._layout_signature: tuple | None = None
        self._suppressed_grid_cells: set[tuple[int, int]] = set()
        self.selected_id: int | None = None
        self.selected_ids: set[int] = set()
        self.detector = MotifDetector()
        self.detection_diagnostics = {}
        self.svg_exporter = SVGExporter()
        self.machine_repository = MachineRepository()
        self.bed_references = BedReferences(self.machine_repository.path.parent / "bed_references")
        self.machine_profiles = self.machine_repository.all_profiles()
        self.current_machine = EPILOG_FUSION_MAKER_36
        self.working_unit = LengthUnit.INCHES
        self.cut_width_inches = 5.0
        self.cut_height_inches = 5.0
        self._review_centering_complete = False
        self._grid_review_complete = False
        self._detection_review_complete = False
        self._workflow_phase = "setup"
        self._preflight_complete = False
        self._undo_stack: list[_HistorySnapshot] = []
        self._restoring_history = False
        self._detection_worker = None
        self._close_after_detection = False

        self.canvas = BedCanvas()
        self.panel = SidePanel()
        self.panel.set_machine_profiles(
            self.machine_profiles, self.current_machine.id
        )
        self.panel.set_machine(self.current_machine)
        self.panel.set_cut_size_inches(
            self.cut_width_inches, self.cut_height_inches
        )
        self._build_toolbar()
        self._build_central_widget()
        self._build_analysis_status()
        self._build_review_shortcuts()
        self._connect_signals()
        self.panel.load_bed_reference_button.clicked.connect(self.load_bed_reference)
        self.panel.remove_bed_reference_button.clicked.connect(self.remove_bed_reference)
        self.panel.export_alignment_button.clicked.connect(self.save_alignment_check)
        self.panel.save_svg_button.clicked.connect(self.export_svg)
        self.panel.detection_report_button.clicked.connect(self.save_detection_report)
        self.panel.detection_bundle_button.clicked.connect(self.save_diagnostic_package)
        self._load_machine_reference()
        self._update_review_controls()
        self.statusBar().showMessage("Ready — choose Demo Image to start")

    def _build_analysis_status(self):
        self.analysis_status = QWidget()
        self.analysis_status.setObjectName("analysisStatus")
        layout = QHBoxLayout(self.analysis_status)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(12)
        self.analysis_label = QLabel("Analysing image…")
        self.analysis_label.setTextFormat(Qt.TextFormat.PlainText)
        self.analysis_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.analysis_progress = QProgressBar()
        self.analysis_progress.setObjectName("analysisProgress")
        self.analysis_progress.setAccessibleName("Image analysis in progress")
        self.analysis_progress.setRange(0, 0)
        self.analysis_progress.setTextVisible(False)
        self.analysis_progress.setFixedSize(140, 4)
        self.analysis_cancel = QPushButton("Cancel")
        self.analysis_cancel.setObjectName("analysisCancel")
        self.analysis_cancel.setToolTip("Cancel analysis and keep the previous cuts")
        self.analysis_cancel.clicked.connect(self._cancel_detection)
        layout.addWidget(self.analysis_label, 1)
        layout.addWidget(self.analysis_progress)
        layout.addWidget(self.analysis_cancel)
        self.statusBar().addPermanentWidget(self.analysis_status, 1)
        self.analysis_status.hide()

    def _load_machine_reference(self):
        self.detector.bed_reference = self.bed_references.load(self.current_machine.id)
        self.panel.set_bed_reference_source(
            self.bed_references.source(self.current_machine.id)
        )

    def load_bed_reference(self):
        path, _ = QFileDialog.getOpenFileName(self, "Empty-bed photo", "", "Images (*.png *.jpg *.jpeg *.bmp)")
        if not path:
            return
        try:
            image = cv2.imdecode(np.frombuffer(Path(path).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            if image is None or min(image.shape[:2]) < 100:
                raise ValueError("Choose a valid full-bed photo")
            self.bed_references.save(self.current_machine.id, image)
        except (OSError, ValueError, cv2.error) as exc:
            QMessageBox.warning(self, "Bed reference", str(exc))
            return
        self._load_machine_reference()
        self.mark_detection_settings_dirty()

    def remove_bed_reference(self):
        try:
            self.bed_references.disable(self.current_machine.id)
        except OSError as exc:
            QMessageBox.warning(self, "Bed reference", str(exc))
            return
        self._load_machine_reference()
        self.mark_detection_settings_dirty()

    def _build_toolbar(self) -> None:
        toolbar = DelayedHelpToolBar("Main tools")
        toolbar.setObjectName("mainToolbar")
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.addToolBar(toolbar)

        self.demo_action = self._action("Demo Image", self.load_demo_image)
        self.paste_action = self._action(
            "Paste Image", self.paste_image, QKeySequence.StandardKey.Paste
        )
        self.open_action = self._action("Open Image", self.open_image)
        self.detect_action = self._action("Detect", lambda: self.detect_motifs(background=True))
        self.undo_action = self._action("Undo", self.undo)
        self.undo_action.setEnabled(False)
        self.add_action = self._action("Add cut square", self._toggle_add_mode)
        self.add_action.setCheckable(True)
        self.delete_action = self._action("Delete", self.delete_selected)
        self.verify_action = self._action("Verify Export", self.verify_export)
        self.export_action = self._action(
            "Export SVG", self.export_svg, QKeySequence("Ctrl+E")
        )

        for action in (
            self.demo_action,
            self.paste_action,
            self.open_action,
        ):
            toolbar.addAction(action)
        toolbar.addAction(self.undo_action)

        for action, help_text in (
            (self.demo_action, TOOLBAR_HELP["demo"]),
            (self.paste_action, TOOLBAR_HELP["paste"]),
            (self.open_action, TOOLBAR_HELP["open"]),
            (self.detect_action, TOOLBAR_HELP["detect"]),
            (self.undo_action, TOOLBAR_HELP["undo"]),
        ):
            toolbar.register_action_help(action, help_text)
        self.addAction(self.delete_action)
        self.addAction(self.export_action)

    def _build_central_widget(self) -> None:
        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        content = QWidget()
        content_layout = QHBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        self.review_strip = self._build_workflow_panel()

        workspace = QWidget()
        workspace.setObjectName("workspaceColumn")
        workspace_layout = QGridLayout(workspace)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.addWidget(self.canvas, 0, 0)
        self.navigation_help = self._build_navigation_help()
        workspace_layout.addWidget(
            self.navigation_help,
            0,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
        )
        self.navigator = NavigatorPanel(self.canvas)
        workspace_layout.addWidget(
            self.navigator,
            0,
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
        )
        self.cut_preview_toggle = QToolButton()
        self.cut_preview_toggle.setObjectName("cutPreviewToggle")
        self.cut_preview_toggle.setText("Preview cuts")
        self.cut_preview_toggle.setCheckable(True)
        self.cut_preview_toggle.setEnabled(False)
        self.cut_preview_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cut_preview_toggle.setToolTip(TOOLBAR_HELP["preview"])
        self.cut_preview_toggle.setAccessibleDescription(TOOLBAR_HELP["preview"])
        self.cut_preview_toggle.toggled.connect(self.canvas.set_cut_preview)
        workspace_layout.addWidget(
            self.cut_preview_toggle,
            0,
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
        )

        content_layout.addWidget(workspace, 1)
        content_layout.addWidget(self.panel)
        outer.addWidget(self.review_strip)
        outer.addWidget(content, 1)
        self.setCentralWidget(central)

    def _build_workflow_panel(self) -> QFrame:
        strip = QFrame()
        strip.setObjectName("reviewWorkflow")
        layout = QHBoxLayout(strip)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(8)

        heading = QWidget()
        heading_layout = QVBoxLayout(heading)
        heading_layout.setContentsMargins(0, 0, 8, 0)
        heading_layout.setSpacing(2)
        title = QLabel("WORKFLOW")
        title.setObjectName("reviewTitle")
        heading_layout.addWidget(title)

        self.review_guidance = QLabel()
        self.review_guidance.setObjectName("reviewGuidance")
        self.review_guidance.setWordWrap(True)
        self.review_guidance.setMinimumWidth(210)
        self.review_guidance.setMaximumWidth(280)
        heading_layout.addWidget(self.review_guidance)
        layout.addWidget(heading)

        self.workflow_grid_button = QPushButton("1  Prepare image")
        self.workflow_grid_button.setObjectName("reviewAction")
        self.workflow_grid_button.setToolTip(
            "Choose the machine, image placement, units, and cut size."
        )
        self.workflow_grid_button.clicked.connect(
            lambda: self._set_workflow_phase("setup")
        )
        layout.addWidget(self.workflow_grid_button, 1)

        self.workflow_detect_button = QPushButton("2  Detect + check")
        self.workflow_detect_button.setObjectName("reviewAction")
        self.workflow_detect_button.setToolTip(TOOLBAR_HELP["detect"])
        self.workflow_detect_button.clicked.connect(lambda: self.detect_motifs(background=True))
        layout.addWidget(self.workflow_detect_button, 1)

        self.workflow_review_button = QPushButton("3  Review cuts")
        self.workflow_review_button.setObjectName("reviewAction")
        self.workflow_review_button.clicked.connect(
            lambda: self._set_workflow_phase("review")
        )
        layout.addWidget(self.workflow_review_button, 1)

        self.workflow_export_button = QPushButton("4  Export to Epilog")
        self.workflow_export_button.setObjectName("reviewAction")
        self.workflow_export_button.setToolTip(
            "Open the reviewed cuts in Epilog Dashboard at the selected bed size."
        )
        self.workflow_export_button.clicked.connect(self.open_in_epilog_dashboard)
        layout.addWidget(self.workflow_export_button, 1)

        self.add_center_button = QToolButton()
        self.add_center_button.setDefaultAction(self.add_action)
        self.add_center_button.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly
        )
        self.add_center_button.setObjectName("reviewSecondaryAction")
        self.panel.add_review_action(self.add_center_button)

        self.remove_detection_button = QPushButton("Delete selected")
        self.remove_detection_button.setObjectName("reviewAction")
        self.remove_detection_button.setToolTip(
            "Select incorrect cuts on the canvas. Shift+click selects several."
        )
        self.remove_detection_button.clicked.connect(self.delete_selected)
        self.panel.add_review_action(self.remove_detection_button)

        self.fix_overlaps_button = QPushButton("Fix overlaps")
        self.fix_overlaps_button.setObjectName("reviewAction")
        self.fix_overlaps_button.setToolTip(TOOLBAR_HELP["fix"])
        self.fix_overlaps_button.clicked.connect(self.fix_overlaps)
        self.panel.add_review_action(self.fix_overlaps_button)

        self.center_cuts_button = QPushButton("Center drawings")
        self.center_cuts_button.setObjectName("reviewAction")
        self.center_cuts_button.setToolTip(TOOLBAR_HELP["center"])
        self.center_cuts_button.clicked.connect(self.center_cuts)
        self.panel.add_review_action(self.center_cuts_button)

        self.clear_detections_button = QPushButton("Clear all")
        self.clear_detections_button.setObjectName("reviewSecondaryAction")
        self.clear_detections_button.setToolTip(TOOLBAR_HELP["clear"])
        self.clear_detections_button.clicked.connect(self.clear_detections)
        self.panel.add_review_action(self.clear_detections_button)
        return strip

    def _build_review_shortcuts(self) -> None:
        """Bind global editing shortcuts without hijacking numeric input."""
        self.delete_key_shortcut = QShortcut(
            QKeySequence(Qt.Key.Key_Delete), self
        )
        self.delete_key_shortcut.activated.connect(self.delete_selected)
        self.undo_shortcut = QShortcut(QKeySequence("Ctrl+Z"), self)
        self.undo_shortcut.activated.connect(self.undo)
        application = QApplication.instance()
        if application is not None:
            application.focusChanged.connect(self._update_review_shortcuts)

    def _update_review_shortcuts(self, _old: QWidget | None, new: QWidget | None) -> None:
        """Leave unmodified number keys available while editing numeric fields."""
        editing_value = isinstance(new, (QLineEdit, QAbstractSpinBox, QComboBox))
        for shortcut in (
            self.delete_key_shortcut,
            self.undo_shortcut,
        ):
            shortcut.setEnabled(not editing_value and self._detection_worker is None)

    def _build_navigation_help(self) -> QFrame:
        container = QFrame()
        container.setObjectName("navigationHelp")
        container.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum
        )
        container.setMaximumWidth(440)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 5, 10, 7)
        layout.setSpacing(3)

        self.navigation_toggle = QToolButton()
        self.navigation_toggle.setObjectName("navigationToggle")
        self.navigation_toggle.setText("Navigation controls")
        self.navigation_toggle.setCheckable(True)
        self.navigation_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.navigation_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.navigation_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.navigation_toggle.toggled.connect(self._toggle_navigation_help)
        layout.addWidget(
            self.navigation_toggle, 0, Qt.AlignmentFlag.AlignLeft
        )

        self.navigation_details = QWidget()
        self.navigation_details.setObjectName("navigationDetails")
        details_layout = QVBoxLayout(self.navigation_details)
        details_layout.setContentsMargins(10, 8, 10, 8)
        controls = QLabel(
            "<b>Pan</b>&nbsp;&nbsp; Space + drag / H + drag / middle-button drag"
            "<br><b>Zoom</b>&nbsp;&nbsp; Z + click / Alt + click out / Ctrl + wheel"
            "<br><b>Fit bed</b>&nbsp;&nbsp; Ctrl + 0"
            "<br><b>Navigator</b>&nbsp;&nbsp; bottom-right map: drag the red box"
            "<br><b>Edit mode</b>&nbsp;&nbsp; V or Esc"
        )
        controls.setObjectName("navigationText")
        controls.setTextFormat(Qt.TextFormat.RichText)
        details_layout.addWidget(controls)
        self.navigation_details.setVisible(False)
        layout.addWidget(
            self.navigation_details, 0, Qt.AlignmentFlag.AlignLeft
        )
        return container

    def _toggle_navigation_help(self, expanded: bool) -> None:
        self.navigation_toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        self.navigation_details.setVisible(expanded)

    def _set_workflow_phase(self, phase: str) -> None:
        """Navigate between user goals without changing job geometry."""
        if phase == "review" and (
            not self.detections or not self._detection_review_complete
        ):
            phase = "detect"
        self._workflow_phase = phase
        self.panel.set_phase(phase)
        if phase == "review":
            self._update_output_summary()
            self.cut_preview_toggle.setChecked(True)
        self._sync_layout_display()
        self._update_review_controls()

    def _sync_layout_display(self) -> None:
        """Show the effective grid during detection and evidence during review."""
        if self._workflow_phase == "detect":
            self.canvas.set_layout_visible(self.logical_layout.reliable)
            self.canvas.set_layout_review_details(False)
        elif self._workflow_phase == "review":
            visible = self.panel.show_layout_checkbox.isChecked()
            self.canvas.set_layout_visible(visible)
            self.canvas.set_layout_review_details(visible)
        else:
            self.canvas.set_layout_visible(False)
            self.canvas.set_layout_review_details(False)

    def _cut_warning_count(self) -> int:
        from app.geometry.cut_presentation import present_cut
        return sum(d.enabled and present_cut(d,self.mapper).state!='READY' for d in self.detections)

    def show_preflight(self) -> None:
        """Open the combined review, including its current output summary."""
        if not self._detection_review_complete:
            self._set_workflow_phase("detect")
            self.statusBar().showMessage(
                "Confirm that the detection is correct before checking the output",
                6000,
            )
            return
        if not self.detections or self.mapper is None:
            self.statusBar().showMessage(
                "Detect and review at least one cut before checking the output", 5000
            )
            return
        self._set_workflow_phase("review")

    def _update_output_summary(self) -> None:
        """Refresh output checks in place without a separate workflow step."""
        if not self._detection_review_complete or not self.detections or self.mapper is None:
            self._preflight_complete = False
            self.panel.verification_label.setText("Confirm the detection to review the output.")
            return
        recalculate_cut_overlaps(self.detections)
        exported = sum(item.enabled for item in self.detections)
        collisions = sum(
            item.enabled and item.overlaps_cut for item in self.detections
        )
        clipped = sum(
            item.enabled and not item.valid_cut for item in self.detections
        )
        skipped = sum(not item.enabled for item in self.detections)
        grid_crop = sum(d.enabled and d.grid_positioned and d.confirmed_artwork_clipped for d in self.detections)
        spanning = sum(bool(m.review_reason) for m in self.logical_layout.matches)
        warnings = self._cut_warning_count()
        result = verify_export_geometry(
            self.mapper, self.detections, self.panel.export_unit()
        )
        self.canvas.set_verification_rectangles(result.overlay_rectangles_px, result.overlay_corners_px)
        headline = (
            f"READY TO EXPORT: {exported} CUTS"
            if warnings == 0
            else f"EXPORTING {exported} CUTS · {warnings} WITH WARNINGS"
            if any(d.enabled and (d.cut_warning_reason(self.mapper) or d.overlaps_cut) for d in self.detections)
            else f"EXPORTING {exported} CUTS · {warnings} TO REVIEW"
        )
        self.panel.verification_label.setText(
            f"{headline}\n"
            f"Collisions: {collisions} · Clipped/outside: {clipped} · "
            f"Skipped (unchecked): {skipped}\n"
            f"Artwork spanning cells: {spanning} (review assignment)\n"
            f"Artwork beyond grid cuts: {grid_crop} (centres retained)\n"
            f"Uncertain artwork extent: {sum(d.enabled and bool(d.review_reasons or d.artwork_extent_uncertain or d.artwork_edge_review_reason(self.mapper)) for d in self.detections)}\n"
            f"Uncertain panel borders: {sum(d.enabled and bool(d.panel_boundary_review_reason(self.mapper)) for d in self.detections)}\n"
            f"Geometry check: maximum error "
            f"{max(result.maximum_error_x_px, result.maximum_error_y_px):.6g} px"
        )
        self._preflight_complete = True

    def _connect_signals(self) -> None:
        self.canvas.detection_selected.connect(self.select_detection)
        self.canvas.empty_selected.connect(self.clear_selection)
        self.canvas.edit_started.connect(self._begin_canvas_edit)
        self.canvas.center_moved.connect(
            lambda detection_id, x_px, y_px: self.move_detection(
                detection_id, x_px, y_px, record_history=False
            )
        )
        self.canvas.add_center_requested.connect(self.add_center)
        self.panel.detection_selection_changed.connect(
            self._apply_panel_selection
        )
        self.panel.enabled_changed.connect(self.set_detection_enabled)
        self.panel.machine_changed.connect(self.change_machine)
        self.panel.add_machine_requested.connect(self.add_machine)
        self.panel.working_unit_changed.connect(self.change_working_unit)
        self.panel.export_unit_combo.currentIndexChanged.connect(
            lambda _index: self._update_output_summary()
            if self._workflow_phase in {"review", "export"} else None
        )
        self.panel.cut_size_changed.connect(self.change_cut_size)
        self.panel.image_lock_changed.connect(self.canvas.set_image_locked)
        self.canvas.image_placement_changed.connect(
            lambda x_in, y_in, width_in, height_in: self.change_image_placement(
                x_in, y_in, width_in, height_in, record_history=False
            )
        )
        self.panel.grid_edit_toggled.connect(self.canvas.set_grid_edit_active)
        self.panel.grid_edit_toggled.connect(
            lambda _active: self._update_review_controls()
        )
        self.panel.grid_visibility_changed.connect(self.canvas.set_grid_visible)
        self.panel.show_layout_checkbox.toggled.connect(
            lambda _visible: self._sync_layout_display()
        )
        self.panel.layout_mode_changed.connect(
            self.change_layout_mode
        )
        self.panel.grid_dimensions_changed.connect(self.change_grid_dimensions)
        self.panel.grid_action_requested.connect(self.handle_grid_action)
        self.canvas.grid_line_moved.connect(self.move_grid_line)
        self.canvas.grid_edit_started.connect(
            lambda: self._push_history("Edit panel grid")
        )
        self.canvas.grid_edit_finished.connect(self.finish_grid_edit)
        self.panel.grid_confirmation_requested.connect(
            lambda: self.confirm_grid(background=True)
        )
        self.panel.detection_confirmation_requested.connect(
            self.confirm_detection
        )
        self.panel.grid_review_requested.connect(self.activate_grid_step)
        self.panel.detection_settings_changed.connect(
            self.mark_detection_settings_dirty
        )

    def _apply_panel_selection(self, payload: object) -> None:
        selected_ids, primary_id = payload  # type: ignore[misc]
        self.selected_ids = set(selected_ids)
        self.selected_id = primary_id
        self.canvas.set_selected_ids(self.selected_ids)
        self._update_review_controls()

    def _action(
        self,
        text: str,
        callback,
        shortcut: QKeySequence | QKeySequence.StandardKey | None = None,
    ) -> QAction:
        action = QAction(text, self)
        action.triggered.connect(callback)
        if shortcut is not None:
            action.setShortcut(shortcut)
            action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        return action

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        if self._detection_worker is not None:
            event.ignore()
            return
        if (
            event.key() == Qt.Key.Key_Z
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            self.undo()
            event.accept()
            return
        super().keyPressEvent(event)

    def _push_history(self, label: str) -> None:
        if self._restoring_history:
            return
        self._undo_stack.append(
            _HistorySnapshot(
                label=label,
                detections=copy.deepcopy(self.detections),
                mapper=copy.deepcopy(self.mapper),
                selected_ids=set(self.selected_ids),
                primary_id=self.selected_id,
                cut_width_inches=self.cut_width_inches,
                cut_height_inches=self.cut_height_inches,
                centering_complete=self._review_centering_complete,
                panel_grid=copy.deepcopy(self.panel_grid),
                detection_panel_grid=self.detection_panel_grid,
                grid_review_complete=self._grid_review_complete,
                detection_review_complete=self._detection_review_complete,
                suppressed_grid_cells=set(self._suppressed_grid_cells),
                detection_diagnostics=copy.deepcopy(self.detection_diagnostics),
            )
        )
        if len(self._undo_stack) > 50:
            self._undo_stack.pop(0)
        self.undo_action.setEnabled(True)

    def _begin_canvas_edit(self, label: str) -> None:
        self._push_history(label)

    def undo(self) -> None:
        if not self._undo_stack:
            self.statusBar().showMessage("Nothing to undo", 3000)
            return
        snapshot = self._undo_stack.pop()
        self._restoring_history = True
        try:
            self.detections = snapshot.detections
            self.mapper = snapshot.mapper
            self.selected_ids = set(snapshot.selected_ids)
            self.selected_id = snapshot.primary_id
            self.cut_width_inches = snapshot.cut_width_inches
            self.cut_height_inches = snapshot.cut_height_inches
            self._review_centering_complete = snapshot.centering_complete
            self.panel_grid = snapshot.panel_grid
            self.detection_panel_grid = snapshot.detection_panel_grid
            self._grid_review_complete = snapshot.grid_review_complete
            self._detection_review_complete = snapshot.detection_review_complete
            self._suppressed_grid_cells = set(snapshot.suppressed_grid_cells)
            self.detection_diagnostics = snapshot.detection_diagnostics
            self.panel.set_cut_size_inches(
                self.cut_width_inches, self.cut_height_inches
            )
            if self.image_bgr is not None and self.mapper is not None:
                self.canvas.set_scene(
                    self._bgr_to_qimage(self.image_bgr),
                    self.mapper,
                    self.detections,
                )
            self.panel.set_image_info(self.mapper)
            self._sync_panel_grid_ui()
            self._refresh()
            self._set_workflow_phase(
                "review"
                if self.detections and self._detection_review_complete
                else "detect"
                if self.image_bgr is not None
                else "setup"
            )
        finally:
            self._restoring_history = False
        self.undo_action.setEnabled(bool(self._undo_stack))
        self.statusBar().showMessage(f"Undid: {snapshot.label}", 5000)

    def load_demo_image(self) -> None:
        if not self._confirm_image_replacement():
            return
        self._apply_machine(EPILOG_FUSION_MAKER_36, select_in_panel=True)
        self._load_image(create_demo_image(), "Generated demo image loaded")

    def paste_image(self) -> None:
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData()
        if not mime.hasImage():
            QMessageBox.warning(
                self,
                "Paste Image",
                "The clipboard does not contain an image. In Epilog Dashboard, "
                "use Copy Background Image and then press Ctrl+V here.",
            )
            return
        qimage = clipboard.image()
        if qimage.isNull():
            QMessageBox.warning(self, "Paste Image", "The clipboard image is empty.")
            return
        if not self._confirm_image_replacement():
            return
        self._load_image(self._qimage_to_bgr(qimage), "Clipboard image loaded")

    def open_image(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self,
            "Open full-bed image",
            str(Path.cwd()),
            "Images (*.png *.jpg *.jpeg *.bmp)",
        )
        if not filename:
            return
        try:
            data = np.fromfile(filename, dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
        except (OSError, ValueError):
            image = None
        if image is None:
            QMessageBox.critical(self, "Open Image", "The selected image could not be read.")
            return
        if not self._confirm_image_replacement():
            return
        self._load_image(image, f"Loaded {Path(filename).name}")

    def _confirm_image_replacement(self) -> bool:
        if self.image_bgr is None:
            return True
        answer = QMessageBox.question(
            self,
            "Replace current job?",
            "Loading another image will replace the current grid, detections, and "
            "undo history. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _load_image(self, image_bgr: np.ndarray, message: str) -> None:
        height, width = image_bgr.shape[:2]
        self.image_bgr = np.ascontiguousarray(image_bgr)
        self.mapper = CoordinateMapper.contain_image(
            width,
            height,
            self.current_machine.bed_width_in,
            self.current_machine.bed_height_in,
        )
        self.detections = []
        self.detection_diagnostics = {}
        self.panel.set_detection_diagnostics({})
        self._suppressed_grid_cells.clear()
        self.panel_grid = None
        self.detection_panel_grid = None
        self.selected_id = None
        self.selected_ids = set()
        self._review_centering_complete = False
        self._grid_review_complete = False
        self._detection_review_complete = False
        self._preflight_complete = False
        self._undo_stack.clear()
        self.undo_action.setEnabled(False)
        self.cut_preview_toggle.setChecked(False)
        self.cut_preview_toggle.setEnabled(False)
        self.canvas.set_scene(
            self._bgr_to_qimage(self.image_bgr), self.mapper, self.detections
        )
        self.canvas.reset_view()
        self.canvas.set_image_locked(self.panel.image_locked())
        self.panel.set_image_info(self.mapper)
        self.panel.set_detections(
            self.detections, self.selected_ids, self.selected_id
        )
        self._sync_panel_grid_ui()
        self._set_workflow_phase("detect")
        self.panel.verification_label.setText("Round-trip verification not run")
        self._update_logical_layout()
        self.statusBar().showMessage(f"{message} — {width} × {height} px", 6000)

    def detect_motifs(self, replace_confirmed: bool = False, *, background: bool = False) -> None:
        if self._detection_worker is not None:
            return
        if self.image_bgr is None or self.mapper is None:
            self._request_image()
            return
        if (
            self.detections
            and not replace_confirmed
            and not self._confirm_redetection()
        ):
            return
        if background:
            self._start_detection_worker()
            return
        if self.panel_grid is not None and self._grid_review_complete:
            self.detect_in_current_grid()
            self._set_workflow_phase("detect")
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            settings = self.panel.detector_settings(self.mapper)
            result = self.detector.detect_with_layout(
                self.image_bgr, settings
            )
        except Exception as exc:  # present processing failures as UI errors
            get_logger().exception('Detection failed: %s', exc)
            QMessageBox.critical(self, "Detection failed", str(exc))
            return
        finally:
            QApplication.restoreOverrideCursor()
        self._apply_detection_result(result, self.detector.last_diagnostics)

    def _apply_detection_result(self, result, diagnostics):
        from app.imaging.scene_profile import POLICY
        self._push_history("Detect motifs")
        self.detection_diagnostics = copy.deepcopy(diagnostics)
        candidates = result.candidates
        self.panel_grid = result.panel_grid
        self.detection_panel_grid = result.panel_grid
        self.detections = [
            Detection.from_pixel_center(
                index,
                candidate.center_px,
                self.mapper,
                candidate.bounding_box_px,
                candidate.score,
                cut_width_inches=self.cut_width_inches,
                cut_height_inches=self.cut_height_inches,
                layout_observation_px=candidate.layout_center_px,
                review_reasons=candidate.review_reasons,
                source_incomplete=candidate.source_incomplete,
                artwork_extent_uncertain=candidate.artwork_extent_uncertain,
                artwork_support_boxes_px=candidate.artwork_support_boxes_px,
                cut_region_uncertainty_px=(0. if result.panel_grid and result.panel_grid.source=='manual'
                    else result.panel_grid.boundary_uncertainty_px
                    if result.panel_grid and result.panel_grid.boundary_uncertainty_px is not None
                    else POLICY.boundary_uncertainty_px*max(1.,max(self.image_bgr.shape[:2])/POLICY.max_scene_side)),
            )
            for index, candidate in enumerate(candidates, start=1)
        ]
        self._suppressed_grid_cells.clear()
        self._layout_signature = None
        self._review_centering_complete = False
        self._detection_review_complete = False
        self._preflight_complete = False
        # Detection is a generation step, not a selection command. Starting
        # with an empty selection also prevents an accidental Delete press
        # from removing the first result.
        self.selected_id = None
        self.selected_ids = set()
        self._refresh()
        self._sync_panel_grid_ui()
        self._set_workflow_phase("detect")
        valid = sum(item.enabled for item in self.detections) - self._cut_warning_count()
        detection_summary = (
            f"Detected {len(self.detections)} figures in "
            f"{self.panel_grid.columns} × {self.panel_grid.rows} panels"
            if self.panel_grid is not None
            else f"Detected {len(self.detections)} figures — {valid} ready cuts"
        )
        if diagnostics.get('layout_needs_review'):
            detection_summary = f"Review detection - check the {len(self.detections)} proposed cuts for missing or misplaced figures"
        else:
            detection_summary += " - check the result before continuing"
        self.statusBar().showMessage(detection_summary, 7000)

    def _start_detection_worker(self):
        settings = self.panel.detector_settings(self.mapper)
        guides = self.panel_grid if self._grid_review_complete else None
        job = DetectionWorker(self.image_bgr, self.detector.bed_reference, settings, guides, self)
        self._detection_worker = job
        self._update_review_shortcuts(None, QApplication.focusWidget())
        self._busy_actions = [(a, a.isEnabled()) for a in self.findChildren(QAction)]
        for action, _ in self._busy_actions:
            action.setEnabled(False)
        self.centralWidget().setEnabled(False)
        self.statusBar().clearMessage()
        self.analysis_label.setText('Analysing image…')
        self.analysis_label.setToolTip('Analysing image…')
        self.analysis_cancel.setEnabled(True)
        self.analysis_status.show()
        job.progress.connect(self._detection_progress_changed)
        job.completed.connect(self._detection_completed)
        job.failed.connect(self._detection_failed)
        job.finished.connect(self._detection_finished)
        job.start()

    @Slot()
    def _cancel_detection(self):
        if self._detection_worker is not None:
            self._detection_worker.cancel()
            self.analysis_label.setText('Cancelling analysis…')
            self.analysis_label.setToolTip('Cancelling analysis…')
            self.analysis_cancel.setEnabled(False)

    @Slot(str)
    def _detection_progress_changed(self, message):
        if self._detection_worker and not self._detection_worker.cancelled.is_set():
            self.analysis_label.setText(message)
            self.analysis_label.setToolTip(message)

    @Slot(object)
    def _detection_completed(self, payload):
        if self._detection_worker and not self._detection_worker.cancelled.is_set():
            result, diagnostics = payload
            self.detector.last_diagnostics = copy.deepcopy(diagnostics)
            self._apply_detection_result(result, diagnostics)

    @Slot(str)
    def _detection_failed(self, message):
        self.analysis_status.hide()
        QMessageBox.critical(self, 'Detection failed', message)

    @Slot()
    def _detection_finished(self):
        job = self._detection_worker
        self._detection_worker = None
        self.analysis_status.hide()
        self.centralWidget().setEnabled(True)
        self._update_review_shortcuts(None, QApplication.focusWidget())
        for action, enabled in self._busy_actions:
            action.setEnabled(enabled)
        self._update_review_controls()
        self.undo_action.setEnabled(bool(self._undo_stack))
        if job.cancelled.is_set():
            self.statusBar().showMessage('Detection cancelled; previous cuts retained', 7000)
        job.deleteLater()
        if self._close_after_detection:
            QTimer.singleShot(0, self.close)

    def closeEvent(self, event):
        if self._detection_worker is not None:
            self._close_after_detection = True
            self._detection_worker.cancel()
            event.ignore()
            return
        super().closeEvent(event)

    def activate_grid_step(self) -> None:
        """Open fallback grid editing while preserving the current cut result."""
        if self.image_bgr is None:
            self._set_workflow_phase("setup")
            self._request_image()
            return
        if self.panel_grid is None:
            self.estimate_panel_grid()
        self._set_workflow_phase("grid")
        if self.panel_grid is not None:
            self.panel.show_grid_checkbox.setChecked(True)
        self.canvas.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.statusBar().showMessage(
            "Adjust the divisions, then use this grid to detect again",
            6000,
        )

    def estimate_panel_grid(self) -> None:
        """Estimate panel divisions without committing to figure detection."""
        if self.image_bgr is None or self.mapper is None:
            return
        if self.panel.layout_mode_combo.currentData() == "free":
            self.panel_grid = None
            self._grid_review_complete = False
            self._sync_panel_grid_ui()
            self._update_review_controls()
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.panel_grid = self._infer_review_grid()
        finally:
            QApplication.restoreOverrideCursor()
        self._grid_review_complete = False
        self._sync_panel_grid_ui()
        self._update_review_controls()

    def _infer_review_grid(self) -> PanelGrid | None:
        settings = replace(self.panel.detector_settings(self.mapper), layout_mode="auto")
        result = self.detector.detect_with_layout(self.image_bgr, settings)
        return result.panel_grid or infer_panel_grid(self.image_bgr, list(result.candidates))

    def confirm_grid(self, *, background: bool = False) -> None:
        """Apply the chosen layout and re-detect without advancing the workflow.

        The confirm-grid button drives the background worker so the guided
        re-detection never blocks the interface; calling this synchronously
        (``background=False``) keeps the deterministic path used by tests.
        """
        if self._detection_worker is not None:
            return
        if self.image_bgr is None:
            self._request_image()
            return
        if (
            self.panel.layout_mode_combo.currentData() == "panels"
            and self.panel_grid is None
        ):
            self.statusBar().showMessage(
                "Create the intended rows and columns before confirming", 6000
            )
            return
        self._grid_review_complete = self.panel_grid is not None
        self.panel.edit_grid_checkbox.setChecked(False)
        self._set_workflow_phase("detect")
        self.detect_motifs(replace_confirmed=True, background=background)

    def confirm_detection(self) -> None:
        """Advance only after the user explicitly accepts the detected figures."""
        if not self.detections:
            self.statusBar().showMessage(
                "Run detection before confirming its result", 5000
            )
            return
        self._detection_review_complete = True
        self._set_workflow_phase("review")
        self.statusBar().showMessage(
            "Detection confirmed — review and adjust the cut areas", 6000
        )

    def change_layout_mode(self, mode: str) -> None:
        if self.image_bgr is None:
            self.canvas.set_panel_grid(self.panel_grid)
            return
        self._grid_review_complete = False
        self._preflight_complete = False
        if mode == "free":
            self.panel_grid = None
        elif mode == "panels" and self.panel_grid is None:
            height, width = self.image_bgr.shape[:2]
            self.panel_grid = PanelGrid.regular(width, height, 2, 2)
        elif mode == "auto":
            self.estimate_panel_grid()
        self._sync_panel_grid_ui()
        self._set_workflow_phase("grid")

    def finish_grid_edit(self) -> None:
        self._grid_review_complete = False
        self._preflight_complete = False
        self._sync_panel_grid_ui()
        self._set_workflow_phase("grid")
        self.statusBar().showMessage(
            "Grid changed — confirm the divisions before detecting again", 7000
        )

    def _confirm_redetection(self) -> bool:
        answer = QMessageBox.question(
            self,
            "Re-detect figures?",
            "Re-detection replaces the current automatic and manual cut review. "
            "You can undo the replacement afterwards. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Yes

    def mark_detection_settings_dirty(self) -> None:
        if not self.detections:
            return
        self._detection_review_complete = False
        self._preflight_complete = False
        self._set_workflow_phase("detect")
        self.statusBar().showMessage(
            "Detection settings changed — run Detect + check to apply them",
            7000,
        )

    def detect_in_current_grid(self) -> None:
        if self.image_bgr is None or self.mapper is None or self.panel_grid is None:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = self.detector.detect_with_guides(
                self.image_bgr, self.panel.detector_settings(self.mapper), self.panel_grid)
        finally:
            QApplication.restoreOverrideCursor()
        self._apply_detection_result(result, self.detector.last_diagnostics)

    def change_grid_dimensions(self, columns: int, rows: int) -> None:
        if self.image_bgr is None:
            return
        height, width = self.image_bgr.shape[:2]
        if (
            self.panel_grid is not None
            and self.panel_grid.columns == columns
            and self.panel_grid.rows == rows
        ):
            return
        self._push_history("Change panel grid")
        self._grid_review_complete = False
        self._preflight_complete = False
        if self.panel_grid is None:
            self.panel_grid = PanelGrid.regular(width, height, columns, rows)
        else:
            self.panel_grid = self.panel_grid.with_dimensions(
                width, height, columns, rows
            )
        self._sync_panel_grid_ui()
        self._set_workflow_phase("grid")

    def move_grid_line(self, axis: str, index: int, value_px: float) -> None:
        if self.panel_grid is None:
            return
        self.panel_grid = self.panel_grid.move_line(axis, index, value_px)
        self._grid_review_complete = False
        self._preflight_complete = False
        self.canvas.set_panel_grid(self.panel_grid)
        self.panel.set_grid_info(
            self.panel_grid.columns,
            self.panel_grid.rows,
            self.panel_grid.confidence,
            self.panel_grid.source,
            len(self.detections),
        )

    def handle_grid_action(self, action: str) -> None:
        if self.image_bgr is None or self.mapper is None:
            return
        if action == "redetect":
            detected = self._infer_review_grid()
            if detected is None:
                self.statusBar().showMessage(
                    "No reliable panel grid found · enter rows and columns to create one",
                    7000,
                )
                return
            self._push_history("Detect panel grid")
            self.panel_grid = detected
        elif self.panel_grid is not None and action in {
            "distribute_columns",
            "distribute_rows",
        }:
            self._push_history("Distribute panel grid")
            self.panel_grid = self.panel_grid.distribute(
                "x" if action == "distribute_columns" else "y"
            )
        else:
            return
        self._grid_review_complete = False
        self._preflight_complete = False
        self._sync_panel_grid_ui()
        self._set_workflow_phase("grid")

    def _sync_panel_grid_ui(self) -> None:
        self.canvas.set_panel_grid(self.panel_grid)
        self.panel.redetect_grid_button.setEnabled(self.image_bgr is not None)
        if self.panel_grid is None:
            self.panel.set_grid_info(None, None)
            free_mode = self.panel.layout_mode_combo.currentData() == "free"
            self.panel.set_grid_confirmation_state(
                self.image_bgr is not None and free_mode,
                self._grid_review_complete,
                False,
            )
            return
        self.panel.set_grid_info(
            self.panel_grid.columns,
            self.panel_grid.rows,
            self.panel_grid.confidence,
            self.panel_grid.source,
            len(self.detections),
        )
        self.panel.set_grid_confirmation_state(
            self.image_bgr is not None,
            self._grid_review_complete,
            True,
        )

    def _toggle_add_mode(self, active: bool) -> None:
        if active:
            self.panel.set_image_locked(True)
        self.canvas.set_add_mode(active)
        self.add_action.setText(
            "Cancel adding square" if active else "Add cut square"
        )
        if active:
            self.statusBar().showMessage(
                "Add cut square active — click anywhere on the bed"
            )
        else:
            self.statusBar().showMessage("Add cut square off", 3000)

    def add_center(self, x_px: float, y_px: float) -> None:
        if self.mapper is None:
            return
        self._push_history("Add cut square")
        next_id = max((item.id for item in self.detections), default=0) + 1
        detection = Detection.from_pixel_center(
            next_id,
            (x_px, y_px),
            self.mapper,
            bounding_box_px=None,
            score=1.0,
            manual=True,
            cut_width_inches=self.cut_width_inches,
            cut_height_inches=self.cut_height_inches,
        )
        self.detections.append(detection)
        self._review_centering_complete = False
        self.selected_id = detection.id
        self.selected_ids = {detection.id}
        self._refresh()
        self.statusBar().showMessage(f"Added cut square #{next_id:02d}", 4000)

    def move_detection(
        self,
        detection_id: int,
        x_px: float,
        y_px: float,
        record_history: bool = True,
    ) -> None:
        if self.mapper is None:
            return
        detection = self._find_detection(detection_id)
        if detection is None:
            return
        if record_history:
            self._push_history("Move cut")
        detection.move_to_pixel((x_px, y_px), self.mapper)
        self.selected_id = detection_id
        self.selected_ids = {detection_id}
        self.canvas.set_verification_rectangles({})
        self.panel.verification_label.setText("Round-trip verification not run")
        self._refresh()

    def select_detection(self, detection_id: int, additive: bool = False) -> None:
        if self._detection_review_complete:
            self._set_workflow_phase("review")
        if detection_id in self.selected_ids:
            # A second click is always a toggle-off. In a multi-selection it
            # removes just this square and preserves the other prepared cuts.
            self.selected_ids.remove(detection_id)
        elif additive:
            self.selected_ids.add(detection_id)
        else:
            self.selected_ids = {detection_id}
        self.selected_id = (
            detection_id
            if detection_id in self.selected_ids
            else next(iter(self.selected_ids), None)
        )
        self.canvas.set_selected_ids(self.selected_ids)
        self.panel.set_selected_ids(self.selected_ids, self.selected_id)
        self._update_review_controls()

    def clear_selection(self) -> None:
        self.selected_ids = set()
        self.selected_id = None
        self.canvas.set_selected_ids(set())
        self.panel.set_selected_ids(set())
        self._update_review_controls()

    def set_detection_enabled(self, detection_id: int, enabled: bool) -> None:
        detection = self._find_detection(detection_id)
        if detection is None or (detection.enabled == enabled and not (detection.auto_blocked and not enabled)):
            return
        if enabled and self.mapper is not None:
            warning = detection.cut_warning_reason(self.mapper)
            if warning:
                self.statusBar().showMessage(warning, 7000)
        self._push_history("Change export inclusion")
        detection.enabled = enabled
        detection.auto_blocked = False
        self._refresh()

    def delete_selected(self) -> None:
        if not self.selected_ids:
            self.panel.edit_grid_checkbox.setChecked(False)
            self.canvas.setFocus(Qt.FocusReason.ShortcutFocusReason)
            self.statusBar().showMessage(
                "Selection active — click a cut; Shift+click selects several",
                5000,
            )
            return
        deleted_ids = set(self.selected_ids)
        self._push_history(
            "Delete detection" if len(deleted_ids) == 1 else f"Delete {len(deleted_ids)} detections"
        )
        self._suppressed_grid_cells.update(
            item.layout_cell for item in self.detections
            if item.id in deleted_ids and item.layout_cell is not None
        )
        self.detections = [item for item in self.detections if item.id not in deleted_ids]
        self.selected_id = None
        self.selected_ids = set()
        self._refresh()
        if not self.detections:
            self._set_workflow_phase("detect")
        self.statusBar().showMessage(
            f"Deleted {len(deleted_ids)} detection"
            f"{'s' if len(deleted_ids) != 1 else ''} — Ctrl+Z to undo",
            5000,
        )

    def clear_detections(self) -> None:
        if not self.detections:
            return
        self._push_history("Clear all detections")
        self.detections = []
        self.detection_panel_grid = None
        self.selected_id = None
        self.selected_ids = set()
        self._review_centering_complete = False
        self._detection_review_complete = False
        self._refresh()
        self._set_workflow_phase("detect")
        self.statusBar().showMessage("Detections cleared", 4000)

    def fix_overlaps(self) -> None:
        """Finish review by separating cuts without cropping their artwork."""
        if self.mapper is None:
            self._request_image()
            return
        if not any(
            detection.enabled and detection.overlaps_cut
            for detection in self.detections
        ):
            self.statusBar().showMessage("No overlaps to fix", 4000)
            return
        self._push_history("Fix overlaps")
        self.selected_id = None
        self.selected_ids = set()
        moved_ids, unresolved_ids = resolve_cut_overlaps(
            self.detections, self.mapper
        )
        self._refresh()
        if unresolved_ids:
            self.statusBar().showMessage(
                f"Moved {len(moved_ids)} cuts automatically — "
                f"{len(unresolved_ids)} still collide; drag them manually or disable one",
                10000,
            )
        elif moved_ids:
            self.statusBar().showMessage(
                f"Fixed all overlaps by moving {len(moved_ids)} cuts — "
                "all moved squares still contain their drawings",
                8000,
            )
        else:
            self.statusBar().showMessage("No overlaps to fix", 4000)

    def center_cuts(self) -> None:
        """Center cuts on artwork without recreating avoidable overlaps."""
        if self.mapper is None:
            self._request_image()
            return
        if self._review_centering_complete:
            self.statusBar().showMessage(
                "Cuts are already centred; grid positions are preserved",
                5000,
            )
            return
        if any(
            detection.enabled and detection.overlaps_cut
            for detection in self.detections
        ):
            self.statusBar().showMessage(
                "Fix the overlapping cut layout before centering the drawings",
                7000,
            )
            return
        if not any(detection.enabled for detection in self.detections):
            self.statusBar().showMessage("There are no enabled cuts to center", 4000)
            return

        self._push_history("Center drawings")
        self.selected_id = None
        self.selected_ids = set()
        moved_ids, problem_ids = center_cuts_on_visual_anchors(
            self.detections, self.mapper
        )
        self._review_centering_complete = True
        self._refresh()
        if problem_ids:
            clipped_count = sum(
                detection.enabled and not detection.valid_cut
                for detection in self.detections
            )
            collision_count = sum(
                detection.enabled and detection.overlaps_cut
                for detection in self.detections
            )
            self.statusBar().showMessage(
                f"Centered {len(moved_ids)} squares with layout constraints — "
                f"{collision_count} unavoidable collisions and {clipped_count} "
                "drawings need a larger cut size or detection review",
                10000,
            )
        elif moved_ids:
            self.statusBar().showMessage(
                f"Centered {len(moved_ids)} cuts using drawing bounds and accepted layout — "
                "review complete",
                7000,
            )
        else:
            self.statusBar().showMessage(
                "All cuts are already centered on their complete drawings", 5000
            )

    def save_detection_report(self) -> None:
        """Save a reproducible run description without requiring an SVG export."""
        if self.mapper is None or not self.detection_diagnostics:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save detection report", str(Path.cwd() / "detection-report.json"),
            "JSON report (*.json)",
        )
        if not filename:
            return
        path = Path(filename)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        try:
            export_debug_json(path, self.mapper, self.detections,
                              self.working_unit, machine_name=self.current_machine.name,
                              logical_layout=self.logical_layout,
                              detection_run=self.detection_diagnostics)
        except OSError as exc:
            QMessageBox.critical(self, "Report failed", str(exc))
            return
        self.statusBar().showMessage(f"Detection report saved: {path}", 7000)

    def save_diagnostic_package(self) -> None:
        if self.mapper is None or not self.detection_diagnostics.get('identity'):
            return
        filename, _ = QFileDialog.getSaveFileName(self, 'Save diagnostic package',
            str(Path.cwd()/'detection-package.zip'), 'ZIP package (*.zip)')
        if not filename:
            return
        path = Path(filename).with_suffix('.zip')
        try:
            export_detection_bundle(path, self.image_bgr, self.detector.bed_reference,
                self.mapper, self.detections, working_unit=self.working_unit,
                machine_name=self.current_machine.name, logical_layout=self.logical_layout,
                detection_run=self.detection_diagnostics)
        except (OSError, ValueError, cv2.error) as exc:
            QMessageBox.critical(self, 'Package failed', str(exc))
            return
        self.statusBar().showMessage(f'Diagnostic package saved: {path}', 7000)

    def verify_export(self) -> None:
        if self.mapper is None:
            self._request_image()
            return
        result = verify_export_geometry(
            self.mapper, self.detections, self.panel.export_unit()
        )
        self.canvas.set_verification_rectangles(result.overlay_rectangles_px, result.overlay_corners_px)
        self.panel.set_verification_result(
            result.maximum_error_x_px, result.maximum_error_y_px
        )
        self.statusBar().showMessage(
            "Verify Export: reconstructed SVG geometry shown in purple dots — "
            f"max error X {result.maximum_error_x_px:.12f} px, "
            f"Y {result.maximum_error_y_px:.12f} px",
            10000,
        )

    def save_alignment_check(self) -> None:
        suggested = Path.cwd() / f"lalikul_alignment_{datetime.now():%Y%m%d_%H%M%S}.svg"
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save alignment check", str(suggested),
            "SVG files (*.svg)"
        )
        if not filename:
            return
        path = Path(filename).with_suffix('.svg')
        try:
            result = export_alignment_check(path, self.current_machine.bed_width_in,
                                            self.current_machine.bed_height_in,
                                            self.panel.export_unit())
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Alignment check failed", str(exc))
            return
        QMessageBox.information(
            self, "Alignment check saved",
            f"SVG: {result.svg_path}\nMeasurements: {result.measurements_path}\n"
            f"Instructions: {result.instructions_path}\n\n"
            "Import through the same workflow as your cuts. Compare all five square centres "
            "and dimensions with the bed. Record actual measurements in the sheet.\n\n"
            "This check does not change camera calibration or your current cuts."
        )

    def _confirm_output(self, exported: int, warnings: int) -> bool:
        if exported == 0:
            QMessageBox.warning(
                self,
                "No cuts selected",
                "Check at least one cut inside the bed.",
            )
            return False
        if warnings:
            answer = QMessageBox.warning(
                self,
                "Some cuts have warnings",
                f"The output includes {exported} checked cuts. "
                f"{warnings} require review. "
                "The cut details show the reasons. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            return answer == QMessageBox.StandardButton.Yes
        return True

    def open_in_epilog_dashboard(self) -> None:
        if self.mapper is None or not self._detection_review_complete:
            self.show_preflight()
            return
        self._update_output_summary()
        cuts = cuts_for_output(self.mapper, self.detections)
        if not self._confirm_output(len(cuts), self._cut_warning_count()):
            return
        width, height = self.mapper.bed_width_in, self.mapper.bed_height_in
        title = f"Lalikul {datetime.now():%Y-%m-%d %H-%M-%S} - {width:g}x{height:g} in"
        try:
            send_to_dashboard(title, width, height, [cut.square_inches for cut in cuts])
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Could not open Epilog Dashboard preview", str(exc))
            return
        self._set_workflow_phase("export")
        self.statusBar().showMessage(
            f"Queued {len(cuts)} vector cuts for Epilog Dashboard on a {width:g} × {height:g} in page.",
            10000,
        )

    def export_svg(self) -> None:
        if self.mapper is None:
            self._request_image()
            return
        if not self._detection_review_complete:
            self.show_preflight()
            return
        self._update_output_summary()
        cuts = cuts_for_output(self.mapper, self.detections)
        if not self._confirm_output(len(cuts), self._cut_warning_count()):
            return
        export_unit = self.panel.export_unit()
        if self.panel.export_uses_override() and export_unit != self.working_unit:
            answer = QMessageBox.warning(
                self,
                "Export unit differs from working unit",
                "The SVG will be exported in "
                f"{export_unit.display_name.lower()} ({export_unit.value}), while the "
                f"application is displaying {self.working_unit.display_name.lower()} "
                f"({self.working_unit.value}).\n\n"
                "All geometry will be converted, but downstream laser software may "
                "interpret explicit units or viewBox values differently. Verify the "
                "imported bed size and position before using the file.\n\nContinue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        suggested = Path.cwd() / f"lalikul_cut_{timestamp}.svg"
        filename, _ = QFileDialog.getSaveFileName(
            self, "Export cuts", str(suggested), "SVG files (*.svg)"
        )
        if not filename:
            return
        path = Path(filename)
        if path.suffix.lower() != ".svg":
            path = path.with_suffix(".svg")
        try:
            result = self.svg_exporter.export(
                path, self.mapper, self.detections, export_unit
            )
            json_path: Path | None = None
            if self.panel.debug_json_checkbox.isChecked():
                json_path = export_debug_json(
                    path.with_suffix(".json"),
                    self.mapper,
                    self.detections,
                    self.working_unit,
                    export_unit,
                    self.current_machine.name,
                    logical_layout=self.logical_layout,
                    detection_run=self.detection_diagnostics,
                )
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Export failed", str(exc))
            return
        details = f"SVG saved with {result.rectangle_count} cuts:\n{result.path}"
        if json_path is not None:
            details += f"\n\nDebug JSON:\n{json_path}"
        self.statusBar().showMessage(
            f"Exported {result.rectangle_count} cuts in {result.unit.value} to "
            f"{result.path.name}",
            7000,
        )
        QMessageBox.information(self, "Export complete", details)

    def change_machine(self, machine_id: str) -> None:
        profile = next(
            (item for item in self.machine_profiles if item.id == machine_id), None
        )
        if profile is not None:
            self._apply_machine(profile)

    def add_machine(self) -> None:
        dialog = AddMachineDialog(self)
        if dialog.exec() != AddMachineDialog.DialogCode.Accepted:
            return
        try:
            profile = self.machine_repository.add_custom_profile(*dialog.values())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Could not add machine", str(exc))
            return
        self.machine_profiles = self.machine_repository.all_profiles()
        self.panel.set_machine_profiles(self.machine_profiles, profile.id)
        self._apply_machine(profile, select_in_panel=True)
        self.statusBar().showMessage(f"Added machine profile: {profile.name}", 5000)

    def change_working_unit(self, unit_value: str) -> None:
        self.working_unit = LengthUnit(unit_value)
        self.canvas.set_working_unit(self.working_unit)
        self.panel.refresh_unit_display()
        self._refresh()

    def change_cut_size(self, width_inches: float, height_inches: float) -> None:
        if (
            abs(self.cut_width_inches - width_inches) <= 1e-12
            and abs(self.cut_height_inches - height_inches) <= 1e-12
        ):
            return
        self._push_history("Change cut size")
        self.cut_width_inches = width_inches
        self.cut_height_inches = height_inches
        if self.mapper is not None:
            for detection in self.detections:
                detection.set_cut_size(width_inches, height_inches, self.mapper)
        self._review_centering_complete = False
        self._refresh()

    def change_image_placement(
        self,
        x_in: float,
        y_in: float,
        width_in: float,
        height_in: float,
        record_history: bool = True,
    ) -> None:
        if self.image_bgr is None or self.mapper is None:
            return
        requested = (x_in, y_in, width_in, height_in)
        if all(
            abs(first - second) <= 1e-12
            for first, second in zip(
                requested, self.mapper.image_bed_rect_inches
            )
        ):
            return
        if record_history:
            self._push_history("Change image placement")
        self.mapper = CoordinateMapper(
            self.mapper.image_width_px,
            self.mapper.image_height_px,
            self.current_machine.bed_width_in,
            self.current_machine.bed_height_in,
            x_in,
            y_in,
            width_in,
            height_in,
        )
        for detection in self.detections:
            detection.recalculate_for_mapper(self.mapper)
        self._review_centering_complete = False
        self.canvas.set_scene(
            self._bgr_to_qimage(self.image_bgr), self.mapper, self.detections
        )
        self.panel.set_image_info(self.mapper)
        self._refresh()

    def _apply_machine(
        self, profile: MachineProfile, select_in_panel: bool = False
    ) -> None:
        self.current_machine = profile
        self._load_machine_reference()
        if select_in_panel:
            self.panel.select_machine_id(profile.id)
        self.panel.set_machine(profile)
        if self.image_bgr is not None:
            height, width = self.image_bgr.shape[:2]
            self.mapper = CoordinateMapper.contain_image(
                width,
                height,
                profile.bed_width_in,
                profile.bed_height_in,
            )
            for detection in self.detections:
                detection.recalculate_for_mapper(self.mapper)
            self._review_centering_complete = False
            self.canvas.set_scene(
                self._bgr_to_qimage(self.image_bgr), self.mapper, self.detections
            )
            self.canvas.reset_view()
        self.canvas.set_bed_configuration(
            profile.bed_width_in, profile.bed_height_in
        )
        self.panel.set_image_info(self.mapper)
        self._refresh()

    def _update_logical_layout(self) -> None:
        # Manual movement changes the cut, never the original observation.
        # Inferred cuts cannot contribute evidence to their own grid.
        evidence = [item for item in self.detections
                    if item.bounding_box_px is not None and not item.inferred]
        signature = (self.detection_panel_grid,self.mapper,self.cut_width_inches,self.cut_height_inches,
                     tuple((item.id, item.bounding_box_px, item.layout_observation_px,
                            item.enabled or item.auto_blocked) for item in evidence))
        if signature != self._layout_signature:
            observations = []
            for item in evidence:
                if item.enabled or item.auto_blocked:
                    x, y, width, height = item.bounding_box_px
                    observations.append(LayoutObservation(
                        item.id,
                        (x + width / 2, y + height / 2),
                        item.bounding_box_px,
                        item.layout_observation_px,
                    ))
            grid = self.detection_panel_grid
            self.logical_layout = (layout_from_panel_grid(observations, grid)
                                   if grid is not None and (grid.confidence >= .78 or grid.source == "manual")
                                   else fit_logical_layout(observations))
            self._layout_signature = signature
            if not self._restoring_history:
                for item in self.detections:
                    if item.enabled and not item.manual and not item.inferred:
                        item.layout_anchor_px = None
                        item.layout_cell = None
                        if self.mapper is not None:
                            item.recalculate_for_mapper(self.mapper)
                if self.mapper is not None:
                    apply_logical_layout(self.detections, self.mapper, self.logical_layout)
            if self.logical_layout.columns:
                self.panel.show_layout_checkbox.setChecked(True)
        self._sync_automatic_grid_cuts()
        represented = {item.layout_cell for item in self.detections if item.layout_cell is not None}
        displayed = replace(self.logical_layout, missing=tuple(
            p for p in self.logical_layout.missing if (p.column, p.row) not in represented
        ))
        self.canvas.set_logical_layout(displayed, (self.cut_width_inches, self.cut_height_inches))
        self.panel.set_logical_layout(
            displayed, sum(item.grid_positioned for item in self.detections),
        )
        self._sync_layout_display()

    def _sync_automatic_grid_cuts(self) -> None:
        """A layout gap is a proposal, never evidence for an automatic cut.

        Remove old managed placeholders on refresh/undo too. An inferred cut
        explicitly moved by the user is a manual choice and remains available.
        """
        self.detections = [item for item in self.detections
                           if not item.inferred or item.manual]

    def _refresh(self) -> None:
        self.panel.set_detection_diagnostics(self.detection_diagnostics)
        self._preflight_complete = False
        self._update_logical_layout()
        # A rectangle outside the machine bed is not a cut proposal. Keep
        # panel/artwork conflicts as warnings, but omit these rectangles from
        # every view and prevent gap filling from recreating them on refresh.
        if self.mapper is not None:
            outside = [d for d in self.detections if not d.square_inches.is_valid(
                self.mapper.bed_width_in, self.mapper.bed_height_in)]
            self._suppressed_grid_cells.update(d.layout_cell for d in outside
                                               if d.layout_cell is not None)
            outside_ids = {d.id for d in outside}
            self.detections = [d for d in self.detections if d.id not in outside_ids]
        # Restore exclusions made by the former blocking policy. Explicit
        # manual exclusions have auto_blocked=False and remain untouched.
        for detection in self.detections:
            if detection.auto_blocked:
                detection.enabled = True
                detection.auto_blocked = False
        active = [d for d in self.detections if d.enabled]
        if any(d.grid_positioned for d in active) and all(d.preserves_layout_position for d in active):
            self._review_centering_complete = True
        recalculate_cut_overlaps(self.detections)
        existing_ids = {detection.id for detection in self.detections}
        self.selected_ids.intersection_update(existing_ids)
        if self.selected_id not in self.selected_ids:
            self.selected_id = next(iter(self.selected_ids), None)
        self._update_review_controls()
        has_detections = bool(self.detections)
        self.cut_preview_toggle.setEnabled(has_detections)
        if not has_detections and self.cut_preview_toggle.isChecked():
            self.cut_preview_toggle.setChecked(False)
        self.canvas.set_detections(self.detections)
        self.canvas.set_selected_ids(self.selected_ids)
        self.canvas.set_verification_rectangles({})
        self.panel.set_detections(
            self.detections, self.selected_ids, self.selected_id
        )
        self.panel.verification_label.setText("Round-trip verification not run")
        if self._workflow_phase in {"review", "export"}:
            self._update_output_summary()
            self._update_review_controls()

    def _review_guidance_text(self, *, has_image, has_detections, selected_count,
                              collision_count, invalid_geometry_count) -> str:
        """The one-line guidance under the review controls.

        Pure: it only reads state and returns the message, so the mutually
        exclusive cases read as a flat list instead of a long if/elif chain
        inside the control-refresh method.
        """
        if not has_image:
            return "Load or paste an image to begin."
        if not has_detections:
            return "Run Detect figures first. Add a grid only if the result needs it."
        if not self._detection_review_complete:
            return "Check the detection · Continue only if every figure is correct."
        if not self._review_centering_complete:
            if selected_count:
                return (f"{selected_count} selected · Shift+click adds more · "
                        "Delete mistakes, then fix overlaps")
            if collision_count:
                return f"{collision_count} overlapping cuts · Fix layout, then center"
            return "Layout clear · Center cuts on their drawings"
        if collision_count:
            return f"Centered · {collision_count} overlapping cuts still need resolution"
        if invalid_geometry_count:
            return f"Centered · Review {invalid_geometry_count} clipped or out-of-bed cuts"
        return "Review the output summary · Export to Epilog when ready"

    def _update_review_controls(self) -> None:
        collision_count = sum(
            detection.enabled and detection.overlaps_cut
            for detection in self.detections
        )
        invalid_geometry_count = sum(
            detection.enabled and not detection.valid_cut
            for detection in self.detections
        )
        has_detections = bool(self.detections)
        has_enabled_detections = any(
            detection.enabled for detection in self.detections
        )
        selected_count = len(self.selected_ids)
        has_image = self.image_bgr is not None
        ready_count = sum(detection.enabled for detection in self.detections)
        self.workflow_grid_button.setEnabled(True)
        self.workflow_detect_button.setEnabled(has_image)
        self.workflow_review_button.setEnabled(
            has_detections and self._detection_review_complete
        )
        self.workflow_export_button.setEnabled(
            self._preflight_complete and ready_count > 0
        )
        self.panel.save_svg_button.setEnabled(self.workflow_export_button.isEnabled())
        self.add_action.setEnabled(
            has_image and self._workflow_phase == "review"
        )
        self.remove_detection_button.setEnabled(selected_count > 0)
        self.remove_detection_button.setText(
            f"Delete selected ({selected_count})"
            if selected_count
            else "Select cuts to delete"
        )
        self.fix_overlaps_button.setEnabled(
            any(d.enabled and d.overlaps_cut and not d.preserves_layout_position for d in self.detections)
        )
        self.fix_overlaps_button.setText(
            (f"Fix overlaps ({collision_count})" if self.fix_overlaps_button.isEnabled()
             else f"Grid overlaps ({collision_count}) — review scale") if collision_count
            else "✓ No overlaps"
        )
        self.center_cuts_button.setEnabled(
            has_enabled_detections
            and collision_count == 0
            and not self._review_centering_complete
        )
        self.center_cuts_button.setText(
            ("✓ Cuts centered on grid" if any(d.grid_positioned for d in self.detections)
             else "✓ Drawings centered")
            if self._review_centering_complete
            else "Center drawings"
        )
        self.panel.set_detection_review_state(
            has_detections, self._detection_review_complete, has_image=has_image,
            uncertain_grid=bool(self.detection_diagnostics.get('layout_needs_review') or
                                (self.logical_layout.columns and not self.logical_layout.reliable)),
        )
        if self.detection_panel_grid and self.detection_panel_grid.source == 'verified_print' and self.detection_panel_grid.review_reasons and not self._detection_review_complete:
            self.panel.detection_review_hint.setText(' · '.join(self.detection_panel_grid.review_reasons))
        self.review_guidance.setText(self._review_guidance_text(
            has_image=has_image, has_detections=has_detections,
            selected_count=selected_count, collision_count=collision_count,
            invalid_geometry_count=invalid_geometry_count))

        self._set_workflow_state(
            self.remove_detection_button,
            "active"
            if selected_count
            else "neutral"
            if self._review_centering_complete
            else "available",
        )
        self._set_workflow_state(
            self.workflow_detect_button,
            "complete"
            if self._detection_review_complete
            else "active"
            if self._workflow_phase in {"detect", "grid"}
            else "available"
            if has_image
            else "locked",
        )
        self._set_workflow_state(
            self.workflow_grid_button,
            "active"
            if self._workflow_phase == "setup"
            else "complete"
            if has_image
            else "available",
        )
        review_complete = (
            has_detections
            and self._review_centering_complete
            and collision_count == 0
        )
        self._set_workflow_state(
            self.workflow_review_button,
            "active"
            if self._workflow_phase == "review"
            else "warning"
            if self._detection_review_complete
            and (collision_count or invalid_geometry_count)
            else "complete"
            if review_complete
            else "available"
            if self._detection_review_complete
            else "locked",
        )
        self._set_workflow_state(
            self.workflow_export_button,
            "complete" if self._workflow_phase == "export"
            else "active" if self._preflight_complete else "locked",
        )
        self._set_workflow_state(
            self.center_cuts_button,
            "complete"
            if self._review_centering_complete
            else "active"
            if collision_count == 0
            else "locked",
        )
        self._set_workflow_state(
            self.fix_overlaps_button,
            (
                "warning"
                if self._review_centering_complete and collision_count
                else "active"
                if collision_count
                else "complete"
            ),
        )
        self.clear_detections_button.setEnabled(has_detections)

    @staticmethod
    def _set_workflow_state(button: QPushButton, state: str) -> None:
        if button.property("workflowState") == state:
            return
        button.setProperty("workflowState", state)
        button.style().unpolish(button)
        button.style().polish(button)

    def _find_detection(self, detection_id: int) -> Detection | None:
        return next((item for item in self.detections if item.id == detection_id), None)

    def _request_image(self) -> None:
        QMessageBox.information(
            self,
            "Image required",
            "Choose Demo Image, Paste Image, or Open Image first.",
        )

    @staticmethod
    def _bgr_to_qimage(image_bgr: np.ndarray) -> QImage:
        rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
        height, width = rgb.shape[:2]
        return QImage(
            rgb.data,
            width,
            height,
            int(rgb.strides[0]),
            QImage.Format.Format_RGB888,
        ).copy()

    @staticmethod
    def _qimage_to_bgr(image: QImage) -> np.ndarray:
        rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
        width, height = rgba.width(), rgba.height()
        raw = np.frombuffer(rgba.bits(), dtype=np.uint8, count=rgba.sizeInBytes())
        rows = raw.reshape(height, rgba.bytesPerLine())
        pixels = rows[:, : width * 4].reshape(height, width, 4)
        return cv2.cvtColor(pixels, cv2.COLOR_RGBA2BGR).copy()
