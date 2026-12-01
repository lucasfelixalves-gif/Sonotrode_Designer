from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import openpyxl
import pyvista as pv
import pytest
from PySide6.QtWidgets import QDialog

from scripts.app.state.project_session import ProjectSession
from scripts.app.widgets.stress_plot_popup import StressPlotPopup
from scripts.augment_master_workbook import augment_workbook
from scripts.ccx_results_parser import (
    parse_dat_modal_results,
    parse_mesh_node_sets,
    select_longitudinal_mode,
)
from scripts.ccx_solver import solve_frequency_case
from scripts.meshing import mesh_step_to_inp
from scripts.modal_inspection_service import (
    SCALAR_DISP_MAG,
    SCALAR_DISP_Y,
    SCALAR_MAX_PRINCIPAL,
    SCALAR_VON_MISES,
    apply_amplitude_scaling,
    get_scalar_display_meta,
    has_stress_data,
    load_base_result_mesh,
    sample_stress_along_line,
    slice_stress_on_plane,
)
from ui_harness import _export_cylinder_step, _read_inp_node_coords


def _make_synthetic_specimen_grid() -> pv.UnstructuredGrid:
    """
    Create a 3D tetrahedral UnstructuredGrid spanning x in [-5, 5], y in [0, 40], z in [-2, 2]
    with a known analytical stress distribution:
        Von Mises Stress(x, y, z) = 100.0 + 10.0 * y   (linear ramp from 100 MPa to 500 MPa)
    """
    box = pv.Box(bounds=[-5.0, 5.0, 0.0, 40.0, -2.0, 2.0], level=4)
    grid = box.delaunay_3d()
    y_coords = grid.points[:, 1]
    vm_stress = 100.0 + 10.0 * y_coords
    grid.point_data[SCALAR_VON_MISES] = vm_stress
    grid.point_data[SCALAR_MAX_PRINCIPAL] = vm_stress * 1.05
    grid.point_data[SCALAR_DISP_MAG] = np.abs(y_coords - 20.0) * 1e-3
    grid.point_data[SCALAR_DISP_Y] = (y_coords - 20.0) * 1e-3
    return grid


# ---------------------------------------------------------------------------
# 1. PyVista 1D Line Sampling Verification
# ---------------------------------------------------------------------------
def test_sample_stress_along_line_analytical_accuracy():
    """Sample along Y-axis and across exterior gap, verifying distance, stress, and NaN voids."""
    grid = _make_synthetic_specimen_grid()
    distances, stresses = sample_stress_along_line(
        grid=grid,
        point_a=(0.0, 0.0, 0.0),
        point_b=(0.0, 40.0, 0.0),
        scalar_name=SCALAR_VON_MISES,
        resolution=100,
    )

    assert len(distances) == 101
    assert len(stresses) == 101
    assert math.isclose(distances[0], 0.0, abs_tol=1e-6)
    assert math.isclose(distances[-1], 40.0, rel_tol=1e-5)

    expected_stress = 100.0 + 10.0 * distances
    assert np.allclose(stresses, expected_stress, atol=1.0)

    # Line extending past x > 5.0 must yield NaN for exterior points (no artificial zeros)
    ext_dist, ext_stress = sample_stress_along_line(
        grid=grid,
        point_a=(0.0, 20.0, 0.0),
        point_b=(15.0, 20.0, 0.0),
        scalar_name=SCALAR_VON_MISES,
        resolution=100,
    )
    assert len(ext_dist) == 101
    assert np.isfinite(ext_stress[0])
    assert np.isnan(ext_stress[-1])


