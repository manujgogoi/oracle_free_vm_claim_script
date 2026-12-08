#!/usr/bin/env python3
"""Automate Always Free OCI VM.Standard.A1.Flex virtual instance creation with retry."""

from __future__ import annotations

import argparse
import base64
import configparser
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
import getpass
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import signal
import smtplib
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Optional
import urllib.error
import urllib.request
import yaml

try:
    import oci
except ImportError:  # pragma: no cover - handled cleanly at runtime when oci is absent
    oci = None  # type: ignore[assignment]


LOGGER = logging.getLogger("oci_instance_creator")

ALWAYS_FREE_SHAPE = "VM.Standard.A1.Flex"
DEFAULT_OPERATING_SYSTEM = "Oracle Linux"
SPECIALIZED_IMAGE_MARKERS = ("-oke-", "-minimal-", "-gpu-", "-cloud-developer-")
DEFAULT_SSH_PUBLIC_KEY_PATH = "~/.ssh/id_ed25519.pub"
DEFAULT_SSH_PUBLIC_KEY_CANDIDATES = (
    "~/.ssh/id_ed25519.pub",
    "~/.ssh/id_rsa.pub",
    "~/.ssh/id_ecdsa.pub",
)
ALWAYS_FREE_OCPUS = 4.0
ALWAYS_FREE_MIN_MEMORY_GBS = 12.0
ALWAYS_FREE_MAX_MEMORY_GBS = 24.0
ALWAYS_FREE_MIN_BOOT_GBS = 47
ALWAYS_FREE_MAX_STORAGE_GBS = 200
ALWAYS_FREE_DEFAULT_BOOT_GBS = 50
ALWAYS_FREE_MAX_VPUS_PER_GB = 10

ACTIVE_INSTANCE_STATES = {"PROVISIONING", "STARTING", "RUNNING"}
NON_TERMINATED_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"}
TERMINATED_STATES = {"TERMINATED", "TERMINATING"}

RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}
RETRYABLE_ERROR_CODES = {"toomanyrequests", "internalerror", "serviceunavailable"}
CAPACITY_ERROR_SUBSTRINGS = ("out of capacity", "out of host capacity")


class ConfigError(Exception):
    """Raised when configuration or resource resolution is invalid."""


class PreflightError(Exception):
    """Raised when preflight Always Free or compatibility checks fail."""


@dataclass
class AuthConfig:
    mode: str = "config_file"
    config_file: str = "~/.oci/config"
    profile: str = "DEFAULT"
    user: Optional[str] = None
    tenancy: Optional[str] = None
    fingerprint: Optional[str] = None
    region: Optional[str] = None
    key_file: Optional[str] = None
    key_content: Optional[str] = None
    pass_phrase: Optional[str] = None


@dataclass
class InstanceConfig:
    compartment_id: str
    availability_domain: str
    display_name: str
    fault_domain: Optional[str] = None
    enforce_always_free: bool = True
    skip_if_exists: bool = True
    wait_for_running: bool = True


@dataclass
class ImageConfig:
    image_id: Optional[str] = None
    operating_system: Optional[str] = DEFAULT_OPERATING_SYSTEM
    operating_system_version: Optional[str] = None
    exclude_specialized: bool = True
    boot_volume_size_in_gbs: Optional[int] = ALWAYS_FREE_DEFAULT_BOOT_GBS
    boot_volume_vpus_per_gb: Optional[int] = None


@dataclass
class ShapeConfig:
    name: str = ALWAYS_FREE_SHAPE
    ocpus: float = ALWAYS_FREE_OCPUS
    memory_in_gbs: float = ALWAYS_FREE_MAX_MEMORY_GBS
    memory_fallback_gbs: list[float] = field(default_factory=list)
    baseline_ocpu_utilization: Optional[str] = None


@dataclass
class NetworkConfig:
    vcn_id: Optional[str] = None
    subnet_id: Optional[str] = None
    subnet_display_name: Optional[str] = None
    assign_public_ip: bool = True
    nsg_ids: list[str] = field(default_factory=list)


@dataclass
class AccessConfig:
    ssh_authorized_keys: str = ""
    user_data_b64: Optional[str] = None


@dataclass
class RetryConfig:
    interval_seconds: float = 60.0
    max_retries: int = 0
    jitter_seconds: float = 0.0


@dataclass
class LoggingConfig:
    level: str = "INFO"
    file: Optional[str] = "./oci_launch.log"
    attempts_file: Optional[str] = "./oci_attempts.jsonl"


@dataclass
class TelegramConfig:
    enabled: bool = False
    bot_token: Optional[str] = None
    chat_id: Optional[str] = None
    timeout_seconds: float = 15.0


@dataclass
class EmailConfig:
    enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    username: Optional[str] = None
    password: Optional[str] = None
    from_email: Optional[str] = None
    to_email: Optional[str] = None
    timeout_seconds: float = 15.0


@dataclass
class AppConfig:
    auth: AuthConfig
    instance: InstanceConfig
    image: ImageConfig
    shape: ShapeConfig
    network: NetworkConfig
    access: AccessConfig
    retry: RetryConfig
    logging: LoggingConfig
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    email: EmailConfig = field(default_factory=EmailConfig)


def _require_oci() -> Any:
    if oci is None:
        raise ConfigError(
            "The 'oci' Python SDK is not installed. Run 'pip install -r requirements.txt' first."
        )
    return oci


def _require_non_empty_str(mapping: dict[str, Any], key: str, section: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Missing or invalid '{section}.{key}' in configuration.")
    return value.strip()


def _optional_str(mapping: dict[str, Any], key: str) -> Optional[str]:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"Expected string for '{key}', got {type(value).__name__}.")
    stripped = value.strip()
    return stripped or None


def _optional_int(mapping: dict[str, Any], key: str) -> Optional[int]:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"Expected integer for '{key}', got {type(value).__name__}.")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f"Expected integer for '{key}', got float {value}.")
    return int(value)


def _optional_float(mapping: dict[str, Any], key: str) -> Optional[float]:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"Expected number for '{key}', got {type(value).__name__}.")
    return float(value)


def _read_text_file(path_str: str, label: str) -> str:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise ConfigError(f"{label} file not found: {path}")
    content = path.read_text(encoding="utf-8").strip()
    if not content:
        raise ConfigError(f"{label} file is empty: {path}")
    return content


def _reject_placeholder_ocid(value: Optional[str], field_name: str) -> None:
    if value and value.lower().endswith("..example"):
        hint = (
            " (or set image.image_id: null to auto-resolve Oracle Linux)"
            if field_name == "image.image_id"
            else ""
        )
        raise ConfigError(
            f"Placeholder OCID found in '{field_name}': '{value}'. "
            f"Replace it with a real OCID{hint}."
        )


def _dedupe_floats(values: Iterable[float]) -> list[float]:
    seen: set[float] = set()
    result: list[float] = []
    for val in values:
        if val not in seen:
            seen.add(val)
            result.append(val)
    return result


def validate_always_free_config(config: AppConfig) -> None:
    """Enforce Always Free VM.Standard.A1.Flex (4 OCPUs, 12-24 GB RAM) and storage rules."""
    if not config.instance.enforce_always_free:
        return

    if config.shape.name != ALWAYS_FREE_SHAPE:
        raise ConfigError(
            f"Always Free policy requires shape '{ALWAYS_FREE_SHAPE}', got '{config.shape.name}'. "
            "Pass --allow-paid or set instance.enforce_always_free=false to override."
        )

    if config.shape.ocpus != ALWAYS_FREE_OCPUS:
        raise ConfigError(
            f"Always Free policy requires shape.ocpus == {ALWAYS_FREE_OCPUS:g} "
            f"(got {config.shape.ocpus:g})."
        )

    candidates = config.shape.memory_fallback_gbs or [config.shape.memory_in_gbs]
    for mem in candidates:
        if mem < ALWAYS_FREE_MIN_MEMORY_GBS or mem > ALWAYS_FREE_MAX_MEMORY_GBS:
            raise ConfigError(
                f"Always Free policy requires memory between {ALWAYS_FREE_MIN_MEMORY_GBS:g} and "
                f"{ALWAYS_FREE_MAX_MEMORY_GBS:g} GB (got {mem:g} GB)."
            )

    boot_gb = config.image.boot_volume_size_in_gbs
    if boot_gb is not None and (
        boot_gb < ALWAYS_FREE_MIN_BOOT_GBS or boot_gb > ALWAYS_FREE_MAX_STORAGE_GBS
    ):
        raise ConfigError(
            f"Always Free boot_volume_size_in_gbs must be between {ALWAYS_FREE_MIN_BOOT_GBS} "
            f"and {ALWAYS_FREE_MAX_STORAGE_GBS} GB (got {boot_gb} GB)."
        )

    vpus = config.image.boot_volume_vpus_per_gb
    if vpus is not None and vpus > ALWAYS_FREE_MAX_VPUS_PER_GB:
        raise ConfigError(
            f"Always Free boot_volume_vpus_per_gb must be null or <= {ALWAYS_FREE_MAX_VPUS_PER_GB} "
            f"(got {vpus})."
        )


