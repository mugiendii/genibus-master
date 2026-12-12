"""GENIbus protocol core in Python: CRC, telegrams, INFO and scaling.

A port of lib/genibus/genibus.c and geni_units.c (Grundfos GENIbus Protocol
Specification, Aug 2005). Kept byte-for-byte compatible with the C core,
which runs on the FlowHub board against an MP 204 and a CUE202.
"""
from dataclasses import dataclass, field

SD_REQUEST = 0x27   # Data Request, slave replies
SD_MESSAGE = 0x26   # Data Message, no reply
SD_REPLY = 0x24     # Data Reply

ADDR_CONNREQ = 0xFE
ADDR_BROADCAST = 0xFF
ADDR_MIN, ADDR_MAX = 32, 231

CLS_PROTOCOL, CLS_MEASURED, CLS_COMMAND = 0, 2, 3
CLS_CONFIG, CLS_REFERENCE, CLS_STRING = 4, 5, 7
OS_GET, OS_SET, OS_INFO = 0, 2, 3
ACK_OK, ACK_CLASS_UNKNOWN, ACK_ID_UNKNOWN, ACK_ILLEGAL = 0, 1, 2, 3
ACK_TEXT = {1: "class unknown", 2: "ID unknown", 3: "not allowed"}

APDU_DATA_MAX = 63
INFO_IDS_MAX = APDU_DATA_MAX // 4   # 15: an INFO reply is up to 4 bytes per ID

SIF_NONE, SIF_BITWISE, SIF_STANDARD, SIF_EXTENDED = 0, 1, 2, 3


class GeniError(Exception):
    """A transfer failed. kind: timeout, truncated, crc, bad_length, bad_sd,
    bad_addr, bad_apdu, overflow, nack, port."""

    def __init__(self, kind, detail="", ack=0):
        super().__init__(kind + (": " + detail if detail else ""))
        self.kind = kind
        self.ack = ack


# --------------------------------------------------------------------- CRC

def crc16(data):
    """CRC-16/CCITT, init 0xFFFF, result inverted (spec B.5)."""
    acc = 0xFFFF
    for b in data:
        acc ^= b << 8
        for _ in range(8):
            acc = ((acc << 1) ^ 0x1021) if acc & 0x8000 else (acc << 1)
            acc &= 0xFFFF
    return acc ^ 0xFFFF


# --------------------------------------------------------------- telegrams

@dataclass
class Apdu:
    cls: int
    op: int          # OS in a request, ACK in a reply
    data: bytes = b""


def build(sd, da, sa, apdus):
    """Telegram bytes: SD LE DA SA APDUs CRC(hi, lo)."""
    body = bytearray([da, sa])
    for a in apdus:
        if not 0 <= a.cls <= 15 or not 0 <= a.op <= 3 or len(a.data) > APDU_DATA_MAX:
            raise ValueError("bad APDU")
        body += bytes([a.cls & 0x0F, (a.op << 6) | len(a.data)]) + bytes(a.data)
    if len(body) > 255:
        raise ValueError("telegram too long")
    t = bytearray([sd, len(body)]) + body
    crc = crc16(t[1:])
    return bytes(t + bytes([crc >> 8, crc & 0xFF]))


@dataclass
class Frame:
    sd: int
    da: int
    sa: int
    apdus: list = field(default_factory=list)
    rfs: int = None


def parse(buf):
    """Check length and CRC and split a telegram. Raises GeniError."""
    if len(buf) < 6:
        raise GeniError("bad_length")
    le = buf[1]
    if le < 2 or le + 4 != len(buf):
        raise GeniError("bad_length")
    if crc16(buf[1:-2]) != (buf[-2] << 8 | buf[-1]):
        raise GeniError("crc")
    f = Frame(buf[0], buf[2], buf[3])
    pdu, pos = buf[4:-2], 0
    while pos < len(pdu):
        if len(pdu) - pos == 1:          # a lone trailing byte is RFS
            f.rfs = pdu[pos]
            break
        n = pdu[pos + 1] & 0x3F
        if pos + 2 + n > len(pdu):
            raise GeniError("bad_apdu")
        f.apdus.append(Apdu(pdu[pos] & 0x0F, pdu[pos + 1] >> 6, bytes(pdu[pos + 2:pos + 2 + n])))
        pos += 2 + n
    return f


# --------------------------------------------------------------- unit table

