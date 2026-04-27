#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "pdfplumber>=0.11.9",
# ]
# ///
"""Extract Miles & More credit card transactions from PDF statements.

The statement PDFs are laid out like fixed-position forms rather than simple
machine-readable tables. This script therefore reads word positions from each
page, reconstructs visual text lines, detects transaction starts by their two
date columns, and keeps collecting wrapped merchant text until the transaction
metadata line appears.
"""

from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterable, TextIO

import pdfplumber  # type: ignore[import-untyped]


log = logging.getLogger(__name__)

DATE_RE = re.compile(r"\d{2}\.\d{2}\.\d{4}")
GERMAN_AMOUNT_RE = re.compile(r"[+-]?\d{1,3}(?:\.\d{3})*,\d{2}|[+-]?\d+,\d{2}")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f]")
ADDITIONAL_CHARGE_KEYWORDS = (
    "AUSLANDSEINSATZENTGELT",
    "AUSLANDSENTGELT",
)

# Column boundaries are measured in PDF points from the sample Miles & More
# statement. The merchant/description column starts just after the two date
# columns and ends before the amount/currency columns.
DESCRIPTION_LEFT = 155.0
DESCRIPTION_RIGHT = 370.0
LINE_Y_TOLERANCE = 2.5


@dataclass(frozen=True)
class PdfWord:
    """A single cleaned word extracted from a PDF page.

    Attributes:
        text: Visible word text after control-character cleanup.
        x0: Left coordinate of the word in PDF points.
        x1: Right coordinate of the word in PDF points.
        top: Top coordinate of the word in PDF points.
    """

    text: str
    x0: float
    x1: float
    top: float


@dataclass(frozen=True)
class Transaction:
    """A completed credit card transaction ready for CSV export.

    Attributes:
        source_file: Name of the PDF file the transaction came from.
        transaction_date: Original purchase date as printed in the statement.
        posting_date: Booking/posting date as printed in the statement.
        description: Merchant or usage text, including wrapped continuation
            lines.
        amount_eur: EUR amount parsed as a Decimal.
    """

    source_file: str
    transaction_date: str
    posting_date: str
    description: str
    amount_eur: Decimal


@dataclass
class OpenTransaction:
    """A transaction being assembled while scanning statement lines.

    Attributes:
        source_file: Name of the PDF file the transaction came from.
        transaction_date: Original purchase date as printed in the statement.
        posting_date: Booking/posting date as printed in the statement.
        description_parts: Description fragments collected from the start row
            and optional wrapped continuation rows.
        amount_eur: EUR amount parsed as a Decimal.
    """

    source_file: str
    transaction_date: str
    posting_date: str
    description_parts: list[str]
    amount_eur: Decimal

    def close(self) -> Transaction:
        """Convert an in-progress transaction into an immutable transaction.

        Returns:
            A Transaction with all description fragments joined and normalized.
        """
        log.debug(
            "Closing transaction: source_file=%s transaction_date=%s "
            "posting_date=%s description_parts=%d amount_eur=%s",
            self.source_file,
            self.transaction_date,
            self.posting_date,
            len(self.description_parts),
            self.amount_eur,
        )
        return Transaction(
            source_file=self.source_file,
            transaction_date=self.transaction_date,
            posting_date=self.posting_date,
            description=normalize_text(" ".join(self.description_parts)),
            amount_eur=self.amount_eur,
        )


def normalize_text(value: str) -> str:
    """Remove PDF extraction artifacts and collapse whitespace.

    Args:
        value: Text extracted from the PDF or assembled from PDF words.

    Returns:
        The cleaned text with control characters removed and all whitespace
        normalized to single spaces.
    """
    cleaned = CONTROL_CHARS_RE.sub("", value)
    return " ".join(cleaned.split())


