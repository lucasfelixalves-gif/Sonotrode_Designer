# Sonotrode Designer

A desktop CAE engineering domain for designing, meshing, solving, and inspecting ultrasonic sonotrodes and Very High Cycle Fatigue (VHCF) test specimens.

## Language

**Nominal Excitation Amplitude**:
The user-specified peak axial displacement in micrometers ($\mu\text{m}$) at the Base used to scale linear modal eigenvectors to physical displacements and stresses across Analytics and 3D Results.
_Avoid_: input amplitude, booster displacement, target amplitude

**Simulated Amplitude**:
The independent excitation amplitude in micrometers ($\mu\text{m}$) adjusted locally inside a floating stress plot window to rescale a static stress snapshot without altering project state.
_Avoid_: slider amplitude, local amplitude

**Deformation Scale**:
The dimensionless visual multiplier controlling exaggerated 3D mode-shape rendering in the viewport, decoupled from physical stress and displacement units.
_Avoid_: warp amplitude, displacement scale

**Gauge Volume**:
The axis-aligned 3D sub-region inside which modal stresses are harvested to compute Stress Gain and Max Stress while excluding grip, thread, and fillet singularities.
_Avoid_: gauge box, stress box, ROI

**Base**:
The booster-connection boundary located at the minimum longitudinal coordinate (`YMIN`) along the acoustic Y-axis.
_Avoid_: bottom face

**Tip**:
The free-end boundary located at the maximum longitudinal coordinate (`YMAX`) along the acoustic Y-axis.
_Avoid_: top face

**Stress Gain ($C_s$)**:
Spatial-mean raw Von Mises equivalent stress across the Gauge Volume divided by Base axial displacement ($\text{MPa}/\mu\text{m}$), representing an amplitude-independent geometric-material property of the mode shape.
_Avoid_: stress ratio, stress factor

**Displacement Ratio**:
The ratio of Tip-to-Base axial displacement magnitude ($|U_{y,\text{tip}}| / |U_{y,\text{base}}|$) for a selected mode.
_Avoid_: gain ratio, amplification factor

**Active Scalar Field**:
The point-data physical quantity currently mapped onto the 3D Results mesh: Displacement Magnitude (U), Displacement Y (U2), Von Mises Stress, or Max Principal Stress.
_Avoid_: active colormap, display field

**Stress Path**:
A static 1D stress profile sampled across the undeformed geometry between two user-picked surface points.
_Avoid_: line probe, 1D cut

**Cross-Section**:
A static 2D triangulated stress contour extracted by intersecting a Cartesian plane (`xOy`, `xOz`, or `yOz`) with the undeformed geometry.
_Avoid_: slice plane, 2D cut
