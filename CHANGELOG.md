# Change log

## 1.0.1

- Retry incomplete layouts automatically within **Detect + check** when the bed reference appears to group several motifs together.
- Use changes between patterned backgrounds to locate printed sections on panels such as Christmas designs.
- Defer outline checks on suspect two-row layouts. If the second reading fails, complete the original review before displaying the result.
- Keep the same review and export workflow. See the [Spanish Windows trial guide](docs/PRUEBA_1_0_1.md).

## 0.15.2

- Check repeated light printed dividers against the spacing inside the panel before accepting a cloth margin as the outer boundary.
- Flag cuts touching an ambiguous closing rule for review and identify the affected side.

## 0.15.1

- Cross-check the automatic grid against sparse observations of the fabric, retain shared section boundaries and report uncertain outer edges.
- Carry the measured panel orientation through preview, collision checks, SVG verification and Epilog vector outlines.

## 0.14.5

- Package the validated 0.14.4 detection, bed-reference and cut-review changes
  for testing on original Epilog camera images with 5-inch cuts.

## 0.14.4 - fabric detection (updated 2026-11-24)

- Match a darker exposure of the empty bed when its honeycomb still aligns
  across the frame. Show when the loaded reference has insufficient visual support.
- Correct small column drift on unruled motifs when a straight axis better
  covers the observed artwork. Label possible section crossings separately
  from crossings that exceed the uncertainty of the measured guide.
- Recover outer columns when each additional cell contains independently
  detected artwork. Keep existing centres. Use measured printed rules to
  resolve ambiguous layouts and systematically displaced colour anchors.
- Flag incomplete automatic layouts for review before confirmation.

- In the automatic colour partition, discard an estimated outer row when
  a closing rule leads into a uniform fabric margin across the printed width.
  Keep the existing coordinates of the retained rows. See the
  [comparison on the original images](docs/FABRIC_VALIDATION_0_14_4.md).

## 0.14.3 — fabric corpus verification (2026-11-23)

- Compare the touching-panel correction with the prior routes across 66
  inputs, including the exact customer performance photo and settings.
- Record per-image cut counts, grid dimensions, warnings and SVG geometry
  at 4 and 5 inches. See [the fabric audit](docs/FABRIC_VALIDATION_0_14_3.md).

## 0.14.2 — touching pastel panels (2026-11-23)

- Recover nearly straight printed sections from repeated changes across fabric
  strips when a grid is missing, uncertain, or merges distinct printed cells.
  Require agreement on both axes and two smoothing scales, with artwork inside
  the detected sections. Preserve the requested cut size and source coordinates.
- Flag an uncertain automatic grid next to the detection confirmation and point
  to **Adjust panel grid** for printed sections.

## 0.14.1 — local alignment and physical verification (2026-11-22)

- Make **4 Export to Epilog** the final workflow step and keep **Save SVG…** in
  the review panel. Validate the page size and orientation
  reported by the Windows driver before sending the vector preview. The
  36 × 24 inch preview matched all five reference squares and the 24 cuts of
  the customer grey panel in local Dashboard testing.

- Refine internal sections inferred from artwork spacing using sustained print
  transitions on both axes, multiple strips and two smoothing scales. Preserve
  shared corners, explicit guides, requested dimensions and unmeasured exteriors.
- Repeat the local section check on original pixels for large camera images.
  Retain a review note for section limits that remain estimates.
- Show figure and cell counts separately; an equal count no longer claims that
  zero cells need review. Identify automatically inferred grids as automatic.
- Add **Save alignment check…** for the selected machine and export unit. Save
  five reference squares, expected/measured coordinates and bilingual instructions
  without changing the current image or cuts.
- Verify the SVG's page, origin, formatted rectangle coordinates and all corners, including
  serialized position/size errors. Increase numeric precision to twelve decimal
  places. This verifies file geometry, not camera calibration or driver output.
- Physical machine alignment and the newly reported flower-photo failure remain
  unverified until the required measurements and original image are available.

## 0.13.4 — section boundaries, final-cut colours and Navigator (2026-11-16)

Public release containing the changes below. Earlier candidate entries preserve
the decisions made during development; the current colour/export contract is
defined by 0.13.4 and `docs/CUTTING_RULES.md`.

### Final correction — observed sections, real foreground and final-cut colours

