# Building and releasing MCP for Primavera P6

## Artifacts

| File | What it is |
|---|---|
| `P6MCP-Setup-<version>.exe` | Per-user installer (Inno Setup 6), no administrator rights. Installs to `%LOCALAPPDATA%\Programs\P6 MCP`, offers to register MCP for Primavera P6 with every MCP client it detects (each one can be unticked), optional start with Windows. The uninstaller removes the `p6mcp` client entries and the startup entry; settings, backups and logs are kept. |
| `P6MCP-<version>-portable.zip` | The same two programs without installation. |
| `p6mcp-<version>.mcpb` | MCP bundle for Claude Desktop (server only, Windows). The database, the tool profile and the write permission are chosen in Claude's extension settings. |
| `SHA256SUMS.txt` | SHA-256 of every file above. |

`p6mcp-server.exe` is the MCP server (stdio, `--http`, and the `clients` / `setup` commands the
installer uses); `p6mcp-settings.exe` is the Settings window and notification area app.

## Build locally

Prerequisites: Python 3.12 or 3.13, Inno Setup 6, then:

```powershell
python -m venv .venv
.venv\Scripts\pip install -e .[dev] pyinstaller==6.22.3
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

Output in `packaging\dist`. The version comes from `p6mcp/__init__.py`.

## Code signing

Unsigned builds work but Windows SmartScreen warns about them. Signing is in place behind a flag:

- **Certificate file (.pfx)**: `packaging\build.ps1 -Sign pfx` with `P6MCP_PFX_PATH` and
  `P6MCP_PFX_PASSWORD` set (optional `P6MCP_TIMESTAMP_URL`). The executables, the installer and the
  uninstaller are signed with `signtool` (`packaging\sign.ps1`), then verified.
- **Azure Artifact Signing** (formerly Trusted Signing), in the release workflow only: set the
  repository variable `P6MCP_SIGNING` to `azure`, the variables `AZURE_SIGNING_ENDPOINT`,
  `AZURE_SIGNING_ACCOUNT`, `AZURE_CERT_PROFILE`, and the secrets `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`,
  `AZURE_SUBSCRIPTION_ID` (OpenID Connect; the app needs the "Artifact Signing Certificate Profile
  Signer" role). The executables and the installer are signed; the uninstaller is not (Inno Setup signs
  it only through its own SignTool hook).
- In the workflow, `P6MCP_SIGNING` = `pfx` uses the secrets `P6MCP_PFX_BASE64` and `P6MCP_PFX_PASSWORD`.

Status: not required (decided 2026-10-30): releases ship unsigned, with no certificate. The signing steps
stay in place but have not run against a real certificate; if signing is added later, check the first signed
build with `signtool verify /pa /v`.

## Release

1. Update the version in `p6mcp/__init__.py`, `server.json` (`version` and the bundle URL; `tests/test_registry.py`
   checks both) and `CHANGELOG.md`, run `python tools/gen_since.py` (`p6mcp/data/since.json`: the first release of
   each tool and argument, its `next` must be this version), commit. After the tag, start the next cycle with
   `python tools/gen_since.py --next <next version>` (the skill shop checks skills against it).
2. Tag and push: `git tag v3.0.0 && git push origin v3.0.0`.
3. The **Release** workflow checks that the tag matches the version, runs the tests, builds, signs
   (if configured), and creates a **draft** GitHub release with the artifacts and checksums.
4. Run the manual checklist below on the draft artifacts, then publish the release. For a **mandatory update**
   (a security or data fix every copy must get), first edit the draft's notes and add a line that starts with
   `Mandatory update`, for example `Mandatory update: fixes a data loss when ...`. Installed copies then install
   it even with automatic updates off, as soon as no MCP client uses the server or at the next Windows sign-in;
   a copy that skipped it takes the latest release the same way. Leave the line out of every other release.
5. Publishing it runs the **MCP Registry** workflow (`.github/workflows/registry.yml`): it downloads the
   release's `.mcpb`, checks it against `SHA256SUMS.txt`, writes `server.json` with that file's URL and SHA-256
   (`packaging/server_json.py`), validates it and publishes it to the official MCP Registry with GitHub OIDC (no
   secret). Pre-releases are skipped. Check the entry with
   `curl "https://registry.modelcontextprotocol.io/v0/servers?search=nizarhamza/p6-mcp"`. A manual run
   (Actions, MCP Registry, Run workflow, tag) publishes an existing release again.

A manual run of the Release workflow (Actions, Release, Run workflow) builds without publishing and keeps the
artifacts for 90 days.

### Repository name

The product was renamed MCP for Primavera P6 in 2.0, but the repository keeps the name `nizarhamza/p6-mcp`:
every installed copy (1.x included) downloads updates only from `https://github.com/nizarhamza/p6-mcp/releases/download/`,
and a rename would make GitHub serve the asset URLs under the new name, which they refuse. Do not rename it.