def parse_german_decimal(value: str) -> Decimal:
    """Parse a German-formatted number into a Decimal.

    Args:
        value: Number string using German separators, for example
            "-2.520,80" or "-216,00".

    Returns:
        Decimal value using a dot as the decimal separator.
    """
    parsed = Decimal(value.replace(".", "").replace(",", "."))
    log.debug("Parsed German decimal: raw=%s parsed=%s", value, parsed)
    return parsed


def format_decimal(value: Decimal) -> str:
    """Format a Decimal amount using German number separators.

    Args:
        value: Decimal amount to format.

    Returns:
        String with "." as the thousands separator and "," as the decimal
        separator, for example "-2.520,80".
    """
    english_format = format(value, ",.2f")
    return english_format.replace(",", "_").replace(".", ",").replace("_", ".")


def is_date(value: str) -> bool:
    """Check whether text matches the statement date format.

    Args:
        value: Text to test.

    Returns:
        True when the value is in DD.MM.YYYY format, otherwise False.
    """
    return DATE_RE.fullmatch(value) is not None


def is_german_amount(value: str) -> bool:
    """Check whether text looks like a German-formatted EUR amount.

    Args:
        value: Text to test.

    Returns:
        True when the value is a signed or unsigned amount with comma cents,
        otherwise False.
    """
    return GERMAN_AMOUNT_RE.fullmatch(value) is not None


def clean_pdf_word(raw_word: dict[str, object]) -> PdfWord | None:
    """Convert one raw pdfplumber word dictionary into a typed PdfWord.

    Args:
        raw_word: A dictionary returned by pdfplumber's extract_words method.

    Returns:
        A PdfWord when the source word contains visible text, otherwise None.

    Raises:
        TypeError: If a required PDF coordinate is not numeric.
    """
    text = normalize_text(str(raw_word.get("text", "")))
    if not text:
        return None

    return PdfWord(
        text=text,
        x0=coordinate(raw_word, "x0"),
        x1=coordinate(raw_word, "x1"),
        top=coordinate(raw_word, "top"),
    )


def coordinate(raw_word: dict[str, object], key: str) -> float:
    """Read one coordinate from a pdfplumber word dictionary.

    Args:
        raw_word: A dictionary returned by pdfplumber's extract_words method.
        key: Coordinate key to read, such as "x0", "x1", or "top".

    Returns:
        The coordinate converted to float.

    Raises:
        KeyError: If the requested key is missing.
        TypeError: If the coordinate cannot be interpreted as a number.
    """
    value = raw_word[key]
    if isinstance(value, (int, float, str)):
        return float(value)
    raise TypeError(f"Expected numeric PDF coordinate for {key}, got {value!r}")


def group_words_by_line(words: Iterable[PdfWord]) -> list[list[PdfWord]]:
    """Group positioned words into visual text lines.

    Args:
        words: Positioned words from one PDF page.

    Returns:
        A list of lines, where each line is sorted from left to right.
    """
    word_list = list(words)
    lines: list[list[PdfWord]] = []
    current_line: list[PdfWord] = []
    current_top: float | None = None

    # Sort top-to-bottom first so we can reconstruct the reader-visible order.
    # Words whose top coordinates differ by only a few points belong to the
    # same visual row despite tiny extraction differences.
    for word in sorted(word_list, key=lambda item: (item.top, item.x0)):
        if current_top is None or abs(word.top - current_top) <= LINE_Y_TOLERANCE:
            current_line.append(word)
            if current_top is None:
                current_top = word.top
            continue

        # Once the vertical gap is large enough, the current row is complete.
        lines.append(sorted(current_line, key=lambda item: item.x0))
        current_line = [word]
        current_top = word.top

    if current_line:
        lines.append(sorted(current_line, key=lambda item: item.x0))

    log.debug(
        "Grouped PDF words into visual lines: word_count=%d line_count=%d "
        "y_tolerance=%s",
        len(word_list),
        len(lines),
        LINE_Y_TOLERANCE,
    )
    return lines


