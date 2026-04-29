# az-inventory

**Azure Resource Hierarchy & Inventory CLI — KQL-powered.**

Visualise and query the full Azure resource hierarchy (management groups → subscriptions → resource groups → resources) from the terminal, using Azure Resource Graph for efficient, cross-subscription queries.

## Install

This is a public repo — plain HTTPS works everywhere, no SSH key or PAT needed.

```bash
uv tool install "git+https://github.com/vijayet1/utilities.git#subdirectory=azure"
```

> Don't have `uv`? Install it first:
> ```bash
> curl -LsSf https://astral.sh/uv/install.sh | sh
> source ~/.bashrc   # or ~/.zshrc on macOS
> ```

Then make sure `~/.local/bin` is on your PATH:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && source ~/.bashrc
```

## Platform setup

### macOS

```bash
# Prerequisites
curl -LsSf https://astral.sh/uv/install.sh | sh
brew install azure-cli

# Install
uv tool install "git+https://github.com/vijayet1/utilities.git#subdirectory=azure"

# Authenticate
az login

# Verify
az-inventory diag
```

---

### WSL (Windows Subsystem for Linux)

```bash
# Prerequisites
curl -LsSf https://astral.sh/uv/install.sh | sh && source ~/.bashrc
curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash

# Install
uv tool install "git+https://github.com/vijayet1/utilities.git#subdirectory=azure"

# Authenticate (device-code, paste code in Windows browser)
az login --use-device-code

# Verify
az-inventory diag
```

---

### Azure Cloud Shell

Already authenticated and has Python 3.10+ — just install `uv` and the tool:

```bash
# Install uv (ephemeral — see persistence tip below)
curl -LsSf https://astral.sh/uv/install.sh | sh && source ~/.bashrc

# Install az-inventory
uv tool install "git+https://github.com/vijayet1/utilities.git#subdirectory=azure"

# Verify — no az login needed
az-inventory diag
```

> **Persistence tip** — `~` is ephemeral in Cloud Shell. Redirect uv to `~/clouddrive` so installs survive session restarts:
>
> ```bash
> cat >> ~/.bashrc << 'EOF'
> export UV_TOOL_DIR=~/clouddrive/.uv/tools
> export UV_TOOL_BIN_DIR=~/clouddrive/.local/bin
> export PATH="$UV_TOOL_BIN_DIR:$PATH"
> EOF
> source ~/.bashrc
>
> # Then install once — persists forever
> uv tool install "git+https://github.com/vijayet1/utilities.git#subdirectory=azure"
> ```

---

## Authenticate to Azure

```bash
az login                           # interactive (macOS / WSL with browser)
az login --use-device-code         # headless / WSL / Cloud Shell

# Or service principal (CI/CD):
export AZURE_TENANT_ID=<tenant-id>
export AZURE_CLIENT_ID=<app-id>
export AZURE_CLIENT_SECRET=<secret>
```

## Usage

```bash
az-inventory --help
az-inventory diag                              # diagnose auth & Resource Graph connectivity
az-inventory mg-tree --show-subs              # management group tree
az-inventory subs --mg LandingZones           # subscriptions in an MG
az-inventory rgs  --sub <id>                  # resource groups
az-inventory res  --summary                   # type → count (KQL summarize)
az-inventory res  --count                     # resource group → count
az-inventory res  --grouped --mg LandingZones # grouped by type, scoped to MG
az-inventory res  --csv > inventory.csv       # export
az-inventory --install-completion             # enable shell tab-completion
```

## Update

```bash
uv tool install "git+https://github.com/vijayet1/utilities.git#subdirectory=azure" --reinstall
```

## How it works

All queries run server-side via **Azure Resource Graph (KQL)** — one API call fans out across all subscriptions or an entire MG subtree. Pagination is automatic (up to 50 × 1,000 rows).

The management group hierarchy is reconstructed from `managementGroupAncestorsChain` embedded in every subscription — no tenant-scope Reader role required.

## Requirements

- Python ≥ 3.10
- [`uv`](https://docs.astral.sh/uv/)
- Azure CLI (`az login`) or service principal env vars
- Reader access on target subscriptions
