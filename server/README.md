<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

# weirkey-server

The Weirkey control plane: the request API, policy decisions, approvals, executors and the
evidence log. Most people run it as the container image; see the
[main README](https://github.com/Worked-Fine-In-Dev/weirkey#readme).

To install it from PyPI with the exact dependency versions each release was tested with, use
that release's hashed requirements file, after checking with the
[GitHub CLI](https://cli.github.com/) that the release workflow made it:

```bash
WEIRKEY_VERSION=0.4.0
curl -fsSLO https://github.com/Worked-Fine-In-Dev/weirkey/releases/download/v$WEIRKEY_VERSION/weirkey-server-requirements.txt
gh attestation verify weirkey-server-requirements.txt --repo Worked-Fine-In-Dev/weirkey \
    --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml \
    --source-ref "refs/tags/v$WEIRKEY_VERSION" \
  && pip install --require-hashes --no-deps -r weirkey-server-requirements.txt
```

A plain `pip install` of `weirkey-server` resolves every dependency to its newest release instead;
see [Install](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/docs/deploy/install.md).
