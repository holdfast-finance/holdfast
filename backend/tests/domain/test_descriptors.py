"""Public Bitcoin vector checks and custody regressions."""

import ast
import hashlib
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.domain.crypto import descriptors as bitcoin

# BIP32, Test Vectors 1-3. Only the extended public nodes are included.
_NODE_1 = (
    "xpub68Gmy5EdvgibQVfPdqkBBCHxA5htiqg55crXYuXoQRKfDBFA1WEjWgP6LHhwBZeNK1VT"
    "sfTFUHCdrfp1bgwQ9xv5ski8PX9rL2dZXvgGDnw"
)
_CHILD_1 = (
    "xpub6ASuArnXKPbfEwhqN6e3mwBcDTgzisQN1wXN9BJcM47sSikHjJf3UFHKkNAWbWMiGj7W"
    "f5uMash7SyYq527Hqck2AxYysAA7xmALppuCkwQ"
)
_NODE_2 = (
    "xpub6ASAVgeehLbnwdqV6UKMHVzgqAG8Gr6riv3Fxxpj8ksbH9ebxaEyBLZ85ySDhKiLDBr"
    "QSARLq1uNRts8RuJiHjaDMBU4Zn9h8LZNnBC5y4a"
)
_CHILD_2 = (
    "xpub6DF8uhdarytz3FWdA8TvFSvvAh8dP3283MY7p2V4SeE2wyWmG5mg5EwVvmdMVCQcoNJx"
    "GoWaU9DCWh89LojfZ537wTfunKau47EL2dhHKon"
)
_NODE_3 = (
    "xpub68NZiKmJWnxxS6aaHmn81bvJeTESw724CRDs6HbuccFQN9Ku14VQrADWgqbhhTHBaoh"
    "PX4CjNLf9fq9MYo6oDaPPLPxSb7gwQN3ih19Zm4Y"
)

_G = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
_2G = "02c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5"
_UPUB = (
    "upub5EFU65HtV5TeiSHmZZm7FUffBGy8UKeqp7vw43jYbvZPpoVsgU93oac7Wk3u6moKeg"
    "AEWtGNF8DehrnHtv21XXEMYRUocHqguyjknFHYfgY"
)
_ZPUB = (
    "zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtf"
    "SdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs"
)
_TAPROOT_ACCOUNT = (
    "xpub6BgBgsespWvERF3LHQu6CnqdvfEvtMcQjYrcRzx53QJjSxarj2afYWcLteoGVky7D3UK"
    "DP9QyrLprQ3VCECoY49yfdDEHGCtMMj92pReUsQ"
)


@pytest.mark.parametrize(
    ("parent", "child", "hardened_index"),
    [(_NODE_1, _CHILD_1, 0), (_NODE_2, _CHILD_2, (1 << 31) - 1)],
    ids=["bip32-vector-1", "bip32-vector-2"],
)
def test_bip32_public_children(parent: str, child: str, hardened_index: int) -> None:
    node = bitcoin.parse_xpub(parent)
    assert node.child_number == (1 << 31) + hardened_index
    assert len(node.fingerprint) == 4
    assert len(node.chain_code) == 32
    assert node.derive(1) == bitcoin.parse_xpub(child)
    serialized_matches = node.derive(1).to_base58() == child
    assert serialized_matches


def test_bip32_vector_3_round_trip() -> None:
    # BIP32 Test Vector 3 tests leading zeroes and has no published non-hardened child.
    node = bitcoin.parse_xpub(_NODE_3)
    assert node.depth == 1
    assert node.child_number == 1 << 31
    round_trip = node.to_base58() == _NODE_3
    assert round_trip


