# rackplan

Turns a small cluster spec (YAML) into deployment-ready outputs:

- **Rack elevations**: `elevations.html` (see `example_elevations.html`), an SVG drawing of every rack with U positions, power and space used
- **Bill of materials**: equipment and cables by part number and length (`bom.csv`)
- **Cable map**: every cable with both ends, port, type and length (`cable_map.csv`)
- **Rack placement**: device, rack and U range (`rack_placement.csv`)
- **Checks**: errors and warnings, before anything gets installed (`checks.csv`)
- Everything in one workbook: `rack_plan.xlsx`

## Run

```
pip install -r requirements.txt
pip install pytest
python rackplan.py two_rack_gpu_pod.yaml -o output
python -m pytest -q
```

The command exits with status 1 if any check fails, so it can run in CI on every change to the spec.

## The spec

- `catalog`: each part's height in U, power draw and ports by type (data, uplink, downlink, mgmt...)
- `racks`: devices listed bottom to top; U positions are assigned automatically (or set with `u:`)
- `network`: connection rules: servers to the leaf in their rack, leaf uplinks spread across spines, every
  management port to the rack's management switch
- `cabling`: rack spacing, in-rack run, slack and the standard cable lengths you stock

## Checks

| Check | Level |
|---|---|
| Device extends past the top of the rack | ERROR |
| Two devices overlap | ERROR |
| Rack power over the planned budget (budget x derate) | ERROR |
| Rack power within 10% of the plan | WARN |
| A switch runs out of ports for the cables the rules need | ERROR |
| All downlink/access ports used, no spares | WARN |
| Part not in the catalog | ERROR |
| Cable run longer than any stocked length | ERROR |
| Rack more than 90% full | WARN |

## Example result

Two racks, 8 GPU servers, 2 storage servers, 2 leaves, 1 spine: 17 devices, 113 cables (68 data, 32 uplinks,
13 management), 28.6 kW and 28.8 kW against a 32 kW plan per rack, no errors.

## Next steps

- Redundant power (A/B feeds) per PDU, not just per rack
- Cable color and label generation for the install team
- Read the spec from a DCIM export instead of hand-written YAML
- Diff two plan versions so reviewers see exactly what changed
