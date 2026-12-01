import math
from typing import Optional

import numpy as np
from matplotlib.colors import ListedColormap
import pyvista as pv
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QVBoxLayout,
)
from pyvistaqt import QtInteractor

from .base_controller import BaseController

try:
    from scripts.app.widgets.stress_plot_popup import StressPlotPopup
    from scripts.modal_inspection_service import (
        SCALAR_DISP_MAG,
        SCALAR_MAX_PRINCIPAL,
        SCALAR_VON_MISES,
        STRESS_SCALARS,
        apply_amplitude_scaling,
        get_available_modes_and_frequencies,
        get_scalar_display_meta,
        has_stress_data,
        load_base_mesh_preview,
        load_base_result_mesh,
        sample_stress_along_line,
        slice_stress_on_plane,
        warp_result_mesh,
    )
except ModuleNotFoundError:
    from app.widgets.stress_plot_popup import StressPlotPopup
    from modal_inspection_service import (
        SCALAR_DISP_MAG,
        SCALAR_MAX_PRINCIPAL,
        SCALAR_VON_MISES,
        STRESS_SCALARS,
        apply_amplitude_scaling,
        get_available_modes_and_frequencies,
        get_scalar_display_meta,
        has_stress_data,
        load_base_mesh_preview,
        load_base_result_mesh,
        sample_stress_along_line,
        slice_stress_on_plane,
        warp_result_mesh,
    )


_PROBE_ACTOR_NAMES = (
    "probe_point_a",
    "probe_point_b",
    "probe_path_overlay",
    "probe_plane_overlay",
)


