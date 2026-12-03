"""Streaming validation for the CRC32 OAS subset written by this application."""
import hashlib
import os
from pathlib import Path
import struct
import zlib


def verify_crc(path, stop=None):
    return _verify(path, stop)


def verify_crc_and_sha256(path, stop=None):
    digest = hashlib.sha256()
    return digest.hexdigest() if _verify(path, stop, digest) else None


def _verify(path, stop, digest=None):
    with Path(path).open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        if size < 280:
            return False
        if stream.read(13) != b'%SEMI-OASIS\r\n':
            return False
        stream.seek(-256, 2)
        end = stream.read()
        if len(end) != 256 or end[0] != 2 or end[-5] != 1:
            return False
        stream.seek(0)
        left, crc = size - 4, 0
        while left:
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止OAS校验')
            data = stream.read(min(left, 1024 * 1024))
            if not data:
                return False
            left -= len(data)
            crc = zlib.crc32(data, crc)
            if digest is not None:
                digest.update(data)
        checksum = stream.read(4)
        if checksum != end[-4:] or crc != struct.unpack('<I', checksum)[0] or stream.read(1):
            return False
        if digest is not None:
            digest.update(checksum)
    return True