- Refine automatic projected section boundaries on original pixels, preserving
  shared corners, individual centres and manual guide geometry.
- Bound frame grids by observed closing rules and perpendicular seam endings;
  unsupported cloth-margin extensions no longer create another printed row.
- Remove automatic SVG cuts for layout gaps. Re-read missing positions only
  when coherent foreground is supported by both image readings; retain genuine
  faint compositions without filling empty cloth.
- Use green for no measured section crossing, purple for a section crossing,
  and red for impossible geometry. Keep artwork/guide-confidence and overlap
  notes in details rather than colouring all cuts as review.
- Keep requested sizes, checked in-bed warning exports and off-bed omissions;
  diagnostic exportability now matches actual SVG inclusion.
- Document the previously supplied AMD A6 / 4 GB customer laptop and its
  historical 238.5-second run. Add 42 sequential measurements of frozen versions,
  including two-logical-CPU affinity and process memory peaks. Report mixed
  per-case performance and distinguish a proportional estimate from an actual
  measurement on the customer's laptop; see `docs/PERFORMANCE_0_13_4.md`.


### 0.13.3 — outer frame recovery (2026-11-16)

- Rename the local 0.13.0-rc3 candidate to 0.13.3; detection, geometry and
  export behaviour are unchanged. The original rc3 test evidence is retained.

- Recheck an unobserved outer division when adjacent measured seams contradict
  its old phase. The spacing prediction only opens a search window; two
  sustained dark-stroke readings must agree on the observed frame centre.
- Preserve the existing uncertainty floor, manual/projected guides and requested
  cut dimensions. Unconfirmed exterior estimates retain an explicit guide
  review reason instead of silently claiming a measured border.
- Add the received framed-animal photo, four-sided recovery and missing-frame
  controls, plus independent centre/corner and serialized SVG checks.

### 0.13.0-rc2 — observed divisions and review severity (2026-11-15)

- Distinguish observed divisions from spacing estimates at both outer edges.
  Preserve explicit review for unsupported or disputed guides rather than
  shrinking the first/last printed section to an inward guess.
- Reject the unsupported filter response at the rectified analysis boundary;
  the cloth/crop edge must not replace the actual printed bottom frame.
- Keep uncertain clipping and near-guide measurement uncertainty purple with
  an explanation; only resolved-outline clipping and crossings beyond measured
  uncertainty are red. Geometry and SVG inclusion are independent of severity.
- Add independently measured centre regressions, two reduced resolutions, a
  controlled crop-versus-print-frame test, and the previously omitted straight
  pastel control to independent boundary checks.
- Give the application an explicit candidate version and preserve the rejected
  rc1 snapshot; passing unit tests alone does not approve the photographic gate.

- Correct printed seam positions using the centre of the filtered transition,
  instead of one edge of its response plateau; preserve measured complete-row
  divisions when the photograph truncates the last row.
- Locate outer divisions from their adjacent measured seams so a repeated motif
  edge cannot shorten the first row at one analysis scale and create overlaps.

- Cuts extending outside the machine bed are removed from all views and SVG;
  refreshing or resizing does not recreate an omitted grid row.
- Separate conservative, uncertain artwork outlines from ink corroborated by
  the image readings. Uncertain background or faint detail needs purple review;
  even corroborated ink outside an unresolved outline is only possible clipping,
  shown in purple with its reason. Resolved-outline clipping remains red. Preserve
  source extents and accessories rather than shrinking boxes to hide warnings.
- Border measurement uncertainty is purple review while the rectangle remains
  inside its measured section. Only an actual crossing is a red panel conflict;
  no fixed 1.3 mm warning margin is added. The summary distinguishes section
  geometry from artwork review, and labels the combined queue "Review".
- Confirmed panel crossings, resolved-outline clipping and incomplete photos
  inside the bed remain checkable red warnings. Missing assignments and uncertain
  boundaries remain purple review. Checked cuts export after normal confirmation.
- Independent printed divisions now recover faint framed and pastel touching
  panels in a cloth-relative plane, requiring two-axis, two-scale agreement.
  Detached accessories belong to their section; faint ink receives a separate
  extent check. Connected illustrations spanning sections retain whole-image
  handling. Counts and physical cut sizes do not drive detection.
