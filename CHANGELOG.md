# Changelog

## 0.2.0

- `MCP_PRINTER` is removed. Name a printer in each print tool's `printer` argument; without one, the
  CUPS default printer is used, else the first printer.

## 0.1.1

- `scaling` now offers all of CUPS's `print-scaling` values: `auto-fit` was added.
- Fixed the descriptions: `auto` lets the printer choose between fit and fill; "shrink only if too big"
  is `auto-fit`.
- README: how to make images fill the page by default with CUPS's own `print-scaling-default`.

## 0.1.0

- First release.