# ---------------------------------------------------------------------------
# 2. PyVista 2D Cross-Section Slicing Verification
# ---------------------------------------------------------------------------
def test_slice_stress_on_plane_extracts_valid_2d_contour_data():
    """Verify xOz, xOy, and yOz slicing and out-of-bounds plane handling."""
    grid = _make_synthetic_specimen_grid()

    slice_xoz = slice_stress_on_plane(
        grid=grid,
        plane_type="xOz",
        origin_coord=20.0,
        scalar_name=SCALAR_VON_MISES,
    )
    assert len(slice_xoz["u"]) > 0
    assert len(slice_xoz["v"]) == len(slice_xoz["u"])
    assert slice_xoz["triangles"].ndim == 2 and slice_xoz["triangles"].shape[1] == 3
    assert np.allclose(slice_xoz["scalars"], 300.0, atol=1.0)

    for ptype, coord in (("xOy", 0.0), ("yOz", 0.0)):
        res = slice_stress_on_plane(grid=grid, plane_type=ptype, origin_coord=coord, scalar_name=SCALAR_VON_MISES)
        assert len(res["u"]) > 0
        assert res["triangles"].ndim == 2 and res["triangles"].shape[1] == 3

    with pytest.raises(ValueError, match="did not intersect"):
        slice_stress_on_plane(grid=grid, plane_type="xOz", origin_coord=200.0, scalar_name=SCALAR_VON_MISES)


# ---------------------------------------------------------------------------
# 3. Floating Window & Amplitude Slider Independence Verification
# ---------------------------------------------------------------------------
def test_stress_plot_popup_path_and_plane_slider_scaling(qapp):
    """Verify path/plane modes, uniform-slice fallback, adaptive yield line, high nominal amp, and slider scaling."""
    session = ProjectSession()
    session.input_amplitude = 20.0
    session.yield_strength = 350.0

    # A. Path Mode Popup
    distances = np.linspace(0.0, 40.0, 50)
    base_stress = np.linspace(100.0, 300.0, 50)
    popup_path = StressPlotPopup(
        mode="path",
        distances_mm=distances,
        base_stress_mpa=base_stress,
        nominal_amplitude_um=20.0,
        yield_strength_mpa=350.0,
        title="Test Path Popup",
    )
    assert math.isclose(popup_path.current_peak_stress_mpa, 300.0, rel_tol=1e-6)
    # 300 >= 0.5 * 350 -> adaptive yield reference line is drawn
    assert len(popup_path.ax.lines) == 2

    # Move slider from 20 um to 40 um -> peak stress must double to 600 MPa without mutating session
    popup_path.amplitude_slider.setValue(40)
    assert math.isclose(popup_path.current_peak_stress_mpa, 600.0, rel_tol=1e-6)
    assert session.input_amplitude == 20.0

    # Low stress (< 0.5 * yield) hides yield reference line so curve isn't squashed
    popup_path.amplitude_slider.setValue(5)
    assert math.isclose(popup_path.current_peak_stress_mpa, 75.0, rel_tol=1e-6)
    assert len(popup_path.ax.lines) == 1

    # B. Plane Mode Popup (uniform slice + axis-free verification)
    grid = _make_synthetic_specimen_grid()
    slice_data = slice_stress_on_plane(grid, "xOz", 20.0, SCALAR_VON_MISES)
    popup_plane = StressPlotPopup(
        mode="plane",
        slice_data=slice_data,
        nominal_amplitude_um=20.0,
        yield_strength_mpa=350.0,
        title="Test Plane Popup",
    )
    assert not popup_plane.ax.axison, "Coordinate axes must be hidden in cross-section contour view"

    popup_plane.amplitude_slider.setValue(10)
    assert math.isclose(popup_plane.current_peak_stress_mpa, 150.0, abs_tol=1.0)

    # C. High nominal amplitude (> 100 um) scales dynamic slider upper bound cleanly
    popup_high = StressPlotPopup(
        mode="path",
        distances_mm=distances,
        base_stress_mpa=base_stress,
        nominal_amplitude_um=150.0,
        yield_strength_mpa=0.0,
        title="High Amplitude Popup",
    )
    assert popup_high.amplitude_slider.maximum() == 300
    assert popup_high.amplitude_slider.value() == 150

    popup_path.close()
    popup_plane.close()
    popup_high.close()


