"""Build the v2 firmware-upgrade job document from a v2 layout.

The layout (emb-interface-tcu-stack firmware-upgrade-layout-v2) lists the
vehicle's devices in update order, each with its variants and components, and
names where each component's version comes from. The job document
(firmware-upgrade-job-v2) carries the v2 manifest and, beside it, the TCU's
target in the old `boards` form, so a TCU on the old software still updates
itself to a version that reads the manifest (emb-fw-library LIB-OTA-005).

What a valid manifest is comes from emb-fw-library docs/updates/ota/SPEC.md
LIB-OTA-002 to 004 and emb/calibration/SPEC.md LIB-CAL-010.4. The schema files
check the shape; this module checks the rules a schema cannot express (unique
roles and variant names, one mandatory TCU) and fills in the versions.
"""
import json
import re
from pathlib import Path

LAYOUT_SCHEMA_VERSION = 2
JOB_SCHEMA_VERSION = 2
MANIFEST_SCHEMA_VERSION = 2
TCU_ROLE = "TCU"

_BYTE = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_DEV = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]?)"
# LIB-OTA-004: each field one CAN byte, no leading zeros; -devN with N 1 to 255.
COMPONENT_VERSION_RE = re.compile(rf"^{_BYTE}\.{_BYTE}\.{_BYTE}(?:-dev{_DEV})?$")
# The TCU reports its version in software, not as CAN bytes, and its development
# builds are numbered past 255 (TCUStack 2.25.0-dev294): its N is not bounded
# (emb-fw-library OI-OTA-46).
TCU_VERSION_RE = re.compile(rf"^{_BYTE}\.{_BYTE}\.{_BYTE}(?:-dev[1-9][0-9]*)?$")
NAME_RE = re.compile(r"^[A-Z][A-Z0-9-]*$")
SET_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*$")
SET_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.(\d+)$")
CRC_RE = re.compile(r"^0[xX]([0-9A-Fa-f]{8})$")
FIRMWARE_TYPES = ("app", "boot")
COMPONENT_TYPES = ("app", "boot", "cal")
UPDATE_POLICIES = ("update", "check-only")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _keys(obj: dict, allowed: set, required: set, where: str) -> None:
    unknown = sorted(set(obj) - allowed)
    _require(not unknown, f"{where}: unknown member(s) {', '.join(unknown)}")
    missing = sorted(required - set(obj))
    _require(not missing, f"{where}: missing {', '.join(missing)}")


def is_layout_v2(data: dict) -> bool:
    return data.get("schemaVersion") == LAYOUT_SCHEMA_VERSION


def load_layout(data: dict) -> dict:
    """Check a v2 layout and return it unchanged."""
    _keys(data, {"schemaVersion", "operation", "vehicleType", "devices"},
          {"schemaVersion", "operation", "vehicleType", "devices"}, "layout")
    _require(data["operation"] == "firmware-upgrade", "layout: operation must be firmware-upgrade")
    _require(isinstance(data["vehicleType"], str)
             and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", data["vehicleType"]) is not None,
             "layout: invalid vehicleType")
    devices = data["devices"]
    _require(isinstance(devices, list) and devices, "layout: devices must be a non-empty list")

    roles: set[str] = set()
    variant_owner: dict[str, str] = {}
    tcu_devices = []
    for index, device in enumerate(devices):
        where = f"layout device #{index}"
        _require(isinstance(device, dict), f"{where}: must be an object")
        _keys(device, {"role", "cardinality", "variants"}, {"role", "cardinality", "variants"}, where)
        role = device["role"]
        _require(isinstance(role, str) and NAME_RE.fullmatch(role) is not None, f"{where}: invalid role")
        where = f"layout role {role}"
        _require(role not in roles, f"{where}: appears twice")
        roles.add(role)

        card = device["cardinality"]
        _require(isinstance(card, dict), f"{where}: cardinality must be an object")
        _keys(card, {"min", "max"}, {"min", "max"}, f"{where} cardinality")
        _require((card["min"], card["max"]) in ((1, 1), (0, 1))
                 and all(type(card[k]) is int for k in ("min", "max")),
                 f"{where}: cardinality must be 1..1 or 0..1")
        if role == TCU_ROLE:
            tcu_devices.append(device)

        variants = device["variants"]
        _require(isinstance(variants, dict) and variants, f"{where}: needs at least one variant")
        for name, variant in variants.items():
            vwhere = f"{where} variant {name}"
            _require(NAME_RE.fullmatch(name) is not None, f"{vwhere}: invalid name")
            _require(name not in variant_owner,
                     f"{vwhere}: name already used under role {variant_owner.get(name)}")
            variant_owner[name] = role
            _require(isinstance(variant, dict), f"{vwhere}: must be an object")
            _keys(variant, {"updatePolicy", "components"}, {"updatePolicy", "components"}, vwhere)
            _require(variant["updatePolicy"] in UPDATE_POLICIES, f"{vwhere}: invalid updatePolicy")
            components = variant["components"]
            _require(isinstance(components, list) and components, f"{vwhere}: needs components")
            seen: list[str] = []
            for component in components:
                _require(isinstance(component, dict), f"{vwhere}: a component must be an object")
                ctype = component.get("type")
                _require(ctype in COMPONENT_TYPES, f"{vwhere}: unknown component type {ctype!r}")
                _require(ctype not in seen, f"{vwhere}: two {ctype} components")
                seen.append(ctype)
                if ctype == "cal":
                    _keys(component, {"type", "id", "source"}, {"type", "id", "source"}, f"{vwhere} cal")
                    _require(SET_ID_RE.fullmatch(str(component["id"])) is not None,
                             f"{vwhere}: invalid calibration ID {component['id']!r}")
                else:
                    _keys(component, {"type", "source"}, {"type", "source"}, f"{vwhere} {ctype}")
                _require(isinstance(component["source"], str) and component["source"].strip() != "",
                         f"{vwhere} {ctype}: source must be a non-empty string")
            _require("app" in seen, f"{vwhere}: needs an app component")

    _require(len(tcu_devices) == 1, "layout: exactly one device must have the TCU role")
    _require(tcu_devices[0]["cardinality"]["min"] == 1, "layout: the TCU must be mandatory")
    tcu_variants = list(tcu_devices[0]["variants"].values())
    _require(len(tcu_variants) == 1, "layout: the TCU must have exactly one variant")
    _require(all(c["type"] != "boot" for c in tcu_variants[0]["components"]),
             "layout: the TCU has no boot component")
    return data


