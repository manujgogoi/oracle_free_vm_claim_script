# OCI Always Free `VM.Standard.A1.Flex` Provisioning Automation

Automates launching an Oracle Cloud Infrastructure (OCI) **`VM.Standard.A1.Flex`** compute instance using a predefined image, size configuration, VCN/subnet, and single Availability Domain, retrying at a configurable interval when OCI returns capacity or transient errors.

## Always Free Guardrails

By default (`instance.enforce_always_free: true`), the script strictly enforces:

- **Shape:** `VM.Standard.A1.Flex` only
- **Compute:** `4.0` OCPUs and `12.0–24.0` GB memory (defaulting to `4.0` OCPUs and `24.0` GB memory; optional `memory_fallback_gbs` list within `12.0–24.0` GB)
- **Boot Volume:** `47–200` GB (and `<= 200` GB combined boot + block volume storage in the compartment), `boot_volume_vpus_per_gb` unset or `10`
- **Oracle Linux Image:** Defaults to `operating_system: "Oracle Linux"` and automatically resolves the newest Oracle Linux ARM64 platform image compatible with `VM.Standard.A1.Flex` when `image.image_id` is `null` (optionally pin `operating_system_version: "9"` or `"8"`)
- **Preflight Checks:** Verifies Oracle Linux OS and ARM64 image compatibility with `VM.Standard.A1.Flex`, VCN/subnet resolution, and existing compartment Always Free quotas before entering the retry loop
- **Attempt Logging & Telegram Alerts:** Records every launch attempt and result to `./oci_launch.log` and `./oci_attempts.jsonl`, and sends a Telegram message on creation success with the timestamp and instance status

## Setup

1. Create and activate a virtual environment, then install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. Set up OCI API credentials (choose one option):
   - **Option A — Interactive Setup Wizard (recommended if `~/.oci/config` does not exist yet):**
     ```powershell
     python create_oci_instance.py --setup-oci
     ```
     This generates an RSA API key pair in `~/.oci/`, prints the public key to paste in Oracle Cloud Console (**Profile -> My Profile -> API Keys -> Add API Key**), writes `~/.oci/config`, and can list your Availability Domains, VCNs, and Subnets.
   - **Option B — Direct Credentials (no `~/.oci/config` needed):**
     Set `auth.mode: direct` in `oci_instance_config.yaml` (or set `$env:OCI_USER`, `$env:OCI_TENANCY`, `$env:OCI_FINGERPRINT`, `$env:OCI_REGION`, and `$env:OCI_KEY_FILE` / `$env:OCI_KEY_CONTENT`).

3. Copy the example config and fill in your OCIDs and SSH public key path:

   ```powershell
   Copy-Item oci_instance_config.example.yaml oci_instance_config.yaml
   ```

   If you don't have an SSH key pair yet (e.g. `~/.ssh/id_ed25519.pub`), generate one with:

   ```powershell
   python create_oci_instance.py --setup-ssh --config oci_instance_config.yaml
   ```

4. Set your Telegram Bot Token and Chat ID (either in `.env`, environment variables, or `oci_instance_config.yaml` — `.env` in the config/script folder is loaded automatically):
   ```powershell
   $env:TELEGRAM_BOT_TOKEN = "<your-bot-token>"
   $env:TELEGRAM_CHAT_ID = "<your-chat-id>"
   ```

## Usage

Test Telegram delivery before starting:

```powershell
python create_oci_instance.py --config oci_instance_config.yaml --test-telegram
```

Run preflight validation (auth, VCN/subnet resolution, image compatibility, Always Free quota check) without launching an instance:

```powershell
python create_oci_instance.py --config oci_instance_config.yaml --dry-run
```

Start the automated provisioning loop:

```powershell
python create_oci_instance.py --config oci_instance_config.yaml
```

Useful CLI overrides:

- `--interval 60` — override retry interval in seconds
- `--max-retries 100` — stop after N retry attempts (`0` = retry indefinitely)
- `--log-file oci_launch.log` — override human-readable log file path
- `--attempts-file oci_attempts.jsonl` — override JSONL per-attempt log file path
- `--test-telegram` — send a test Telegram notification and exit
- `--setup-oci` — interactive wizard to generate an API key pair and `~/.oci/config`
- `--setup-ssh` — generate an Ed25519 SSH key pair at your configured `ssh_public_key_file`
- `--allow-paid` — disable Always Free shape/size enforcement
- `--allow-any-os` — disable Oracle Linux OS enforcement

## Running Unit Tests

```powershell
pytest -v
```
