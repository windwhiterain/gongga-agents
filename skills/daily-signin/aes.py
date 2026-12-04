"""AES-128/256 with the standard library: the block cipher, CBC decryption and GCM.

# Why this file exists

Both credential stores this skill reads are encrypted with AES, and the interpreter a
scheduled task runs under has no third-party package: Trae encrypts its login state with
AES-128-CBC and WorkBuddy encrypts its token with AES-256-GCM. The cipher therefore
travels with the skill rather than being installed beside it.

# Contract

- `cbc_decrypt(key, iv, data)` removes PKCS#7 padding and returns the plaintext.
- `gcm_decrypt(key, nonce, ciphertext, tag, aad)` verifies the tag first and raises
  `ValueError` when it does not match: unverified plaintext is never returned.
- The S-box and its inverse are computed from GF(2^8) arithmetic at import, not
  transcribed: a table copied by hand is a table that can be copied wrong.
"""

INVERSE_MODULUS = 0x1B


def _multiply(left, right):
    """Multiply two bytes in GF(2^8) modulo x^8 + x^4 + x^3 + x + 1."""
    result = 0
    for _ in range(8):
        if right & 1:
            result ^= left
        high = left & 0x80
        left = (left << 1) & 0xFF
        if high:
            left ^= INVERSE_MODULUS
        right >>= 1
    return result


def _tables():
    """The exponential and logarithm tables of the field's generator, then both S-boxes."""
    exponent = [0] * 512
    logarithm = [0] * 256
    value = 1
    for power in range(255):
        exponent[power] = value
        logarithm[value] = power
        value = _multiply(value, 3)
    for power in range(255, 512):
        exponent[power] = exponent[power - 255]

    def rotate(byte, places):
        return ((byte << places) | (byte >> (8 - places))) & 0xFF

    forward = bytearray(256)
    for byte in range(256):
        inverse = 0 if byte == 0 else exponent[255 - logarithm[byte]]
        forward[byte] = (inverse ^ rotate(inverse, 1) ^ rotate(inverse, 2)
                         ^ rotate(inverse, 3) ^ rotate(inverse, 4) ^ 0x63)
    backward = bytearray(256)
    for byte in range(256):
        backward[forward[byte]] = byte
    return bytes(forward), bytes(backward)


SBOX, INVERSE_SBOX = _tables()
def _round_constants():
    """The round constants: 1, then doubling in GF(2^8), as long as a 256-bit key asks."""
    constants = [1]
    while len(constants) < 14:
        constants.append(_multiply(constants[-1], 2))
    return tuple(constants)


ROUND_CONSTANTS = _round_constants()


