"""Watch-only Bitcoin descriptors and public BIP32 derivation."""

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Literal

type Network = Literal["mainnet", "testnet"]
type Point = tuple[int, int]

_FIELD = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_GENERATOR = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)
_HARDENED = 1 << 31
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_VERSIONS: dict[int, Network] = {
    0x0488B21E: "mainnet",  # xpub
    0x049D7CB2: "mainnet",  # ypub
    0x04B24746: "mainnet",  # zpub
    0x043587CF: "testnet",  # tpub
    0x044A5262: "testnet",  # upub
    0x045F1CF6: "testnet",  # vpub
}
_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32M_CONSTANT = 0x2BC830A3
_DESCRIPTOR_CHARS = (
    "0123456789()[],'/*abcdefgh@:$%{}"
    "IJKLMNOPQRSTUVWXYZ&+-.;<=>?!^_|~"
    'ijklmnopqrstuvwxyzABCDEFGH`#"\\ '
)
_KEY_BOUNDARY = re.compile(r"[\s\[\](),/#]+")
_PRIVATE_PREFIX = re.compile(r"[xtyzuv]prv")
_WIF = re.compile(r"[5KL9c][1-9A-HJ-NP-Za-km-z]{50,51}", re.ASCII)
_HEX = re.compile(r"[0-9a-fA-F]+", re.ASCII)
_PATH_STEP = re.compile(r"([0-9]{1,10})(['hH]?)", re.ASCII)


class DescriptorError(ValueError):
    """Invalid or unsupported watch-only input, with a redacted message."""


class PrivateMaterialError(DescriptorError):
    """Private key, mnemonic-like text or private derivation requested."""


def _reject_private(text: str) -> None:
    # Check before checksum validation or decoding. Mnemonics are whitespace-separated;
    # no supported expression contains whitespace between words or tokens.
    if len(text.split()) > 1 or any(
        _PRIVATE_PREFIX.match(token) or _WIF.fullmatch(token) for token in _KEY_BOUNDARY.split(text)
    ):
        raise PrivateMaterialError("Private material is unsupported")


def _add(left: Point | None, right: Point | None) -> Point | None:
    if left is None:
        return right
    if right is None:
        return left
    x1, y1 = left
    x2, y2 = right
    if x1 == x2:
        if (y1 + y2) % _FIELD == 0:
            return None
        slope = 3 * x1 * x1 * pow(2 * y1, -1, _FIELD)
    else:
        slope = (y2 - y1) * pow((x2 - x1) % _FIELD, -1, _FIELD)
    slope %= _FIELD
    x = (slope * slope - x1 - x2) % _FIELD
    return x, (slope * (x1 - x) - y1) % _FIELD


