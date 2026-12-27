# Scene craft rules (distilled from public agent skills)

Sources: OpenEyesAI/claude-blender-skills (asset-brain-taste, asset-brain-detailing,
asset-brain-gauntlet — GPL-3.0), ChocZWoo/blender-scene-builder (MIT),
mlolson/blender-orchestrator AgentSkill. Numbers are the checkable ones from those skills.

## Planning (covers warehouse, interiors, any set)
- Occupant / use brief first: one line who uses the space and for what.
- Blockout order: shell (room / walls / floor) -> anchors (big fixed furniture) -> kit
  (rows, racks, pallets) -> set dressing (small props, clusters) -> lighting -> camera -> render.
- One focal point; 25-40% of the frame stays calm (floor, wall, sky); clutter lives in 2-4 clusters.
- Real-world scale for everything; nothing floats: every object rests on its support within 2 mm.
- Density: a 3 x 4 m room at 24-28 mm shows 60-150 distinct objects; under 40 reads empty.
  A large warehouse bay (40 x 30 m) should read in the hundreds of instances.
- Clusters: each used surface gets 3-7 items (odd), one tall + one medium + one low, footprints
  overlap slightly, turned 5-25 degrees off square; about 1 surface in 3 stays nearly clear.
- No twins side by side: vary scale 5-10%, turn and material.

## Warehouse specifics
- Racks in parallel rows with aisles >= 2.5 m between rows (forklift turning), rack end caps face
  the camera aisle. Pallets on the ground in a grid with 0.3-0.6 m gaps; loaded pallets stack 1-2 high.
- Break repetition: 2-3 different pallet loads, different box stacks, a few empty slots, a couple
  of strays (hand truck, loose boxes, drum, cones, safety sign).
- Grounding: pallets flat on floor, boxes inside pallet footprint, racks on floor.

## Camera
- Height 1.2-1.6 m for room/bay overview; intimate 0.9-1.2 m.
- Lens (36 mm sensor): overview 24-28 mm, tighter hero 35-50 mm, never below 18 mm.
- Look into a corner: 25-45 degrees off the main wall; two walls and floor in frame.
- Level verticals within 2 degrees; hero spans >= 1/3 of frame width.

## Lighting
- Night/interior: 6-9 sources; day: sun + sky + 0-2 practicals.
- Contrast key:fill day 2:1-3:1, cozy night 4:1-8:1; never flat 1:1; darkest big area stays
  above ~2% (sRGB 15-20/255).
- Temperature: warm lamp 2200-2700 K, neutral ceiling 3000-3500 K, monitor 6500 K,
  daylight 5000-5800 K, sky 7000-10000 K. One temperature dominates (~65/35 warm/cool at night).
- Haze volume scatter density 0.003-0.006 shows beams without fogging the frame.

## Gauntlet loop (how to iterate)
- Never grade your own build: an independent critic with fresh context judges each render against
  a losable bar; the builder fixes the SINGLE largest gap, keeps the best round, repeats.
- Critic compares against ordered priorities: 1) composition/silhouette/placement, 2) volume and
  depth (nothing flat, no z-fighting), 3) value/colour grouping, 4) materials and light, 5) detail.
- Report the remaining gap even when ok; "executed the script" is not "passes art review".