# ---------------------------------------------------------------------------
# 4. Multi-Field Mesh Loading, Physical Scaling & Legacy Fallback Tests
# ---------------------------------------------------------------------------
def _build_phase4_vhcf_project(root_dir: Path, include_stress: bool = True) -> dict:
    config_dir = root_dir / "01_Master_Config"
    step_dir = root_dir / "02_Geometry_STEP"
    mesh_dir = root_dir / "03_Meshes_INP"
    results_dir = root_dir / "04_Results_CCX"
    reports_dir = root_dir / "05_Reports"
    for d in (config_dir, step_dir, mesh_dir, results_dir, reports_dir):
        d.mkdir(parents=True, exist_ok=True)

    step_a = step_dir / "Spec_Phase4.step"
    _export_cylinder_step(step_a, length=60.0, radius=10.0)

    wb_path = config_dir / "Phase4_Master.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["Design Table for: Phase4_Master", "", ""])
    ws.append(["", "Length@Sketch1", "Radius@Sketch1"])
    ws.append(["DEFAULT", 60.0, 10.0])
    ws.append(["Spec_Phase4", 60.0, 10.0])
    wb.save(wb_path)
    augment_workbook(str(wb_path), "Sheet1")

    mesh_inp_path = mesh_dir / "Spec_Phase4_mesh.inp"
    mesh_step_to_inp(
        step_path=str(step_a),
        mesh_output_path=str(mesh_inp_path),
        mesh_config={
            "Element_order": 1,
            "Characteristic_length_min": 8.0,
            "Characteristic_length_max": 12.0,
        },
        gauge_bounds=[-12.0, 12.0, 15.0, 45.0, -12.0, 12.0],
        quiet=True,
    )

    node_coords = _read_inp_node_coords(mesh_inp_path)
    node_sets, _ = parse_mesh_node_sets(str(mesh_inp_path), set_names=("YMIN", "YMAX"))
    ymin_ids = sorted(node_sets["YMIN"])
    ymax_ids = sorted(node_sets["YMAX"])
    sorted_nids = sorted(node_coords.keys())

    def _disp(y: float) -> tuple[float, float, float]:
        # U_base_mm = 0.01 mm (= 10 um), anti-phase tip = +0.01 mm
        return (0.0, 0.01 * ((y - 30.0) / 30.0), 0.0)

    dat_lines = [
        "     E I G E N V A L U E   O U T P U T",
        "",
        "  MODE NO    EIGENVALUE           REAL PART            IMAGINARY PART",
        "      1   1.602901E+10   1.266057E+05   2.015000E+04   0.000000E+00",
        "",
        "     E I G E N V A L U E   N U M B E R     1",
        "",
        " displacements (vx,vy,vz) for set YMIN and time  2.0150000E+04",
        "",
    ]
    for nid in ymin_ids:
        ux, uy, uz = _disp(node_coords[nid][1])
        dat_lines.append(f" {nid:9d} {ux:13.5E} {uy:13.5E} {uz:13.5E}")
    dat_lines.extend(["", " displacements (vx,vy,vz) for set YMAX and time  2.0150000E+04", ""])
    for nid in ymax_ids:
        ux, uy, uz = _disp(node_coords[nid][1])
        dat_lines.append(f" {nid:9d} {ux:13.5E} {uy:13.5E} {uz:13.5E}")
    (results_dir / "Spec_Phase4.dat").write_text("\n".join(dat_lines) + "\n", encoding="utf-8")

    frd_lines = [
        "    1CSONOTRODE_PHASE4",
        f"    2C                  {len(sorted_nids):10d}                                     1",
        "    1PMODE                     1",
        f"  100CL  101{20150.0:12.5E}{len(sorted_nids):12d}                     2    1           1",
        " -4  DISP        4    1",
        " -5  D1          1    2    1    0",
        " -5  D2          1    2    2    0",
        " -5  D3          1    2    3    0",
        " -5  ALL         1    2    0    0    1ALL",
    ]
    for nid in sorted_nids:
        ux, uy, uz = _disp(node_coords[nid][1])
        frd_lines.append(f" -1{nid:10d}{ux:12.5E}{uy:12.5E}{uz:12.5E}")
    frd_lines.append(" -3")

    if include_stress:
        # Realistic half-wave-like stress peak at center y=30 (raw syy = 1000 MPa) and 50 MPa at ends
        frd_lines.extend(
            [
                "    1PMODE                     1",
                f"  100CL  101{20150.0:12.5E}{len(sorted_nids):12d}                     2    1           1",
                " -4  STRESS      6    1",
                " -5  SXX         1    4    1    1",
                " -5  SYY         1    4    2    2",
                " -5  SZZ         1    4    3    3",
                " -5  SXY         1    4    1    2",
                " -5  SYZ         1    4    2    3",
                " -5  SZX         1    4    3    1",
            ]
        )
        for nid in sorted_nids:
            x, y, z = node_coords[nid]
            # Radial + axial variation so 2D cross-section has rich non-uniform contours
            syy = (50.0 + 950.0 * math.sin(math.pi * y / 60.0)) * (1.0 + 0.1 * (x / 10.0))
            frd_lines.append(
                f" -1{nid:10d}{0.0:12.5E}{syy:12.5E}{0.0:12.5E}{0.0:12.5E}{0.0:12.5E}{0.0:12.5E}"
            )
        frd_lines.append(" -3")

    frd_lines.append("  9999")
    (results_dir / "Spec_Phase4.frd").write_text("\n".join(frd_lines) + "\n", encoding="utf-8")

    return {"project_dir": root_dir, "workbook_path": wb_path, "mesh_inp_path": mesh_inp_path}


