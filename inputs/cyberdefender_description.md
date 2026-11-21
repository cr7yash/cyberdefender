<!-- Author: Praharsha Nelaturi (94725656) -->
<!-- File: inputs/cyberdefender_description.md — software description given to the AI Coder as input -->

# CyberDefender — software description

CyberDefender is a small, offline security toolkit for one machine or a small network, used from the
command line. It reads security logs and network traffic records, finds attacks with fixed rules and
with an anomaly model, raises alerts with a severity, and takes simple response actions. It also holds
the user's passwords in an encrypted vault and encrypts files on request.

## Who uses it

A system administrator or student who wants to check a server's logs for attacks, keep an eye on a log
file as it grows, check files for known malware, and keep secrets encrypted on disk.

## What it does

1. **Log monitoring.** Reads SSH auth logs (syslog format) and network flow records (CSV) and turns each
   line into a structured event.
2. **Rule-based detection.** Flags brute-force logins (many failed logins from one IP in a short time),
   port scans (one IP touching many ports on a host in a short time), and any login from an IP on the
   blocklist.
3. **AI anomaly detection.** Builds per-IP traffic features (number of flows, total bytes, distinct
   ports) and flags IPs whose traffic is far from the rest, with a z-score or scikit-learn's
   IsolationForest.
4. **Alerts.** Every finding becomes an alert with a severity (LOW, MED, HIGH, CRITICAL). Alerts are
   printed, saved to a file, and can be filtered by severity.
5. **Threat response (simulated).** Adds an attacking IP to a blocklist file and moves a suspicious file
   into a `quarantine/` folder.
6. **Real-time monitoring.** Follows a log file and raises alerts for new lines as they are written.
7. **Malware detection.** Scans a file or folder and flags files whose SHA-256 hash is on a signature list
   or whose name hides an executable behind a document extension (for example `invoice.pdf.exe`).
8. **Password manager.** Adds, gets, lists and deletes credentials in a vault file encrypted with a key
   derived from a master password.
9. **Password tools.** Rates the strength of a password and generates strong random passwords.
10. **File encryption.** Encrypts and decrypts any file with a passphrase.

Everything is reached through one CLI: `cyberdefender scan`, `watch`, `scan-file`, `vault`, `encrypt`,
`decrypt`.

## Deliberate limits (and why)

The app is generated and tested automatically by a 7B local model, so the scope is kept to what can be
written and unit-tested in one run, with no special permissions:

- **No live packet capture.** Sniffing packets needs root and a network interface, and cannot be tested
  in a temporary folder. CyberDefender reads log files and flow CSVs instead.
- **"Real-time" means following a file.** `watch` reads lines appended to a log file. A test can append
  lines to a file in a temp folder and check the alerts, with a stop condition so it always ends.
- **Response actions are simulated.** "Blocking" an IP writes it to a blocklist file instead of changing
  the firewall, and "neutralizing" a file moves it to `quarantine/` instead of deleting it. Both are safe
  to run and easy to check in a test.
- **Malware detection is signature and rule based.** No antivirus engine; a hash list and filename rules.

## Technical constraints

- Python 3.11+, standard library plus `scikit-learn` (anomaly model) and `cryptography` (Fernet, PBKDF2).
- Runs fully offline; no network calls.
- No secret is ever written to disk in plain text.
- Every module has pytest unit tests that use `tmp_path` and need no network or root.

## Sample inputs

`inputs/samples/` has files to try the app on: `auth.log` (a brute-force attack and a login from a
blocklisted IP), `blocklist.txt`, `flows.csv` (a port scan and one traffic outlier),
`malware_signatures.txt`, and `suspicious_file.bin` (harmless, but its hash is on the signature list).
