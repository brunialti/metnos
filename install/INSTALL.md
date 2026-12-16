# Install Metnos from a terminal

Start with the [installation guide](README.md) for Ubuntu 24.04 LTS.
An interactive terminal is enough, including over SSH. Use a regular account
with sudo access. Keep the server on a trusted private network.

From the repository root, preview the options and required packages.

```bash
bash install/bootstrap.sh --help
bash install/bootstrap.sh --packages
```

Install the prerequisites listed in the [guide](README.md#1-prepare-ubuntu).
If you have a model server, search engine or geocoder, [configure it](SERVICES.md)
before the first run. Otherwise the installer sets up local services.

```bash
bash install/bootstrap.sh --check
bash install/bootstrap.sh
```

Read the notice and review the plan before you proceed. Run the same command
to resume. The installer uses English. The language you select is for Metnos.

Keep the one-time link private. On a remote machine, follow the
[SSH instructions](README.md#first-access-over-ssh) before opening it.
See [troubleshooting](README.md#if-something-stops) for a failed check or an expired link.
