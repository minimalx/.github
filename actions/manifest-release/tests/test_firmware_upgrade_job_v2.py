"""The v2 firmware-upgrade job document (firmware_upgrade_job_v2.py).

Self-contained: the layout, the versions and the calibration set are written to
a scratch directory. Set TCU_CONTRACTS to a checkout of
minimalx/emb-interface-tcu-stack to also validate the output against the
published schemas.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ACTION = HERE.parent
sys.path.insert(0, str(ACTION))
import firmware_upgrade_job_v2 as job_v2  # noqa: E402

SCRIPT = ACTION / "generate_firmware_upgrade_manifest.py"


def _device(role, variants, minimum=1):
    return {"role": role, "cardinality": {"min": minimum, "max": 1}, "variants": variants}


def _variant(source, *, boot=True, policy="update", cal=None):
    components = [{"type": "app", "source": source}]
    if boot:
        components.append({"type": "boot", "source": source})
    if cal:
        components.append({"type": "cal", "id": cal, "source": "cal-epbcu"})
    return {"updatePolicy": policy, "components": components}


LAYOUT = {
    "schemaVersion": 2,
    "operation": "firmware-upgrade",
    "vehicleType": "P4-2.X",
    "devices": [
        _device("PMU", {"PMU": _variant("pmu")}),
        _device("BCU", {"BCU": _variant("body-control-unit")}),
        _device("EPB", {"EPB": _variant("epbcu", cal="EPB-P4-2")}, minimum=0),
        _device("ESC", {"VESC": _variant("mesc", boot=False, policy="check-only")}),
        _device("TCU", {"TCU": _variant("tcu-stack", boot=False)}),
    ],
}

VERSIONS = {
    "pmu": {"app": "1.0.0", "boot": "0.5.0"},
    "body-control-unit": {"app": "4.4.8", "boot": "2.2.11"},
    "epbcu": {"app": "0.2.1-dev22", "boot": "0.0.3"},
    "mesc": {"app": "6.5.0"},
    "tcu-stack": {"app": "2.11.0"},
}

SET = {
    "format": "emb-calibration-set-3",
    "module": "epbcu",
    "part": "build",
    "definition_version": 9,
    "set": {"id": "EPB-P4-2", "version": "0.1.9.1"},
    "values": {},
    "crc32": "0xeacba71f",
}


class JobV2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.write_set(SET)

    def tearDown(self):
        self._tmp.cleanup()

    def write_set(self, data, name="EPB-P4-2"):
        path = self.root / "cal-epbcu" / "sets" / "build" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def build(self, layout=None, versions=None, release="2.6.1-dev3"):
        layout = job_v2.load_layout(copy.deepcopy(layout or LAYOUT))
        return job_v2.build_job(layout, release_version=release,
                                versions=versions or VERSIONS, root=self.root)

    def test_the_job_carries_the_manifest_and_the_old_tcu_block(self):
        job = self.build()
        self.assertEqual(job["operation"], "firmware-upgrade")
        self.assertEqual(job["schemaVersion"], 2)
        self.assertEqual(job["manifestVersion"], "v2.6.1-dev3")
        self.assertEqual(job["boards"], {"TCU": {"app": "2.11.0", "boot": None}})
        manifest = job["manifest"]
        self.assertEqual(manifest["schemaVersion"], 2)
        self.assertEqual(manifest["manifestVersion"], "v2.6.1-dev3")
        self.assertEqual([d["role"] for d in manifest["devices"]],
                         ["PMU", "BCU", "EPB", "ESC", "TCU"])

    def test_versions_and_order_follow_the_layout(self):
        devices = {d["role"]: d for d in self.build()["manifest"]["devices"]}
        self.assertEqual(devices["BCU"]["variants"]["BCU"]["components"],
                         [{"type": "app", "version": "4.4.8"},
                          {"type": "boot", "version": "2.2.11"}])
        self.assertEqual(devices["EPB"]["cardinality"], {"min": 0, "max": 1})
        self.assertEqual(devices["ESC"]["variants"]["VESC"]["updatePolicy"], "check-only")

    def test_the_calibration_entry_comes_from_the_set_file(self):
        epb = next(d for d in self.build()["manifest"]["devices"] if d["role"] == "EPB")
        self.assertEqual(epb["variants"]["EPB"]["components"][2],
                         {"type": "cal", "part": "build", "id": "EPB-P4-2",
                          "version": "0.1.9-dev1", "crc": "0xEACBA71F"})

    def test_a_release_set_has_no_dev_suffix(self):
        self.write_set(dict(SET, set={"id": "EPB-P4-2", "version": "0.2.0.0"}))
        epb = next(d for d in self.build()["manifest"]["devices"] if d["role"] == "EPB")
        self.assertEqual(epb["variants"]["EPB"]["components"][2]["version"], "0.2.0")

    def test_a_set_that_is_not_the_named_build_set_is_refused(self):
        for bad in (dict(SET, part="territory"),
                    dict(SET, set={"id": "EPB-BENCH", "version": "0.1.9.1"}),
                    dict(SET, crc32="EACBA71F"),
                    dict(SET, set={"id": "EPB-P4-2", "version": "0.1.9"}),
                    dict(SET, set={"id": "EPB-P4-2", "version": "0.1.9.256"})):
            with self.subTest(bad=bad):
                self.write_set(bad)
                with self.assertRaises(ValueError):
                    self.build()

    def test_a_missing_set_file_is_refused(self):
        (self.root / "cal-epbcu" / "sets" / "build" / "EPB-P4-2.json").unlink()
        with self.assertRaisesRegex(ValueError, "cannot read calibration set"):
            self.build()

    def test_component_versions_must_fit_can_bytes(self):
        for bad in ("256.0.0", "1.0.0-dev0", "1.0.0-dev256", "1.0", "01.0.0", ""):
            with self.subTest(bad=bad):
                versions = dict(VERSIONS, pmu={"app": bad, "boot": "0.5.0"})
                with self.assertRaises(ValueError):
                    self.build(versions=versions)

    def test_only_the_tcu_development_build_may_pass_255(self):
        versions = dict(VERSIONS, **{"tcu-stack": {"app": "2.25.0-dev294"}})
        job = self.build(versions=versions)
        self.assertEqual(job["boards"]["TCU"]["app"], "2.25.0-dev294")
        for bad in ("2.25.0-dev0", "256.0.0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.build(versions=dict(VERSIONS, **{"tcu-stack": {"app": bad}}))
        with self.assertRaises(ValueError):
            self.build(versions=dict(VERSIONS, pmu={"app": "1.0.0-dev294", "boot": "0.5.0"}))

    def test_a_leading_v_is_dropped(self):
        versions = dict(VERSIONS, pmu={"app": "v1.0.0", "boot": "0.5.0"})
        pmu = self.build(versions=versions)["manifest"]["devices"][0]
        self.assertEqual(pmu["variants"]["PMU"]["components"][0]["version"], "1.0.0")

    def test_an_unknown_source_is_refused(self):
        versions = {k: v for k, v in VERSIONS.items() if k != "mesc"}
        with self.assertRaisesRegex(ValueError, "unknown source 'mesc'"):
            self.build(versions=versions)

    def test_layout_rules_a_schema_cannot_express(self):
        cases = {
            "role twice": lambda l: l["devices"].append(copy.deepcopy(l["devices"][0])),
            "variant name under two roles": lambda l: l["devices"][1]["variants"].update(
                {"PMU": _variant("pmu")}),
            "no TCU": lambda l: l["devices"].pop(),
            "optional TCU": lambda l: l["devices"][-1]["cardinality"].update(min=0),
            "TCU boot": lambda l: l["devices"][-1]["variants"]["TCU"]["components"].append(
                {"type": "boot", "source": "tcu-stack"}),
            "cardinality 0..0": lambda l: l["devices"][2]["cardinality"].update(max=0),
            "two cal": lambda l: l["devices"][2]["variants"]["EPB"]["components"].append(
                {"type": "cal", "id": "EPB-P4-2", "source": "cal-epbcu"}),
            "no app": lambda l: l["devices"][0]["variants"]["PMU"]["components"].pop(0),
            "unknown member": lambda l: l["devices"][0].update(note="x"),
            "unknown policy": lambda l: l["devices"][0]["variants"]["PMU"].update(
                updatePolicy="skip"),
            "lower-case set ID": lambda l: l["devices"][2]["variants"]["EPB"]["components"][2]
            .update(id="epb-p4-2"),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                layout = copy.deepcopy(LAYOUT)
                change(layout)
                with self.assertRaises(ValueError):
                    job_v2.load_layout(layout)

    def test_development_versions_are_listed(self):
        found = job_v2.development_versions(self.build())
        self.assertIn("manifestVersion v2.6.1-dev3", found)
        self.assertIn("EPB.EPB.app 0.2.1-dev22", found)
        self.assertIn("EPB.EPB.cal 0.1.9-dev1", found)
        self.assertEqual(len(found), 3)

    def test_an_upper_case_development_release_version_is_listed(self):
        job = self.build(versions=dict(VERSIONS, epbcu={"app": "0.2.1", "boot": "0.0.3"}),
                         release="2.6.1-DEV3")
        self.assertEqual(job_v2.development_versions(job),
                         ["manifestVersion v2.6.1-DEV3", "EPB.EPB.cal 0.1.9-dev1"])

    def run_script(self, channel, version="2.6.1"):
        (self.root / "layout.json").write_text(json.dumps(LAYOUT), encoding="utf-8")
        (self.root / "submodule_versions.txt").write_text(
            "".join(f"{s} {v.get('app')} {v.get('boot', '')}".rstrip() + "\n"
                    for s, v in VERSIONS.items()), encoding="utf-8")
        out = self.root / "job.json"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--layout-file", str(self.root / "layout.json"),
             "--version", version, "--output", str(out),
             "--submodules-file", str(self.root / "submodule_versions.txt"),
             "--channel", channel, "--root", str(self.root)],
            capture_output=True, text=True, check=False)
        return result, out

    def test_an_upper_case_development_release_writes_a_lower_case_version(self):
        # The v2 contract takes -dev only (local Sol review R1-01 of #28).
        result, out = self.run_script("development", "2.6.1-DEV3")
        self.assertEqual(result.returncode, 0, result.stderr)
        job = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(job["manifestVersion"], "v2.6.1-dev3")
        self.validate_against_contracts(job)

    def test_the_script_writes_a_v2_job_on_the_development_channel(self):
        result, out = self.run_script("development")
        self.assertEqual(result.returncode, 0, result.stderr)
        job = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(job["manifest"]["devices"][2]["role"], "EPB")
        self.validate_against_contracts(job)

    def test_the_release_channel_refuses_development_builds(self):
        result, _ = self.run_script("release")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("EPB.EPB.app 0.2.1-dev22", result.stderr)

    def validate_against_contracts(self, job):
        contracts = os.environ.get("TCU_CONTRACTS")
        if not contracts:
            return
        from jsonschema import Draft202012Validator, FormatChecker
        from referencing import Registry, Resource
        schemas = Path(contracts) / "schemas"
        resources = [(p.name, Resource.from_contents(json.loads(p.read_text())))
                     for p in schemas.glob("*.schema.json")]
        validator = Draft202012Validator(
            json.loads((schemas / "firmware-upgrade-job-v2.schema.json").read_text()),
            format_checker=FormatChecker(),
            registry=Registry().with_resources(resources))
        errors = [f"{list(e.absolute_path)}: {e.message}" for e in validator.iter_errors(job)]
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