- Camera geometry retains measured individual cell polygons and centres through
  projection, scaling, trimming, display and cut placement. Automatic cuts keep
  the geometric section centre, independently of artwork bounds or cut size.
  Infeasible sizes remain red and exportable when checked; manual exclusions
  stay off. See `docs/CUTTING_RULES.md` for the agreed contract.
- Cropped photographs use measured internal divisions rather than distributing
  complete rows across the partial last row. Off-bed cuts remain omitted.
- Exported SVGs request a bed-size print page with no margins. Browser and
  printer settings must also preserve that page size, 100% scale and origin;
  the declaration alone does not guarantee physical alignment.
- New Navigator panel (bottom-right of the bed, like Illustrator): overview
  of the bed with the visible area in red — click or drag to move, double-click
  to zoom there — plus zoom slider, −/+ and Fit. Opens by itself when zooming in.
- Navigator updates follow scene/view changes rather than canvas repaints,
  preventing a continuous repaint loop while the floating overview is open.
- Geometry warnings retain their red status even when cuts also overlap.
- The cut preview includes all checked warning cuts, including overlap areas.
- Refine nearly axis-aligned artwork lattices against sustained visible print
  seams. This prevents motif-centre offsets from becoming incorrect panel
  boundaries; rotated, projective and manual guides retain their geometry.

## 2026-11-02 — Edge false positives, cut blocking by reason, faster analysis

- Drop a regular lattice band extrapolated off the photographed cloth, and
  off-grid edge slivers that cannot form a square cut, so a side margin of the
  laser bed is no longer detected as an extra column of panels.
- Separate impossible cuts from on-fabric warnings. A cut that is off the bed,
  on no fabric, from an incomplete photo or with no assigned panel is auto-
  excluded and never exported. A cut that only crosses its panel on real fabric
  is shown in red and left to the operator, who may still export it.
- Keep the bounded-resolution analysis that lets large customer photos process
  much faster without changing the detected geometry.
- Full regression suite passing (274 tests).

## 2026-10-25 — Guard cut regions and bound expensive image analysis

- Keep exact local panel divisions and refine supported visible seams without
  replacing individual cell sizes by their mean spacing.
- Attach convex cut regions to assigned cuts, retain them after manual movement
  and block boundary crossings in placement, review, verification and SVG export.
  Preserve requested dimensions and manual exclusions; restore automatic
  inclusion when a corrected size makes the cut feasible.
- Retain inputs up to a 2048-pixel maximum side; analyse larger inputs at 1536,
  preserving original coordinates, physical placement and source images. Bound
  local extent review, reuse contrast fields and aggregate component statistics.
- Remove only unsupported outer grid strips; preserve partial source content.
  Require local evidence for additions to empty printed cells and prevent a
  replacement partition from erasing a complete detected row under shadow.
- See the [implementation and validation report](docs/qa/customer-20261025/correccion.md)
  for tests, measured performance, corrected regressions and remaining limits.

## 2026-10-25 — Cut-boundary and performance diagnosis (documentation only)

- Audit the eight customer screenshots and reproduce cuts crossing their cell
  boundaries while remaining green and included in SVG output.
- Document local-boundary regularization, cut orientation, calibration limits,
  excluded lateral detections and measured processing costs.
- Record reproducible geometry probes, four clean control runs, profiles,
  resolution/thread comparisons and 35 passing existing tests.
- Require performance validation on representative customer hardware; this
  unusually powerful workstation is not an acceptance benchmark. Customer
  originals and diagnostic packages remain pending. No application fix is
  included. See the [diagnosis and evidence](docs/qa/customer-20261025/README.md).
- Record the proposed bounded-resolution analysis (initial maximum side 1280),
  local detail checks, shared preprocessing and mandatory region containment.
  Clarify that the diagnostic script is internal and requires no customer
  reinstall. This proposal remains unimplemented and unvalidated.

## 2026-10-14 — Whole-source grouping and sustained fabric recovery

- Infer composition geometry from stable whitespace at several grouping scales
  and foreground readings before assigning all source parts. Compare it even
  when the existing route has no grid or leaves extra fragments.
- Preserve corroborated ink components instead of treating unvalidated free
  boxes or flagged cross-cell boxes as authoritative compositions.
- Recover sustained colour divisions directly on the cloth when camera fitting
  fails. Keep detached faint details inside corroborated panels.
- Require agreement between two spatial illumination views, and normalize
  uniform dim exposure only in the analysis view.