def test_load_base_result_mesh_multifield_scaling_and_legacy_fallback(tmp_path):
    """Verify all 4 scaled fields, coolwarm U2 metadata, live rescaling, and legacy fallback."""
    proj = _build_phase4_vhcf_project(tmp_path / "with_stress", include_stress=True)
    mesh, _ = load_base_result_mesh(str(proj["project_dir"]), "Spec_Phase4", 1, input_amplitude_um=20.0)

    assert has_stress_data(mesh)
    for field in (SCALAR_DISP_MAG, SCALAR_DISP_Y, SCALAR_VON_MISES, SCALAR_MAX_PRINCIPAL):
        assert field in mesh.point_data

    # Raw U_base_mm = 0.01 mm (= 10 um), input_amplitude = 20 um -> alpha = 2.0
    # Base/tip displacement magnitude = 20.0 um
    assert float(np.max(mesh.point_data[SCALAR_DISP_MAG])) == pytest.approx(20.0, rel=1e-4)
    # Peak raw syy near center (x=+10, y=30) ~ 1100 MPa -> scaled ~ 2200 MPa
    assert float(np.max(mesh.point_data[SCALAR_VON_MISES])) > 1800.0

    meta_u2 = get_scalar_display_meta(mesh, SCALAR_DISP_Y)
    assert meta_u2["cmap"] == "coolwarm"
    assert meta_u2["clim"][0] == pytest.approx(-meta_u2["clim"][1], rel=1e-6)
    assert "[µm]" in meta_u2["colorbar_title"]

    meta_vm = get_scalar_display_meta(mesh, SCALAR_VON_MISES)
    assert meta_vm["cmap"] == "turbo"
    assert "[MPa]" in meta_vm["colorbar_title"]

    # Rescaling to 10 um halves stresses and displacements
    prev_vm_max = float(np.max(mesh.point_data[SCALAR_VON_MISES]))
    apply_amplitude_scaling(mesh, input_amplitude_um=10.0)
    assert float(np.max(mesh.point_data[SCALAR_VON_MISES])) == pytest.approx(0.5 * prev_vm_max, rel=1e-6)
    assert float(np.max(mesh.point_data[SCALAR_DISP_MAG])) == pytest.approx(10.0, rel=1e-4)

    # Legacy project without STRESS block falls back safely to Displacement Magnitude (U)
    legacy = _build_phase4_vhcf_project(tmp_path / "no_stress", include_stress=False)
    legacy_mesh, _ = load_base_result_mesh(str(legacy["project_dir"]), "Spec_Phase4", 1, input_amplitude_um=20.0)
    assert not has_stress_data(legacy_mesh)
    meta_fallback = get_scalar_display_meta(legacy_mesh, SCALAR_VON_MISES)
    assert meta_fallback["fallback_used"] is True
    assert meta_fallback["scalar_name"] == SCALAR_DISP_MAG