@pytest.mark.parametrize(
    ("descriptor", "address"),
    [
        # BIP49, Test vectors, account 0 external chain address 0.
        (f"sh(wpkh({_UPUB}/0/*))", "2Mww8dCYPUpKHofjgcXcBCEGmniw9CoaiD2"),
        # BIP84, Test vectors, account 0 first receiving address.
        (f"wpkh({_ZPUB}/0/*)", "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"),
        # BIP86, Test vectors, account 0 first receiving address.
        (
            f"tr({_TAPROOT_ACCOUNT}/0/*)",
            "bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr",
        ),
    ],
    ids=["bip49", "bip84", "bip86"],
)
def test_account_vectors(descriptor: str, address: str) -> None:
    assert bitcoin.derive_addresses(descriptor, 0, 0) == [address]


@pytest.mark.parametrize(
    "version", [0x0488B21E, 0x049D7CB2, 0x04B24746, 0x043587CF, 0x044A5262, 0x045F1CF6]
)
def test_slip132_public_versions(version: int) -> None:
    payload = bitcoin._base58check_decode(_NODE_1)
    encoded = bitcoin._base58check_encode(version.to_bytes(4) + payload[4:])
    node = bitcoin.parse_xpub(encoded)
    assert node.version == version
    assert node.derive(1).pubkey == bitcoin.parse_xpub(_CHILD_1).pubkey


def test_bip32_invalid_serializations() -> None:
    # BIP32 Test Vector 5, invalid extended key cases constructed from a public node.
    payload = bitcoin._base58check_decode(_NODE_1)
    invalid = (
        bitcoin._base58check_encode(bytes(4) + payload[4:]),
        bitcoin._base58check_encode(payload[:4] + b"\0" + payload[5:]),
        bitcoin._base58check_encode(payload[:45] + b"\x04" + payload[46:]),
        bitcoin._base58check_encode(payload[:46] + b"\xff" * 32),
        _NODE_1[:-1] + "1",
    )
    for encoded in invalid:
        with pytest.raises(bitcoin.DescriptorError) as error:
            bitcoin.parse_xpub(encoded)
        is_redacted = encoded not in str(error.value)
        assert is_redacted


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        # BIP173, Test vectors, valid Bech32 strings.
        ("A12UEL5L", "bech32"),
        ("abcdef1qpzry9x8gf2tvdw0s3jn54khce6mua7lmqqqxw", "bech32"),
        ("?1ezyfcl", "bech32"),
        # BIP350, Test vectors, Bech32m.
        ("A1LQFN3A", "bech32m"),
        ("abcdef1l7aum6echk45nj3s0wdvt2fg8x9yrzpqzd3ryx", "bech32m"),
        ("?1v759aa", "bech32m"),
    ],
)
def test_bech32_valid(text: str, encoding: str) -> None:
    assert bitcoin.decode_bech32(text)[2] == encoding


@pytest.mark.parametrize(
    "text",
    [
        # BIP173, Test vectors, invalid Bech32 strings.
        "pzry9x0s0muk",
        "1pzry9x0s0muk",
        "x1b4n0q5v",
        "li1dgmt3",
        "A1G7SGD8",
        # BIP350, Test vectors, invalid Bech32m strings.
        "M1VUXWEZ",
        "Y1B0JSK6G",
        "lt1igcx5c0",
    ],
)
def test_bech32_invalid(text: str) -> None:
    with pytest.raises(bitcoin.DescriptorError):
        bitcoin.decode_bech32(text)


def test_bip350_witness_vectors() -> None:
    # BIP350, Test vectors, valid and invalid v0-v16 native SegWit addresses.
    assert bitcoin.decode_witness_address("BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4") == (
        "mainnet",
        0,
        bytes.fromhex("751e76e8199196d454941c45d1b3a323f1433bd6"),
    )
    assert bitcoin.decode_witness_address("bc1sw50qgdz25j") == ("mainnet", 16, b"\x75\x1e")
    with pytest.raises(bitcoin.DescriptorError, match="checksum version"):
        bitcoin.decode_witness_address("BC1SW50QA3JX3S")  # BIP173 valid, superseded by BIP350.


