<p align="center">
  <img src=".github/logo.svg" width="64" height="64" alt="tempmail">
</p>

<h1 align="center">tempmail</h1>
<p align="center">
  <b>Type one word. Get an inbox. The code lands on your clipboard.</b>
</p>

> **This repo is archived.** [tempmail-watcher](https://github.com/omsingh02/tempmail-watcher) does the same one-command job and works out of the box with public providers, so there is no backend to host. It is the maintained one, and it is on PyPI. This repo stays up as read-only reference for the other design: it talks to your own small HTTP API, streams mail over SSE and shows messages in a sandboxed local web page.

---

```console
$ tempmail github -e github.com
github-4821@mail.example.com   (copied)
waiting...
from    GitHub <noreply@github.com>
subject Your verification code
code    482913
copied
```

Paste the address into the signup form, paste the code when it asks. No inbox tab, no waiting, no spam afterwards.

- **One command.** Makes the address, waits for the mail, copies the code or the confirmation link.
- **Nothing to install but Python.** Zero dependencies, about 1,200 lines you can read in an evening.
- **Safe by default.** Mail is shown sandboxed with remote images blocked, so opening it can't tell the sender you did. Your token only ever goes to the host you configured.
- **Scriptable.** `-a` prints just the address, `wait --raw` just the code or link. Exit code `0` got it, `1` error, `124` timeout, `130` Ctrl-C.

## Install

```sh
uvx --from git+https://github.com/omsingh02/tempmail tempmail   # try it
pipx install git+https://github.com/omsingh02/tempmail          # keep it
```

The first run asks for your backend URL and token once, checks them and remembers them (or set `TEMPMAIL_URL` and `TEMPMAIL_TOKEN`; `tempmail login` redoes it). Python 3.10+. Clipboard via `wl-copy`, `xclip`, `xsel`, `pbcopy` or `clip.exe`.

## Use

```sh
tempmail                          # new address, wait for the first code or link
tempmail github -e github.com     # label it, only accept mail from github.com
tempmail -a                       # just the address
tempmail wait [local] [--new]     # keep waiting on the last (or a given) address
tempmail ls | show ID | rm LOCAL  # list, read, delete
tempmail ui                       # read your mail in a local web page
```

`-e` checks the From address, which senders can forge: it keeps stray mail out, it doesn't prove who sent it. Add SPF/DKIM checks on your backend if that matters.

## Backend

tempmail talks to a small HTTP API you host at `TEMPMAIL_URL` (`https://`, or `http://` for localhost only).

<details>
<summary>Endpoints</summary>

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
pytest
```

## License

[MIT](LICENSE)
