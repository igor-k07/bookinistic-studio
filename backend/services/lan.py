"""Discover reachable IPv4 addresses on local Ethernet and Wi-Fi adapters."""

from __future__ import annotations

import ctypes as c
import logging
import re
import socket
import sys
from ctypes import wintypes as w
from ipaddress import IPv4Address, IPv4Network

logger = logging.getLogger(__name__)
_LAN_NETWORKS = tuple(
    IPv4Network(prefix) for prefix in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


class _IfAddrs(c.Structure):
    pass


_IfAddrs._fields_ = [
    ("next", c.POINTER(_IfAddrs)),
    ("name", c.c_char_p),
    ("flags", c.c_uint),
    ("address", c.c_void_p),
    ("netmask", c.c_void_p),
    ("destination", c.c_void_p),
    ("data", c.c_void_p),
]


def _mac_addresses() -> list[IPv4Address]:
    libc = c.CDLL(None, use_errno=True)
    head = c.POINTER(_IfAddrs)()
    if libc.getifaddrs(c.byref(head)):
        raise OSError(c.get_errno(), "getifaddrs")
    addresses = []
    try:
        current = head
        while current:
            row = current.contents
            current = row.next
            # enN is macOS Ethernet/Wi-Fi. IFF_UP and IFF_RUNNING must both be set.
            if not row.address or not re.fullmatch(rb"en[0-9]+", row.name) or row.flags & 0x41 != 0x41:
                continue
            sockaddr = c.string_at(row.address, 2)
            if sockaddr[0] >= 8 and sockaddr[1] == socket.AF_INET:
                addresses.append(IPv4Address(c.string_at(row.address + 4, 4)))
    finally:
        libc.freeifaddrs(head)
    return addresses


# Windows SDK structures used by GetIfTable2 and GetIpAddrTable.
class _IfRow(c.Structure):
    _fields_ = [
        ("luid", c.c_uint64),
        ("index", w.ULONG),
        ("guid", c.c_uint32 * 4),
        ("alias", w.WCHAR * 257),
        ("description", w.WCHAR * 257),
        ("physical_address_length", w.ULONG),
        ("physical_address", c.c_ubyte * 32),
        ("permanent_address", c.c_ubyte * 32),
        ("mtu", w.ULONG),
        ("type", w.ULONG),
        ("tunnel_type", c.c_int),
        ("media_type", c.c_int),
        ("physical_medium_type", c.c_int),
        ("access_type", c.c_int),
        ("direction_type", c.c_int),
        ("interface_flags", c.c_ubyte),
        ("oper_status", c.c_int),
        ("admin_status", c.c_int),
        ("media_connect_state", c.c_int),
        ("network_guid", c.c_uint32 * 4),
        ("connection_type", c.c_int),
        ("counters", c.c_uint64 * 20),
    ]


class _IfTable(c.Structure):
    _fields_ = [("count", w.ULONG), ("rows", _IfRow * 1)]


class _IPRow(c.Structure):
    _fields_ = [
        ("address", c.c_ubyte * 4),
        ("index", w.ULONG),
        ("mask", w.ULONG),
        ("broadcast", w.ULONG),
        ("reassembly_size", w.ULONG),
        ("unused", w.USHORT),
        ("type", w.USHORT),
    ]


class _IPTable(c.Structure):
    _fields_ = [("count", w.ULONG), ("rows", _IPRow * 1)]


def _windows_addresses() -> list[IPv4Address]:
    api = c.WinDLL("iphlpapi")
    table = c.POINTER(_IfTable)()
    result = api.GetIfTable2(c.byref(table))
    if result:
        raise c.WinError(result)
    try:
        rows = (_IfRow * table.contents.count).from_address(c.addressof(table.contents.rows))
        # Ethernet or Wi-Fi, no tunnel, hardware interface flag, operationally up.
        indexes = {
            row.index for row in rows
            if row.type in (6, 71) and row.tunnel_type == 0
            and row.interface_flags & 1 and row.oper_status == 1
        }
    finally:
        api.FreeMibTable(table)

    size = w.ULONG()
    result = api.GetIpAddrTable(None, c.byref(size), False)
    for _ in range(3):
        if result != 122:  # ERROR_INSUFFICIENT_BUFFER (table can grow between calls)
            break
        buffer = c.create_string_buffer(size.value)
        result = api.GetIpAddrTable(buffer, c.byref(size), False)
        if result == 0:
            count = w.ULONG.from_buffer(buffer).value
            rows = (_IPRow * count).from_buffer(buffer, _IPTable.rows.offset)
            return [IPv4Address(bytes(row.address)) for row in rows if row.index in indexes]
    raise c.WinError(result)


def lan_urls(host: str, port: int) -> list[str]:
    discover = {"darwin": _mac_addresses, "win32": _windows_addresses}.get(sys.platform)
    if discover is None or host in ("127.0.0.1", "localhost", "::1"):
        return []
    try:
        addresses = discover()
    except OSError:
        logger.warning("Could not enumerate LAN adapters", exc_info=True)
        return []

    return [
        f"http://{address}:{port}"
        for address in sorted(set(addresses))
        if (host == "0.0.0.0" or host == str(address))
        and any(address in network for network in _LAN_NETWORKS)
    ]