def _multiply_generator(scalar: int) -> Point | None:
    result = None
    point: Point | None = _GENERATOR
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _lift_x(x: int, odd: int = 0) -> Point:
    if x >= _FIELD:
        raise DescriptorError("Invalid public key")
    square = (x**3 + 7) % _FIELD
    y = pow(square, (_FIELD + 1) // 4, _FIELD)
    if y * y % _FIELD != square:
        raise DescriptorError("Invalid public key")
    return x, y if y % 2 == odd else _FIELD - y


def _read_point(key: bytes) -> Point:
    if len(key) == 32:
        return _lift_x(int.from_bytes(key))
    if len(key) == 33 and key[0] in (2, 3):
        return _lift_x(int.from_bytes(key[1:]), key[0] & 1)
    if len(key) == 65 and key[0] == 4:
        x, y = int.from_bytes(key[1:33]), int.from_bytes(key[33:])
        if x < _FIELD and y < _FIELD and (y * y - x**3 - 7) % _FIELD == 0:
            return x, y
    raise DescriptorError("Invalid public key")


def _compress(point: Point) -> bytes:
    x, y = point
    return bytes((2 + y % 2,)) + x.to_bytes(32)


def _double_sha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def _base58check_encode(payload: bytes) -> str:
    data = payload + _double_sha256(payload)[:4]
    leading = len(data) - len(data.lstrip(b"\0"))
    number = int.from_bytes(data)
    digits = []
    while number:
        number, digit = divmod(number, 58)
        digits.append(_BASE58[digit])
    return "1" * leading + "".join(reversed(digits))


def _base58check_decode(text: str) -> bytes:
    number = 0
    for char in text:
        digit = _BASE58.find(char)
        if digit < 0:
            raise DescriptorError("Invalid Base58Check value")
        number = number * 58 + digit
    leading = len(text) - len(text.lstrip("1"))
    data = b"\0" * leading + number.to_bytes((number.bit_length() + 7) // 8)
    payload, checksum = data[:-4], data[-4:]
    if len(data) < 5 or checksum != _double_sha256(payload)[:4]:
        raise DescriptorError("Invalid Base58Check value")
    return payload


# RIPEMD-160 message order, rotation and constants for both parallel lanes.
_RIPEMD_LEFT_ORDER = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15),
    (7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8),
    (3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12),
    (1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2),
    (4, 0, 5, 9, 7, 12, 2, 10, 14, 1, 3, 8, 11, 6, 15, 13),
)
_RIPEMD_RIGHT_ORDER = (
    (5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12),
    (6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2),
    (15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13),
    (8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14),
    (12, 15, 10, 4, 1, 5, 8, 7, 6, 2, 13, 14, 0, 3, 9, 11),
)
_RIPEMD_LEFT_SHIFT = (
    (11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8),
    (7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12),
    (11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5),
    (11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12),
    (9, 15, 5, 11, 6, 8, 13, 12, 5, 12, 13, 14, 11, 8, 5, 6),
)
_RIPEMD_RIGHT_SHIFT = (
    (8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6),
    (9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11),
    (9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5),
    (15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8),
    (8, 5, 12, 9, 12, 5, 14, 6, 8, 13, 6, 5, 15, 13, 11, 11),
)
_RIPEMD_LEFT_ADD = (0, 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xA953FD4E)
_RIPEMD_RIGHT_ADD = (0x50A28BE6, 0x5C4DD124, 0x6D703EF3, 0x7A6D76E9, 0)
_MASK32 = 0xFFFFFFFF


def _rotate32(word: int, shift: int) -> int:
    word &= _MASK32
    return ((word << shift) | (word >> (32 - shift))) & _MASK32


def _ripemd_mix(round_index: int, x: int, y: int, z: int) -> int:
    match round_index:
        case 0:
            return x ^ y ^ z
        case 1:
            return (x & y) | (~x & z)
        case 2:
            return (x | ~y) ^ z
        case 3:
            return (x & z) | (y & ~z)
        case _:
            return x ^ (y | ~z)


def _ripemd160(data: bytes) -> bytes:
    padded = data + b"\x80" + b"\0" * ((55 - len(data)) % 64)
    padded += (8 * len(data)).to_bytes(8, "little")
    state = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0]
    for offset in range(0, len(padded), 64):
        words = [int.from_bytes(padded[i : i + 4], "little") for i in range(offset, offset + 64, 4)]
        a, b, c, d, e = state
        aa, bb, cc, dd, ee = state
        for group in range(5):
            for step in range(16):
                left = a + _ripemd_mix(group, b, c, d)
                left += words[_RIPEMD_LEFT_ORDER[group][step]] + _RIPEMD_LEFT_ADD[group]
                left = (_rotate32(left, _RIPEMD_LEFT_SHIFT[group][step]) + e) & _MASK32
                a, b, c, d, e = e, left, b, _rotate32(c, 10), d
                right = aa + _ripemd_mix(4 - group, bb, cc, dd)
                right += words[_RIPEMD_RIGHT_ORDER[group][step]] + _RIPEMD_RIGHT_ADD[group]
                right = (_rotate32(right, _RIPEMD_RIGHT_SHIFT[group][step]) + ee) & _MASK32
                aa, bb, cc, dd, ee = ee, right, bb, _rotate32(cc, 10), dd
        state = [
            (state[1] + c + dd) & _MASK32,
            (state[2] + d + ee) & _MASK32,
            (state[3] + e + aa) & _MASK32,
            (state[4] + a + bb) & _MASK32,
            (state[0] + b + cc) & _MASK32,
        ]
    return b"".join(word.to_bytes(4, "little") for word in state)