def extract_lines(page: object) -> list[list[PdfWord]]:
    """Extract cleaned visual lines from a pdfplumber page.

    Args:
        page: A pdfplumber page object.

    Returns:
        The page contents grouped into visual lines of PdfWord objects.
    """
    # Word-level extraction preserves coordinates, which is essential here
    # because wrapped merchant lines are easier to identify by column than by
    # raw text extraction alone.
    raw_words = page.extract_words(  # type: ignore[attr-defined]
        x_tolerance=1,
        y_tolerance=3,
        keep_blank_chars=False,
    )
    words = [word for raw_word in raw_words if (word := clean_pdf_word(raw_word))]
    lines = group_words_by_line(words)
    log.debug(
        "Extracted page words and lines: page_number=%s raw_words=%d "
        "clean_words=%d lines=%d",
        getattr(page, "page_number", "unknown"),
        len(raw_words),
        len(words),
        len(lines),
    )
    return lines


def line_text(line: list[PdfWord]) -> str:
    """Render a visual line back to normalized text.

    Args:
        line: Words that belong to one reconstructed visual row.

    Returns:
        Normalized text for the whole line.
    """
    return normalize_text(" ".join(word.text for word in line))


def is_transaction_start(line: list[PdfWord]) -> bool:
    """Detect the first line of a transaction row.

    Args:
        line: Words that belong to one reconstructed visual row.

    Returns:
        True when the line starts with the two printed date columns, otherwise
        False.
    """
    # Miles & More statement transaction rows begin with "Belegdatum" and
    # "Datum Buchung"; in extracted text those are simply the first two words.
    return len(line) >= 3 and is_date(line[0].text) and is_date(line[1].text)


def find_eur_amount(line: list[PdfWord]) -> PdfWord | None:
    """Find the EUR amount word in a transaction line.

    Args:
        line: Words that belong to one reconstructed visual row.

    Returns:
        The rightmost German-formatted amount word when present, otherwise
        None.
    """
    amount_words = [word for word in line if is_german_amount(word.text)]
    if not amount_words:
        log.debug("No German amount found in line: %s", line_text(line))
        return None
    # The statement can contain other numeric-looking text in earlier columns;
    # the actual billed EUR amount is printed in the rightmost amount column.
    amount_word = max(amount_words, key=lambda word: word.x1)
    log.debug(
        "Selected EUR amount word: amount=%s candidate_count=%d line=%s",
        amount_word.text,
        len(amount_words),
        line_text(line),
    )
    return amount_word


def extract_description_fragment(line: list[PdfWord]) -> str:
    """Extract merchant/description text from one visual line.

    Args:
        line: Words that belong to one reconstructed visual row.

    Returns:
        Normalized text that falls inside the description column.
    """
    # Continuation rows have no dates or amount, but their merchant text is
    # still aligned to the same description column. That makes column cropping
    # a reliable way to stitch wrapped names back together.
    description_words = [
        word.text
        for word in line
        if DESCRIPTION_LEFT <= word.x0 < DESCRIPTION_RIGHT
        and not is_german_amount(word.text)
    ]
    description = normalize_text(" ".join(description_words))
    if description:
        log.debug(
            "Extracted description fragment: description=%s line=%s",
            description,
            line_text(line),
        )
    return description


def is_additional_charge_description(description: str) -> bool:
    """Check whether a description is an additional fee row.

    Args:
        description: Description-column text extracted from a visual line.

    Returns:
        True when the description names an additional foreign-use charge,
        otherwise False.
    """
    normalized = re.sub(r"[^A-Z]", "", description.upper())
    return any(keyword in normalized for keyword in ADDITIONAL_CHARGE_KEYWORDS)


