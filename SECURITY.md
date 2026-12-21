# Security policy

## Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's
"Report a vulnerability" (private security advisory) on this repository.
Include the version, what you ran, and what you observed. Do not include real
credentials, secret ARNs or Tableau URLs in the report.

You should get an acknowledgement within 7 days. This is a volunteer project
with no response-time guarantee beyond that.

## Supported versions

Only the latest release receives fixes while the project is in alpha.

## What the tool handles, and how

- **Secret values** are read from AWS Secrets Manager into memory, sent to
  Tableau over HTTPS, and never written to disk, logs or the journal. Error
  text from Tableau is scrubbed of the secret before it is printed.
- **Tableau personal access tokens** are read from environment variables named
  in the config. Configs must not contain them.
- **The journal** stores AWS version ids, timestamps, counts, error codes and
  16-hex-character SHA-256 fingerprints of identifiers. A fingerprint of a
  known identifier can be confirmed by anyone who has that identifier; it
  hides identifiers from casual reading, it is not encryption.
- **Experimental key-pair mode** sends the private key PEM over HTTPS in one REST attribute. Tableau does
  not document that attribute for keys, so it is unverified where Tableau stores or logs it. Do not use it
  on production until you have reviewed that on a test site.

## Hardening checklist for operators

- Use the narrow IAM policies in `examples/`, scoped to one secret ARN.
- Use a separate, low-privilege Tableau user and PAT for `discover`.
- Set `expected_site_id` and `expected_connection_count`.
- Run from one host per secret; the lock does not span machines.
- Keep the state directory on local disk with user-only permissions.
