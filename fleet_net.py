"""Find the devices on this computer's network and say, in plain words, what each one is
likely to be and whether it can join the fleet.

How: knock on a few well-known TCP ports of every address in the local /24 network (this also
makes every awake device answer ARP), then read the ARP table for the ones that answered nothing.
Device types are GUESSES from which ports answer; phones that use a private Wi-Fi address and
answer on no port can only be called "probably a phone or tablet".

Nothing here logs in to, changes, or installs anything on another device.
"""

import asyncio
import ipaddress
import re
import socket
import subprocess
import sys
import time

PORTS = {62078: "iphone-sync", 445: "windows-files", 139: "netbios", 3389: "remote-desktop",
         548: "mac-files", 7000: "airplay", 22: "ssh", 631: "printing", 9100: "printing-raw",
         515: "printing-lpd", 8008: "cast", 8009: "cast", 1900: "upnp", 53: "dns", 80: "web", 443: "web-tls",
         5555: "android-debug", 9000: "fleet-router"}

STATE = {"at": 0.0, "running": False, "hosts": [], "subnet": None, "took_s": None}


def own_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def gateway_ip():
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True, timeout=3).stdout
            m = re.search(r"gateway:\s*(\S+)", out)
        elif sys.platform == "win32":
            out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"Default Gateway[ .]*:\s*(\d+\.\d+\.\d+\.\d+)", out)
        else:
            out = subprocess.run(["ip", "route"], capture_output=True, text=True, timeout=3).stdout
            m = re.search(r"default via (\S+)", out)
        return m.group(1) if m else None
    except Exception:
        return None


def arp_table():
    """{ip: mac} of devices this computer has recently exchanged packets with."""
    out = {}
    try:
        text = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return out
    for line in text.splitlines():
        ip = re.search(r"(\d+\.\d+\.\d+\.\d+)", line)
        mac = re.search(r"([0-9a-fA-F]{1,2}[:-]){5}[0-9a-fA-F]{1,2}", line)
        if ip and mac and "incomplete" not in line:
            norm = ":".join(p.zfill(2) for p in re.split("[:-]", mac.group(0).lower()))
            if norm not in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"):
                out[ip.group(1)] = norm
    return out


def private_mac(mac):
    """Phones and newer laptops use a random ('private') Wi-Fi address: the 2nd bit of the 1st byte is set."""
    try:
        return bool(int(mac.split(":")[0], 16) & 0b10)
    except (ValueError, AttributeError, IndexError):
        return False


async def _probe(ip, port, timeout):
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
        w.close()
        return True
    except ConnectionRefusedError:
        return None                       # the device is there, the port is closed
    except Exception:
        return False


def _name(ip):
    try:
        return socket.gethostbyaddr(ip)[0].split(".")[0]
    except Exception:
        return ""


def classify(h, gateway, me):
    """(kind, can it join, reason, action) for one host."""
    p, ip = set(h["open"]), h["ip"]
    if ip == me:
        return ("This computer (the fleet router)", "in", "Runs the fleet router.", None)
    if ip == gateway:
        return ("Wi-Fi router", "no", "This is the box that runs the Wi-Fi network. It cannot run apps.", None)
    if 62078 in p:
        return ("iPhone or iPad", "chat",
                "Phones and tablets cannot run the AI models (too little memory; iOS does not allow background "
                "servers). They can use the fleet: give it chat access.", "chat")
    if 5555 in p:
        return ("Android device", "chat", "Phones cannot run the AI models, but can use them: give it chat access.",
                "chat")
    if p & {631, 9100, 515}:
        return ("Printer", "no", "A printer cannot run software.", None)
    if p & {8008, 8009}:
        return ("TV or streaming stick", "no", "TVs and streaming sticks cannot run the fleet software.", None)
    if p & {445, 139, 3389}:
        return ("Windows PC", "install",
                "A computer without Fleet Helper. Open the join page on it once to install Fleet Helper; "
                "then it appears in the list above and you can invite it.", "join")
    if 548 in p or (7000 in p and 22 in p):
        return ("Mac", "install",
                "A computer without Fleet Helper. Open the join page on it once to install Fleet Helper; "
                "then it appears in the list above and you can invite it.", "join")
    if 7000 in p:
        return ("Mac or Apple TV", "install",
                "If this is a Mac: open the join page on it to install Fleet Helper. An Apple TV cannot join.", "join")
    if p & {80, 443, 1900, 53}:
        return ("Smart device", "no",
                "Answers only like a gadget (camera, speaker, plug, TV). Such devices cannot run the fleet software.",
                None)
    if private_mac(h.get("mac")):
        return ("Probably a phone or tablet", "chat",
                "It hides its identity (private Wi-Fi address) and answered on no port, which is typical for phones. "
                "If it is a phone: give it chat access. If it is a laptop: open the join page on it.", "chat")
    return ("Unknown device", "unknown",
            "It answered on no common port, so its type is unknown. If it is a computer, open the join page on it "
            "to install Fleet Helper.", "join")


async def scan(timeout=0.6, concurrency=120):
    me = own_ip()
    net = ipaddress.ip_network(me + "/24", strict=False)
    gw = gateway_ip()
    sem = asyncio.Semaphore(concurrency)
    found = {}

    async def knock(ip, port):
        async with sem:
            r = await _probe(ip, port, timeout)
        if r is not False:                    # open (True) or refused (None): the device exists
            found.setdefault(ip, set())
            if r:
                found[ip].add(port)

    t0 = time.time()
    await asyncio.gather(*(knock(str(ip), port) for ip in net.hosts() for port in PORTS))
    arp = await asyncio.to_thread(arp_table)
    inside = {str(x) for x in net.hosts()}
    for ip in arp:
        if ip in inside:
            found.setdefault(ip, set())
    names = dict(zip(found, await asyncio.gather(*(asyncio.to_thread(_name, ip) for ip in found))))
    hosts = []
    for ip, ports in found.items():
        h = {"ip": ip, "open": sorted(ports), "mac": arp.get(ip), "name": names.get(ip, "")}
        kind, can, reason, action = classify(h, gw, me)
        h.update(kind=kind, can_join=can, reason=reason, action=action, private_mac=private_mac(h["mac"]))
        hosts.append(h)
    hosts.sort(key=lambda h: tuple(int(x) for x in h["ip"].split(".")))
    STATE.update(at=time.time(), hosts=hosts, subnet=str(net), took_s=round(time.time() - t0, 1), gateway=gw, me=me)
    return hosts


async def scan_in_background():
    if STATE["running"]:
        return
    STATE["running"] = True
    try:
        await scan()
    finally:
        STATE["running"] = False
