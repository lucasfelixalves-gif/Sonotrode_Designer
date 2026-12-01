# Static Extraction for Floating Stress Plots

- **Status**: accepted

Probing 1D Stress Paths and 2D Cross-Sections extracts static NumPy snapshots once at definition time and passes them into independent floating `StressPlotPopup` windows (`Qt.Window`) with local Simulated Amplitude sliders, rather than binding live VTK 3D plane-dragging events to real-time Matplotlib redraws.

## Considered Options

- **Live-coupled 3D plane/line widget driving Matplotlib**: Redrawing Matplotlib `tricontourf` contours and re-sampling VTK `UnstructuredGrid` volumes on every mouse-move event freezes PySide6/VTK interaction on large tetrahedral meshes and couples multiple comparisons to a single active plane.
- **Static snapshot extraction into decoupled `StressPlotPopup` windows**: Sampling or slicing once on the undeformed base mesh produces lightweight NumPy arrays whose local Simulated Amplitude scaling is instantaneous (`canvas.draw_idle()`), lets engineers keep multiple paths and cross-sections open side-by-side for comparison, and guarantees zero mutation of `ProjectSession` or the Analytics table.

## Consequences

- Already-open floating popups intentionally retain their captured snapshot if the user switches modes, changes Active Scalar Field, or clears 3D probe overlays; they close only when dismissed by the user, on project reset/load, or on application exit.
