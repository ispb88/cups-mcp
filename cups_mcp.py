"""cups-mcp: printing (CUPS) and file uploads (S3-compatible storage) for any MCP client.

Settings (environment): see README.md. Everything has a working default except storage (S3_*), which
only the upload tools need.

Run: cups-mcp            -> stdio
     cups-mcp --http     -> streamable HTTP on 127.0.0.1:$MCP_PORT (default 8710) at $MCP_PATH

Files reach the printer as plain text (print_text), or by uploading them first: get_upload_link gives a presigned S3 URL, then print_file(id).
"""

import base64
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Literal

import cups
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError  # the only errors whose message reaches the client
from mcp.server.transport_security import TransportSecuritySettings

MAX_MB = float(os.environ.get("MCP_MAX_MB") or 32)  # largest file accepted for printing, in MiB
MAX_BYTES = int(MAX_MB * 1024 * 1024)
SIZE_LIMIT = f"{MAX_MB:g} MiB"
MAX_COPIES = int(os.environ.get("MCP_MAX_COPIES") or 10)  # most copies allowed in one print job

_public = [h.strip() for h in os.environ.get("MCP_PUBLIC_HOST", "").split(",") if h.strip()]
# Browser origins allowed to call the server, besides localhost and the public hosts (comma-separated).
_origins = [o.strip() for o in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
mcp = MCPServer("cups-mcp")
# Streamable HTTP settings, used by main() --http. Always 127.0.0.1: put an authenticating proxy in front.
HTTP_SETTINGS = dict(
    host="127.0.0.1",
    port=int(os.environ.get("MCP_PORT", "8710")),
    streamable_http_path=os.environ.get("MCP_PATH", "/mcp"),
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", *_public],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*",
                         *[f"https://{h}" for h in _public], *_origins],
    ),
)


# CUPS is reached through libcups (pycups): CUPS_SERVER, CUPS_USER and CUPS_ENCRYPTION work as usual.
# MCP_CUPS_PASSWORD answers a password request from the server; without it, authentication is declined
# instead of waiting for a prompt nobody can answer.
cups.setPasswordCB(lambda prompt: os.environ.get("MCP_CUPS_PASSWORD", ""))


def cups_server() -> str:
    return os.environ.get("CUPS_SERVER") or "the local CUPS"


def cups_conn() -> "cups.Connection":
    try:
        return cups.Connection()
    except RuntimeError as e:
        raise ToolError(f"can't reach the CUPS scheduler at {cups_server()}: {e}")


def cups_call(fn, *args, **kwargs):
    """Run a pycups call, turning CUPS errors into messages for the caller."""
    try:
        return fn(*args, **kwargs)
    except cups.IPPError as e:
        status, message = (e.args + ("",))[:2]
        raise ToolError(f"CUPS refused the request: {message or status}")
    except RuntimeError as e:
        raise ToolError(f"CUPS error: {e}")


def check_printer(printer: str, conn: "cups.Connection") -> None:
    known = {**cups_call(conn.getPrinters), **cups_call(conn.getClasses)}
    if printer not in known:
        raise ToolError(f"no printer named {printer!r} in {cups_server()}; available: {', '.join(sorted(known)) or 'none'}")


def default_printer(conn: "cups.Connection | None" = None) -> str:
    if os.environ.get("MCP_PRINTER"):
        return os.environ["MCP_PRINTER"]
    conn = conn or cups_conn()
    name = cups_call(conn.getDefault) or next(iter(sorted(cups_call(conn.getPrinters))), None)
    if not name:
        raise ToolError(f"no printer configured in {cups_server()} (set MCP_PRINTER or a CUPS default)")
    return name


# Standard CUPS/IPP job options accepted in `options`, with the values allowed. Printer-specific
# options (tray, media type, ...) come from the printer's own list; see printer_options.
STANDARD_OPTIONS = {
    "orientation-requested": r"[3-6]",
    "number-up": r"1|2|4|6|9|16",
    "number-up-layout": r"lrtb|lrbt|rltb|rlbt|tblr|tbrl|btlr|btrl",
    "page-border": r"none|single|single-thick|double|double-thick",
    "page-set": r"all|odd|even",
    "outputorder": r"normal|reverse",
    "collate": r"true|false",
    "mirror": r"true|false",
    "print-color-mode": r"auto|monochrome|color",
    "sides": r"one-sided|two-sided-long-edge|two-sided-short-edge",
    "media": r"[\w.-]{1,40}",
    "position": r"center|top|bottom|left|right|top-left|top-right|bottom-left|bottom-right",
    "page-left": r"\d{1,4}", "page-right": r"\d{1,4}", "page-top": r"\d{1,4}", "page-bottom": r"\d{1,4}",
}
STANDARD_HELP = {
    "orientation-requested": "3 portrait, 4 landscape, 5 reverse landscape, 6 reverse portrait",
    "number-up": "pages per sheet", "page-set": "print only odd or even pages",
    "page-left": "margin in points (1/72 in); also page-right/top/bottom",
}


