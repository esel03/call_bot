"""Fail closed unless loopback is the only active network interface."""
from pathlib import Path
import socket


def check_network():
    names = {name for _, name in socket.if_nameindex()}
    if "lo" not in names:
        raise RuntimeError("Missing loopback")
    # LinuxKit creates inactive tunnel devices even with Docker network_mode: none.
    # Do not accept a Docker bridge, an attached NIC or any tunnel marked IFF_UP.
    tunnels = {"tunl0", "gre0", "gretap0", "erspan0", "ip_vti0", "ip6_vti0",
               "sit0", "ip6tnl0", "ip6gre0"}
    for name in names - {"lo"}:
        if name not in tunnels or int((Path("/sys/class/net") / name / "flags").read_text(), 0) & 1:
            raise RuntimeError("Expected network_mode: none")