# ---------------------------------------------------------------------------
# 5. End-to-End 3D Results Tab UI Integration Test
# ---------------------------------------------------------------------------
@pytest.mark.ui
@pytest.mark.visual
def test_results_tab_phase4_scalar_switching_probing_and_popups(
    ui_harness, dialog_recorder, tmp_path, monkeypatch
):
    """Exercise 4 scalar colormaps, warp/animation, Stress Path picking, Cross-Section slicing, and popup lifecycle."""
    proj = _build_phase4_vhcf_project(tmp_path / "ui_phase4", include_stress=True)
    win = ui_harness.win
    rc = win.results_controller

    dialog_recorder.open_file_queue.append(str(proj["workbook_path"]))
    ui_harness.click("btn_load")
    ui_harness.pump(120)

    ui_harness.set_spinbox("spin_input_amplitude", 20.0)
    ui_harness.click("btn_assign_amplitude")
    ui_harness.set_spinbox("spin_yield_strength", 1500.0)

    ui_harness.switch_tab("Analytics")
    ui_harness.click_table_row(0)
    ui_harness.click("btn_render_3D")
    ui_harness.pump(140)

    assert ui_harness.widget("TAB").currentIndex() == 2
    assert win.session.base_result_mesh is not None
    assert has_stress_data(win.session.base_result_mesh)

    # Record camera position before switching scalars
    plotter = win.widgets.plotter_results
    cam_before = tuple(tuple(v) for v in plotter.camera_position) if plotter is not None else None

    for scalar_name in (
        SCALAR_DISP_Y,
        SCALAR_MAX_PRINCIPAL,
        SCALAR_DISP_MAG,
        SCALAR_VON_MISES,
    ):
        ui_harness.set_combo("combo_active_scalar", scalar_name)
        ui_harness.pump(60)
        assert win.session.active_scalar == scalar_name
        if plotter is not None and cam_before is not None:
            cam_after = tuple(tuple(v) for v in plotter.camera_position)
            assert np.allclose(cam_after, cam_before, rtol=1e-5)

    # Verify warp + animation work cleanly with Von Mises Stress active
    ui_harness.set_slider("slider_warp", 60)
    ui_harness.click("btn_animation")
    assert win.widgets.animation_timer.isActive()
    ui_harness.pump(150)
    ui_harness.click("btn_animation")
    assert not win.widgets.animation_timer.isActive()

    ui_harness.set_slider("slider_warp", 60)
    shot_3d = ui_harness.screenshot_window("06_results_tab_von_mises.png")
    assert shot_3d.is_file() and shot_3d.stat().st_size > 1000

    # Tool A: Stress Path (Line) -> snaps warp to 0 during pick, restores 60 afterward, spawns popup 1
    rc.start_stress_path_picking()
    assert rc._picking_mode is True
    assert ui_harness.widget("slider_warp").value() == 0

    rc._on_stress_path_point_picked(np.array([0.0, 5.0, 0.0]))
    assert rc._picking_mode is True
    rc._on_stress_path_point_picked(np.array([0.0, 55.0, 0.0]))
    ui_harness.pump(150)

    assert rc._picking_mode is False
    assert ui_harness.widget("slider_warp").value() == 60
    assert len(rc._plot_popups) == 1
    path_popup = rc._plot_popups[0]
    assert path_popup.mode == "path"
    assert path_popup.isVisible()
    assert path_popup.current_peak_stress_mpa > 1000.0
    if plotter is not None:
        assert "probe_path_overlay" in plotter.renderer.actors

    path_shot = ui_harness.screenshots_dir / "07_stress_path_popup.png"
    path_popup.grab().save(str(path_shot))
    assert path_shot.is_file() and path_shot.stat().st_size > 1000

    # Tool B: Cross-Section (Plane) -> spawns independent popup 2 while popup 1 remains open
    import scripts.app.controllers.results_controller as rc_mod

    monkeypatch.setattr(rc_mod.CrossSectionDialog, "exec", lambda _self: QDialog.Accepted)
    rc.open_cross_section_dialog()
    ui_harness.pump(150)

    assert len(rc._plot_popups) == 2
    plane_popup = rc._plot_popups[1]
    assert plane_popup.mode == "plane"
    assert plane_popup.isVisible()
    assert path_popup.isVisible()
    assert not plane_popup.ax.axison
    if plotter is not None:
        assert "probe_plane_overlay" in plotter.renderer.actors

    plane_shot = ui_harness.screenshots_dir / "08_cross_section_popup.png"
    plane_popup.grab().save(str(plane_shot))
    assert plane_shot.is_file() and plane_shot.stat().st_size > 1000

    # Clear Probe Overlays removes 3D overlays while keeping popups alive
    rc.clear_probe_overlays()
    ui_harness.pump(50)
    assert len(rc._plot_popups) == 2
    if plotter is not None:
        assert "probe_path_overlay" not in plotter.renderer.actors
        assert "probe_plane_overlay" not in plotter.renderer.actors

    # Project reset closes floating popups cleanly
    dialog_recorder.existing_dir_queue.append(str(tmp_path))
    dialog_recorder.input_text_queue.append(("Phase4_Reset_Proj", True))
    ui_harness.click("btn_new_project")
    ui_harness.pump(100)
    assert len(rc._plot_popups) == 0


