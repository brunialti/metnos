# Install Metnos

One guided installer sets up a complete Metnos server on Linux: a dedicated service account,
the verified code, models, helper services and a first-access link.

> **[Download the installation video](https://raw.githubusercontent.com/brunialti/metnos/main/support/videos/Metnos-installation-EN.mp4)** (English, 9 min 18 s, MP4, 26.8 MB) · [English subtitles (SRT)](https://raw.githubusercontent.com/brunialti/metnos/main/support/videos/Metnos-installation-EN.srt)
>
> Follow all six phases in a real terminal, from the first checks to opening
> the web interface through an SSH tunnel. Only long waits are shortened.

## 1. Prepare Ubuntu

Use a regular account with sudo on Ubuntu 24.04 x86-64 with systemd and Internet
access. Allow **8 GB free plus the models** and preferably at least 8 GB RAM.
A GPU is optional. For an all-local setup allow about 6.4 GB of downloads
(embeddings, vision, search, one country for geocoding and a browser) plus the
text model selected for your hardware. Keep the terminal open during long steps.
An interactive terminal is enough, including over SSH. No desktop, display or
X11 forwarding is required. The browser service runs in the background.

Use a trusted private network. The server listens on all interfaces on port 8770
over plain HTTP. Keep that port inaccessible from the Internet.

```bash
sudo apt-get update
sudo apt-get install git python3.12 python3.12-venv
git clone --depth 1 https://github.com/brunialti/metnos.git
cd metnos
bash install/bootstrap.sh --help
```

If you already cloned the repository, use that folder. Skip the clone command.

## 2. Choose local or existing services

- **First installation** — use the local defaults. No account or API key is needed.
- **Already running a compatible service?** Follow [SERVICES.md](SERVICES.md)
  before the check. Declare only what you want to reuse. Metnos prepares the rest
  locally. If a declared service fails, setup stops so you can fix it.

The following command asks apt to show and install the full local package set from
[the manifest](manifest.toml). With existing services you can instead select
[only their prerequisites](INSTALL_NOTES.md#2-prerequisites). Keep `polkitd`.

```bash
packages=$(bash install/bootstrap.sh --packages) && sudo apt-get install $packages
bash install/bootstrap.sh --check
```

`--check` can set up the Python environment in the clone. It checks disk, system
programs, the running systemd version and declared endpoints. It never starts
the six phases. Resolve required failures and repeat the check before continuing.

## 3. Install or resume

Run this as your regular user. The installer asks for sudo when it needs it.

```bash
bash install/bootstrap.sh
```

Setup always runs in English. Use **←** and **→** to move the pointer and
**Enter** to choose, or type the answer shown. The first choice sets the
language of the installed app. To use simple text prompts over a limited SSH
connection, start with `NO_COLOR=1 bash install/bootstrap.sh`.
Text mode also works on terminals with `TERM=dumb`.

Read the safety notice and enter the exact words shown **only
if you agree**. An empty answer stops here. At the next prompt, review the plan.
Answer no to stop before sudo. For later choices, Enter selects the displayed
default. The installer creates a separate `metnos` service account and fresh signing
keys. Never copy another instance’s keys.

| Phase | What to expect |
|---:|---|
| 1 | Check dependencies and prepare the service account’s folders. |
| 2 | Download and verify models and companions. Leave paid AI and the optional image classifier off unless you need them. |
| 3 | Verify the catalog and build the Tutor help index. On a CPU this can take several minutes. The timer shows elapsed time, not an estimate. |
| 4 | Create the admin key. Press Enter to skip optional accounts. To add them later, run `bash install/bootstrap.sh --force-phase 4`. |
| 5 | Activate signed system services and wait for the web interface to respond. |
| 6 | Choose the suggested skills or review each. Open one private link within 15 minutes. |

Google Workspace is connected after installation. Skip optional accounts now if
you just want to try the local chat.

The bar counts **saved phases out of six**. Individual downloads have their own
progress. After an interruption, repeat the same command in the same folder with
the same `services.toml`. Completed phases are kept and integrity checks run again.

### First access over SSH

If you already use SSH, open a second terminal **on your computer**. Replace
`user@server` with your usual SSH destination. Leave this command running.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18770:127.0.0.1:8770 user@server
```

Copy the private link that starts with `http://127.0.0.1:8770/` from phase 6.
In your own browser's address bar, change **only the port** to `18770` before
opening it. Keep the rest of the address intact. Use it once within 15 minutes.
Keep the link private. If it expires, run `bash install/bootstrap.sh --force-phase 6`
in the server's clone. Close the tunnel with Ctrl+C when finished.

This tunnel does not change the server's listening address. Still restrict
access to port 8770. If local port 18770 is busy, choose another free local
port in both the command and your browser.

### Options

| Option | Effect |
|---|---|
| `--help` or `--packages` | Show help or the Ubuntu package list without preparing Python. |
| `--check` | Check before setup. With a prepared environment, `./.venv/bin/python -B -m install --check` skips the bootstrap. |
| `--yes` | Use defaults after interactive consent. Skip optional accounts. Explicit paid settings in the profile still apply. sudo can still ask for a password. |
| `--force` | Ignore some phase 1 errors. Fix them first. Platform and integrity checks still apply. |
| `--force-phase N` | Repeat phase N and continue. Use 0 for consent, 4 for accounts or 6 for another private link. |
| `--only-phase N` | Run just one phase (1–6) with required preparation. Earlier phases must be complete. |

Use `services.toml` for existing services. `--skip` is unavailable.

## Where things are

| Content | Directory |
|---|---|
| Configuration and credentials | `/var/lib/metnos-service/.config/metnos` |
| Data, models and summary | `/var/lib/metnos-service/.local/share/metnos` |
| State and phase markers | `/var/lib/metnos-service/.local/state/metnos` |

The verified code and its Python live in separate root-owned stores. The `.venv` in the clone
only launches the installer. Existing service units that do not match are refused, never
overwritten.

## Models and services

- **Embeddings** (BGE-M3) are always local and run inside Metnos.
- **Text model:** local, or an existing compatible server declared in `services.toml`. A
  cloud model needs your explicit choice and its credentials; it is never chosen for you.
- **Vision** starts on demand. **Search** (SearXNG), **geocoding** (Photon) and the
  **browser** (Playwright) run as system services of the `metnos` account.
- **Long jobs** are off by default; turn them on in **Settings → System → Services**.
- Model settings are in **Settings → System → Models**; changing a model needs no reinstall.

Phase 2 asks whether to download the optional reCAPTCHA image-grid classifier,
[recaptcha-classification-57k](https://huggingface.co/DannyLuna/recaptcha-classification-57k)
(MIT license), from Hugging Face. The default answer is no and `--yes` leaves it out; without
it, image grids are left to you. To add it later:

```bash
sudo -H -u metnos bash -s captcha-grid < install/download_models.sh
```

The chosen services are part of the signed installation. Changing them later is not done by
editing generated files or restarting: it needs a new administrative release.

## First access and check

```bash
systemctl --failed
systemctl list-units 'metnos*'
curl http://127.0.0.1:8770/agent/health
```

Phase 6 prints the address for this server and for each private-LAN address, with a
first-access link that lasts 15 minutes and works once. The addresses, without the private token, are saved in
`/var/lib/metnos-service/.local/share/metnos/install_summary.md`.

Metnos listens on port 8770 and accepts the private LAN. The connection is plain HTTP: use a
trusted network or the [private SSH tunnel](#first-access-over-ssh). Never expose port 8770 to the Internet.

A health answer only proves that the server started. To finish the check, send a harmless
real request in the chat, such as “What time is it, and which time zone are you using?”, then
try Tutor and the services you chose.

## If something stops

| What you see | What to do |
|---|---|
| The installation was interrupted | Run `bash install/bootstrap.sh` again. |
| “Required system programs are missing” | Install the packages in step 2 and run again. |
| “The service profile differs from the prepared installation” | Restore the `services.toml` you started with. |
| A declared service does not answer | Fix the address or the service; nothing replaces it automatically. |
| The first-access link expired | Run `bash install/bootstrap.sh --force-phase 6` from the same clone. Do not share the link. |

More cases are in the troubleshooting table of [INSTALL_NOTES.md](INSTALL_NOTES.md).

## Updates

An existing installation is updated through the administrative release path, with a check of
the configuration and an agreed restart window.

[INSTALL_NOTES.md](INSTALL_NOTES.md) holds the rules for those who maintain the installer;
[`../README.md`](../README.md) describes the project and its security model.