- Distinguish detected artwork with cyan dashed bounds from solid physical cut
  outlines. Explain insufficient cut size without enlarging it automatically.
- Validate the five newly supplied originals and 20 image variations with
  independent group and neighbour witnesses; 34 targeted tests pass. Of 16
  previous image comparisons, 15 stay identical and one retains all 20 groups
  with small extent/phase refinements. See the new-source validation report.

## 2026-10-14 — Conditional comparison of primary marks and accessory clusters

- Compare a second composition level on unprinted automatic grids with repeated
  tall marks, clusters of small parts and wider gaps between complete groups.
- Infer primary spacing from height and distribution at multiple contrast
  readings; use separate lower-contrast parts for whole bounds and require
  preservation of every existing region before accepting the alternative.
- Require two supported illumination views to agree for shadow recovery; keep
  confirmed guides, incomplete observations and ambiguous fields protected.
- Add the compact number/object original, nine photographic variations,
  other group counts, independent flowers/butterflies and separation negatives.
- Validate only the agreed at-risk collections: 27 focused tests pass and all
  15 previous native-image results remain identical. No full-suite claim for
  this change; see the focused validation report.

## 2026-10-14 — Preserve complete compositions across detection routes

- Compare automatic geometry with complete luminance and colour evidence even
  when the provisional grid is full. A count of one decoration per cell cannot
  certify detached text or ingredients.
- Require every corroborated composition to retain its ink in a single output
  group before accepting replacement bounds. Keep uncertain shadows on the
  existing local analysis routes and preserve confirmed/printed guides.
- Reject automatic partitions that split independently supported groups;
  keep sparse layouts under review rather than creating missing cuts.
- Where all groups fit the chosen size, translate the whole automatic cut grid
  together to contain them. Keep size, row/column spacing, manual positions and
  bed limits unchanged; impossible containment still produces warnings.
- Add independent ownership, neighbour, boundary and alignment checks for the
  supplied cocktails and text/decoration sources across nine variants each.

## 2026-10-14 — Nested number and object groups

- Add a bounded recovery route for unresolved shared-background scenes: infer
  repeated primary anchors at multiple area and contrast scales, then assign
  small parts using a common composition geometry.
- Refine common spacing and phase from complete foreground groups, preserving
  broad digits and peripheral objects without independently shifting cuts.
- Require consistent independent illumination readings for shadow recovery and
  retain an explicit review warning when compensation is used.
- Add the supplied 20-composition source, nine photographic variations,
  independent number/object witnesses, different-count examples and negatives.

## 2026-10-14 — Detached letters and whole compositions

- Gather shared-background ink before assigning components to a corroborated
  lattice, preserving detached letters and accessories in their full bounds.
- Recover background evidence within visible fabric when the camera surround
  changes. For supported shadows, require two spatial illumination estimates to
  agree before using a normalized analysis view; source pixels remain unchanged.
- Fall back to local analysis for large connected fields and uncertain border
  fragments. Preserve drawings that span multiple cells.
- Do not invent missing cuts when competing layouts remain unresolved.
- Add all 24 independent alphabet letter/illustration witnesses across nine
  photographic variants, plus a catalogue coverage audit and ten new prompts.

## 2026-10-13 — Combined cut and output review

- Merge Review cuts and Check output into one review screen, with an output
  summary that updates after edits and exclusions.
- Keep preview, editing, export options and geometry checks in the same review.
  Export SVG opens the save dialog without an extra check step or repeat click.
- Retain detection confirmation, warning confirmation and hard export blocks.

## 2026-10-13 — Repeated accessory columns

- Corroborate sustained panel separators in colour and Lab across multiple
  scales before replacing a camera grid that subdivides each printed panel.
  Repeated animal/accessory columns no longer supply extra cuts in the new
  customer fixture: 12 complete compositions instead of 24 fragments.
- If illumination compensation loses the camera grid, check sustained separators
  in the original pixels before giving up on the panel geometry.
- Add nine reproducible image variations and independent animal/accessory
  witnesses, plus a UI check using the background analysis worker.

## 2026-10-12 — Composition grouping and non-exportable boundaries

- Recheck detached-accessory ownership even when a provisional camera grid is
  fully populated. The customer animal image now produces 12 groups (4×3),
  retaining both accessories per animal, instead of 18 split groups (6×3).
