from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import openpyxl
import pandas as pd
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush

from scripts.analytics_table_model import DataFrameTableModel
from scripts.augment_master_workbook import augment_workbook
from scripts.ccx_results_parser import (
    ALL_SIMULATION_COLUMNS,
    SPECIMEN_SUMMARY_COLUMNS,
    build_summary_row,
    compute_gauge_stress_metrics,
    compute_max_principal_stress,
    compute_von_mises,
    evaluate_yield_status,
    extract_raw_base_disp_mm,
    get_summary_columns,
    parse_dat_modal_results,
    parse_frd_displacements_for_mode,
    parse_frd_stress_for_mode,
    parse_inp_node_set,
    parse_mesh_node_sets,
    select_longitudinal_mode,
)
from scripts.ccx_solver import solve_frequency_case
from scripts.meshing import mesh_step_to_inp
from ui_harness import _export_cylinder_step, _read_inp_node_coords


# ---------------------------------------------------------------------------
# 1. Continuum Mechanics Math Verification
# ---------------------------------------------------------------------------
def test_von_mises_and_principal_stress_analytical():
    """Verify Von Mises and Max Principal stress against closed-form analytical cases."""
    # Case A: Pure uniaxial tension (sxx = 100 MPa) -> vM = 100, sigma_1 = 100
    # Case B: Pure shear (sxy = 100 MPa) -> vM = sqrt(3)*100, sigma_1 = 100
    # Case C: Equi-biaxial tension (sxx = syy = 100 MPa) -> vM = 100, sigma_1 = 100
    # Case D: Pure compression (sxx = -200, syy = -50, szz = -80) -> sigma_1 = -50
    tensors = np.array(
        [
            [100.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 100.0, 0.0, 0.0],
            [100.0, 100.0, 0.0, 0.0, 0.0, 0.0],
            [-200.0, -50.0, -80.0, 0.0, 0.0, 0.0],
        ],
        dtype=float,
    )

    vm = compute_von_mises(tensors)
    s1 = compute_max_principal_stress(tensors)

    assert np.allclose(vm[:3], [100.0, 100.0 * math.sqrt(3.0), 100.0], rtol=1e-6)
    assert np.allclose(s1, [100.0, 100.0, 100.0, -50.0], rtol=1e-6)

    empty = np.empty((0, 6), dtype=float)
    assert compute_von_mises(empty).shape == (0,)
    assert compute_max_principal_stress(empty).shape == (0,)