UNITS = {
    15: (1e-6, "A"), 1: (0.1, "A"), 42: (0.2, "A"), 62: (0.5, "A"), 2: (5.0, "A"),
    3: (0.1, "V"), 4: (1.0, "V"), 5: (5.0, "V"),
    6: (1.0, "ohm"), 43: (1e4, "ohm"), 89: (1e5, "ohm"), 10: (1e-6, "F"),
    7: (1.0, "W"), 8: (10.0, "W"), 9: (100.0, "W"), 44: (1000.0, "W"), 45: (10000.0, "W"),
    11: (0.5, "Hz"), 16: (1.0, "Hz"), 38: (2.0, "Hz"), 17: (2.5, "Hz"),
    18: (12.0, "rpm"), 19: (100.0, "rpm"), 34: (2.0, "rad/s"),
    20: (0.1, "degC"), 21: (1.0, "degC"), 57: (1.0, "degF"), 84: (0.01, "K"),
    69: (0.1, "ml/h"), 95: (0.01, "m3/h"), 22: (0.1, "m3/h"), 23: (1.0, "m3/h"),
    41: (5.0, "m3/h"), 92: (10.0, "m3/h"), 93: (100.0, "m3/h"), 73: (0.5, "l/h"),
    52: (1.0, "l/s"), 63: (0.1, "l/s"), 53: (1.0, "m3/s"), 54: (1.0, "gpm"),
    58: (10.0, "gpm"), 82: (0.1, "l/min"),
    91: (0.0001, "m"), 83: (0.01, "m"), 24: (0.1, "m"), 25: (1.0, "m"), 26: (10.0, "m"),
    56: (1.0, "ft"), 59: (10.0, "ft"),
    51: (0.001, "bar"), 27: (0.01, "bar"), 28: (0.1, "bar"), 29: (1.0, "bar"),
    61: (1.0, "kPa"), 55: (1.0, "psi"), 60: (10.0, "psi"),
    12: (0.1, "%"), 30: (1.0, "%"), 76: (10.0, "%"),
    87: (1.0, "Ws"), 94: (1.0, "Wh"), 31: (1.0, "kWh"), 85: (2.0, "kWh"),
    32: (10.0, "kWh"), 33: (100.0, "kWh"), 40: (512.0, "kWh"), 46: (1000.0, "kWh"),
    47: (10000.0, "kWh"), 48: (100000.0, "kWh"),
    39: (1024.0, "h"), 81: (100.0, "h"), 72: (1024.0, "min"), 13: (2.0, "h"),
    35: (1.0, "h"), 36: (2.0, "min"), 80: (1.0, "min"), 14: (30.0, "s"),
    78: (10.0, "s"), 37: (1.0, "s"), 79: (0.1, "s"),
    71: (1e-6, "ml"), 70: (0.1, "ml"), 88: (1.0, "ml"), 64: (0.1, "m3"),
    86: (1.0, "m3"), 67: (256.0, "m3"), 65: (1000.0, "m3"),
    90: (1.0, "mm/s"), 49: (1.0, "deg"), 77: (0.01, "gain"), 50: (1.0, "gain"),
    66: (10.0, "kWh/m3"), 74: (1.0, "Wh/m3"), 68: (1.0, "m2"), 75: (1.0, "Nm"),
}


# ------------------------------------------------------------- INFO/scaling

@dataclass
class Info:
    head: int
    unit: int = 0    # bit 7 = sign of ZERO
    zero: int = 0    # standard: ZERO;  extended: ZERO hi
    range: int = 0   # standard: RANGE; extended: ZERO lo

    @property
    def sif(self):
        return self.head & 3

    @property
    def vi(self):
        return (self.head >> 5) & 1

    @property
    def bo(self):
        return (self.head >> 4) & 1

    @property
    def unit_index(self):
        return self.unit & 0x7F

    @property
    def unit_name(self):
        u = UNITS.get(self.unit_index) if self.sif >= SIF_STANDARD else None
        return u[1] if u else None


def info_decode(data, pos=0):
    """Decode one INFO entry at data[pos]. Returns (Info, bytes used)."""
    if pos >= len(data) or (data[pos] & 0xC0) != 0x80:
        raise GeniError("bad_apdu", "INFO head")
    head = data[pos]
    if head & 3 < SIF_STANDARD:
        return Info(head), 1
    if pos + 4 > len(data):
        raise GeniError("bad_apdu", "INFO truncated")
    return Info(head, data[pos + 1], data[pos + 2], data[pos + 3]), 4


def raw_int(raw):
    v = 0
    for b in raw:
        v = (v << 8) | b
    return v


NA = object()   # "data not available" marker


def scale(info, raw):
    """Physical value of raw bytes (high byte first).

    Returns (value, unit) when scaled, (NA, None) for "not available",
    (int, None) when the item has no scaling or an unknown unit.
    """
    n = len(raw)
    if info is None:
        return raw_int(raw), None
    if not info.vi and raw[0] == 0xFF:
        return NA, None
    if info.sif < SIF_STANDARD or info.unit_index not in UNITS:
        return raw_int(raw), None
    factor, unit = UNITS[info.unit_index]
    x = float(raw_int(raw))
    sign = -1.0 if info.unit & 0x80 else 1.0
    if info.sif == SIF_STANDARD:
        full = 254.0 * 256.0 ** (n - 1)
        return (sign * info.zero + x * info.range / full) * factor, unit
    z16 = sign * (info.zero * 256 + info.range)
    mult = 256.0 ** (n - 2) if n > 2 else 1.0
    return (z16 * mult + x) * factor, unit


# ------------------------------------------------------------ product names
# Only pairs confirmed on real hardware; everything else comes from profiles.
KNOWN_PRODUCTS = {
    (7, 1): "Grundfos MP 204 motor protector",
    (2, 5): "Grundfos CUE pump drive",
}