# IPP attributes used when a queue has no driver file (driverless queues, CUPS 3): option -> attribute stem.
IPP_OPTIONS = {"media": "media", "media-source": "media-source", "media-type": "media-type",
               "output-bin": "output-bin", "print-color-mode": "print-color-mode", "sides": "sides"}


def printer_specific_options(printer: str, conn: "cups.Connection | None" = None) -> dict[str, tuple[list[str], str | None]]:
    """{option: (allowed values, default)}: from the printer's driver (PPD), else its IPP attributes."""
    conn = conn or cups_conn()
    try:
        ppd_file = conn.getPPD(printer)
    except cups.IPPError:
        ppd_file = None
    opts: dict[str, tuple[list[str], str | None]] = {}
    if ppd_file:
        try:
            ppd = cups.PPD(ppd_file)
            custom = ppd.findAttr("CustomPageSize") is not None
            for group in ppd.optionGroups:
                for o in group.options:
                    if o.keyword == "PageRegion":  # set by CUPS itself; lpoptions hides it too
                        continue
                    values = [c["choice"] for c in o.choices if c["choice"] != "Custom"]
                    if o.keyword == "PageSize" and custom:
                        values.append("Custom.WIDTHxHEIGHT")
                    opts[o.keyword] = (values, o.defchoice)
        finally:
            os.unlink(ppd_file)
        return opts
    attrs = cups_call(conn.getPrinterAttributes, printer)
    for option, stem in IPP_OPTIONS.items():
        values = attrs.get(f"{stem}-supported")
        if values:
            values = [str(v) for v in (values if isinstance(values, list) else [values])]
            default = attrs.get(f"{stem}-default")
            opts[option] = (values, None if default is None else str(default))
    return opts


def job_options(printer: str, options: dict[str, str] | None, conn: "cups.Connection") -> dict[str, str]:
    """Validate pass-through options against the standard list and the printer's own options."""
    if not options:
        return {}
    specific = printer_specific_options(printer, conn)
    checked: dict[str, str] = {}
    for key, value in options.items():
        value = str(value)
        if key in specific:
            allowed = specific[key][0]
            ok = value in allowed or ("Custom.WIDTHxHEIGHT" in allowed and re.fullmatch(r"Custom\.[\d.]+x[\d.]+(mm|cm|in|pt)?", value))
        elif key in STANDARD_OPTIONS:
            ok = re.fullmatch(STANDARD_OPTIONS[key], value)
        else:
            raise ToolError(f"unknown option {key!r} for {printer}; see printer_options")
        if not ok:
            raise ToolError(f"value {value!r} isn't allowed for option {key!r}; see printer_options")
        checked[key] = value
    return checked


def send_to_cups(path: Path, title: str, printer: str | None, copies: int, duplex: bool, page_ranges: str | None,
                 paper: str | None, quality: str | None, scaling: str | None, ppi: int | None,
                 options: dict[str, str] | None) -> str:
    """Submit a file to CUPS as it is; CUPS converts and scales it."""
    if not 1 <= copies <= MAX_COPIES:
        raise ToolError(f"copies must be 1-{MAX_COPIES}")
    conn = cups_conn()
    printer = printer or default_printer(conn)
    check_printer(printer, conn)
    opts = {"copies": str(copies)}
    if duplex:
        opts["sides"] = "two-sided-long-edge"
    if page_ranges:
        if not re.fullmatch(r"\d+(-\d+)?(,\d+(-\d+)?)*", page_ranges):
            raise ToolError('page_ranges must look like "1-3,5"')
        opts["page-ranges"] = page_ranges
    if paper:
        opts["media"] = paper
    if quality:
        opts["print-quality"] = str({"Draft": 3, "Normal": 4, "High": 5}[quality])
    if scaling:
        opts["print-scaling"] = scaling
    if ppi:
        if not 30 <= ppi <= 4800:
            raise ToolError("ppi must be 30-4800")
        opts["ppi"] = str(ppi)
    opts.update(job_options(printer, options, conn))
    job_id = cups_call(conn.printFile, printer, str(path), title[:100], opts)
    return f"Sent to {printer} as job {printer}-{job_id}."