def test_descriptor_checksum_vector() -> None:
    # BIP380, Test Vectors, valid checksum. raw() is outside the address API.
    assert bitcoin.descriptor_checksum("raw(deadbeef)") == "89f8spxm"


@pytest.mark.parametrize("checksum", ["", "89f8spx", "89f8spxmm", "89f8spxn", "89f8spxm#"])
def test_bip380_invalid_checksums(checksum: str) -> None:
    # Mutations of the BIP380 Test Vectors checksum for raw(deadbeef).
    with pytest.raises(bitcoin.DescriptorError, match="Invalid descriptor checksum"):
        bitcoin.parse_descriptor("raw(deadbeef)#" + checksum)


def test_descriptor_origin_and_multipath() -> None:
    origin = "[d34db33f/84h/0'/0H]"
    descriptor = bitcoin.parse_descriptor(f"wpkh({origin}{_NODE_1}/<0;1>/*)")
    assert descriptor.keys[0].origin == bitcoin.KeyOrigin(
        bytes.fromhex("d34db33f"), (0x80000054, 0x80000000, 0x80000000)
    )
    receive = bitcoin.derive_addresses(f"wpkh({_NODE_1}/0/*)", 2, 4)
    change = bitcoin.derive_addresses(f"wpkh({_NODE_1}/1/*)", 2, 4)
    assert len(set(receive + change)) == 6
    assert bitcoin.derive_addresses(descriptor, 2, 4) == receive + change
    assert bitcoin.derive_addresses(f"wpkh({_NODE_1}/0/2)", 0, 0) == receive[:1]


def test_bip381_pkh_and_bip382_wpkh() -> None:
    # Synthetic generator point applied to the BIP381/382 Specification templates.
    assert bitcoin.derive_addresses(f"pkh({_G})", 0, 0) == ["1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"]
    assert bitcoin.derive_addresses(f"pkh({_G})", 0, 0, network="testnet") == [
        "mrCDrCybB6J1vRfbwM5hemdJz73FwDBC8r"
    ]
    assert bitcoin.derive_addresses(f"wpkh({_G})", 0, 0) == [
        "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
    ]


def test_bip386_xonly_and_even_lift() -> None:
    # BIP386 Specification: lift the internal x coordinate to the even point.
    x_only = bitcoin.derive_addresses(f"tr({_G[2:]})", 0, 0, network="testnet")
    assert bitcoin.derive_addresses(f"tr(03{_G[2:]})", 0, 0, network="testnet") == x_only
    assert bitcoin.derive_addresses(f"tr({_G})", 0, 0, network="testnet") == x_only
    assert bitcoin.decode_witness_address(x_only[0])[:2] == ("testnet", 1)


def test_bip383_multisig_and_wrappers() -> None:
    # BIP383 Specification script template, BIP67 lexicographic order.
    # BIP384's combo and BIP385's raw/addr expressions are outside this parser.
    ordered = bytes.fromhex(f"5221{_G}21{_2G}52ae")
    reversed_script = bytes.fromhex(f"5221{_2G}21{_G}52ae")
    assert (
        bitcoin._multisig_script(2, [bytes.fromhex(_2G), bytes.fromhex(_G)], sorted_keys=True)
        == ordered
    )
    assert (
        bitcoin._multisig_script(2, [bytes.fromhex(_2G), bytes.fromhex(_G)], sorted_keys=False)
        == reversed_script
    )
    for network in ("mainnet", "testnet"):
        program = hashlib.sha256(ordered).digest()
        address = bitcoin.derive_addresses(f"wsh(sortedmulti(2,{_2G},{_G}))", 0, 0, network=network)
        assert bitcoin.decode_witness_address(address[0]) == (network, 0, program)
        address = bitcoin.derive_addresses(f"wsh(multi(2,{_2G},{_G}))", 0, 0, network=network)
        assert (
            bitcoin.decode_witness_address(address[0])[2]
            == hashlib.sha256(reversed_script).digest()
        )
        prefix = b"\x05" if network == "mainnet" else b"\xc4"
        for wrapper, script in [
            ("sh({})", ordered),
            ("sh(wsh({}))", b"\x00\x20" + program),
        ]:
            expression = wrapper.format(f"sortedmulti(2,{_2G},{_G})")
            address = bitcoin.derive_addresses(expression, 0, 0, network=network)
            assert bitcoin._base58check_decode(address[0]) == prefix + bitcoin._hash160(script)