- Exclude cuts/artwork outside the bed and compositions incomplete in the source
  image. Preserve them for inspection, hide their unselected cut rectangles, and
  reject any attempt to export an enabled blocked cut. Resizing or moving a cut
  cannot override missing source pixels.
- Use projected cell corners when checking partial source panels, including
  cases where foreground extent analysis has insufficient evidence.

## 2026-10-12 — Reproducible collection diagnostics and responsive detection

- Run the main Detect action in a background worker with phase progress and
  cancellation; preserve the previous cuts on cancellation or failure.
- Integrate analysis progress and Cancel into the bottom status bar instead of
  a modal progress dialog, keeping the image unobscured.
- Record image/reference pixel fingerprints, effective settings, route, confirmed
  guides, runtime versions, result fingerprint and phase timings. Save a diagnostic
  ZIP with lossless source pixels and the matching reference when available.
- Compare two JSON reports or ZIP packages with `python -m
  app.compare_detection_reports first.zip second.zip`.
- Expose competing grid phases when the scores are close; clear this uncertainty
  when independent appearance evidence corroborates the selected geometry.
  Reuse image-only seam profiles within each comparison.
- Break down overlapping cuts, artwork size, bed limits, layout uncertainty,
  inferred positions and partial-image panels. Show estimated physical spacing.
- Flag very small extracted foreground on a textured cell for detail review;
  do not silently claim that a faint composition is complete.
- Add generated Alfabeto/Navidad inputs and tests. These do not replace the
  client's originals or establish a general accuracy rate. See
  `docs/qa/customer-improvements/README.md` for verification and known limits.

## 2026-09-23 — Keep grid recovery available and verify Windows setup

- Allow an image with zero detected figures to open grid adjustment, retry
  automatic geometry or enter rows and columns manually. Empty detection still
  cannot be confirmed for cutting.
- Retain empty-bed registration, fabric-boundary support and clear reporting
  when the reference cannot be applied to the current image.
- Verify dependency consistency, application imports and required assets during
  setup; reject overly long Windows installation paths with recovery instructions.
- Use Qt Essentials and tested dependency versions. Validate fresh installation
  and repeated setup with Windows Python 3.12.10, including the bundled reference
  and zero-detection recovery. All 205 tests pass in both environments.
- Publish update instructions and preserve regression evidence in Git while
  excluding it from the user-facing source ZIP. Dark backgrounds remain a known
  limitation; this release makes no claim that every collection is resolved.

See [update instructions](docs/ACTUALIZACION_2026-09-23.md) and
[release verification](docs/qa/release-20260923/README.md).

## 2026-09-23 — Corroborate groups with detached accessories

- Recheck disputed repeated-appearance proposals locally before treating nearby
  accessory components as independent cuts. Compare recovered ownership against
  all available appearance evidence, including the shared background when needed.
- Reject a probed partition that loses independently visible components even if
  its extracted centres are aligned. Reuse corroborated local results.
- Recover 12 groups in the supplied original instead of 20 misplaced regions;
  preserve all 36 animal/accessory witnesses at three resolutions.
- Preserve exact boxes, centres and review reasons in 29 controls, including the
  other nine images in the user's new batch. All 202 automated tests pass.
- Keep physical cut sizes and clipping warnings unchanged.

See [diagnosis, evidence and limits](docs/qa/accessory-groups/README.md).

## 2026-09-23 — Recover low-contrast artwork on shared backgrounds

- Compare broad, faint artwork with a spatially supported background colour and
  its measured variation. Corroborate the resulting alignment across scales and
  thresholds, then reanalyse original pixels with the same background evidence.
- Allow independently observed compositions to challenge a filled but provisional
  coarse grid. Preserve thin connected stems that local segmentation can discard.
- Recover 15 leaves in the supplied dark-on-dark original, at half and 1.5×
  resolution and with extra surround. Verify 45 source points per variant.
- Preserve exact boxes and centres in 19 prior collection controls. All 199
  automated tests pass. Preserve physical size and overlap warnings: the default
  5-inch cuts are too small for these leaves at the current image scale.

See [diagnosis, evidence and limits](docs/qa/dark-leaves/README.md).

## 2026-09-23 — Corroborate disputed grids before rejecting them

- Do not let sparse global fragments alone veto a strongly supported printed
  grid. Reuse the existing local analysis to check occupancy, alignment and
  distinct ownership, then resubmit its evidence to the common coordinator.
