"""Bounded FLV packet framing for the recording remuxer's private stdin.

Packets retain their original bytes and timestamps. A cancelled reader can
discard its pending partial packet without exposing that fragment to FFmpeg.
No files, network connections, credentials or process lifecycle are owned here.
"""
from __future__ import annotations


class FlvPacketError(ValueError):
    def __init__(self):
        super().__init__("直播 FLV 媒体包不完整或格式无效")


class FlvPackets:
    def __init__(self):
        self._buffer = bytearray()
        self._header = False

    def feed(self, chunk):
        """Yield complete header/tags; retain at most one incomplete packet.

        Callers must fully consume each iterator before feeding another chunk.
        FLV's 24-bit payload length bounds a pending tag to less than 16 MiB;
        header extensions are limited to 64 KiB and input chunks to 64 KiB.
        """
        if not isinstance(chunk, bytes) or len(chunk) > 65536:
            raise FlvPacketError()
        self._buffer.extend(chunk)
        while True:
            data = self._buffer
            if not self._header:
                if len(data) < 9:
                    return
                offset = int.from_bytes(data[5:9], "big")
                if (data[:4] != b"FLV\x01" or data[4] & ~5
                        or not 9 <= offset <= 65536):
                    raise FlvPacketError()
                length = offset + 4
                if len(data) < length:
                    return
                if data[offset:length] != b"\0\0\0\0":
                    raise FlvPacketError()
                self._header = True
            else:
                if len(data) < 11:
                    return
                if data[0] not in (8, 9, 18) or data[8:11] != b"\0\0\0":
                    raise FlvPacketError()
                size = int.from_bytes(data[1:4], "big")
                length = 11 + size + 4
                if len(data) < length:
                    return
                if int.from_bytes(data[length - 4:length], "big") != 11 + size:
                    raise FlvPacketError()
            packet = bytes(data[:length])
            del data[:length]
            yield packet

    def finish(self):
        """A natural EOF must be complete; cancellation deliberately skips this."""
        if not self._header or self._buffer:
            raise FlvPacketError()
