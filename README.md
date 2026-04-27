# Miles & More Credit Card Statement Extractor

Extract transactions from Miles & More / Deutsche Bank credit card statement
PDFs and export them to CSV.

The extractor is implemented in [`read_statement.py`](read_statement.py). It
reads word positions from each PDF page, reconstructs visual lines, detects
transaction rows by their two date columns, and stitches wrapped merchant
descriptions back together.

## Requirements

The script is self-contained as a `uv` script and declares its runtime
requirements in the file header:

- Python `>=3.13`
- `pdfplumber>=0.11.9`

Install `uv` first if it is not already available:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## Usage

Run the script directly:

```bash
./read_statement.py "20260425 Rechnung redacted.pdf" -o transactions.csv
```

Or run it through the project environment:

```bash
uv run python read_statement.py "20260425 Rechnung redacted.pdf" -o transactions.csv
```

If no PDF paths are supplied, the script scans the current directory for
`*.pdf` files:

```bash
./read_statement.py
```

You can also pass a directory or multiple files:

```bash
./read_statement.py statements/ -o all_transactions.csv
./read_statement.py jan.pdf feb.pdf mar.pdf -o q1_transactions.csv
```

## Output

The default CSV columns are:

```csv
transaction_date,posting_date,description,amount_eur
```

Amounts are exported in German number format, using `.` as the thousands
separator and `,` as the decimal separator, for example `-2.520,80`.

Foreign-currency transactions are exported with the EUR amount from the final
statement amount column. If the statement includes an additional charge such as
`AUSLANDSEINSATZENTGELT`, that charge is exported as a separate transaction
with the same transaction date and posting date as the parent card transaction.

Use `--include-source` to include the source PDF filename as the first column:

```bash
./read_statement.py statements/ --include-source -o all_transactions.csv
```

To write CSV to standard output, use `-` as the output path:

```bash
./read_statement.py statement.pdf -o -
```

## Debug Logging

Enable detailed debug logging with `--debug`:

```bash
./read_statement.py --debug statement.pdf -o transactions.csv
```

Logs are written to standard error, so CSV output remains clean when writing to
standard output.

## Development

Run checks with:

```bash
uv run ruff format --check read_statement.py
uv run ruff check read_statement.py
uv run mypy read_statement.py
```

Run a smoke test with:

```bash
./read_statement.py "20260425 Rechnung redacted.pdf" -o /tmp/transactions.csv
```

## Notes

PDF statements and exported CSV files may contain sensitive financial data.
Keep generated exports out of Git, and prefer committing only the extractor,
documentation, and project metadata.
