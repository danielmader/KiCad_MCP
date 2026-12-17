import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from kicad_mcp import sch_edit, sourcing  # noqa: E402
from kicad_mcp.parts.sites import lcsc  # noqa: E402
from paths import PCB, SCH, TEST_DIR  # noqa: E402


def _component(ref, value, footprint, lib_id="Device:C", properties=None):
    return {
        "reference": ref,
        "value": value,
        "footprint": footprint,
        "lib_id": lib_id,
        "properties": properties or {},
    }


def test_package_from_footprint():
    assert sourcing._package_from_footprint("Capacitor_SMD:C_0805_2012Metric") == "0805"
    assert sourcing._package_from_footprint("Resistor_SMD:R_1210_3225Metric") == "1210"
    assert sourcing._package_from_footprint("Package_TO_SOT_SMD:SOT-23-6") == "SOT-23-6"
    assert sourcing._package_from_footprint("Buzzer_Beeper:Buzzer_12x9.5RM7.6") == "12x9.5"
    assert sourcing._package_from_footprint("AIRGO:YK16S") == "14P"
    assert sourcing._package_from_footprint("Connector_JST:JST_XH_B2B-XH-A_1x02_P2.50mm_Vertical") == "JST XH 2.5mm"


def test_group_components():
    components = [
        _component("R1", "5.1k", "Resistor_SMD:R_0805_2012Metric"),
        _component("R2", "5.1k", "Resistor_SMD:R_0805_2012Metric"),
        _component(
            "U1",
            "ESP32-S3-WROOM-1U",
            "RF_Module:ESP32-S3-WROOM-1U",
            properties={"LCSC": "C3013946"},
        ),
    ]
    groups = sourcing._group_components(components)
    assert len(groups) == 2
    resistor = next(group for group in groups if group["refs"] == ["R1", "R2"])
    assert resistor["package"] == "0805"
    assert len(resistor["refs"]) == 2
    esp = next(group for group in groups if group["refs"] == ["U1"])
    assert esp["lcsc_code"] == "C3013946"


def test_query_for_group():
    assert (
        sourcing._query_for_group(
            {
                "lcsc_code": None,
                "mpn": None,
                "value": "5.1k",
                "package": "0805",
                "lib_ids": [],
            }
        )
        == "5.1k 0805"
    )
    assert (
        sourcing._query_for_group(
            {
                "lcsc_code": "C3013946",
                "mpn": None,
                "value": "ESP32-S3-WROOM-1U",
                "package": None,
                "lib_ids": [],
            }
        )
        == "C3013946"
    )
    assert (
        sourcing._query_for_group(
            {
                "lcsc_code": None,
                "mpn": "PS-5850A-6PL",
                "value": "POWER_SW",
                "package": "5.8x5.8 6P",
                "lib_ids": [],
            }
        )
        == "PS-5850A-6PL"
    )
    assert (
        sourcing._query_for_group(
            {
                "lcsc_code": None,
                "mpn": None,
                "value": "YK16S_L",
                "package": "14P",
                "lib_ids": [],
            }
        )
        == "YK16S"
    )


def test_select_candidate_statuses():
    group = {
        "refs": ["R1", "R2"],
        "lcsc_code": "C25804",
        "mpn": None,
        "package": "0805",
        "value": "5.1k",
        "footprint": "Resistor_SMD:R_0805_2012Metric",
    }
    candidates = [{"code": "C25804", "model": "0805W8F1001T5E", "stock": 100}]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert selected["code"] == "C25804"
    assert status == "orderable"

    candidates = [{"code": "C25804", "model": "0805W8F1001T5E", "stock": 1}]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert status == "low_stock"

    candidates = [{"code": "C25804", "model": "0805W8F1001T5E", "stock": 0}]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert status == "not_orderable"

    group = {
        "refs": ["U1"],
        "lcsc_code": None,
        "mpn": "ESP32-S3-WROOM-1U",
        "package": None,
        "value": "ESP32-S3-WROOM-1U",
        "footprint": "RF_Module:ESP32-S3-WROOM-1U",
    }
    candidates = [
        {"code": "C3013946", "model": "ESP32-S3-WROOM-1U-N16R8", "stock": 100}
    ]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert status == "orderable"

    candidates = [{"code": "C111916", "model": "AOZ1282CI", "stock": 100}]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert status == "needs_review"