SUPPORTED = "PDF, PostScript, PNG, JPEG, TIFF or plain text"


def as_text(raw: bytes) -> str | None:
    """Decode raw as text, or None if it looks binary."""
    for enc in ("utf-8-sig", "utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        sample = text[:8192]
        bad = sum(1 for c in sample if ord(c) < 32 and c not in "\t\n\r\f")
        return text if bad <= len(sample) // 100 else None
    return None


def sniff(raw: bytes) -> str | None:
    """The file types CUPS prints itself, detected from the contents ("html" is reported so it can be refused)."""
    head = raw[:16]
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"%!"):
        return "ps"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "tif"
    text = as_text(raw)
    if text is None:
        return None
    if re.match(r"(<!--.*?-->\s*)*(<!doctype html|<html|<head|<body)", text.lstrip()[:4096].lower(), re.S):
        return "html"
    return "txt"


def print_bytes(raw: bytes, title: str, printer: str | None, copies: int, duplex: bool, page_ranges: str | None,
                paper: str | None, quality: str | None, scaling: str | None, ppi: int | None,
                options: dict[str, str] | None) -> str:
    """The one print path: check the type, then hand the file to CUPS unchanged."""
    kind = sniff(raw)
    if kind == "html":
        raise ToolError('HTML files aren\'t printed as files; make a PDF of it and print that')
    if kind is None:
        raise ToolError(f"unsupported file type; this server prints {SUPPORTED}")
    with tempfile.TemporaryDirectory(prefix="mcp-print-") as d:
        path = Path(d) / f"file.{kind}"
        path.write_bytes(raw)
        return send_to_cups(path, Path(title).name or path.name, printer, copies, duplex, page_ranges, paper,
                            quality, scaling, ppi, options)


PRINT_OPTIONS_DOC = """
    Print options (all optional): copies, duplex, page_ranges ("1-3,5"), paper, quality, printer;
    scaling (CUPS print-scaling): auto (the printer chooses fit or fill), auto-fit (shrink to fit
      only if too big), fit (fit the page, keep proportions), fill (fill the page, crop overflow),
      none (actual size: the image's own resolution, or ppi). Unset: the printer's default. Use
      fit for photos and screenshots unless the user wants another size;
    ppi: override an image's resolution;
    options: other CUPS options such as {"InputSlot": "Manual", "number-up": "2"}; printer_options
      lists what the printer accepts."""


@mcp.tool()
def list_printers() -> str:
    """List printers and their state."""
    conn = cups_conn()
    printers = cups_call(conn.getPrinters)
    if not printers:
        return f"No printers in {cups_server()}."
    default = os.environ.get("MCP_PRINTER") or cups_call(conn.getDefault)
    states = {3: "idle", 4: "printing", 5: "stopped"}
    lines = []
    for name, a in sorted(printers.items()):
        line = f"{name}{' (default)' if name == default else ''}: {states.get(a.get('printer-state'), 'unknown')}"
        if not a.get("printer-is-accepting-jobs", True):
            line += ", not accepting jobs"
        for key in ("printer-state-message", "printer-info", "printer-location"):
            if a.get(key) and a[key] != name:
                line += f"; {a[key]}"
        lines.append(line)
    return "\n".join(lines)


@mcp.tool()
def printer_options(printer: str | None = None) -> str:
    """Show what a printer accepts in the print tools' `options` (its own options such as tray and
    media type, plus standard CUPS job options), with allowed values and defaults (*)."""
    conn = cups_conn()
    printer = printer or default_printer(conn)
    check_printer(printer, conn)
    lines = [f"Printer: {printer}", "", "Printer-specific options:"]
    for key, (values, default) in printer_specific_options(printer, conn).items():
        lines.append(f"  {key}: " + " ".join(("*" + v) if v == default else v for v in values))
    lines += ["", "Standard job options:"]
    for key, rx in STANDARD_OPTIONS.items():
        allowed = rx.replace("|", " ") if re.fullmatch(r"[\w| -]+", rx) else "(" + {"[3-6]": "3-6", r"\d{1,4}": "number"}.get(rx, "text") + ")"
        lines.append(f"  {key}: {allowed}" + (f"   ({STANDARD_HELP[key]})" if key in STANDARD_HELP else ""))
    lines += ["", "Also direct arguments: copies, duplex, page_ranges, paper, quality, "
              "scaling (CUPS print-scaling: auto|auto-fit|fit|fill|none), ppi."]
    return "\n".join(lines)


