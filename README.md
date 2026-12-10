# Crypto Cartel Robot

Live Polymarket copy-trading software. It can submit real orders and use funds in the configured wallet. The source is available at [GitHub](https://github.com/carteloriginal/polymarketcopytrading).

Website: [cryptocartel.trade](https://cryptocartel.trade)

## Requirements

- Ubuntu Server 26.04 LTS
- Python 3.11 or newer
- A Polymarket account and a dedicated trading wallet
- A Crypto Cartel license for service mode

## 1. Prepare Ubuntu and create the `cartel` user

Connect using the server's initial administrator account. If you are already `root`, omit `sudo` from these commands.

```bash
sudo apt update
sudo apt full-upgrade -y
sudo reboot
```

Reconnect after the reboot, then create a separate, non-administrator account and install system packages:

```bash
sudo adduser --disabled-password --gecos "" cartel
sudo apt install -y git python3 python3-venv python3-pip tmux ca-certificates
sudo -iu cartel
```

If you are logged in as `root`, switch users with `su - cartel` instead. Keep the bot account out of the `sudo` group.

## 2. Install the robot directly as `/home/cartel/bot1`

The repository is public, so the server can clone it over HTTPS without a GitHub key. Run these commands as the `cartel` user:

```bash
cd /home/cartel
git clone https://github.com/carteloriginal/polymarketcopytrading.git bot1
cd /home/cartel/bot1
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
cp instance.example.yaml instance.yaml
chmod 600 .env instance.yaml
```

If an earlier install already created `/home/cartel/bot1/polymarketcopytrading`, back up its `.env` and `instance.yaml` first if you need them. Removing `/home/cartel/bot1` deletes those files and the old virtual environment. Then clone directly into the desired final directory:

```bash
cd /home/cartel
rm -rf -- /home/cartel/bot1
git clone https://github.com/carteloriginal/polymarketcopytrading.git bot1
cd /home/cartel/bot1
```

If virtual-environment creation reports that `ensurepip` is unavailable, install the matching Ubuntu venv package from an administrator account. On Ubuntu 26.04 with Python 3.14, use:

```bash
sudo apt update
sudo apt install -y python3.14-venv
```

Then, as `cartel`, recreate the venv and install dependencies:

```bash
cd /home/cartel/bot1
rm -rf .venv
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

## 3. Configure credentials and instance

```bash
nano .env
nano instance.yaml
```

For **service mode**, set the license and the private key of the wallet signer in `.env`:

```dotenv
CRYPTOCARTEL_LICENSE_KEY=your_license_key
POLYMARKET_PRIVATE_KEY=your_wallet_private_key
POLYMARKET_FUNDER=your_deposit_wallet_address
POLYMARKET_SIGNATURE_TYPE=3
```

Use the last two settings when Polymarket identifies the account wallet as a **Deposit Wallet**. `POLYMARKET_FUNDER` is its public address from the Polymarket profile menu; `POLYMARKET_PRIVATE_KEY` remains the private key of its owner/signer. The wallet type setting is based on the account wallet, not whether you sign in with email or MetaMask: `0` is EOA, `1` Polymarket Proxy, `2` Gnosis Safe, and `3` Deposit Wallet. For a Deposit Wallet, do not use `1` or `2`; they select different wallet types. See [Polymarket wallet types](https://docs.polymarket.com/trading/wallets-auth).

In `instance.yaml`, set the instance number assigned to the license. The service provides the assigned traders, copy ratio, and market categories. `interface_language` is local to this installation. Set `hide_traders: true` to show trader names and wallet addresses as `Anon` in terminal output; profile links remain active. Supported language codes: `en`, `ru`, `zh`, `kk`, `es`, `pr`, `fr`, `de`, `tr`, `ka`, `ko`, `vn`, `th`, and `id`.

Optional `.env` values are documented in `.env.example`. Add them only if your wallet or enabled features need them. Keep `.env` and `instance.yaml` private; both are ignored by Git. Use a dedicated wallet and keep only the intended trading balance in it.

## 4. Install another bot on the same server

Each bot needs its own directory, `.env`, `instance.yaml`, virtual environment, and tmux session. Clone the public repository again into `/home/cartel/bot2`:

```bash
cd /home/cartel
git clone https://github.com/carteloriginal/polymarketcopytrading.git bot2
cd /home/cartel/bot2
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
cp instance.example.yaml instance.yaml
chmod 600 .env instance.yaml
```

Edit `/home/cartel/bot2/.env` and `/home/cartel/bot2/instance.yaml` for bot2. Use the license and instance number assigned to bot2; do not run two processes with the same licensed instance. Keep bot2's configuration separate from bot1's.

Check bot2's configuration, then create its own tmux session and start the bot inside it:

```bash
cd /home/cartel/bot2
.venv/bin/python -u run.py --check
tmux new-session -d -s bot2 -c /home/cartel/bot2
tmux attach -t '=bot2'
```

At the tmux prompt, run:

```bash
.venv/bin/python -u run.py
```

Detach with `Ctrl-b`, then `d`. Reattach with `tmux attach -t '=bot2'`. Repeat this section with a new directory, configuration, licensed instance, and tmux session name for each additional bot.

## 5. Check and start bot1

The configuration check does not submit orders:

```bash
.venv/bin/python -u run.py --check
```

After reviewing the configuration, start live trading in tmux:

```bash
tmux new-session -d -s cartel -c "$PWD" '.venv/bin/python -u run.py'
tmux attach -t '=cartel'
```

Detach with `Ctrl-b`, then `d`. Reattach with `tmux attach -t '=cartel'`.

## Standalone mode

Standalone mode uses one configured source trader and does not require a Crypto Cartel license. Copy `instance-standalone.example.yaml` to `instance.yaml`, then set `trader_wallet`, `trader_name`, and `ratio`. The Polymarket wallet key is still required for live orders.

## 6. Automatic updates

At every start, the bot checks the public GitHub `main` branch before importing its trading code. If a fast-forward update is available, it installs the updated source and refreshes Python dependencies before starting. If GitHub is temporarily unavailable, it starts the installed version and shows a `NETWORK` notice. If the local checkout has tracked edits or cannot be fast-forwarded, it leaves those files untouched and starts the installed version.

Updates are fetched from the public GitHub HTTPS URL. Users do not need a GitHub account, SSH key, or personal access token to update the bot.

Automatic updates preserve `.env`, `instance.yaml`, logs, and trading state. These files are excluded from Git. If a source update changes dependencies and pip cannot install them, startup stops so the bot does not run with an incomplete environment.

To update manually or resolve a fast-forward warning, stop the running process and run:

```bash
cd /home/cartel/bot1
git pull --ff-only origin main
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -u run.py --check
.venv/bin/python -u run.py
```

Run these commands as `cartel`. After resolving the checkout, start the bot normally; the startup check will run again.

For bot2, use `/home/cartel/bot2` in place of `/home/cartel/bot1` and update it from its own directory. Repeat separately for each bot installation.
