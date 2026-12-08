"""Unit tests for create_oci_instance.py using mocked OCI SDK clients."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import oci
import pytest
import yaml

import create_oci_instance as mod


def _write_yaml(path: Path, data: dict) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _base_config_dict(tmp_path: Path) -> dict:
    pub_key = tmp_path / "id_ed25519.pub"
    pub_key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest user@host\n", encoding="utf-8")
    return {
        "auth": {"mode": "config_file", "config_file": "~/.oci/config", "profile": "DEFAULT"},
        "instance": {
            "compartment_id": "ocid1.compartment.oc1..comp1",
            "availability_domain": "Uocm:US-ASHBURN-AD-1",
            "display_name": "test-a1-vm",
            "enforce_always_free": True,
            "skip_if_exists": True,
            "wait_for_running": False,
        },
        "image": {
            "image_id": "ocid1.image.oc1..arm64",
            "boot_volume_size_in_gbs": 50,
        },
        "shape": {
            "name": "VM.Standard.A1.Flex",
            "ocpus": 4.0,
            "memory_in_gbs": 24.0,
        },
        "network": {
            "vcn_id": "ocid1.vcn.oc1..vcn1",
            "assign_public_ip": True,
        },
        "access": {
            "ssh_public_key_file": str(pub_key),
        },
        "retry": {
            "interval_seconds": 15,
            "max_retries": 0,
        },
        "logging": {
            "level": "INFO",
            "file": str(tmp_path / "oci_launch.log"),
            "attempts_file": str(tmp_path / "oci_attempts.jsonl"),
        },
    }


class TestConfigAndAlwaysFreeValidation:
    def test_defaults_to_a1_flex_4_ocpus_24_gb(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw.pop("shape")
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        cfg = mod.load_config(cfg_file)
        assert cfg.shape.name == "VM.Standard.A1.Flex"
        assert cfg.shape.ocpus == 4.0
        assert cfg.shape.memory_in_gbs == 24.0

    @pytest.mark.parametrize("memory", [12.0, 16.0, 24.0])
    def test_accepts_valid_memory_range(self, tmp_path: Path, memory: float) -> None:
        raw = _base_config_dict(tmp_path)
        raw["shape"]["memory_in_gbs"] = memory
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        cfg = mod.load_config(cfg_file)
        assert cfg.shape.memory_in_gbs == memory

    @pytest.mark.parametrize(
        "mutator,expected_msg",
        [
            (lambda d: d["shape"].__setitem__("name", "VM.Standard.E2.1.Micro"), "VM.Standard.A1.Flex"),
            (lambda d: d["shape"].__setitem__("name", "VM.Standard.E4.Flex"), "VM.Standard.A1.Flex"),
            (lambda d: d["shape"].__setitem__("ocpus", 2.0), "ocpus == 4"),
            (lambda d: d["shape"].__setitem__("ocpus", 6.0), "ocpus == 4"),
            (lambda d: d["shape"].__setitem__("memory_in_gbs", 8.0), "between 12 and 24 GB"),
            (lambda d: d["shape"].__setitem__("memory_in_gbs", 32.0), "between 12 and 24 GB"),
            (lambda d: d["shape"].__setitem__("memory_fallback_gbs", [24.0, 8.0]), "between 12 and 24 GB"),
            (lambda d: d["image"].__setitem__("boot_volume_size_in_gbs", 40), "between 47 and 200 GB"),
            (lambda d: d["image"].__setitem__("boot_volume_size_in_gbs", 250), "between 47 and 200 GB"),
            (lambda d: d["image"].__setitem__("boot_volume_vpus_per_gb", 20), "<= 10"),
        ],
    )
    def test_rejects_always_free_violations(
        self, tmp_path: Path, mutator, expected_msg: str
    ) -> None:
        raw = _base_config_dict(tmp_path)
        mutator(raw)
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        with pytest.raises(mod.ConfigError, match=expected_msg):
            mod.load_config(cfg_file)

    def test_allow_paid_override_permits_non_free_shape(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw["shape"] = {"name": "VM.Standard.E4.Flex", "ocpus": 2.0, "memory_in_gbs": 16.0}
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        cfg = mod.load_config(cfg_file, allow_paid_override=True)
        assert cfg.instance.enforce_always_free is False
        assert cfg.shape.name == "VM.Standard.E4.Flex"

    def test_reads_user_data_file_as_base64(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        ud_file = tmp_path / "cloud-init.sh"
        ud_file.write_text("#!/bin/bash\necho hello\n", encoding="utf-8")
        raw["access"]["user_data_file"] = str(ud_file)
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        cfg = mod.load_config(cfg_file)
        decoded = base64.b64decode(cfg.access.user_data_b64).decode("utf-8")
        assert "echo hello" in decoded


class TestSubnetResolution:
    def test_explicit_subnet_id_verified_against_vcn(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw["network"]["subnet_id"] = "ocid1.subnet.oc1..sub1"
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        network_client = MagicMock()
        network_client.get_subnet.return_value = SimpleNamespace(
            data=SimpleNamespace(id="ocid1.subnet.oc1..sub1", vcn_id="ocid1.vcn.oc1..vcn1")
        )

        assert mod.resolve_subnet_id(network_client, cfg.instance.compartment_id, cfg.network) == (
            "ocid1.subnet.oc1..sub1"
        )

    def test_explicit_subnet_mismatched_vcn_raises(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw["network"]["subnet_id"] = "ocid1.subnet.oc1..sub1"
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        network_client = MagicMock()
        network_client.get_subnet.return_value = SimpleNamespace(
            data=SimpleNamespace(id="ocid1.subnet.oc1..sub1", vcn_id="ocid1.vcn.oc1..other")
        )

        with pytest.raises(mod.ConfigError, match="belongs to VCN"):
            mod.resolve_subnet_id(network_client, cfg.instance.compartment_id, cfg.network)

    def test_resolves_single_subnet_from_vcn_id(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        network_client = MagicMock()
        with patch.object(
            mod,
            "_list_all",
            return_value=[
                SimpleNamespace(
                    id="ocid1.subnet.oc1..auto1",
                    display_name="public-subnet",
                    lifecycle_state="AVAILABLE",
                )
            ],
        ):
            resolved = mod.resolve_subnet_id(
                network_client, cfg.instance.compartment_id, cfg.network
            )
        assert resolved == "ocid1.subnet.oc1..auto1"

    def test_multiple_subnets_in_vcn_raises_with_choices(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        network_client = MagicMock()
        with patch.object(
            mod,
            "_list_all",
            return_value=[
                SimpleNamespace(id="sub1", display_name="pub", lifecycle_state="AVAILABLE"),
                SimpleNamespace(id="sub2", display_name="priv", lifecycle_state="AVAILABLE"),
            ],
        ):
            with pytest.raises(mod.ConfigError, match="Multiple subnets found"):
                mod.resolve_subnet_id(
                    network_client, cfg.instance.compartment_id, cfg.network
                )


class TestPreflightAndLaunchDetails:
    def test_incompatible_image_shape_fails_preflight(self, tmp_path: Path) -> None:
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path)))
        compute_client = MagicMock()
        compute_client.get_image.return_value = SimpleNamespace(
            data=SimpleNamespace(display_name="Oracle-Linux-x86")
        )
        block_client = MagicMock()

        with patch.object(
            mod,
            "_list_all",
            return_value=[SimpleNamespace(shape="VM.Standard.E4.Flex")],
        ):
            with pytest.raises(mod.PreflightError, match="does not support shape"):
                mod.verify_image_and_always_free_budget(compute_client, block_client, cfg)

    def test_existing_a1_instance_exceeding_cap_fails_preflight(self, tmp_path: Path) -> None:
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path)))
        compute_client = MagicMock()
        compute_client.get_image.return_value = SimpleNamespace(
            data=SimpleNamespace(display_name="Oracle-Linux-aarch64")
        )
        block_client = MagicMock()

        existing_a1 = SimpleNamespace(
            lifecycle_state="RUNNING",
            shape="VM.Standard.A1.Flex",
            shape_config=SimpleNamespace(ocpus=1.0, memory_in_gbs=6.0),
        )
        with patch.object(
            mod,
            "_list_all",
            side_effect=[
                [SimpleNamespace(shape="VM.Standard.A1.Flex")],
                [existing_a1],
            ],
        ):
            with pytest.raises(mod.PreflightError, match="Always Free A1 OCPU limit exceeded"):
                mod.verify_image_and_always_free_budget(compute_client, block_client, cfg)

    def test_existing_storage_exceeding_200gb_fails_preflight(self, tmp_path: Path) -> None:
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path)))
        compute_client = MagicMock()
        compute_client.get_image.return_value = SimpleNamespace(
            data=SimpleNamespace(display_name="Oracle-Linux-aarch64")
        )
        block_client = MagicMock()

        with patch.object(
            mod,
            "_list_all",
            side_effect=[
                [SimpleNamespace(shape="VM.Standard.A1.Flex")],
                [],
                [SimpleNamespace(size_in_gbs=160, lifecycle_state="AVAILABLE")],
                [],
            ],
        ):
            with pytest.raises(mod.PreflightError, match="Always Free storage limit exceeded"):
                mod.verify_image_and_always_free_budget(compute_client, block_client, cfg)

    def test_build_launch_details_populates_sdk_models(self, tmp_path: Path) -> None:
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path)))
        details = mod.build_launch_details(cfg, "ocid1.subnet.oc1..sub1", memory_in_gbs=16.0)

        assert isinstance(details, oci.core.models.LaunchInstanceDetails)
        assert details.shape == "VM.Standard.A1.Flex"
        assert details.shape_config.ocpus == 4.0
        assert details.shape_config.memory_in_gbs == 16.0
        assert details.source_details.image_id == "ocid1.image.oc1..arm64"
        assert details.source_details.boot_volume_size_in_gbs == 50
        assert details.create_vnic_details.subnet_id == "ocid1.subnet.oc1..sub1"
        assert details.create_vnic_details.assign_public_ip is True
        assert details.fault_domain is None


class TestRetryClassificationAndLoop:
    def test_retries_on_out_of_capacity_message(self) -> None:
        err = oci.exceptions.ServiceError(
            status=500,
            code="InternalError",
            headers={},
            message=(
                "Out of capacity for shape VM.Standard.A1.Flex in availability domain AD-1. "
                "Create the instance in a different availability domain or try again later."
            ),
        )
        assert mod.is_retryable_error(err) is True

    def test_retries_on_capacity_even_with_400_status(self) -> None:
        err = oci.exceptions.ServiceError(
            status=400,
            code="LimitExceeded",
            headers={},
            message="Out of host capacity.",
        )
        assert mod.is_retryable_error(err) is True

    def test_retries_on_429_and_request_exception(self) -> None:
        rate_err = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "Too many requests")
        net_err = oci.exceptions.RequestException("Connection timed out")
        assert mod.is_retryable_error(rate_err) is True
        assert mod.is_retryable_error(net_err) is True

    @pytest.mark.parametrize(
        "status,code,message",
        [
            (401, "NotAuthenticated", "The required information to complete authentication was not provided."),
            (403, "NotAuthorizedOrNotFound", "Authorization failed."),
            (404, "NotAuthorizedOrNotFound", "Subnet not found."),
            (400, "InvalidParameter", "Invalid image OCID."),
        ],
    )
    def test_fails_fast_on_non_retryable_errors(
        self, status: int, code: str, message: str
    ) -> None:
        err = oci.exceptions.ServiceError(status, code, {}, message)
        assert mod.is_retryable_error(err) is False

    def test_retry_loop_succeeds_after_capacity_errors_with_memory_fallback(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["shape"]["memory_fallback_gbs"] = [24.0, 16.0, 12.0]
        raw["retry"]["interval_seconds"] = 12
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        cap_err = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of capacity for shape VM.Standard.A1.Flex"
        )
        compute_client = MagicMock()
        compute_client.launch_instance.side_effect = [
            cap_err,
            cap_err,
            SimpleNamespace(
                data=SimpleNamespace(
                    id="ocid1.instance.oc1..created",
                    display_name="test-a1-vm",
                    lifecycle_state="PROVISIONING",
                )
            ),
        ]
        network_client = MagicMock()
        stop_event = MagicMock()
        stop_event.is_set.return_value = False
        stop_event.wait.return_value = False

        with patch.object(
            mod, "get_instance_ips", return_value=[("10.0.0.5", "129.146.1.1")]
        ):
            rc = mod.launch_instance_with_retry(
                compute_client, network_client, cfg, "ocid1.subnet.oc1..sub1", stop_event=stop_event
            )

        assert rc == 0
        assert compute_client.launch_instance.call_count == 3
        tried_memories = [
            call.args[0].shape_config.memory_in_gbs
            for call in compute_client.launch_instance.call_args_list
        ]
        assert tried_memories == [24.0, 16.0, 12.0]
        stop_event.wait.assert_called_with(12.0)

    def test_retry_loop_stops_at_max_retries(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw["retry"] = {"interval_seconds": 5, "max_retries": 2}
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        cap_err = oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity.")
        compute_client = MagicMock()
        compute_client.launch_instance.side_effect = cap_err
        stop_event = MagicMock()
        stop_event.is_set.return_value = False
        stop_event.wait.return_value = False

        rc = mod.launch_instance_with_retry(
            compute_client, MagicMock(), cfg, "ocid1.subnet.oc1..sub1", stop_event=stop_event
        )
        assert rc == 2
        assert compute_client.launch_instance.call_count == 2

    def test_main_dry_run_skips_launch(self, tmp_path: Path) -> None:
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path))
        compute_client = MagicMock()
        network_client = MagicMock()
        block_client = MagicMock()

        with (
            patch.object(
                mod,
                "create_oci_clients",
                return_value=(compute_client, network_client, block_client),
            ),
            patch.object(mod, "resolve_subnet_id", return_value="ocid1.subnet.oc1..sub1"),
            patch.object(mod, "find_active_instance", return_value=None),
            patch.object(mod, "resolve_image_id", return_value="ocid1.image.oc1..ol9"),
            patch.object(mod, "verify_image_and_always_free_budget"),
        ):
            rc = mod.main(["--config", str(cfg_file), "--dry-run"])

        assert rc == 0
        compute_client.launch_instance.assert_not_called()

    def test_main_skip_if_exists_exits_zero(self, tmp_path: Path) -> None:
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path))
        compute_client = MagicMock()
        network_client = MagicMock()
        block_client = MagicMock()
        existing = SimpleNamespace(
            id="ocid1.instance.oc1..existing",
            display_name="test-a1-vm",
            lifecycle_state="RUNNING",
        )

        with (
            patch.object(
                mod,
                "create_oci_clients",
                return_value=(compute_client, network_client, block_client),
            ),
            patch.object(mod, "resolve_subnet_id", return_value="ocid1.subnet.oc1..sub1"),
            patch.object(mod, "find_active_instance", return_value=existing),
            patch.object(mod, "get_instance_ips", return_value=[("10.0.0.2", "1.2.3.4")]),
        ):
            rc = mod.main(["--config", str(cfg_file)])

        assert rc == 0
        compute_client.launch_instance.assert_not_called()


class TestLoggingAndTelegram:
    def test_logging_defaults_and_null_override(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw.pop("logging")
        cfg_default = mod.load_config(_write_yaml(tmp_path / "default.yaml", raw))
        assert cfg_default.logging.file == "./oci_launch.log"
        assert cfg_default.logging.attempts_file == "./oci_attempts.jsonl"

        raw["logging"] = {"level": "INFO", "file": None, "attempts_file": None}
        cfg_disabled = mod.load_config(_write_yaml(tmp_path / "disabled.yaml", raw))
        assert cfg_disabled.logging.file is None
        assert cfg_disabled.logging.attempts_file is None

    def test_telegram_env_vars_override_yaml_and_missing_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

        raw = _base_config_dict(tmp_path)
        raw["telegram"] = {"enabled": True, "bot_token": None, "chat_id": None}
        cfg_file = _write_yaml(tmp_path / "tg.yaml", raw)

        with pytest.raises(mod.ConfigError, match="bot_token or chat_id is missing"):
            mod.load_config(cfg_file)

        raw["telegram"] = {"enabled": True, "bot_token": "yaml-tok", "chat_id": "yaml-chat"}
        _write_yaml(cfg_file, raw)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat")
        cfg = mod.load_config(cfg_file)
        assert cfg.telegram.bot_token == "env-tok"
        assert cfg.telegram.chat_id == "env-chat"

    def test_records_every_attempt_and_notifies_telegram_on_success_only(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["retry"]["interval_seconds"] = 1
        raw["telegram"] = {"enabled": True, "bot_token": "tok123", "chat_id": "999"}
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        cap_err = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of capacity for shape VM.Standard.A1.Flex"
        )
        compute_client = MagicMock()
        compute_client.launch_instance.side_effect = [
            cap_err,
            SimpleNamespace(
                data=SimpleNamespace(
                    id="ocid1.instance.oc1..created",
                    display_name="test-a1-vm",
                    lifecycle_state="PROVISIONING",
                )
            ),
        ]
        stop_event = MagicMock()
        stop_event.is_set.return_value = False
        stop_event.wait.return_value = False

        with (
            patch.object(mod, "get_instance_ips", return_value=[("10.0.0.5", "129.146.1.1")]),
            patch.object(mod, "send_telegram_message") as mock_tg,
        ):
            rc = mod.launch_instance_with_retry(
                compute_client, MagicMock(), cfg, "ocid1.subnet.oc1..sub1", stop_event=stop_event
            )

        assert rc == 0
        lines = Path(cfg.logging.attempts_file).read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        assert first["attempt"] == 1
        assert first["result"] == "RETRYABLE_ERROR"
        assert first["http_status"] == 500
        assert second["attempt"] == 2
        assert second["result"] == "SUCCESS"
        assert second["instance_id"] == "ocid1.instance.oc1..created"
        assert second["lifecycle_state"] == "PROVISIONING"
        assert second["ips"] == [{"private_ip": "10.0.0.5", "public_ip": "129.146.1.1"}]

        mock_tg.assert_called_once()
        msg_text = mock_tg.call_args.args[1]
        assert "Time:" in msg_text
        assert "Status: PROVISIONING" in msg_text
        assert "ocid1.instance.oc1..created" in msg_text

    def test_telegram_not_sent_on_failure_and_telegram_error_does_not_fail_launch(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["retry"] = {"interval_seconds": 1, "max_retries": 1}
        raw["telegram"] = {"enabled": True, "bot_token": "tok123", "chat_id": "999"}
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg_fail.yaml", raw))

        fatal_err = oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "Not found")
        compute_client = MagicMock()
        compute_client.launch_instance.side_effect = fatal_err

        with patch.object(mod, "send_telegram_message") as mock_tg:
            rc = mod.launch_instance_with_retry(
                compute_client, MagicMock(), cfg, "ocid1.subnet.oc1..sub1"
            )
        assert rc == 1
        mock_tg.assert_not_called()

        lines = Path(cfg.logging.attempts_file).read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["result"] == "FATAL_ERROR"

        # Now test launch succeeds even if Telegram fails
        compute_client.launch_instance.side_effect = [
            SimpleNamespace(
                data=SimpleNamespace(
                    id="ocid1.instance.oc1..ok",
                    display_name="test-a1-vm",
                    lifecycle_state="RUNNING",
                )
            )
        ]
        with (
            patch.object(mod, "get_instance_ips", return_value=[]),
            patch.object(mod, "send_telegram_message", side_effect=RuntimeError("network down")),
        ):
            rc_ok = mod.launch_instance_with_retry(
                compute_client, MagicMock(), cfg, "ocid1.subnet.oc1..sub1"
            )
        assert rc_ok == 0

    def test_send_telegram_message_posts_json(self) -> None:
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = b'{"ok": true, "result": {}}'
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        tg_cfg = mod.TelegramConfig(enabled=True, bot_token="abc:123", chat_id="42", timeout_seconds=10)
        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
            mod.send_telegram_message(tg_cfg, "hello")

        req = mock_open.call_args.args[0]
        assert req.full_url == "https://api.telegram.org/botabc:123/sendMessage"
        assert json.loads(req.data.decode("utf-8")) == {"chat_id": "42", "text": "hello"}

    def test_main_test_telegram_flag(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw["telegram"] = {"enabled": True, "bot_token": "tok", "chat_id": "123"}
        cfg_file = _write_yaml(tmp_path / "tg_cli.yaml", raw)

        with patch.object(mod, "send_telegram_message") as mock_tg:
            rc = mod.main(["--config", str(cfg_file), "--test-telegram"])

        assert rc == 0
        mock_tg.assert_called_once()
        assert "Status: TELEGRAM_OK" in mock_tg.call_args.args[1]


class TestOracleLinuxImageResolution:
    def test_load_config_defaults_to_oracle_linux_and_optional_image_id(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["image"] = {"boot_volume_size_in_gbs": 50}
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))
        assert cfg.image.image_id is None
        assert cfg.image.operating_system == "Oracle Linux"

        with pytest.raises(mod.ConfigError, match="Provide 'image.image_id'"):
            mod.load_config(tmp_path / "cfg.yaml", allow_any_os_override=True)

    def test_auto_resolves_standard_oracle_linux_image_over_specialized(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["image"]["image_id"] = None
        raw["image"]["operating_system_version"] = "9"
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        compute_client = MagicMock()
        oke_img = SimpleNamespace(
            id="ocid1.image.oc1..oke",
            display_name="Oracle-Linux-9.4-aarch64-OKE-1.30",
            operating_system="Oracle Linux",
            operating_system_version="9",
            lifecycle_state="AVAILABLE",
        )
        std_img = SimpleNamespace(
            id="ocid1.image.oc1..std9",
            display_name="Oracle-Linux-9.4-aarch64-2026.11.01-0",
            operating_system="Oracle Linux",
            operating_system_version="9",
            lifecycle_state="AVAILABLE",
        )
        with patch.object(mod, "_list_all", return_value=[oke_img, std_img]) as mock_list:
            resolved = mod.resolve_image_id(compute_client, cfg)

        assert resolved == "ocid1.image.oc1..std9"
        assert mock_list.call_args.kwargs["operating_system"] == "Oracle Linux"
        assert mock_list.call_args.kwargs["operating_system_version"] == "9"
        assert mock_list.call_args.kwargs["shape"] == "VM.Standard.A1.Flex"

    def test_auto_resolve_raises_when_no_oracle_linux_image_found(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["image"]["image_id"] = None
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        with patch.object(mod, "_list_all", return_value=[]):
            with pytest.raises(mod.PreflightError, match="No available 'Oracle Linux'"):
                mod.resolve_image_id(MagicMock(), cfg)

    def test_explicit_non_oracle_linux_image_rejected_unless_overridden(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)
        cfg = mod.load_config(cfg_file)

        compute_client = MagicMock()
        compute_client.get_image.return_value = SimpleNamespace(
            data=SimpleNamespace(
                id="ocid1.image.oc1..ubuntu",
                display_name="Canonical-Ubuntu-24.04-aarch64",
                operating_system="Canonical Ubuntu",
                operating_system_version="24.04",
            )
        )
        with pytest.raises(mod.PreflightError, match="expected 'Oracle Linux'"):
            mod.resolve_image_id(compute_client, cfg)

        cfg_any = mod.load_config(cfg_file, allow_any_os_override=True)
        assert mod.resolve_image_id(compute_client, cfg_any) == "ocid1.image.oc1..ubuntu"

    def test_main_auto_resolves_oracle_linux_and_launches(self, tmp_path: Path) -> None:
        raw = _base_config_dict(tmp_path)
        raw["image"]["image_id"] = None
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        compute_client = MagicMock()
        compute_client.get_image.return_value = SimpleNamespace(
            data=SimpleNamespace(
                id="ocid1.image.oc1..ol9",
                display_name="Oracle-Linux-9.4-aarch64-2026.11",
                operating_system="Oracle Linux",
                operating_system_version="9",
            )
        )
        compute_client.launch_instance.return_value = SimpleNamespace(
            data=SimpleNamespace(
                id="ocid1.instance.oc1..created",
                display_name="test-a1-vm",
                lifecycle_state="PROVISIONING",
            )
        )

        with (
            patch.object(
                mod,
                "create_oci_clients",
                return_value=(compute_client, MagicMock(), MagicMock()),
            ),
            patch.object(mod, "resolve_subnet_id", return_value="ocid1.subnet.oc1..sub1"),
            patch.object(mod, "find_active_instance", return_value=None),
            patch.object(
                mod,
                "_list_all",
                side_effect=[
                    [
                        SimpleNamespace(
                            id="ocid1.image.oc1..ol9",
                            display_name="Oracle-Linux-9.4-aarch64-2026.11",
                            operating_system="Oracle Linux",
                            operating_system_version="9",
                            lifecycle_state="AVAILABLE",
                        )
                    ],
                    [SimpleNamespace(shape="VM.Standard.A1.Flex")],
                    [],
                    [],
                    [],
                ],
            ),
            patch.object(mod, "get_instance_ips", return_value=[("10.0.0.5", "129.146.1.1")]),
        ):
            rc = mod.main(["--config", str(cfg_file)])

        assert rc == 0
        launch_arg = compute_client.launch_instance.call_args.args[0]
        assert launch_arg.source_details.image_id == "ocid1.image.oc1..ol9"


class TestOciAuthAndSetup:
    def test_direct_auth_env_vars_override_yaml_and_missing_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["auth"] = {"mode": "direct"}
        cfg_file = _write_yaml(tmp_path / "direct.yaml", raw)

        for var in ("OCI_USER", "OCI_TENANCY", "OCI_FINGERPRINT", "OCI_REGION", "OCI_KEY_FILE", "OCI_KEY_CONTENT"):
            monkeypatch.delenv(var, raising=False)

        with pytest.raises(mod.ConfigError, match="auth.mode='direct' requires"):
            mod.load_config(cfg_file)

        priv_path, _, fp = mod.generate_oci_key_pair(tmp_path / ".oci")
        monkeypatch.setenv("OCI_USER", "ocid1.user.oc1..aaaaaaaaxxxx")
        monkeypatch.setenv("OCI_TENANCY", "ocid1.tenancy.oc1..aaaaaaaayyyy")
        monkeypatch.setenv("OCI_FINGERPRINT", fp)
        monkeypatch.setenv("OCI_REGION", "ap-hyderabad-1")
        monkeypatch.setenv("OCI_KEY_FILE", str(priv_path))

        cfg = mod.load_config(cfg_file)
        assert cfg.auth.mode == "direct"
        assert cfg.auth.user == "ocid1.user.oc1..aaaaaaaaxxxx"
        assert cfg.auth.fingerprint == fp

        compute_c, net_c, block_c = mod.create_oci_clients(cfg.auth)
        assert compute_c is not None and net_c is not None and block_c is not None

    def test_missing_oci_config_falls_back_to_direct_or_gives_setup_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing_cfg = tmp_path / "nonexistent_oci_config"
        raw = _base_config_dict(tmp_path)
        raw["auth"] = {"mode": "config_file", "config_file": str(missing_cfg), "profile": "DEFAULT"}
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        for var in ("OCI_USER", "OCI_TENANCY", "OCI_FINGERPRINT", "OCI_REGION", "OCI_KEY_FILE", "OCI_KEY_CONTENT"):
            monkeypatch.delenv(var, raising=False)

        cfg = mod.load_config(cfg_file)
        with pytest.raises(mod.ConfigError, match="--setup-oci"):
            mod.create_oci_clients(cfg.auth)

        priv_path, _, fp = mod.generate_oci_key_pair(tmp_path / ".oci")
        raw["auth"].update(
            {
                "user": "ocid1.user.oc1..aaaaaaaaxxxx",
                "tenancy": "ocid1.tenancy.oc1..aaaaaaaayyyy",
                "fingerprint": fp,
                "region": "us-ashburn-1",
                "key_content": priv_path.read_text(encoding="utf-8"),
            }
        )
        cfg_with_direct = mod.load_config(_write_yaml(cfg_file, raw))
        compute_c, _, _ = mod.create_oci_clients(cfg_with_direct.auth)
        assert compute_c is not None

    def test_generate_key_pair_and_write_oci_config_validates_with_sdk(
        self, tmp_path: Path
    ) -> None:
        priv_path, pub_path, fp = mod.generate_oci_key_pair(tmp_path / "keys")
        assert priv_path.is_file()
        assert pub_path.is_file()
        assert oci.config.PATTERNS["fingerprint"].match(fp)

        oci_ini = tmp_path / "config"
        mod.write_oci_config_file(
            oci_ini,
            "DEFAULT",
            {
                "user": "ocid1.user.oc1..aaaaaaaaxxxx",
                "fingerprint": fp,
                "tenancy": "ocid1.tenancy.oc1..aaaaaaaayyyy",
                "region": "us-ashburn-1",
                "key_file": str(priv_path),
            },
        )
        loaded = oci.config.from_file(file_location=str(oci_ini), profile_name="DEFAULT")
        oci.config.validate_config(loaded)

    def test_main_setup_oci_dispatches_wizard(self) -> None:
        with patch.object(mod, "run_setup_oci_wizard", return_value=0) as mock_wiz:
            rc = mod.main(["--setup-oci"])
        assert rc == 0
        mock_wiz.assert_called_once()


class TestSshSetupAndDotenv:
    def test_load_env_file_does_not_overwrite_existing_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "from-shell")
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        monkeypatch.delenv("OCI_REGION", raising=False)

        env_file = tmp_path / ".env"
        env_file.write_text(
            '# comment\nTELEGRAM_BOT_TOKEN="from-dotenv"\nexport TELEGRAM_CHAT_ID=12345\nOCI_REGION=\'ap-hyderabad-1\'\n',
            encoding="utf-8",
        )
        raw = _base_config_dict(tmp_path)
        raw["telegram"] = {"enabled": True, "bot_token": None, "chat_id": None}
        raw["auth"]["region"] = None
        cfg = mod.load_config(_write_yaml(tmp_path / "cfg.yaml", raw))

        assert cfg.telegram.bot_token == "from-shell"
        assert cfg.telegram.chat_id == "12345"
        assert cfg.auth.region == "ap-hyderabad-1"

    def test_missing_ssh_key_gives_setup_hint_and_auto_generate_creates_key(
        self, tmp_path: Path
    ) -> None:
        raw = _base_config_dict(tmp_path)
        missing_pub = tmp_path / ".ssh" / "id_ed25519.pub"
        raw["access"] = {"ssh_public_key_file": str(missing_pub), "auto_generate_ssh_key": False}
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        with pytest.raises(mod.ConfigError, match="--setup-ssh"):
            mod.load_config(cfg_file)

        raw["access"]["auto_generate_ssh_key"] = True
        _write_yaml(cfg_file, raw)
        cfg = mod.load_config(cfg_file)

        assert missing_pub.is_file()
        assert (tmp_path / ".ssh" / "id_ed25519").is_file()
        assert cfg.access.ssh_authorized_keys.startswith("ssh-ed25519 ")

    def test_main_setup_ssh_generates_and_reuses_existing_key(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        raw = _base_config_dict(tmp_path)
        target_pub = tmp_path / "ssh_dir" / "id_ed25519.pub"
        raw["access"] = {"ssh_public_key_file": str(target_pub)}
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        rc1 = mod.main(["--setup-ssh", "--config", str(cfg_file)])
        assert rc1 == 0
        assert target_pub.is_file()
        first_pub = target_pub.read_text(encoding="utf-8")
        assert first_pub.startswith("ssh-ed25519 ")

        rc2 = mod.main(["--setup-ssh", "--config", str(cfg_file)])
        assert rc2 == 0
        assert target_pub.read_text(encoding="utf-8") == first_pub
        captured = capsys.readouterr().out
        assert "already exists" in captured

    def test_verify_oci_key_fingerprint_detects_mismatch(self, tmp_path: Path) -> None:
        priv_path, _, fp = mod.generate_oci_key_pair(tmp_path / "keys")
        oci_cfg = {
            "user": "ocid1.user.oc1..aaaaaaaaxxxx",
            "tenancy": "ocid1.tenancy.oc1..aaaaaaaayyyy",
            "region": "ap-mumbai-1",
            "fingerprint": "00:11:22:33:44:55:66:77:88:99:aa:bb:cc:dd:ee:ff",
            "key_file": str(priv_path),
        }
        with pytest.raises(mod.ConfigError, match="fingerprint mismatch"):
            mod.verify_oci_key_fingerprint(oci_cfg)

        oci_cfg["fingerprint"] = fp
        mod.verify_oci_key_fingerprint(oci_cfg)

    def test_main_preflight_401_logs_actionable_guidance(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", _base_config_dict(tmp_path))
        err_401 = oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "Auth failed")

        with (
            patch.object(
                mod,
                "create_oci_clients",
                return_value=(MagicMock(), MagicMock(), MagicMock()),
            ),
            patch.object(mod, "resolve_subnet_id", side_effect=err_401),
        ):
            rc = mod.main(["--config", str(cfg_file), "--dry-run"])

        assert rc == 1
        out = capsys.readouterr().out
        assert "401 NotAuthenticated" in out
        assert "Profile -> My Profile -> API Keys" in out

    @pytest.mark.parametrize(
        "section,field,val",
        [
            ("image", "image_id", "ocid1.image.oc1..example"),
            ("instance", "compartment_id", "ocid1.compartment.oc1..example"),
            ("network", "vcn_id", "ocid1.vcn.oc1..example"),
        ],
    )
    def test_rejects_placeholder_example_ocids(
        self, tmp_path: Path, section: str, field: str, val: str
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw[section][field] = val
        cfg_file = _write_yaml(tmp_path / "placeholder.yaml", raw)
        with pytest.raises(mod.ConfigError, match="Placeholder OCID"):
            mod.load_config(cfg_file)


class TestEmailNotifications:
    def test_email_env_vars_override_yaml_and_missing_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["email"] = {"enabled": True}
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)

        monkeypatch.delenv("SMTP_USERNAME", raising=False)
        monkeypatch.delenv("GMAIL_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)
        monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
        with pytest.raises(mod.ConfigError, match="Email is enabled"):
            mod.load_config(cfg_file)

        monkeypatch.setenv("GMAIL_USER", "me@gmail.com")
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
        cfg = mod.load_config(cfg_file)
        assert cfg.email.enabled is True
        assert cfg.email.username == "me@gmail.com"
        assert cfg.email.to_email == "me@gmail.com"

    def test_send_email_message_uses_starttls_and_sends(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent_messages: list[Any] = []

        class FakeSMTP:
            def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
                self.host = host
                self.port = port
                self.tls_started = False
                self.logged_in: tuple[str, str] | None = None

            def __enter__(self) -> "FakeSMTP":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def ehlo(self) -> None:
                return None

            def starttls(self) -> None:
                self.tls_started = True

            def login(self, user: str, password: str) -> None:
                self.logged_in = (user, password)

            def send_message(self, msg: Any) -> None:
                sent_messages.append((self.host, self.port, self.tls_started, self.logged_in, msg))

        email_cfg = mod.EmailConfig(
            enabled=True,
            smtp_host="smtp.gmail.com",
            smtp_port=587,
            username="me@gmail.com",
            password="app-password",
            from_email="me@gmail.com",
            to_email="me@gmail.com",
        )
        monkeypatch.setattr(mod.smtplib, "SMTP", FakeSMTP)
        mod.send_email_message(email_cfg, "Test Subject", "Hello World")

        assert len(sent_messages) == 1
        host, port, tls_started, logged_in, msg = sent_messages[0]
        assert (host, port, tls_started) == ("smtp.gmail.com", 587, True)
        assert logged_in == ("me@gmail.com", "app-password")
        assert msg["Subject"] == "Test Subject"
        assert msg["To"] == "me@gmail.com"
        assert "Hello World" in msg.get_content()

    def test_main_test_email_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = _base_config_dict(tmp_path)
        raw["email"] = {
            "enabled": True,
            "username": "me@gmail.com",
            "password": "app-password",
        }
        cfg_file = _write_yaml(tmp_path / "cfg.yaml", raw)
        calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            mod,
            "send_email_message",
            lambda _cfg, subject, body: calls.append((subject, body)),
        )
        rc = mod.main(["--config", str(cfg_file), "--test-email"])

        assert rc == 0
        assert len(calls) == 1