@mcp.tool()
def print_queue() -> str:
    """Show pending print jobs."""
    conn = cups_conn()
    jobs = cups_call(conn.getJobs, which_jobs="not-completed",
                     requested_attributes=["job-id", "job-name", "job-state", "job-printer-uri", "job-k-octets"])
    if not jobs:
        return "No pending jobs."
    states = {3: "pending", 4: "held", 5: "printing", 6: "stopped"}
    lines = []
    for job_id, a in sorted(jobs.items()):
        printer = str(a.get("job-printer-uri", "")).rstrip("/").rsplit("/", 1)[-1] or "?"
        name = f"\t{a['job-name']}" if a.get("job-name") else ""  # CUPS hides job names by default
        lines.append(f"{printer}-{job_id}\t{states.get(a.get('job-state'), 'unknown')}\t{a.get('job-k-octets', '?')} KB{name}")
    return "\n".join(lines)


@mcp.tool()
def cancel_job(job_id: str) -> str:
    """Cancel a print job by id (e.g. "Office_Printer-42" or "42", from print_queue)."""
    m = re.fullmatch(r"(?:[\w.-]+-)?(\d+)", job_id)
    if not m:
        raise ToolError("job_id looks like PRINTER-NUMBER, from print_queue")
    try:
        cups_conn().cancelJob(int(m.group(1)))
    except cups.IPPError as e:
        if e.args and e.args[0] == cups.IPP_NOT_FOUND:
            raise ToolError(f"no job {job_id} (already finished or cancelled?); see print_queue")
        raise ToolError(f"CUPS refused the request: {(e.args + ('',))[1] or e.args[0]}")
    return f"Cancelled {job_id}."


@mcp.tool(description="""Print plain text you write (notes, lists, a short letter). CUPS lays it out
    in a monospaced font. For anything formatted (headings, tables, images), make a PDF and
    print it with get_upload_link + print_file.""" + PRINT_OPTIONS_DOC)
def print_text(
    text: str,
    title: str = "Text",
    copies: int = 1,
    duplex: bool = False,
    page_ranges: str | None = None,
    paper: Literal["Letter", "Legal", "A4"] | None = None,
    quality: Literal["Draft", "Normal", "High"] | None = None,
    scaling: Literal["auto", "auto-fit", "fit", "fill", "none"] | None = None,
    ppi: int | None = None,
    options: dict[str, str] | None = None,
    printer: str | None = None,
) -> str:
    raw = text.encode()
    if len(raw) > MAX_BYTES:
        raise ToolError("text too large")
    if sniff(raw) != "txt":
        raise ToolError("print_text takes plain text; for HTML or other formats, make a PDF and use print_file")
    return print_bytes(raw, title, printer, copies, duplex, page_ranges, paper, quality, scaling, ppi, options)


@mcp.tool(description="""Print a small file sent as base64 (only for tiny files: every byte costs
    tokens). Prefer get_upload_link + print_file for files, or print_text for plain text.
    Prints """ + SUPPORTED + "." + PRINT_OPTIONS_DOC)
def print_file_data(
    data_base64: str,
    filename: str = "document.pdf",
    copies: int = 1,
    duplex: bool = False,
    page_ranges: str | None = None,
    paper: Literal["Letter", "Legal", "A4"] | None = None,
    quality: Literal["Draft", "Normal", "High"] | None = None,
    scaling: Literal["auto", "auto-fit", "fit", "fill", "none"] | None = None,
    ppi: int | None = None,
    options: dict[str, str] | None = None,
    printer: str | None = None,
) -> str:
    try:
        raw = base64.b64decode(data_base64, validate=False)
    except Exception as e:
        raise ToolError(f"invalid base64: {e}")
    if len(raw) > MAX_BYTES:
        raise ToolError(f"file too large ({SIZE_LIMIT} max)")
    return print_bytes(raw, filename, printer, copies, duplex, page_ranges, paper, quality, scaling, ppi, options)


# ===================== Uploads (S3-compatible storage) =====================
# Settings: S3_ENDPOINT_URL (e.g. https://s3.us-east-1.amazonaws.com), S3_REGION (default us-east-1),
# S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY; optional S3_ADDRESSING_STYLE (path|virtual|auto).
# Private bucket; only this server holds a key. Clients get single-file presigned PUT
# URLs (15 min) and refer to uploads by id.

