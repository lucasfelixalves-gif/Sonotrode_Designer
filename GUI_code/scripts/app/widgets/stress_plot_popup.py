import math
from typing import Optional

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.backends.backend_qtagg import NavigationToolbar2QT
from matplotlib.figure import Figure
from matplotlib.tri import Triangulation
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget


class StressPlotPopup(QWidget):
    """Independent floating Matplotlib window for static 1D path and 2D plane stress plots."""

    def __init__(
        self,
        *,
        mode: str,
        nominal_amplitude_um: float,
        yield_strength_mpa: float = 0.0,
        title: str = "Stress Plot",
        scalar_label: str = "Von Mises Stress",
        distances_mm: Optional[np.ndarray] = None,
        base_stress_mpa: Optional[np.ndarray] = None,
        slice_data: Optional[dict] = None,
        parent=None,
    ):
        super().__init__(parent, Qt.Window)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle(str(title or "Stress Plot"))
        self.resize(700, 520)

        self.mode = str(mode).strip().lower()
        if self.mode not in {"path", "plane"}:
            raise ValueError(f"Unsupported popup mode: {mode!r}. Expected 'path' or 'plane'.")

        try:
            nom = float(nominal_amplitude_um)
        except (TypeError, ValueError):
            nom = 1.0
        self._nominal_amplitude = nom if math.isfinite(nom) and nom > 0.0 else 1.0

        try:
            ys = float(yield_strength_mpa)
        except (TypeError, ValueError):
            ys = 0.0
        self._yield_strength = ys if math.isfinite(ys) and ys > 0.0 else 0.0

        self._scalar_label = str(scalar_label or "Von Mises Stress")
        self._colorbar = None
        self._current_peak_stress_mpa = math.nan

        if self.mode == "path":
            if distances_mm is None or base_stress_mpa is None:
                raise ValueError("Path mode requires 'distances_mm' and 'base_stress_mpa'.")
            self._distances_mm = np.asarray(distances_mm, dtype=float).copy()
            self._base_stress = np.asarray(base_stress_mpa, dtype=float).copy()
            self._triangulation = None
            self._plane_label = ""
        else:
            if not slice_data:
                raise ValueError("Plane mode requires 'slice_data'.")
            u = np.asarray(slice_data["u"], dtype=float).copy()
            v = np.asarray(slice_data["v"], dtype=float).copy()
            triangles = np.asarray(slice_data["triangles"], dtype=int).copy()
            self._base_stress = np.asarray(slice_data["scalars"], dtype=float).copy()
            self._triangulation = Triangulation(u, v, triangles)
            self._distances_mm = None
            self._plane_label = str(slice_data.get("plane_label", ""))

        self.figure = Figure(figsize=(6.4, 4.4), dpi=100)
        self.canvas = FigureCanvas(self.figure)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        self.ax = self.figure.add_subplot(111)

        max_amp = max(100, int(math.ceil(self._nominal_amplitude * 2.0)))
        init_amp = max(1, min(max_amp, int(round(self._nominal_amplitude))))

        self.amplitude_slider = QSlider(Qt.Horizontal, self)
        self.amplitude_slider.setRange(1, max_amp)
        self.amplitude_slider.setSingleStep(1)
        self.amplitude_slider.setValue(init_amp)
        self.amplitude_slider.valueChanged.connect(self._on_amplitude_changed)

        self.lbl_readout = QLabel(self)
        self.lbl_readout.setMinimumWidth(200)

        bottom_row = QHBoxLayout()
        bottom_row.addWidget(QLabel("Simulated Amplitude:", self))
        bottom_row.addWidget(self.amplitude_slider, stretch=1)
        bottom_row.addWidget(self.lbl_readout)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.canvas, stretch=1)
        layout.addLayout(bottom_row)

        self._render(float(init_amp))

    @property
    def current_peak_stress_mpa(self) -> float:
        return self._current_peak_stress_mpa

    def _on_amplitude_changed(self, value: int) -> None:
        self._render(float(value))

    def _render(self, amplitude_um: float) -> None:
        scale = float(amplitude_um) / self._nominal_amplitude
        scaled = self._base_stress * scale
        finite_vals = scaled[np.isfinite(scaled)]
        peak = float(np.max(finite_vals)) if finite_vals.size > 0 else math.nan
        self._current_peak_stress_mpa = peak

        if self._colorbar is not None:
            try:
                self._colorbar.remove()
            except Exception:  # noqa: BLE001
                pass
            self._colorbar = None

        self.ax.clear()

        if self.mode == "path":
            self.ax.plot(self._distances_mm, scaled, color="#1565C0", linewidth=2.0)
            self.ax.set_xlabel("Distance along path [mm]")
            self.ax.set_ylabel(f"{self._scalar_label} [MPa]")
            self.ax.grid(True, linestyle="--", alpha=0.4)
            self.ax.set_axis_on()

            if finite_vals.size > 0:
                valid_idx = int(np.nanargmax(scaled))
                peak_x = float(self._distances_mm[valid_idx])
                peak_y = float(scaled[valid_idx])
                self.ax.scatter([peak_x], [peak_y], color="#D32F2F", zorder=5, s=36)
                self.ax.annotate(
                    f"Max: {peak_y:.1f} MPa",
                    xy=(peak_x, peak_y),
                    xytext=(6, 6),
                    textcoords="offset points",
                    fontsize=9,
                    fontweight="bold",
                    bbox=dict(boxstyle="round,pad=0.25", fc="white", ec="#D32F2F", alpha=0.85),
                )

            if self._yield_strength > 0.0 and math.isfinite(peak) and peak >= 0.5 * self._yield_strength:
                self.ax.axhline(
                    self._yield_strength,
                    color="#C62828",
                    linestyle="--",
                    linewidth=1.5,
                    label=f"Yield: {self._yield_strength:.1f} MPa",
                )
                self.ax.legend(loc="best")
        else:
            if finite_vals.size > 0:
                vmin = float(np.min(finite_vals))
                vmax = float(np.max(finite_vals))
                if (vmax - vmin) > 1e-9:
                    mappable = self.ax.tricontourf(self._triangulation, scaled, levels=24, cmap="turbo")
                else:
                    mappable = self.ax.tripcolor(
                        self._triangulation,
                        scaled,
                        cmap="turbo",
                        shading="gouraud",
                        vmin=vmin - 1.0,
                        vmax=vmin + 1.0,
                    )
                self._colorbar = self.figure.colorbar(
                    mappable,
                    ax=self.ax,
                    label=f"{self._scalar_label} [MPa]",
                )
            if self._plane_label:
                self.ax.set_title(self._plane_label)
            self.ax.set_aspect("equal")
            self.ax.set_axis_off()

        if math.isfinite(peak):
            self.lbl_readout.setText(f"{amplitude_um:.1f} µm | Peak: {peak:.1f} MPa")
            if self._yield_strength > 0.0 and peak >= self._yield_strength:
                self.lbl_readout.setStyleSheet("color: #B71C1C; font-weight: bold;")
            else:
                self.lbl_readout.setStyleSheet("")
        else:
            self.lbl_readout.setText(f"{amplitude_um:.1f} µm | Peak: N/A")
            self.lbl_readout.setStyleSheet("")

        try:
            self.figure.tight_layout()
        except Exception:  # noqa: BLE001
            pass
        self.canvas.draw_idle()