The skill shop catalog (nizarhamza/p6-mcp-shop) checks skills against a tag of this repository: pin its
workflows to the new release (`P6MCP_REF`) once the tag exists.

## Manual test checklist (before publishing)

On a clean Windows 10 or 11 user account, with no Python installed:

- [ ] The installer runs without administrator rights; SmartScreen shows the publisher (signed builds).
- [ ] The Finished page lists only the clients installed on the PC; unticking one leaves its config alone.
- [ ] The Settings window opens; with no database selected, a client's tool call answers
      "No database configured. Open MCP for Primavera P6 Settings to select one."
- [ ] Database: the suggestions list P6's connections; Test connection shows the P6 version and the
      project count; Use this database, Save.
- [ ] **Claude Desktop**: restart it, list the projects, run a health check, run a write dry run, confirm it
      with the token, check the backup in the backup folder and the edit log.
- [ ] **VS Code or Cursor**: the p6mcp entry is present, the tools list, one read call works.
- [ ] **LM Studio with a small local model** (Basic profile): list projects and the critical path.
- [ ] Local HTTP: switch the transport, Save; the tray icon shows the server running; a client with the
      HTTP entry connects; a request without the token gets 401.
- [ ] XER-only mode: load two XER files, compare the two updates.
- [ ] Update at sign-in: on a PC with the previous release and Claude Desktop starting with Windows, let the
      tray download the draft's installer (or put it in `%LOCALAPPDATA%\P6MCP\updates` with a `pending.json`),
      restart Windows: the update installs at sign-in (setup log in that folder), the tray comes back on the
      new version, and Claude Desktop lists the tools (restart it if it shows the server as failed).
- [ ] P6 EPPM mode, against a test server only (never a customer server): Test connection with a wrong then the
      right password (only the right one is stored), Install the SQL driver, pull a project with its baseline by
      SQL and by REST (`p6_cpm_validate` match rate 1.0 on both), an edit and a new relationship pending, a push
      refused on a change made in P6 EPPM meanwhile, then a push that succeeds and its reverse, `p6_eppm_schedule`
      with its log. Check in P6 EPPM that the server ends as it started.
- [ ] P6 Professional on SQL Server or Oracle (`pmdb`), against a test database only (never a customer database),
      once on SQL Server and once on Oracle: Install the driver, Test connection with a wrong then the right
      password (only the right one is stored; the P6 version and project count shown), Copy now by Project ID and by
      EPS, `p6_cpm_validate` match rate 1.0 and `p6_health_check` equal to the same project in a standalone
      database, a write tool refused, `p6_pmdb_refresh` after a change in P6. Not yet run on a real server.
- [ ] Remote access (with a Cloudflare test account, never a customer's): Settings, Remote access, Create the API
      token (four permissions ticked), Set up; Turn on remote access, Save: the tray shows "Remote access on" (this
      runs the **bundled** cloudflared: the 3.2.0 draft failed here, cloudflared is under `P6MCP\_internal`);
      add the connector address in claude.ai, approve by typing the browser's code in the PC window, list the
      projects; a write dry run and its apply (with Allow edits); End connection in Connected apps: the AI app asks
      to reconnect; Stop remote access now: the AI app says the PC is not reachable; Remove from Cloudflare leaves
      the account as it was.
- [ ] Run at startup: sign out and in, the tray icon is there (minimized).
- [ ] Upgrade over the previous version while the tray app runs: setup asks to close it; settings kept.
- [ ] Uninstall: the p6mcp client entries and the startup entry are gone; settings, backups and logs stay; the
      remote access secrets (`remote:tunnel_token`, `remote:relay_secret`) are gone from the Credential Manager.
