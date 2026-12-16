"""Revision-checked clamped2 library repairs shared by P&R and verification.

The named-port Verilog defines both clamp returns on VSSD and BDY2_B2B on
VSSIO. VSSD's missing GDS references reproduce the pre-081c794 Magic wrapper
(e8de007 naming correction). Isolated Pegasus comparisons of these repairs
match without virtual connections. Original installed collateral is read-only.
"""

import hashlib
import json
from pathlib import Path
import re
import struct

from .lvs_netlists import spice_subcircuits
from .lvs_translate import instance, logical_lines


PREFIX = "sky130_ef_io__"
POWER = PREFIX + "vccd_lvc_clamped2_pad"
GROUND = PREFIX + "vssd_lvc_clamped2_pad"
CDL_REVISIONS = {
    POWER: ("cc73f77ab4d6a1352bdcfad0f6923d360904fa6a7fc2e0d0811ad38303375051",
            "ec158b75210751931556b35f078bd2cc6e704512755692a3fcfbb3473e6512e3"),
    GROUND: ("3ff2c5c2be7716eec7c75a6a7122d3af26a41973d1f54ccd92404914a4da370f",
             "a024af6c76aa37a19a288164bae2eaa4530d4e53e6237b426b5bfbdc70c6133d"),
}
GDS_REVISIONS = {
    GROUND: ("70c3dda5433a5530cf1eb06d02b3c8878262ed25da8de9bb94bed2ad21abafc5",
             "8a6b89fbf431c8cba7ec99a4015eba7a573c4e6d83728a534fcdf7fa9755c935"),
    POWER: ("c5502b8725e54f49356591895ba315a48d4407e87f5262e39a19f1d98150559b",),
    PREFIX + "vssd_lvc_clamped_pad":
        ("866a467b175761def11a76237b0f5f6cc9351321d9196377b5317ab83d941cf5",),
    PREFIX + "lvc_vccd_overlay":
        ("2f2a54163ff0958ebd2213e8d0e69d2fb43daef6a57edb657f787abc1145125e",),
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def patch_clamped2_cdl(text):
    """Change only qualified wrapper calls; accept already-corrected views."""
    changes = []
    for name, revisions in CDL_REVISIONS.items():
        blocks = [b for b in spice_subcircuits(text) if b.name.casefold() == name]
        if not blocks:
            continue
        if len(blocks) != 1:
            raise ValueError(f"Duplicate clamped2 CDL definition: {name}")
        block = blocks[0]
        body = text[block.start:block.end]
        before = digest(body.encode())
        if before not in revisions:
            raise ValueError(f"Unqualified clamped2 CDL revision for {name}: {before}; revalidate collateral")
        already_fixed = before == revisions[1]
        bindings = {}
        if not already_fixed:
            call, = [line for line in logical_lines(body) if line[:1].lower() == "x"]
            positional, parameters = instance(call)
            kind = "power" if name == POWER else "ground"
            master = f"sky130_fd_io__top_{kind}_lvc_wpad"
            if parameters or positional[-1] != master or len(positional) != 24:
                raise ValueError(f"Unexpected clamped2 base-pad call: {name}")
            # Positions are guarded by the complete original subcircuit hash.
            updates = {3: ("BDY2_B2B", "VSSIO"), 11: ("SRC_BDY_LVC1", "VSSD")}
            if name == GROUND:
                updates.update({8: ("OGC_LVC", "VSSA"), 9: ("PADISOL", "PADISOL"),
                                10: ("PADISOR", "PADISOR")})
            for index, (port, value) in updates.items():
                bindings[port] = {"before": positional[index], "after": value}
                positional[index] = value
            revised, count = re.subn(r"^[ \t]*[Xx][^\n]*(?:\n[ \t]*\+[^\n]*)*",
                                      lambda _: " ".join(positional), body, flags=re.M)
            if count != 1 or digest(revised.encode()) != revisions[1]:
                raise ValueError(f"Clamped2 CDL correction differs from the qualified result: {name}")
            text = text[:block.start] + revised + text[block.end:]
        # Update the stale preamble comments as well as the electrical call.
        text = re.sub(r"(\* " + re.escape(name) + r"\n)\* [^\n]*\n\* [^\n]*\n",
                      r"\1* LV clamps connect VCCD to VSSD; back-to-back diodes connect VSSD to VSSIO.\n",
                      text)
        changes.append({"cell": name, "original_cell_sha256": before,
                        "corrected_cell_sha256": revisions[1], "already_corrected": already_fixed,
                        "pin_map_changes": bindings})
    return text, changes


def gds_records(data):
    offset = 0
    while offset < len(data):
        if len(data) - offset < 4:
            raise ValueError("Truncated GDS record header")
        length, kind, _ = struct.unpack_from(">HBB", data, offset)
        if length < 4 or length % 2 or offset + length > len(data):
            raise ValueError("Invalid/truncated GDS record")
        yield kind, data[offset:offset + length]
        offset += length


def gds_cells(data):
    cells, current, name = {}, None, None
    for kind, raw in gds_records(data):
        if kind == 5:
            if current is not None:
                raise ValueError("Nested GDS structure")
            current, name = [], None
        if current is not None:
            current.append(raw)
            if kind == 6:
                name = raw[4:].rstrip(b"\0").decode("ascii")
            if kind == 7:
                if name is None or name in cells:
                    raise ValueError(f"Missing/duplicate GDS structure name: {name}")
                cells[name] = b"".join(current)
                current = None
    if current is not None:
        raise ValueError("Unterminated GDS structure")
    return cells


def gds_cell_digest(data):
    # Ignore BGNSTR's timestamps, retaining every geometric/property record.
    return digest(b"".join(raw for kind, raw in gds_records(data) if kind != 5))


def gds_references(data):
    references, current, master = {}, None, None
    for kind, raw in gds_records(data):
        if kind == 10:
            current, master = [], None
        if current is not None:
            current.append(raw)
            if kind == 18:
                master = raw[4:].rstrip(b"\0").decode("ascii")
            if kind == 17:
                if master is None or master in references:
                    raise ValueError(f"Missing/duplicate overlay SREF: {master}")
                references[master] = b"".join(current)
                current = None
    if current is not None:
        raise ValueError("Unterminated GDS reference")
    return references


def patch_clamped2_gds(data):
    """Restore two original SREFs; preserve every other GDS record verbatim."""
    cells = gds_cells(data)
    if GROUND not in cells:
        return data, {"cell": GROUND, "status": "not imported"}
    signatures = {}
    for name, revisions in GDS_REVISIONS.items():
        if name not in cells:
            raise ValueError(f"Missing qualified overlay/template cell: {name}")
        signatures[name] = gds_cell_digest(cells[name])
        if signatures[name] not in revisions:
            raise ValueError(f"Unqualified clamped2 GDS revision for {name}: {signatures[name]}; revalidate collateral")
    fixed = signatures[GROUND] == GDS_REVISIONS[GROUND][1]
    templates = [(PREFIX + "vssd_lvc_clamped_pad", "sky130_fd_io__overlay_vssd_lvc"),
                 (POWER, PREFIX + "lvc_vccd_overlay")]
    if not fixed:
        if set(gds_references(cells[GROUND])) != {"sky130_fd_io__top_ground_lvc_wpad"}:
            raise ValueError("Unexpected original VSSD clamped2 references")
        additions = b"".join(gds_references(cells[cell])[master] for cell, master in templates)
        original = cells[GROUND]
        end = struct.pack(">HBB", 4, 7, 0)
        revised = original[:-len(end)] + additions + end
        if not original.endswith(end) or data.count(original) != 1:
            raise ValueError("VSSD clamped2 GDS structure is not unique/complete")
        if gds_cell_digest(revised) != GDS_REVISIONS[GROUND][1]:
            raise ValueError("VSSD clamped2 GDS correction differs from the qualified result")
        data = data.replace(original, revised, 1)
    return data, {"cell": GROUND, "already_corrected": fixed,
                  "qualified_input_cell_sha256": signatures,
                  "corrected_cell_sha256": GDS_REVISIONS[GROUND][1],
                  "restored_references": [{"template_cell": c, "master": m} for c, m in templates]}


def prepare_io_collateral(libraries, cache_dir):
    """Cache checked views and redirect every matching technology-library entry."""
    cache_dir = Path(cache_dir)
    manifest_path = cache_dir / "sky130.io-collateral.json"
    previous = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"files": []}
    originals = {entry["cached_path"]: entry for entry in previous["files"]}
    selected = {}
    for library in libraries or []:
        for field in ("spice_file", "gds_file"):
            value = getattr(library, field, None)
            if not value or Path(value).stem != "sky130_ef_io":
                continue
            path = Path(value).resolve()
            if str(path) in originals:
                entry = originals[str(path)]
                if digest(path.read_bytes()) != entry["cached_sha256"]:
                    raise ValueError(f"Cached IO collateral changed: {path}")
                path = Path(entry["original_path"])
            selected.setdefault((field, path), []).append(library)
    for field in ("spice_file", "gds_file"):
        if sum(key[0] == field for key in selected) > 1:
            raise ValueError(f"Multiple different EF IO {field} sources; resolve library overrides")
    files = []
    for (field, source), entries in selected.items():
        original = source.read_bytes()
        if field == "spice_file":
            revised, changes = patch_clamped2_cdl(original.decode())
            revised = revised.encode()
        else:
            revised, changes = patch_clamped2_gds(original)
        target = cache_dir / "io-collateral" / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_bytes() != revised:
            target.write_bytes(revised)
        for library in entries:
            setattr(library, field, str(target.resolve()))
        files.append({"field": field, "original_path": str(source), "original_sha256": digest(original),
                      "cached_path": str(target.resolve()), "cached_sha256": digest(revised), "changes": changes})
    manifest = {"version": 1, "repair": "clamped2 named-port CDL and historical VSSD overlay restoration",
                "physical_drc_pending": True, "files": files}
    cache_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest
