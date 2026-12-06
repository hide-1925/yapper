"""完全オフライン動作のための仕掛け。

1. Hugging Face 系ライブラリをオフラインモードに固定する環境変数を、
   faster_whisper を import する前に設定する。
2. （任意）Python の socket に関所を設け、ループバック以外への接続・名前解決を
   例外にする。万一どこかのライブラリが外部通信しようとしても、送信前に止まる。
   ネイティブコード内の通信までは止められないが、本アプリが使う
   CTranslate2 / onnxruntime / PortAudio はいずれも通信しない。
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import threading

log = logging.getLogger(__name__)

OFFLINE_ENV = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "HF_DATASETS_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
    "DO_NOT_TRACK": "1",
}


class NetworkBlockedError(OSError):
    """オフラインガードが外部通信を止めたときの例外。"""


def apply_offline_env() -> None:
    for k, v in OFFLINE_ENV.items():
        os.environ[k] = v


_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}


def _is_loopback_host(host) -> bool:
    if host is None:
        return True  # getaddrinfo(None, port) はローカルのワイルドカード
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    host = str(host).strip("[]").split("%", 1)[0]
    if host.lower() in _LOOPBACK_NAMES or host == "":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _address_allowed(family, address) -> bool:
    unix = getattr(socket, "AF_UNIX", None)
    if unix is not None and family == unix:
        return True
    if isinstance(address, tuple) and address:
        return _is_loopback_host(address[0])
    if isinstance(address, (str, bytes)):  # AF_UNIX のパス等
        return True
    return False


_installed = False
_lock = threading.Lock()
_blocked_count = 0


def blocked_count() -> int:
    return _blocked_count


def _blocked(what: str):
    global _blocked_count
    _blocked_count += 1
    log.error("オフラインガード: 外部への通信をブロックしました (%s)", what)
    return NetworkBlockedError(f"yapper offline guard: network access blocked ({what})")


def install_network_guard() -> None:
    """socket モジュールにパッチを当て、ループバック以外への通信を禁止する。"""
    global _installed
    with _lock:
        if _installed:
            return
        orig_connect = socket.socket.connect
        orig_connect_ex = socket.socket.connect_ex
        orig_sendto = socket.socket.sendto
        orig_getaddrinfo = socket.getaddrinfo
        orig_create_connection = socket.create_connection

        def connect(self, address):
            if not _address_allowed(self.family, address):
                raise _blocked(f"connect {address!r}")
            return orig_connect(self, address)

        def connect_ex(self, address):
            if not _address_allowed(self.family, address):
                raise _blocked(f"connect_ex {address!r}")
            return orig_connect_ex(self, address)

        def sendto(self, data, *args):
            address = args[-1] if args else None
            if address is not None and not _address_allowed(self.family, address):
                raise _blocked(f"sendto {address!r}")
            return orig_sendto(self, data, *args)

        def getaddrinfo(host, *args, **kwargs):
            if not _is_loopback_host(host):
                raise _blocked(f"getaddrinfo {host!r}")
            return orig_getaddrinfo(host, *args, **kwargs)

        def create_connection(address, *args, **kwargs):
            if not _is_loopback_host(address[0]):
                raise _blocked(f"create_connection {address!r}")
            return orig_create_connection(address, *args, **kwargs)

        socket.socket.connect = connect
        socket.socket.connect_ex = connect_ex
        socket.socket.sendto = sendto
        socket.getaddrinfo = getaddrinfo
        socket.create_connection = create_connection
        _installed = True
        log.info("オフラインガードを有効化しました（ループバック以外への通信を禁止）")


def guard_installed() -> bool:
    return _installed