def load_env_file(env_path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file without overwriting existing env vars."""
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            quote = val[0]
            val = val[1:-1]
            if quote == '"':
                val = val.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, val)


def load_config(
    config_path: str | Path,
    *,
    interval_override: Optional[float] = None,
    max_retries_override: Optional[int] = None,
    log_file_override: Optional[str] = None,
    attempts_file_override: Optional[str] = None,
    allow_paid_override: bool = False,
    allow_any_os_override: bool = False,
) -> AppConfig:
    """Load, normalize, and validate YAML configuration with optional CLI overrides."""
    path = Path(config_path).expanduser()
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")

    load_env_file(path.resolve().parent / ".env")

    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)

    if not isinstance(raw, dict):
        raise ConfigError("Configuration file must contain a top-level YAML mapping.")

    auth_raw = raw.get("auth") or {}
    instance_raw = raw.get("instance") or {}
    image_raw = raw.get("image") or {}
    shape_raw = raw.get("shape") or {}
    network_raw = raw.get("network") or {}
    access_raw = raw.get("access") or {}
    retry_raw = raw.get("retry") or {}
    logging_raw = raw.get("logging") or {}
    telegram_raw = raw.get("telegram") or {}
    email_raw = raw.get("email") or {}

    auth_mode = (_optional_str(auth_raw, "mode") or "config_file").lower()
    if auth_mode not in {"config_file", "direct", "instance_principal"}:
        raise ConfigError(
            f"Unsupported auth.mode '{auth_mode}'. "
            "Use 'config_file', 'direct', or 'instance_principal'."
        )
    auth_user = (os.environ.get("OCI_USER") or "").strip() or _optional_str(auth_raw, "user")
    auth_tenancy = (os.environ.get("OCI_TENANCY") or "").strip() or _optional_str(
        auth_raw, "tenancy"
    )
    auth_fingerprint = (os.environ.get("OCI_FINGERPRINT") or "").strip() or _optional_str(
        auth_raw, "fingerprint"
    )
    auth_region = (os.environ.get("OCI_REGION") or "").strip() or _optional_str(
        auth_raw, "region"
    )
    auth_key_file = (os.environ.get("OCI_KEY_FILE") or "").strip() or _optional_str(
        auth_raw, "key_file"
    )
    auth_key_content = (os.environ.get("OCI_KEY_CONTENT") or "").strip() or _optional_str(
        auth_raw, "key_content"
    )
    auth_pass_phrase = (os.environ.get("OCI_KEY_PASSPHRASE") or "").strip() or _optional_str(
        auth_raw, "pass_phrase"
    )
    if auth_mode == "direct":
        missing_direct = [
            name
            for name, val in [
                ("user", auth_user),
                ("tenancy", auth_tenancy),
                ("fingerprint", auth_fingerprint),
                ("region", auth_region),
            ]
            if not val
        ]
        if not auth_key_file and not auth_key_content:
            missing_direct.append("key_file or key_content")
        if missing_direct:
            raise ConfigError(
                "auth.mode='direct' requires: " + ", ".join(missing_direct)
            )

    auth_cfg = AuthConfig(
        mode=auth_mode,
        config_file=_optional_str(auth_raw, "config_file") or "~/.oci/config",
        profile=_optional_str(auth_raw, "profile") or "DEFAULT",
        user=auth_user,
        tenancy=auth_tenancy,
        fingerprint=auth_fingerprint,
        region=auth_region,
        key_file=auth_key_file,
        key_content=auth_key_content,
        pass_phrase=auth_pass_phrase,
    )

    enforce_always_free = bool(instance_raw.get("enforce_always_free", True))
    if allow_paid_override:
        enforce_always_free = False

    instance_cfg = InstanceConfig(
        compartment_id=_require_non_empty_str(instance_raw, "compartment_id", "instance"),
        availability_domain=_require_non_empty_str(
            instance_raw, "availability_domain", "instance"
        ),
        display_name=_require_non_empty_str(instance_raw, "display_name", "instance"),
        fault_domain=_optional_str(instance_raw, "fault_domain"),
        enforce_always_free=enforce_always_free,
        skip_if_exists=bool(instance_raw.get("skip_if_exists", True)),
        wait_for_running=bool(instance_raw.get("wait_for_running", True)),
    )
    _reject_placeholder_ocid(instance_cfg.compartment_id, "instance.compartment_id")

    boot_gb = _optional_int(image_raw, "boot_volume_size_in_gbs")
    if boot_gb is not None and boot_gb <= 0:
        raise ConfigError("image.boot_volume_size_in_gbs must be positive.")
    vpus = _optional_int(image_raw, "boot_volume_vpus_per_gb")
    if vpus is not None and vpus < 0:
        raise ConfigError("image.boot_volume_vpus_per_gb cannot be negative.")
    if allow_any_os_override:
        operating_system: Optional[str] = None
    elif "operating_system" in image_raw:
        operating_system = _optional_str(image_raw, "operating_system")
    else:
        operating_system = DEFAULT_OPERATING_SYSTEM

    image_id_val = _optional_str(image_raw, "image_id")
    _reject_placeholder_ocid(image_id_val, "image.image_id")
    if not image_id_val and not operating_system:
        raise ConfigError(
            "Provide 'image.image_id' when 'image.operating_system' enforcement is disabled."
        )

    image_cfg = ImageConfig(
        image_id=image_id_val,
        operating_system=operating_system,
        operating_system_version=_optional_str(image_raw, "operating_system_version"),
        exclude_specialized=bool(image_raw.get("exclude_specialized", True)),
        boot_volume_size_in_gbs=boot_gb,
        boot_volume_vpus_per_gb=vpus,
    )

    shape_name = _optional_str(shape_raw, "name") or ALWAYS_FREE_SHAPE
    ocpus = _optional_float(shape_raw, "ocpus")
    if ocpus is None:
        ocpus = ALWAYS_FREE_OCPUS
    memory_in_gbs = _optional_float(shape_raw, "memory_in_gbs")
    if memory_in_gbs is None:
        memory_in_gbs = ALWAYS_FREE_MAX_MEMORY_GBS
    if ocpus <= 0 or memory_in_gbs <= 0:
        raise ConfigError("shape.ocpus and shape.memory_in_gbs must be positive numbers.")

    raw_fallback = shape_raw.get("memory_fallback_gbs") or []
    if not isinstance(raw_fallback, list):
        raise ConfigError("shape.memory_fallback_gbs must be a list of numbers.")
    fallback_vals: list[float] = []
    for item in raw_fallback:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or float(item) <= 0:
            raise ConfigError(f"Invalid entry in shape.memory_fallback_gbs: {item!r}")
        fallback_vals.append(float(item))
    fallback_vals = _dedupe_floats(fallback_vals)

    shape_cfg = ShapeConfig(
        name=shape_name,
        ocpus=ocpus,
        memory_in_gbs=memory_in_gbs,
        memory_fallback_gbs=fallback_vals,
        baseline_ocpu_utilization=_optional_str(shape_raw, "baseline_ocpu_utilization"),
    )

    vcn_id = _optional_str(network_raw, "vcn_id")
    subnet_id = _optional_str(network_raw, "subnet_id")
    _reject_placeholder_ocid(vcn_id, "network.vcn_id")
    _reject_placeholder_ocid(subnet_id, "network.subnet_id")
    if not vcn_id and not subnet_id:
        raise ConfigError("Specify at least one of 'network.subnet_id' or 'network.vcn_id'.")
    raw_nsgs = network_raw.get("nsg_ids") or []
    if not isinstance(raw_nsgs, list) or not all(
        isinstance(x, str) and x.strip() for x in raw_nsgs
    ):
        raise ConfigError("network.nsg_ids must be a list of non-empty OCID strings.")
    for nsg_id in raw_nsgs:
        _reject_placeholder_ocid(nsg_id.strip(), "network.nsg_ids")
    network_cfg = NetworkConfig(
        vcn_id=vcn_id,
        subnet_id=subnet_id,
        subnet_display_name=_optional_str(network_raw, "subnet_display_name"),
        assign_public_ip=bool(network_raw.get("assign_public_ip", True)),
        nsg_ids=[x.strip() for x in raw_nsgs],
    )

    ssh_key = _optional_str(access_raw, "ssh_authorized_keys")
    ssh_key_file = _optional_str(access_raw, "ssh_public_key_file")
    auto_generate_ssh = bool(access_raw.get("auto_generate_ssh_key", False))

    if not ssh_key:
        if ssh_key_file:
            key_path = Path(ssh_key_file).expanduser()
            if not key_path.is_file():
                if auto_generate_ssh:
                    _, _, ssh_key = generate_ssh_key_pair(key_path)
                else:
                    raise ConfigError(
                        f"SSH public key file not found: {key_path}. "
                        f"Run 'python create_oci_instance.py --setup-ssh --config {path}' "
                        "to generate it, or set access.auto_generate_ssh_key: true."
                    )
            else:
                ssh_key = _read_text_file(str(key_path), "SSH public key")
        else:
            for candidate in DEFAULT_SSH_PUBLIC_KEY_CANDIDATES:
                cand_path = Path(candidate).expanduser()
                if cand_path.is_file():
                    content = cand_path.read_text(encoding="utf-8").strip()
                    if content:
                        ssh_key = content
                        break
            if not ssh_key:
                if auto_generate_ssh:
                    default_pub = Path(DEFAULT_SSH_PUBLIC_KEY_PATH).expanduser()
                    _, _, ssh_key = generate_ssh_key_pair(default_pub)
                else:
                    raise ConfigError(
                        "No SSH public key configured or found in ~/.ssh/. "
                        f"Run 'python create_oci_instance.py --setup-ssh --config {path}' "
                        "to generate one, or set access.ssh_public_key_file / access.ssh_authorized_keys."
                    )

    user_data_b64: Optional[str] = None
    user_data_file = _optional_str(access_raw, "user_data_file")
    if user_data_file:
        ud_path = Path(user_data_file).expanduser()
        if not ud_path.is_file():
            raise ConfigError(f"user_data_file not found: {ud_path}")
        user_data_b64 = base64.b64encode(ud_path.read_bytes()).decode("ascii")

    access_cfg = AccessConfig(ssh_authorized_keys=ssh_key, user_data_b64=user_data_b64)

    interval = (
        interval_override
        if interval_override is not None
        else (_optional_float(retry_raw, "interval_seconds") or 60.0)
    )
    if interval <= 0:
        raise ConfigError("retry.interval_seconds must be greater than 0.")
    max_retries = (
        max_retries_override
        if max_retries_override is not None
        else (_optional_int(retry_raw, "max_retries") or 0)
    )
    if max_retries < 0:
        raise ConfigError("retry.max_retries cannot be negative.")
    jitter = _optional_float(retry_raw, "jitter_seconds") or 0.0
    if jitter < 0:
        raise ConfigError("retry.jitter_seconds cannot be negative.")
    retry_cfg = RetryConfig(
        interval_seconds=interval,
        max_retries=max_retries,
        jitter_seconds=jitter,
    )

    log_level = (_optional_str(logging_raw, "level") or "INFO").upper()
    if log_file_override is not None:
        log_file = log_file_override.strip() or None
    elif "file" in logging_raw:
        log_file = _optional_str(logging_raw, "file")
    else:
        log_file = "./oci_launch.log"

    if attempts_file_override is not None:
        attempts_file = attempts_file_override.strip() or None
    elif "attempts_file" in logging_raw:
        attempts_file = _optional_str(logging_raw, "attempts_file")
    else:
        attempts_file = "./oci_attempts.jsonl"

    logging_cfg = LoggingConfig(
        level=log_level,
        file=log_file,
        attempts_file=attempts_file,
    )

    tg_enabled = bool(telegram_raw.get("enabled", False))
    tg_token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip() or _optional_str(
        telegram_raw, "bot_token"
    )
    tg_chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip() or _optional_str(
        telegram_raw, "chat_id"
    )
    tg_timeout = _optional_float(telegram_raw, "timeout_seconds") or 15.0
    if tg_timeout <= 0:
        raise ConfigError("telegram.timeout_seconds must be greater than 0.")
    if tg_enabled and (not tg_token or not tg_chat_id):
        raise ConfigError(
            "Telegram is enabled, but bot_token or chat_id is missing. "
            "Set TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID or configure telegram.bot_token / telegram.chat_id."
        )
    telegram_cfg = TelegramConfig(
        enabled=tg_enabled,
        bot_token=tg_token,
        chat_id=tg_chat_id,
        timeout_seconds=tg_timeout,
    )

    email_enabled = bool(email_raw.get("enabled", False))
    email_host = _optional_str(email_raw, "smtp_host") or "smtp.gmail.com"
    email_port = _optional_int(email_raw, "smtp_port") or 587
    email_user = (
        (os.environ.get("SMTP_USERNAME") or os.environ.get("GMAIL_USER") or "").strip()
        or _optional_str(email_raw, "username")
    )
    email_pass = (
        (os.environ.get("SMTP_PASSWORD") or os.environ.get("GMAIL_APP_PASSWORD") or "").strip()
        or _optional_str(email_raw, "password")
    )
    email_from = (
        (os.environ.get("EMAIL_FROM") or "").strip()
        or _optional_str(email_raw, "from_email")
        or email_user
    )
    email_to = (
        (os.environ.get("EMAIL_TO") or "").strip()
        or _optional_str(email_raw, "to_email")
        or email_user
    )
    email_timeout = _optional_float(email_raw, "timeout_seconds") or 15.0
    if email_port <= 0:
        raise ConfigError("email.smtp_port must be greater than 0.")
    if email_timeout <= 0:
        raise ConfigError("email.timeout_seconds must be greater than 0.")
    if email_enabled and (not email_user or not email_pass or not email_to):
        raise ConfigError(
            "Email is enabled, but username, password, or to_email is missing. "
            "Set GMAIL_USER / GMAIL_APP_PASSWORD or configure email.username / email.password / email.to_email."
        )
    email_cfg = EmailConfig(
        enabled=email_enabled,
        smtp_host=email_host,
        smtp_port=email_port,
        username=email_user,
        password=email_pass,
        from_email=email_from,
        to_email=email_to,
        timeout_seconds=email_timeout,
    )

    app_cfg = AppConfig(
        auth=auth_cfg,
        instance=instance_cfg,
        image=image_cfg,
        shape=shape_cfg,
        network=network_cfg,
        access=access_cfg,
        retry=retry_cfg,
        logging=logging_cfg,
        telegram=telegram_cfg,
        email=email_cfg,
    )
    validate_always_free_config(app_cfg)
    return app_cfg


def configure_logging(cfg: LoggingConfig) -> None:
    """Configure root/module logger for console and optional file output."""
    level = getattr(logging, cfg.level, logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if cfg.file:
        log_path = Path(cfg.file).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


def _has_direct_credentials(auth: AuthConfig) -> bool:
    return bool(
        auth.user
        and auth.tenancy
        and auth.fingerprint
        and auth.region
        and (auth.key_file or auth.key_content)
    )


def verify_oci_key_fingerprint(oci_cfg: dict[str, Any]) -> None:
    """Verify the private key matches the configured OCI API fingerprint."""
    configured_fp = str(oci_cfg.get("fingerprint") or "").strip().lower()
    if not configured_fp:
        return

    if oci_cfg.get("key_content"):
        key_bytes = str(oci_cfg["key_content"]).encode("utf-8")
        key_source = "key_content"
    elif oci_cfg.get("key_file"):
        key_path = Path(str(oci_cfg["key_file"])).expanduser()
        if not key_path.is_file():
            raise ConfigError(f"OCI private key file not found: {key_path}")
        key_bytes = key_path.read_bytes()
        key_source = str(key_path)
    else:
        return

    from cryptography.hazmat.primitives import serialization

    pass_phrase = oci_cfg.get("pass_phrase")
    password = str(pass_phrase).encode("utf-8") if pass_phrase else None
    try:
        priv = serialization.load_pem_private_key(key_bytes, password=password)
        pub_pem = priv.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except Exception as exc:
        raise ConfigError(f"Failed to load OCI private key ({key_source}): {exc}") from exc

    actual_fp = compute_key_fingerprint(pub_pem)
    if actual_fp != configured_fp:
        raise ConfigError(
            f"OCI API key fingerprint mismatch: configured fingerprint '{configured_fp}' "
            f"does not match private key ({key_source}, derived fingerprint '{actual_fp}'). "
            "Update key_file or fingerprint in your OCI config."
        )


def _build_direct_oci_config(auth: AuthConfig, sdk: Any) -> dict[str, Any]:
    oci_cfg: dict[str, Any] = {
        "user": auth.user,
        "tenancy": auth.tenancy,
        "fingerprint": auth.fingerprint,
        "region": auth.region,
    }
    if auth.key_file:
        oci_cfg["key_file"] = str(Path(auth.key_file).expanduser())
    if auth.key_content:
        oci_cfg["key_content"] = auth.key_content.replace("\\n", "\n")
    if auth.pass_phrase:
        oci_cfg["pass_phrase"] = auth.pass_phrase
    try:
        sdk.config.validate_config(oci_cfg)
    except Exception as exc:
        raise ConfigError(f"Invalid direct OCI credentials: {exc}") from exc
    verify_oci_key_fingerprint(oci_cfg)
    return oci_cfg


def create_oci_clients(auth: AuthConfig) -> tuple[Any, Any, Any]:
    """Initialize Compute, VirtualNetwork, and Blockstorage OCI clients."""
    sdk = _require_oci()
    if auth.mode == "instance_principal":
        signer = sdk.auth.signers.InstancePrincipalsSecurityTokenSigner()
        oci_cfg: dict[str, Any] = {}
        return (
            sdk.core.ComputeClient(oci_cfg, signer=signer),
            sdk.core.VirtualNetworkClient(oci_cfg, signer=signer),
            sdk.core.BlockstorageClient(oci_cfg, signer=signer),
        )

    if auth.mode == "direct":
        oci_cfg = _build_direct_oci_config(auth, sdk)
        return (
            sdk.core.ComputeClient(oci_cfg),
            sdk.core.VirtualNetworkClient(oci_cfg),
            sdk.core.BlockstorageClient(oci_cfg),
        )

    config_path = Path(auth.config_file).expanduser()
    if not config_path.is_file():
        if _has_direct_credentials(auth):
            LOGGER.info(
                "OCI config file %s not found; using direct OCI credentials.",
                config_path,
            )
            oci_cfg = _build_direct_oci_config(auth, sdk)
        else:
            raise ConfigError(
                f"OCI config file not found at {config_path}. "
                "Run 'python create_oci_instance.py --setup-oci' to generate an API key and create "
                f"{config_path}, or configure auth.mode: direct / OCI_* environment variables."
            )
    else:
        try:
            oci_cfg = sdk.config.from_file(
                file_location=str(config_path), profile_name=auth.profile
            )
            sdk.config.validate_config(oci_cfg)
        except Exception as exc:
            raise ConfigError(
                f"Failed to load OCI config ({config_path}, profile={auth.profile}): {exc}"
            ) from exc
        verify_oci_key_fingerprint(oci_cfg)

    return (
        sdk.core.ComputeClient(oci_cfg),
        sdk.core.VirtualNetworkClient(oci_cfg),
        sdk.core.BlockstorageClient(oci_cfg),
    )


def compute_key_fingerprint(public_key_pem: bytes) -> str:
    """Compute OCI's colon-separated MD5 fingerprint from a PEM public key."""
    from cryptography.hazmat.primitives import serialization

    pub_key = serialization.load_pem_public_key(public_key_pem)
    der = pub_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    digest = hashlib.md5(der).hexdigest()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _restrict_private_key_permissions(private_path: Path) -> None:
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME")
            if user:
                subprocess.run(
                    ["icacls", str(private_path), "/inheritance:r", "/grant:r", f"{user}:F"],
                    check=False,
                    capture_output=True,
                )
        else:
            os.chmod(private_path, 0o600)
    except Exception:
        pass


def generate_oci_key_pair(
    output_dir: Path,
    key_name: str = "oci_api_key",
    passphrase: Optional[str] = None,
    overwrite: bool = False,
) -> tuple[Path, Path, str]:
    """Generate a 2048-bit RSA API signing key pair and return (priv, pub, fingerprint)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    output_dir.mkdir(parents=True, exist_ok=True)
    priv_path = output_dir / f"{key_name}.pem"
    pub_path = output_dir / f"{key_name}_public.pem"

    if (priv_path.exists() or pub_path.exists()) and not overwrite:
        raise ConfigError(
            f"Key file already exists in {output_dir} ({priv_path.name}). "
            "Pass overwrite=True or reuse the existing key."
        )

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encryption = (
        serialization.BestAvailableEncryption(passphrase.encode("utf-8"))
        if passphrase
        else serialization.NoEncryption()
    )
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    )
    pub_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    priv_path.write_bytes(priv_pem)
    _restrict_private_key_permissions(priv_path)
    pub_path.write_bytes(pub_pem)
    fingerprint = compute_key_fingerprint(pub_pem)
    return priv_path, pub_path, fingerprint


def generate_ssh_key_pair(
    public_key_path: Path,
    overwrite: bool = False,
) -> tuple[Path, Path, str]:
    """Generate an OpenSSH Ed25519 key pair and return (priv_path, pub_path, pub_key_str)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    pub_path = public_key_path.expanduser()
    if pub_path.name.endswith(".pub"):
        priv_path = pub_path.with_name(pub_path.name[:-4])
    else:
        priv_path = pub_path.with_name(f"{pub_path.name}.key")

    if (pub_path.exists() or priv_path.exists()) and not overwrite:
        raise ConfigError(
            f"SSH key already exists at {pub_path} / {priv_path}."
        )

    pub_path.parent.mkdir(parents=True, exist_ok=True)
    private_key = ed25519.Ed25519PrivateKey.generate()
    priv_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_bytes = (
        private_key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        + b"\n"
    )

    priv_path.write_bytes(priv_bytes)
    _restrict_private_key_permissions(priv_path)
    pub_path.write_bytes(pub_bytes)
    pub_str = pub_bytes.decode("utf-8").strip()
    return priv_path, pub_path, pub_str


def run_setup_ssh(config_path: str | Path = "oci_instance_config.yaml") -> int:
    """Generate an Ed25519 SSH key pair at the configured or default path."""
    target_pub = DEFAULT_SSH_PUBLIC_KEY_PATH
    cfg_file = Path(config_path).expanduser()
    if cfg_file.is_file():
        try:
            raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                access_raw = raw.get("access") or {}
                configured = _optional_str(access_raw, "ssh_public_key_file")
                if configured:
                    target_pub = configured
        except Exception:
            pass

    pub_path = Path(target_pub).expanduser()
    if pub_path.name.endswith(".pub"):
        priv_path = pub_path.with_name(pub_path.name[:-4])
    else:
        priv_path = pub_path.with_name(f"{pub_path.name}.key")

    if pub_path.is_file():
        pub_str = _read_text_file(str(pub_path), "SSH public key")
        print(f"SSH public key already exists: {pub_path}")
        print(pub_str)
        print(f"\nConnect later with: ssh -i {priv_path} opc@<PUBLIC_IP>")
        return 0

    priv_path, pub_path, pub_str = generate_ssh_key_pair(pub_path)
    print(f"Generated SSH private key: {priv_path}")
    print(f"Generated SSH public key:  {pub_path}")
    print(f"\nPublic key:\n{pub_str}")
    print(f"\nConnect later with: ssh -i {priv_path} opc@<PUBLIC_IP>")
    return 0


def write_oci_config_file(
    config_path: Path,
    profile: str,
    values: dict[str, str],
) -> None:
    """Create or update an OCI INI config file preserving other profiles."""
    parser = configparser.ConfigParser()
    if config_path.is_file():
        parser.read(config_path, encoding="utf-8")

    parser[profile] = values
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as handle:
        parser.write(handle)


def discover_oci_resources(oci_cfg: dict[str, Any]) -> None:
    """Print Availability Domains, Compartments, VCNs, and Subnets for easy YAML setup."""
    sdk = _require_oci()
    identity = sdk.identity.IdentityClient(oci_cfg)
    network = sdk.core.VirtualNetworkClient(oci_cfg)
    tenancy_id = oci_cfg["tenancy"]

    print("\n--- Availability Domains ---")
    ads = _list_all(identity.list_availability_domains, tenancy_id)
    for ad in ads:
        print(f"  {ad.name}")

    compartments: list[tuple[str, str]] = [(tenancy_id, "root (tenancy)")]
    try:
        sub_comps = _list_all(
            identity.list_compartments,
            tenancy_id,
            compartment_id_in_subtree=True,
            lifecycle_state="ACTIVE",
        )
        for comp in sub_comps:
            compartments.append((comp.id, getattr(comp, "name", "?")))
    except Exception as exc:
        print(f"  (Could not list sub-compartments: {exc})")

    print("\n--- Compartments & VCNs / Subnets ---")
    for comp_id, comp_name in compartments:
        try:
            vcns = _list_all(network.list_vcns, comp_id)
        except Exception:
            continue
        if not vcns:
            continue
        print(f"Compartment: {comp_name} -> {comp_id}")
        for vcn in vcns:
            print(f"  VCN: {getattr(vcn, 'display_name', '?')} -> {vcn.id}")
            try:
                subnets = _list_all(network.list_subnets, comp_id, vcn_id=vcn.id)
                for sub in subnets:
                    print(
                        f"    Subnet: {getattr(sub, 'display_name', '?')} -> {sub.id}"
                    )
            except Exception as exc:
                print(f"    (Failed to list subnets: {exc})")


def run_setup_oci_wizard(
    default_config_path: str = "~/.oci/config",
    default_profile: str = "DEFAULT",
) -> int:
    """Interactive onboarding wizard to generate API keys and write ~/.oci/config."""
    sdk = _require_oci()
    oci_dir = Path("~/.oci").expanduser()
    config_path = Path(default_config_path).expanduser()

    print("=== OCI Setup Wizard ===")
    profile = input(f"OCI config profile name [{default_profile}]: ").strip() or default_profile

    priv_path = oci_dir / "oci_api_key.pem"
    pub_path = oci_dir / "oci_api_key_public.pem"
    passphrase: Optional[str] = None

    if priv_path.exists() and pub_path.exists():
        choice = input(
            f"Found existing key pair in {oci_dir}. Reuse it? [Y/n]: "
        ).strip().lower()
        if choice in {"", "y", "yes"}:
            fingerprint = compute_key_fingerprint(pub_path.read_bytes())
        else:
            use_pw = input("Protect private key with a passphrase? [y/N]: ").strip().lower()
            if use_pw in {"y", "yes"}:
                passphrase = getpass.getpass("Enter passphrase: ")
            priv_path, pub_path, fingerprint = generate_oci_key_pair(
                oci_dir, passphrase=passphrase, overwrite=True
            )
    else:
        use_pw = input(
            "Protect private key with a passphrase? (leave N for unattended retry) [y/N]: "
        ).strip().lower()
        if use_pw in {"y", "yes"}:
            passphrase = getpass.getpass("Enter passphrase: ")
        priv_path, pub_path, fingerprint = generate_oci_key_pair(
            oci_dir, passphrase=passphrase, overwrite=True
        )

    pub_text = pub_path.read_text(encoding="utf-8").strip()
    print(f"\nPrivate key: {priv_path}")
    print(f"Public key:  {pub_path}")
    print(f"Fingerprint: {fingerprint}")
    print("\n--- Next: Add this Public Key in Oracle Cloud Console ---")
    print("1. Log in to https://cloud.oracle.com")
    print("2. Top-right Profile icon -> My Profile (or User Settings)")
    print("3. Resources -> API Keys -> Add API Key -> Paste Public Key")
    print("4. Paste the following public key and click Add:\n")
    print(pub_text)
    print("\n5. Copy the Tenancy OCID, User OCID, and Region from the Configuration File Preview.")

    user_ocid = input("\nUser OCID (ocid1.user.oc1..): ").strip()
    tenancy_ocid = input("Tenancy OCID (ocid1.tenancy.oc1..): ").strip()
    region = input("Region identifier (e.g. ap-hyderabad-1, us-ashburn-1): ").strip()

    if not passphrase and priv_path.exists():
        # In case existing key was reused and encrypted
        pass

    values = {
        "user": user_ocid,
        "fingerprint": fingerprint,
        "tenancy": tenancy_ocid,
        "region": region,
        "key_file": str(priv_path),
    }
    if passphrase:
        values["pass_phrase"] = passphrase

    write_oci_config_file(config_path, profile, values)
    try:
        loaded = sdk.config.from_file(file_location=str(config_path), profile_name=profile)
        sdk.config.validate_config(loaded)
    except Exception as exc:
        print(f"Saved {config_path}, but OCI validation failed: {exc}", file=sys.stderr)
        return 1

    print(f"\nSaved and validated OCI config at {config_path} (profile [{profile}]).")

    test_conn = input(
        "Test OCI connection and list Availability Domains / VCNs / Subnets now? [Y/n]: "
    ).strip().lower()
    if test_conn in {"", "y", "yes"}:
        try:
            discover_oci_resources(loaded)
        except Exception as exc:
            print(
                f"Could not connect yet (make sure you clicked 'Add' on the API key in Console): {exc}",
                file=sys.stderr,
            )
            return 1

    return 0


def _list_all(oci_call: Callable[..., Any], *args: Any, **kwargs: Any) -> list[Any]:
    """Fetch all pages from an OCI list API, falling back cleanly for simple mocks."""
    if oci is not None and hasattr(oci, "pagination"):
        response = oci.pagination.list_call_get_all_results(oci_call, *args, **kwargs)
        return list(response.data)
    return list(oci_call(*args, **kwargs).data)


def resolve_subnet_id(
    network_client: Any,
    compartment_id: str,
    network_cfg: NetworkConfig,
) -> str:
    """Resolve and validate the target subnet OCID from subnet_id and/or vcn_id."""
    if network_cfg.subnet_id:
        subnet = network_client.get_subnet(network_cfg.subnet_id).data
        if network_cfg.vcn_id and subnet.vcn_id != network_cfg.vcn_id:
            raise ConfigError(
                f"Subnet {network_cfg.subnet_id} belongs to VCN {subnet.vcn_id}, "
                f"not configured VCN {network_cfg.vcn_id}."
            )
        return subnet.id

    assert network_cfg.vcn_id is not None
    subnets = _list_all(
        network_client.list_subnets,
        compartment_id,
        vcn_id=network_cfg.vcn_id,
    )
    subnets = [
        s for s in subnets if getattr(s, "lifecycle_state", None) not in TERMINATED_STATES
    ]
    if network_cfg.subnet_display_name:
        subnets = [
            s
            for s in subnets
            if getattr(s, "display_name", None) == network_cfg.subnet_display_name
        ]

    if not subnets:
        filter_msg = (
            f" matching display_name='{network_cfg.subnet_display_name}'"
            if network_cfg.subnet_display_name
            else ""
        )
        raise ConfigError(
            f"No active subnets found in VCN {network_cfg.vcn_id}{filter_msg}."
        )
    if len(subnets) > 1:
        options = ", ".join(f"{getattr(s, 'display_name', '?')} ({s.id})" for s in subnets)
        raise ConfigError(
            f"Multiple subnets found in VCN {network_cfg.vcn_id}: {options}. "
            "Set network.subnet_id or network.subnet_display_name."
        )
    return subnets[0].id


def find_active_instance(
    compute_client: Any,
    compartment_id: str,
    display_name: str,
) -> Optional[Any]:
    """Return an active instance with display_name if one already exists."""
    instances = _list_all(
        compute_client.list_instances,
        compartment_id=compartment_id,
        display_name=display_name,
    )
    for inst in instances:
        if getattr(inst, "lifecycle_state", None) in ACTIVE_INSTANCE_STATES:
            return inst
    return None


def resolve_image_id(compute_client: Any, cfg: AppConfig) -> str:
    """Resolve and validate the target Oracle Linux image OCID."""
    if cfg.image.image_id:
        image = compute_client.get_image(cfg.image.image_id).data
        actual_os = getattr(image, "operating_system", None)
        actual_ver = getattr(image, "operating_system_version", None)
        if cfg.image.operating_system and actual_os != cfg.image.operating_system:
            raise PreflightError(
                f"Configured image '{getattr(image, 'display_name', cfg.image.image_id)}' "
                f"uses operating_system='{actual_os}', expected '{cfg.image.operating_system}'. "
                "Set image.operating_system=null or pass --allow-any-os to override."
            )
        if (
            cfg.image.operating_system_version
            and actual_ver != cfg.image.operating_system_version
        ):
            raise PreflightError(
                f"Configured image '{getattr(image, 'display_name', cfg.image.image_id)}' "
                f"uses version '{actual_ver}', expected '{cfg.image.operating_system_version}'."
            )
        LOGGER.info(
            "Using configured image: %s (%s %s, OCID: %s)",
            getattr(image, "display_name", cfg.image.image_id),
            actual_os or "?",
            actual_ver or "?",
            image.id,
        )
        return image.id

    target_os = cfg.image.operating_system or DEFAULT_OPERATING_SYSTEM
    list_kwargs: dict[str, Any] = {
        "compartment_id": cfg.instance.compartment_id,
        "operating_system": target_os,
        "shape": cfg.shape.name,
        "sort_by": "TIMECREATED",
        "sort_order": "DESC",
    }
    if cfg.image.operating_system_version:
        list_kwargs["operating_system_version"] = cfg.image.operating_system_version

    images = _list_all(compute_client.list_images, **list_kwargs)
    available = [
        img
        for img in images
        if getattr(img, "lifecycle_state", "AVAILABLE") in {None, "AVAILABLE"}
    ]
    if not available:
        ver_note = (
            f" version '{cfg.image.operating_system_version}'"
            if cfg.image.operating_system_version
            else ""
        )
        raise PreflightError(
            f"No available '{target_os}'{ver_note} images found for shape '{cfg.shape.name}' "
            f"in compartment {cfg.instance.compartment_id}."
        )

    candidates = available
    if cfg.image.exclude_specialized:
        standard = [
            img
            for img in available
            if not any(
                marker in str(getattr(img, "display_name", "")).lower()
                for marker in SPECIALIZED_IMAGE_MARKERS
            )
        ]
        if standard:
            candidates = standard

    chosen = candidates[0]
    LOGGER.info(
        "Auto-resolved image: %s (%s %s, OCID: %s)",
        getattr(chosen, "display_name", "?"),
        getattr(chosen, "operating_system", target_os),
        getattr(chosen, "operating_system_version", "?"),
        chosen.id,
    )
    return chosen.id


def verify_image_and_always_free_budget(
    compute_client: Any,
    blockstorage_client: Any,
    cfg: AppConfig,
    image_id: Optional[str] = None,
) -> None:
    """Verify image/shape compatibility and check live Always Free resource quotas."""
    target_image_id = image_id or cfg.image.image_id
    if not target_image_id:
        raise PreflightError("No image_id available for compatibility check.")

    image = compute_client.get_image(target_image_id).data
    supported_shapes = _list_all(
        compute_client.list_shapes,
        cfg.instance.compartment_id,
        image_id=target_image_id,
    )
    shape_names = {getattr(s, "shape", None) for s in supported_shapes}
    if cfg.shape.name not in shape_names:
        raise PreflightError(
            f"Image '{getattr(image, 'display_name', target_image_id)}' ({target_image_id}) "
            f"does not support shape '{cfg.shape.name}'. Supported shapes: {sorted(x for x in shape_names if x)}"
        )

    if not cfg.instance.enforce_always_free:
        return

    instances = _list_all(compute_client.list_instances, compartment_id=cfg.instance.compartment_id)
    used_a1_ocpus = 0.0
    used_a1_memory = 0.0
    for inst in instances:
        if getattr(inst, "lifecycle_state", None) in TERMINATED_STATES:
            continue
        if getattr(inst, "shape", None) == ALWAYS_FREE_SHAPE:
            sc = getattr(inst, "shape_config", None)
            if sc is not None:
                used_a1_ocpus += float(getattr(sc, "ocpus", 0.0) or 0.0)
                used_a1_memory += float(getattr(sc, "memory_in_gbs", 0.0) or 0.0)

    if used_a1_ocpus + cfg.shape.ocpus > ALWAYS_FREE_OCPUS:
        raise PreflightError(
            f"Always Free A1 OCPU limit exceeded: existing={used_a1_ocpus:g}, "
            f"requested={cfg.shape.ocpus:g}, cap={ALWAYS_FREE_OCPUS:g}."
        )

    candidates = cfg.shape.memory_fallback_gbs or [cfg.shape.memory_in_gbs]
    max_requested_mem = max(candidates)
    if used_a1_memory + max_requested_mem > ALWAYS_FREE_MAX_MEMORY_GBS:
        raise PreflightError(
            f"Always Free A1 memory limit exceeded: existing={used_a1_memory:g} GB, "
            f"requested={max_requested_mem:g} GB, cap={ALWAYS_FREE_MAX_MEMORY_GBS:g} GB."
        )

    boot_volumes = _list_all(
        blockstorage_client.list_boot_volumes,
        availability_domain=cfg.instance.availability_domain,
        compartment_id=cfg.instance.compartment_id,
    )
    block_volumes = _list_all(
        blockstorage_client.list_volumes,
        compartment_id=cfg.instance.compartment_id,
    )
    used_storage_gb = sum(
        int(getattr(vol, "size_in_gbs", 0) or 0)
        for vol in [*boot_volumes, *block_volumes]
        if getattr(vol, "lifecycle_state", None) not in TERMINATED_STATES
    )
    requested_boot_gb = cfg.image.boot_volume_size_in_gbs or ALWAYS_FREE_MIN_BOOT_GBS
    if used_storage_gb + requested_boot_gb > ALWAYS_FREE_MAX_STORAGE_GBS:
        raise PreflightError(
            f"Always Free storage limit exceeded: existing={used_storage_gb} GB, "
            f"requested={requested_boot_gb} GB, cap={ALWAYS_FREE_MAX_STORAGE_GBS} GB."
        )


def build_launch_details(
    cfg: AppConfig,
    subnet_id: str,
    memory_in_gbs: Optional[float] = None,
    image_id: Optional[str] = None,
) -> Any:
    """Construct OCI LaunchInstanceDetails from validated AppConfig."""
    sdk = _require_oci()
    models = sdk.core.models

    effective_memory = memory_in_gbs if memory_in_gbs is not None else cfg.shape.memory_in_gbs
    effective_image_id = image_id or cfg.image.image_id
    if not effective_image_id:
        raise ConfigError("Cannot build launch details without a resolved image_id.")

    source_kwargs: dict[str, Any] = {
        "source_type": "image",
        "image_id": effective_image_id,
    }
    if cfg.image.boot_volume_size_in_gbs is not None:
        source_kwargs["boot_volume_size_in_gbs"] = cfg.image.boot_volume_size_in_gbs
    if cfg.image.boot_volume_vpus_per_gb is not None:
        source_kwargs["boot_volume_vpus_per_gb"] = cfg.image.boot_volume_vpus_per_gb

    shape_config_kwargs: dict[str, Any] = {
        "ocpus": cfg.shape.ocpus,
        "memory_in_gbs": effective_memory,
    }
    if cfg.shape.baseline_ocpu_utilization:
        shape_config_kwargs["baseline_ocpu_utilization"] = cfg.shape.baseline_ocpu_utilization

    vnic_kwargs: dict[str, Any] = {
        "subnet_id": subnet_id,
        "assign_public_ip": cfg.network.assign_public_ip,
    }
    if cfg.network.nsg_ids:
        vnic_kwargs["nsg_ids"] = cfg.network.nsg_ids

    metadata: dict[str, str] = {"ssh_authorized_keys": cfg.access.ssh_authorized_keys}
    if cfg.access.user_data_b64:
        metadata["user_data"] = cfg.access.user_data_b64

    launch_kwargs: dict[str, Any] = {
        "compartment_id": cfg.instance.compartment_id,
        "availability_domain": cfg.instance.availability_domain,
        "display_name": cfg.instance.display_name,
        "shape": cfg.shape.name,
        "source_details": models.InstanceSourceViaImageDetails(**source_kwargs),
        "create_vnic_details": models.CreateVnicDetails(**vnic_kwargs),
        "metadata": metadata,
    }
    if cfg.shape.name.endswith(".Flex"):
        launch_kwargs["shape_config"] = models.LaunchInstanceShapeConfigDetails(
            **shape_config_kwargs
        )
    if cfg.instance.fault_domain:
        launch_kwargs["fault_domain"] = cfg.instance.fault_domain

    return models.LaunchInstanceDetails(**launch_kwargs)


def is_retryable_error(exc: BaseException) -> bool:
    """Return True if the OCI error is capacity-related or transient and should be retried."""
    if oci is not None and isinstance(exc, oci.exceptions.RequestException):
        return True

    service_error_cls = oci.exceptions.ServiceError if oci is not None else None
    is_service_error = (
        isinstance(exc, service_error_cls)
        if service_error_cls is not None
        else hasattr(exc, "status") and hasattr(exc, "code") and hasattr(exc, "message")
    )
    if not is_service_error:
        return False

    message = str(getattr(exc, "message", "") or "").lower()
    if any(phrase in message for phrase in CAPACITY_ERROR_SUBSTRINGS):
        return True

    status = getattr(exc, "status", None)
    if status in RETRYABLE_HTTP_STATUSES:
        return True

    code = str(getattr(exc, "code", "") or "").lower()
    if code in RETRYABLE_ERROR_CODES:
        return True

    return False


def get_instance_ips(
    compute_client: Any,
    network_client: Any,
    compartment_id: str,
    instance_id: str,
) -> list[tuple[Optional[str], Optional[str]]]:
    """Fetch (private_ip, public_ip) tuples for attached VNICs of an instance."""
    attachments = _list_all(
        compute_client.list_vnic_attachments,
        compartment_id,
        instance_id=instance_id,
    )
    ips: list[tuple[Optional[str], Optional[str]]] = []
    for att in attachments:
        if getattr(att, "lifecycle_state", None) != "ATTACHED":
            continue
        vnic = network_client.get_vnic(att.vnic_id).data
        ips.append((getattr(vnic, "private_ip", None), getattr(vnic, "public_ip", None)))
    return ips


def _log_instance_summary(
    compute_client: Any,
    network_client: Any,
    compartment_id: str,
    instance: Any,
) -> list[tuple[Optional[str], Optional[str]]]:
    LOGGER.info(
        "Instance OCID: %s | Name: %s | State: %s",
        instance.id,
        getattr(instance, "display_name", "?"),
        getattr(instance, "lifecycle_state", "?"),
    )
    ips: list[tuple[Optional[str], Optional[str]]] = []
    try:
        ips = get_instance_ips(compute_client, network_client, compartment_id, instance.id)
        for idx, (priv, pub) in enumerate(ips, start=1):
            LOGGER.info("VNIC #%d -> Private IP: %s | Public IP: %s", idx, priv, pub)
    except Exception as exc:
        LOGGER.warning("Instance created (%s), but failed to fetch VNIC IPs: %s", instance.id, exc)
    return ips


def _now_local_timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def record_attempt_result(
    attempts_file: Optional[str],
    *,
    timestamp: str,
    attempt: int,
    cfg: AppConfig,
    memory_in_gbs: float,
    subnet_id: str,
    result: str,
    duration_seconds: float,
    http_status: Optional[int] = None,
    error_code: Optional[str] = None,
    message: Optional[str] = None,
    instance_id: Optional[str] = None,
    lifecycle_state: Optional[str] = None,
    ips: Optional[list[tuple[Optional[str], Optional[str]]]] = None,
) -> None:
    """Append a structured JSONL record for a single launch attempt."""
    if not attempts_file:
        return

    record = {
        "timestamp": timestamp,
        "attempt": attempt,
        "display_name": cfg.instance.display_name,
        "shape": cfg.shape.name,
        "ocpus": cfg.shape.ocpus,
        "memory_in_gbs": memory_in_gbs,
        "availability_domain": cfg.instance.availability_domain,
        "subnet_id": subnet_id,
        "result": result,
        "http_status": http_status,
        "error_code": error_code,
        "message": message,
        "instance_id": instance_id,
        "lifecycle_state": lifecycle_state,
        "ips": [{"private_ip": priv, "public_ip": pub} for priv, pub in (ips or [])],
        "duration_seconds": round(duration_seconds, 3),
    }
    path = Path(attempts_file).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def send_telegram_message(cfg: TelegramConfig, text: str) -> None:
    """Send a plain-text message via the Telegram Bot API."""
    if not cfg.bot_token or not cfg.chat_id:
        raise ConfigError("Telegram bot_token and chat_id are required to send messages.")

    url = f"https://api.telegram.org/bot{cfg.bot_token}/sendMessage"
    payload = json.dumps({"chat_id": cfg.chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg.timeout_seconds) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Telegram API request failed: {exc.reason}") from exc

    if status != 200:
        raise RuntimeError(f"Telegram API returned unexpected status {status}: {body}")

    parsed = json.loads(body)
    if not parsed.get("ok"):
        raise RuntimeError(f"Telegram API error response: {body}")


def _format_success_lines(
    cfg: AppConfig,
    instance: Any,
    ips: list[tuple[Optional[str], Optional[str]]],
    attempt: int,
    memory_in_gbs: float,
    timestamp: str,
) -> list[str]:
    """Format a concise summary of a newly created OCI instance."""
    status = getattr(instance, "lifecycle_state", "CREATED") or "CREATED"
    ip_lines = [
        f"IP #{idx}: private={priv or 'N/A'}, public={pub or 'N/A'}"
        for idx, (priv, pub) in enumerate(ips, start=1)
    ]
    return [
        "OCI Instance Created",
        f"Time: {timestamp}",
        f"Status: {status}",
        f"Name: {getattr(instance, 'display_name', cfg.instance.display_name)}",
        f"Shape: {cfg.shape.name} ({cfg.shape.ocpus:g} OCPUs, {memory_in_gbs:g} GB)",
        f"Attempt: #{attempt}",
        f"OCID: {instance.id}",
        *ip_lines,
    ]


def notify_telegram_success(
    cfg: AppConfig,
    instance: Any,
    ips: list[tuple[Optional[str], Optional[str]]],
    attempt: int,
    memory_in_gbs: float,
    timestamp: str,
) -> None:
    """Notify the user on Telegram when instance creation succeeds."""
    if not cfg.telegram.enabled:
        return

    lines = _format_success_lines(cfg, instance, ips, attempt, memory_in_gbs, timestamp)
    try:
        send_telegram_message(cfg.telegram, "\n".join(lines))
        LOGGER.info("Telegram success notification sent.")
    except Exception as exc:
        LOGGER.warning("Instance created (%s), but Telegram notification failed: %s", instance.id, exc)


def send_email_message(cfg: EmailConfig, subject: str, body: str) -> None:
    """Send an email notification via SMTP (defaults to Gmail STARTTLS)."""
    if not cfg.username or not cfg.password or not cfg.to_email:
        raise ConfigError("Email username, password, and to_email must be configured.")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.from_email or cfg.username
    msg["To"] = cfg.to_email
    msg.set_content(body)

    if cfg.smtp_port == 465:
        with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout_seconds) as server:
            server.login(cfg.username, cfg.password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout_seconds) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(cfg.username, cfg.password)
            server.send_message(msg)


def notify_email_success(
    cfg: AppConfig,
    instance: Any,
    ips: list[tuple[Optional[str], Optional[str]]],
    attempt: int,
    memory_in_gbs: float,
    timestamp: str,
) -> None:
    """Send an email confirmation when instance creation succeeds."""
    if not cfg.email.enabled:
        return

    lines = _format_success_lines(cfg, instance, ips, attempt, memory_in_gbs, timestamp)
    name = getattr(instance, "display_name", cfg.instance.display_name)
    subject = f"OCI Instance Created: {name}"
    try:
        send_email_message(cfg.email, subject, "\n".join(lines))
        LOGGER.info("Email confirmation sent to %s.", cfg.email.to_email)
    except Exception as exc:
        LOGGER.warning("Instance created (%s), but email notification failed: %s", instance.id, exc)


def launch_instance_with_retry(
    compute_client: Any,
    network_client: Any,
    cfg: AppConfig,
    subnet_id: str,
    image_id: Optional[str] = None,
    stop_event: Optional[threading.Event] = None,
) -> int:
    """Attempt to launch the OCI instance, retrying on capacity/transient errors."""
    stop = stop_event or threading.Event()
    memory_candidates = cfg.shape.memory_fallback_gbs or [cfg.shape.memory_in_gbs]
    attempt = 0

    while not stop.is_set():
        attempt += 1
        mem = memory_candidates[(attempt - 1) % len(memory_candidates)]
        details = build_launch_details(cfg, subnet_id, memory_in_gbs=mem, image_id=image_id)
        attempt_ts = _now_local_timestamp()
        started = time.monotonic()

        LOGGER.info(
            "Attempt #%d: Launching '%s' (%s, %g OCPUs, %g GB RAM) in AD '%s', subnet '%s'...",
            attempt,
            cfg.instance.display_name,
            cfg.shape.name,
            cfg.shape.ocpus,
            mem,
            cfg.instance.availability_domain,
            subnet_id,
        )

        try:
            response = compute_client.launch_instance(details)
            instance = response.data
            LOGGER.info("Launch request accepted! Instance OCID: %s", instance.id)

            if cfg.instance.wait_for_running and oci is not None:
                LOGGER.info("Waiting for instance %s to reach RUNNING state...", instance.id)
                wait_resp = oci.wait_until(
                    compute_client,
                    compute_client.get_instance(instance.id),
                    "lifecycle_state",
                    "RUNNING",
                    max_wait_seconds=600,
                    max_interval_seconds=10,
                )
                instance = wait_resp.data

            ips = _log_instance_summary(
                compute_client, network_client, cfg.instance.compartment_id, instance
            )
            elapsed = time.monotonic() - started
            done_ts = _now_local_timestamp()
            lifecycle_state = getattr(instance, "lifecycle_state", None)
            LOGGER.info(
                "Attempt #%d result: SUCCESS (state=%s, duration=%.2fs)",
                attempt,
                lifecycle_state,
                elapsed,
            )
            record_attempt_result(
                cfg.logging.attempts_file,
                timestamp=done_ts,
                attempt=attempt,
                cfg=cfg,
                memory_in_gbs=mem,
                subnet_id=subnet_id,
                result="SUCCESS",
                duration_seconds=elapsed,
                instance_id=instance.id,
                lifecycle_state=lifecycle_state,
                ips=ips,
            )
            notify_telegram_success(
                cfg,
                instance,
                ips,
                attempt=attempt,
                memory_in_gbs=mem,
                timestamp=done_ts,
            )
            notify_email_success(
                cfg,
                instance,
                ips,
                attempt=attempt,
                memory_in_gbs=mem,
                timestamp=done_ts,
            )
            return 0

        except Exception as exc:
            elapsed = time.monotonic() - started
            http_status = getattr(exc, "status", None)
            error_code = getattr(exc, "code", None)
            err_msg = str(getattr(exc, "message", None) or exc)
            retryable = is_retryable_error(exc)
            outcome = "RETRYABLE_ERROR" if retryable else "FATAL_ERROR"

            record_attempt_result(
                cfg.logging.attempts_file,
                timestamp=attempt_ts,
                attempt=attempt,
                cfg=cfg,
                memory_in_gbs=mem,
                subnet_id=subnet_id,
                result=outcome,
                duration_seconds=elapsed,
                http_status=http_status,
                error_code=error_code,
                message=err_msg,
            )

            if not retryable:
                LOGGER.error(
                    "Attempt #%d result: FATAL_ERROR (status=%s, code=%s, duration=%.2fs): %s",
                    attempt,
                    http_status,
                    error_code,
                    elapsed,
                    exc,
                )
                return 1

            LOGGER.warning(
                "Attempt #%d result: RETRYABLE_ERROR (status=%s, code=%s, duration=%.2fs): %s",
                attempt,
                http_status,
                error_code,
                elapsed,
                exc,
            )
            if cfg.retry.max_retries and attempt >= cfg.retry.max_retries:
                LOGGER.error("Reached max_retries (%d). Giving up.", cfg.retry.max_retries)
                return 2

            delay = cfg.retry.interval_seconds
            if cfg.retry.jitter_seconds > 0:
                delay += random.uniform(0.0, cfg.retry.jitter_seconds)

            LOGGER.info("Waiting %.1f seconds before next attempt...", delay)
            if stop.wait(delay):
                LOGGER.info("Interrupted during retry wait. Exiting.")
                return 130

    LOGGER.info("Interrupted before launch attempt. Exiting.")
    return 130


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automate Always Free OCI VM.Standard.A1.Flex instance creation with retry."
    )
    parser.add_argument(
        "-c",
        "--config",
        default="oci_instance_config.yaml",
        help="Path to YAML configuration file (default: oci_instance_config.yaml).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Override retry.interval_seconds.",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help="Override retry.max_retries (0 = retry indefinitely).",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Override logging.file path.",
    )
    parser.add_argument(
        "--attempts-file",
        default=None,
        help="Override logging.attempts_file JSONL path.",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Send a test Telegram message using configured credentials and exit.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Send a test email using configured SMTP credentials and exit.",
    )
    parser.add_argument(
        "--setup-oci",
        action="store_true",
        help="Run interactive wizard to generate an OCI API key pair and write ~/.oci/config.",
    )
    parser.add_argument(
        "--setup-ssh",
        action="store_true",
        help="Generate an Ed25519 SSH key pair at the configured ssh_public_key_file path.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config, VCN/subnet, image compatibility, and Always Free quota without launching.",
    )
    parser.add_argument(
        "--allow-paid",
        action="store_true",
        help="Disable Always Free shape/CPU/memory/storage enforcement.",
    )
    parser.add_argument(
        "--allow-any-os",
        action="store_true",
        help="Disable Oracle Linux OS enforcement (requires explicit image.image_id).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.setup_oci:
        try:
            return run_setup_oci_wizard()
        except ConfigError as exc:
            print(f"Setup error: {exc}", file=sys.stderr)
            return 1

    if args.setup_ssh:
        try:
            return run_setup_ssh(args.config)
        except ConfigError as exc:
            print(f"SSH setup error: {exc}", file=sys.stderr)
            return 1

    try:
        cfg = load_config(
            args.config,
            interval_override=args.interval,
            max_retries_override=args.max_retries,
            log_file_override=args.log_file,
            attempts_file_override=args.attempts_file,
            allow_paid_override=args.allow_paid,
            allow_any_os_override=args.allow_any_os,
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    configure_logging(cfg.logging)

    if args.test_telegram:
        try:
            send_telegram_message(
                cfg.telegram,
                f"OCI Instance Script Test\nTime: {_now_local_timestamp()}\nStatus: TELEGRAM_OK",
            )
            LOGGER.info("Test Telegram message sent successfully.")
            return 0
        except Exception as exc:
            LOGGER.error("Failed to send test Telegram message: %s", exc)
            return 1

    if args.test_email:
        try:
            send_email_message(
                cfg.email,
                "OCI Instance Script Test",
                f"OCI Instance Script Test\nTime: {_now_local_timestamp()}\nStatus: EMAIL_OK",
            )
            LOGGER.info("Test email sent successfully to %s.", cfg.email.to_email)
            return 0
        except Exception as exc:
            LOGGER.error("Failed to send test email: %s", exc)
            return 1

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        LOGGER.info("Received signal %d; stopping gracefully...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        compute_client, network_client, blockstorage_client = create_oci_clients(cfg.auth)
        subnet_id = resolve_subnet_id(network_client, cfg.instance.compartment_id, cfg.network)
        LOGGER.info("Resolved target subnet OCID: %s", subnet_id)

        if cfg.instance.skip_if_exists:
            existing = find_active_instance(
                compute_client, cfg.instance.compartment_id, cfg.instance.display_name
            )
            if existing is not None:
                LOGGER.info(
                    "Active instance '%s' already exists; skipping launch.",
                    cfg.instance.display_name,
                )
                _log_instance_summary(
                    compute_client, network_client, cfg.instance.compartment_id, existing
                )
                return 0

        image_id = resolve_image_id(compute_client, cfg)
        verify_image_and_always_free_budget(
            compute_client, blockstorage_client, cfg, image_id=image_id
        )
        LOGGER.info("Preflight checks passed (Oracle Linux image compatible, Always Free limits satisfied).")

        if args.dry_run:
            LOGGER.info("Dry-run complete. Exiting without launching instance.")
            return 0

        return launch_instance_with_retry(
            compute_client, network_client, cfg, subnet_id, image_id=image_id, stop_event=stop_event
        )
    except (ConfigError, PreflightError) as exc:
        LOGGER.error("%s", exc)
        return 1
    except Exception as exc:
        if getattr(exc, "status", None) == 401:
            LOGGER.error(
                "OCI authentication failed (401 NotAuthenticated). Verify that: "
                "(1) the public key matching your local key_file is added under Profile -> My Profile -> API Keys, "
                "(2) user OCID, tenancy OCID, and region are correct, and "
                "(3) your system clock is within 5 minutes of UTC. Details: %s",
                exc,
            )
        else:
            LOGGER.error("Unexpected failure during setup/preflight: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
