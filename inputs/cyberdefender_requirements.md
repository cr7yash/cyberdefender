<!-- Author: Praharsha Nelaturi (94725656) -->
<!-- File: inputs/cyberdefender_requirements.md — functional and non-functional requirements with testable acceptance criteria -->

# CyberDefender — requirements

Each acceptance criterion (AC) has an ID such as `FR6-AC2`. A generated test that checks it puts the ID
in its name (`test_fr6_ac2_...`). Every AC can be checked by a pytest test using `tmp_path`, with no
network and no root. Default thresholds are parameters with the defaults shown.

Severities, lowest to highest: `LOW`, `MED`, `HIGH`, `CRITICAL`.

## FR1 Log ingestion

Parse SSH auth logs (syslog format) and network flow CSV files into events.

- **FR1-AC1:** The line `Nov 20 10:00:01 web01 sshd[1201]: Failed password for root from 203.0.113.45 port 52011 ssh2`
  parses to an event with type `failed_login`, user `root`, src_ip `203.0.113.45` and a timestamp of
  Nov 20 10:00:01 (current year). `Failed password for invalid user bob from ...` gives user `bob`.
- **FR1-AC2:** `... sshd[1300]: Accepted password for alice from 192.0.2.10 port 50122 ssh2` parses to type
  `successful_login`, user `alice`, src_ip `192.0.2.10`. Lines that match neither pattern are skipped
  without an error; a file with only such lines gives an empty list.
- **FR1-AC3:** A CSV with header `timestamp,src_ip,dst_ip,dst_port,protocol,bytes,packets` gives one flow
  event per data row, with `dst_port`, `bytes` and `packets` as ints and the ISO 8601 `timestamp` parsed
  to a datetime. A row with a non-numeric `bytes` value is skipped.

## FR2 Rule-based detection

- **FR2-AC1 (brute force):** 5 or more `failed_login` events from the same src_ip within 60 seconds give
  exactly one `HIGH` alert with rule `brute_force` for that IP. 4 failures in 60 s, or 5 failures spread
  over more than 60 s, give no alert. (`threshold=5`, `window_s=60`.)
- **FR2-AC2 (port scan):** Flow events from one src_ip to 10 or more distinct `dst_port`s on the same
  dst_ip within 60 seconds give one `MED` alert with rule `port_scan`. 9 distinct ports give no alert.
  (`threshold=10`, `window_s=60`.)
- **FR2-AC3 (blocklisted IP):** A `failed_login` or `successful_login` from an IP in the blocklist file
  gives a `CRITICAL` alert with rule `blocklisted_ip`. The blocklist file has one IP per line; blank lines
  and lines starting with `#` are ignored. A missing blocklist file counts as empty.

## FR3 AI anomaly detection

- **FR3-AC1:** From flow events, per-src_ip features are computed: `flow_count`, `total_bytes`,
  `distinct_ports`. For 3 flows from `10.0.0.1` to ports 80, 80, 443 with 100 bytes each, the features
  are `flow_count=3`, `total_bytes=300`, `distinct_ports=2`.
- **FR3-AC2:** Given 10 or more IPs where one IP's `total_bytes` is at least 100 times the median of the
  others, that IP is flagged as an anomaly and gives a `MED` alert with rule `anomaly`. An IP whose
  features equal the median is not flagged. (z-score on each feature with threshold 2.5, or
  IsolationForest with a fixed `random_state`.)
- **FR3-AC3:** With fewer than 3 IPs, detection returns no anomalies and raises no error.

## FR4 Alerts

- **FR4-AC1:** An alert has `id`, `timestamp`, `severity`, `rule`, `src_ip` (may be empty) and `message`.
  Creating an alert with a severity outside `LOW, MED, HIGH, CRITICAL` raises `ValueError`.
- **FR4-AC2:** Alerts are saved to a JSON Lines file (one alert per line). Loading the file returns the
  same alerts in the same order.
- **FR4-AC3:** Filtering with a minimum severity of `HIGH` returns only `HIGH` and `CRITICAL` alerts.
  An alert prints as one line: `[SEVERITY] <timestamp> <rule> <src_ip>: <message>`.

## FR5 Response actions (simulated)

- **FR5-AC1:** Blocking an IP appends it to the blocklist file (created if missing). Blocking the same IP
  twice leaves one line for it. Blocking a string that is not a valid IPv4/IPv6 address raises `ValueError`.
- **FR5-AC2:** Quarantining a file moves it into a `quarantine/` folder (created if missing) and returns
  the new path; the original path no longer exists and the content is unchanged. If a file with the same
  name is already in quarantine, the new one gets a suffix and nothing is overwritten.
- **FR5-AC3:** Each action (block or quarantine) is appended to an action log (JSON Lines) with `action`,
  `target` and `timestamp`.