# ---------------------------------------------------------------------------
# 6. Real CalculiX End-to-End Integration Test
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_ccx_phase4_3d_stress_fields_and_probing(tmp_path):
    """Run bundled bin/ccx.exe and verify Phase 4 3D stress colormaps, line sampling, and slicing."""
    project_dir = tmp_path / "ccx_phase4"
    mesh_dir = project_dir / "03_Meshes_INP"
    results_dir = project_dir / "04_Results_CCX"
    mesh_dir.mkdir(parents=True)
    results_dir.mkdir(parents=True)

    step_path = tmp_path / "Cyl_Phase4.step"
    _export_cylinder_step(step_path, length=60.0, radius=10.0)
    mesh_inp = mesh_dir / "Cyl_Phase4_mesh.inp"
    mesh_step_to_inp(
        step_path=str(step_path),
        mesh_output_path=str(mesh_inp),
        mesh_config={
            "Element_order": 1,
            "Characteristic_length_min": 8.0,
            "Characteristic_length_max": 12.0,
        },
        gauge_bounds=[-12.0, 12.0, 15.0, 45.0, -12.0, 12.0],
        quiet=True,
    )

    solve_result = solve_frequency_case(
        mesh_inp_path=str(mesh_inp),
        results_dir=str(results_dir),
        material_config={
            "Density_kg_m^3": 4430.0,
            "Youngs_modulus_GPa": 114.0,
            "Poissons_ratio": 0.34,
        },
        step_config={
            "Step_type": "frequency",
            "Number_of_frequencies": 8,
            "Output_nsets": "YMIN,YMAX",
            "Output_variables": "U",
        },
    )
    assert solve_result["returncode"] == 0, solve_result["stdout"]

    node_sets, _ = parse_mesh_node_sets(str(mesh_inp))
    _, disps = parse_dat_modal_results(str(results_dir / "Cyl_Phase4.dat"), node_sets)
    metrics = select_longitudinal_mode(disps, input_amplitude=10.0)
    assert metrics is not None

    mesh, _ = load_base_result_mesh(
        str(project_dir),
        "Cyl_Phase4",
        metrics["mode_index"],
        input_amplitude_um=10.0,
    )
    assert has_stress_data(mesh)
    assert float(np.max(mesh.point_data[SCALAR_VON_MISES])) > 0.0
    assert np.all(np.isfinite(mesh.point_data[SCALAR_MAX_PRINCIPAL]))

    distances, line_stress = sample_stress_along_line(
        mesh,
        point_a=(0.0, 2.0, 0.0),
        point_b=(0.0, 58.0, 0.0),
        scalar_name=SCALAR_VON_MISES,
        resolution=100,
    )
    assert len(distances) == 101
    assert np.any(np.isfinite(line_stress) & (line_stress > 0.0))

    slice_data = slice_stress_on_plane(
        mesh,
        plane_type="xOz",
        origin_coord=30.0,
        scalar_name=SCALAR_VON_MISES,
    )
    assert len(slice_data["u"]) > 0
    assert np.any(np.isfinite(slice_data["scalars"]) & (slice_data["scalars"] > 0.0))