- Recover 24 motifs in the supplied mixed-background original, including
  half-resolution and added-surround probes. Preserve exact boxes and centres
  in all 18 controls from the preceding update. All 196 automated tests pass.
- Preserve protection against coarse grids that group distinct observations,
  artwork extent warnings and physical overlap checks.

See [diagnosis, evidence and limits](docs/qa/mixed-icons/README.md).

## 2026-09-23 — Coordinate artwork, grid and appearance evidence

- Preserve each proposal's artwork evidence and compare competing grids against
  independently supported compositions, including coverage outside a tentative grid.
- Add colour-seam proposals corroborated by local artwork, and bounded light and
  chromatic contrast alternatives for unresolved scenes. Recheck only missing zones
  when geometry agrees but provisional fabric support discards artwork.
- Recover 20 patchwork animals, 16 pastel animals, 15 space motifs and 12 grouped
  compositions in the supplied originals. Keep existing extent and collision checks.
- Pass 194 automated tests, including the previous shadow and spanning-artwork
  checks. Preserve exact candidate boxes and centres in the eleven previous
  collection controls and the original transport with irregular shadows.

See [verification and remaining limits](docs/qa/joint-coordinator/README.md) and
[ten fabric-image test prompts](docs/qa/joint-coordinator/10-pruebas-telas.md).

## 2026-09-22 — Recover geometry under irregular shadows

- Add bounded local-relative-contrast geometry proposals, independent of a valid
  bright-fabric mask. Require agreement across scales and thresholds, then segment
  and review complete compositions against original pixels.
- Preserve established composition grids and prevent a shadow-fragmented fabric
  mask from dropping independently supported cells. Reject coarse, poorly aligned
  proposals even without an alternative; honour rejection in fallback paths.
- Recover 24 compositions in the new shadowed transport original, its resized
  variants and twelve controlled shadow cases across three collections. Preserve
  all eleven previous collection counts. All 188 automated tests pass.
- Keep artwork-review warnings and physical collision checks. In the new synthetic
  scene mapped to 36×24 inches, 5-inch squares still overlap because row spacing
  is approximately 4.74 inches. Default cut dimensions remain unchanged.

See [implementation and verification](docs/qa/shadow-recovery/README.md).

## 2026-09-22 — Preserve independently stable artwork grids

- Reproduce the transport original's 24-regions-to-12-cuts failure. Add the affine
  artwork layout to grid selection before the camera fallback can replace it.
- Require geometry agreement across three foreground thresholds; retain image
  framing independence and tolerate extra permissive-pass fragments only when
  the same layout remains supported.
- Reject grids that group stable distinct centres and align them substantially
  worse. The transport original now yields 24 cuts in 6×4, including added-margin
  and half-resolution probes. At 5 inches, two artwork warnings remain and there
  are no overlaps.

See [confirmed cause and results](docs/qa/transport-shared/README.md).

## 2026-09-22 — Distinct artwork-review colours and grid diagnosis

- Reserve orange for overlapping cuts; use violet for artwork/layout review in
  both canvas and cut list, with a visible legend and shared colour priority.
- Verify the rendered states and 50 diagnostic/UI tests. Add ten controlled
  patterned-background cases and a reproducible isolated grid-ranking probe.
- Document competing decorative/artwork periodicities and generated-image test
  prompts. The customer's annotated screenshot is not used as detector input;
  its exact failing route remains unconfirmed. Detection selection is unchanged
  in this update.

See [colours and typology diagnosis](docs/qa/grid-typology/README.md).

## 2026-09-22 — Adaptive scene and cell analysis

- Analyse scene appearance and compare grid hypotheses using common evidence.
  Record per-cell background palettes, contrast, detail and illumination plans.
- Seed local segmentation inside its owning panel; retain revisable context and
  avoid treating local artwork as camera surround. Inspect the whole owning cell
  during extent review, including parts far beyond an incomplete detected box.
- Recover coherent horizontal shadow bands through a bounded alternative view;
  preserve original pixels, physical calibration and explicit review reasons.
- Keep the same user workflow and dependencies. All 176 tests pass. Eleven image
  cases and four shadow probes are recorded, including timing and process memory.
  Two very pale patchwork motifs remain unconfirmed; full silhouette accuracy is
  not established for every collection.

See [adaptive analysis results](docs/qa/adaptive-planning/README.md).

## 2026-09-21 — Shared composition rules and artwork extent review