def additional_charge_transaction(
    current: OpenTransaction,
    line: list[PdfWord],
    description: str,
) -> Transaction | None:
    """Create a separate fee transaction from an additional-charge line.

    Args:
        current: Transaction whose dates and source file should be reused.
        line: Visual line containing the additional charge.
        description: Description-column text already extracted from the line.

    Returns:
        A separate Transaction for the fee when the line is an additional
        charge, otherwise None.

    Raises:
        ValueError: If the line looks like an additional charge but does not
            contain a EUR amount.
    """
    if not is_additional_charge_description(description):
        return None

    amount_word = find_eur_amount(line)
    if amount_word is None:
        raise ValueError(
            f"Could not find EUR amount in additional charge row: {line_text(line)}"
        )

    log.debug(
        "Creating additional charge transaction: source_file=%s "
        "transaction_date=%s posting_date=%s description=%s amount_raw=%s",
        current.source_file,
        current.transaction_date,
        current.posting_date,
        description,
        amount_word.text,
    )
    return Transaction(
        source_file=current.source_file,
        transaction_date=current.transaction_date,
        posting_date=current.posting_date,
        description=description,
        amount_eur=parse_german_decimal(amount_word.text),
    )


def start_transaction(pdf_path: Path, line: list[PdfWord]) -> OpenTransaction:
    """Create an OpenTransaction from a detected transaction start line.

    Args:
        pdf_path: PDF file currently being parsed.
        line: Visual line that starts with transaction and posting dates.

    Returns:
        An OpenTransaction seeded with dates, first description fragment, and
        amount.

    Raises:
        ValueError: If the row does not contain a EUR amount or description.
    """
    amount_word = find_eur_amount(line)
    if amount_word is None:
        raise ValueError(f"Could not find EUR amount in row: {line_text(line)}")

    description = extract_description_fragment(line)
    if not description:
        raise ValueError(f"Could not find description in row: {line_text(line)}")

    log.debug(
        "Starting transaction: source_file=%s transaction_date=%s "
        "posting_date=%s description=%s amount_raw=%s",
        pdf_path.name,
        line[0].text,
        line[1].text,
        description,
        amount_word.text,
    )
    return OpenTransaction(
        source_file=pdf_path.name,
        transaction_date=line[0].text,
        posting_date=line[1].text,
        description_parts=[description],
        amount_eur=parse_german_decimal(amount_word.text),
    )


