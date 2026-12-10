# Changelog

## [v1.0.2] - 2026-12-10 - Supplant timeline order, Mac paths

- Supplant moves new joints and constraints between sub-components to their earliest
  timeline position (they were left at the end).
- Mac: Supplant and Proliferate panels load their pages through a properly formed file URL
  (the Mac plug-in folder, "Application Support", contains a space), and the Supplant page
  path matches the folder's case. Help text names Cmd alongside Ctrl.

## [v1.0.1] - 2026-12-08 - Petrify keeps colors, can clear the design

- Petrify 2.1.0: new **Keep colors** option (on by default). Each face of the petrified body
  takes the appearance of the part face it came from, including face colors from imported
  STEP models. Faces with no source part (filled cavities, envelope fill) show the color
  covering the most area. Assembly mode only.
- Petrify 2.2.0: new **Delete source bodies and clear timeline** option (off by default,
  remembered once ticked). After petrifying, the design becomes the petrified body alone in
  the root component, with source components, joints, sketches and construction geometry
  deleted and the timeline cleared to one Base Feature. Assembly mode only.
- Proliferate (Duplicate With Constraints): a varied reference can now be on the source
  component itself, so a copy can be placed against the original, e.g. back to back.
- Proliferate (Duplicate With Constraints): copies can attach to earlier copies (pick on an
  earlier copy's preview). Picking goes copy by copy, each finished copy is previewed straight
  away so the next one can attach to it, and Preview/Create only rebuild what changed.
- Proliferate (Duplicate With Constraints): a copy Fusion can't solve is reported as a problem
  and picking stops, instead of the copy being placed somewhere wrong. If another constraint set
  in the design is already in conflict (which blocks new ones too), the message names it.
- Supplant finds joints and constraints on sub-components inside the original, and accepts
  picks on the replacement's sub-components.
- Supplant: clear a single pick or all picks, and closing the panel without executing removes
  the preview and puts the replacement back where it was.

## [v1.0.0] - 2026-12-03 - First release

- Athanor bundles four tools taken from ConFusion v4.3.2: Petrify (2.0.1), Say Mass,
  Supplant and Proliferate, including Duplicate With Constraints, Select similar and
  single undo steps.