def _expand_key(key):
    """The key schedule: `(rounds + 1)` 16-byte round keys, one after another.

    # Contract

    The schedule's recurrence runs per key word, so the word count a key has decides
    where the SubWord step lands: at every whole word count of the key, and for a
    256-bit key also at word four.
    """
    length = len(key)
    if length not in (16, 24, 32):
        raise ValueError(f"an AES key is 16, 24 or 32 bytes, not {length}")
    rounds = {16: 10, 24: 12, 32: 14}[length]
    key_words = length // 4
    words = [list(key[at:at + 4]) for at in range(0, length, 4)]
    total = 4 * (rounds + 1)
    for index in range(len(words), total):
        word = list(words[index - 1])
        if index % key_words == 0:
            word = word[1:] + word[:1]
            word = [SBOX[byte] for byte in word]
            word[0] ^= ROUND_CONSTANTS[index // key_words - 1]
        elif key_words > 6 and index % key_words == 4:
            word = [SBOX[byte] for byte in word]
        words.append([left ^ right for left, right in zip(words[index - key_words], word)])
    schedule = bytearray()
    for word in words:
        schedule.extend(word)
    return bytes(schedule), rounds


def _mix_columns(state):
    for column in range(4):
        start = column * 4
        a0, a1, a2, a3 = state[start:start + 4]
        state[start] = _multiply(a0, 2) ^ _multiply(a1, 3) ^ a2 ^ a3
        state[start + 1] = a0 ^ _multiply(a1, 2) ^ _multiply(a2, 3) ^ a3
        state[start + 2] = a0 ^ a1 ^ _multiply(a2, 2) ^ _multiply(a3, 3)
        state[start + 3] = _multiply(a0, 3) ^ a1 ^ a2 ^ _multiply(a3, 2)


def _inverse_mix_columns(state):
    for column in range(4):
        start = column * 4
        a0, a1, a2, a3 = state[start:start + 4]
        state[start] = _multiply(a0, 14) ^ _multiply(a1, 11) ^ _multiply(a2, 13) ^ _multiply(a3, 9)
        state[start + 1] = _multiply(a0, 9) ^ _multiply(a1, 14) ^ _multiply(a2, 11) ^ _multiply(a3, 13)
        state[start + 2] = _multiply(a0, 13) ^ _multiply(a1, 9) ^ _multiply(a2, 14) ^ _multiply(a3, 11)
        state[start + 3] = _multiply(a0, 11) ^ _multiply(a1, 13) ^ _multiply(a2, 9) ^ _multiply(a3, 14)


def _shift_rows(state):
    for row in range(1, 4):
        row_bytes = [state[row + 4 * column] for column in range(4)]
        row_bytes = row_bytes[row:] + row_bytes[:row]
        for column in range(4):
            state[row + 4 * column] = row_bytes[column]


def _inverse_shift_rows(state):
    for row in range(1, 4):
        row_bytes = [state[row + 4 * column] for column in range(4)]
        row_bytes = row_bytes[-row:] + row_bytes[:-row]
        for column in range(4):
            state[row + 4 * column] = row_bytes[column]


def _add_round_key(state, schedule, round_number):
    start = round_number * 16
    for offset in range(16):
        state[offset] ^= schedule[start + offset]


def encrypt_block(key, block):
    """One 16-byte block through the forward cipher: what GCM's counter mode needs."""
    schedule, rounds = _expand_key(key)
    state = bytearray(block)
    _add_round_key(state, schedule, 0)
    for round_number in range(1, rounds):
        for offset in range(16):
            state[offset] = SBOX[state[offset]]
        _shift_rows(state)
        _mix_columns(state)
        _add_round_key(state, schedule, round_number)
    for offset in range(16):
        state[offset] = SBOX[state[offset]]
    _shift_rows(state)
    _add_round_key(state, schedule, rounds)
    return bytes(state)


def decrypt_block(key, block):
    """One 16-byte block through the inverse cipher: what CBC decryption needs."""
    schedule, rounds = _expand_key(key)
    state = bytearray(block)
    _add_round_key(state, schedule, rounds)
    for round_number in range(rounds - 1, 0, -1):
        _inverse_shift_rows(state)
        for offset in range(16):
            state[offset] = INVERSE_SBOX[state[offset]]
        _add_round_key(state, schedule, round_number)
        _inverse_mix_columns(state)
    _inverse_shift_rows(state)
    for offset in range(16):
        state[offset] = INVERSE_SBOX[state[offset]]
    _add_round_key(state, schedule, 0)
    return bytes(state)


def cbc_decrypt(key, iv, data, strip_padding=True):
    """AES in CBC mode, decrypting only, with PKCS#7 removed unless told not to."""
    if len(data) % 16:
        raise ValueError(f"CBC data is whole blocks of 16 bytes, not {len(data)}")
    if len(iv) != 16:
        raise ValueError(f"a CBC IV is 16 bytes, not {len(iv)}")
    plaintext = bytearray()
    previous = iv
    for start in range(0, len(data), 16):
        block = data[start:start + 16]
        decrypted = decrypt_block(key, block)
        plaintext.extend(left ^ right for left, right in zip(decrypted, previous))
        previous = block
    if not strip_padding:
        return bytes(plaintext)
    pad = plaintext[-1] if plaintext else 0
    if pad < 1 or pad > 16 or plaintext[-pad:] != bytes([pad]) * pad:
        raise ValueError("the plaintext does not end in PKCS#7 padding")
    return bytes(plaintext[:-pad])


def _multiply_in_field(left, right):
    """Multiply two 128-bit blocks in GF(2^128), the field GHASH is defined over."""
    result = 0
    modulus = 0xE1000000000000000000000000000000
    for bit in range(128):
        if (right >> (127 - bit)) & 1:
            result ^= left
        if left & 1:
            left = (left >> 1) ^ modulus
        else:
            left >>= 1
    return result


def _ghash(key_block, data):
    """GHASH of `data`, whose length is a whole number of blocks."""
    value = 0
    factor = int.from_bytes(key_block, "big")
    for start in range(0, len(data), 16):
        value = _multiply_in_field(value ^ int.from_bytes(data[start:start + 16], "big"), factor)
    return value.to_bytes(16, "big")


def _pad_to_block(data):
    remainder = len(data) % 16
    return data if remainder == 0 else data + b"\x00" * (16 - remainder)


def gcm_decrypt(key, nonce, ciphertext, tag, aad=b""):
    """AES-GCM decryption, with the tag checked before any plaintext is returned."""
    if len(nonce) != 12:
        raise ValueError(f"this GCM nonce is 12 bytes, not {len(nonce)}")
    hash_key = encrypt_block(key, b"\x00" * 16)
    j0 = nonce + b"\x00\x00\x00\x01"
    lengths = (len(aad) * 8).to_bytes(8, "big") + (len(ciphertext) * 8).to_bytes(8, "big")
    expected = _ghash(hash_key, _pad_to_block(aad) + _pad_to_block(ciphertext) + lengths)
    authentication = bytes(left ^ right for left, right in zip(expected, encrypt_block(key, j0)))
    if authentication != tag:
        raise ValueError("the GCM tag does not match: the key is wrong or the data changed")

    plaintext = bytearray()
    counter = int.from_bytes(j0, "big")
    for start in range(0, len(ciphertext), 16):
        counter = (counter & ~0xFFFFFFFF) | ((counter + 1) & 0xFFFFFFFF)
        keystream = encrypt_block(key, counter.to_bytes(16, "big"))
        block = ciphertext[start:start + 16]
        plaintext.extend(left ^ right for left, right in zip(block, keystream))
    return bytes(plaintext)