def component_version(raw: str | None, *, where: str, tcu: bool = False) -> str:
    version = "" if raw is None else str(raw).strip()
    _require(version != "", f"Missing version for {where}")
    if version.lower().startswith("v"):
        version = version[1:]
    if tcu:
        _require(TCU_VERSION_RE.fullmatch(version) is not None,
                 f"Invalid version for {where}: {raw!r} (a.b.c or a.b.c-devN, each field 0-255)")
    else:
        _require(COMPONENT_VERSION_RE.fullmatch(version) is not None,
                 f"Invalid version for {where}: {raw!r} (a.b.c or a.b.c-devN, each field 0-255, N 1-255)")
    return version


def set_manifest_version(version: str, *, where: str) -> str:
    """A set version a.b.c.d as the manifest writes it (LIB-CAL-010.4)."""
    match = SET_VERSION_RE.fullmatch(str(version))
    _require(match is not None, f"{where}: set version {version!r} is not four numbers")
    a, b, c, d = (int(x) for x in match.groups())
    _require(all(0 <= f <= 255 for f in (a, b, c, d)),
             f"{where}: set version {version!r} has a field above 255")
    return f"{a}.{b}.{c}" if d == 0 else f"{a}.{b}.{c}-dev{d}"


def calibration_component(root: Path, *, source: str, set_id: str, where: str) -> dict:
    """The manifest's cal entry, read from <source>/sets/build/<id>.json."""
    path = root / source / "sets" / "build" / f"{set_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"{where}: cannot read calibration set {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where}: calibration set {path} is not JSON: {exc}") from exc
    _require(isinstance(data, dict), f"{where}: calibration set {path} must be an object")
    _require(data.get("part") == "build", f"{where}: {path} is not a Build set")
    identity = data.get("set") or {}
    _require(identity.get("id") == set_id,
             f"{where}: {path} names set {identity.get('id')!r}, not {set_id!r}")
    crc = CRC_RE.fullmatch(str(data.get("crc32", "")))
    _require(crc is not None, f"{where}: {path} has no valid crc32")
    return {
        "type": "cal",
        "part": "build",
        "id": set_id,
        "version": set_manifest_version(identity.get("version"), where=where),
        "crc": "0x" + crc.group(1).upper(),
    }


def build_job(
    layout: dict,
    *,
    release_version: str,
    versions: dict[str, dict[str, str]],
    root: Path,
) -> dict:
    """The job document for a checked layout. `versions` maps a source to its
    app and boot versions; `root` is where calibration submodules are checked out."""
    devices = []
    tcu_app = None
    for device in layout["devices"]:
        role = device["role"]
        variants = {}
        for name, variant in device["variants"].items():
            components = []
            for component in variant["components"]:
                ctype, source = component["type"], component["source"].strip()
                where = f"{role} variant {name} {ctype}"
                if ctype == "cal":
                    components.append(calibration_component(
                        root, source=source, set_id=component["id"], where=where))
                    continue
                _require(source in versions, f"{where}: unknown source {source!r}")
                version = component_version(versions[source].get(ctype),
                                            where=f"{where} from source {source!r}",
                                            tcu=role == TCU_ROLE)
                components.append({"type": ctype, "version": version})
                if role == TCU_ROLE and ctype == "app":
                    tcu_app = version
            variants[name] = {"updatePolicy": variant["updatePolicy"], "components": components}
        devices.append({
            "role": role,
            "cardinality": {"min": device["cardinality"]["min"], "max": device["cardinality"]["max"]},
            "variants": variants,
        })

    manifest_version = f"v{release_version}"
    manifest = {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "manifestVersion": manifest_version,
        "vehicleType": layout["vehicleType"],
        "devices": devices,
    }
    return {
        "operation": "firmware-upgrade",
        "schemaVersion": JOB_SCHEMA_VERSION,
        "manifestVersion": manifest_version,
        "vehicleType": layout["vehicleType"],
        # LIB-OTA-005.1: the TCU's target in the old form, for TCUs on the old software.
        "boards": {TCU_ROLE: {"app": tcu_app, "boot": None}},
        "manifest": manifest,
    }


def development_versions(job: dict) -> list[str]:
    """Every -devN in the job, as "<where> <version>"."""
    found = []
    if "-dev" in job["manifestVersion"].lower():
        found.append(f"manifestVersion {job['manifestVersion']}")
    for device in job["manifest"]["devices"]:
        for name, variant in device["variants"].items():
            for component in variant["components"]:
                if "-dev" in component["version"]:
                    found.append(f"{device['role']}.{name}.{component['type']} {component['version']}")
    return found
