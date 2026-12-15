<p align="center">
  <img src=".github/logo.svg" width="64" height="64" alt="tempmail">
</p>

<h1 align="center">tempmail</h1>
<p align="center">
  <b>Zero-dependency disposable mail CLI, SSE OTP/link watcher, and sandboxed local web reader.</b>
</p>

---

`tempmail` creates a temporary address against a bearer-authenticated REST/SSE backend (`TEMPMAIL_URL`), streams incoming mail over `/v1/stream`, extracts OTP codes or confirmation links, copies the hit to your clipboard, and includes a loopback web reader with strict CSP and allowlisted HTML email sanitization.

> **Backend requirement:** Expects a compatible API server URL in `TEMPMAIL_URL` (or `$XDG_CONFIG_HOME/tempmail/url`) and a bearer token in `TEMPMAIL_TOKEN` (or `$XDG_CONFIG_HOME/tempmail/token`).

## Install

Zero runtime dependencies (Python 3.10+ stdlib only):

```sh
pipx install git+https://github.com/omsingh02/tempmail
```

Or from a local clone:

```sh
pip install .
```

Optional clipboard support uses `wl-copy`, `xclip`, `xsel`, `pbcopy`, or `clip.exe`.

## Usage

```sh
# Create an address (copies it), wait for the first OTP or link, copy hit
tempmail
tempmail github -e github.com --ttl 3600

# Create and exit immediately
tempmail -a

# Resume waiting on the last or specified address
tempmail wait
tempmail wait mylocal --new -t 120 --raw

# Inspect, list, delete, or open the local web reader
tempmail ls
tempmail show 42
tempmail rm mylocal
tempmail ui
```

Exit codes: `0` on code/link extracted (or command completion), `1` on error, `124` on watch timeout.

<details>
<summary>Expected backend API endpoints</summary>

Authenticated via `Authorization: Bearer <TEMPMAIL_TOKEN>`:

- `GET /v1/addresses` -> `[{local, address, expect, messages, expires}]`
- `POST /v1/addresses` (`{label, expect, ttl_s}`) -> `{local, address, ...}`
- `DELETE /v1/addresses/{local}`
- `GET /v1/messages?address={local}` and `GET /v1/messages/latest`
- `GET /v1/messages/{id}/raw` -> RFC 5322 bytes
- `GET /v1/stream?address={local}&since={id}` -> SSE (`event: message`)

</details>

## Test

```sh
ruff check .
PYTHONPATH=src pytest -v
```

## License

[MIT](LICENSE)
