# Security policy

This repository is publicly available and under active development.

Do not report vulnerabilities in a public issue. Contact the repository owner through GitHub's private vulnerability reporting or another private channel agreed with the owner. Include the affected version, impact, and a minimal reproduction without real wallet credentials or funds.

Never commit or share `.env`, `instance.yaml`, wallet private keys, service license keys, GitHub tokens, proxy credentials, signed orders, or files from `logs/`. If a secret is exposed, revoke or rotate it at the issuing service before continuing to use the bot.

The startup updater fetches and runs the latest code from this repository and installs dependencies. It uses public HTTPS and does not need a GitHub credential, but the code runs with the bot user's permissions and can read that user's local `.env`. Keep the repository account and `main` branch secure, run the bot as a dedicated unprivileged user, and keep only the funds needed for trading in its wallet. A compromised upstream repository or dependency could access the bot's local credentials.