def test_multisig_multipath_keeps_keys_aligned() -> None:
    descriptor = f"wsh(multi(2,{_NODE_1}/<0;1>/*,{_G},{_NODE_2}/<0;1>/*))"
    addresses = bitcoin.derive_addresses(descriptor, 5, 5)
    assert len(set(addresses)) == 2
    for branch, address in enumerate(addresses):
        expected = f"wsh(multi(2,{_NODE_1}/{branch}/*,{_G},{_NODE_2}/{branch}/*))"
        assert bitcoin.derive_addresses(expected, 5, 5) == [address]


@pytest.mark.parametrize(
    "descriptor",
    [
        f"pkh({_G})#89f8spxm",
        f"pkh({_G})#",
        f"pkh({_G})#qqqqqqqq#qqqqqqqq",
        f"pkh({_NODE_1}/0/*/2)",
        f"wpkh([{_G}]{_NODE_1})",
        f"wpkh([12345678/]{_NODE_1})",
        f"wpkh({_G[2:]})",
        f"wpkh({_G}/0)",
        f"tr({_G},pk({_G}))",
        f"wsh(multi(3,{_G},{_2G}))",
        f"sh(wsh(multi(0,{_G})))",
        f"wsh(multi(1,{_NODE_1},{_UPUB}))",
        f"multi(1,{_G})",
    ],
    ids=[
        "wrong-checksum",
        "empty-checksum",
        "duplicate-checksum",
        "wildcard-position",
        "fingerprint-length",
        "origin-path",
        "xonly-wpkh",
        "raw-key-path",
        "taproot-tree",
        "threshold",
        "zero-threshold",
        "mixed-network",
        "bare-multisig",
    ],
)
def test_invalid_descriptors(descriptor: str) -> None:
    with pytest.raises(bitcoin.DescriptorError) as error:
        bitcoin.parse_descriptor(descriptor)
    redacted = descriptor not in str(error.value) and _NODE_1 not in str(error.value)
    assert redacted


@pytest.mark.parametrize("prefix", "xtyzuv")
def test_reject_extended_private_prefixes(prefix: str) -> None:
    # Recognizable prefixes on deliberately invalid data, not serialized private keys.
    token = prefix + "prv-invalid"
    assert_private(bitcoin.parse_xpub, token)
    assert_private(bitcoin.parse_descriptor, f"wpkh([12345678]{token})#invalid")
    assert_private(bitcoin.descriptor_checksum, f"wpkh({token})")


@pytest.mark.parametrize(
    ("prefix", "size"), [("5", 51), ("K", 52), ("L", 52), ("9", 51), ("c", 52)]
)
def test_reject_wif_shape(prefix: str, size: int) -> None:
    token = prefix + "1" * (size - 1)
    assert_private(bitcoin.parse_xpub, token)
    assert_private(bitcoin.parse_descriptor, f"wsh(multi(1,{_NODE_1},[12345678]{token}))")


def test_reject_mnemonic_shape() -> None:
    for size in (12, 15, 18, 21, 24):
        text = " ".join(["placeholder"] * size)
        assert_private(bitcoin.parse_descriptor, text)
        assert_private(bitcoin.parse_xpub, text)
        assert_private(bitcoin.descriptor_checksum, text)


@pytest.mark.parametrize("step", ["1'", "1h", "1H", "*'", "*h", "*H", "2147483648", "4294967295"])
def test_reject_hardened_descriptor_paths(step: str) -> None:
    assert_private(bitcoin.parse_descriptor, f"wpkh({_NODE_1}/{step})")