def test_select_candidate_passive_generic():
    group = {
        "refs": ["R1"],
        "lcsc_code": None,
        "mpn": None,
        "package": "0805",
        "value": "5.1k",
        "footprint": "Resistor_SMD:R_0805_2012Metric",
    }
    candidates = [
        {
            "code": "C27834",
            "model": "0805W8F5101T5E",
            "stock": 100,
            "package": "0805",
            "description": "5.1kΩ ±1% 125mW 0805 Thick Film Resistor",
            "catalog": "Chip Resistor - Surface Mount",
        }
    ]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert selected["code"] == "C27834"
    assert status == "orderable"

    candidates = [
        {
            "code": "C17414",
            "model": "0805W8F1002T5E",
            "stock": 100,
            "package": "0805",
            "description": "10kΩ ±1% 125mW 0805 Thick Film Resistor",
            "catalog": "Chip Resistor - Surface Mount",
        }
    ]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert status == "needs_review"


def test_parametric_parsers():
    from kicad_mcp.parts import parametric

    assert parametric.component_kind("Resistor_SMD:R_0402_1005Metric") == "resistor"
    assert parametric.component_kind("Capacitor_SMD:C_1206_3216Metric") == "capacitor"
    assert parametric.component_kind("Inductor_SMD:L_0603_1608Metric") == "inductor"
    assert parametric.parse_value("27", "resistor") == 27.0
    assert parametric.parse_value("0.01", "resistor") == 0.01
    assert parametric.parse_value("5.1k", "resistor") == 5100.0
    assert abs(parametric.parse_value("100n", "capacitor") - 100e-9) < 1e-15
    assert abs(parametric.parse_value("4.7u", "capacitor") - 4.7e-6) < 1e-15
    assert parametric.parse_value("100", "capacitor") is None
    assert parametric.parse_quantities("5.1kΩ ±1% 125mW 0805 Resistor", "resistance") == [5100.0]
    assert parametric.parse_quantities("10mΩ ±1% 0.25W 1206 Resistor", "resistance") == [0.01]
    assert parametric.parse_tolerance("±1%") == 1.0
    assert parametric.parse_power("0.25W") == [0.25]
    assert parametric.parse_power("125mW") == [0.125]
    assert parametric.parse_voltage("50V") == [50.0]


def test_select_candidate_rejects_wrong_passive_candidates():
    resistor_27 = {
        "refs": ["R3"],
        "lcsc_code": None,
        "mpn": None,
        "package": "0402",
        "value": "27",
        "footprint": "Resistor_SMD:R_0402_1005Metric",
    }
    cap = {
        "code": "C1525",
        "model": "CL05B104KO5NNNC",
        "stock": 10000,
        "package": "0402",
        "description": "100nF ±10% 16V 0402 Ceramic Capacitor",
        "catalog": "Ceramic Capacitors",
    }
    selected, status, note = sourcing._select_candidate([cap], resistor_27)
    assert selected is None
    assert status == "needs_review"
    assert "category_mismatch" in note or "resistance" in note

    shunt = {
        "refs": ["R7"],
        "lcsc_code": None,
        "mpn": None,
        "package": "1206",
        "value": "0.01",
        "footprint": "Resistor_SMD:R_1206_3216Metric",
    }
    wrong_cap = {
        "code": "C15008",
        "model": "CL31A107MQHNNNE",
        "stock": 900000,
        "package": "1206",
        "description": "100uF ±20% 25V 1206 Ceramic Capacitor",
        "catalog": "Ceramic Capacitors",
    }
    selected, status, _ = sourcing._select_candidate([wrong_cap], shunt)
    assert selected is None and status == "needs_review"

    good_shunt = {
        "code": "C999999",
        "model": "1206W4F100JT5E",
        "stock": 5000,
        "package": "1206",
        "description": "10mΩ ±1% 0.25W 1206 Thick Film Resistor",
        "catalog": "Chip Resistor - Surface Mount",
    }
    selected, status, _ = sourcing._select_candidate([wrong_cap, good_shunt], shunt)
    assert selected["code"] == "C999999"
    assert status == "orderable"

    # 27 ohm must not match a 5.1k resistor of the same package.
    wrong_resistor = {
        "code": "C27834",
        "model": "0805W8F5101T5E",
        "stock": 100,
        "package": "0402",
        "description": "5.1kΩ ±1% 62.5mW 0402 Thick Film Resistor",
        "catalog": "Chip Resistor - Surface Mount",
    }
    selected, status, _ = sourcing._select_candidate([wrong_resistor], resistor_27)
    assert selected is None and status == "needs_review"


