import math
import os
import re
import tempfile
from typing import Optional

import meshio
import numpy as np
import pyvista as pv

try:
    from scripts.ccx_results_parser import (
        compute_max_principal_stress,
        compute_von_mises,
        parse_frd_stress_for_mode,
        parse_mesh_node_sets,
    )
except ModuleNotFoundError:
    from ccx_results_parser import (
        compute_max_principal_stress,
        compute_von_mises,
        parse_frd_stress_for_mode,
        parse_mesh_node_sets,
    )


SCALAR_DISP_MAG = "Displacement Magnitude (U)"
SCALAR_DISP_Y = "Displacement Y (U2)"
SCALAR_VON_MISES = "Von Mises Stress"
SCALAR_MAX_PRINCIPAL = "Max Principal Stress"
STRESS_SCALARS = {SCALAR_VON_MISES, SCALAR_MAX_PRINCIPAL}
ALL_SCALARS = (
    SCALAR_DISP_MAG,
    SCALAR_DISP_Y,
    SCALAR_VON_MISES,
    SCALAR_MAX_PRINCIPAL,
)


_CACHE = {}

STATE_SEARCHING_MODE = "SEARCHING_MODE"
STATE_VALIDATING_BLOCK = "VALIDATING_BLOCK"
STATE_READING_DATA = "READING_DATA"

MODE_LINE_REGEX = re.compile(r"1PMODE\s+(-?\d+)")
FRD_VECTOR_REGEX = re.compile(r"[-+]?\d*\.?\d+[EeDd][-+]?\d{2,3}")
FRD_FLOAT_REGEX = re.compile(r"[-+]?\d*\.\d+(?:[EeDd][-+]?\d+)?")
FRD_NUMBER_REGEX = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[EeDd][-+]?\d+)?")


def _resolve_mesh_inp_path(project_dir, model_name):
    mesh_dir = os.path.join(project_dir or "", "03_Meshes_INP")
    model_name_str = str(model_name)
    primary = os.path.join(mesh_dir, f"{model_name_str}_mesh.inp")
    fallback = os.path.join(mesh_dir, f"{model_name_str}_mesh_fallback_o1.inp")
    has_primary = os.path.isfile(primary)
    has_fallback = os.path.isfile(fallback)
    if has_primary and has_fallback:
        try:
            if os.path.getmtime(fallback) > os.path.getmtime(primary):
                return fallback
        except OSError:
            pass
        return primary
    if has_primary:
        return primary
    if has_fallback:
        return fallback
    return primary


def _cache_key(project_dir, model_name):
    project_dir_abs = os.path.abspath(project_dir or "")
    model_name_str = str(model_name)
    inp_path = _resolve_mesh_inp_path(project_dir_abs, model_name_str)
    frd_path = os.path.join(project_dir_abs, "04_Results_CCX", f"{model_name_str}.frd")

    try:
        inp_mtime = os.path.getmtime(inp_path) if os.path.isfile(inp_path) else 0
    except OSError:
        inp_mtime = 0

    try:
        frd_mtime = os.path.getmtime(frd_path) if os.path.isfile(frd_path) else 0
    except OSError:
        frd_mtime = 0

    return (project_dir_abs, model_name_str, inp_path, inp_mtime, frd_mtime)


def _to_float(value):
    return float(str(value).replace("D", "E").replace("d", "E"))


def _extract_mode_from_line(line):
    match = MODE_LINE_REGEX.search(line)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _get_or_create_model_cache(project_dir, model_name):
    key = _cache_key(project_dir, model_name)
    entry = _CACHE.get(key)
    if entry is None:
        entry = {
            "base_dataset": None,
            "node_mapping": None,
            "modes_info": None,
            "frd_path": os.path.join(project_dir or "", "04_Results_CCX", f"{model_name}.frd"),
            "inp_path": _resolve_mesh_inp_path(project_dir or "", model_name),
        }
        _CACHE[key] = entry
    return entry


