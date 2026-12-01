"""Parse CalculiX modal outputs and build summary metrics.

This module extracts YMIN/YMAX/GAUGE_VOL node sets from mesh INP files, reads
modal Y-displacements from CCX DAT files, parses modal stress/displacement
blocks from CCX FRD files, selects the longitudinal mode, and computes summary
metrics for UI and report export workflows.
"""

import math
import os
import re
import statistics
from typing import Any, Dict, Iterable, Optional, Set, Tuple

import numpy as np


DEFAULT_SPECIMEN_TYPE = "Longitudinal Specimen"

COMMON_BASE_COLUMNS = [
    "Model_name",
    "Number_of_nodes",
    "Mode_Index",
    "Frequency_Hz",
]

SPECIMEN_SUMMARY_COLUMNS: Dict[str, list[str]] = {
    "Longitudinal Specimen": COMMON_BASE_COLUMNS + [
        "Base_Disp_µm",
        "Tip_Disp_µm",
        "Displacement_Ratio",
        "Max_Stress [MPa]",
        "Stress_Gain [MPa/µm]",
        "Yield_Status",
    ],
    "Disc Specimen (Biaxial)": COMMON_BASE_COLUMNS + [
        "Base_Disp_µm",
        "Center_Disp_Z_µm",
        "Max_Stress [MPa]",
        "Stress_Gain [MPa/µm]",
        "Yield_Status",
    ],
    "Flat/Thin-Walled Specimen": COMMON_BASE_COLUMNS + [
        "Base_Disp_µm",
        "Max_Stress [MPa]",
        "Stress_Gain [MPa/µm]",
        "Yield_Status",
    ],
}

SUMMARY_COLUMNS = list(SPECIMEN_SUMMARY_COLUMNS[DEFAULT_SPECIMEN_TYPE])

ALL_SIMULATION_COLUMNS = list(
    dict.fromkeys(
        col
        for cols in SPECIMEN_SUMMARY_COLUMNS.values()
        for col in cols
    )
)

NUMERIC_SUMMARY_COLUMNS = {
    "Number_of_nodes",
    "Mode_Index",
    "Frequency_Hz",
    "Base_Disp_µm",
    "Tip_Disp_µm",
    "Displacement_Ratio",
    "Center_Disp_Z_µm",
    "Max_Stress [MPa]",
    "Stress_Gain [MPa/µm]",
}

_FLOAT_RE = r"[+-]?(?:\d+\.?\d*|\d*\.\d+)(?:[EeDd][+-]?\d+)?"
_FRD_SCI_FLOAT_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\d*\.\d+)(?:[EeDd][+-]?\d+)?")
_FRD_100C_HEADER_FLOAT_RE = re.compile(r"[+-]?\d+\.\d+(?:[EeDd][+-]?\d+)?")
_FRD_FORTRAN_3EXP_RE = re.compile(r"(?<=\d)([+-]\d{3})$")
_FRD_PMODE_RE = re.compile(r"1PMODE\s+(-?\d+)")
_FREQ_ROW_RE = re.compile(
    rf"^\s*(\d+)\s+({_FLOAT_RE})\s+({_FLOAT_RE})\s+({_FLOAT_RE})\s+({_FLOAT_RE})\s*$"
)
_EIGEN_MODE_RE = re.compile(
    r"E\s*I\s*G\s*E\s*N\s*V\s*A\s*L\s*U\s*E\s*N\s*U\s*M\s*B\s*E\s*R\s*(\d+)",
    re.IGNORECASE,
)
_DISP_SET_RE = re.compile(
    r"displacements\s*\(vx,vy,vz\)\s*for\s*set\s+([A-Za-z0-9_]+)",
    re.IGNORECASE,
)