def _hash160(data: bytes) -> bytes:
    digest = hashlib.sha256(data).digest()
    try:
        return hashlib.new("ripemd160", digest).digest()
    except ValueError:
        return _ripemd160(digest)


@dataclass(frozen=True, slots=True, repr=False)
class ExtendedPublicKey:
    """A BIP32 public node. The fingerprint identifies its parent."""

    depth: int
    fingerprint: bytes
    child_number: int
    chain_code: bytes
    pubkey: bytes
    version: int

    @property
    def network(self) -> Network:
        return _VERSIONS[self.version]

    def to_base58(self) -> str:
        payload = (
            self.version.to_bytes(4)
            + bytes((self.depth,))
            + self.fingerprint
            + self.child_number.to_bytes(4)
            + self.chain_code
            + self.pubkey
        )
        return _base58check_encode(payload)

    def derive(self, index: int) -> "ExtendedPublicKey":
        if not 0 <= index <= 0xFFFFFFFF:
            raise DescriptorError("Invalid child index")
        if index >= _HARDENED:
            raise PrivateMaterialError("Hardened public derivation is unsupported")
        if self.depth == 255:
            raise DescriptorError("Maximum extended key depth reached")
        digest = hmac.digest(self.chain_code, self.pubkey + index.to_bytes(4), "sha512")
        tweak = int.from_bytes(digest[:32])
        if tweak >= _ORDER:
            raise DescriptorError("Invalid BIP32 child")
        point = _add(_multiply_generator(tweak), _read_point(self.pubkey))
        if point is None:
            raise DescriptorError("Invalid BIP32 child")
        # Do not skip an invalid child: a descriptor index must keep its exact meaning.
        return ExtendedPublicKey(
            self.depth + 1,
            _hash160(self.pubkey)[:4],
            index,
            digest[32:],
            _compress(point),
            self.version,
        )


def parse_xpub(text: str) -> ExtendedPublicKey:
    """Parse BIP32 or single-signature SLIP-132 extended public keys."""
    _reject_private(text)
    if len(text) != 111:
        raise DescriptorError("Invalid extended public key")
    data = _base58check_decode(text)
    if len(data) != 78:
        raise DescriptorError("Invalid extended public key")
    version = int.from_bytes(data[:4])
    depth = data[4]
    fingerprint = data[5:9]
    child = int.from_bytes(data[9:13])
    pubkey = data[45:]
    if version not in _VERSIONS or pubkey[0] not in (2, 3):
        raise DescriptorError("Invalid extended public key")
    if depth == 0 and (fingerprint != bytes(4) or child):
        raise DescriptorError("Invalid root extended public key")
    _read_point(pubkey)
    return ExtendedPublicKey(depth, fingerprint, child, data[13:45], pubkey, version)


def _polymod(state: int, value: int, bits: int, generators: tuple[int, ...]) -> int:
    top = state >> bits
    state = ((state & ((1 << bits) - 1)) << 5) ^ value
    for shift, generator in enumerate(generators):
        if (top >> shift) & 1:
            state ^= generator
    return state


def descriptor_checksum(body: str) -> str:
    """Return the eight-character BIP380 checksum for a descriptor body."""
    _reject_private(body)
    state, group, size = 1, 0, 0
    generators = (0xF5DEE51989, 0xA9FDCA3312, 0x1BAB10E32D, 0x3706B1677A, 0x644D626FFD)
    for char in body:
        position = _DESCRIPTOR_CHARS.find(char)
        if position < 0:
            raise DescriptorError("Invalid descriptor checksum character")
        state = _polymod(state, position & 31, 35, generators)
        group = group * 3 + (position >> 5)
        size += 1
        if size == 3:
            state = _polymod(state, group, 35, generators)
            group, size = 0, 0
    if size:
        state = _polymod(state, group, 35, generators)
    for _ in range(8):
        state = _polymod(state, 0, 35, generators)
    state ^= 1
    return "".join(_BECH32[(state >> shift) & 31] for shift in range(35, -1, -5))


