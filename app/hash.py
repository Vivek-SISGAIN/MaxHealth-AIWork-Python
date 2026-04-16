import base64
import os
import hashlib

def hash_password(password: str) -> str:
    prf = 1  # HMACSHA256
    iter_count = 10000
    salt_size = 16
    subkey_length = 32

    salt = os.urandom(salt_size)

    subkey = hashlib.pbkdf2_hmac(
        'sha256',
        password.encode('utf-8'),
        salt,
        iter_count,
        dklen=subkey_length
    )

    output = bytearray()
    output.append(0x01)
    output += prf.to_bytes(4, 'big')
    output += iter_count.to_bytes(4, 'big')
    output += salt_size.to_bytes(4, 'big')
    output += salt
    output += subkey

    return base64.b64encode(output).decode('utf-8')


print(hash_password("rT7@Lp!9Zx#4VmQ2"))