def test_generic_non_passive_never_selects_candidate():
    fuse = {
        "refs": ["F1"],
        "lcsc_code": None,
        "mpn": None,
        "package": None,
        "value": "5A",
        "footprint": "Fuse:Fuse_2410_6125Metric",
    }
    esd = {
        "code": "C7519",
        "model": "USBLC6-2SC6",
        "stock": 100,
        "description": "ESD Suppressor",
    }
    selected, status, _ = sourcing._select_candidate([esd], fuse)
    assert selected is None
    assert status == "needs_review"

    switch = {
        "refs": ["SW3"],
        "lcsc_code": None,
        "mpn": None,
        "package": "5.8x5.8 6P",
        "value": "POWER",
        "footprint": "Drone:SW_Slide_MSK12C02",
    }
    ldo = {"code": "C2862740", "model": "TPS7A2033PDBVR", "stock": 1000}
    selected, status, _ = sourcing._select_candidate([ldo], switch)
    assert selected is None and status == "needs_review"


def test_value_like_schematic_values_are_not_mpns():
    for value in ("0.47u", "24n", "2.7n", "1.5p", "22p", "8.2n", "2.2n", "4.7p", "560k", "40MHz", "16MHz", "600R", "5A"):
        assert sourcing._value_as_mpn(value) is None, value
    # Real part numbers must still be detected as MPN candidates.
    for value in ("TPS63802DLAR", "ESP32-S3FH4R2", "INA181A3IDBVR", "BLM18KG601SN1D"):
        assert sourcing._value_as_mpn(value) == value, value
    components = [
        _component("C1", "0.47u", "Capacitor_SMD:C_0402_1005Metric"),
        _component("L2", "0.47u", "Inductor_SMD:L_0603_1608Metric"),
        _component("C22", "22p", "Capacitor_SMD:C_0402_1005Metric"),
        _component("Y1", "40MHz", "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm"),
        _component("FB1", "600R", "Inductor_SMD:L_0603_1608Metric"),
    ]
    groups = sourcing._group_components(components)
    assert all(group["mpn"] is None for group in groups)


def test_ferrite_bead_impedance_matching():
    group = {
        "refs": ["FB1"],
        "lcsc_code": None,
        "mpn": None,
        "package": "0603",
        "value": "600R",
        "footprint": "Inductor_SMD:L_0603_1608Metric",
    }
    wrong = {
        "code": "C14709",
        "model": "BLM18PG121SN1D",
        "stock": 100,
        "package": "0603",
        "description": "120Ω ±25% 0603 Ferrite Bead",
        "catalog": "Ferrite Beads",
    }
    good = {
        "code": "C85833",
        "model": "BLM18KG601SN1D",
        "stock": 100,
        "package": "0603",
        "description": "600Ω ±25% 0603 Ferrite Bead",
        "catalog": "Ferrite Beads",
    }
    selected, status, _ = sourcing._select_candidate([wrong, good], group)
    assert selected["code"] == "C85833"
    assert status == "orderable"
    selected, status, _ = sourcing._select_candidate([wrong], group)
    assert selected is None and status == "needs_review"


def test_candidate_checks_include_reason_codes():
    group = {
        "refs": ["R3"],
        "lcsc_code": None,
        "mpn": None,
        "package": "0402",
        "value": "27",
        "footprint": "Resistor_SMD:R_0402_1005Metric",
    }
    candidates = [
        {
            "code": "C1525",
            "model": "CL05B104KO5NNNC",
            "description": "100nF 0402 Ceramic Capacitor",
            "catalog": "Ceramic Capacitors",
        },
        {
            "code": "C25879",
            "model": "0402WGF5101TCE",
            "description": "5.1kΩ 0402 Thick Film Resistor",
            "catalog": "Chip Resistor - Surface Mount",
        },
    ]
    checks = sourcing._candidate_checks(candidates, group)
    assert [check["ok"] for check in checks] == [False, False]
    assert checks[0]["reason"] == "category_mismatch"
    assert checks[1]["reason"] == "resistance_mismatch"


