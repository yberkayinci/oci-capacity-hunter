"""OCI Capacity Hunter — grab an Oracle Cloud instance the moment capacity frees up.

Oracle's Always Free ARM (Ampere A1) shapes are heavily contested: launching one
usually fails with "Out of host capacity" for hours or days. Capacity does free
up, but only in short windows, so catching it by hand means refreshing the
console all day.

This tool does the waiting for you. It rotates through availability domains and
shape configurations, retries on a polite schedule, backs off when the API rate
limits it, and stops as soon as an instance is created — printing the public IP
and a ready-to-use SSH command.

Usage:
    python hunter.py discover      # inspect your tenancy, fill in config.toml
    python hunter.py run --dry-run # validate config without launching
    python hunter.py run           # hunt until an instance is created
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import oci

LOG_FORMAT = "%(asctime)s  %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%H:%M:%S")
log = logging.getLogger("hunter")


# ============================================================== configuration
@dataclass(frozen=True)
class ShapeConfig:
    """One flex-shape sizing to try. Listed best-first in the config file."""

    ocpus: float
    memory_gb: float

    def __str__(self) -> str:
        return f"{self.ocpus:g}c/{self.memory_gb:g}GB"


@dataclass(frozen=True)
class Settings:
    compartment_id: str
    subnet_id: str
    image_id: str
    ssh_public_key: str
    availability_domains: tuple[str, ...]
    shape: str
    shape_configs: tuple[ShapeConfig, ...]
    display_name: str
    boot_volume_gb: int
    attempt_interval: float
    throttle_backoff: float
    assign_public_ip: bool


def load_settings(path: Path) -> Settings:
    """Read and validate config.toml."""
    if not path.is_file():
        raise SystemExit(
            f"Config not found: {path}\n"
            "Copy config.example.toml to config.toml and fill it in "
            "(run `python hunter.py discover` to find the values)."
        )

    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    instance = raw.get("instance", {})
    hunting = raw.get("hunting", {})

    required = ("compartment_id", "subnet_id", "image_id", "ssh_public_key_path")
    missing = [key for key in required if not instance.get(key)]
    if missing:
        raise SystemExit(f"Missing required [instance] keys in {path}: {', '.join(missing)}")

    key_path = Path(instance["ssh_public_key_path"]).expanduser()
    if not key_path.is_file():
        raise SystemExit(f"SSH public key not found: {key_path}")
    ssh_public_key = key_path.read_text(encoding="utf-8").strip()
    if not ssh_public_key.startswith(("ssh-", "ecdsa-")):
        raise SystemExit(
            f"{key_path} does not look like an SSH *public* key. "
            "Point ssh_public_key_path at the .pub file."
        )

    shape_configs = tuple(
        ShapeConfig(ocpus=float(item["ocpus"]), memory_gb=float(item["memory_gb"]))
        for item in hunting.get("shape_configs", [{"ocpus": 1, "memory_gb": 6}])
    )
    if not shape_configs:
        raise SystemExit("[hunting] needs at least one shape_configs entry.")

    return Settings(
        compartment_id=instance["compartment_id"],
        subnet_id=instance["subnet_id"],
        image_id=instance["image_id"],
        ssh_public_key=ssh_public_key,
        availability_domains=tuple(hunting.get("availability_domains", ())),
        shape=instance.get("shape", "VM.Standard.A1.Flex"),
        shape_configs=shape_configs,
        display_name=instance.get("display_name", "capacity-hunter-instance"),
        boot_volume_gb=int(instance.get("boot_volume_gb", 50)),
        attempt_interval=float(hunting.get("attempt_interval_seconds", 45)),
        throttle_backoff=float(hunting.get("throttle_backoff_seconds", 300)),
        assign_public_ip=bool(instance.get("assign_public_ip", True)),
    )


# ================================================================ error kinds
def is_capacity_error(exc: oci.exceptions.ServiceError) -> bool:
    """No free hardware right now — expected, just try elsewhere."""
    blob = f"{exc.code} {exc.message}".lower()
    return "capacity" in blob or exc.code in ("OutOfCapacity", "OutOfHostCapacity")


def is_throttle_error(exc: oci.exceptions.ServiceError) -> bool:
    """HTTP 429 — we are asking too often, so slow down (not a failure)."""
    return exc.status == 429 or exc.code in ("TooManyRequests", "LimitExceeded")


def short_ad(availability_domain: str) -> str:
    """'oqDo:EU-FRANKFURT-1-AD-2' -> 'AD-2' for readable logs."""
    _, _, tail = availability_domain.partition("AD-")
    return f"AD-{tail}" if tail else availability_domain


# ===================================================================== hunter
def discover(oci_config: dict, shape: str) -> None:
    """Print the OCIDs needed to fill in config.toml.

    Deliberately independent of config.toml — this is what you run *before*
    you have one.
    """
    identity = oci.identity.IdentityClient(oci_config)
    network = oci.core.VirtualNetworkClient(oci_config)
    compute = oci.core.ComputeClient(oci_config)
    tenancy_id = oci_config["tenancy"]

    tenancy = identity.get_tenancy(tenancy_id).data
    print(f"\nTenancy: {tenancy.name}")
    print(f"compartment_id = \"{tenancy_id}\"   # root compartment\n")

    print("Availability domains")
    for ad in identity.list_availability_domains(compartment_id=tenancy_id).data:
        print(f"  {ad.name}")

    print("\nSubnets  (pick a PUBLIC one so the instance is reachable)")
    for subnet in network.list_subnets(compartment_id=tenancy_id).data:
        kind = "private" if subnet.prohibit_public_ip_on_vnic else "PUBLIC"
        print(f"  [{kind:7}] {subnet.display_name}")
        print(f"            {subnet.id}")

    print(f"\nImages for shape {shape}  (newest first)")
    images = compute.list_images(
        compartment_id=tenancy_id,
        shape=shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    for image in images[:10]:
        print(f"  {image.display_name}")
        print(f"    {image.id}")
    print()


class CapacityHunter:
    def __init__(self, settings: Settings, oci_config: dict) -> None:
        self.settings = settings
        self.compute = oci.core.ComputeClient(oci_config)
        self.network = oci.core.VirtualNetworkClient(oci_config)
        self.identity = oci.identity.IdentityClient(oci_config)
        self.tenancy_id = oci_config["tenancy"]

    # ------------------------------------------------------------------ run
    def run(self, dry_run: bool = False) -> int:
        settings = self.settings
        ads = settings.availability_domains or tuple(
            ad.name
            for ad in self.identity.list_availability_domains(
                compartment_id=self.tenancy_id
            ).data
        )

        log.info("OCI Capacity Hunter starting")
        log.info("Target      : %s  (%s)", settings.display_name, settings.shape)
        log.info("Domains     : %s", ", ".join(short_ad(a) for a in ads))
        log.info("Sizes       : %s", ", ".join(str(c) for c in settings.shape_configs))
        log.info("Pace        : one attempt every %.0fs", settings.attempt_interval)

        if dry_run:
            log.info("Dry run — configuration is valid, no instance will be launched.")
            return 0

        attempts = 0
        throttles = 0
        started = datetime.now()
        first = True

        while True:
            for shape_config in settings.shape_configs:
                for ad in ads:
                    if first:
                        first = False
                    else:
                        time.sleep(settings.attempt_interval)

                    attempts += 1
                    label = f"#{attempts:<4} {shape_config} {short_ad(ad)}"

                    try:
                        instance = self._launch(ad, shape_config)
                    except oci.exceptions.ServiceError as exc:
                        if is_capacity_error(exc):
                            log.info("%s : no capacity", label)
                            continue
                        if is_throttle_error(exc):
                            throttles += 1
                            log.warning(
                                "%s : rate limited (429), backing off %.0fs [%d so far]",
                                label, settings.throttle_backoff, throttles,
                            )
                            time.sleep(settings.throttle_backoff)
                            continue
                        log.error("Fatal API error %s %s: %s", exc.status, exc.code, exc.message)
                        log.error("This is not a capacity problem — stopping.")
                        return 1
                    except Exception as exc:  # transient network/DNS trouble
                        log.warning("%s : unexpected error, continuing (%s)", label, exc)
                        continue

                    self._report_success(instance, shape_config, ad, attempts, started)
                    return 0

    # -------------------------------------------------------------- internals
    def _launch(self, availability_domain: str, shape_config: ShapeConfig):
        settings = self.settings
        details = oci.core.models.LaunchInstanceDetails(
            compartment_id=settings.compartment_id,
            availability_domain=availability_domain,
            display_name=settings.display_name,
            shape=settings.shape,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=shape_config.ocpus, memory_in_gbs=shape_config.memory_gb
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=settings.image_id,
                boot_volume_size_in_gbs=settings.boot_volume_gb,
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=settings.subnet_id,
                assign_public_ip=settings.assign_public_ip,
            ),
            metadata={"ssh_authorized_keys": settings.ssh_public_key},
        )
        return self.compute.launch_instance(details).data

    def _wait_for_public_ip(self, instance_id: str, timeout: float = 300) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(5)
            try:
                attachments = self.compute.list_vnic_attachments(
                    compartment_id=self.settings.compartment_id, instance_id=instance_id
                ).data
                if attachments:
                    vnic = self.network.get_vnic(attachments[0].vnic_id).data
                    if vnic.public_ip:
                        return vnic.public_ip
                state = self.compute.get_instance(instance_id).data.lifecycle_state
                if state in ("TERMINATED", "TERMINATING"):
                    return None
            except oci.exceptions.ServiceError:
                continue
        return None

    def _report_success(self, instance, shape_config, availability_domain, attempts, started):
        elapsed = timedelta(seconds=int((datetime.now() - started).total_seconds()))
        bar = "=" * 62
        log.info(bar)
        log.info("CAPTURED after %d attempts in %s", attempts, elapsed)
        log.info("Shape       : %s  %s", self.settings.shape, shape_config)
        log.info("Domain      : %s", availability_domain)
        log.info("Instance    : %s", instance.id)
        log.info("Waiting for the public IP to be assigned...")

        ip = self._wait_for_public_ip(instance.id)
        log.info(bar)
        if ip:
            log.info("PUBLIC IP   : %s", ip)
            log.info("SSH         : ssh -i <your-private-key> <user>@%s", ip)
            log.info("              (user is 'ubuntu' on Ubuntu images, 'opc' on Oracle Linux)")
        else:
            log.info("Instance created, but no public IP yet — check the OCI console.")
        log.info(bar)


# ======================================================================== cli
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hunter",
        description="Keep retrying an OCI instance launch until capacity frees up.",
    )
    parser.add_argument(
        "command", choices=("run", "discover"),
        help="'discover' lists the OCIDs for your config; 'run' starts hunting.",
    )
    parser.add_argument(
        "-c", "--config", type=Path, default=Path("config.toml"),
        help="Path to config.toml (default: ./config.toml)",
    )
    parser.add_argument(
        "--oci-config", type=Path, default=None,
        help="Path to the OCI SDK config (default: ~/.oci/config)",
    )
    parser.add_argument(
        "--profile", default="DEFAULT", help="Profile inside the OCI config file",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Validate configuration and exit without launching anything.",
    )
    parser.add_argument(
        "--shape", default="VM.Standard.A1.Flex",
        help="Shape to list images for in 'discover' (default: VM.Standard.A1.Flex)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    oci_config = oci.config.from_file(
        file_location=str(args.oci_config) if args.oci_config else oci.config.DEFAULT_LOCATION,
        profile_name=args.profile,
    )
    oci.config.validate_config(oci_config)

    if args.command == "discover":
        discover(oci_config, args.shape)
        return 0

    settings = load_settings(args.config)
    return CapacityHunter(settings, oci_config).run(dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log.info("Stopped by user.")
        sys.exit(130)