- Apply the same grouping rules to every reliable panel grid; preserve unexplained
  outliers with review reasons instead of deleting them solely by grid position.
- Normalize analysis to the observed fabric and fit camera-grid spacing and origin
  from internal seams. Preserve source calibration and flag uncertain print extents.
- Use overlapping cell windows and mask-initialized GrabCut with revisable context,
  sampling background within the owning panel rather than neighbouring panels.
- Check original image evidence outside candidate boxes. Propagate uncertainty to
  cut colours, list/detail states, preflight and diagnostic JSON; flag inferred cells.
- Validation: 166 tests pass. All three frontal generated fixtures have 24 unique
  occupied cells. Full artwork segmentation still has omissions and background
  contamination; no claim of complete or universal detection accuracy.

See [implementation results and limits](docs/qa/global-rework/README.md).

## 2026-09-21 — Whole-image guidance and generated regression fixtures

- Extend a visual grid by an adjacent row/column only when multiple distinct
  motifs survive stricter foreground extraction; retain the existing lines.
- Reconcile cell crops with whole-image evidence to preserve narrow artwork
  spanning two cells, including confirmed-guide redetection. Require a stable
  region without proximity merging before combining the two local detections.
- Do not materialize covered cells as extra cuts through spanning artwork.
  Preserve explicit manual choices and retain clipping/assignment warnings.
- Add three unchanged AI-generated textile fixtures with saved prompts and
  documented expectations. They are development cases, not a production accuracy
  benchmark. Keep the existing OpenCV/NumPy dependencies.

See `docs/DETECTION_GUIDANCE_2026-09-21.md` for results and limitations.

Validation: all 158 tests passed, including eight new guidance/UI regressions.
The existing transport UI expectation now correctly requires 19 cuts rather
than 20. Manually inspected rendered UI results for all three generated inputs.

## 2026-09-20 — Grid validation and detection diagnostics

- Cross-check automatic panel proposals against artwork layouts supported by
  multiple segmentation thresholds. Reject a proposal when the alternative
  explains substantially more distinct drawings, including missing rows/columns.
- Run trusted-grid cleanup even when an empty-bed reference is missing or rejected.
  Merge nearby fragments while preserving separated artwork for review.
- Use a conservative visible boundary fallback for one light piece on a dark bed.
  Ambiguous boundaries, full-frame fabric and multiple pieces retain the previous
  path; the fallback does not invent rows in blank fabric margins.
- Show whether the last detection applied the empty-bed reference, and why it did
  not. Advanced settings can save a detection report before accepting any cuts.
  The report includes detector revision, settings, reference status, grid decisions,
  positions and clipping. Undo restores the matching report.
- Show duplicate, outside-grid, spanning-artwork and clipped-artwork warnings
  before confirmation. Include these warnings in counts and output preflight.
  Cut sizes, shared grid positions and checked-cut SVG export remain unchanged.

Validation: 150 automated tests passed (16 new), including existing original
camera fixtures plus controlled grid-alias,
border-artifact, ambiguous-fabric, clipping, report and undo regressions. The six
new customer screenshots are not unannotated source photographs; their exact
production results still need validation with the originals and saved reports.

## 2026-09-07 — Automatic fabric extent and grid cleanup

- Added an empty-bed camera reference for each machine in **Prepare image**.
- Grouped each machine's dimensions and empty-bed photograph in one visual profile.
- Included the supplied Epilog empty-bed image as the default reference for the
  Epilog Fusion Maker 36 profile.
- Detects the physical fabric by comparing colour and bed texture while tolerating
  small camera shifts and exposure changes.
- Extends reliable grid geometry to complete rows and columns inside the fabric,
  including an entirely undetected outer row or column.
- Preserves exact common grid centres through cut review, resizing, overlap checks,
  output verification, and SVG export.
- Creates missing grid cells as ordinary deletable squares without an additional
  user decision or review list.
- Removes bed artifacts outside independently established grids and combines nearby
  fragments assigned to the same cell.
- Keeps the previous detector when the empty-bed reference does not match the input.
- Retains automatic support for varied row and column counts, continuous fabric,
  visible printed panels, perspective, missing artwork, and spanning artwork.

Validation: 134 automated tests on Windows, including real supplied photographs and
controlled light, dark, multicolour, shifted, incomplete, and unrelated inputs.