def _bech32_polymod(hrp: str, data: list[int]) -> int:
    generators = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    state = 1
    for value in [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp] + data:
        state = _polymod(state, value, 25, generators)
    return state


def decode_bech32(text: str) -> tuple[str, list[int], Literal["bech32", "bech32m"]]:
    """Decode and verify a BIP173 or BIP350 string (without witness semantics)."""
    if (
        not 8 <= len(text) <= 90
        or any(not 33 <= ord(char) <= 126 for char in text)
        or (text != text.lower() and text != text.upper())
    ):
        raise DescriptorError("Invalid bech32 string")
    hrp, _, suffix = text.lower().rpartition("1")
    data = [_BECH32.find(char) for char in suffix]
    if not hrp or len(data) < 6 or -1 in data:
        raise DescriptorError("Invalid bech32 string")
    check = _bech32_polymod(hrp, data)
    if check == 1:
        return hrp, data[:-6], "bech32"
    if check == _BECH32M_CONSTANT:
        return hrp, data[:-6], "bech32m"
    raise DescriptorError("Invalid bech32 checksum")


def _convert_bits(
    data: bytes | list[int], source_bits: int, target_bits: int, *, pad: bool
) -> list[int]:
    value, remaining = 0, 0
    result = []
    mask = (1 << target_bits) - 1
    for digit in data:
        value = (value << source_bits) | digit
        remaining += source_bits
        while remaining >= target_bits:
            remaining -= target_bits
            result.append((value >> remaining) & mask)
        value &= (1 << remaining) - 1
    if pad and remaining:
        result.append(value << (target_bits - remaining))
    elif not pad and (remaining >= source_bits or value):
        raise DescriptorError("Invalid witness padding")
    return result


def _witness_address(network: Network, version: int, program: bytes) -> str:
    hrp = "bc" if network == "mainnet" else "tb"
    data = [version, *_convert_bits(program, 8, 5, pad=True)]
    constant = 1 if version == 0 else _BECH32M_CONSTANT
    check = _bech32_polymod(hrp, data + [0] * 6) ^ constant
    return (
        hrp
        + "1"
        + "".join(_BECH32[item] for item in data)
        + "".join(_BECH32[(check >> shift) & 31] for shift in range(25, -1, -5))
    )


def decode_witness_address(text: str) -> tuple[Network, int, bytes]:
    """Decode a mainnet or testnet witness address, enforcing BIP350 version rules."""
    hrp, data, encoding = decode_bech32(text)
    if hrp not in ("bc", "tb") or not data or data[0] > 16:
        raise DescriptorError("Invalid witness address")
    version = data[0]
    program = bytes(_convert_bits(data[1:], 5, 8, pad=False))
    if not 2 <= len(program) <= 40 or (version == 0 and len(program) not in (20, 32)):
        raise DescriptorError("Invalid witness program")
    if (version == 0) != (encoding == "bech32"):
        raise DescriptorError("Invalid witness checksum version")
    return "mainnet" if hrp == "bc" else "testnet", version, program


def _tagged_hash(tag: str, data: bytes) -> bytes:
    tag_digest = hashlib.sha256(tag.encode("ascii")).digest()
    return hashlib.sha256(tag_digest + tag_digest + data).digest()


def _taproot_program(key: bytes) -> bytes:
    x, _ = _read_point(key)
    internal_key = x.to_bytes(32)
    tweak = int.from_bytes(_tagged_hash("TapTweak", internal_key))
    if tweak >= _ORDER:
        raise DescriptorError("Invalid Taproot tweak")
    point = _add(_lift_x(x), _multiply_generator(tweak))
    if point is None:
        raise DescriptorError("Invalid Taproot output key")
    return point[0].to_bytes(32)


@dataclass(frozen=True, slots=True)
class KeyOrigin:
    fingerprint: bytes
    path: tuple[int, ...]


@dataclass(frozen=True, slots=True, repr=False)
class DescriptorKey:
    origin: KeyOrigin | None
    key: ExtendedPublicKey | bytes
    path: tuple[int | tuple[int, int], ...]
    ranged: bool

    def _branch_key(self, branch: int) -> ExtendedPublicKey | bytes:
        node = self.key
        if isinstance(node, ExtendedPublicKey):
            for step in self.path:
                node = node.derive(step[branch] if isinstance(step, tuple) else step)
        return node


