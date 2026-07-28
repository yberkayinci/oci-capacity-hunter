# OCI Capacity Hunter

Keep retrying an Oracle Cloud instance launch until capacity frees up — then
grab it.

Oracle's Always Free ARM shapes (`VM.Standard.A1.Flex`) are heavily
oversubscribed. Trying to launch one usually fails with:

```
Out of capacity for shape VM.Standard.A1.Flex in availability domain AD-2.
```

Capacity *does* come back, but in short and unpredictable windows. Catching one
by hand means sitting at the console clicking **Create** all day. This tool does
that for you, politely and unattended.

## What it does

- **Rotates availability domains** — capacity is tracked per AD, so AD-1 can be
  free while AD-2 is full.
- **Falls back to smaller sizes** — tries `2 OCPU / 12 GB` first, then
  `1 OCPU / 6 GB`, which is far easier to place. Configurable.
- **Survives rate limiting** — Oracle returns HTTP 429 if you ask too often.
  The hunter backs off and keeps going instead of dying.
- **Knows the difference between "no capacity" and a real error** — a wrong
  OCID or a permission problem stops the run immediately with a clear message,
  instead of looping forever.
- **Reports the public IP** — waits for the VNIC, then prints the IP and the
  SSH command.

## Requirements

- Python 3.11+ (uses `tomllib` from the standard library)
- An OCI account and an API key

```bash
pip install -r requirements.txt
```

## Setup

### 1. Create an API key

In the OCI Console: **profile icon → My profile → API keys → Add API key →
Generate API key pair**. Download the private key, click **Add**, and copy the
configuration preview into `~/.oci/config`:

```ini
[DEFAULT]
user=ocid1.user.oc1..xxxx
fingerprint=xx:xx:xx:...
tenancy=ocid1.tenancy.oc1..xxxx
region=eu-frankfurt-1
key_file=/absolute/path/to/your_api_key.pem
```

### 2. Create the network first

Create the VCN through **Networking → Virtual Cloud Networks → Start VCN
Wizard → VCN with Internet Connectivity**. This gives you a public subnet with
an internet gateway and working route rules. Creating a VCN inline from the
instance form is a common source of unreachable machines.

### 3. Fill in the config

```bash
cp config.example.toml config.toml
python hunter.py discover     # prints your ADs, subnets and images
```

Paste the values from `discover` into `config.toml`. Pick the subnet marked
`PUBLIC`, and an image whose architecture matches the shape (Ampere A1 is ARM).

### 4. Check it, then hunt

```bash
python hunter.py run --dry-run   # validates config, launches nothing
python hunter.py run             # hunts until it wins
```

Typical output:

```
00:10:07  OCI Capacity Hunter starting
00:10:07  Target      : erp-audit-demo  (VM.Standard.A1.Flex)
00:10:07  Domains     : AD-1, AD-2, AD-3
00:10:07  Sizes       : 2c/12GB, 1c/6GB
00:10:07  Pace        : one attempt every 45s
00:10:09  #1    2c/12GB AD-1 : no capacity
00:10:55  #2    2c/12GB AD-2 : no capacity
...
02:41:30  ==============================================================
02:41:30  CAPTURED after 187 attempts in 2:31:23
02:41:30  Shape       : VM.Standard.A1.Flex  1c/6GB
02:41:35  PUBLIC IP   : 130.61.x.x
```

Leave it running — a machine that sleeps or loses its network stops hunting.

## Configuration reference

| Key | Meaning |
|---|---|
| `instance.compartment_id` | Where to create the instance (root compartment is fine) |
| `instance.subnet_id` | Public subnet OCID |
| `instance.image_id` | OS image; architecture must match the shape |
| `instance.ssh_public_key_path` | Path to your `.pub` key |
| `instance.shape` | Default `VM.Standard.A1.Flex` |
| `instance.boot_volume_gb` | Default 50 |
| `hunting.availability_domains` | Empty list = use all domains in the region |
| `hunting.shape_configs` | Sizes to try, best first |
| `hunting.attempt_interval_seconds` | Delay between attempts (default 45) |
| `hunting.throttle_backoff_seconds` | Pause after HTTP 429 (default 300) |

## Notes

- **Free tier limits change.** Oracle reduced the Always Free Ampere A1
  allowance from 4 OCPU / 24 GB to 2 OCPU / 12 GB in June 2026. Check the
  current limits before setting `shape_configs` above your entitlement — a
  request over quota fails with an error, not a capacity message.
- **Home region is permanent.** Always Free resources only exist in the region
  you chose at signup, so the hunter can only search there.
- **Be a good citizen.** The default pacing exists for a reason; hammering the
  API gets you throttled and does not find capacity any faster.
- The tool never reads your private keys — only the `.pub` file it puts in the
  instance metadata.

## License

MIT — see [LICENSE](LICENSE).
