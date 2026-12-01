import os
import time
from glob import glob

import pandas as pd
import pyvista as pv
from pyvistaqt import QtInteractor
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QFileDialog, QInputDialog, QListWidgetItem, QMenu, QMessageBox, QVBoxLayout

from .base_controller import BaseController


GAUGE_ROLE_NAME = "Gauge Section (Stress Harvesting)"
GAUGE_OVERLAY_ACTOR_NAME = "gauge_vol_overlay"
GAUGE_LIST_ITEM_TAG = "__GAUGE_VOLUME__"


def compute_initial_gauge_bounds(mesh_bounds, existing_bounds=None, fraction: float = 0.4) -> list[float]:
    """Return saved gauge bounds or a centered sub-box spanning `fraction` of mesh_bounds."""
    if existing_bounds is not None and len(existing_bounds) == 6:
        return [float(v) for v in existing_bounds]

    xmin, xmax, ymin, ymax, zmin, zmax = (float(v) for v in mesh_bounds)
    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    cz = 0.5 * (zmin + zmax)

    half_frac = 0.5 * float(fraction)
    hx = max((xmax - xmin) * half_frac, 1e-3)
    hy = max((ymax - ymin) * half_frac, 1e-3)
    hz = max((zmax - zmin) * half_frac, 1e-3)

    return [cx - hx, cx + hx, cy - hy, cy + hy, cz - hz, cz + hz]


MATERIAL_COLUMN_ALIASES = {
    "Density": "Density_kg_m^3",
    "Density_ton_m^3": "Density_kg_m^3",
    "Youngs_modulus": "Youngs_modulus_GPa",
}

try:
    from scripts.augment_master_workbook import augment_workbook
    from scripts.meshing import generate_preview_mesh
    from scripts.app.widgets.tetris_popup import TetrisDialog
    from scripts.app.workers.solver_worker import SolverWorker
    from scripts.modal_inspection_service import clear_inspection_cache
except ModuleNotFoundError:
    from augment_master_workbook import augment_workbook
    from meshing import generate_preview_mesh
    from app.widgets.tetris_popup import TetrisDialog
    from app.workers.solver_worker import SolverWorker
    from modal_inspection_service import clear_inspection_cache


