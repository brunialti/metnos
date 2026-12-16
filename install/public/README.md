# Metnos public install overview

Entry page for a Metnos instance cloned from GitHub. There is one supported installer,
`install/bootstrap.sh`. The complete guide is [`../README.md`](../README.md).

## Quick start

Use a regular account with sudo on **Ubuntu 24.04 x86-64** with systemd. Allow 8 GB
free plus space for models. Start on a trusted network. The web interface uses plain
HTTP on port 8770 on all interfaces. Keep this port off the public Internet.

Setup works in an interactive terminal, including over SSH. No desktop or
graphical browser is required on the server. Open the private link on your own
computer as described in the [SSH instructions](../README.md#first-access-over-ssh).

```bash
sudo apt-get update
sudo apt-get install git python3.12 python3.12-venv
git clone --depth 1 https://github.com/brunialti/metnos.git
cd metnos
bash install/bootstrap.sh --help
```

**Choose before setup.** For a first installation, keep the local defaults. To reuse
a model server or other services, [prepare a service profile](../SERVICES.md)
first. Review the Ubuntu packages proposed by apt, then check your system.

```bash
packages=$(bash install/bootstrap.sh --packages) && sudo apt-get install $packages
bash install/bootstrap.sh --check
```

The check may prepare `.venv` in the clone. If a requirement fails, fix it and
repeat the check. Once it passes, run the installer as your regular user.

```bash
bash install/bootstrap.sh
```

Setup runs in English. Choose the app language, read the notice and review the plan before sudo.
The bar counts saved phases out of six. To resume, run the same command with the
same profile. Optional accounts can wait.

Open **one** of the private first-access links within 15 minutes. Keep it secret.
Ask “What time is it, and which time zone are you using?” in chat to check a real
request. The [installation guide](../README.md)
covers downloads, troubleshooting and getting a fresh link.

## Models are configuration, not code

Metnos is self-contained: runtime, executors, web chat and text embeddings are in this
repository and run locally. Only the language model is your choice.

Metnos sees logical **tiers** (`fast`, with the levels `micro`, `procedural` and `fidelity`;
`middle`; `wise`; `creative`; `frontier`), never model names. Local tiers may share one
compatible llama-server endpoint or use separate ones, local or remote. `frontier`, the cloud
tier, is opt-in.

To change a model after installation open **Settings → System → Models** in the web chat.
The page shows the tier bindings in effect, where they come from and their generation
parameters; edit and save there, or use **Restore** for the defaults of the installed
version. No reinstall is needed.

See [`../../README.md`](../../README.md) for the project overview and
[`../INSTALL_NOTES.md`](../INSTALL_NOTES.md) for the rules the installer must keep.