def extract_transactions(pdf_path: Path) -> list[Transaction]:
    """Extract all transactions from one statement PDF.

    Args:
        pdf_path: Path to a Miles & More credit card statement PDF.

    Returns:
        Transactions in the same order they appear in the statement.

    Raises:
        ValueError: If a detected transaction row is missing required fields.
        Any exception raised by pdfplumber when the PDF cannot be opened.
    """
    transactions: list[Transaction] = []

    log.debug("Opening PDF for transaction extraction: path=%s", pdf_path)
    with pdfplumber.open(pdf_path) as pdf:
        log.debug("Opened PDF: path=%s page_count=%d", pdf_path, len(pdf.pages))
        for page_index, page in enumerate(pdf.pages, start=1):
            log.debug("Processing PDF page: path=%s page=%d", pdf_path, page_index)
            current: OpenTransaction | None = None

            for line_index, line in enumerate(extract_lines(page), start=1):
                text = line_text(line)
                log.debug(
                    "Processing visual line: path=%s page=%d line=%d word_count=%d",
                    pdf_path,
                    page_index,
                    line_index,
                    len(line),
                )

                # A new pair of leading dates marks a transaction start. If we
                # were already collecting one, close it before starting the new
                # row so transactions without a "Meilen" marker are still kept.
                if is_transaction_start(line):
                    if current is not None:
                        transaction = current.close()
                        transactions.append(transaction)
                        log.debug(
                            "Closed transaction before next start row: "
                            "path=%s page=%d line=%d transaction_count=%d "
                            "description=%s amount_eur=%s",
                            pdf_path,
                            page_index,
                            line_index,
                            len(transactions),
                            transaction.description,
                            transaction.amount_eur,
                        )
                    current = start_transaction(pdf_path, line)
                    continue

                if current is None:
                    log.debug(
                        "Ignoring non-transaction line: path=%s page=%d line=%d",
                        pdf_path,
                        page_index,
                        line_index,
                    )
                    continue

                # The "Meilen +..." row is printed immediately after each
                # transaction and marks the end of that transaction's wrapped
                # description area.
                if text.startswith("Meilen"):
                    transaction = current.close()
                    transactions.append(transaction)
                    log.debug(
                        "Closed transaction at miles marker: path=%s page=%d "
                        "line=%d transaction_count=%d marker=%s "
                        "description=%s amount_eur=%s",
                        pdf_path,
                        page_index,
                        line_index,
                        len(transactions),
                        text,
                        transaction.description,
                        transaction.amount_eur,
                    )
                    current = None
                    continue

                # "Saldo" marks the end of the transaction table on the final
                # page. Close any open transaction before ignoring summary text.
                if text.startswith("Saldo"):
                    transaction = current.close()
                    transactions.append(transaction)
                    log.debug(
                        "Closed transaction at statement saldo: path=%s page=%d "
                        "line=%d transaction_count=%d saldo_line=%s "
                        "description=%s amount_eur=%s",
                        pdf_path,
                        page_index,
                        line_index,
                        len(transactions),
                        text,
                        transaction.description,
                        transaction.amount_eur,
                    )
                    current = None
                    continue

                # Additional fee rows, such as AUSLANDSEINSATZENTGELT, have no
                # dates of their own. Emit them as standalone transactions
                # using the currently open transaction's dates, then close the
                # parent transaction because these fee rows replace the usual
                # "Meilen" end marker.
                description = extract_description_fragment(line)
                additional_charge = additional_charge_transaction(
                    current,
                    line,
                    description,
                )
                if additional_charge is not None:
                    transaction = current.close()
                    transactions.append(transaction)
                    transactions.append(additional_charge)
                    log.debug(
                        "Closed transaction at additional charge row: path=%s "
                        "page=%d line=%d transaction_count=%d description=%s "
                        "amount_eur=%s additional_description=%s "
                        "additional_amount_eur=%s",
                        pdf_path,
                        page_index,
                        line_index,
                        len(transactions),
                        transaction.description,
                        transaction.amount_eur,
                        additional_charge.description,
                        additional_charge.amount_eur,
                    )
                    current = None
                    continue

                # Any remaining text in the description column belongs to the
                # currently open transaction, such as "3, WEITERSTADT, DEU".
                if description:
                    current.description_parts.append(description)
                    log.debug(
                        "Appended transaction continuation: path=%s page=%d "
                        "line=%d fragment=%s fragment_count=%d",
                        pdf_path,
                        page_index,
                        line_index,
                        description,
                        len(current.description_parts),
                    )

            # Be defensive: if a page ends in the middle of a transaction, keep
            # what we have rather than dropping the row.
            if current is not None:
                transaction = current.close()
                transactions.append(transaction)
                log.debug(
                    "Closed transaction at page end: path=%s page=%d "
                    "transaction_count=%d description=%s amount_eur=%s",
                    pdf_path,
                    page_index,
                    len(transactions),
                    transaction.description,
                    transaction.amount_eur,
                )

    log.debug(
        "Finished PDF transaction extraction: path=%s transaction_count=%d",
        pdf_path,
        len(transactions),
    )
    return transactions