def test_verify_detail_rejects_wrong_parameters(monkeypatch):
    group = {
        "refs": ["R7"],
        "lcsc_code": None,
        "mpn": None,
        "package": "1206",
        "value": "0.01",
        "footprint": "Resistor_SMD:R_1206_3216Metric",
    }
    candidate = {"code": "C999999", "model": "1206W4F100JT5E", "stock": 1000}
    bad_detail = {
        "code": "C999999",
        "model": "1206W4F100JT5E",
        "stock": 1000,
        "package": "1206",
        "description": "100uF 25V 1206 Ceramic Capacitor",
        "catalog_path": ["Passive Components", "Ceramic Capacitors"],
        "parameters": [{"name": "Capacitance", "value": "100uF"}],
    }
    sourcing._DETAIL_CACHE.clear()
    monkeypatch.setattr(lcsc, "product", lambda session, code: bad_detail)
    checked, info = sourcing._verify_detail(object(), candidate, group)
    assert checked is None
    assert info["status"] == "rejected"
    assert info["reason"] in ("category_mismatch", "resistance_unknown", "resistance_mismatch")

    good_detail = {
        "code": "C999999",
        "model": "1206W4F100JT5E",
        "stock": 1000,
        "package": "1206",
        "description": "10mΩ ±1% 0.25W 1206 Thick Film Resistor",
        "catalog_path": ["Passive Components", "Chip Resistor - Surface Mount"],
        "parameters": [{"name": "Resistance", "value": "10mΩ"}],
    }
    sourcing._DETAIL_CACHE.clear()
    monkeypatch.setattr(lcsc, "product", lambda session, code: good_detail)
    checked, info = sourcing._verify_detail(object(), candidate, group)
    assert checked is not None
    assert info["status"] == "verified"


def test_select_candidate_non_passive_generic_needs_review():
    group = {
        "refs": ["J1"],
        "lcsc_code": None,
        "mpn": None,
        "package": "USB-C",
        "value": "USB-C",
        "footprint": "Connector_USB:USB_C_Receptacle_G-Switch_GT-USB-7010ASV",
    }
    candidates = [
        {
            "code": "C165948",
            "model": "TYPE-C-31-M-12",
            "stock": 100,
            "package": "SMD",
            "description": "USB-C Receptacle Connector 16 Position",
            "catalog": "USB Connectors",
        }
    ]
    selected, status, _ = sourcing._select_candidate(candidates, group)
    assert status == "needs_review"


def test_manual_selected_codes_override_group(monkeypatch):
    items = [
        {
            "refs": ["R1", "R2"],
            "qty": 2,
            "status": "needs_review",
            "selected": None,
            "note": "no match",
            "moq": None,
            "order_qty": 2,
            "subtotal": None,
            "currency": None,
        }
    ]
    counts = {
        "orderable": 0,
        "needs_review": 1,
        "low_stock": 0,
        "not_found": 0,
        "not_orderable": 0,
    }
    detail = {
        "code": "C25804",
        "model": "0805W8F1001T5E",
        "brand": "UNI-ROYAL",
        "stock": 5000,
        "min_qty": 10,
        "price_tiers": [{"min_qty": 1, "price": 0.01}],
    }
    monkeypatch.setattr(lcsc, "product", lambda session, code: detail)
    sourcing._DETAIL_CACHE.clear()
    unused = sourcing._apply_selected_codes(
        items,
        counts,
        {"R1": "C25804", "R2": "C25804", "R9": "C99999"},
        session=object(),
    )
    assert unused == ["R9"]
    assert items[0]["selected"]["code"] == "C25804"
    assert items[0]["status"] == "orderable"
    assert items[0]["order_qty"] == 10
    assert counts["orderable"] == 1 and counts["needs_review"] == 0

    import pytest

    with pytest.raises(ValueError, match="conflicting_selected_codes"):
        sourcing._apply_selected_codes(
            items,
            counts,
            {"R1": "C25804", "R2": "C27834"},
            session=object(),
        )


