"""Frame envelope tests (no hardware)."""

from alfred2mqtt.protocol import frames


def test_build_plaintext_frame():
    payload = bytes(range(16))
    f = frames.build(0x06, payload)
    assert len(f) == 20
    assert f[0] == 0                      # not encrypted
    assert f[3] == 0x06                    # opcode
    assert f[2] == sum(payload) & 0xFF     # checksum over plaintext
    assert f[4:20] == payload


def test_build_pads_short_payload():
    f = frames.build(0x01, b"\x01\x02")
    assert f[4:20] == b"\x01\x02" + b"\x00" * 14
    assert f[2] == 0x03


def test_build_encrypted_sets_flag_and_keeps_plaintext_checksum():
    plain = bytes([5] * 16)
    wire = bytes([9] * 16)
    f = frames.build(0x03, plain, wire_payload=wire)
    assert f[0] & frames.FLAG_ENCRYPTED
    assert f[2] == (5 * 16) & 0xFF         # checksum still over plaintext
    assert f[4:20] == wire


def test_parse_roundtrip():
    f = frames.build(0x12, bytes([1]))
    p = frames.parse(f)
    assert p.opcode == 0x12
    assert p.encrypted is False
    assert p.checksum == 1


def test_checksum_ok():
    plain = bytes([7] * 16)
    wire = bytes([0] * 16)
    p = frames.parse(frames.build(0x03, plain, wire_payload=wire))
    assert frames.checksum_ok(p, plain)
    assert not frames.checksum_ok(p, bytes([8] * 16))


def test_tsn_default_zero_and_set():
    # offset 1 defaults to 0, but a non-zero TSN is required for real commands
    payload = bytes(range(16))
    assert frames.build(0x01, payload)[1] == 0
    f = frames.build(0x01, payload, seq=0x2A)
    assert f[1] == 0x2A
    # TSN does not disturb the checksum (offset 2 covers the payload only)
    assert f[2] == sum(payload) & 0xFF
    assert frames.parse(f).tsn == 0x2A


def test_tsn_counter_skips_zero_and_wraps():
    c = frames.TsnCounter()
    assert c.next() == 1
    assert [c.next() for _ in range(3)] == [2, 3, 4]
    c._v = 0xFF
    assert c.next() == 1          # wraps 255 -> 1, never 0
    assert all(c.next() != 0 for _ in range(600))


def test_ack_frame_matches_app():
    # B0.b.h(tsn, 0): zeros except the echoed TSN at offset 1, opcode 0x00
    f = frames.ack_frame(0x2C)
    assert len(f) == 20 and f[1] == 0x2C
    assert f[0] == 0 and f[2] == 0 and f[3] == 0 and f[4:] == b"\x00" * 16
