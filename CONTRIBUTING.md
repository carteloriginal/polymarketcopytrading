# Contributing

This repository is in private beta. Coordinate changes with the repository owner before opening a pull request.

## Development setup

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
cp instance-standalone.example.yaml instance.yaml
```

Use placeholder credentials only in local, ignored files. Never use a funded wallet for development or include credentials, account state, logs, or real user data in a pull request.

## Before submitting

```sh
.venv/bin/python -m compileall -q cartel run.py
git status --short
```

Keep changes focused, describe the behavior change, and include safe reproduction steps. Do not include private server URLs, license keys, wallet secrets, proxy credentials, or account identifiers.