type Output = Literal["p2pkh", "p2wpkh", "p2sh-p2wpkh", "p2tr", "p2sh", "p2wsh", "p2sh-p2wsh"]


@dataclass(frozen=True, slots=True, repr=False)
class Descriptor:
    output: Output
    keys: tuple[DescriptorKey, ...]
    network: Network
    threshold: int = 0
    sorted_keys: bool = False

    @property
    def ranged(self) -> bool:
        return any(key.ranged for key in self.keys)

    @property
    def branches(self) -> int:
        return 2 if any(isinstance(step, tuple) for key in self.keys for step in key.path) else 1

    def _address(self, keys: list[bytes]) -> str:
        pkh_version = b"\x00" if self.network == "mainnet" else b"\x6f"
        sh_version = b"\x05" if self.network == "mainnet" else b"\xc4"
        match self.output:
            case "p2pkh":
                return _base58check_encode(pkh_version + _hash160(keys[0]))
            case "p2wpkh":
                return _witness_address(self.network, 0, _hash160(keys[0]))
            case "p2sh-p2wpkh":
                return _base58check_encode(sh_version + _hash160(b"\x00\x14" + _hash160(keys[0])))
            case "p2tr":
                return _witness_address(self.network, 1, _taproot_program(keys[0]))
        script = _multisig_script(self.threshold, keys, sorted_keys=self.sorted_keys)
        if self.output != "p2sh":
            program = hashlib.sha256(script).digest()
            if self.output == "p2wsh":
                return _witness_address(self.network, 0, program)
            script = b"\x00\x20" + program
        return _base58check_encode(sh_version + _hash160(script))


def _script_number(value: int) -> bytes:
    return bytes((0x50 + value,)) if value <= 16 else bytes((1, value))


def _multisig_script(threshold: int, keys: list[bytes], *, sorted_keys: bool) -> bytes:
    if sorted_keys:
        keys = sorted(keys)
    return (
        _script_number(threshold)
        + b"".join(bytes((len(key),)) + key for key in keys)
        + _script_number(len(keys))
        + b"\xae"
    )


def _path_step(text: str, *, origin: bool) -> int:
    match = _PATH_STEP.fullmatch(text)
    if not match:
        raise DescriptorError("Invalid derivation path")
    index_text, hardened = match.groups()
    index = int(index_text)
    if not origin and (hardened or _HARDENED <= index <= 0xFFFFFFFF):
        raise PrivateMaterialError("Hardened public derivation is unsupported")
    if index >= _HARDENED:
        raise DescriptorError("Invalid derivation path")
    return index + (_HARDENED if hardened else 0)


def _key_expression(text: str, output: Output) -> DescriptorKey:
    origin = None
    if text.startswith("["):
        prefix, close, text = text[1:].partition("]")
        fingerprint, *origin_steps = prefix.split("/")
        if not close or len(fingerprint) != 8 or not _HEX.fullmatch(fingerprint):
            raise DescriptorError("Invalid key origin")
        origin = KeyOrigin(
            bytes.fromhex(fingerprint),
            tuple(_path_step(step, origin=True) for step in origin_steps),
        )

    token, *steps = text.split("/")
    if _HEX.fullmatch(token) and len(token) in (64, 66, 130):
        if steps or (len(token) == 64 and output != "p2tr"):
            raise DescriptorError("Invalid raw public key expression")
        if len(token) == 130 and output not in ("p2pkh", "p2sh"):
            raise DescriptorError("Compressed public key required")
        raw_key = bytes.fromhex(token)
        _read_point(raw_key)
        return DescriptorKey(origin, raw_key, (), False)

    key = parse_xpub(token)
    if steps and steps[-1] in ("*h", "*H", "*'"):
        raise PrivateMaterialError("Hardened public derivation is unsupported")
    ranged = bool(steps and steps[-1] == "*")
    path: list[int | tuple[int, int]] = []
    multipath = False
    for step in steps[:-1] if ranged else steps:
        if step == "<0;1>" and not multipath:
            path.append((0, 1))
            multipath = True
        else:
            path.append(_path_step(step, origin=False))
    if key.depth + len(steps) > 255:
        raise DescriptorError("Maximum extended key depth reached")
    return DescriptorKey(origin, key, tuple(path), ranged)


