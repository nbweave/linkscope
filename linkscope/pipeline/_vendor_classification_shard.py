"""Derive focused native worker contracts from the bound canonical policy."""

from copy import deepcopy
from xml.etree import ElementTree


def schema(canonical, packet, identity):
    """Keep result policy intact while binding the accepted per-attempt envelope."""
    version = packet["contract"]["version"]
    if type(version) is not int or version not in {1, 2}:
        raise ValueError("Unsupported classification packet version")
    results = deepcopy(canonical["properties"]["results"])
    item = results["items"]
    if version == 2:
        if "network_refs" not in item["properties"]:
            raise ValueError("Missing canonical network reference schema")
        item["required"] = list(dict.fromkeys([*item["required"], "network_refs"]))
    else:
        item["properties"].pop("network_refs", None)
        item["required"] = [field for field in item["required"] if field != "network_refs"]
    donor_ids = [donor["donor_id"] for donor in packet["donors"]]
    if not donor_ids or len(donor_ids) != len(set(donor_ids)):
        raise ValueError("Empty or duplicate shard membership")
    results.update(minItems=len(donor_ids), maxItems=len(donor_ids))
    item["properties"]["donor_id"] = {"type": "string", "enum": donor_ids}
    properties = {
        "contract": {"type": "object", "additionalProperties": False,
                     "required": ["id", "version"],
                     "properties": {"id": {"const": "vendor-classification-shard"},
                                    "version": {"const": 1}}},
        **{field: {"const": identity[field]} for field in
           ("session_sha256", "job_id", "lease_id", "attempt", "packet_sha256")},
        "results": results,
    }
    return {"$schema": canonical["$schema"], "type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties,
            **({"$defs": deepcopy(canonical["$defs"])} if "$defs" in canonical else {})}


def prompt(canonical_bytes, *, response_path, packet_version, check_available=False):
    """Replace only whole-population task/bounds in a copy of the trusted policy."""
    document = ElementTree.fromstring(canonical_bytes)
    task, bounds = document.find("task"), document.find("bounds")
    if task is None or bounds is None or not bounds.text:
        raise ValueError("Missing canonical classification prompt sections")
    document.set("contract", "vendor-classification-shard")
    document.set("version", "1")
    document.set("response_version", "1")
    document.set("packet_version", str(packet_version))
    task.text = (
        "Read only the assigned packet and focused response schema. Write only " + response_path
        + ". Return one result for every assigned donor_id exactly once, in packet order. "
        "Echo contract, session_sha256, job_id, lease_id, attempt and packet_sha256 exactly "
        "from the schema's constants. The coordinator alone binds whole-population identity "
        "and assembles the final response after collection. Network witnesses are context, "
        "never additional output donors. Use local file tools only for the assigned inputs "
        "and response artifact; make no source calls and use no earlier-job evidence. "
        + ("You may run the supplied official read-only check command after writing the response. "
           "VALID_RESPONSE validates this contribution only; it cannot accept labels, complete a job "
           "or release worker capacity. Only the trusted coordinator executes started, ended and complete. "
           if check_available else "")
        + "Return the JSON object only."
    )
    bounds.text = ("Use exactly the assigned shard response schema fields."
                   + bounds.text.partition(".")[2])
    return ElementTree.tostring(document, encoding="utf-8", xml_declaration=True) + b"\n"