class SetupController(BaseController):
    def _normalize_material_columns(self, df_material):
        if df_material is None or df_material.empty:
            return df_material

        renamed = {}
        for column in df_material.columns:
            normalized_name = MATERIAL_COLUMN_ALIASES.get(str(column).strip())
            if normalized_name:
                renamed[column] = normalized_name

        if not renamed:
            return df_material

        return df_material.rename(columns=renamed)

    def bind(self):
        self.tetris_window = None
        self._gauge_selection_mode = False
        self._pending_gauge_bounds = None
        self._suppress_initial_box_callback = False

        if hasattr(self.ui, "btn_new_project"):
            self.ui.btn_new_project.clicked.connect(self.create_new_project)
        if hasattr(self.ui, "btn_augment"):
            self.ui.btn_augment.clicked.connect(self.run_augmentation)
        if hasattr(self.ui, "btn_load"):
            self.ui.btn_load.clicked.connect(self.load_project)
        if hasattr(self.ui, "btn_run"):
            self.ui.btn_run.clicked.connect(self.start_batch_solve)
        if hasattr(self.ui, "btn_assign"):
            self.ui.btn_assign.clicked.connect(self.assign_role)
        if hasattr(self.ui, "btn_assign_amplitude"):
            self.ui.btn_assign_amplitude.clicked.connect(self.assign_input_amplitude)
        if hasattr(self.ui, "list_geometries"):
            self.ui.list_geometries.itemClicked.connect(self._on_geometry_selected)
        if hasattr(self.ui, "btn_abort_sim"):
            self.ui.btn_abort_sim.setEnabled(False)
            self.ui.btn_abort_sim.clicked.connect(self.abort_simulation)
        if hasattr(self.ui, "btn_tetris"):
            self.ui.btn_tetris.clicked.connect(self.open_tetris)

        self._sync_specimen_controls_from_session()
        if hasattr(self.ui, "combo_specimen_type"):
            self.ui.combo_specimen_type.currentTextChanged.connect(self._on_specimen_type_changed)
        if hasattr(self.ui, "spin_yield_strength"):
            self.ui.spin_yield_strength.valueChanged.connect(self._on_yield_strength_changed)
        if hasattr(self.ui, "combo_roles"):
            self.ui.combo_roles.currentTextChanged.connect(self._on_role_selection_changed)
        if hasattr(self.ui, "list_roles"):
            self.ui.list_roles.setContextMenuPolicy(Qt.CustomContextMenu)
            self.ui.list_roles.customContextMenuRequested.connect(self._on_roles_context_menu)
            self._roles_delete_shortcut = QShortcut(QKeySequence(Qt.Key_Delete), self.ui.list_roles)
            self._roles_delete_shortcut.setContext(Qt.WidgetShortcut)
            self._roles_delete_shortcut.activated.connect(self._on_roles_delete_pressed)

    def _sync_specimen_controls_from_session(self) -> None:
        if hasattr(self.ui, "combo_specimen_type"):
            self.ui.combo_specimen_type.blockSignals(True)
            self.ui.combo_specimen_type.setCurrentText(self.session.specimen_type)
            self.ui.combo_specimen_type.blockSignals(False)
        if hasattr(self.ui, "spin_yield_strength"):
            self.ui.spin_yield_strength.blockSignals(True)
            self.ui.spin_yield_strength.setValue(float(self.session.yield_strength))
            self.ui.spin_yield_strength.blockSignals(False)

    def _reset_session_for_project_change(self) -> None:
        self.session.clear_project_data()
        self._pending_gauge_bounds = None
        self._gauge_selection_mode = False
        if hasattr(self.ui, "combo_roles"):
            self.ui.combo_roles.blockSignals(True)
            self.ui.combo_roles.setCurrentIndex(0)
            self.ui.combo_roles.blockSignals(False)
        self._clear_gauge_box_widget()
        self._remove_gauge_overlay()
        self._remove_gauge_list_item()
        self._sync_specimen_controls_from_session()
        results_controller = self.context.controllers.get("results")
        if results_controller is not None:
            if hasattr(results_controller, "close_all_popups"):
                results_controller.close_all_popups()
            if hasattr(results_controller, "sync_active_scalar_from_session"):
                results_controller.sync_active_scalar_from_session()

    def _enable_surface_picking(self) -> None:
        if self.widgets.plotter is None or getattr(self, "_preview_mesh", None) is None:
            return
        try:
            self.widgets.plotter.disable_picking()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.widgets.plotter.enable_element_picking(
                callback=self.on_cell_picked,
                mode="cell",
                left_clicking=True,
                show=False,
                show_message=False,
            )
        except Exception:  # noqa: BLE001
            pass

    def _disable_surface_picking(self) -> None:
        if self.widgets.plotter is None:
            return
        try:
            self.widgets.plotter.disable_picking()
        except Exception:  # noqa: BLE001
            pass

    def _clear_gauge_box_widget(self) -> None:
        if self.widgets.plotter is None:
            return
        try:
            self.widgets.plotter.clear_box_widgets()
        except Exception:  # noqa: BLE001
            pass

    def _render_gauge_overlay(self, bounds: list[float]) -> None:
        if self.widgets.plotter is None:
            return
        try:
            box_mesh = pv.Box(bounds=bounds)
            self.widgets.plotter.add_mesh(
                box_mesh,
                name=GAUGE_OVERLAY_ACTOR_NAME,
                color="orange",
                opacity=0.25,
                show_edges=True,
                edge_color="darkorange",
                pickable=False,
                reset_camera=False,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[WARNING] Could not render gauge overlay: {exc}")

    def _remove_gauge_overlay(self) -> None:
        if self.widgets.plotter is None:
            return
        try:
            self.widgets.plotter.remove_actor(GAUGE_OVERLAY_ACTOR_NAME)
        except Exception:  # noqa: BLE001
            pass

    def _activate_gauge_box_widget(self) -> None:
        preview_mesh = getattr(self, "_preview_mesh", None)
        if self.widgets.plotter is None or preview_mesh is None:
            return
        self._clear_gauge_box_widget()
        init_bounds = compute_initial_gauge_bounds(
            preview_mesh.bounds,
            existing_bounds=self.session.gauge_bounds,
        )
        self._pending_gauge_bounds = list(init_bounds)
        self._suppress_initial_box_callback = True
        try:
            self.widgets.plotter.add_box_widget(
                callback=self._on_gauge_box_updated,
                bounds=init_bounds,
                factor=1.0,
                rotation_enabled=False,
                color="orange",
            )
        finally:
            self._suppress_initial_box_callback = False

    def _format_gauge_list_text(self, bounds: list[float]) -> str:
        return (
            f"{GAUGE_ROLE_NAME}: "
            f"[{bounds[0]:.2f}, {bounds[1]:.2f}] x "
            f"[{bounds[2]:.2f}, {bounds[3]:.2f}] x "
            f"[{bounds[4]:.2f}, {bounds[5]:.2f}]"
        )

    def _upsert_gauge_list_item(self, bounds: list[float]) -> None:
        if not hasattr(self.ui, "list_roles"):
            return
        text = self._format_gauge_list_text(bounds)
        for idx in range(self.ui.list_roles.count()):
            item = self.ui.list_roles.item(idx)
            if item is not None and item.data(Qt.UserRole) == GAUGE_LIST_ITEM_TAG:
                item.setText(text)
                return
        item = QListWidgetItem(text)
        item.setData(Qt.UserRole, GAUGE_LIST_ITEM_TAG)
        self.ui.list_roles.addItem(item)

    def _remove_gauge_list_item(self) -> None:
        if not hasattr(self.ui, "list_roles"):
            return
        for idx in range(self.ui.list_roles.count() - 1, -1, -1):
            item = self.ui.list_roles.item(idx)
            if item is not None and item.data(Qt.UserRole) == GAUGE_LIST_ITEM_TAG:
                self.ui.list_roles.takeItem(idx)

    def clear_gauge_volume(self) -> None:
        self.session.gauge_bounds = None
        self._pending_gauge_bounds = None
        self._remove_gauge_overlay()
        self._remove_gauge_list_item()
        if self._gauge_selection_mode and getattr(self, "_preview_mesh", None) is not None:
            self._activate_gauge_box_widget()
        print("[SetupController] Gauge volume cleared.")

    def _on_roles_delete_pressed(self) -> None:
        if not hasattr(self.ui, "list_roles"):
            return
        current_item = self.ui.list_roles.currentItem()
        if current_item is not None and current_item.data(Qt.UserRole) == GAUGE_LIST_ITEM_TAG:
            self.clear_gauge_volume()

    def _on_roles_context_menu(self, pos) -> None:
        if not hasattr(self.ui, "list_roles"):
            return
        item = self.ui.list_roles.itemAt(pos)
        is_gauge_item = item is not None and item.data(Qt.UserRole) == GAUGE_LIST_ITEM_TAG
        if not is_gauge_item and self.session.gauge_bounds is None:
            return
        menu = QMenu(self.ui.list_roles)
        clear_action = menu.addAction("Clear Gauge Volume")
        clear_action.triggered.connect(self.clear_gauge_volume)
        menu.exec(self.ui.list_roles.mapToGlobal(pos))

    def _on_role_selection_changed(self, role_text: str) -> None:
        self._gauge_selection_mode = (role_text == GAUGE_ROLE_NAME)
        if self._gauge_selection_mode:
            self._disable_surface_picking()
            if getattr(self, "_preview_mesh", None) is not None:
                self._activate_gauge_box_widget()
        else:
            self._clear_gauge_box_widget()
            if getattr(self, "_preview_mesh", None) is not None:
                self._enable_surface_picking()

    def _on_gauge_box_updated(self, box_polydata) -> None:
        if getattr(self, "_suppress_initial_box_callback", False):
            return
        if box_polydata is None or not hasattr(box_polydata, "bounds"):
            return
        bounds = self.session.set_gauge_bounds(list(box_polydata.bounds))
        self._pending_gauge_bounds = list(bounds)
        self._render_gauge_overlay(bounds)
        self._upsert_gauge_list_item(bounds)
        print(f"[SetupController] Gauge bounds updated: {bounds}")

    def _on_specimen_type_changed(self, text: str) -> None:
        self.session.specimen_type = text
        print(f"[SetupController] Specimen type updated to: {self.session.specimen_type}")
        analytics = self.context.controllers.get("analytics") if hasattr(self.context, "controllers") else None
        if analytics is not None and hasattr(analytics, "refresh_view_for_session_parameters"):
            analytics.refresh_view_for_session_parameters()

    def _on_yield_strength_changed(self, value: float) -> None:
        self.session.yield_strength = float(value)
        print(f"[SetupController] Yield strength updated to: {self.session.yield_strength} MPa")
        analytics = self.context.controllers.get("analytics") if hasattr(self.context, "controllers") else None
        if analytics is not None and hasattr(analytics, "refresh_view_for_session_parameters"):
            analytics.refresh_view_for_session_parameters()

    def _ensure_plotters(self):
        if self.widgets.plotter is None and hasattr(self.ui, "frame_setup_3D"):
            layout = QVBoxLayout(self.ui.frame_setup_3D)
            layout.setContentsMargins(0, 0, 0, 0)
            try:
                self.widgets.plotter = QtInteractor(self.ui.frame_setup_3D)
                layout.addWidget(self.widgets.plotter)
            except Exception as exc:  # noqa: BLE001
                self.widgets.plotter = None
                print(f"[WARNING] Could not initialize setup 3D viewport: {exc}")

        if self.widgets.plotter_results is None and hasattr(self.ui, "frame_results_3d"):
            layout = QVBoxLayout(self.ui.frame_results_3d)
            layout.setContentsMargins(0, 0, 0, 0)
            try:
                self.widgets.plotter_results = QtInteractor(self.ui.frame_results_3d)
                layout.addWidget(self.widgets.plotter_results)
            except Exception as exc:  # noqa: BLE001
                self.widgets.plotter_results = None
                print(f"[WARNING] Could not initialize results 3D viewport: {exc}")

    def _ensure_project_folders(self):
        if not self.session.project_dir:
            return
        for folder in (
            "01_Master_Config",
            "02_Geometry_STEP",
            "03_Meshes_INP",
            "04_Results_CCX",
            "05_Reports",
        ):
            os.makedirs(os.path.join(self.session.project_dir, folder), exist_ok=True)

    def _find_single_master_workbook(self):
        if not self.session.project_dir:
            return None
        config_dir = os.path.join(self.session.project_dir, "01_Master_Config")
        xlsx_files = sorted(glob(os.path.join(config_dir, "*.xlsx")))
        if len(xlsx_files) == 1:
            return xlsx_files[0]
        return None

    def _populate_geometries_list(self, step_dir, load_first=True):
        step_files = sorted(
            glob(os.path.join(step_dir, "*.step"))
            + glob(os.path.join(step_dir, "*.STEP"))
        )
        step_files = list(dict.fromkeys(step_files))

        if not hasattr(self.ui, "list_geometries"):
            return

        self.ui.list_geometries.clear()
        for path in step_files:
            item = QListWidgetItem(os.path.basename(path))
            item.setData(Qt.UserRole, path)
            self.ui.list_geometries.addItem(item)

        if load_first and self.ui.list_geometries.count() > 0:
            self.ui.list_geometries.setCurrentRow(0)
            first_path = self.ui.list_geometries.item(0).data(Qt.UserRole)
            self.load_reference_model(first_path)

    def _load_project_workbook(self, file_path, load_first_geometry=True):
        workbook_dir = os.path.dirname(file_path)
        if os.path.basename(workbook_dir) == "01_Master_Config":
            self.session.project_dir = os.path.dirname(workbook_dir)
        else:
            self.session.project_dir = workbook_dir

        self.session.master_workbook_path = file_path
        if hasattr(self.ui, "line_path"):
            self.ui.line_path.setText(self.session.project_dir)
        self._ensure_project_folders()

        self.session.df_mesh = pd.read_excel(file_path, sheet_name="Meshing_Parameters")
        self.session.df_material = self._normalize_material_columns(
            pd.read_excel(file_path, sheet_name="Materials")
        )
        self.session.df_step = pd.read_excel(file_path, sheet_name="Step_Configuration")

        step_dir = os.path.join(self.session.project_dir, "02_Geometry_STEP")
        self._populate_geometries_list(step_dir, load_first=load_first_geometry)
        self.context.controllers["analytics"].initialize_job_table()

    def ensure_configuration_loaded(self):
        if self.session.df_mesh is not None and self.session.df_material is not None and self.session.df_step is not None:
            return True

        workbook = self.session.master_workbook_path
        if not workbook or not os.path.isfile(workbook):
            workbook = self._find_single_master_workbook()
        if not workbook:
            return False

        self._load_project_workbook(workbook, load_first_geometry=False)
        return True

    def create_new_project(self):
        base_dir = QFileDialog.getExistingDirectory(
            self.main_window, "Select Base Directory for New Project"
        )
        if not base_dir:
            return

        project_name, ok = QInputDialog.getText(
            self.main_window, "New Project", "Enter project name:"
        )
        if not ok or not project_name.strip():
            return
        project_name = project_name.strip()

        master_folder = os.path.join(base_dir, project_name)
        for subfolder in (
            "01_Master_Config",
            "02_Geometry_STEP",
            "03_Meshes_INP",
            "04_Results_CCX",
            "05_Reports",
        ):
            os.makedirs(os.path.join(master_folder, subfolder), exist_ok=True)

        self._reset_session_for_project_change()
        self.session.project_dir = master_folder
        self.session.master_workbook_path = None
        if hasattr(self.ui, "line_path"):
            self.ui.line_path.setText(master_folder)
        self.context.controllers["analytics"].initialize_job_table()
        QMessageBox.information(
            self.main_window,
            "Project Created",
            f"Project '{project_name}' created.\n"
            f"Please place your SolidWorks Excel file into:\n"
            f"{os.path.join(master_folder, '01_Master_Config')}",
        )

    def run_augmentation(self):
        project_path = self.ui.line_path.text().strip() if hasattr(self.ui, "line_path") else ""
        if not project_path:
            QMessageBox.warning(
                self.main_window, "No Project", "Load or create a project first."
            )
            return

        config_dir = os.path.join(project_path, "01_Master_Config")
        xlsx_files = glob(os.path.join(config_dir, "*.xlsx"))
        if not xlsx_files:
            QMessageBox.warning(
                self.main_window,
                "No Workbook Found",
                f"No .xlsx file found in:\n{config_dir}",
            )
            return
        if len(xlsx_files) > 1:
            QMessageBox.warning(
                self.main_window,
                "Multiple Workbooks Found",
                f"Expected exactly one .xlsx in:\n{config_dir}\n"
                f"Found {len(xlsx_files)}. Please remove the extras.",
            )
            return

        excel_file_path = xlsx_files[0]
        sheet_name, ok = QInputDialog.getText(
            self.main_window,
            "Geometry Sheet Name",
            "Enter the SolidWorks geometry sheet name:",
            text="Sheet1",
        )
        if not ok or not sheet_name.strip():
            return
        sheet_name = sheet_name.strip()

        try:
            augment_workbook(excel_file_path, sheet_name)
            self.session.master_workbook_path = excel_file_path
            self._load_project_workbook(excel_file_path, load_first_geometry=True)
            QMessageBox.information(
                self.main_window,
                "Augmentation Complete",
                f"Workbook successfully augmented:\n{excel_file_path}",
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(
                self.main_window,
                "Augmentation Failed",
                f"An error occurred:\n{exc}",
            )

    def load_project(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self.main_window,
            "Select Master Excel Workbook",
            "",
            "Excel Files (*.xlsx)",
        )
        if not file_path:
            return

        self._reset_session_for_project_change()
        self._load_project_workbook(file_path, load_first_geometry=True)
        self.context.controllers["analytics"].load_analytics_data()

    def refresh_project_from_disk(self):
        if not self.session.project_dir:
            return False

        step_dir = os.path.join(self.session.project_dir, "02_Geometry_STEP")
        selected_path = None
        if hasattr(self.ui, "list_geometries") and self.ui.list_geometries.currentItem() is not None:
            selected_path = self.ui.list_geometries.currentItem().data(Qt.UserRole)

        self._populate_geometries_list(step_dir, load_first=False)

        if not hasattr(self.ui, "list_geometries"):
            return True

        target_name = os.path.basename(selected_path) if selected_path else None
        selected_index = -1
        if target_name:
            for index in range(self.ui.list_geometries.count()):
                item = self.ui.list_geometries.item(index)
                if item and item.text() == target_name:
                    selected_index = index
                    break

        if selected_index >= 0:
            self.ui.list_geometries.setCurrentRow(selected_index)
        elif self.ui.list_geometries.count() > 0:
            self.ui.list_geometries.setCurrentRow(0)
        else:
            if self.widgets.plotter is not None:
                self.widgets.plotter.clear()
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText("No STEP geometries found in 02_Geometry_STEP.")
            return True

        current_item = self.ui.list_geometries.currentItem()
        if current_item is not None:
            current_step_path = current_item.data(Qt.UserRole)
            if current_step_path:
                self.load_reference_model(current_step_path)

        return True

    def start_batch_solve(self):
        clear_inspection_cache()

        if not self.session.project_dir:
            QMessageBox.warning(self.main_window, "No Project", "Load or create a project first.")
            return

        try:
            if not self.ensure_configuration_loaded():
                QMessageBox.warning(
                    self.main_window,
                    "Missing Configuration",
                    "Place exactly one workbook in 01_Master_Config and click Augment or Load.",
                )
                return
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.main_window,
                "Missing Configuration",
                f"Could not load workbook configuration automatically:\n{exc}",
            )
            return

        if hasattr(self.ui, "btn_run"):
            self.ui.btn_run.setEnabled(False)

        analytics = self.context.controllers["analytics"]
        analytics._set_progress_value(0)
        analytics._set_status_text("Starting batch solve...")
        self.widgets.sim_timer.stop()
        self.session.sim_start_time = time.time()
        analytics.update_sim_timer()
        self.widgets.sim_timer.start(1000)
        if hasattr(self.ui, "btn_abort_sim"):
            self.ui.btn_abort_sim.setEnabled(True)

        self.session.worker = SolverWorker(
            project_dir=self.session.project_dir,
            df_mesh=self.session.df_mesh,
            df_material=self.session.df_material,
            df_step=self.session.df_step,
            semantic_roles=self.session.semantic_roles,
            input_amplitude=self.session.input_amplitude,
            gauge_bounds=list(self.session.gauge_bounds) if self.session.gauge_bounds is not None else None,
        )
        self.session.worker.progress_updated.connect(analytics._set_progress_value)
        self.session.worker.status_updated.connect(analytics._set_status_text)
        self.session.worker.finished.connect(self._on_worker_finished)
        if hasattr(self.ui, "btn_tetris"):
            self.ui.btn_tetris.setEnabled(True)
        self.session.worker.start()

    def _on_worker_finished(self):
        self.widgets.sim_timer.stop()
        if hasattr(self.ui, "btn_abort_sim"):
            self.ui.btn_abort_sim.setEnabled(False)
        if hasattr(self.ui, "btn_run"):
            self.ui.btn_run.setEnabled(True)
        if hasattr(self.ui, "btn_tetris"):
            self.ui.btn_tetris.setEnabled(False)

        if hasattr(self, "tetris_window") and self.tetris_window is not None and self.tetris_window.isVisible():
            self.tetris_window.close()

        self.session.worker = None
        try:
            self.context.controllers["analytics"].load_analytics_data()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.main_window,
                "Analytics Update",
                f"Batch finished, but analytics refresh failed:\n{exc}",
            )

    def assign_input_amplitude(self):
        """Read and save the physical amplitude input from the spin box."""
        if not hasattr(self.ui, "spin_input_amplitude"):
            return
        
        amplitude_value = self.ui.spin_input_amplitude.value()
        self.session.input_amplitude = float(amplitude_value)
        analytics = self.context.controllers.get("analytics") if hasattr(self.context, "controllers") else None
        if (
            analytics is not None
            and self.session.project_dir
            and self.session.df_results is not None
        ):
            analytics.load_analytics_data()
        results_controller = self.context.controllers.get("results") if hasattr(self.context, "controllers") else None
        if results_controller is not None and hasattr(results_controller, "rescale_active_result_mesh"):
            results_controller.rescale_active_result_mesh()
        QMessageBox.information(
            self.main_window,
            "Amplitude Scaling Set",
            f"Physical amplitude scaling set to {amplitude_value:.6g}",
        )

    def abort_simulation(self):
        if self.session.worker is None:
            return

        print("[SYSTEM] Simulation aborted by user.")
        self.session.worker.abort()
        self.context.controllers["analytics"].update_sim_timer()
        self.widgets.sim_timer.stop()
        if hasattr(self.ui, "btn_abort_sim"):
            self.ui.btn_abort_sim.setEnabled(False)

    def open_tetris(self):
        if self.tetris_window is None:
            self.tetris_window = TetrisDialog(self.ui)
        self.tetris_window.show()

    def _on_geometry_selected(self, item):
        step_path = item.data(Qt.UserRole)
        if step_path:
            self.load_reference_model(step_path)

    def _resolve_picked_dataset(self, picked_cell):
        picked = picked_cell
        if hasattr(picked_cell, "n_blocks"):
            picked = next((b for b in picked_cell if b is not None and b.n_cells > 0), None)
        return picked

    def _find_cad_id_array_name(self, dataset):
        if dataset is None or not hasattr(dataset, "cell_data"):
            return None

        candidates = (
            "gmsh:physical",
            "CellEntityIds",
            "gmsh:entity",
            "gmsh:geometrical",
            "PhysicalIds",
        )
        for name in candidates:
            if name in dataset.cell_data:
                return name

        for name in dataset.cell_data.keys():
            lowered = str(name).lower()
            if "physical" in lowered or "entity" in lowered or "gmsh" in lowered:
                return name
        return None

    def _extract_picked_cad_id(self, picked, cad_id_array):
        if picked is None or cad_id_array is None:
            return None

        if cad_id_array in picked.cell_data and len(picked.cell_data[cad_id_array]) > 0:
            return int(round(float(picked.cell_data[cad_id_array][0])))

        if (
            hasattr(self, "_preview_mesh")
            and self._preview_mesh is not None
            and cad_id_array in self._preview_mesh.cell_data
            and "vtkOriginalCellIds" in picked.cell_data
            and len(picked.cell_data["vtkOriginalCellIds"]) > 0
        ):
            original_cell_id = int(picked.cell_data["vtkOriginalCellIds"][0])
            if 0 <= original_cell_id < self._preview_mesh.n_cells:
                return int(round(float(self._preview_mesh.cell_data[cad_id_array][original_cell_id])))

        return None

    def load_reference_model(self, step_path):
        self._ensure_plotters()
        if self.widgets.plotter is None:
            if hasattr(self.ui, "lbl_info"):
                self.ui.lbl_info.setText("3D setup viewport unavailable (OpenGL init failed).")
            return

        self._clear_gauge_box_widget()
        try:
            self.widgets.plotter.disable_picking()
        except Exception:  # noqa: BLE001
            pass
        self.widgets.plotter.clear()

        vtk_path = os.path.join(self.session.project_dir, "temp_ref.vtk")
        generate_preview_mesh(step_path=step_path, vtk_output_path=vtk_path, quiet=False)

        mesh = pv.read(vtk_path)
        self._preview_mesh = mesh
        self._preview_cad_id_array_name = self._find_cad_id_array_name(mesh)

        if not self._preview_cad_id_array_name and hasattr(self.ui, "lbl_info"):
            self.ui.lbl_info.setText(
                "Preview loaded, but no Gmsh CAD ID cell-data array was found for concordant picking."
            )

        self.widgets.plotter.add_mesh(
            mesh,
            pickable=True,
            show_edges=True,
            edge_color="#808080",
            color="lightsteelblue",
            opacity=0.92,
            smooth_shading=True,
        )
        if self.session.gauge_bounds is not None:
            self._render_gauge_overlay(self.session.gauge_bounds)
        if getattr(self, "_gauge_selection_mode", False):
            self._activate_gauge_box_widget()
        else:
            self._enable_surface_picking()

    def on_cell_picked(self, cell):
        if getattr(self, "_gauge_selection_mode", False):
            return
        if cell is None:
            return

        picked = self._resolve_picked_dataset(cell)

        if picked is None or not hasattr(picked, "n_cells") or picked.n_cells == 0:
            return

        cad_id_array = getattr(self, "_preview_cad_id_array_name", None)
        if cad_id_array is None and hasattr(self, "_preview_mesh"):
            cad_id_array = self._find_cad_id_array_name(self._preview_mesh)
            self._preview_cad_id_array_name = cad_id_array
        if cad_id_array is None:
            return

        cad_surface_id = self._extract_picked_cad_id(picked, cad_id_array)
        if cad_surface_id is None:
            return

        selected = None
        if hasattr(self, "_preview_mesh") and self._preview_mesh is not None:
            selected = self._preview_mesh.threshold(
                value=(cad_surface_id - 0.5, cad_surface_id + 0.5),
                scalars=cad_id_array,
                preference="cell",
            )

        if selected is None or selected.n_cells == 0:
            return

        centroid = list(selected.center)

        normal = [0.0, 0.0, 0.0]
        try:
            surf = selected.extract_surface().compute_normals(
                cell_normals=True,
                point_normals=False,
                auto_orient_normals=False,
            )
            if surf.n_cells > 0 and "Normals" in surf.cell_data:
                normal = list(surf.cell_data["Normals"][0])
        except Exception:
            pass

        self.session.last_picked_info = {
            "centroid": centroid,
            "normal": normal,
            "cad_surface_id": cad_surface_id,
        }

        self.widgets.plotter.add_mesh(
            selected,
            name="picked_face",
            color="orangered",
            show_edges=True,
            edge_color="yellow",
            line_width=3,
            opacity=1.0,
            pickable=False,
            reset_camera=False,
        )

    def assign_role(self):
        role_name = self.ui.combo_roles.currentText() if hasattr(self.ui, "combo_roles") else "Role"
        if role_name == GAUGE_ROLE_NAME:
            candidate_bounds = self.session.gauge_bounds or self._pending_gauge_bounds
            if candidate_bounds is None:
                QMessageBox.warning(
                    self.main_window,
                    "No Gauge Volume",
                    "Load a 3D preview geometry and adjust the gauge box first.",
                )
                return
            bounds = self.session.set_gauge_bounds(candidate_bounds)
            self._pending_gauge_bounds = list(bounds)
            self._render_gauge_overlay(bounds)
            self._upsert_gauge_list_item(bounds)
            print(f"[SetupController] Gauge bounds updated: {bounds}")
            return

        if self.session.last_picked_info is None:
            QMessageBox.warning(
                self.main_window,
                "No Selection",
                "Pick a face on the 3-D model first.",
            )
            return

        centroid = self.session.last_picked_info["centroid"]
        self.session.semantic_roles[role_name] = self.session.last_picked_info.copy()

        if hasattr(self.ui, "list_roles"):
            self.ui.list_roles.addItem(
                f"{role_name} mapped to "
                f"[{centroid[0]:.3f}, {centroid[1]:.3f}, {centroid[2]:.3f}]"
            )
