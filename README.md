# cups-mcp

An MCP server that lets an AI assistant (any MCP client) print on your network through CUPS: plain
text, and files uploaded through any S3-compatible bucket.

- **Printing** through CUPS: files are handed to CUPS unchanged (PDF, PostScript, PNG, JPEG, TIFF, plain
  text), with CUPS options passed through (scaling, resolution, tray, pages per sheet, ...). No conversion
  happens here: for formatted documents the client makes a PDF and uploads it.
- **Uploads** through any S3-compatible bucket: rather than passing files through the conversation,
  `get_upload_link` gives the client a presigned upload URL (used from a code sandbox or any HTTP client),
  and `print_file(id)` prints it.

## Why this one?

Most printer MCP servers print a file *path* on the server, which only works when the AI runs on the
same machine. This one is built for assistants that run elsewhere, such as web or mobile clients:

- **Secure file transfer, without exposing your disk.** The client gets a one-time presigned URL, valid for
  15 minutes, uploads the file from its sandbox straight to *your* private S3-compatible bucket, and refers
  to it by id. Files never pass through the conversation (no base64 bloat), the server never reads
  arbitrary paths on your machine and never fetches URLs it's given, and uploads are deleted after
  printing. Any S3-compatible provider works.
- **Real CUPS printing, not a lowest-common-denominator.** Files go to CUPS unchanged. Every print tool
  takes scaling, resolution, duplex, page ranges, paper and quality, plus any option the printer's own
  driver offers (tray, media type, pages per sheet, ...), checked against what that printer actually supports.
- **Lean and hardened.** Three Python dependencies (`mcp`, `boto3`, `pycups`), no browser engine and no
  document conversion. It comes with a sandboxed systemd unit.

## Tools

| Tool | What it does |
|---|---|
| `list_printers`, `print_queue`, `cancel_job` | Printer status and jobs |
| `printer_options` | The printer's own options and the standard CUPS job options, with allowed values |
| `print_text` | Print plain text (CUPS lays it out) |
| `print_file_data` | Print a small base64 file (tiny files only) |
| `get_upload_link`, `list_uploads`, `print_file` | Upload a file to the bucket, then print it by id |

Every print tool takes the same options: `copies`, `duplex`, `page_ranges`, `paper`, `quality`,
`scaling` (`auto`, `fit`, `fill`, `none`), `ppi`, and `options` for anything else CUPS or the printer accepts
(validated against `printer_options`).

## Requirements

Linux with CUPS (plus cups-filters). The server talks to CUPS through libcups, using `pycups`, so pip needs
the libcups development headers to build it, or install your distro's package (e.g. `python-pycups`).
Python 3.11+. No other tools are needed.

## Install

```sh
python -m venv venv && venv/bin/pip install .
venv/bin/cups-mcp               # stdio, for local clients
venv/bin/cups-mcp --http        # streamable HTTP on 127.0.0.1:8710/mcp
```

For a local client that starts servers itself, the usual configuration looks like:

```json
{
  "mcpServers": {
    "printer": {
      "command": "/path/to/venv/bin/cups-mcp",
      "env": { "MCP_PRINTER": "Office_Printer" }
    }
  }
}
```

To run it permanently over HTTP, see `examples/cups-mcp.service` (systemd, sandboxed) and
"Connecting remote clients" below.

## Settings (environment variables)

| Variable | Default | |
|---|---|---|
| `MCP_PORT`, `MCP_PATH` | `8710`, `/mcp` | HTTP listener (always 127.0.0.1) |
| `MCP_PUBLIC_HOST` | – | Public hostname(s) in front of it, comma-separated (Host/Origin checks) |
| `MCP_ALLOWED_ORIGINS` | – | Extra browser origins allowed to call it, comma-separated, e.g. `https://app.example.com` |
| `MCP_PRINTER` | CUPS default, else first printer | |
| `CUPS_SERVER` | local CUPS | Use a remote CUPS server, e.g. `printserver.lan:631` (read by libcups; also `CUPS_USER`, `CUPS_ENCRYPTION`) |
| `MCP_CUPS_PASSWORD` | – | Password to give a CUPS server that asks for one (with `CUPS_USER`); without it, authentication is declined |
| `MCP_MAX_MB` | `32` | Largest file accepted for printing, in MiB (uploads, base64) |
| `MCP_MAX_COPIES` | `10` | Most copies allowed in one print job |
| `S3_ENDPOINT_URL`, `S3_REGION`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_ADDRESSING_STYLE` | – , `us-east-1`, …, `auto` | Upload storage; see `examples/s3.env.example` |

## Remote CUPS

Set `CUPS_SERVER` to print through CUPS on another machine. That server must accept remote clients
(`cupsctl --remote-any`, or `Listen`/`Allow` in `cupsd.conf`). If it requires a login, set `CUPS_USER` and
`MCP_CUPS_PASSWORD` (and preferably `CUPS_ENCRYPTION=Required`); otherwise allow this host without one.

## Connecting remote clients

Local clients can use stdio. Remote (web) clients need a public HTTPS URL. **The server has no
authentication of its own**: put it behind a reverse proxy or tunnel that does (for example an OAuth-capable
proxy or a zero-trust tunnel), and set `MCP_PUBLIC_HOST` to that hostname. If the client calls it from a
browser page, add that page's origin to `MCP_ALLOWED_ORIGINS`. For uploads, the client's sandbox must be
allowed to reach your bucket's endpoint host.

## Security

- Run it as a dedicated user with no access to anything else; `examples/cups-mcp.service` shows a
  systemd sandbox (no home directories, read-only system, no devices).
- Uploads: use a bucket-scoped key and a short lifecycle rule. Upload links last 15 minutes, and uploads
  are deleted after printing. The client can upload but never gets a link to read an upload back.
- The server never downloads from URLs it's given, so a tool call can't make it contact an arbitrary host.

## Known issues

- **Blank pages from some PDFs.** libcupsfilters 2.2.x with PDFio 1.6.6 or older can't read PDF streams
  with chained filters (e.g. `[/ASCII85Decode /FlateDecode]`, which ReportLab uses by default). CUPS logs
  `cfFilterPDFToPDF: Unsupported compound stream filter` and prints a blank page while reporting success.
  Fixed in PDFio 1.6.7 ([libcupsfilters#301](https://github.com/OpenPrinting/libcupsfilters/issues/301)):
  update PDFio. Until then, re-save such PDFs with Flate only (e.g. `qpdf --decode-level=generalized`), or
  set `rl_config.useA85 = 0` in ReportLab.
- **Linux only.** It talks to CUPS through libcups (pycups).

## Licence

MIT, see [LICENSE](LICENSE).
