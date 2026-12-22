import copy
from pathlib import Path

import yaml

from rackplan import build_plan

SPEC = yaml.safe_load((Path(__file__).parent / "two_rack_gpu_pod.yaml").read_text())


def errors(plan):
    return [i for i in plan.issues if i.level == "ERROR"]


def test_example_is_clean():
    plan = build_plan(SPEC)
    assert not errors(plan)
    # 8 GPU servers x 8 data + 2 storage x 2 data + 2 leaves x 16 uplinks + 13 mgmt links
    assert len([c for c in plan.cables if c.kind == "data"]) == 68
    assert len([c for c in plan.cables if c.kind == "uplink"]) == 32


def test_devices_stack_without_overlap():
    plan = build_plan(SPEC)
    r01 = sorted(plan.devices_in("R01"), key=lambda d: d.u_bottom)
    for a, b in zip(r01, r01[1:]):
        assert b.u_bottom == a.u_top + 1


def test_power_over_budget_is_an_error():
    spec = copy.deepcopy(SPEC)
    spec["racks"][0]["devices"] += [{"name": f"X{i}", "part": "GPU-SRV-8"} for i in range(2)]
    msgs = [i.message for i in errors(build_plan(spec))]
    assert any("over the planned" in m for m in msgs)


def test_rack_overflow_is_an_error():
    spec = copy.deepcopy(SPEC)
    spec["rack_defaults"]["power_budget_kw"] = 1000
    spec["racks"][0]["devices"] += [{"name": f"X{i}", "part": "GPU-SRV-8"} for i in range(6)]
    msgs = [i.message for i in errors(build_plan(spec))]
    assert any("rack is only 42U" in m for m in msgs)


def test_running_out_of_leaf_ports_is_an_error():
    spec = copy.deepcopy(SPEC)
    spec["rack_defaults"]["power_budget_kw"] = 1000
    spec["racks"][0]["devices"][:0] = [{"name": f"S{i}", "part": "CPU-SRV-1U"} for i in range(10)]
    msgs = [i.message for i in errors(build_plan(spec))]
    assert any("out of free 'downlink' ports" in m for m in msgs)


def test_unknown_part_is_reported():
    spec = copy.deepcopy(SPEC)
    spec["racks"][1]["devices"].append({"name": "R02-X", "part": "NOPE"})
    assert any("not in the catalog" in i.message for i in errors(build_plan(spec)))


def test_cross_rack_cables_are_longer():
    plan = build_plan(SPEC)
    devices = {d.name: d for d in plan.devices}
    for c in plan.cables:
        if c.kind == "uplink":
            same = devices[c.a_device].rack == devices[c.b_device].rack
            assert c.length_m >= (3 if same else 5)