def collect_pdf_paths(inputs: list[Path]) -> list[Path]:
    """Resolve CLI inputs into a unique ordered list of PDF files.

    Args:
        inputs: File or directory paths supplied on the command line. When the
            list is empty, the current working directory is scanned for PDFs.

    Returns:
        Unique PDF paths, preserving input order and sorting PDFs inside each
        directory.

    Raises:
        FileNotFoundError: If an input path is neither a PDF file nor a
            directory, or if no PDFs are found.
    """
    if not inputs:
        inputs = [Path.cwd()]
        log.debug(
            "No PDF inputs supplied; defaulting to current working directory: %s",
            inputs[0],
        )

    pdf_paths: list[Path] = []
    seen_paths: set[Path] = set()

    for input_path in inputs:
        path = input_path.expanduser()
        log.debug("Resolving PDF input: raw=%s expanded=%s", input_path, path)
        # Directory inputs are treated as shallow batches of statements. This
        # intentionally does not recurse, so accidental archive folders do not
        # get swept into the export.
        if path.is_dir():
            candidates = sorted(path.glob("*.pdf"))
            log.debug(
                "Input is directory: path=%s candidate_count=%d candidates=%s",
                path,
                len(candidates),
                [str(candidate) for candidate in candidates],
            )
        elif path.is_file() and path.suffix.lower() == ".pdf":
            candidates = [path]
            log.debug("Input is PDF file: path=%s", path)
        else:
            log.debug("Input is not a PDF file or directory: path=%s", path)
            raise FileNotFoundError(f"No PDF file or directory found at {input_path}")

        for candidate in candidates:
            # Resolve only for duplicate detection. Keep the original Path in
            # the returned list so relative names remain pleasant in messages.
            resolved = candidate.resolve()
            if resolved not in seen_paths:
                pdf_paths.append(candidate)
                seen_paths.add(resolved)
                log.debug(
                    "Added PDF candidate: candidate=%s resolved=%s total=%d",
                    candidate,
                    resolved,
                    len(pdf_paths),
                )
            else:
                log.debug(
                    "Skipped duplicate PDF candidate: candidate=%s resolved=%s",
                    candidate,
                    resolved,
                )

    if not pdf_paths:
        log.debug("No PDF files found after resolving inputs: inputs=%s", inputs)
        raise FileNotFoundError("No PDF files found")

    log.debug(
        "Collected PDF paths: count=%d paths=%s",
        len(pdf_paths),
        [str(pdf_path) for pdf_path in pdf_paths],
    )
    return pdf_paths


def transaction_to_row(
    transaction: Transaction,
    include_source: bool,
) -> dict[str, str]:
    """Convert a Transaction into a CSV row dictionary.

    Args:
        transaction: Transaction to serialize.
        include_source: Whether to include the source PDF filename column.

    Returns:
        Dictionary keyed by CSV column name.
    """
    row = {
        "transaction_date": transaction.transaction_date,
        "posting_date": transaction.posting_date,
        "description": transaction.description,
        "amount_eur": format_decimal(transaction.amount_eur),
    }

    if include_source:
        row_with_source = {"source_file": transaction.source_file, **row}
        log.debug("Serialized transaction row with source: row=%s", row_with_source)
        return row_with_source

    log.debug("Serialized transaction row: row=%s", row)
    return row


def write_transactions(
    transactions: list[Transaction],
    output: Path | None,
    include_source: bool,
) -> None:
    """Write transactions as CSV.

    Args:
        transactions: Transactions to export.
        output: Destination CSV path, or None to write to standard output.
        include_source: Whether to include the source PDF filename column.
    """
    fieldnames = ["transaction_date", "posting_date", "description", "amount_eur"]
    if include_source:
        fieldnames.insert(0, "source_file")

    log.debug(
        "Preparing CSV export: transaction_count=%d output=%s include_source=%s "
        "fieldnames=%s",
        len(transactions),
        output if output is not None else "stdout",
        include_source,
        fieldnames,
    )
    output_file: TextIO
    close_output = False

    if output is None:
        output_file = sys.stdout
        log.debug("Writing CSV export to stdout")
    else:
        # Allow nested output paths such as exports/all_transactions.csv.
        output.parent.mkdir(parents=True, exist_ok=True)
        output_file = output.open("w", newline="", encoding="utf-8")
        close_output = True
        log.debug("Opened CSV output file: path=%s", output)

    try:
        writer = csv.DictWriter(output_file, fieldnames=fieldnames)
        writer.writeheader()
        log.debug("Wrote CSV header: fieldnames=%s", fieldnames)
        for row_number, transaction in enumerate(transactions, start=1):
            writer.writerow(transaction_to_row(transaction, include_source))
            log.debug(
                "Wrote CSV row: row_number=%d source_file=%s "
                "transaction_date=%s posting_date=%s amount_eur=%s",
                row_number,
                transaction.source_file,
                transaction.transaction_date,
                transaction.posting_date,
                transaction.amount_eur,
            )
    finally:
        # Only close files this function opened. stdout belongs to the process.
        if close_output:
            output_file.close()
            log.debug("Closed CSV output file: path=%s", output)


