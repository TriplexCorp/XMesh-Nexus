"""Independent, offline verification of a single runtime's committed Xray WAL.

The caller supplies the trusted runtime and inventory anchor separately from
the Node evidence. Intents do not certify delivery, finality or refunds.
"""
import hashlib
import io
import json
import re

BIRTH = ("schemaVersion", "sequence", "filename", "runtimeId", "email",
         "direction", "firstWalDigest", "previousDigest", "digest")
STEP = ("schemaVersion", "runtimeId", "email", "direction", "sequence",
        "previousBytes", "nextBytes", "previousDigest", "digest")
EMAIL = re.compile(r"xmesh-u[1-9][0-9]{0,18}--[^\x00-\x20<>&\u2028\u2029]{1,128}")
ZERO = "0" * 64
MAX_STREAMS = 4096
MAX_LINE = 1024 + 1  # Rust charge limit plus LF
MAX_FILE = 64 << 20


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def go_json(record):
    return json.dumps(record, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode() + b"\n"


def _records(raw, fields):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_FILE:
        raise ValueError("invalid meter journal size")
    previous = ZERO
    source = io.BytesIO(raw)
    sequence = 0
    while line := source.readline(MAX_LINE + 1):
        sequence += 1
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            raise ValueError("oversized or torn meter record")
        record = json.loads(line.decode("utf-8"))
        # Re-encoding also rejects duplicate keys, alternate escapes and CRLF.
        if type(record) is not dict or tuple(record) != fields or go_json(record) != line:
            raise ValueError("noncanonical meter record")
        if (type(record["schemaVersion"]) is not int or record["schemaVersion"] != 1 or
                type(record["sequence"]) is not int or record["sequence"] != sequence or
                record["previousDigest"] != previous):
            raise ValueError("broken meter sequence or previous digest")
        previous = sha(go_json(dict(record, digest="")))
        if record["digest"] != previous:
            raise ValueError("wrong meter record digest")
        yield record, line


def verify_streams(inventory, streams, runtime, *, inventory_tail=None):
    """Validate every birth and step, returning exact birth bytes and counters."""
    if (type(runtime) is not str or not re.fullmatch("[0-9a-f]{64}", runtime) or
            type(streams) is not dict or not 0 < len(streams) <= MAX_STREAMS):
        raise ValueError("invalid runtime or meter inventory")
    births, tails = {}, {}
    tail = ZERO
    for birth, line in _records(inventory, BIRTH):
        tail = birth["digest"]
        email, direction = birth["email"], birth["direction"]
        if (birth["runtimeId"] != runtime or type(email) is not str or
                not EMAIL.fullmatch(email) or direction not in ("uplink", "downlink")):
            raise ValueError("invalid meter identity")
        name = "meter-" + sha(f"{runtime}\0{email}\0{direction}".encode()) + ".jsonl"
        if birth["filename"] != name or name in births or name not in streams:
            raise ValueError("wrong, duplicate or missing meter stream")
        births[name] = line
        total = 0
        for step, _ in _records(streams[name], STEP):
            if (step["runtimeId"], step["email"], step["direction"]) != (runtime, email, direction):
                raise ValueError("changed meter stream identity")
            if step["sequence"] == 1 and step["digest"] != birth["firstWalDigest"]:
                raise ValueError("wrong first WAL digest")
            if (type(step["previousBytes"]) is not int or type(step["nextBytes"]) is not int or
                    step["previousBytes"] != total or not total < step["nextBytes"] < 2**63):
                raise ValueError("invalid meter byte progression")
            total = step["nextBytes"]
        tails[email, direction] = total
    if births.keys() != streams.keys():
        raise ValueError("unindexed meter stream")
    if inventory_tail is not None and tail != inventory_tail:
        raise ValueError("incorrect inventory tail")
    return births, tails


def verify_batch(raw, first, last, digest, total):
    """Bind each SQL batch boundary to its rows before full stream verification."""
    if (type(first) is not int or type(last) is not int or not 0 < first <= last or
            type(total) is not int or type(raw) is not bytes or len(raw) > MAX_FILE or
            not raw.endswith(b"\n") or
            raw.count(b"\n") != last - first + 1):
        raise ValueError("invalid SQL charge batch")
    start = raw.rfind(b"\n", 0, -1) + 1
    if len(raw) - start > MAX_LINE:
        raise ValueError("oversized SQL charge head")
    head = json.loads(raw[start:].decode("utf-8"))
    if (type(head) is not dict or head.get("sequence") != last or
            head.get("digest") != digest or head.get("nextBytes") != total):
        raise ValueError("SQL charge head differs from WAL")


def scoped_digest(fence, checkpoint, streams, births, aliases):
    names = [name for name in sorted(births) if json.loads(births[name])["email"] in aliases]
    hashes = b"".join(f"{name}:{sha(streams[name])}\n".encode("ascii") for name in names)
    return sha(fence + checkpoint + b"|conservative-meter-WAL-v1|" + hashes +
               b"|fsynced-meter-inventory-v1|" + b"".join(births[name] for name in names))