def _build_node_mapping(inp_path):
    """Read INP and map explicit node IDs to 0-based PyVista indices."""
    mapping = {}
    idx = 0
    in_node_block = False

    with open(inp_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("*"):
                in_node_block = stripped.upper().startswith("*NODE")
                continue

            if not in_node_block or not stripped:
                continue

            parts = stripped.split(",")
            if len(parts) < 3:
                continue

            try:
                nid = int(parts[0])
            except ValueError:
                continue

            mapping[nid] = idx
            idx += 1

    return mapping


def extract_node_sets(inp_path, target_sets=("YMIN", "YMAX")):
    """Return explicit node IDs from selected *NSET cards in an INP file."""
    targets = {str(name).strip().upper() for name in (target_sets or ()) if str(name).strip()}
    if not targets:
        return set()

    collected = set()
    active_capture = False

    with open(inp_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue

            if line.startswith("*"):
                upper = line.upper()
                active_capture = False
                if upper.startswith("*NSET"):
                    match = re.search(r"\bNSET\s*=\s*([^,\s]+)", upper)
                    # Only capture explicit IDs, not GENERATED ranges.
                    if match and "GENERATE" not in upper:
                        nset_name = match.group(1).strip().upper()
                        if nset_name in targets:
                            active_capture = True
                continue

            if not active_capture:
                continue

            for token in line.split(","):
                token = token.strip()
                if not token:
                    continue
                try:
                    collected.add(int(token))
                except ValueError:
                    continue

    return collected


def _read_base_dataset_from_inp(inp_path):
    """Load the mesh from INP through meshio and bridge it into PyVista."""
    mesh = meshio.read(inp_path)

    with tempfile.NamedTemporaryFile(suffix=".vtu", delete=False) as tmp:
        temp_vtu_path = tmp.name

    try:
        meshio.write(temp_vtu_path, mesh, file_format="vtu")
        dataset = pv.read(temp_vtu_path)
    finally:
        if os.path.exists(temp_vtu_path):
            try:
                os.remove(temp_vtu_path)
            except OSError:
                pass

    return dataset


def get_available_modes_and_frequencies(project_dir, model_name):
    """Return {mode_index: frequency_hz} parsed from a CalculiX .frd file."""
    cache_entry = _get_or_create_model_cache(project_dir, model_name)
    if cache_entry["modes_info"] is not None:
        return cache_entry["modes_info"]

    frd_path = cache_entry["frd_path"]
    if not os.path.isfile(frd_path):
        raise FileNotFoundError(f"Results file not found: {frd_path}")

    modes_info = {}
    state = STATE_SEARCHING_MODE
    pending_mode = None
    validating_window = 0

    with open(frd_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if state == STATE_SEARCHING_MODE:
                mode_index = _extract_mode_from_line(line)
                if mode_index is not None:
                    pending_mode = mode_index
                    state = STATE_VALIDATING_BLOCK
                    validating_window = 20
                continue

            if state == STATE_VALIDATING_BLOCK:
                if pending_mode is None:
                    state = STATE_SEARCHING_MODE
                    continue

                if validating_window <= 0:
                    state = STATE_SEARCHING_MODE
                    pending_mode = None
                    continue
                validating_window -= 1

                if not line.startswith("100C") and not line.startswith(" 100C") and not line.strip().startswith("100C"):
                    continue

                float_matches = FRD_FLOAT_REGEX.findall(line)
                if float_matches:
                    modes_info[pending_mode] = _to_float(float_matches[0])
                    state = STATE_SEARCHING_MODE
                    pending_mode = None
                    continue

                number_matches = FRD_NUMBER_REGEX.findall(line)
                if number_matches:
                    modes_info[pending_mode] = _to_float(number_matches[-1])
                    state = STATE_SEARCHING_MODE
                    pending_mode = None

    cache_entry["modes_info"] = modes_info
    return modes_info


def _load_frd_displacements(frd_path, node_mapping, target_mode_index):
    """Parse FRD displacement vectors for one mode using a strict state machine."""
    displacements = np.zeros((len(node_mapping), 3))
    parsed_count = 0
    target_mode_index = int(target_mode_index)

    state = STATE_SEARCHING_MODE
    current_mode = None
    block_is_target = False

    with open(frd_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            mode_index = _extract_mode_from_line(line)
            if mode_index is not None:
                current_mode = mode_index
                block_is_target = False
                state = STATE_VALIDATING_BLOCK
                continue

            if state == STATE_VALIDATING_BLOCK:
                if current_mode != target_mode_index:
                    continue

                if line.strip().startswith("-4") and ("DISP" in line or line.rstrip().endswith("U")):
                    block_is_target = True
                    state = STATE_READING_DATA
                continue

            if state == STATE_READING_DATA:
                if line.startswith(" -3"):
                    break

                if not line.startswith(" -1"):
                    continue

                try:
                    nid_str = line[3:13].strip()
                    if not nid_str:
                        raise ValueError("Missing node ID field")

                    nid = int(nid_str)
                    if nid not in node_mapping:
                        continue

                    values = FRD_VECTOR_REGEX.findall(line[13:])
                    if len(values) < 3:
                        raise ValueError(f"Expected 3 displacement components, found {len(values)}")

                    idx = node_mapping[nid]
                    displacements[idx] = [
                        _to_float(values[0]),
                        _to_float(values[1]),
                        _to_float(values[2]),
                    ]
                    parsed_count += 1
                except ValueError:
                    continue

    if parsed_count == 0:
        raise RuntimeError(f"Could not find or parse data for Mode {target_mode_index} in FRD file.")
    return displacements


def _load_or_build_base_mesh(project_dir, model_name):
    cache_entry = _get_or_create_model_cache(project_dir, model_name)

    if cache_entry["base_dataset"] is not None and cache_entry["node_mapping"] is not None:
        return cache_entry["base_dataset"], cache_entry["node_mapping"]

    inp_path = cache_entry["inp_path"]
    if not os.path.isfile(inp_path):
        raise FileNotFoundError(f"Mesh file not found: {inp_path}")

    dataset = _read_base_dataset_from_inp(inp_path)
    node_mapping = _build_node_mapping(inp_path)

    cache_entry["base_dataset"] = dataset
    cache_entry["node_mapping"] = node_mapping
    return dataset, node_mapping


def has_stress_data(mesh) -> bool:
    """Return True when ``mesh`` contains parsed nodal stress fields."""
    if mesh is None:
        return False
    if hasattr(mesh, "field_data") and "HasStressData" in mesh.field_data:
        try:
            return bool(int(mesh.field_data["HasStressData"][0]))
        except (TypeError, ValueError, IndexError):
            pass
    return hasattr(mesh, "point_data") and SCALAR_VON_MISES in mesh.point_data


def apply_amplitude_scaling(dataset, input_amplitude_um: float = 1.0) -> bool:
    """Scale displacement [µm] and stress [MPa] point-data fields onto ``dataset``."""
    if dataset is None:
        return False

    vector_name = getattr(dataset, "active_vectors_name", None)
    if not vector_name or vector_name not in dataset.point_data:
        return False

    vectors = np.asarray(dataset.point_data[vector_name], dtype=float)
    raw_base_disp_mm = 0.0
    if hasattr(dataset, "field_data") and "RawBaseDispMM" in dataset.field_data:
        try:
            raw_base_disp_mm = float(dataset.field_data["RawBaseDispMM"][0])
        except (TypeError, ValueError, IndexError):
            raw_base_disp_mm = 0.0

    try:
        amp_um = float(input_amplitude_um)
    except (TypeError, ValueError):
        amp_um = 0.0

    u_base_um = abs(raw_base_disp_mm) * 1000.0
    physically_scaled = (
        math.isfinite(u_base_um)
        and u_base_um >= 1e-12
        and math.isfinite(amp_um)
        and amp_um > 0.0
    )

    if physically_scaled:
        alpha = amp_um / u_base_um
        disp_scale = alpha * 1000.0
        dataset.point_data[SCALAR_DISP_MAG] = np.linalg.norm(vectors, axis=1) * disp_scale
        dataset.point_data[SCALAR_DISP_Y] = vectors[:, 1] * disp_scale
        if "_Raw_Von_Mises_MPa" in dataset.point_data:
            dataset.point_data[SCALAR_VON_MISES] = (
                np.asarray(dataset.point_data["_Raw_Von_Mises_MPa"], dtype=float) * alpha
            )
        if "_Raw_Max_Principal_MPa" in dataset.point_data:
            dataset.point_data[SCALAR_MAX_PRINCIPAL] = (
                np.asarray(dataset.point_data["_Raw_Max_Principal_MPa"], dtype=float) * alpha
            )
        dataset.field_data["IsPhysicallyScaled"] = [1]
    else:
        dataset.point_data[SCALAR_DISP_MAG] = np.linalg.norm(vectors, axis=1)
        dataset.point_data[SCALAR_DISP_Y] = vectors[:, 1].copy()
        if "_Raw_Von_Mises_MPa" in dataset.point_data:
            dataset.point_data[SCALAR_VON_MISES] = (
                np.asarray(dataset.point_data["_Raw_Von_Mises_MPa"], dtype=float).copy()
            )
        if "_Raw_Max_Principal_MPa" in dataset.point_data:
            dataset.point_data[SCALAR_MAX_PRINCIPAL] = (
                np.asarray(dataset.point_data["_Raw_Max_Principal_MPa"], dtype=float).copy()
            )
        dataset.field_data["IsPhysicallyScaled"] = [0]

    dataset.field_data["NominalAmplitudeUM"] = [amp_um]
    return physically_scaled


def load_base_result_mesh(project_dir, model_name, mode_index, input_amplitude_um: float = 1.0):
    cache_entry = _get_or_create_model_cache(project_dir, model_name)
    frd_path = cache_entry["frd_path"]
    if not os.path.isfile(frd_path):
        raise FileNotFoundError(f"Results file not found: {frd_path}")

    dataset, node_mapping = _load_or_build_base_mesh(project_dir, model_name)
    inp_path = cache_entry["inp_path"]

    boundary_node_ids = extract_node_sets(inp_path, target_sets=("YMIN", "YMAX"))
    boundary_mask = np.zeros(dataset.n_points, dtype=int)
    for node_id in boundary_node_ids:
        mapped_index = node_mapping.get(node_id)
        if mapped_index is None:
            continue
        if 0 <= mapped_index < dataset.n_points:
            boundary_mask[mapped_index] = 1

    if cache_entry["modes_info"] is None:
        cache_entry["modes_info"] = get_available_modes_and_frequencies(project_dir, model_name)
    vectors = _load_frd_displacements(frd_path, node_mapping, mode_index)

    vector_name = f"U_Mode_{mode_index}"
    dataset = dataset.copy(deep=True)
    dataset.point_data["Boundary_Nodes"] = boundary_mask
    dataset.point_data[vector_name] = vectors
    dataset.set_active_vectors(vector_name)

    max_disp = np.max(np.linalg.norm(vectors, axis=1))

    if max_disp > 1e-12:
        bounds = dataset.bounds
        diag = np.sqrt(
            (bounds[1] - bounds[0]) ** 2
            + (bounds[3] - bounds[2]) ** 2
            + (bounds[5] - bounds[4]) ** 2
        )
        auto_scale = (0.15 * diag) / max_disp
        dataset.field_data["AutoWarpFactor"] = [auto_scale]
    else:
        dataset.field_data["AutoWarpFactor"] = [1.0]

    raw_base_disp_mm = 0.0
    try:
        ymin_sets, _ = parse_mesh_node_sets(inp_path, set_names=("YMIN",))
        ymin_indices = [
            node_mapping[nid]
            for nid in ymin_sets.get("YMIN", set())
            if nid in node_mapping and 0 <= node_mapping[nid] < dataset.n_points
        ]
        if ymin_indices:
            raw_base_disp_mm = abs(float(np.mean(vectors[ymin_indices, 1])))
    except Exception:  # noqa: BLE001
        raw_base_disp_mm = 0.0
    dataset.field_data["RawBaseDispMM"] = [raw_base_disp_mm]

    stress_map = parse_frd_stress_for_mode(frd_path, int(mode_index))
    if stress_map:
        stress_arr = np.zeros((dataset.n_points, 6), dtype=float)
        for nid, tensor in stress_map.items():
            mapped_idx = node_mapping.get(nid)
            if mapped_idx is not None and 0 <= mapped_idx < dataset.n_points:
                stress_arr[mapped_idx] = tensor
        dataset.point_data["_Raw_Von_Mises_MPa"] = compute_von_mises(stress_arr)
        dataset.point_data["_Raw_Max_Principal_MPa"] = compute_max_principal_stress(stress_arr)
        dataset.field_data["HasStressData"] = [1]
    else:
        dataset.field_data["HasStressData"] = [0]

    apply_amplitude_scaling(dataset, input_amplitude_um=input_amplitude_um)

    return dataset, vector_name


def load_base_mesh_preview(project_dir, model_name, target_sets=("YMIN", "YMAX")):
    """Load base mesh and attach Boundary_Nodes mask without requiring FRD data."""
    cache_entry = _get_or_create_model_cache(project_dir, model_name)
    inp_path = cache_entry["inp_path"]
    if not os.path.isfile(inp_path):
        raise FileNotFoundError(f"Mesh file not found: {inp_path}")

    dataset, node_mapping = _load_or_build_base_mesh(project_dir, model_name)
    boundary_node_ids = extract_node_sets(inp_path, target_sets=target_sets)
    boundary_mask = np.zeros(dataset.n_points, dtype=int)
    for node_id in boundary_node_ids:
        mapped_index = node_mapping.get(node_id)
        if mapped_index is None:
            continue
        if 0 <= mapped_index < dataset.n_points:
            boundary_mask[mapped_index] = 1

    preview = dataset.copy(deep=True)
    preview.point_data["Boundary_Nodes"] = boundary_mask
    return preview


def get_scalar_display_meta(mesh, requested_scalar: Optional[str] = None) -> dict:
    """Resolve scalar name, unit-labeled colorbar title, colormap, and clim for ``mesh``."""
    requested = str(requested_scalar or SCALAR_DISP_MAG).strip() or SCALAR_DISP_MAG
    fallback_used = False

    if mesh is not None and hasattr(mesh, "point_data") and requested in mesh.point_data:
        resolved = requested
    elif mesh is not None and hasattr(mesh, "point_data") and SCALAR_DISP_MAG in mesh.point_data:
        fallback_used = requested != SCALAR_DISP_MAG
        resolved = SCALAR_DISP_MAG
    else:
        fallback_used = requested != "Displacement_Magnitude"
        resolved = "Displacement_Magnitude"

    is_scaled = True
    if mesh is not None and hasattr(mesh, "field_data") and "IsPhysicallyScaled" in mesh.field_data:
        try:
            is_scaled = bool(int(mesh.field_data["IsPhysicallyScaled"][0]))
        except (TypeError, ValueError, IndexError):
            is_scaled = True

    vals = (
        np.asarray(mesh.point_data[resolved], dtype=float)
        if mesh is not None and hasattr(mesh, "point_data") and resolved in mesh.point_data
        else np.array([0.0], dtype=float)
    )
    finite_vals = vals[np.isfinite(vals)]
    if finite_vals.size == 0:
        finite_vals = np.array([0.0], dtype=float)

    if resolved == SCALAR_DISP_Y:
        unit = "µm" if is_scaled else "raw mm"
        cmap = "coolwarm"
        max_abs = max(float(np.max(np.abs(finite_vals))), 1e-12)
        clim = [-max_abs, max_abs]
    elif resolved in STRESS_SCALARS:
        unit = "MPa" if is_scaled else "raw MPa"
        cmap = "turbo"
        vmin = float(np.min(finite_vals))
        vmax = float(np.max(finite_vals))
        clim = [vmin, vmax if (vmax - vmin) >= 1e-12 else vmin + 1e-12]
    else:
        unit = "µm" if is_scaled else "raw mm"
        cmap = "turbo"
        vmin = float(np.min(finite_vals))
        vmax = float(np.max(finite_vals))
        clim = [vmin, vmax if (vmax - vmin) >= 1e-12 else vmin + 1e-12]

    return {
        "scalar_name": resolved,
        "colorbar_title": f"{resolved} [{unit}]",
        "cmap": cmap,
        "clim": clim,
        "fallback_used": fallback_used,
        "is_physically_scaled": is_scaled,
    }


def warp_result_mesh(base_mesh, slider_value, scalar_name: Optional[str] = None):
    slider_pct = float(slider_value) / 100.0
    auto_scale = base_mesh.field_data.get("AutoWarpFactor", [1.0])[0]
    final_factor = slider_pct * auto_scale
    vector_name = base_mesh.active_vectors_name

    warped = base_mesh.warp_by_vector(vector_name, factor=final_factor)

    if SCALAR_DISP_MAG not in warped.point_data:
        warped.point_data[SCALAR_DISP_MAG] = np.linalg.norm(warped.point_data[vector_name], axis=1)
    warped.point_data["Displacement_Magnitude"] = np.asarray(
        warped.point_data[SCALAR_DISP_MAG], dtype=float
    )

    meta = get_scalar_display_meta(warped, scalar_name)
    return warped, meta["scalar_name"]


def sample_stress_along_line(
    grid,
    point_a,
    point_b,
    scalar_name: str = SCALAR_VON_MISES,
    resolution: int = 100,
):
    """Sample ``scalar_name`` along a 1D line from ``point_a`` to ``point_b`` on ``grid``."""
    if grid is None or not hasattr(grid, "point_data") or scalar_name not in grid.point_data:
        raise KeyError(f"Scalar field {scalar_name!r} is not present on the mesh.")

    p_a = np.asarray(point_a, dtype=float)
    p_b = np.asarray(point_b, dtype=float)
    line = pv.Line(p_a, p_b, resolution=int(resolution))
    distances_mm = np.linalg.norm(line.points - p_a, axis=1)

    sampled = line.sample(grid)
    values = np.asarray(sampled.point_data[scalar_name], dtype=float).copy()
    if "vtkValidPointMask" in sampled.point_data:
        valid_mask = np.asarray(sampled.point_data["vtkValidPointMask"])
        values[valid_mask == 0] = np.nan

    return distances_mm, values


_PLANE_CONFIGS = {
    "xoy": ((0.0, 0.0, 1.0), (0, 1), 2, "Z", "xOy"),
    "xoz": ((0.0, 1.0, 0.0), (0, 2), 1, "Y", "xOz"),
    "yoz": ((1.0, 0.0, 0.0), (1, 2), 0, "X", "yOz"),
}


def slice_stress_on_plane(
    grid,
    plane_type: str,
    origin_coord: float,
    scalar_name: str = SCALAR_VON_MISES,
) -> dict:
    """Slice ``grid`` with a Cartesian plane and return triangulated 2D contour data."""
    if grid is None or not hasattr(grid, "point_data") or scalar_name not in grid.point_data:
        raise KeyError(f"Scalar field {scalar_name!r} is not present on the mesh.")

    plane_key = str(plane_type or "").strip().split()[0].lower()
    if plane_key not in _PLANE_CONFIGS:
        raise ValueError(f"Unsupported plane_type: {plane_type!r}. Expected xOy, xOz, or yOz.")

    normal, (u_idx, v_idx), axis_idx, axis_name, plane_short = _PLANE_CONFIGS[plane_key]
    xmin, xmax, ymin, ymax, zmin, zmax = grid.bounds
    origin = [0.5 * (xmin + xmax), 0.5 * (ymin + ymax), 0.5 * (zmin + zmax)]
    origin[axis_idx] = float(origin_coord)

    sliced = grid.slice(normal=normal, origin=tuple(origin))
    if sliced.n_points == 0 or sliced.n_cells == 0:
        raise ValueError(
            f"Plane {plane_short} at {axis_name}={float(origin_coord):.3f} mm did not intersect the mesh."
        )

    tri_mesh = sliced.triangulate()
    triangles_list = []
    if hasattr(tri_mesh, "faces") and len(tri_mesh.faces) > 0:
        faces = np.asarray(tri_mesh.faces, dtype=int)
        pos = 0
        total = len(faces)
        while pos < total:
            cnt = int(faces[pos])
            if cnt == 3 and (pos + 3) < total:
                triangles_list.append(faces[pos + 1: pos + 4])
            elif cnt > 3 and (pos + cnt) < total:
                v0 = faces[pos + 1]
                for k in range(2, cnt):
                    triangles_list.append([v0, faces[pos + k], faces[pos + k + 1]])
            pos += cnt + 1

    if not triangles_list:
        raise ValueError("Cross-section slice produced no triangular cells.")

    pts = np.asarray(tri_mesh.points, dtype=float)
    return {
        "u": pts[:, u_idx].copy(),
        "v": pts[:, v_idx].copy(),
        "triangles": np.asarray(triangles_list, dtype=int),
        "scalars": np.asarray(tri_mesh.point_data[scalar_name], dtype=float).copy(),
        "plane_label": f"{plane_short} ({axis_name} = {float(origin_coord):.2f} mm)",
        "normal": normal,
        "origin": tuple(origin),
        "slice_mesh": tri_mesh,
    }


def clear_inspection_cache():
    global _CACHE
    _CACHE.clear()