## FR6 Password manager

The vault is one file encrypted with Fernet; the key comes from the master password with
PBKDF2-HMAC-SHA256 (at least 100,000 iterations) and a random 16-byte salt stored in the vault file.

- **FR6-AC1:** After `add(service="github", username="alice", password="S3cret!pw")`, `get("github")` with
  the same master password returns username `alice` and password `S3cret!pw`. `list()` returns the
  service names sorted, without passwords.
- **FR6-AC2:** The vault file's bytes contain neither the stored password nor the master password.
- **FR6-AC3:** Opening the vault with a wrong master password raises an error (for example
  `InvalidMasterPassword`) and leaves the file unchanged. `delete("github")` removes the entry; `get` of a
  missing service raises `KeyError`.

## FR7 Password strength checker and generator

- **FR7-AC1:** Strength scores one point each for: length ≥ 12, a lowercase letter, an uppercase letter,
  a digit, a symbol (0–5). Score ≤ 2 is `weak`, 3–4 is `medium`, 5 is `strong`. `password` is `weak`;
  `Tr0ub4dor&3xY` is `strong`. A password in the built-in common-password list (it includes `password`,
  `123456`, `qwerty`, `Password123!`) is always `weak`.
- **FR7-AC2:** `generate(length=16)` returns a 16-character password with at least one lowercase,
  uppercase, digit and symbol, built with the `secrets` module; two calls return different passwords.
  A length below 8 raises `ValueError`.

## FR8 File encryption

Fernet with a key from the passphrase via PBKDF2-HMAC-SHA256 and a random 16-byte salt stored at the
start of the encrypted file.

- **FR8-AC1:** Encrypting `a.txt` writes `a.txt.enc`; decrypting it with the same passphrase gives bytes
  identical to the original. This holds for an empty file and for binary content.
- **FR8-AC2:** The encrypted file does not contain the plaintext. Decrypting with a wrong passphrase
  raises an error and writes no output file.
- **FR8-AC3:** Encrypting the same file twice gives two different ciphertexts (fresh salt each time).

## FR9 CLI

The CLI has a `main(argv: list[str]) -> int` function that returns the exit code, so tests can call it
without a subprocess.

- **FR9-AC1:** `scan <log>` reads an auth log (any extension) or a flow CSV (`.csv`), runs FR2 and FR3,
  prints one line per alert (FR4-AC3 format) and a last line `<N> alerts`, and returns 0.
- **FR9-AC2:** A command on a path that does not exist prints an error to stderr (no traceback) and
  returns 2. An unknown command returns 2.
- **FR9-AC3:** `vault add|get|list`, `encrypt <file>`, `decrypt <file>` and `scan-file <path>` work as in
  FR6, FR8 and FR11. The master password and passphrase are read from `--master` / `--passphrase` or the
  `CYBERDEFENDER_MASTER` / `CYBERDEFENDER_PASSPHRASE` environment variables, so tests need no prompt.

## FR10 Real-time monitoring

- **FR10-AC1:** `watch` starts at the end of the file and processes only lines appended after it starts.
  Appending 5 `failed_login` lines from one IP within 60 s raises a `brute_force` alert (FR2-AC1).
- **FR10-AC2:** `watch` always ends: it stops after `max_lines` new lines or `timeout_s` seconds, whichever
  comes first, and returns the alerts it raised. It polls every `poll_s` seconds (default 0.2).

## FR11 Malware detection

- **FR11-AC1:** A file whose SHA-256 (lowercase hex) is in the signature file is flagged with reason
  `signature`. The signature file has one hash per line; blank lines and lines starting with `#` are
  ignored.
- **FR11-AC2:** A file named like `invoice.pdf.exe` (a document extension such as `.pdf`, `.doc`,
  `.docx`, `.txt`, `.jpg` followed by an executable extension such as `.exe`, `.bat`, `.cmd`, `.scr`,
  `.js`, `.vbs`, `.ps1`) is flagged with reason `double_extension`. `report.pdf` and `setup.exe` are not.
- **FR11-AC3:** Scanning a folder checks every file under it (recursively) and returns one finding per
  flagged file, each giving a `HIGH` alert with rule `malware`. With `quarantine=True` each flagged file
  is moved with FR5-AC2; clean files are not touched.

## Non-functional requirements

- **NFR1-AC1:** No secret is written to disk in plain text (checked by FR6-AC2 and FR8-AC2).
- **NFR2-AC1:** The code imports only the Python standard library, `scikit-learn` (and `numpy`) and
  `cryptography`, and makes no network calls.
- **NFR3-AC1:** Every module has pytest tests that pass offline, use `tmp_path` for files, and finish in
  under 60 seconds in total.
