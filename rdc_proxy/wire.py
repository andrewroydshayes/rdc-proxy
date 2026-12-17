"""TLV wire protocol decoder for the Kohler RDC.

Pure / stateless: takes raw bytes, yields decoded records. Safe to import from
any module without side effects.
"""

import struct

MAX_FRAME_LEN = 16384
MAX_STREAM_BUFFER = 65536

POWER_SOURCE_MAP = {
    0: "None",
    1: "Utility",
    2: "Generator",
}

ATS_SOURCES_AVAILABLE_MAP = {
    0: "None",
    1: "Utility",
    2: "Generator",
    3: "Both",
}

GENSET_STATE_MAP = {
    4: "Running",
    6: "Stopping",
    10: "PerformingVariableSpeedExercise",
    15: "Standby",
    18: "PerformingFullSpeedDiagnostics",
}

ENUM_MAPS = {
    "power_source": POWER_SOURCE_MAP,
    "ats_sources": ATS_SOURCES_AVAILABLE_MAP,
    "genset_state": GENSET_STATE_MAP,
}

PARAM_MAP = {
    0x044C: ("engineSpeedRpm",        "raw",   "RPM"),
    0x0663: ("engineSpeedRpm_2",      "raw",   "RPM"),
    0x054E: ("engineFrequencyHz",     "div10", "Hz"),
    0x0A62: ("engineFrequencyHz_2",   "div10", "Hz"),
    0x0536: ("generatorVoltageV",     "div10", "V"),
    0x053C: ("generatorVoltageV_2",   "div10", "V"),
    0x0A4A: ("generatorVoltageV_3",   "div10", "V"),
    0x0A50: ("generatorVoltageV_4",   "div10", "V"),
    0x09E6: ("utilityVoltageV",       "div10", "V"),
    0x09EC: ("utilityVoltageV_B",     "div10", "V"),
    0x09FE: ("utilityFrequencyHz",    "div10", "Hz"),
    0x0453: ("batteryVoltageV",       "div10", "V"),
    0x045B: ("lubeOilTempC",          "raw",   "C"),
    0x045D: ("controllerTempC",       "raw",   "C"),
    0x05E0: ("totalOperationHours",   "div10", "h"),
    0x05F4: ("totalOperationHours_2", "div10", "h"),
    0x05F6: ("totalRuntimeHours",     "div10", "h"),
    0x05E2: ("maintHoursSinceLast",   "div10", "h"),
    0x05DC: ("timestamp",             "raw",   ""),
    0x058D: ("serialNumber",          "str",   ""),
    0x05A3: ("modelCode",             "str",   ""),
    0x05BF: ("gensetState",           "genset_state", ""),
    0x0960: ("powerSource",           "power_source", ""),
    0x0961: ("atsSourcesAvailable",   "ats_sources",  ""),
    0x0A92: ("engineState_2",         "raw",   ""),
    0x378C: ("loadShed_HVAC_A",       "raw",   ""),
    0x3796: ("loadShed_HVAC_B",       "raw",   ""),
    0x37A0: ("loadShed_Load_A",       "raw",   ""),
    0x37AA: ("loadShed_Load_B",       "raw",   ""),
    0x37B4: ("loadShed_Load_C",       "raw",   ""),
    0x37BE: ("loadShed_Load_D",       "raw",   ""),
}


def decode_value(raw_bytes, vlen, transform):
    if transform == "str":
        return raw_bytes.rstrip(b"\x00").decode("ascii", errors="replace")
    if vlen == 4:
        raw = struct.unpack("<i", raw_bytes)[0]
    elif vlen == 8:
        raw = struct.unpack("<q", raw_bytes)[0]
    else:
        return None
    if transform == "div10":
        return round(raw / 10.0, 2)
    enum_map = ENUM_MAPS.get(transform)
    if enum_map is not None:
        return enum_map.get(raw, str(raw))
    return raw


def _try_parse_frame(buf, offset, max_frame_len=MAX_FRAME_LEN):
    """Attempt to parse one TLV frame starting at `offset` in `buf`.

    Returns:
      ("incomplete", None)  — header looks valid, waiting for more bytes
      ("invalid", None)     — not a valid TLV frame at this offset
      ("frame", (lf, recs)) — complete frame of length `lf` with raw records
    """
    avail = len(buf) - offset
    if avail < 12:
        return "incomplete", None

    lf, ver, count, rsvd = struct.unpack_from("<IHHI", buf, offset)
    if (
        ver != 2
        or rsvd not in (0, 1)
        or count < 1
        or count > 1024
        or lf < 12 + count * 10
        or lf > max_frame_len
    ):
        return "invalid", None

    if avail < lf:
        return "incomplete", None

    body = memoryview(buf)[offset + 12 : offset + lf]
    off = 0
    recs = []
    for _ in range(count):
        if off + 8 > len(body):
            return "invalid", None
        rid = struct.unpack_from("<H", body, off)[0]
        vlen = struct.unpack_from("<I", body, off + 4)[0]
        if off + 8 + vlen + 2 > len(body):
            return "invalid", None
        val = bytes(body[off + 8 : off + 8 + vlen])
        off += 8 + vlen + 2
        recs.append((rid, vlen, val))

    if off != len(body):
        return "invalid", None

    return "frame", (lf, recs)


def _decode_records(recs):
    for rid, vlen, val in recs:
        meta = PARAM_MAP.get(rid)
        if meta:
            name, transform, units = meta
            decoded = decode_value(val, vlen, transform)
            if decoded is not None:
                yield rid, name, decoded, units


def parse_tlv_records(buf):
    """Yield (param_id, decoded_name, decoded_value, units) from a TLV buffer.

    Format (little-endian throughout):
      Header 12B: [len:u32][ver=2:u16][record_count:u16][rsvd:u32]
      Record:    [param_id:u16][type=0x00c0:u16][vlen:u32][value:vlen][pad=0:u16]
    """
    i, N = 0, len(buf)
    while i + 12 <= N:
        status, payload = _try_parse_frame(buf, i)
        if status != "frame":
            i += 1
            continue
        lf, recs = payload
        yield from _decode_records(recs)
        i += lf


class TlvStreamDecoder:
    """Stateful TLV stream decoder that reassembles frames across TCP chunks."""

    def __init__(self, max_frame_len=MAX_FRAME_LEN, max_buffer=MAX_STREAM_BUFFER):
        self._buf = bytearray()
        self._max_frame_len = max_frame_len
        self._max_buffer = max_buffer

    def feed(self, chunk):
        """Feed raw TCP bytes and yield decoded (param_id, name, value, units)."""
        if not chunk:
            return
        self._buf.extend(chunk)
        while len(self._buf) >= 12:
            status, payload = _try_parse_frame(
                self._buf, 0, max_frame_len=self._max_frame_len
            )
            if status == "frame":
                lf, recs = payload
                del self._buf[:lf]
                yield from _decode_records(recs)
            elif status == "incomplete":
                if len(self._buf) > self._max_buffer:
                    del self._buf[0]
                else:
                    break
            else:
                del self._buf[0]
