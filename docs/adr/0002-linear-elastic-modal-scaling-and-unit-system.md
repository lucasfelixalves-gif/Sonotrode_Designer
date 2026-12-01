# Linear Elastic Modal Scaling and Unit System

- **Status**: accepted

CalculiX `*FREQUENCY` runs in a consistent N–mm–tonne unit system (`mm` geometry, `E` in `MPa`, `rho` in `tonne/mm³`), producing raw mass-normalized eigenvectors in `mm` (displacements) and `MPa` (stresses). Physical amplitudes are recovered linearly via $\alpha = A_{\text{input, }\mu\text{m}} / (|U_{\text{base, mm}}| \times 1000.0)$, while visual 3D mesh warping remains governed solely by the independent dimensionless `AutoWarpFactor` and `Deformation Scale` slider.

## Considered Options

- **Coupling 3D visual deformation directly to physical $\mu\text{m}$ displacements**: Ultrasonic VHCF displacements are tens of micrometers on geometries tens of millimeters long, making true 1:1 deformation invisible in 3D and coupling camera framing to excitation amplitude.
- **Separate physical linear-elastic scaling ($\alpha$) from visual `AutoWarpFactor`**: Physical quantities (`µm` displacements, `MPa` stresses, `Stress Gain`) remain mathematically exact and consistent across Analytics and 3D Results, while visual mode-shape exaggeration stays invariant (~15% bounding-box diagonal) across excitation amplitudes.

## Consequences

- If Base axial displacement is effectively zero ($< 10^{-12}\ \mu\text{m}$), physical scaling falls back explicitly to unscaled raw solver units (`raw mm` / `raw MPa`) instead of dividing by zero, and the 3D colorbar unit label reflects the fallback.
