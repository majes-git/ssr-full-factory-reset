"""Pre-seed the onboarding configuration of the new image.

On the first boot of a fresh image-based (IBU) install, the
128T-hardware-bootstrapper reads ``/etc/128T-hardware-bootstrapper/
onboarding-config.json`` and onboards the router without operator input:
to a conductor (``mode: conductor-managed``) or to Mist
(``mode: mist-managed``), optionally with a static IP address on one
interface. The OTP ISO customizer
(github.com/majes-git/t128-customize-otp-iso-image) puts this file onto the
installed root from the ISO's post-install hook. This module writes the same
file directly into the freshly unpacked image.

Generated keys (same names as the ISO customizer):

    mode               conductor-managed | mist-managed
    conductor-hosts    [ip, ...]  (max. 2, HA)
    registration-code  Mist registration code
    name               router name
    interface-name     interface for the static configuration
    node-ip            address/prefix, e.g. 192.0.2.10/24
    node-gateway       gateway address
    dns-servers        [ip, ...]
"""

import ipaddress
import json
import os

from ssr_full_factory_reset.util import LOG, ResetError

CONFIG_PATH = os.environ.get("SSR_FR_ONBOARDING_PATH",
                             "/etc/128T-hardware-bootstrapper/onboarding-config.json")
MAX_CONDUCTORS = 2


def add_arguments(parser):
    g = parser.add_argument_group(
        "onboarding (written to {} in the new image)".format(CONFIG_PATH))
    mode = g.add_mutually_exclusive_group()
    mode.add_argument("--conductor", "-c", action="append", metavar="HOST",
                      help="onboard to this conductor (repeat for an HA pair, max. 2)")
    mode.add_argument("--mist", action="store_true",
                      help="onboard to Mist (implied by --registration-code)")
    mode.add_argument("--onboarding", metavar="FILE",
                      help="use this onboarding-config.json; the options below override its keys")
    g.add_argument("--registration-code", "-r", metavar="CODE", help="Mist registration code")
    g.add_argument("--router-name", metavar="NAME", help="router name")
    g.add_argument("--interface", "--int", metavar="NAME",
                   help="interface for the static IP configuration")
    g.add_argument("--ip", "--ip-address", dest="node_ip", metavar="ADDR/PREFIX",
                   help="static address with prefix length, e.g. 192.0.2.10/24 (needs --interface)")
    g.add_argument("--gateway", "--gw", metavar="ADDR", help="default gateway (needs --ip)")
    g.add_argument("--dns-server", "--dns", action="append", metavar="ADDR",
                   help="DNS server (repeatable, needs --ip)")


def _ip(value, what):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        raise ResetError("{}: '{}' is not a valid IP address".format(what, value))


def build_config(opts):
    """Return the onboarding config as a dict, or ``None`` if not requested.

    Raises ResetError for inconsistent options, before anything is written.
    """
    conductor = getattr(opts, "conductor", None)
    onboarding = getattr(opts, "onboarding", None)
    code = getattr(opts, "registration_code", None)
    mist = getattr(opts, "mist", False) or bool(code)
    interface = getattr(opts, "interface", None)
    node_ip = getattr(opts, "node_ip", None)
    gateway = getattr(opts, "gateway", None)
    dns = getattr(opts, "dns_server", None) or []
    name = getattr(opts, "router_name", None)

    if code and conductor:
        raise ResetError("--registration-code is for Mist and cannot be combined with --conductor")
    if not (conductor or mist or onboarding):
        if interface or node_ip or gateway or dns or name:
            raise ResetError("static IP/router name options need --conductor, --mist, "
                             "--registration-code or --onboarding")
        return None
    if node_ip and not interface:
        raise ResetError("--ip needs --interface")
    if (gateway or dns) and not node_ip:
        raise ResetError("--gateway and --dns-server need --ip")

    if onboarding:
        try:
            with open(onboarding) as fh:
                config = json.load(fh)
        except (OSError, IOError, ValueError) as exc:
            raise ResetError("cannot read onboarding config {}: {}".format(onboarding, exc))
        if not isinstance(config, dict):
            raise ResetError("{} does not contain a JSON object".format(onboarding))
        if code:
            config["mode"] = "mist-managed"
    elif conductor:
        if len(conductor) > MAX_CONDUCTORS:
            raise ResetError("at most {} conductors (HA pair) are supported".format(MAX_CONDUCTORS))
        config = {"mode": "conductor-managed", "conductor-hosts": list(conductor)}
    else:
        config = {"mode": "mist-managed"}

    if code:
        config["registration-code"] = code
    if name:
        config["name"] = name
    if interface:
        config["interface-name"] = interface
    if node_ip:
        if "/" not in node_ip:
            raise ResetError("--ip needs a prefix length, e.g. {}/24".format(node_ip))
        try:
            iface = ipaddress.ip_interface(node_ip)
        except ValueError:
            raise ResetError("--ip: '{}' is not a valid address/prefix".format(node_ip))
        config["node-ip"] = node_ip
        if gateway:
            gw = _ip(gateway, "--gateway")
            if gw.version != iface.version or gw not in iface.network:
                raise ResetError("gateway {} is not in the network {} of --ip".format(gw, iface.network))
            config["node-gateway"] = gateway
        if dns:
            config["dns-servers"] = [str(_ip(d, "--dns-server")) for d in dns]

    if config.get("mode") not in ("conductor-managed", "mist-managed"):
        LOG.warning("onboarding config has mode %r (expected conductor-managed or mist-managed)",
                    config.get("mode"))
    return config


def render(config):
    return json.dumps(config, indent=2, sort_keys=True) + "\n"


def describe(config):
    if not config:
        return "no (bootstrapper asks / uses defaults)"
    parts = [config.get("mode", "?")]
    if config.get("conductor-hosts"):
        parts.append("conductor " + ", ".join(config["conductor-hosts"]))
    if config.get("registration-code"):
        parts.append("registration code set")
    if config.get("node-ip"):
        parts.append("{} {}{}".format(config.get("interface-name"), config["node-ip"],
                                      " gw " + config["node-gateway"] if config.get("node-gateway") else ""))
    elif config.get("interface-name"):
        parts.append("interface " + config["interface-name"])
    return ", ".join(parts)


def install(root, config):
    """Write the onboarding config into the image mounted at ``root``."""
    path = os.path.join(root, CONFIG_PATH.lstrip("/"))
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d, 0o755)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(render(config))
    os.chmod(tmp, 0o600)  # may contain the Mist registration code
    os.rename(tmp, path)
    LOG.info("onboarding config written to %s in the new image (%s)", CONFIG_PATH, describe(config))
