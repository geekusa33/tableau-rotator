# Tableau API notes

What this project relies on, with the source for each point. Checked December 2026.

## Password updates: REST

- **Update Data Source Connection**: `PUT /api/{v}/sites/{site}/datasources/{ds}/connections/{conn}`.
  Body attributes `serverAddress`, `serverPort`, `authenticationType` (3.27+), `userName`, `password`,
  `embedPassword`. Available since API 2.3. If the data source has several connections and no
  connection id is given, the call fails with 403062, so this tool always names the connection.
  Scope for JWT: `tableau:datasources:update`.
  <https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm#update_data_source_connection>
- **Update Workbook Connection**: `PUT /api/{v}/sites/{site}/workbooks/{wb}/connections/{conn}`.
  Available since API 2.0. Scope `tableau:workbooks:update`.
  <https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref.htm>
- **Update Data Source Connections** (plural, API 3.27+):
  `PUT /api/{v}/sites/{site}/datasources/{ds}/connections/` with `{"connectionLuids": [...], "connection": {...}}`.
  **Update Workbook Connections** (plural, API 3.27+): `PUT /api/{v}/sites/{site}/workbooks/{wb}/connections`,
  same body. The paths are copied as documented (the data source one has a trailing slash). The documented
  response is a single `connection` element, so the docs don't say how per-connection results are reported.
  This tool treats a successful response as success for every listed connection, and a failed one as failure
  for all of them. Used when `update_mode` is `bulk`.
- **Query Data Source Connections** returns `type`, `serverAddress`, `userName`,
  `authenticationType`. It never returns the password. Scope `tableau:content:read`.
- **Sign In** with a personal access token: `POST /api/{v}/auth/signin` with
  `personalAccessTokenName`, `personalAccessTokenSecret`, `site.contentUrl`. The response carries
  the site id, which this tool compares with `expected_site_id`. Tableau Cloud tokens last 120
  minutes; Tableau Server tokens last 240 minutes by default.
- **Update Data Source Now**: `POST .../datasources/{ds}/refresh` returns a job. **Query Job**:
  `GET .../jobs/{job}`. `finishCode` 0 = success, 1 = error, 2 = cancelled. Query Job can only be
  called by server or site administrators.

## Snowflake key pairs: no documented field for the private key

- `authenticationType` was added to Update Data Source / Workbook Connection(s) in API 3.27. Standard values:
  `auth-user-pass`, `oauth`, `auth-keypair` (connector-specific values also exist). The documented body
  attributes are `serverAddress`, `serverPort`, `authenticationType`, `userName`, `password`,
  `embedPassword` (and the deprecated `queryTaggingEnabled`). None of them is documented as the place for a
  private key. (Data Sources Methods page above.)
- The Tableau Server Client docs' how-to for converting a connection to Snowflake key-pair auth says the
  update call "only records the auth type and username, it does not carry the key". The key goes into Saved
  Credentials for Data Sources first. <https://tableau.github.io/server-client-python/docs/api-ref>
- Tableau's help documents adding the key in the web UI: My Account Settings → Saved Credentials for
  Data Sources → Snowflake → Add → Key-pair Authentication → choose the `.p8` file.
  <https://help.tableau.com/current/online/en-us/snowflake_key_pair_auth.htm>
- A TSC maintainer described the same two-step pattern and noted an open server bug in the
  OAuth → key-pair conversion path. <https://github.com/tableau/server-client-python/issues/1602>
- **Upload User Credentials** and the encrypted-keychain upload methods (API 3.23+) are for migrating
  credentials that another linked Tableau site encrypted. They are not a general way to store a new key.
- **Workload Identity Federation** (API 3.30+) can switch a Snowflake connection to WIF in place, which
  avoids storing a Snowflake secret in Tableau at all. (TSC api-ref above.)

Given this, the key-pair mode in this project is **experimental and unverified**. It sends
`authenticationType="auth-keypair"`, `userName`, `embedPassword="true"`, and the PEM in a configurable
attribute (`password` by default). The TSC note above suggests the server may ignore the key and use Saved
Credentials instead. Test on a non-production site with an extract refresh before relying on it. Browser
automation of the Saved Credentials UI is out of scope for this project.