# Supported wrappers, outermost first where one prefix could otherwise shadow another.
_OUTPUTS: tuple[tuple[str, str, Output], ...] = (
    ("sh(wpkh(", "))", "p2sh-p2wpkh"),
    ("sh(wsh(", "))", "p2sh-p2wsh"),
    ("pkh(", ")", "p2pkh"),
    ("wpkh(", ")", "p2wpkh"),
    ("tr(", ")", "p2tr"),
    ("sh(", ")", "p2sh"),
    ("wsh(", ")", "p2wsh"),
)


def parse_descriptor(text: str, *, network: Network | None = None) -> Descriptor:
    """Parse a watch-only descriptor, inferring the network from extended keys."""
    _reject_private(text)
    body, separator, checksum = text.partition("#")
    if separator and (len(checksum) != 8 or descriptor_checksum(body) != checksum):
        raise DescriptorError("Invalid descriptor checksum")
    for prefix, suffix, candidate in _OUTPUTS:
        if body.startswith(prefix) and body.endswith(suffix):
            output = candidate
            expression = body[len(prefix) : -len(suffix)]
            break
    else:
        raise DescriptorError("Unsupported descriptor expression")

    threshold = 0
    sorted_keys = False
    if output in ("p2sh", "p2wsh", "p2sh-p2wsh"):
        function, opening, args = expression.partition("(")
        if not opening or function not in ("multi", "sortedmulti") or not args.endswith(")"):
            raise DescriptorError("Multisig expression required")
        count, *tokens = args[:-1].split(",")
        if not re.fullmatch(r"[1-9][0-9]?", count):
            raise DescriptorError("Invalid multisig threshold")
        threshold = int(count)
        if not threshold <= len(tokens) <= 20:
            raise DescriptorError("Invalid multisig key count")
        sorted_keys = function == "sortedmulti"
    else:
        tokens = [expression]
    keys = tuple(_key_expression(token, output) for token in tokens)

    if (
        output == "p2sh"
        and 3
        + sum(1 + len(key.key if isinstance(key.key, bytes) else key.key.pubkey) for key in keys)
        > 520
    ):
        raise DescriptorError("Multisig redeem script exceeds P2SH size limit")

    networks = {key.key.network for key in keys if isinstance(key.key, ExtendedPublicKey)}
    if network is not None:
        networks.add(network)
    if len(networks) > 1:
        raise DescriptorError("Mixed Bitcoin networks")
    return Descriptor(output, keys, next(iter(networks), "mainnet"), threshold, sorted_keys)


def derive_addresses(
    descriptor: str | Descriptor, start: int, end: int, *, network: Network | None = None
) -> list[str]:
    """Derive an inclusive index range, returning receive before change for multipath.

    Pass 0, 0 for descriptors without a wildcard. For descriptors containing only raw
    public keys, pass network explicitly for testnet. Parsed descriptors carry a network.
    """
    parsed = (
        parse_descriptor(descriptor, network=network) if isinstance(descriptor, str) else descriptor
    )
    if network is not None and network != parsed.network:
        raise DescriptorError("Descriptor network mismatch")
    if start >= _HARDENED or end >= _HARDENED:
        raise PrivateMaterialError("Hardened public derivation is unsupported")
    if not 0 <= start <= end or (not parsed.ranged and end != 0):
        raise DescriptorError("Invalid descriptor range")
    result = []
    for branch in range(parsed.branches):
        nodes = [key._branch_key(branch) for key in parsed.keys]
        for index in range(start, end + 1):
            public_keys = []
            for key, node in zip(parsed.keys, nodes, strict=True):
                if isinstance(node, bytes):
                    public_keys.append(node)
                else:
                    public_keys.append(node.derive(index).pubkey if key.ranged else node.pubkey)
            result.append(parsed._address(public_keys))
    return result