# ---------------------------------------------------------------------------
# 2. Unit Conversion, Stress Gain (Cs), Scaling & Yield Status Tests
# ---------------------------------------------------------------------------
def test_stress_gain_scaling_and_yield_validation():
    """
    Verify exact mm -> um unit conversion:
      - 2 nodes in GAUGE_VOL with raw uniaxial stresses 1000 MPa and 2000 MPa
        -> mean raw vM = 1500 MPa, max raw vM = 2000 MPa
      - Raw base displacement = 0.2 mm (= 200 um)
      - Expected Stress Gain Cs = 1500 / 200 = 7.5 MPa/um (independent of input amplitude)
      - Input amplitude = 20 um -> scale factor alpha = 20 / 200 = 0.1
      - Expected Max_Stress = 2000 * 0.1 = 200.0 MPa
      - Yield strength = 300.0 MPa -> Pass; Yield strength = 150.0 MPa -> Fail
    """
    gauge_tensors = np.array(
        [
            [1000.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            [2000.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        ],
        dtype=float,
    )

    res_pass = compute_gauge_stress_metrics(
        stress_nx6=gauge_tensors,
        base_disp_mm=0.2,
        input_amplitude_um=20.0,
        yield_strength_mpa=300.0,
    )
    assert math.isclose(res_pass["Stress_Gain [MPa/µm]"], 7.5, rel_tol=1e-6)
    assert math.isclose(res_pass["Max_Stress [MPa]"], 200.0, rel_tol=1e-6)
    assert res_pass["Yield_Status"] == "Pass"

    # Cs must remain invariant when excitation amplitude changes
    res_scaled = compute_gauge_stress_metrics(
        stress_nx6=gauge_tensors,
        base_disp_mm=0.2,
        input_amplitude_um=40.0,
        yield_strength_mpa=300.0,
    )
    assert math.isclose(res_scaled["Stress_Gain [MPa/µm]"], 7.5, rel_tol=1e-6)
    assert math.isclose(res_scaled["Max_Stress [MPa]"], 400.0, rel_tol=1e-6)
    assert res_scaled["Yield_Status"] == "Fail"

    # Boundary: Max_Stress >= yield_strength -> Fail; yield_strength <= 0 -> N/A
    res_fail = compute_gauge_stress_metrics(
        stress_nx6=gauge_tensors,
        base_disp_mm=0.2,
        input_amplitude_um=20.0,
        yield_strength_mpa=150.0,
    )
    assert math.isclose(res_fail["Stress_Gain [MPa/µm]"], 7.5, rel_tol=1e-6)
    assert math.isclose(res_fail["Max_Stress [MPa]"], 200.0, rel_tol=1e-6)
    assert res_fail["Yield_Status"] == "Fail"

    assert evaluate_yield_status(200.0, 200.0) == "Fail"
    assert evaluate_yield_status(199.9, 200.0) == "Pass"
    assert evaluate_yield_status(200.0, 0.0) == "N/A"
    assert evaluate_yield_status(math.nan, 300.0) == "N/A"


def test_stress_metrics_zero_displacement_and_empty_gauge_guard():
    """Verify near-zero base displacement or empty gauge array never crashes."""
    empty_tensors = np.empty((0, 6), dtype=float)
    res_empty = compute_gauge_stress_metrics(empty_tensors, 0.2, 20.0, 300.0)
    assert math.isnan(res_empty["Stress_Gain [MPa/µm]"])
    assert math.isnan(res_empty["Max_Stress [MPa]"])
    assert res_empty["Yield_Status"] == "N/A"

    valid_tensors = np.array([[500.0, 0.0, 0.0, 0.0, 0.0, 0.0]], dtype=float)
    res_zero = compute_gauge_stress_metrics(valid_tensors, 0.0, 20.0, 300.0)
    assert math.isnan(res_zero["Stress_Gain [MPa/µm]"])
    assert math.isnan(res_zero["Max_Stress [MPa]"])
    assert res_zero["Yield_Status"] == "N/A"


# ---------------------------------------------------------------------------
# 3. Abaqus / CalculiX .inp Gauge Set & .frd Fixed-Width Parsing Tests
# ---------------------------------------------------------------------------
def test_parse_inp_node_set_direct_and_elset_fallback(tmp_path):
    """Verify direct *NSET, GENERATE, *ELSET=GAUGE_VOL fallback, and legacy INP."""
    direct_inp = tmp_path / "direct.inp"
    direct_inp.write_text(
        "*NODE\n1,0,0,0\n2,1,0,0\n3,0,1,0\n4,0,0,1\n"
        "*NSET, NSET=GAUGE_VOL_NODES\n2, 4\n",
        encoding="utf-8",
    )
    assert parse_inp_node_set(str(direct_inp), "GAUGE_VOL_NODES") == {2, 4}

    gen_inp = tmp_path / "generate.inp"
    gen_inp.write_text(
        "*NSET, NSET=GAUGE_VOL_NODES, GENERATE\n10, 16, 2\n",
        encoding="utf-8",
    )
    assert parse_inp_node_set(str(gen_inp), "GAUGE_VOL_NODES") == {10, 12, 14, 16}

    # Only ELSET=GAUGE_VOL present, with multi-line *ELEMENT definition
    elset_only_inp = tmp_path / "elset_only.inp"
    elset_only_inp.write_text(
        "*ELEMENT, TYPE=C3D10, ELSET=Volume1\n"
        "101, 1, 2, 3, 4, 5, 6,\n"
        "7, 8, 9, 10\n"
        "102, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20\n"
        "*ELSET, ELSET=GAUGE_VOL\n"
        "101\n",
        encoding="utf-8",
    )
    assert parse_inp_node_set(str(elset_only_inp), "GAUGE_VOL_NODES") == set(range(1, 11))

    legacy_inp = tmp_path / "legacy.inp"
    legacy_inp.write_text("*NODE\n1,0,0,0\n*NSET, NSET=YMIN\n1\n", encoding="utf-8")
    assert parse_inp_node_set(str(legacy_inp), "GAUGE_VOL_NODES") == set()


def test_parse_frd_stress_fixed_width_touching_negatives(tmp_path):
    """
    Verify FRD parser handles Fortran 12-char fixed-width floats where negative
    numbers touch adjacent numbers with zero whitespace.
    """
    frd_content = (
        "    1C\n"
        "  100CL  101 2.00000E+04           2                     2    1           1\n"
        " -4  STRESS      6    1\n"
        " -5  SXX         1    4    1    1\n"
        " -5  SYY         1    4    2    2\n"
        " -5  SZZ         1    4    3    3\n"
        " -5  SXY         1    4    1    2\n"
        " -5  SYZ         1    4    2    3\n"
        " -5  SZX         1    4    3    1\n"
        " -1         1 1.50000E+02-2.50000E+01 0.00000E+00-1.00000E+01 5.00000E+00-3.00000E+00\n"
        " -1         2-4.00000E+01 8.00000E+01-1.20000E+01 0.00000E+00 0.00000E+00 0.00000E+00\n"
        " -3\n"
        "  9999\n"
    )
    frd_file = tmp_path / "synthetic.frd"
    frd_file.write_text(frd_content, encoding="utf-8")

    stress_map = parse_frd_stress_for_mode(str(frd_file), mode_index=1)
    assert 1 in stress_map and 2 in stress_map
    assert np.allclose(stress_map[1], [150.0, -25.0, 0.0, -10.0, 5.0, -3.0])
    assert np.allclose(stress_map[2], [-40.0, 80.0, -12.0, 0.0, 0.0, 0.0])


def test_parse_frd_multimode_pmode_and_disp_blocks(tmp_path):
    """Verify multi-mode interleaved 1PMODE DISP + STRESS blocks, D-exponents, and filtering."""
    frd_content = (
        "    1C\n"
        "    1PMODE                     1\n"
        "  100CL  101 1.50000E+04           2                     2    1           1\n"
        " -4  DISP        4    1\n"
        " -5  D1          1    2    1    0\n"
        " -5  D2          1    2    2    0\n"
        " -5  D3          1    2    3    0\n"
        " -1         1 0.00000E+00 1.00000E-02-5.00000E-03\n"
        " -1         2 0.00000E+00-1.00000E-02 2.50000E-03\n"
        " -3\n"
        "    1PMODE                     1\n"
        "  100CL  101 1.50000E+04           2                     2    1           1\n"
        " -4  STRESS      6    1\n"
        " -5  SXX         1    4    1    1\n"
        " -5  SYY         1    4    2    2\n"
        " -5  SZZ         1    4    3    3\n"
        " -5  SXY         1    4    1    2\n"
        " -5  SYZ         1    4    2    3\n"
        " -5  SZX         1    4    3    1\n"
        " -1         1 1.00000D+01 2.00000D+01 3.00000D+01 0.00000D+00 0.00000D+00 0.00000D+00\n"
        " -1         2 9.90000E+04 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00\n"
        " -3\n"
        "    1PMODE                     2\n"
        "  100CL  101 2.01500E+04           2                     2    1           1\n"
        " -4  DISP        4    1\n"
        " -5  D1          1    2    1    0\n"
        " -5  D2          1    2    2    0\n"
        " -5  D3          1    2    3    0\n"
        " -1         1 1.00000E-04-2.00000E-02 4.00000E-03\n"
        " -1         2 1.00000E-04 2.00000E-02-8.00000E-03\n"
        " -3\n"
        "    1PMODE                     2\n"
        "  100CL  101 2.01500E+04           2                     2    1           1\n"
        " -4  STRESS      6    1\n"
        " -5  SXX         1    4    1    1\n"
        " -5  SYY         1    4    2    2\n"
        " -5  SZZ         1    4    3    3\n"
        " -5  SXY         1    4    1    2\n"
        " -5  SYZ         1    4    2    3\n"
        " -5  SZX         1    4    3    1\n"
        " -1         1-1.00000E+02 5.00000E+02-5.00000E+01-1.00000E+01 0.00000E+00 0.00000E+00\n"
        " -1         2 8.88888E+05 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00\n"
        " -3\n"
        "  9999\n"
    )
    frd_file = tmp_path / "multimode.frd"
    frd_file.write_text(frd_content, encoding="utf-8")

    stress_m2 = parse_frd_stress_for_mode(str(frd_file), mode_index=2, node_ids={1})
    assert list(stress_m2.keys()) == [1]
    assert np.allclose(stress_m2[1], [-100.0, 500.0, -50.0, -10.0, 0.0, 0.0])

    disp_m2 = parse_frd_displacements_for_mode(str(frd_file), mode_index=2, node_ids={1, 2})
    assert np.allclose(disp_m2[1], [1e-4, -0.02, 0.004])
    assert np.allclose(disp_m2[2], [1e-4, 0.02, -0.008])

    assert parse_frd_stress_for_mode(str(frd_file), mode_index=99) == {}


# ---------------------------------------------------------------------------
# 4. Dynamic Column Schema, Row Builder & Geometry Merge Preservation Tests
# ---------------------------------------------------------------------------
def test_dynamic_summary_columns_and_geometry_preservation():
    """Verify exact headers per specimen type and ensure Excel geometry columns survive."""
    long_cols = get_summary_columns("Longitudinal Specimen")
    assert "Tip_Disp_µm" in long_cols
    assert "Displacement_Ratio" in long_cols
    assert "Center_Disp_Z_µm" not in long_cols
    assert "Stress_Gain [MPa/µm]" in long_cols

    disc_cols = get_summary_columns("Disc Specimen (Biaxial)")
    assert "Center_Disp_Z_µm" in disc_cols
    assert "Tip_Disp_µm" not in disc_cols
    assert "Displacement_Ratio" not in disc_cols

    flat_cols = get_summary_columns("Flat/Thin-Walled Specimen")
    assert "Base_Disp_µm" in flat_cols
    assert "Max_Stress [MPa]" in flat_cols
    assert "Tip_Disp_µm" not in flat_cols
    assert "Center_Disp_Z_µm" not in flat_cols

    # Unknown specimen name safely falls back to Longitudinal Specimen
    assert get_summary_columns("Unknown Specimen") == SPECIMEN_SUMMARY_COLUMNS["Longitudinal Specimen"]

    # Simulate df_merged with Excel geometry parameters
    df_sim = pd.DataFrame(
        [
            {
                "Model_name": "Spec_01",
                "Number_of_nodes": 12000,
                "Mode_Index": 7,
                "Frequency_Hz": 20015.4,
                "Base_Disp_µm": 20.0,
                "Tip_Disp_µm": 20.1,
                "Displacement_Ratio": 1.005,
                "Max_Stress [MPa]": 185.2,
                "Stress_Gain [MPa/µm]": 8.1,
                "Yield_Status": "Pass",
            }
        ]
    )
    df_excel = pd.DataFrame(
        [
            {
                "Model_name": "Spec_01",
                "Gauge_Width_mm": 4.0,
                "Fillet_Radius_mm": 15.0,
            }
        ]
    )

    df_merged = pd.merge(df_sim, df_excel, on="Model_name", how="left")
    expected_sim_cols = [c for c in flat_cols if c in df_merged.columns]
    geom_cols = [c for c in df_excel.columns if c != "Model_name"]
    df_view = df_merged[expected_sim_cols + geom_cols]

    assert "Gauge_Width_mm" in df_view.columns
    assert "Fillet_Radius_mm" in df_view.columns
    assert "Tip_Disp_µm" not in df_view.columns


def test_build_summary_row_gauge_filtering_and_legacy_fallback(tmp_path):
    """Verify grip singularities outside GAUGE_VOL are ignored and legacy meshes degrade cleanly."""
    mesh_inp = tmp_path / "Spec_mesh.inp"
    mesh_inp.write_text(
        "*NODE\n"
        "1, 0.0, 0.0, 0.0\n"
        "2, 0.0, 30.0, 0.0\n"
        "3, 0.0, 60.0, 0.0\n"
        "*NSET, NSET=YMIN\n1\n"
        "*NSET, NSET=YMAX\n3\n"
        "*NSET, NSET=GAUGE_VOL_NODES\n2\n",
        encoding="utf-8",
    )
    frd_path = tmp_path / "Spec.frd"
    frd_path.write_text(
        "    1C\n"
        "    1PMODE                     1\n"
        "  100CL  101 2.00000E+04           3                     2    1           1\n"
        " -4  DISP        4    1\n"
        " -5  D1          1    2    1    0\n"
        " -5  D2          1    2    2    0\n"
        " -5  D3          1    2    3    0\n"
        " -1         1 0.00000E+00-1.00000E-02 0.00000E+00\n"
        " -1         2 0.00000E+00 0.00000E+00 5.00000E-03\n"
        " -1         3 0.00000E+00 2.00000E-02 0.00000E+00\n"
        " -3\n"
        "    1PMODE                     1\n"
        "  100CL  101 2.00000E+04           3                     2    1           1\n"
        " -4  STRESS      6    1\n"
        " -5  SXX         1    4    1    1\n"
        " -5  SYY         1    4    2    2\n"
        " -5  SZZ         1    4    3    3\n"
        " -5  SXY         1    4    1    2\n"
        " -5  SYZ         1    4    2    3\n"
        " -5  SZX         1    4    3    1\n"
        " -1         1 0.00000E+00 9.99990E+04 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00\n"
        " -1         2 0.00000E+00 5.00000E+02 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00\n"
        " -1         3 0.00000E+00 8.88880E+04 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00\n"
        " -3\n"
        "  9999\n",
        encoding="utf-8",
    )

    mode_disps = {
        1: {
            "YMIN": [(0.0, -0.01, 0.0)],
            "YMAX": [(0.0, 0.02, 0.0)],
        },
        2: {
            "YMIN": [(0.01, 0.0001, 0.0)],
            "YMAX": [(0.02, 0.0002, 0.0)],
        },
    }
    # Verify select_longitudinal_mode remains untouched and chooses Mode 1
    metrics = select_longitudinal_mode(mode_disps, input_amplitude=20.0)
    assert metrics is not None and metrics["mode_index"] == 1
    assert math.isclose(extract_raw_base_disp_mm(mode_disps, 1), 0.01, rel_tol=1e-9)

    # Raw base = 0.01 mm = 10 um; input_amplitude = 20 um -> alpha = 2.0
    # Gauge node 2 stress = 500 MPa -> Cs = 50 MPa/um, Max_Stress = 1000 MPa
    # Center_Disp_Z_um = 2.0 * 0.005 * 1000 = 10.0 um
    row = build_summary_row(
        "Spec",
        3,
        {1: 20100.0},
        metrics,
        specimen_type="Disc Specimen (Biaxial)",
        input_amplitude_um=20.0,
        yield_strength_mpa=1200.0,
        mesh_inp_path=str(mesh_inp),
        frd_path=str(frd_path),
        mode_displacements=mode_disps,
    )
    assert math.isclose(row["Base_Disp_µm"], 20.0, rel_tol=1e-6)
    assert math.isclose(row["Tip_Disp_µm"], 40.0, rel_tol=1e-6)
    assert math.isclose(row["Displacement_Ratio"], 2.0, rel_tol=1e-6)
    assert math.isclose(row["Stress_Gain [MPa/µm]"], 50.0, rel_tol=1e-6)
    assert math.isclose(row["Max_Stress [MPa]"], 1000.0, rel_tol=1e-6)
    assert math.isclose(row["Center_Disp_Z_µm"], 10.0, rel_tol=1e-6)
    assert row["Yield_Status"] == "Pass"

    # Legacy fallback (no GAUGE_VOL_NODES, no STRESS block)
    legacy_inp = tmp_path / "Legacy_mesh.inp"
    legacy_inp.write_text("*NODE\n1,0,0,0\n*NSET, NSET=YMIN\n1\n", encoding="utf-8")
    legacy_row = build_summary_row(
        "Legacy",
        1,
        {1: 20100.0},
        metrics,
        mesh_inp_path=str(legacy_inp),
        frd_path=str(frd_path),
        mode_displacements=mode_disps,
    )
    assert math.isnan(legacy_row["Max_Stress [MPa]"])
    assert math.isnan(legacy_row["Stress_Gain [MPa/µm]"])
    assert legacy_row["Yield_Status"] == "N/A"


def test_table_model_yield_status_coloring():
    """Verify DataFrameTableModel applies green/red/neutral styling to Yield_Status."""
    df = pd.DataFrame(
        [
            {
                "Model_name": "A",
                "Status": "Solved",
                "Number_of_nodes": 120,
                "Mode_Index": 1,
                "Frequency_Hz": 20000.0,
                "Max_Stress [MPa]": 150.0,
                "Stress_Gain [MPa/µm]": 7.5,
                "Yield_Status": "Pass",
            },
            {
                "Model_name": "B",
                "Status": "Solved",
                "Number_of_nodes": 120,
                "Mode_Index": 1,
                "Frequency_Hz": 20000.0,
                "Max_Stress [MPa]": 450.0,
                "Stress_Gain [MPa/µm]": 22.5,
                "Yield_Status": "Fail",
            },
            {
                "Model_name": "C",
                "Status": "Pending",
                "Number_of_nodes": np.nan,
                "Mode_Index": np.nan,
                "Frequency_Hz": np.nan,
                "Max_Stress [MPa]": np.nan,
                "Stress_Gain [MPa/µm]": np.nan,
                "Yield_Status": "N/A",
            },
        ]
    )
    model = DataFrameTableModel(df)
    yield_col = list(df.columns).index("Yield_Status")

    pass_fg = model.data(model.index(0, yield_col), Qt.ForegroundRole)
    pass_bg = model.data(model.index(0, yield_col), Qt.BackgroundRole)
    assert isinstance(pass_fg, QBrush) and pass_fg.color().name().lower() == "#1b5e20"
    assert isinstance(pass_bg, QBrush) and pass_bg.color().name().lower() == "#e8f5e9"

    fail_fg = model.data(model.index(1, yield_col), Qt.ForegroundRole)
    fail_bg = model.data(model.index(1, yield_col), Qt.BackgroundRole)
    assert isinstance(fail_fg, QBrush) and fail_fg.color().name().lower() == "#b71c1c"
    assert isinstance(fail_bg, QBrush) and fail_bg.color().name().lower() == "#ffebee"

    na_fg = model.data(model.index(2, yield_col), Qt.ForegroundRole)
    na_bg = model.data(model.index(2, yield_col), Qt.BackgroundRole)
    assert isinstance(na_fg, QBrush) and na_fg.color().name().lower() == "#616161"
    assert na_bg is None

    # Integer & missing formatting checks
    assert model.data(model.index(0, 2), Qt.DisplayRole) == "120"
    assert model.data(model.index(0, 3), Qt.DisplayRole) == "1"
    assert model.data(model.index(0, 6), Qt.DisplayRole) == "7.50"
    assert model.data(model.index(2, 4), Qt.DisplayRole) == "--"


# ---------------------------------------------------------------------------
# 5. End-to-End Analytics UI Integration Test
# ---------------------------------------------------------------------------
def _build_phase3_vhcf_project(root_dir: Path) -> dict:
    """Create a lightweight VHCF project containing GAUGE_VOL + FRD STRESS blocks."""
    config_dir = root_dir / "01_Master_Config"
    step_dir = root_dir / "02_Geometry_STEP"
    mesh_dir = root_dir / "03_Meshes_INP"
    results_dir = root_dir / "04_Results_CCX"
    reports_dir = root_dir / "05_Reports"
    for d in (config_dir, step_dir, mesh_dir, results_dir, reports_dir):
        d.mkdir(parents=True, exist_ok=True)

    step_a = step_dir / "VHCF_A.step"
    step_b = step_dir / "VHCF_B.step"
    _export_cylinder_step(step_a, length=60.0, radius=10.0)
    _export_cylinder_step(step_b, length=80.0, radius=10.0)

    wb_path = config_dir / "VHCF_Master.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["Design Table for: VHCF_Master", "", ""])
    ws.append(["", "Length@Sketch1", "Radius@Sketch1"])
    ws.append(["DEFAULT", 50.0, 10.0])
    ws.append(["VHCF_A", 60.0, 10.0])
    ws.append(["VHCF_B", 80.0, 10.0])
    wb.save(wb_path)
    augment_workbook(str(wb_path), "Sheet1")

    mesh_inp_path = mesh_dir / "VHCF_A_mesh.inp"
    gauge_bounds = [-12.0, 12.0, 20.0, 40.0, -12.0, 12.0]
    mesh_step_to_inp(
        step_path=str(step_a),
        mesh_output_path=str(mesh_inp_path),
        mesh_config={
            "Element_order": 1,
            "Characteristic_length_min": 8.0,
            "Characteristic_length_max": 12.0,
        },
        gauge_bounds=gauge_bounds,
        quiet=True,
    )

    node_coords = _read_inp_node_coords(mesh_inp_path)
    node_sets, _ = parse_mesh_node_sets(str(mesh_inp_path), set_names=("YMIN", "YMAX"))
    gauge_nodes = parse_inp_node_set(str(mesh_inp_path), "GAUGE_VOL_NODES")
    assert gauge_nodes

    ymin_ids = sorted(node_sets["YMIN"])
    ymax_ids = sorted(node_sets["YMAX"])
    sorted_nids = sorted(node_coords.keys())

    def _disp(y: float) -> tuple[float, float, float]:
        # U_base_mm = 0.01 mm (= 10 um), tip anti-phase = 0.01 mm, Uz = 0.002 mm
        return (0.0, 0.01 * ((y - 30.0) / 30.0), 0.002)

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
    (results_dir / "VHCF_A.dat").write_text("\n".join(dat_lines) + "\n", encoding="utf-8")

    # Inside gauge: syy = 1000 MPa (with U_base = 10 um -> Cs = 100 MPa/um).
    # Outside gauge: huge grip spike syy = 50000 MPa (must be ignored!).
    frd_lines = [
        "    1CSONOTRODE_PHASE3",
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
    frd_lines.extend(
        [
            " -3",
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
        syy = 1000.0 if nid in gauge_nodes else 50000.0
        frd_lines.append(
            f" -1{nid:10d}{0.0:12.5E}{syy:12.5E}{0.0:12.5E}{0.0:12.5E}{0.0:12.5E}{0.0:12.5E}"
        )
    frd_lines.extend([" -3", "  9999"])
    (results_dir / "VHCF_A.frd").write_text("\n".join(frd_lines) + "\n", encoding="utf-8")

    return {"project_dir": root_dir, "workbook_path": wb_path}


@pytest.mark.ui
@pytest.mark.visual
def test_analytics_ui_stress_metrics_yield_coloring_dynamic_columns_and_export(
    ui_harness, dialog_recorder, tmp_path
):
    """End-to-end UI check for Phase 3 stress metrics, Yield_Status coloring, dynamic columns, and plotting."""
    proj = _build_phase3_vhcf_project(tmp_path / "vhcf_proj")
    win = ui_harness.win

    dialog_recorder.open_file_queue.append(str(proj["workbook_path"]))
    ui_harness.click("btn_load")
    ui_harness.pump(120)

    # Set input amplitude = 2.0 um -> alpha = 2/10 = 0.2 -> Max_Stress = 200 MPa, Cs = 100 MPa/um
    ui_harness.set_spinbox("spin_input_amplitude", 2.0)
    ui_harness.click("btn_assign_amplitude")
    ui_harness.set_spinbox("spin_yield_strength", 300.0)
    ui_harness.switch_tab("Analytics")

    df = win.session.job_table_df
    assert df is not None and not df.empty
    assert list(df.columns)[:11] == ["Model_name", "Status", *get_summary_columns("Longitudinal Specimen")[1:]]
    assert "Length" in df.columns

    row_a = df.loc[df["Model_name"] == "VHCF_A"].iloc[0]
    row_b = df.loc[df["Model_name"] == "VHCF_B"].iloc[0]
    assert row_a["Status"] == "Solved"
    assert float(row_a["Base_Disp_µm"]) == pytest.approx(2.0, rel=1e-5)
    assert float(row_a["Tip_Disp_µm"]) == pytest.approx(2.0, rel=1e-5)
    assert float(row_a["Displacement_Ratio"]) == pytest.approx(1.0, rel=1e-3)
    assert float(row_a["Max_Stress [MPa]"]) == pytest.approx(200.0, rel=1e-5)
    assert float(row_a["Stress_Gain [MPa/µm]"]) == pytest.approx(100.0, rel=1e-5)
    assert row_a["Yield_Status"] == "Pass"
    assert row_b["Yield_Status"] == "N/A"

    # Verify green Pass cell styling on Qt model
    model = win.session.table_model
    a_idx = int(df.index[df["Model_name"] == "VHCF_A"][0])
    yield_col = list(df.columns).index("Yield_Status")
    assert model.data(model.index(a_idx, yield_col), Qt.ForegroundRole).color().name().lower() == "#1b5e20"

    # Lower yield strength below 200 MPa on Setup Tab -> flips to red Fail on Analytics Tab
    ui_harness.switch_tab("Setup")
    ui_harness.set_spinbox("spin_yield_strength", 150.0)
    ui_harness.switch_tab("Analytics")
    df = win.session.job_table_df
    assert df.loc[df["Model_name"] == "VHCF_A"].iloc[0]["Yield_Status"] == "Fail"
    yield_col = list(df.columns).index("Yield_Status")
    assert model.data(model.index(a_idx, yield_col), Qt.ForegroundRole).color().name().lower() == "#b71c1c"

    # Switch specimen types and verify dynamic schema + zero leakage + geometry preservation
    for spec_type in ("Disc Specimen (Biaxial)", "Flat/Thin-Walled Specimen", "Longitudinal Specimen"):
        ui_harness.switch_tab("Setup")
        ui_harness.set_combo("combo_specimen_type", spec_type)
        ui_harness.switch_tab("Analytics")

        df = win.session.job_table_df
        expected_sim = get_summary_columns(spec_type)
        inactive_sim = set(ALL_SIMULATION_COLUMNS) - set(expected_sim)
        for col in expected_sim:
            assert col in df.columns
        for col in inactive_sim:
            assert col not in df.columns
        assert "Status" in df.columns
        assert "Length" in df.columns

    # Plot Stress_Gain [MPa/µm] on Y-axis
    ui_harness.set_combo("combo_x", "Length")
    ui_harness.set_combo("combo_y", "Stress_Gain [MPa/µm]")
    ui_harness.set_combo("combo_z", "--- None (2D) ---")
    assert len(win.widgets.figure.axes) == 1

    # Export Excel and verify active dynamic columns + Excel geometry columns
    dialog_recorder.input_text_queue.append(("Phase3_Summary.xlsx", True))
    ui_harness.click("btn_export_excel")
    export_path = proj["project_dir"] / "05_Reports" / "Phase3_Summary.xlsx"
    assert export_path.is_file()
    exported = pd.read_excel(export_path)
    for col in ("Model_name", "Status", "Max_Stress [MPa]", "Stress_Gain [MPa/µm]", "Yield_Status", "Length", "Radius"):
        assert col in exported.columns

    shot = ui_harness.screenshot_window("05_analytics_tab_phase3_stress.png")
    assert shot.is_file() and shot.stat().st_size > 1000


# ---------------------------------------------------------------------------
# 6. Real CalculiX End-to-End Integration Test
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_ccx_solve_and_phase3_stress_parsing(tmp_path):
    """Run bundled bin/ccx.exe on a GAUGE_VOL mesh and verify Phase 3 stress metrics extraction."""
    project_dir = tmp_path / "ccx_phase3"
    mesh_dir = project_dir / "03_Meshes_INP"
    results_dir = project_dir / "04_Results_CCX"
    mesh_dir.mkdir(parents=True)
    results_dir.mkdir(parents=True)

    step_path = tmp_path / "Cyl_Phase3.step"
    _export_cylinder_step(step_path, length=60.0, radius=10.0)
    mesh_inp = mesh_dir / "Cyl_Phase3_mesh.inp"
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

    dat_path = results_dir / "Cyl_Phase3.dat"
    frd_path = results_dir / "Cyl_Phase3.frd"
    node_sets, node_count = parse_mesh_node_sets(str(mesh_inp))
    mode_frequencies, mode_displacements = parse_dat_modal_results(str(dat_path), node_sets)
    metrics = select_longitudinal_mode(mode_displacements, input_amplitude=10.0)
    assert metrics is not None

    row = build_summary_row(
        "Cyl_Phase3",
        node_count,
        mode_frequencies,
        metrics,
        specimen_type="Longitudinal Specimen",
        input_amplitude_um=10.0,
        yield_strength_mpa=300.0,
        mesh_inp_path=str(mesh_inp),
        frd_path=str(frd_path),
        mode_displacements=mode_displacements,
    )
    assert math.isfinite(row["Stress_Gain [MPa/µm]"]) and row["Stress_Gain [MPa/µm]"] > 0.0
    assert math.isfinite(row["Max_Stress [MPa]"]) and row["Max_Stress [MPa]"] > 0.0
    assert row["Yield_Status"] in {"Pass", "Fail"}