def configure_logging(debug: bool) -> None:
    """Configure script logging.

    Args:
        debug: When True, emit detailed DEBUG logs to standard error. When
            False, keep logging quiet unless warnings or errors are emitted.
    """
    level = logging.DEBUG if debug else logging.WARNING
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # pdfplumber uses pdfminer internally; at DEBUG level pdfminer emits a very
    # large parser trace that obscures the transaction-focused logs from this
    # script. Keep dependency logs quiet unless they report an actual warning.
    logging.getLogger("pdfminer").setLevel(logging.WARNING)
    logging.getLogger("pdfplumber").setLevel(logging.WARNING)
    log.debug("Debug logging enabled")


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments.

    Returns:
        argparse namespace with PDF inputs, output path, and source-column flag.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Extract Miles & More credit card statement transactions from PDFs "
            "into CSV."
        ),
    )
    parser.add_argument(
        "pdfs",
        nargs="*",
        type=Path,
        help="PDF files or directories to scan. Defaults to all PDFs in this folder.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("transactions.csv"),
        help="CSV output path. Use '-' to print CSV to stdout.",
    )
    parser.add_argument(
        "--include-source",
        action="store_true",
        help="Add the source PDF filename as the first CSV column.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable detailed DEBUG logging to stderr.",
    )
    return parser.parse_args()


def main() -> int:
    """Run the command-line program.

    Returns:
        Process exit code: 0 on success, 1 when extraction or writing fails.
    """
    args = parse_args()
    configure_logging(args.debug)
    log.debug(
        "Parsed CLI arguments: pdfs=%s output=%s include_source=%s debug=%s",
        args.pdfs,
        args.output,
        args.include_source,
        args.debug,
    )

    # A dash is a common CLI convention for "write to stdout"; internally None
    # is simpler because it distinguishes a stream destination from a file path.
    output = None if str(args.output) == "-" else args.output
    log.debug("Resolved output target: output=%s", output if output else "stdout")

    try:
        pdf_paths = collect_pdf_paths(args.pdfs)
        # Flatten transactions from all PDFs into one CSV export while
        # preserving the file order chosen by collect_pdf_paths.
        transactions = [
            transaction
            for pdf_path in pdf_paths
            for transaction in extract_transactions(pdf_path)
        ]
        log.debug(
            "Collected all transactions: pdf_count=%d transaction_count=%d",
            len(pdf_paths),
            len(transactions),
        )
        write_transactions(transactions, output, args.include_source)
    except Exception as exc:
        log.debug("Extraction failed", exc_info=True)
        print(f"error: {exc}", file=sys.stderr)
        return 1

    target = "stdout" if output is None else str(output)
    log.debug(
        "Extraction completed successfully: pdf_count=%d transaction_count=%d "
        "target=%s",
        len(pdf_paths),
        len(transactions),
        target,
    )
    print(
        f"Wrote {len(transactions)} transactions from {len(pdf_paths)} PDF(s) "
        f"to {target}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