def assert_private(parse: Callable[[str], object], text: str) -> None:
    with pytest.raises(bitcoin.PrivateMaterialError) as error:
        parse(text)
    redacted = text not in str(error.value) and _NODE_1 not in str(error.value)
    assert redacted


def test_reject_hardened_public_indices() -> None:
    with pytest.raises(bitcoin.PrivateMaterialError, match=r"^Hardened public derivation"):
        bitcoin.parse_xpub(_NODE_1).derive(1 << 31)
    with pytest.raises(bitcoin.PrivateMaterialError, match=r"^Hardened public derivation"):
        bitcoin.derive_addresses(f"pkh({_NODE_1}/*)", 0, 1 << 31)


@pytest.mark.parametrize(("start", "end"), [(-1, 0), (3, 2), (0, 1)])
def test_static_descriptor_rejects_nonzero_range(start: int, end: int) -> None:
    with pytest.raises(bitcoin.DescriptorError, match="Invalid descriptor range"):
        bitcoin.derive_addresses(f"pkh({_G})", start, end)


@pytest.mark.parametrize(
    ("source", "hexdigest"),
    [
        (b"", "9c1185a5c5e9fc54612808977ee8f548b2258d31"),
        (b"abc", "8eb208f7e05d987a9b044a8e98c6b087f15a0bfc"),
        (b"1234567890" * 8, "9b752e45573d4b39f4dbd3323cab82bf63326bfb"),
    ],
)
def test_ripemd160_fallback_vectors(source: bytes, hexdigest: str) -> None:
    # RIPEMD-160 authors' test vectors, including a two-block message.
    assert bitcoin._ripemd160(source).hex() == hexdigest


def test_hash160_falls_back_without_ripemd160(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: object) -> None:
        raise ValueError("RIPEMD-160 unavailable")

    monkeypatch.setattr(bitcoin.hashlib, "new", unavailable)
    assert bitcoin._hash160(bytes.fromhex(_G)).hex() == "751e76e8199196d454941c45d1b3a323f1433bd6"


@settings(max_examples=20)
@given(st.integers(0, 1000), st.integers(0, 2), st.sampled_from(["pkh", "wpkh", "tr"]))
def test_checksum_round_trip_and_derivation_determinism(
    start: int, span: int, wrapper: str
) -> None:
    text = f"{wrapper}({_NODE_1}/{start}/*)"
    checksum = bitcoin.descriptor_checksum(text)
    parsed = bitcoin.parse_descriptor(text + "#" + checksum)
    expected = bitcoin.derive_addresses(text, start, start + span)
    assert bitcoin.derive_addresses(parsed, start, start + span) == expected
    replacement = "q" if checksum[-1] != "q" else "p"
    with pytest.raises(bitcoin.DescriptorError, match="Invalid descriptor checksum"):
        bitcoin.parse_descriptor(text + "#" + checksum[:-1] + replacement)


def test_sources_contain_no_private_keys_or_mnemonic_literals() -> None:
    backend = Path(__file__).resolve().parents[2]
    private_key = re.compile(r"[xtyzuv]prv[1-9A-HJ-NP-Za-km-z]{107}")
    word = re.compile("[a-z]{3,8}")
    counts = {12, 15, 18, 21, 24}
    for folder in (backend / "app", backend / "tests"):
        for path in folder.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert not private_key.search(node.value), (
                        f"Private key literal in {path}:{node.lineno}"
                    )
                    words = node.value.split()
                elif isinstance(node, (ast.List, ast.Tuple)):
                    words = [
                        item.value
                        if isinstance(item, ast.Constant) and isinstance(item.value, str)
                        else ""
                        for item in node.elts
                    ]
                else:
                    continue
                assert not (len(words) in counts and all(word.fullmatch(item) for item in words)), (
                    f"Mnemonic-shaped literal in {path}:{node.lineno}"
                )
