# go-deploy

The update agent of a GOcontroll Moduline Linux controller (Moduline L4, M1, HMI1; Debian bullseye,
bookworm or trixie on arm64). One Python 3 script (`go-deploy`, Python 3.9 or newer, `python3-paho-mqtt`),
run by systemd as `go-deploy.service`, configured by `/etc/go-deploy/go-deploy.conf`. Since 1.7.0 it also serves
a local HTTP endpoint on **TCP 8002**, where the GOcontroll Suite puts the controller in a fleet
([The local endpoint](#the-local-endpoint-tcp-8002)).

| File | What |
|---|---|
| `go-deploy` | the agent, installed as `/usr/local/bin/go-deploy` |
| `go-deploy.service` | the systemd unit (root, hardened, see below) |
| `go-deploy.conf.example` | an example config (legacy mode) |
| `CHANGELOG` | what changed per version, for whoever talks to go-deploy |
| `gocontroll-mqtt-bridge.py` | the bridge between the Moduline dashboard and EMQX; runs on the VPS, **not** on a controller |
| `.github/workflows/build-package.yml` | builds `go-deploy_<version>_all.deb` on a `v*` tag and publishes it to the public apt repository |
| `tests/` | unit tests (no paho, no root, no controller needed) |

## Three modes

The config decides:

- **blank**: no config file (a freshly flashed controller). No broker, no updates: go-deploy only serves its local
  endpoint and waits to be enrolled. The same when the config cannot be used (the reason is in the journal) or
  `python3-paho-mqtt` is missing.
- **legacy**: no `[apt]` section. The Moduline dashboard: a tarball, a version manifest and `post-install.sh`,
  commanded over the dashboard's EMQX broker. The protocol is the one of go-deploy 1.4 (see below).
- **fleet**: an `[apt]` section. The fleet of a GOcontroll Suite project: TLS to the project's own broker, and
  the application only as the Debian package `gocontroll-application` from the project's signed apt repository.

### Legacy mode

Config as in `go-deploy.conf.example`. MQTT client id `go-deploy-<serial>`, topics under
`<topic_prefix>/<serial>/` (default prefix `gocontroll`):

| Topic | Direction | Payload |
|---|---|---|
| `cmd/update` | in | `{download_url, version, app_id, sha256, files: [{source, destination, mode, owner, group, sha256}]}` |
| `status/update` | out, QoS 1, retained | `{"status": "running" \| "success" \| "failed", "version", "app_id", "agent_version"[, "error"]}` |
| `cmd/tunnel` | in | `{"duration": <seconds>}` (0 stops cloudflared) |
| `status/tunnel` | out, QoS 1 | `{"status": "active", "duration"}`, `{"status": "stopped"}`, `{"status": "error", "error"}` |

`running` is published on every connect (from `/etc/go-deploy/current-app.json`). An update downloads the
tarball, checks its SHA-256, extracts it, places the files of the manifest and runs `files/post-install.sh`.
Nothing is published on `status/online` in this mode (the dashboard's ACL does not allow it).

What changed in 1.5.0 (hardening, the protocol is the same):

- `sha256` is required; an update without it fails (`status: failed`).
- `download_url` must be `https://` on a host of `[agent] download_hosts` (comma separated, default
  `updates.gocontroll.tech`, where the dashboard serves its download links); a redirect is only followed to such
  a URL. TLS 1.2 or newer, certificate and host name verified. At most 512 MB.
- Extraction refuses the whole tarball when one member has an absolute name, a `..`, is a link, a device or a
  fifo: tarfile's `filter="data"` where Python has it, the same rules by hand on older Pythons (bullseye's 3.9).
  Setuid bits and the archive's owners are dropped.
- `files[].destination` must be absolute and normalised, `files[].source` a path inside the tarball; both are
  checked before anything is downloaded. Files are written through a temp file with an unpredictable name in
  the destination's directory, fsync and rename.
- The update runs in its own thread, so a long download no longer stops the MQTT keep-alive; a second command
  meanwhile is ignored, as before. A malformed command or tunnel payload is logged and ignored instead of
  stopping paho's network thread. A tunnel lasts at most 24 h.

### Fleet mode

go-deploy writes the config itself, with the apt source, its key and its pin, when the Suite adds the controller to a
project's fleet (`POST /fleet` on [the local endpoint](#the-local-endpoint-tcp-8002); until 1.7.0 go-upload-server did
that). It then starts again with the new settings, in the same process: the endpoint stays up. The repository is
public since Suite 0.74.0, so there is no apt login: go-deploy writes none, and removes
`/etc/apt/auth.conf.d/gocontroll-fleet.conf` of an earlier enrolment at every start and at every enrolment.

```ini
[mqtt]
broker = gs-qne46v94.mqtt.gocontroll.tech
port = 8884
tls = yes
username = D1AE-B001-B001-A001
password = <32 hex>

[agent]
serial_number = D1AE-B001-B001-A001
app_id = GS-QNE46V94
topic_prefix = gocontroll

[apt]
package = gocontroll-application
list = /etc/apt/sources.list.d/gocontroll-fleet.list
```

Fleet mode refuses to start without `tls = yes`, a password, a DNS name as broker, or a valid serial and App ID.

**Connection.** MQTT 3.1.1 over TLS (system CA store, certificate and host name verified, TLS 1.2 or newer, SNI),
user name and client id the serial number. Last will `gocontroll/<serial>/status/online` = `{"online":false}`
(QoS 1, retained); `{"online":true}` on every connect and `{"online":false}` on a clean stop. Subscribes to
`cmd/update`, `cmd/ping`, `cmd/cancel` and `cmd/tunnel` (QoS 1).

**Status** `gocontroll/<serial>/status/update`, QoS 1, **not retained** (the Suite's fleet agent takes a retained
status as a replay). On connect, after every change of the update state, on `cmd/ping` and `cmd/cancel` (with
their `req` copied in as `"req"`) and every 15 minutes:

```json
{ "platform": "linux", "app_id": "GS-QNE46V94", "version": "1.2.3", "local": false, "agent": "1.7.0",
  "controller": "Moduline L4", "hardware": "Moduline Mini V1.11", "os": "trixie", "ip": "192.168.1.13",
  "modules": [ { "slot": 1, "article": "20200206", "sw": "2.2.0" }, { "slot": 2, "article": null, "sw": null } ],
  "ota": { "target": "application", "state": "done", "version": "1.2.3", "req": "m-0123456789abcdef",
           "install": "now", "reason": null },
  "pending": null }
```

A failed install (since 1.6.0) also has `"detail"` in `ota`: what installing said (see step 6 below).

- `version`: the installed `gocontroll-application` (dpkg `install ok installed`, or `hold ok installed`), else null.
- `local`: a file of `files.list` differs from the package's copy in `/usr/share/gocontroll-application/files/`
  (the application was put there another way, e.g. Flash). Only a release of Suite contract 17 to 19 has `files.list`:
  since contract 20 (Suite 0.76.0) a release is an install script and its folder, which go-deploy cannot compare, so
  `local` is then `false`.
- `controller`, `hardware`: `/sys/firmware/devicetree/base/{platform,hardware}`. `os`: `VERSION_CODENAME`.
  `ip`: the first global IPv4 address (`ip -j addr`), Ethernet, then Wi-Fi, then 4G, then the rest.
- `modules`: from `/lib/firmware/gocontroll/modules.json` (go-modules); `go-modules scan` is never run.
- `ota`: the last update this agent handled (`/var/lib/go-deploy/ota.json`), null before the first. States
  `downloading`, `pending`, `flashing`, `done`, `failed`, `rejected`, `cancelled` (1.7.0); reasons `busy`, `invalid`,
  `package`, `download`, `signature`, `install`, `downgrade`, `dependency` (1.7.0). `detail` (only with
  `failed`/`install` since 1.6.0 and `failed`/`dependency` since 1.7.0): what apt said, as plain text.
- `pending` (1.7.0): the version that waits to be installed at the next start (`pending.json`), else null. Unlike
  `ota` it says what waits **now**: `ota.state` can be `pending` of an update that was since installed or replaced.
- Every version here (`version`, `ota.version`, `pending`) is written as the Suite writes it (`1.3.0-rc1`), never
  as Debian does ([Versions](#versions)).

**Update** `gocontroll/<serial>/cmd/update`:

```json
{ "apt": { "package": "gocontroll-application" }, "version": "1.2.3", "install": "now", "req": "m-0123456789abcdef" }
```

1. Exactly this shape, `version` x.y.z (at most three digits each) or x.y.z-rcN for a release candidate
   ([Versions](#versions)), `install` `now` or `boot`, `req` `[A-Za-z0-9_-]{1,40}`; anything else (also a `download_url`) is `rejected`/`invalid`. Another package:
   `rejected`/`package`. A retained `cmd/update` is ignored.
2. One at a time: `rejected`/`busy` while an update runs (that rejection is answered in a status but not kept in
   `ota.json`, so the running update stays visible). A new command replaces a pending one.
3. `boot` to an older version: `rejected`/`downgrade`. `now` may go back (`--allow-downgrades`).
4. `downloading`: `apt-get update` of the fleet source only
   (`-o Dir::Etc::sourcelist=<list> -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0`); output naming a
   signature (`NO_PUBKEY`, `not signed`, `BADSIG`, `is not valid`, …) is `failed`/`signature`, any other failure
   (also a `W:` that apt exits 0 on) `failed`/`download`. Then, only for a release that depends on other packages,
   the other sources ([Dependencies](#dependencies-of-a-release)). Then `apt-get --no-install-recommends
   --download-only install gocontroll-application=<v>` (`failed`/`download`, or `failed`/`dependency` with `detail`
   when apt says a dependency does not resolve).
5. `boot`: `/var/lib/go-deploy/pending.json` = `{version, req}`, state `pending`. At the next start of go-deploy
   (once the broker is connected and 10 s more, in which a `cmd/cancel` still drops it; or after 60 s without a
   broker) that version is installed from the apt cache (`--no-download`), then `pending.json` is removed.
6. `now`: `flashing`, `DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confdef -o
   Dpkg::Options::=--force-confold --no-remove --no-install-recommends [--allow-downgrades] install
   gocontroll-application=<v>`.
   On failure: `failed`/`install`, and one attempt to put the previous version back the same way from the cache
   (`--no-download --allow-downgrades`), with the outcome in the journal. Since 1.6.0 the failure carries `detail`:
   the last 20 lines of apt's output without its progress (`Reading package lists…`, `Unpacking …`, …), at most
   1000 characters and starting at a whole line, control characters as `?`. That is the output of the release's
   install script (the postinst of a Suite release shows it, and keeps it in
   `/var/log/gocontroll-application/install-<version>.log`) and dpkg's error, so the fleet in the Suite says why. The same version as installed is
   installed with `--reinstall` (puts the package's files back after a Flash).
7. `done`, and a status.

apt-get runs with `LC_ALL=C` (its output is read), waits up to 120 s for another apt or dpkg
(`DPkg::Lock::Timeout`), and is retried a few times when the lists are locked. Nothing the command names is
ever run; every program is started with an argument list, never through a shell.

**Cancel** `gocontroll/<serial>/cmd/cancel` (1.7.0), for a fleet that stops updating automatically while an update
still waits on a controller:

```json
{ "req": "c-0123456789abcdef" }
{ "req": "c-0123456789abcdef", "version": "1.2.3" }
```

- Exactly `{req}` or `{req, version}` (`req` and `version` as in `cmd/update`); anything else, and a retained
  `cmd/cancel`, is logged and ignored (no status).
- It drops the update that waits for the next start: `pending.json` is removed, `ota` becomes
  `{state: "cancelled", version, req, install: "boot", reason: null}` with the version and `req` **of the update
  that was dropped**, and `pending` becomes null. An `install: boot` that is still downloading is dropped too: it
  ends `cancelled` instead of `pending` (the download itself runs out; the package stays in the apt cache, unused).
- With `version`, only an update to exactly that version is dropped (so a cancel that comes late cannot drop the
  update that replaced it).
- An install that runs (`flashing`, `install: now`, or the pending one once it started) is **never** stopped: a
  half-installed application is worse than an unwanted one.
- It is always answered with one status that has the cancel's `req` as `"req"`. Whether it worked is in that
  status: `pending` is null and `ota.state` is `cancelled`; when nothing waited, `ota` is what it was.
- A controller that was off: at its start it connects, publishes its status (`pending: "<version>"`) and waits
  10 s before installing. A fleet agent that sees `pending` of a version it no longer wants answers with
  `cmd/cancel`. Without a broker within 60 s the pending update is installed: it was accepted when it was sent.

### Versions

A release has one name everywhere outside dpkg and apt, the Suite's: `x.y.z`, or `x.y.z-rcN` for a release
candidate (`N` 1 to 99 without a leading zero, each of `x`, `y`, `z` at most three digits; pattern
`[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(-rc[1-9][0-9]?)?`, at most 16 characters). That is the form in `cmd/update`,
`cmd/cancel`, the status (`version`, `ota.version`, `pending`), `ota.json` and `pending.json`.

Debian orders `1.3.0-rc1` **above** `1.3.0` (a `-` starts a revision), so the Debian package of a release candidate
must be versioned `1.3.0~rc1` (a `~` sorts before everything). **The translation happens in two places only**: the
Suite's package builder writes `Version: 1.3.0~rc1` in the control file, and go-deploy turns `-rc` into `~rc` where
it hands a version to apt or dpkg and back where it reads one from dpkg. Nobody else ever sees a `~`.

- Order: `1.2.9 < 1.3.0-rc1 < 1.3.0-rc2 < 1.3.0-rc10 < 1.3.0 < 1.3.1-rc1`. go-deploy compares two releases itself;
  that is the same order `dpkg --compare-versions` gives on the `~rc` forms.
- A downgrade (also from `1.3.0` back to `1.3.0-rc2`) only with `install: now`; `boot` is `rejected`/`downgrade`.
- A package installed by hand with another kind of version is reported as dpkg names it and compared by dpkg.

### Dependencies of a release

A release may declare `Depends` (or `Pre-Depends`) on packages that are not in the fleet repository, for example
`go-modules (>= 2.2.0)` from `apt.gocontroll.tech`, or a library from Debian.

- After the fleet source is refreshed, go-deploy asks apt what the release depends on (`apt-cache show
  --no-all-versions gocontroll-application=<v>`). **No dependencies: nothing else is refreshed**, as before 1.7.0 (a
  controller on 4G does not download Debian's lists for it).
- With dependencies (or when apt cannot say): `apt-get update` of every source, so they resolve against current
  lists. This one is **best effort**: when another source cannot be reached, that is logged and the update goes on
  with the lists the controller has. The release installs when its dependencies resolve with those, and fails as
  `failed`/`dependency` when they do not, with `detail` = why the refresh failed and what apt said is missing.
- **The pin is unchanged, and it is what keeps this safe.** `/etc/apt/preferences.d/gocontroll-fleet` gives everything
  from the fleet host priority -1 and only `gocontroll-application` 100. A dependency can therefore never be
  installed **from the fleet repository**, whatever that repository offers: it comes from `apt.gocontroll.tech` or
  Debian at their normal priority, verified with their own keys. A fleet repository can ask for a GOcontroll or
  Debian package by name, never supply one. (The pin is by host name, so a fleet repository must not be served
  from the host of GOcontroll's own apt repository.)
- `--no-remove` stays: a release whose dependencies would remove a package fails instead. `--no-install-recommends`:
  only what the release needs. A dependency that was installed stays when the release itself fails and is rolled
  back; nothing is ever removed.

## The local endpoint (TCP 8002)

The station **Fleet** of the GOcontroll Suite enrols a controller from a page in the browser of someone who is on
the same network as the controller (Ethernet, usually 192.168.1.x). The page is HTTPS, the controller plain HTTP on
a private address: the browser allows that only with CORS and the Private Network Access preflight below.

- **Port 8002**, all IPv4 addresses, HTTP/1.0 (one request per connection). Chosen next to go-upload-server's 8001
  (same family, one firewall rule `8001-8002`), below 1024 nothing, and free on a Moduline image: 5000 is
  go-web-ui, 1880 Node-RED, 8743 go-provision, 8001 go-upload-server (which keeps `/upload` and `/xcp`).
- Runs in every mode, also blank. A port that is taken is tried again every 15 s; updates do not depend on it.
- Only the Python standard library; go-deploy is root, so everything below is checked before anything is done.

### Who may ask

| Check | Refusal |
|---|---|
| The peer address is private, loopback or link-local (10/8, 172.16/12, 192.168/16, 169.254/16, 127/8, fc00::/7, fe80::/10) | 403 `network` |
| `Host` is an IP address or `localhost`, with or without a port (a name is another site's name pointed at the controller: DNS rebinding) | 403 `host` |
| The path is one of the five below, exactly (no trailing slash; a query is ignored) | 404 `not_found` |
| `Origin`, when sent, is `https://suite.gocontroll.tools`, `https://suite.gocontroll.com`, or `http://localhost[:port]` / `http://127.0.0.1[:port]` (a developer's own Suite); exactly one `Origin` header | 403 `origin` |
| `/fleet` and `/fleet/nonce`: an `Origin` **must** be sent (a page of the Suite); `/info` and `/application/*` also answer without one (curl on the bench), as go-upload-server did | 403 `origin` |
| The method is the route's | 405 `method`, with `Allow` |

Every answer to an allowed Origin has `Access-Control-Allow-Origin: <that origin>` and `Vary: Origin`; every answer
has `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Connection: close` and `Server: go-deploy`. No
cookies or credentials are used (`Access-Control-Allow-Credentials` is never sent).

**Preflight** `OPTIONS <any of the five paths>` from an allowed Origin: `204`, no body, with
`Access-Control-Allow-Methods: GET, POST, OPTIONS`, `Access-Control-Allow-Headers: content-type`,
`Access-Control-Allow-Private-Network: true`, `Access-Control-Max-Age: 600`. Without an allowed Origin: 403 `origin`.

**Limits.** At most 16 connections at once (one more is closed unanswered), 10 s without a byte or 30 s for a whole
request closes it. A body needs exactly one `Content-Length`, at most 65536 bytes, and no `Transfer-Encoding`.

**Errors** are JSON: `{"error": "<code>", "message": "<a sentence in English>"}`, plus `"field"` (which field of
the body, e.g. `broker.port`) and `"retry_after"` (seconds, also as the header `Retry-After`) where they apply. A
message never repeats a value that was sent, and never a password, nonce or proof.

### `GET /info`

```json
{ "server": { "name": "go-deploy", "version": "1.7.0", "api": 3,
              "enrolment": { "v": 1, "blocks": ["broker", "apt"] } },
  "controller": { "platform": "Moduline L4", "hardware": "Moduline IV V3.06", "hostname": "moduline",
                  "serial": "D1AE-B001-B001-A001" },
  "application": { "running": true,
                   "elf": { "size": 1048576, "modified": 1796688000 },
                   "a2l": { "size": 204800, "modified": 1796688000, "epk": "build 42", "xcp_port": 50002 } },
  "fleet": { "mode": "fleet", "app_id": "GS-QNE46V94", "broker": "gs-qne46v94.mqtt.gocontroll.tech:8884",
             "agent": "1.7.0", "hasPassword": true, "enrolment": "proof" },
  "system": { "debian": "trixie" } }
```

As `GET /info` of go-upload-server 1.3.0, with these differences: `server.name` is `go-deploy`, `server.api` is 3,
`server.enrolment` is new, and `fleet` has `mode`, `hasPassword` and `enrolment`. Anything that is not known is
null (`elf`/`a2l` when the file is not there). Never a password.

- `server.enrolment.v`: the version of the body `POST /fleet` takes. `blocks`: the top-level objects of that body
  this go-deploy knows ([Unknown fields](#unknown-fields-and-what-comes-later)).
- `application.running`: `systemctl is-active go-simulink`. `elf`, `a2l`: `/usr/simulink/GOcontroll_Linux.{elf,a2l}`;
  `epk` and `xcp_port` from the first 64 KiB of the A2L.
- `fleet.mode`: `blank` (no config), `legacy`, `fleet`. `app_id`, `broker` (`host:port`) from the config.
- `fleet.hasPassword`: the controller has a configuration password.
- `fleet.enrolment`: what `POST /fleet` needs now.

  | `enrolment` | When | `POST /fleet` |
  |---|---|---|
  | `open` | **blank**: no configuration password and no `/etc/go-deploy/go-deploy.conf` | sets the password: send `config_password` |
  | `proof` | it has a configuration password | needs `proof` (ask a nonce first) |
  | `closed` | a config but no password: set up by the Moduline dashboard, or enrolled before 1.7.0 | refused (403 `closed`) until root opens it |

### `POST /application/start`, `POST /application/stop`

No body. `systemctl start|stop go-simulink`, then the answer of `GET /info`. 500 `systemctl` when it fails.

### The owner proof

The same as on a Moduline S1: whoever enrols a controller first gives it a **configuration password**; every later
enrolment must prove to know it, without sending it.

- **Blank** means freshly flashed: no configuration password and no go-deploy config. The first enrolment of a
  blank controller sends `config_password`: 20 characters of the Suite's alphabet
  (`ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789`: no `I`, `O`, `l`, `0`, `1`; pattern
  `[A-HJ-NP-Za-km-z2-9]{20}`), made by the Suite (`newConfigPassword`), which keeps it with the project. go-deploy
  stores it in `/etc/go-deploy/config-password` (root, 0600; as it is, because the proof needs the password itself).
- **The way back to blank is flashing the image again.** Nothing over the network or MQTT removes the password.
- **A controller with a config but no password is not blank** (`closed`): otherwise this version would let anyone on
  the network of a controller in the field move it to a fleet of their own. Someone with root on it (SSH, serial
  console) runs `go-deploy open-enrolment`: the next enrolment within 30 minutes is taken as a first one (it sets
  the password), once. `go-deploy close-enrolment` takes that back; a reboot does too (`/run`).

**Nonce** `POST /fleet/nonce` (no body) →

```json
{ "serial": "D1AE-B001-B001-A001", "nonce": "000102030405060708090a0b0c0d0e0f", "expires_in": 120 }
```

16 random bytes (`secrets.token_bytes`) as 32 lower-case hex digits. A nonce is good for **one** proof (right or
wrong), for 120 s, **from the address that asked for it**, for this controller (the enrolment's `serial` must be
this controller's, and the nonce lives only in this go-deploy's memory: a restart drops it). One nonce per address:
asking again replaces it; another address cannot take yours away. 409 `no_password` on a controller without a
password, 429 `locked` while the address has to wait.

**Proof** = `HMAC-SHA256(key = the configuration password as its 20 ASCII bytes, message = the 16 nonce bytes)`,
as 64 lower-case hex digits: `configProof(password, nonce)` of the Suite, byte for byte. Example (made-up values):

```
password  Abcdefgh23456789XYZk
nonce     000102030405060708090a0b0c0d0e0f                                    (hex of 16 bytes: 00 01 02 … 0f)
proof     7b3ec98dc714db0ab3b06402d430c59b5d5eb2c72a9b756dbc22e10c4333a345
```

go-deploy compares in constant time (`hmac.compare_digest`) and answers a wrong proof with 403 `proof` and nothing
else: the same answer, after the same work, whether the proof is wrong, or the password file is unreadable.

**The limit on wrong proofs.** Per address: 5 wrong proofs in a row are free, then that address waits 30 s, and
twice as long after every further wrong one, 15 minutes at most; one right proof clears it. All addresses
together: 10 proofs at once, then 1 per second (so changing address does not help: at most 86 400 guesses a day
against a password of about 116 bits). Waiting is 429 `locked` with `retry_after`, on `/fleet/nonce` too. The
limits are in memory only and no wait is longer than 15 minutes, so the owner can never be locked out for good:
another address is not affected at all, and a restart of go-deploy clears everything.

### `POST /fleet`

`Content-Type: application/json` (415 `content_type`). Body, **every field checked against its pattern before
anything is used**; no pattern allows a blank, a quote, a newline or a control character:

```json
{ "v": 1,
  "serial": "D1AE-B001-B001-A001",
  "app_id": "GS-QNE46V94",
  "broker": { "host": "gs-qne46v94.mqtt.gocontroll.tech", "port": 8884,
              "password": "0123456789abcdef0123456789abcdef" },
  "apt": { "url": "https://deploy.gocontroll.tech/GS-QNE46V94/apt", "suite": "fleet", "component": "main",
           "key": "<base64 of the binary OpenPGP public key>" },
  "config_password": "Abcdefgh23456789XYZk" }
```

| Field | Required | Pattern |
|---|---|---|
| `v` | yes | the integer `1` (another number: 400 `version`) |
| `serial` | yes | `[A-Za-z0-9][A-Za-z0-9._-]{0,31}`, and equal to this controller's (`go-sn read`), else 409 `serial` |
| `app_id` | yes | `[A-Za-z0-9][A-Za-z0-9._-]{0,31}` |
| `broker.host` | yes | a DNS name in lower case, at least two labels of `[a-z0-9-]{1,63}` that do not start or end with `-`, at most 253 characters; not an IP address |
| `broker.port` | yes | an integer 1 to 65535 |
| `broker.password` | yes | `[0-9a-f]{32}` |
| `apt.url` | yes | `https://<DNS name as broker.host>[:port]/<path>`, path of `[A-Za-z0-9._~/-]` (at most 512), no empty segment, no `.` or `..`; no login, query or fragment |
| `apt.suite`, `apt.component` | yes | `[a-z0-9][a-z0-9._-]{0,31}` |
| `apt.key` | yes | standard base64 (padded, nothing else) of at most 16384 bytes whose first byte is `0x99` or `0xC6` (a binary OpenPGP public key, not armoured) |
| `config_password` | only when `fleet.enrolment` is `open` | `[A-HJ-NP-Za-km-z2-9]{20}` |
| `proof` | only when `fleet.enrolment` is `proof` | `[0-9a-f]{64}` |

In this order, and the first that fails answers:

| | Status | `error` |
|---|---|---|
| the body is not there in time / shorter than `Content-Length` | 408 / 400 | `timeout` / `body` |
| no single `Content-Length`, or a `Transfer-Encoding` / longer than 65536 bytes | 411 / 413 | `length` / `too_large` |
| not a JSON object in UTF-8, a key twice, `NaN` | 400 | `json` |
| `v` is another number | 400 | `version` |
| a field go-deploy does not know, at any level | 400 | `unknown_field` (+ `field`) |
| a field is missing, of the wrong type or not its pattern; both `config_password` and `proof` | 400 | `invalid` (+ `field`) |
| another enrolment is under way (one at a time) | 409 | `enrolling` |
| the controller has no serial number / `serial` is another controller's | 409 | `no_serial` / `serial` |
| `fleet.enrolment` is `closed` | 403 | `closed` |
| an update is being downloaded or installed | 409 | `updating` |
| `open`: a `proof` was sent / no `config_password` | 409 / 400 | `no_password` / `invalid` |
| `proof` state: a `config_password` was sent / no `proof` | 409 / 400 | `has_password` / `invalid` |
| no nonce for this address, or it was used or is older than 120 s | 409 | `nonce` |
| this address has to wait | 429 | `locked` (+ `retry_after`) |
| the proof is wrong (the nonce is used up) | 403 | `proof` |
| a file could not be written (everything is put back as it was) | 500 | `write` |

On success: **200 with the answer of `GET /info`** as it is now (`fleet.mode: "fleet"`, `hasPassword: true`,
`enrolment: "proof"`). Only after that answer is sent does go-deploy start again with the new settings (in the
same process: the endpoint does not go away), so the page always gets its answer. A re-enrolment never changes
the configuration password.

What is written, in this order, each through a temp file with an unpredictable name in the same directory (mode set
before the contents, fsync, rename); every path is a constant, none is made from what was sent:

| File | Mode | Contents |
|---|---|---|
| `/etc/go-deploy/config-password` | 0600 | first enrolment only, and first of all: created exclusively (it never replaces an existing one) |
| `/etc/apt/preferences.d/gocontroll-fleet` | 0644 | the pin: `Package: *` from the host of `apt.url` at -1, `gocontroll-application` from it at 100 |
| `/etc/apt/keyrings/gocontroll-fleet.gpg` | 0644 | `apt.key` |
| `/etc/apt/sources.list.d/gocontroll-fleet.list` | 0644 | `deb [arch=arm64 signed-by=/etc/apt/keyrings/gocontroll-fleet.gpg] <url> <suite> <component>` |
| `/etc/go-deploy/go-deploy.conf` | 0600 | the config of [Fleet mode](#fleet-mode); MQTT user name = `serial` |

Removed: `/etc/apt/auth.conf.d/gocontroll-fleet.conf` (the apt login of before Suite 0.74.0) and the mark of
`open-enrolment`. When writing fails halfway, the files are put back as they were and a password set by this
enrolment is removed again: the controller is as before the request.

### Unknown fields and what comes later

**A field go-deploy does not know is refused (400 `unknown_field`), never ignored.** If the Suite one day sends a
lock-down or a credential and an older go-deploy silently dropped it, the Suite would show a controller as locked
down that is not. So:

- `server.enrolment.v` is the body version; `server.enrolment.blocks` lists the top-level objects this go-deploy
  takes (now `broker` and `apt`). A later go-deploy adds optional blocks there (for example `services` for the
  presets of a lock-down) without changing `v`.
- The Suite reads `GET /info` first and **sends only blocks that are listed**; what it wanted to send but could not
  it tells the user (update go-deploy first).
- `v` goes up only when the meaning of an existing field changes; a go-deploy refuses a `v` it does not know.

### What this does not protect against

Said plainly, so nobody relies on it for more than it is:

- **The network is plain HTTP.** A browser page cannot reach a private address over HTTPS without a certificate
  the controller cannot have. Whoever can read the traffic between the browser and the controller during an
  enrolment sees the broker password, and during the **first** enrolment the configuration password itself. Enrol
  on a network you trust (a cable between the computer and the controller is best).
- **The proof proves knowledge of the password, not what is being sent.** It covers the nonce, not the body, as on
  the S1. Someone who can change traffic in flight (not just read it) can keep a valid proof and swap the settings.
- **Whoever reaches a blank controller first owns it.** Between flashing and the first enrolment anyone on its
  network can claim it. Two at the same moment: exactly one wins (the password file is created exclusively) and the
  other is told (409 `has_password` or `enrolling`), never silently. The owner notices at once, because their own
  enrolment is refused; the way back is flashing again.
- **`/application/start` and `/stop` need no proof** (as go-upload-server): anyone on the network can stop the
  application. Lock-down is a later step.
- **Someone on the network can be a nuisance**: fill the 16 connections, or use up the global proof rate so the
  owner waits a second. They cannot get in that way, and it stops when they stop.
- **root on the controller owns it anyway**: it can read or remove the password file.

## Hardening (all modes)

- **Config file**: never a password in a log line (configparser errors are reported without the line they
  quote). A config readable by group or others is made 0600 (logged once); go-deploy does not start when that
  fails, or when the file is owned by another user than root. The package's postinst also makes it 0600.
- **TLS**: verified everywhere (MQTT in fleet mode, legacy downloads); `tls_insecure_set` is never used. Legacy
  MQTT stays as the dashboard's broker offers it (plain MQTT on EMQX), with a warning in the journal.
- **Processes**: `subprocess` with argument lists only, no `shell=True`, `os.system` or `os.popen` (a test
  checks the source). `post-install.sh` comes only from a tarball whose SHA-256 the dashboard sent.
- **systemd** (`go-deploy.service`): `PrivateTmp`, `ProtectKernelTunables`, `ProtectKernelModules`,
  `ProtectControlGroups`, `LockPersonality`, `RestrictRealtime`; `StateDirectory=go-deploy` (0700). go-deploy
  stays root (apt and dpkg need it). These limits also apply to `post-install.sh`, apt-get and the maintainer
  scripts it runs: they cannot load kernel modules, write `/proc/sys` or `/sys`, or use the system `/tmp`.
  Reviewed for 1.7.0: listening on 8002, writing `/etc/go-deploy` and `/etc/apt` and `systemctl start|stop
  go-simulink` need none of these loosened, and nothing was. `ConditionPathExists` on the config is gone (a blank
  controller must run the endpoint; go-deploy no longer exits without a config, so there is no restart loop).
  Deliberately **not** added: `NoNewPrivileges`, `RestrictSUIDSGID`, `RestrictAddressFamilies`, `ProtectSystem`,
  `ProtectHome`: the install script of a release runs under this unit, and such a limit would break one in a way
  nobody sees until a controller in the field fails to update.
- **The package** starts go-deploy on a first installation with or without a config, and on an update restarts it
  when it is enabled (a disabled service stays off). Its postinst makes the config and the configuration password
  root's and 0600.
- **Input**: every MQTT payload is size-limited and validated before use; callbacks never let an exception stop
  paho's network thread.

## The MQTT bridge (VPS)

`gocontroll-mqtt-bridge.py` relays between the Moduline dashboard (a Cloudflare Worker) and EMQX: HTTP
`POST` on `127.0.0.1:9190` (HMAC-SHA256 of the body in `X-Bridge-Sig`) → publish on EMQX, and
`gocontroll/+/status/update` → the Worker's `/api/mqtt-status`. Since go-deploy 1.5.0:

- **No secrets in the file.** The HMAC secret (the Worker's `DOWNLOAD_SECRET`, at least 32 characters) and the
  MQTT password come from the environment, `BRIDGE_HMAC_SECRET` and `BRIDGE_MQTT_PASSWORD` (for example
  `EnvironmentFile=/etc/gocontroll-mqtt-bridge/env` in its unit, a file of root with mode 0600), or from
  `BRIDGE_SECRETS_FILE` (default `/etc/gocontroll-mqtt-bridge/secrets`, `KEY=value` lines), which must be owned
  by root and not readable by group or others. Without both the bridge does not start.
  Optional: `BRIDGE_MQTT_HOST` (localhost), `BRIDGE_MQTT_PORT` (28741), `BRIDGE_MQTT_USER` (bridge),
  `BRIDGE_HTTP_PORT` (9190), `BRIDGE_WORKER_WEBHOOK` (https only).
- **The values that were in git must be rotated by a person**: a new `DOWNLOAD_SECRET` in the Worker and the
  bridge together, and a new password of the EMQX user `bridge`. Until then the old ones are public to whoever
  can read this repository's history.
- It publishes through its own paho connection instead of `mosquitto_pub`, so the password is no longer on a
  command line (`ps`, `/proc/<pid>/cmdline`), and the Worker gets an error (503/502/504) when the publish did not
  reach the broker (it got 200 before, whatever happened).
- It publishes only `gocontroll/<serial>/cmd/<name>` (what the Worker sends), bodies up to 64 KB, QoS 0–2.
- Test on the VPS after installing: the EMQX ACL of the user `bridge` must allow it to publish on
  `gocontroll/+/cmd/#` from its subscriber connection (client id `go-bridge-sub`).

## Development

```sh
python -m unittest discover -s tests      # from the repository root
python -m py_compile go-deploy gocontroll-mqtt-bridge.py
```

The tests load the script with `importlib.machinery.SourceFileLoader` (it has no `.py`), stub paho, and point
every path at a temporary directory; they run on Windows and Linux. The release workflow runs them too, and
checks that the tag matches `VERSION` in the script and that the script has LF line endings
(`.gitattributes` keeps every file LF: a CRLF after the shebang breaks it on the controller).

A `v*` tag builds the package and publishes it to the public apt repository (`GOcontroll/go-apt`): only tag
when a release is intended.