class CrossSectionDialog(QDialog):
    """Lightweight modal dialog for choosing Cartesian slice plane and coordinate."""

    PLANE_OPTIONS = (
        ("xOy (Normal: Z)", "xOy", (4, 5)),
        ("xOz (Normal: Y)", "xOz", (2, 3)),
        ("yOz (Normal: X)", "yOz", (0, 1)),
    )

    def __init__(self, mesh_bounds, default_plane: str = "xOz (Normal: Y)", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Define Cross-Section (Plane)")
        self.setModal(True)
        self._bounds = tuple(float(v) for v in mesh_bounds)

        layout = QVBoxLayout(self)
        bounds_text = (
            f"Mesh Bounds [mm]:  "
            f"X [{self._bounds[0]:.2f}, {self._bounds[1]:.2f}]  |  "
            f"Y [{self._bounds[2]:.2f}, {self._bounds[3]:.2f}]  |  "
            f"Z [{self._bounds[4]:.2f}, {self._bounds[5]:.2f}]"
        )
        lbl_bounds = QLabel(bounds_text, self)
        lbl_bounds.setWordWrap(True)
        layout.addWidget(lbl_bounds)

        form = QFormLayout()
        self.combo_plane = QComboBox(self)
        for label, _, _ in self.PLANE_OPTIONS:
            self.combo_plane.addItem(label)

        self.spin_coord = QDoubleSpinBox(self)
        self.spin_coord.setDecimals(2)
        self.spin_coord.setSingleStep(0.5)
        self.spin_coord.setSuffix(" mm")

        form.addRow("Plane Orientation:", self.combo_plane)
        form.addRow("Slice Coordinate:", self.spin_coord)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.combo_plane.currentTextChanged.connect(self._update_coord_bounds)
        idx = self.combo_plane.findText(default_plane)
        if idx >= 0:
            self.combo_plane.setCurrentIndex(idx)
        self._update_coord_bounds(self.combo_plane.currentText())

    def _update_coord_bounds(self, text: str) -> None:
        idx_pair = (2, 3)
        for label, _, pair in self.PLANE_OPTIONS:
            if label == text:
                idx_pair = pair
                break
        bmin = self._bounds[idx_pair[0]]
        bmax = self._bounds[idx_pair[1]]
        if bmax < bmin:
            bmin, bmax = bmax, bmin
        self.spin_coord.setRange(bmin, bmax)
        self.spin_coord.setValue(0.5 * (bmin + bmax))

    def selected_plane_type(self) -> str:
        text = self.combo_plane.currentText()
        for label, short_name, _ in self.PLANE_OPTIONS:
            if label == text:
                return short_name
        return "xOz"

    def selected_coordinate(self) -> float:
        return float(self.spin_coord.value())


class _PlotterContextEventFilter(QObject):
    """Distinguish short right-clicks from right-button zoom drags on QtInteractor."""

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self._controller = controller
        self._right_press_pos = None
        self._suppress_next_context_menu = False

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype == QEvent.MouseButtonPress and event.button() == Qt.RightButton:
            self._right_press_pos = event.position()
            self._suppress_next_context_menu = False
            return False

        if etype == QEvent.MouseButtonRelease and event.button() == Qt.RightButton:
            if self._right_press_pos is not None:
                delta = event.position() - self._right_press_pos
                self._right_press_pos = None
                if math.hypot(delta.x(), delta.y()) < 5.0:
                    self._suppress_next_context_menu = True
                    self._controller._show_context_menu(event.globalPosition().toPoint())
                    return True
            return False

        if etype == QEvent.ContextMenu:
            if self._suppress_next_context_menu:
                self._suppress_next_context_menu = False
                return True
            self._controller._show_context_menu(event.globalPos())
            return True

        if etype == QEvent.KeyPress and event.key() == Qt.Key_Escape:
            if getattr(self._controller, "_picking_mode", False):
                self._controller._cancel_stress_path_picking()
                return True

        return super().eventFilter(obj, event)


class ResultsController(BaseController):
    """Controller for Tab 3: 3D results, scalar colormaps, static probing, and animations."""

    def bind(self):
        self._plot_popups: list[StressPlotPopup] = []
        self._picking_mode: bool = False
        self._pick_points: list[np.ndarray] = []
        self._pre_pick_warp_value: Optional[int] = None
        self._has_probe_overlays: bool = False
        self._context_event_filter: Optional[_PlotterContextEventFilter] = None

        if hasattr(self.ui, "table_results"):
            self.ui.table_results.clicked.connect(self.on_table_row_selected)

        button = self._get_render_button()
        if button is not None:
            button.clicked.connect(self.render_3d_result)
            button.setEnabled(False)

        if hasattr(self.ui, "slider_warp"):
            self.ui.slider_warp.setRange(-99, 99)
            self.ui.slider_warp.valueChanged.connect(self.update_warped_mesh)

        if hasattr(self.ui, "btn_prev_mode"):
            self.ui.btn_prev_mode.clicked.connect(self.load_prev_mode)
            self.ui.btn_prev_mode.setEnabled(False)
        if hasattr(self.ui, "btn_next_mode"):
            self.ui.btn_next_mode.clicked.connect(self.load_next_mode)
            self.ui.btn_next_mode.setEnabled(False)

        if hasattr(self.ui, "btn_animation"):
            self.ui.btn_animation.clicked.connect(self.toggle_animation)

        if hasattr(self.ui, "label_mode_data"):
            self.ui.label_mode_data.setText("Mode nº: -- | Frequency: -- Hz")

        self.sync_active_scalar_from_session()
        if hasattr(self.ui, "combo_active_scalar"):
            self.ui.combo_active_scalar.currentTextChanged.connect(self._on_active_scalar_changed)

    def sync_active_scalar_from_session(self) -> None:
        if hasattr(self.ui, "combo_active_scalar"):
            self.ui.combo_active_scalar.blockSignals(True)
            self.ui.combo_active_scalar.setCurrentText(self.session.active_scalar)
            self.ui.combo_active_scalar.blockSignals(False)

    def _on_active_scalar_changed(self, text: str) -> None:
        self.session.active_scalar = text
        print(f"[ResultsController] Active scalar set to: {self.session.active_scalar}")

        if self.session.base_result_mesh is None:
            return

        if self.session.current_render_status == "solved":
            if text in STRESS_SCALARS and not has_stress_data(self.session.base_result_mesh):
                msg = (
                    "No stress data available for this model; "
                    f"falling back to {SCALAR_DISP_MAG}."
                )
                print(f"[WARNING] {msg}")
                if hasattr(self.ui, "lbl_info"):
                    self.ui.lbl_info.setText(msg)
            self.update_warped_mesh()
        elif text in STRESS_SCALARS:
            msg = (
                "Stress fields require a solved model; "
                "displaying meshed boundary preview."
            )
            print(f"[WARNING] {msg}")
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText(msg)

    def _get_render_button(self):
        if hasattr(self.ui, "btn_render_3D"):
            return self.ui.btn_render_3D
        if hasattr(self.ui, "btn_load_3d"):
            return self.ui.btn_load_3d
        return None

    def _get_results_tab_widget(self):
        if hasattr(self.ui, "tabWidget"):
            return self.ui.tabWidget
        if hasattr(self.ui, "TAB"):
            return self.ui.TAB
        return None

    def _ensure_results_plotter(self):
        if hasattr(self.ui, "frame_results_3d") and self.widgets.plotter_results is None:
            results_layout = QVBoxLayout(self.ui.frame_results_3d)
            results_layout.setContentsMargins(0, 0, 0, 0)
            try:
                self.widgets.plotter_results = QtInteractor(self.ui.frame_results_3d)
                results_layout.addWidget(self.widgets.plotter_results)
            except Exception as exc:  # noqa: BLE001
                self.widgets.plotter_results = None
                print(f"[WARNING] Could not initialize results 3D viewport: {exc}")
        self._attach_results_plotter_hooks()

    def _attach_results_plotter_hooks(self):
        plotter = getattr(self.widgets, "plotter_results", None)
        if plotter is None or not isinstance(plotter, QObject):
            return
        if getattr(plotter, "_phase4_filter_installed", False):
            return
        self._context_event_filter = _PlotterContextEventFilter(self, plotter)
        plotter.installEventFilter(self._context_event_filter)
        plotter._phase4_filter_installed = True

    def _clear_scalar_bars(self, plotter) -> None:
        if plotter is None:
            return
        scalar_bars = getattr(plotter, "scalar_bars", None)
        if scalar_bars is None or not hasattr(plotter, "remove_scalar_bar"):
            return
        for title in list(scalar_bars.keys()):
            try:
                plotter.remove_scalar_bar(title)
            except Exception:  # noqa: BLE001
                pass

    def _clear_results_scene(self) -> None:
        plotter = getattr(self.widgets, "plotter_results", None)
        if plotter is None:
            return
        self._clear_scalar_bars(plotter)
        try:
            plotter.clear()
        except Exception:  # noqa: BLE001
            pass
        self._has_probe_overlays = False

    def _get_sorted_mode_indices(self):
        return sorted(self.session.available_modes_dict.keys()) if self.session.available_modes_dict else []

    def _set_mode_navigation_state(self):
        sorted_modes = self._get_sorted_mode_indices()
        if not sorted_modes or self.session.current_mode_index not in sorted_modes:
            has_prev = False
            has_next = False
        else:
            current_pos = sorted_modes.index(self.session.current_mode_index)
            has_prev = current_pos > 0
            has_next = current_pos < (len(sorted_modes) - 1)

        if hasattr(self.ui, "btn_prev_mode"):
            self.ui.btn_prev_mode.setEnabled(has_prev)
        if hasattr(self.ui, "btn_next_mode"):
            self.ui.btn_next_mode.setEnabled(has_next)

    def _set_mode_label(self):
        if not hasattr(self.ui, "label_mode_data"):
            return

        frequency = self.session.available_modes_dict.get(self.session.current_mode_index)
        if frequency is None:
            self.ui.label_mode_data.setText(f"Mode nº: {self.session.current_mode_index} | Frequency: -- Hz")
        else:
            self.ui.label_mode_data.setText(
                f"Mode nº: {self.session.current_mode_index} | Frequency: {frequency:.1f} Hz"
            )

    def _ensure_mode_cache(self, model_name):
        if self.session.current_model_name != model_name or not self.session.available_modes_dict:
            self.session.available_modes_dict = get_available_modes_and_frequencies(
                self.session.project_dir,
                model_name,
            )

    def on_table_row_selected(self, index):
        # AGGRESSIVE TIMER STOP: Prevent animation from firing during mode switch
        if hasattr(self.widgets, 'animation_timer') and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()
        
        if self.session.job_table_df is None or self.session.job_table_df.empty:
            return
        if not index.isValid():
            return
        row = index.row()
        if row < 0 or row >= len(self.session.job_table_df):
            return
        if "Model_name" not in self.session.job_table_df.columns:
            return

        row_data = self.session.job_table_df.iloc[row]
        model_name = str(row_data.get("Model_name", "")).strip()
        mode_value = row_data.get("Mode_Index", "--")
        status_value = str(row_data.get("Status", "")).strip().lower()
        if not model_name or status_value not in {"meshed", "solved"}:
            return

        mode_index = None
        if status_value == "solved":
            try:
                mode_index = int(float(mode_value))
            except (TypeError, ValueError):
                return

        self.session.selected_result_row = {
            "Model_name": model_name,
            "Mode_Index": mode_index,
            "Status": status_value,
        }
        render_button = self._get_render_button()
        if render_button is not None:
            render_button.setEnabled(True)
        if hasattr(self.ui, "lbl_info"):
            if status_value == "solved":
                self.ui.lbl_info.setText(f"Ready to load: {model_name} (Mode {mode_index})")
            else:
                self.ui.lbl_info.setText(f"Ready to load: {model_name} (Meshed preview)")

    def render_3d_result(self):
        # AGGRESSIVE TIMER STOP: Prevent animation from interfering with initial render
        if hasattr(self.widgets, 'animation_timer') and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()
        
        self.context.controllers["setup"]._ensure_plotters()
        self._ensure_results_plotter()
        self._attach_results_plotter_hooks()

        if not self.session.selected_result_row:
            QMessageBox.warning(self.main_window, "No Result Selected", "Select a row in the results table first.")
            return

        render_button = self._get_render_button()
        if render_button is None or not hasattr(self.ui, "slider_warp"):
            QMessageBox.warning(
                self.main_window,
                "UI Incomplete",
                "Phase 5 controls are not present in the loaded .ui file (btn_render_3D/slider_warp).",
            )
            return

        render_button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            tab_widget = self._get_results_tab_widget()
            if tab_widget is not None:
                tab_widget.setCurrentIndex(2)

            model_name = self.session.selected_result_row["Model_name"]
            status_value = str(self.session.selected_result_row.get("Status", "")).strip().lower()
            if status_value == "meshed":
                self._trigger_mesh_preview(model_name)
            else:
                mode_index = self.session.selected_result_row["Mode_Index"]
                self._trigger_3d_render(model_name, mode_index)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.main_window, "3D Load Failed", str(exc))
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText(f"3D load failed: {exc}")
        finally:
            QApplication.restoreOverrideCursor()
            render_button.setEnabled(True)

    def _trigger_3d_render(self, model_name, mode_index):
        # AGGRESSIVE TIMER STOP: Prevent animation mid-mesh-load
        if hasattr(self.widgets, 'animation_timer') and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()

        if getattr(self, "_picking_mode", False):
            self._cancel_stress_path_picking()
        self.clear_probe_overlays()
        self._clear_results_scene()
        
        try:
            requested_mode = int(mode_index)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid mode index: {mode_index}")

        self._ensure_mode_cache(model_name)

        self.session.current_model_name = model_name
        self.session.current_mode_index = requested_mode
        self.session.current_render_status = "solved"

        sorted_modes = self._get_sorted_mode_indices()
        if sorted_modes and self.session.current_mode_index not in self.session.available_modes_dict:
            self.session.current_mode_index = sorted_modes[0]

        self.session.base_result_mesh, _ = load_base_result_mesh(
            self.session.project_dir,
            model_name,
            self.session.current_mode_index,
            input_amplitude_um=self.session.input_amplitude,
        )
        self.session.result_camera_initialized = False
        self._attach_results_plotter_hooks()
        self.update_warped_mesh()

        if hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText(f"Loaded: {model_name} (Mode {self.session.current_mode_index})")

        self._set_mode_label()
        self._set_mode_navigation_state()

    def _trigger_mesh_preview(self, model_name):
        # AGGRESSIVE TIMER STOP: Prevent animation during mesh preview load
        if hasattr(self.widgets, 'animation_timer') and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()

        if getattr(self, "_picking_mode", False):
            self._cancel_stress_path_picking()
        self.clear_probe_overlays()
        self._clear_results_scene()
        
        self.session.current_model_name = model_name
        self.session.current_mode_index = None
        self.session.current_render_status = "meshed"
        self.session.available_modes_dict = {}
        self.session.base_result_mesh = load_base_mesh_preview(self.session.project_dir, model_name)
        self.session.result_camera_initialized = False
        self._attach_results_plotter_hooks()
        self.update_warped_mesh()

        if hasattr(self.ui, "label_mode_data"):
            self.ui.label_mode_data.setText("Mode nº: -- | Frequency: -- Hz")
        if hasattr(self.ui, "btn_prev_mode"):
            self.ui.btn_prev_mode.setEnabled(False)
        if hasattr(self.ui, "btn_next_mode"):
            self.ui.btn_next_mode.setEnabled(False)
        if hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText(f"Loaded: {model_name} (Meshed preview)")

    def load_next_mode(self):
        # AGGRESSIVE TIMER STOP: Prevent animation during mode navigation
        if hasattr(self.widgets, 'animation_timer') and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()
        
        sorted_modes = self._get_sorted_mode_indices()
        if not self.session.current_model_name or not sorted_modes:
            return
        if self.session.current_mode_index not in sorted_modes:
            return

        current_pos = sorted_modes.index(self.session.current_mode_index)
        if current_pos >= len(sorted_modes) - 1:
            return

        new_mode = sorted_modes[current_pos + 1]
        self._trigger_3d_render(self.session.current_model_name, new_mode)

    def load_prev_mode(self):
        # AGGRESSIVE TIMER STOP: Prevent animation during mode navigation
        if hasattr(self.widgets, 'animation_timer') and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()
        
        sorted_modes = self._get_sorted_mode_indices()
        if not self.session.current_model_name or not sorted_modes:
            return
        if self.session.current_mode_index not in sorted_modes:
            return

        current_pos = sorted_modes.index(self.session.current_mode_index)
        if current_pos <= 0:
            return

        new_mode = sorted_modes[current_pos - 1]
        self._trigger_3d_render(self.session.current_model_name, new_mode)

    def update_warped_mesh(self, *_):
        if self.session.base_result_mesh is None or self.widgets.plotter_results is None:
            return

        plotter = self.widgets.plotter_results
        self._clear_scalar_bars(plotter)

        if self.session.current_render_status == "solved":
            slider_val = self.ui.slider_warp.value() if hasattr(self.ui, "slider_warp") else 0
            warped, resolved_scalar = warp_result_mesh(
                self.session.base_result_mesh,
                slider_val,
                scalar_name=self.session.active_scalar,
            )
            meta = get_scalar_display_meta(warped, resolved_scalar)
            plotter.add_mesh(
                warped,
                name="result_mesh",
                scalars=meta["scalar_name"],
                cmap=meta["cmap"],
                clim=meta["clim"],
                show_scalar_bar=True,
                scalar_bar_args={"title": meta["colorbar_title"]},
                opacity=0.92,
                show_edges=True,
                edge_color="gray",
                reset_camera=False,
            )
        elif "Boundary_Nodes" in self.session.base_result_mesh.point_data:
            binary_cmap = ListedColormap(["#B0BEC5", "#FF0000"])
            plotter.add_mesh(
                self.session.base_result_mesh,
                name="result_mesh",
                scalars="Boundary_Nodes",
                cmap=binary_cmap,
                clim=[0, 1],
                n_colors=2,
                categories=True,
                show_scalar_bar=False,
                scalar_bar_args={"title": "Boundary Nodes", "n_labels": 2},
                opacity=0.92,
                show_edges=True,
                edge_color="gray",
                reset_camera=False,
            )
        else:
            plotter.add_mesh(
                self.session.base_result_mesh,
                name="result_mesh",
                color="#B0BEC5",
                opacity=0.92,
                show_edges=True,
                edge_color="gray",
                reset_camera=False,
            )

        if not self.session.result_camera_initialized:
            plotter.reset_camera()
            self.session.result_camera_initialized = True

    def rescale_active_result_mesh(self) -> None:
        """Re-scale loaded 3D point-data scalars in place after input amplitude changes."""
        if self.session.base_result_mesh is None or self.session.current_render_status != "solved":
            return
        apply_amplitude_scaling(self.session.base_result_mesh, input_amplitude_um=self.session.input_amplitude)
        self.update_warped_mesh()

    def _pause_animation_if_active(self) -> None:
        if hasattr(self.widgets, "animation_timer") and self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()
            if hasattr(self.ui, "btn_animation"):
                self.ui.btn_animation.setText("Make it move!")

    def _resolve_probe_scalar(self) -> Optional[str]:
        if self.session.base_result_mesh is None or self.session.current_render_status != "solved":
            return None
        if not has_stress_data(self.session.base_result_mesh):
            return None
        if self.session.active_scalar == SCALAR_MAX_PRINCIPAL:
            return SCALAR_MAX_PRINCIPAL
        return SCALAR_VON_MISES

    def _show_context_menu(self, global_pos) -> None:
        menu = QMenu(self.main_window)
        probed_scalar = self._resolve_probe_scalar()
        can_probe = probed_scalar is not None

        action_path = menu.addAction("Define Stress Path (Line)")
        action_plane = menu.addAction("Define Cross-Section (Plane)")
        menu.addSeparator()
        action_clear = menu.addAction("Clear Probe Overlays")

        action_path.setEnabled(can_probe)
        action_plane.setEnabled(can_probe)
        action_clear.setEnabled(self._has_probe_overlays)

        action_path.triggered.connect(self.start_stress_path_picking)
        action_plane.triggered.connect(self.open_cross_section_dialog)
        action_clear.triggered.connect(self.clear_probe_overlays)

        menu.exec(global_pos)

    def _disable_results_picking(self) -> None:
        plotter = getattr(self.widgets, "plotter_results", None)
        if plotter is not None and hasattr(plotter, "disable_picking"):
            try:
                plotter.disable_picking()
            except Exception:  # noqa: BLE001
                pass

    def _remove_probe_actor(self, actor_name: str) -> None:
        plotter = getattr(self.widgets, "plotter_results", None)
        if plotter is not None and hasattr(plotter, "remove_actor"):
            try:
                plotter.remove_actor(actor_name)
            except Exception:  # noqa: BLE001
                pass

    def clear_probe_overlays(self) -> None:
        for actor_name in _PROBE_ACTOR_NAMES:
            self._remove_probe_actor(actor_name)
        self._has_probe_overlays = False

    def _restore_pre_pick_warp(self) -> None:
        if self._pre_pick_warp_value is not None and hasattr(self.ui, "slider_warp"):
            saved_val = int(self._pre_pick_warp_value)
            self._pre_pick_warp_value = None
            self.ui.slider_warp.setValue(saved_val)
        else:
            self._pre_pick_warp_value = None

    def _cancel_stress_path_picking(self) -> None:
        self._picking_mode = False
        self._pick_points = []
        self._disable_results_picking()
        self._remove_probe_actor("probe_point_a")
        self._restore_pre_pick_warp()
        if hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText("Stress path picking cancelled.")

    def start_stress_path_picking(self) -> None:
        if self._resolve_probe_scalar() is None:
            msg = "Load a solved 3D result with stress data before probing."
            print(f"[WARNING] {msg}")
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText(msg)
            return

        plotter = getattr(self.widgets, "plotter_results", None)
        if plotter is None:
            return

        self._pause_animation_if_active()
        self._remove_probe_actor("probe_point_a")
        self._remove_probe_actor("probe_point_b")
        self._remove_probe_actor("probe_path_overlay")

        if hasattr(self.ui, "slider_warp"):
            self._pre_pick_warp_value = int(self.ui.slider_warp.value())
            if self._pre_pick_warp_value != 0:
                self.ui.slider_warp.setValue(0)
        else:
            self._pre_pick_warp_value = None

        self._picking_mode = True
        self._pick_points = []
        prompt = "Click Point A on the 3D mesh (Esc to cancel)..."
        print(f"[PROBE] {prompt}")
        if hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText(prompt)

        self._disable_results_picking()
        try:
            if hasattr(plotter, "enable_surface_point_picking"):
                plotter.enable_surface_point_picking(
                    callback=self._on_stress_path_point_picked,
                    left_clicking=True,
                    show_point=False,
                    show_message=False,
                )
            elif hasattr(plotter, "enable_point_picking"):
                plotter.enable_point_picking(
                    callback=self._on_stress_path_point_picked,
                    left_clicking=True,
                    show_point=False,
                    show_message=False,
                )
        except Exception as exc:  # noqa: BLE001
            self._picking_mode = False
            self._restore_pre_pick_warp()
            print(f"[WARNING] Could not start point picking: {exc}")

    def _on_stress_path_point_picked(self, point, *_args) -> None:
        if not self._picking_mode or point is None:
            return
        if self.session.base_result_mesh is None:
            self._cancel_stress_path_picking()
            return

        pt = np.asarray(point, dtype=float)
        if pt.shape != (3,) or not np.all(np.isfinite(pt)):
            return

        plotter = self.widgets.plotter_results
        bounds = self.session.base_result_mesh.bounds
        diag = math.sqrt(
            (bounds[1] - bounds[0]) ** 2
            + (bounds[3] - bounds[2]) ** 2
            + (bounds[5] - bounds[4]) ** 2
        )
        sphere_radius = max(0.015 * diag, 0.25)

        self._pick_points.append(pt)
        if len(self._pick_points) == 1:
            if plotter is not None:
                plotter.add_mesh(
                    pv.Sphere(radius=sphere_radius, center=pt),
                    name="probe_point_a",
                    color="crimson",
                    pickable=False,
                    reset_camera=False,
                )
            prompt = "Click Point B on the 3D mesh (Esc to cancel)..."
            print(f"[PROBE] {prompt}")
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText(prompt)
            return

        point_a = self._pick_points[0]
        point_b = self._pick_points[1]
        self._picking_mode = False
        self._pick_points = []
        self._disable_results_picking()

        if plotter is not None:
            plotter.add_mesh(
                pv.Sphere(radius=sphere_radius, center=point_b),
                name="probe_point_b",
                color="crimson",
                pickable=False,
                reset_camera=False,
            )
            plotter.add_mesh(
                pv.Line(point_a, point_b, resolution=1),
                name="probe_path_overlay",
                color="red",
                line_width=4,
                pickable=False,
                reset_camera=False,
            )
            self._has_probe_overlays = True

        self._restore_pre_pick_warp()

        probed_scalar = self._resolve_probe_scalar()
        if probed_scalar is None:
            return

        try:
            distances_mm, base_stress_mpa = sample_stress_along_line(
                self.session.base_result_mesh,
                point_a,
                point_b,
                scalar_name=probed_scalar,
                resolution=100,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.main_window, "Stress Path Failed", str(exc))
            return

        model_name = self.session.current_model_name or "Model"
        mode_num = self.session.current_mode_index
        popup = StressPlotPopup(
            mode="path",
            distances_mm=distances_mm,
            base_stress_mpa=base_stress_mpa,
            nominal_amplitude_um=self.session.input_amplitude,
            yield_strength_mpa=self.session.yield_strength,
            scalar_label=probed_scalar,
            title=f"Stress Path — {model_name} (Mode {mode_num})",
            parent=self.main_window,
        )
        self._register_popup(popup)
        popup.show()
        if hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText(
                f"Stress Path extracted ({probed_scalar}): "
                f"({point_a[0]:.1f}, {point_a[1]:.1f}, {point_a[2]:.1f}) -> "
                f"({point_b[0]:.1f}, {point_b[1]:.1f}, {point_b[2]:.1f}) mm"
            )

    def open_cross_section_dialog(self) -> None:
        probed_scalar = self._resolve_probe_scalar()
        if probed_scalar is None:
            msg = "Load a solved 3D result with stress data before probing."
            print(f"[WARNING] {msg}")
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText(msg)
            return

        self._pause_animation_if_active()
        dialog = CrossSectionDialog(self.session.base_result_mesh.bounds, parent=self.main_window)
        if dialog.exec() != QDialog.Accepted:
            return

        plane_type = dialog.selected_plane_type()
        origin_coord = dialog.selected_coordinate()

        try:
            slice_data = slice_stress_on_plane(
                self.session.base_result_mesh,
                plane_type=plane_type,
                origin_coord=origin_coord,
                scalar_name=probed_scalar,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.main_window, "Cross-Section Slice Failed", str(exc))
            return

        plotter = getattr(self.widgets, "plotter_results", None)
        slice_mesh = slice_data.get("slice_mesh")
        if plotter is not None and slice_mesh is not None:
            plotter.add_mesh(
                slice_mesh,
                name="probe_plane_overlay",
                color="orange",
                opacity=0.35,
                show_edges=True,
                edge_color="darkorange",
                pickable=False,
                reset_camera=False,
            )
            self._has_probe_overlays = True

        model_name = self.session.current_model_name or "Model"
        mode_num = self.session.current_mode_index
        popup = StressPlotPopup(
            mode="plane",
            slice_data=slice_data,
            nominal_amplitude_um=self.session.input_amplitude,
            yield_strength_mpa=self.session.yield_strength,
            scalar_label=probed_scalar,
            title=f"Cross-Section {slice_data['plane_label']} — {model_name} (Mode {mode_num})",
            parent=self.main_window,
        )
        self._register_popup(popup)
        popup.show()
        if hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText(
                f"Cross-Section extracted ({probed_scalar}): {slice_data['plane_label']}"
            )

    def _register_popup(self, popup: StressPlotPopup) -> None:
        self._plot_popups.append(popup)
        popup.destroyed.connect(lambda *_args, p=popup: self._on_popup_destroyed(p))

    def _on_popup_destroyed(self, popup) -> None:
        self._plot_popups = [item for item in self._plot_popups if item is not popup]

    def close_all_popups(self) -> None:
        for popup in list(getattr(self, "_plot_popups", [])):
            try:
                popup.close()
            except Exception:  # noqa: BLE001
                pass
        self._plot_popups.clear()

    def toggle_animation(self):
        if not hasattr(self.ui, "slider_warp"):
            QMessageBox.warning(self.main_window, "UI Incomplete", "slider_warp control was not found in the loaded UI.")
            return

        if self.widgets.animation_timer.isActive():
            self.widgets.animation_timer.stop()
            self.ui.btn_animation.setText("Make it move!")
        else:
            # Ensure no pending render is happening before starting animation
            if self.session.base_result_mesh is not None and self.widgets.plotter_results is not None:
                self.session.animation_phase = 0.0
                self.widgets.animation_timer.start(50)
                self.ui.btn_animation.setText("Stop moving!")

    def _animate_step(self):
        if not hasattr(self.ui, "slider_warp"):
            self.widgets.animation_timer.stop()
            return

        self.session.animation_phase += 0.15
        sine_wave = math.sin(self.session.animation_phase)
        new_slider_val = int(sine_wave * 99)
        self.ui.slider_warp.setValue(new_slider_val)