def test_sch_set_properties_roundtrip():
    target = TEST_DIR / "sourcing-properties.kicad_sch"
    shutil.copy2(SCH, target)
    _, components = sourcing._read_components(target)
    ref = components[0]["reference"]
    result = sch_edit.sch_set_properties(
        target,
        [{"ref": ref, "properties": {"LCSC": "C25804", "MPN": "TEST-MPN"}}],
        backup=False,
    )
    assert result["updated"] == 1
    _, updated = sourcing._read_components(target)
    component = next(item for item in updated if item["reference"] == ref)
    assert component["properties"]["LCSC"] == "C25804"
    assert component["properties"]["MPN"] == "TEST-MPN"


def test_apply_lcsc_bom_to_schematic():
    target = TEST_DIR / "sourcing-bom.kicad_sch"
    shutil.copy2(SCH, target)
    _, components = sourcing._read_components(target)
    ref = components[0]["reference"]
    bom = TEST_DIR / "sourcing-bom.csv"
    bom.write_text(
        "Designator,LCSC Part #,MPN,Manufacturer\n"
        f"{ref},C25804,0805W8F1001T5E,UNI-ROYAL\n",
        encoding="utf-8",
    )
    result = sourcing.apply_lcsc_bom_to_schematic(target, bom, backup=False)
    assert result["updated"] == 1
    _, updated = sourcing._read_components(target)
    component = next(item for item in updated if item["reference"] == ref)
    assert component["properties"]["LCSC"] == "C25804"
    assert component["properties"]["MPN"] == "0805W8F1001T5E"
    assert component["properties"]["Manufacturer"] == "UNI-ROYAL"


def test_read_pcb_components():
    target = TEST_DIR / "sourcing-pcb.kicad_pcb"
    shutil.copy2(PCB, target)
    _, components = sourcing._read_pcb_components(target)
    assert components
    assert all("properties" in component for component in components)
    assert all(not component["reference"].startswith("H") for component in components)


def test_apply_lcsc_bom_to_pcb():
    target = TEST_DIR / "sourcing-bom-pcb.kicad_pcb"
    shutil.copy2(PCB, target)
    _, components = sourcing._read_pcb_components(target)
    ref = components[0]["reference"]
    bom = TEST_DIR / "sourcing-bom-pcb.csv"
    bom.write_text(
        "Designator,LCSC Part #,MPN,Manufacturer\n"
        f"{ref},C25804,0805W8F1001T5E,UNI-ROYAL\n",
        encoding="utf-8",
    )
    result = sourcing.apply_lcsc_bom_to_pcb(target, bom, backup=False)
    assert result["updated"] == 1
    _, updated = sourcing._read_pcb_components(target)
    component = next(item for item in updated if item["reference"] == ref)
    assert component["properties"]["LCSC"] == "C25804"
    assert component["properties"]["MPN"] == "0805W8F1001T5E"
    assert component["properties"]["Manufacturer"] == "UNI-ROYAL"
    # Sourcing metadata must not be printed on the board silkscreen.
    text = target.read_text(encoding="utf-8")
    start = text.index('(property "LCSC"')
    assert "(hide yes)" in text[start : start + 400]


class _FakeResponse:
    status_code = 200

    def json(self):
        return {
            "code": 200,
            "result": {
                "totalRow": 1,
                "dataList": [
                    {
                        "productCode": "C5248536",
                        "productModel": "AP63203QWU-7",
                        "brandNameEn": "DIODES",
                        "encapStandard": "TSOT-23-6",
                        "stockNumber": 0,
                        "productPriceList": [],
                    }
                ],
            },
        }


class _FakeSession:
    def get(self, *args, **kwargs):
        return _FakeResponse()


def test_lcsc_alternatives_parse():
    result = lcsc.alternatives(_FakeSession(), "C780769", limit=5)
    assert result["product_code"] == "C780769"
    assert result["total"] == 1
    assert result["items"][0]["code"] == "C5248536"
    assert result["items"][0]["model"] == "AP63203QWU-7"
    assert result["items"][0]["stock"] == 0