S3_BUCKET = os.environ.get("S3_BUCKET", "")
UPLOAD_TTL = 900
UPLOAD_PREFIX = "uploads/"
_s3 = None


def s3():
    global _s3
    if _s3 is None:
        endpoint, key, secret = (os.environ.get(k, "") for k in ("S3_ENDPOINT_URL", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"))
        if not (endpoint and key and secret and S3_BUCKET):
            raise ToolError("uploads are not configured on this server (S3 settings missing)")
        import boto3
        from botocore.config import Config
        _s3 = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key, aws_secret_access_key=secret,
                           region_name=os.environ.get("S3_REGION") or "us-east-1",
                           config=Config(signature_version="s3v4", retries={"max_attempts": 3},
                                         s3={"addressing_style": os.environ.get("S3_ADDRESSING_STYLE") or "auto"}))
    return _s3


def _upload_key(file_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{16}", file_id):
        raise ToolError("file id should be the 16-character id from get_upload_link")
    return UPLOAD_PREFIX + file_id



@mcp.tool(description="""Get a one-time link for uploading ONE file (PDF, PostScript, PNG, JPEG, TIFF or text; up to """ + SIZE_LIMIT + """).

    Upload it with an HTTP PUT, not by pasting its contents, e.g.:
        curl -sS -T /path/to/file.pdf "<url>"
    The link works for 15 minutes. Then use the returned id with print_file.
    """)
def get_upload_link() -> str:
    file_id = secrets.token_hex(8)
    url = s3().generate_presigned_url("put_object", Params={"Bucket": S3_BUCKET, "Key": _upload_key(file_id)},
                                      ExpiresIn=UPLOAD_TTL)
    return (f"id: {file_id}\nupload_url: {url}\nexpires_in: {UPLOAD_TTL // 60} minutes\n"
            f'upload with: curl -sS -T <file> "<upload_url>"   then call print_file(id="{file_id}")')


@mcp.tool()
def list_uploads() -> str:
    """List files that have been uploaded and not yet printed (they are deleted after a day)."""
    resp = s3().list_objects_v2(Bucket=S3_BUCKET, Prefix=UPLOAD_PREFIX)
    items = resp.get("Contents", [])
    if not items:
        return "No uploads waiting."
    return "\n".join(f"{o['Key'][len(UPLOAD_PREFIX):]}\t{o['LastModified']:%Y-%m-%d %H:%M}\t{o['Size'] // 1024} KB"
                     for o in sorted(items, key=lambda o: o["LastModified"], reverse=True))


@mcp.tool(description="""Print a file uploaded with get_upload_link, by its id. The upload is deleted
    after printing unless keep=True (e.g. to print it again with different settings).
    Prints """ + SUPPORTED + "." + PRINT_OPTIONS_DOC)
def print_file(
    id: str,
    keep: bool = False,
    copies: int = 1,
    duplex: bool = False,
    page_ranges: str | None = None,
    paper: Literal["Letter", "Legal", "A4"] | None = None,
    quality: Literal["Draft", "Normal", "High"] | None = None,
    scaling: Literal["auto", "auto-fit", "fit", "fill", "none"] | None = None,
    ppi: int | None = None,
    options: dict[str, str] | None = None,
    printer: str | None = None,
) -> str:
    key = _upload_key(id)
    client = s3()
    try:
        head = client.head_object(Bucket=S3_BUCKET, Key=key)
    except Exception:
        raise ToolError(f"no upload with id {id} (not uploaded yet, already printed, or expired)")
    if head["ContentLength"] > MAX_BYTES:
        client.delete_object(Bucket=S3_BUCKET, Key=key)
        raise ToolError(f"upload too large ({SIZE_LIMIT} max); it has been deleted")
    raw = client.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read(MAX_BYTES + 1)
    if sniff(raw) in (None, "html"):
        client.delete_object(Bucket=S3_BUCKET, Key=key)
        raise ToolError(f"unsupported file type (this server prints {SUPPORTED}); it has been deleted")
    out = print_bytes(raw, f"upload-{id}", printer, copies, duplex, page_ranges, paper, quality, scaling, ppi, options)
    if not keep:
        client.delete_object(Bucket=S3_BUCKET, Key=key)
    return out + ("" if keep else " Upload deleted.")


def main() -> None:
    if "--http" in sys.argv:
        mcp.run("streamable-http", **HTTP_SETTINGS)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()