def get_summary_columns(specimen_type: str = DEFAULT_SPECIMEN_TYPE) -> list[str]:
    """Return canonical summary column names for the given specimen type."""
    return list(
        SPECIMEN_SUMMARY_COLUMNS.get(
            specimen_type,
            SPECIMEN_SUMMARY_COLUMNS[DEFAULT_SPECIMEN_TYPE],
        )
    )


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def parse_mesh_node_sets(mesh_path: str, set_names: Iterable[str] = ("YMIN", "YMAX")) -> Tuple[Dict[str, Set[int]], int]:
    """Return node IDs for requested NSET names and total *NODE count."""
    targets = {str(name).strip().upper() for name in set_names}
    node_sets = {name: set() for name in targets}
    node_coords = {}

    in_node_block = False
    active_set = None
    active_generate = False
    total_nodes = 0

    with open(mesh_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue

            if line.startswith("*"):
                upper = line.upper()

                in_node_block = upper.startswith("*NODE")
                active_set = None
                active_generate = False

                if upper.startswith("*NSET"):
                    match = re.search(r"\bNSET\s*=\s*([^,\s]+)", upper)
                    if match:
                        candidate = match.group(1).strip().upper()
                        if candidate in targets:
                            active_set = candidate
                            active_generate = "GENERATE" in upper
                continue

            if in_node_block:
                parts = [tok.strip() for tok in line.split(",")]
                first = parts[0] if parts else ""
                try:
                    nid = int(first)
                except ValueError:
                    pass
                else:
                    total_nodes += 1
                    if len(parts) >= 4:
                        try:
                            node_coords[nid] = (
                                float(parts[1]),
                                float(parts[2]),
                                float(parts[3]),
                            )
                        except ValueError:
                            pass

            if active_set is None:
                continue

            numbers = []
            for token in line.split(","):
                token = token.strip()
                if not token:
                    continue
                try:
                    numbers.append(int(token))
                except ValueError:
                    continue

            if active_generate:
                for idx in range(0, len(numbers), 3):
                    chunk = numbers[idx: idx + 3]
                    if len(chunk) != 3:
                        continue
                    start, end, step = chunk
                    if step == 0:
                        continue
                    stop = end + (1 if step > 0 else -1)
                    for nid in range(start, stop, step):
                        node_sets[active_set].add(nid)
            else:
                node_sets[active_set].update(numbers)

    # Fallback when mesh export does not include explicit YMIN/YMAX NSET cards.
    if node_coords and ("YMIN" in targets or "YMAX" in targets):
        y_values = [coord[1] for coord in node_coords.values()]
        y_min = min(y_values)
        y_max = max(y_values)
        span = max(y_max - y_min, 1.0)
        tol = max(1e-8, 1e-6 * span)

        if "YMIN" in targets and not node_sets.get("YMIN"):
            node_sets["YMIN"] = {
                nid for nid, (_, y, _) in node_coords.items() if abs(y - y_min) <= tol
            }

        if "YMAX" in targets and not node_sets.get("YMAX"):
            node_sets["YMAX"] = {
                nid for nid, (_, y, _) in node_coords.items() if abs(y - y_max) <= tol
            }

    return node_sets, total_nodes


def parse_dat_modal_results(dat_path: str, node_sets: Dict[str, Set[int]]):
    """Return frequency table and Y-displacements per mode for requested node sets."""
    mode_frequencies = {}
    mode_displacements = {}

    tracked_sets = set(node_sets.keys())
    current_mode = None
    current_set = None

    with open(dat_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.rstrip("\n")

            mode_match = _EIGEN_MODE_RE.search(line)
            if mode_match:
                current_mode = int(mode_match.group(1))
                current_set = None
                mode_displacements.setdefault(current_mode, {name: [] for name in tracked_sets})
                continue

            freq_match = _FREQ_ROW_RE.match(line)
            if freq_match:
                mode_idx = int(freq_match.group(1))
                # Frequency in cycles/time (Hz in this workflow).
                mode_frequencies[mode_idx] = _safe_float(freq_match.group(4), 0.0)
                continue

            set_match = _DISP_SET_RE.search(line)
            if set_match and current_mode is not None:
                candidate = set_match.group(1).strip().upper()
                current_set = candidate if candidate in tracked_sets else None
                continue

            if current_mode is None or current_set is None:
                continue

            parts = line.split()
            if len(parts) < 4 or not parts[0].isdigit():
                continue

            nid = int(parts[0])
            if nid not in node_sets[current_set]:
                continue

            ux = _safe_float(parts[1], 0.0)
            uy = _safe_float(parts[2], 0.0)
            uz = _safe_float(parts[3], 0.0)
            mode_displacements[current_mode][current_set].append((ux, uy, uz))

    return mode_frequencies, mode_displacements

def select_longitudinal_mode( 
    mode_displacements,
    tip_set="YMAX",
    base_set="YMIN",
    near_zero=1e-12,
    input_amplitude=1.0,
):
    """
    Pick the longitudinal mode using a fitness score.
    
    For each mode, calculates:
    - tip_xz_mean: mean of sqrt(x^2 + z^2) at tip
    - Penalties for transverse motion and non-uniformity
    - Score formula: abs(tip_y_mean) * exp(-5.0 * transverse_ratio) * exp(-3.0 * tip_uniformity) * exp(-3.0 * base_uniformity)
    - Applies 1.2x bonus if tip and base have opposite signs (anti-phase motion)
    
    Returns the highest-scoring mode dict with _all_ranked_modes containing sorted list.
    """
    ranked_modes = []

    for mode_idx, set_data in mode_displacements.items():
        tip_raw = set_data.get(tip_set, [])
        base_raw = set_data.get(base_set, [])
        if not tip_raw or not base_raw:
            continue

        # Extract X, Y, Z components
        tip_x_vals = [v[0] if hasattr(v, "__getitem__") else 0.0 for v in tip_raw]
        tip_y_vals = [v[1] if hasattr(v, "__getitem__") else 0.0 for v in tip_raw]
        tip_z_vals = [v[2] if hasattr(v, "__getitem__") else 0.0 for v in tip_raw]
        
        base_x_vals = [v[0] if hasattr(v, "__getitem__") else 0.0 for v in base_raw]
        base_y_vals = [v[1] if hasattr(v, "__getitem__") else 0.0 for v in base_raw]
        base_z_vals = [v[2] if hasattr(v, "__getitem__") else 0.0 for v in base_raw]

        # Calculate means and standard deviations
        tip_x_mean = statistics.fmean(tip_x_vals)
        tip_y_mean = statistics.fmean(tip_y_vals)
        tip_z_mean = statistics.fmean(tip_z_vals)
        tip_y_std = statistics.pstdev(tip_y_vals) if len(tip_y_vals) > 1 else 0.0

        base_x_mean = statistics.fmean(base_x_vals)
        base_y_mean = statistics.fmean(base_y_vals)
        base_z_mean = statistics.fmean(base_z_vals)
        base_y_std = statistics.pstdev(base_y_vals) if len(base_y_vals) > 1 else 0.0

        abs_tip_y_mean = abs(tip_y_mean)
        abs_base_y_mean = abs(base_y_mean)

        # Calculate total 3D vector magnitudes
        tip_mag = math.sqrt(tip_x_mean**2 + tip_y_mean**2 + tip_z_mean**2)
        base_mag = math.sqrt(base_x_mean**2 + base_y_mean**2 + base_z_mean**2)

        # Calculate Axial Participation Fraction (1.0 = pure Y motion, 0.0 = pure transverse)
        tip_axial_frac = abs_tip_y_mean / tip_mag if tip_mag > near_zero else 0.0
        base_axial_frac = abs_base_y_mean / base_mag if base_mag > near_zero else 0.0

        # Uniformity penalties (Standard deviation relative to mean Y displacement)
        tip_uniformity = tip_y_std / abs_tip_y_mean if abs_tip_y_mean > near_zero else math.inf
        base_uniformity = base_y_std / abs_base_y_mean if abs_base_y_mean > near_zero else math.inf

        # Dimensionless Fitness Score (Bounded ~0.0 to 1.2)
        score = tip_axial_frac * base_axial_frac * math.exp(-3.0 * tip_uniformity) * math.exp(-3.0 * base_uniformity)

        # Bonus for anti-phase motion (Tip and Base moving in opposite directions)
        if tip_y_mean * base_y_mean < 0:
            score *= 1.2

        try:
            gain_ratio = abs_tip_y_mean / abs_base_y_mean if abs_base_y_mean > near_zero else 999.0
        except ZeroDivisionError:
            gain_ratio = 999.0

        mode_record = {
            "mode_index": mode_idx,
            "ymax_mean": tip_y_mean,
            "ymin_mean": base_y_mean,
            "tip_std": tip_y_std,
            "base_std": base_y_std,
            "tip_axial_frac": tip_axial_frac,
            "base_axial_frac": base_axial_frac,
            "gain_ratio": gain_ratio,
            "fitness_score": score,
            "_tip_y_vals": tip_y_vals,
        }
        ranked_modes.append(mode_record)

    if not ranked_modes:
        return None

    # Sort by fitness score descending
    ranked_modes.sort(key=lambda row: row["fitness_score"], reverse=True)
    selected = ranked_modes[0]

    # Calculate scaling factor to match physical amplitude.
    # CalculiX FRD/DAT values are in the model's base length unit (mm here),
    # so convert the physical outputs to micrometers after scaling.
    raw_base_mean = selected["ymin_mean"]
    scaling_factor = abs(input_amplitude / raw_base_mean) if abs(raw_base_mean) > near_zero else 1.0
    micrometer_scale = scaling_factor

    # Apply scaling factor to core metrics before calculating ratios.
    tip_mean = selected["ymax_mean"] * micrometer_scale
    base_mean = selected["ymin_mean"] * micrometer_scale
    tip_std = selected["tip_std"] * micrometer_scale
    base_std = selected["base_std"] * micrometer_scale
    tip_y_vals = [val * micrometer_scale for val in selected.get("_tip_y_vals", [])]

    # Recalculate gain and uniformity using scaled values
    try:
        if abs(base_mean) <= near_zero:
            raise ZeroDivisionError("Base mean too close to zero")
        gain_ratio = abs(tip_mean / base_mean)
    except ZeroDivisionError:
        gain_ratio = 999.0

    try:
        if abs(tip_mean) <= near_zero:
            raise ZeroDivisionError("Tip mean too close to zero")
        if tip_y_vals:
            uniformity = (max(tip_y_vals) - min(tip_y_vals)) / abs(tip_mean) * 100.0
        else:
            uniformity = 999.0
    except (ZeroDivisionError, ValueError):
        uniformity = 999.0

    ranked_modes_um = []
    for mode_record in ranked_modes:
        ranked_modes_um.append(
            {
                **mode_record,
                "ymax_mean": mode_record["ymax_mean"] * micrometer_scale,
                "ymin_mean": mode_record["ymin_mean"] * micrometer_scale,
                "tip_std": mode_record["tip_std"] * micrometer_scale,
                "base_std": mode_record["base_std"] * micrometer_scale,
                "_tip_y_vals": [val * micrometer_scale for val in mode_record.get("_tip_y_vals", [])],
            }
        )

    # Add the full ranked list to the result
    selected["_all_ranked_modes"] = ranked_modes_um

    # Update selected record with scaled values
    selected["ymax_mean"] = tip_mean
    selected["ymin_mean"] = base_mean
    selected["tip_std"] = tip_std
    selected["base_std"] = base_std
    selected["gain_ratio"] = gain_ratio

    return selected


def parse_inp_node_set(inp_path: str, set_name: str = "GAUGE_VOL_NODES") -> Set[int]:
    """Extract 1-based node IDs for ``set_name`` from an Abaqus/CalculiX .inp file.

    Supports explicit and ``GENERATE`` ``*NSET`` blocks. When ``set_name`` is
    ``GAUGE_VOL_NODES`` and no explicit node set is present, falls back to
    collecting constituent nodes from ``*ELSET, ELSET=GAUGE_VOL`` + ``*ELEMENT``.
    """
    if not inp_path or not os.path.isfile(inp_path):
        return set()

    target = str(set_name or "").strip().upper()
    if not target:
        return set()

    fallback_elset_target = "GAUGE_VOL" if target == "GAUGE_VOL_NODES" else None
    nset_ids: Set[int] = set()
    elset_ids: Set[int] = set()
    element_conn: Dict[int, list[int]] = {}

    section = None
    active_set_target = None
    active_generate = False
    pending_eid: Optional[int] = None

    with open(inp_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("**"):
                continue

            if line.startswith("*"):
                upper = line.upper()
                section = None
                active_set_target = None
                active_generate = False
                pending_eid = None

                if upper.startswith("*ELEMENT"):
                    section = "ELEMENT"
                elif upper.startswith("*NSET"):
                    match = re.search(r"\bNSET\s*=\s*([^,\s]+)", upper)
                    if match and match.group(1).strip().upper() == target:
                        section = "NSET"
                        active_set_target = nset_ids
                        active_generate = "GENERATE" in upper
                elif fallback_elset_target and upper.startswith("*ELSET"):
                    match = re.search(r"\bELSET\s*=\s*([^,\s]+)", upper)
                    if match and match.group(1).strip().upper() == fallback_elset_target:
                        section = "ELSET"
                        active_set_target = elset_ids
                        active_generate = "GENERATE" in upper
                continue

            if section == "ELEMENT":
                ends_with_comma = line.endswith(",")
                tokens = [tok.strip() for tok in line.split(",") if tok.strip()]
                if not tokens:
                    continue
                if pending_eid is None:
                    try:
                        eid = int(tokens[0])
                    except ValueError:
                        continue
                    node_tokens = tokens[1:]
                    conn = element_conn.setdefault(eid, [])
                else:
                    eid = pending_eid
                    node_tokens = tokens
                    conn = element_conn.setdefault(eid, [])
                for tok in node_tokens:
                    try:
                        conn.append(int(tok))
                    except ValueError:
                        continue
                pending_eid = eid if ends_with_comma else None
                continue

            if active_set_target is None:
                continue

            numbers: list[int] = []
            for tok in line.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                try:
                    numbers.append(int(tok))
                except ValueError:
                    continue

            if active_generate:
                for idx in range(0, len(numbers), 3):
                    chunk = numbers[idx: idx + 3]
                    if len(chunk) != 3:
                        continue
                    start, end, step = chunk
                    if step == 0:
                        continue
                    stop = end + (1 if step > 0 else -1)
                    active_set_target.update(range(start, stop, step))
            else:
                active_set_target.update(numbers)

    if nset_ids:
        return nset_ids

    if fallback_elset_target and elset_ids:
        collected: Set[int] = set()
        for eid in elset_ids:
            collected.update(element_conn.get(eid, ()))
        return collected

    return set()


def _parse_frd_float(token: str) -> float:
    cleaned = token.strip().replace("D", "E").replace("d", "E")
    if not cleaned:
        raise ValueError("Empty FRD float token")
    cleaned = _FRD_FORTRAN_3EXP_RE.sub(r"E\1", cleaned)
    return float(cleaned)


def _extract_100c_step_index(line: str) -> Optional[int]:
    float_match = _FRD_100C_HEADER_FLOAT_RE.search(line)
    if not float_match:
        return None
    tail_ints = re.findall(r"-?\d+", line[float_match.end():])
    if len(tail_ints) >= 3:
        try:
            return int(tail_ints[-2])
        except ValueError:
            return None
    return None


def _parse_frd_nodal_block(
    frd_path: str,
    mode_index: int,
    dataset_name: str,
    expected_components: int,
    canonical_components: Optional[Tuple[str, ...]] = None,
    node_ids: Optional[Set[int]] = None,
) -> Dict[int, np.ndarray]:
    """Parse one nodal dataset block (e.g. STRESS or DISP) for ``mode_index``."""
    if not frd_path or not os.path.isfile(frd_path):
        return {}

    target_mode = int(mode_index)
    target_dataset = str(dataset_name).strip().upper()
    pending_pmode: Optional[int] = None
    active_header_mode: Optional[int] = None
    block_counter = 0
    seen_modes: Set[int] = set()
    in_target_block = False
    component_names: list[str] = []
    reorder_indices: Optional[list[int]] = None
    result: Dict[int, np.ndarray] = {}

    with open(frd_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            pmode_match = _FRD_PMODE_RE.search(line)
            if pmode_match:
                try:
                    pending_pmode = int(pmode_match.group(1))
                except ValueError:
                    pending_pmode = None
                continue

            stripped = line.strip()
            if not stripped:
                continue

            if stripped.startswith("100C"):
                if pending_pmode is not None:
                    active_header_mode = pending_pmode
                    pending_pmode = None
                else:
                    active_header_mode = _extract_100c_step_index(line)
                continue

            if stripped.startswith("-4"):
                tokens = stripped.split()
                ds_token = tokens[1].upper() if len(tokens) >= 2 else ""
                if ds_token == target_dataset:
                    block_counter += 1
                    if active_header_mode is not None and active_header_mode not in seen_modes:
                        block_mode = active_header_mode
                    else:
                        block_mode = block_counter
                    seen_modes.add(block_mode)
                    in_target_block = (block_mode == target_mode)
                    component_names = []
                    reorder_indices = None
                else:
                    in_target_block = False
                continue

            if not in_target_block:
                continue

            if stripped.startswith("-5"):
                tokens = stripped.split()
                if len(tokens) >= 2 and len(component_names) < expected_components:
                    component_names.append(tokens[1].upper())
                    if (
                        canonical_components is not None
                        and len(component_names) == expected_components
                        and all(comp in component_names for comp in canonical_components)
                    ):
                        reorder_indices = [component_names.index(comp) for comp in canonical_components]
                continue

            if stripped.startswith("-3") or stripped.startswith("9999"):
                break

            if not (line.startswith(" -1") or stripped.startswith("-1")):
                continue

            marker_idx = line.find("-1")
            nid_slice = line[marker_idx + 2: marker_idx + 12].strip()
            payload_start = marker_idx + 12
            if not nid_slice:
                continue
            try:
                nid = int(nid_slice)
            except ValueError:
                continue

            if node_ids is not None and nid not in node_ids:
                continue

            values: Optional[list[float]] = None
            if len(line) >= payload_start + 12 * expected_components:
                try:
                    values = [
                        _parse_frd_float(line[payload_start + 12 * i: payload_start + 12 * (i + 1)])
                        for i in range(expected_components)
                    ]
                except ValueError:
                    values = None

            if values is None:
                matches = _FRD_SCI_FLOAT_RE.findall(line[payload_start:])
                if len(matches) >= expected_components:
                    try:
                        values = [_parse_frd_float(tok) for tok in matches[:expected_components]]
                    except ValueError:
                        values = None

            if values is None:
                continue

            if reorder_indices is not None:
                values = [values[idx] for idx in reorder_indices]

            result[nid] = np.array(values, dtype=float)

    return result


def parse_frd_stress_for_mode(
    frd_path: str,
    mode_index: int,
    node_ids: Optional[Set[int]] = None,
) -> Dict[int, np.ndarray]:
    """Parse modal nodal stress tensors [sxx, syy, szz, sxy, syz, szx] from a .frd file."""
    return _parse_frd_nodal_block(
        frd_path=frd_path,
        mode_index=mode_index,
        dataset_name="STRESS",
        expected_components=6,
        canonical_components=("SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"),
        node_ids=node_ids,
    )


def parse_frd_displacements_for_mode(
    frd_path: str,
    mode_index: int,
    node_ids: Optional[Set[int]] = None,
) -> Dict[int, np.ndarray]:
    """Parse modal nodal displacements [ux, uy, uz] from a .frd file."""
    return _parse_frd_nodal_block(
        frd_path=frd_path,
        mode_index=mode_index,
        dataset_name="DISP",
        expected_components=3,
        canonical_components=("D1", "D2", "D3"),
        node_ids=node_ids,
    )


def _as_stress_nx6(stress_nx6: np.ndarray) -> np.ndarray:
    arr = np.asarray(stress_nx6, dtype=float)
    if arr.size == 0:
        return np.empty((0, 6), dtype=float)
    if arr.ndim == 1:
        if arr.shape[0] != 6:
            raise ValueError(f"Expected 6 stress components, got shape {arr.shape}.")
        return arr.reshape(1, 6)
    if arr.ndim != 2 or arr.shape[1] != 6:
        raise ValueError(f"Expected stress array of shape (N, 6), got {arr.shape}.")
    return arr


def compute_von_mises(stress_nx6: np.ndarray) -> np.ndarray:
    """Compute vectorized Von Mises equivalent stress from (N, 6) Cauchy components."""
    arr = _as_stress_nx6(stress_nx6)
    if arr.shape[0] == 0:
        return np.empty((0,), dtype=float)

    sxx = arr[:, 0]
    syy = arr[:, 1]
    szz = arr[:, 2]
    sxy = arr[:, 3]
    syz = arr[:, 4]
    szx = arr[:, 5]

    vm_sq = 0.5 * (
        (sxx - syy) ** 2
        + (syy - szz) ** 2
        + (szz - sxx) ** 2
        + 6.0 * (sxy ** 2 + syz ** 2 + szx ** 2)
    )
    return np.sqrt(np.maximum(0.0, vm_sq))


def compute_max_principal_stress(stress_nx6: np.ndarray) -> np.ndarray:
    """Compute vectorized Maximum Principal Stress from (N, 6) Cauchy components."""
    arr = _as_stress_nx6(stress_nx6)
    if arr.shape[0] == 0:
        return np.empty((0,), dtype=float)

    tensors = np.zeros((arr.shape[0], 3, 3), dtype=float)
    tensors[:, 0, 0] = arr[:, 0]
    tensors[:, 1, 1] = arr[:, 1]
    tensors[:, 2, 2] = arr[:, 2]
    tensors[:, 0, 1] = tensors[:, 1, 0] = arr[:, 3]
    tensors[:, 1, 2] = tensors[:, 2, 1] = arr[:, 4]
    tensors[:, 0, 2] = tensors[:, 2, 0] = arr[:, 5]
    eigvals = np.linalg.eigvalsh(tensors)
    return eigvals[:, -1]


def evaluate_yield_status(max_stress_mpa: float, yield_strength_mpa: float) -> str:
    """Return 'Pass', 'Fail', or 'N/A' comparing Max_Stress [MPa] to yield_strength [MPa]."""
    try:
        max_stress = float(max_stress_mpa)
        yield_strength = float(yield_strength_mpa)
    except (TypeError, ValueError):
        return "N/A"

    if not math.isfinite(max_stress) or not math.isfinite(yield_strength) or yield_strength <= 0.0:
        return "N/A"
    return "Pass" if max_stress < yield_strength else "Fail"


def compute_gauge_stress_metrics(
    stress_nx6: np.ndarray,
    base_disp_mm: float,
    input_amplitude_um: float,
    yield_strength_mpa: float,
) -> Dict[str, Any]:
    """Compute Stress_Gain [MPa/µm], Max_Stress [MPa], and Yield_Status for gauge nodes."""
    na_result = {
        "Stress_Gain [MPa/µm]": math.nan,
        "Max_Stress [MPa]": math.nan,
        "Yield_Status": "N/A",
    }

    arr = _as_stress_nx6(stress_nx6)
    if arr.shape[0] == 0:
        return na_result

    try:
        u_base_um = abs(float(base_disp_mm)) * 1000.0
        amp_um = abs(float(input_amplitude_um))
    except (TypeError, ValueError):
        return na_result

    if not math.isfinite(u_base_um) or not math.isfinite(amp_um) or u_base_um < 1e-12:
        return na_result

    vm = compute_von_mises(arr)
    if vm.size == 0 or not np.all(np.isfinite(vm)):
        return na_result

    stress_gain = float(np.mean(vm)) / u_base_um
    alpha = amp_um / u_base_um
    max_stress = alpha * float(np.max(vm))
    yield_status = evaluate_yield_status(max_stress, yield_strength_mpa)

    return {
        "Stress_Gain [MPa/µm]": stress_gain,
        "Max_Stress [MPa]": max_stress,
        "Yield_Status": yield_status,
    }


def extract_raw_base_disp_mm(
    mode_displacements,
    mode_index: int,
    base_set: str = "YMIN",
) -> float:
    """Return |mean(u_y)| in native solver units (mm) for ``mode_index`` on ``base_set``."""
    if not mode_displacements:
        return math.nan
    set_data = mode_displacements.get(int(mode_index)) or {}
    base_raw = set_data.get(base_set, [])
    if not base_raw:
        return math.nan
    y_vals = [float(v[1]) for v in base_raw if hasattr(v, "__getitem__") and len(v) >= 2]
    if not y_vals:
        return math.nan
    return abs(statistics.fmean(y_vals))


def build_summary_row(
    model_name,
    node_count,
    mode_frequencies,
    metrics,
    specimen_type: str = DEFAULT_SPECIMEN_TYPE,
    input_amplitude_um: float = 20.0,
    yield_strength_mpa: float = 300.0,
    mesh_inp_path: Optional[str] = None,
    frd_path: Optional[str] = None,
    raw_base_disp_mm: Optional[float] = None,
    mode_displacements=None,
):
    """Build one canonical summary row including modal displacement and gauge stress metrics."""
    mode_idx = int(metrics["mode_index"])
    ymin_val = _safe_float(metrics.get("ymin_mean"), math.nan)
    ymax_val = _safe_float(metrics.get("ymax_mean"), math.nan)
    base_disp_um = abs(ymin_val) if math.isfinite(ymin_val) else math.nan
    tip_disp_um = abs(ymax_val) if math.isfinite(ymax_val) else math.nan
    disp_ratio = _safe_float(metrics.get("gain_ratio"), math.nan)

    base_mm = (
        abs(float(raw_base_disp_mm))
        if raw_base_disp_mm is not None and math.isfinite(float(raw_base_disp_mm))
        else extract_raw_base_disp_mm(mode_displacements, mode_idx)
    )

    stress_metrics = {
        "Stress_Gain [MPa/µm]": math.nan,
        "Max_Stress [MPa]": math.nan,
        "Yield_Status": "N/A",
    }
    center_disp_z_um = math.nan

    if (
        mesh_inp_path
        and frd_path
        and os.path.isfile(mesh_inp_path)
        and os.path.isfile(frd_path)
    ):
        gauge_nodes = parse_inp_node_set(mesh_inp_path, set_name="GAUGE_VOL_NODES")
        if gauge_nodes and math.isfinite(base_mm) and (base_mm * 1000.0) >= 1e-12:
            stress_map = parse_frd_stress_for_mode(frd_path, mode_idx, node_ids=gauge_nodes)
            if stress_map:
                stress_arr = np.vstack(list(stress_map.values()))
                stress_metrics = compute_gauge_stress_metrics(
                    stress_nx6=stress_arr,
                    base_disp_mm=base_mm,
                    input_amplitude_um=input_amplitude_um,
                    yield_strength_mpa=yield_strength_mpa,
                )

            disp_map = parse_frd_displacements_for_mode(frd_path, mode_idx, node_ids=gauge_nodes)
            if disp_map:
                disp_arr = np.vstack(list(disp_map.values()))
                alpha = abs(float(input_amplitude_um)) / (base_mm * 1000.0)
                center_disp_z_um = alpha * float(np.mean(np.abs(disp_arr[:, 2]))) * 1000.0

    row = {
        "Model_name": model_name,
        "Number_of_nodes": int(node_count),
        "Mode_Index": mode_idx,
        "Frequency_Hz": _safe_float(mode_frequencies.get(mode_idx, math.nan), math.nan),
        "Base_Disp_µm": base_disp_um,
        "Tip_Disp_µm": tip_disp_um,
        "Displacement_Ratio": disp_ratio,
        "Center_Disp_Z_µm": center_disp_z_um,
        "Max_Stress [MPa]": stress_metrics["Max_Stress [MPa]"],
        "Stress_Gain [MPa/µm]": stress_metrics["Stress_Gain [MPa/µm]"],
        "Yield_Status": stress_metrics["Yield_Status"],
        "_Specimen_Type": specimen_type,
        "_Ranked_Metrics": metrics.get("_all_ranked_modes", []),
    }
    return row
