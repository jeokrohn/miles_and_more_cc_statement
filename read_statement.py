"""
Extract transactions from a Miles & More / Deutsche Bank credit card statement PDF
and write them to a CSV.

Usage:
    python extract_cc_statement.py "statement.pdf" -o transactions.csv
"""

from __future__ import annotations

import argparse
import csv
import re
from dataclasses import dataclass, asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, List, Optional

import pdfplumber


DATE_RE = r"\d{2}\.\d{2}\.\d{4}"

# Matches lines like:
# 28.03.2026 30.03.2026 KAUFLAND ULM 2180, ULM, DEU -216,00
# 04.04.2026 07.04.2026 CLAUDE.AISUBSCRIPTION, SAN FRANCISCO, CA -214,20
TX_RE = re.compile(
    rf"^\s*(?P<transaction_date>{DATE_RE})\s+"
    rf"(?P<posting_date>{DATE_RE})\s+"
    rf"(?P<description>.+?)\s+"
    rf"(?P<amount>-?\d{{1,3}}(?:\.\d{{3}})*,\d{{2}})\s*$"
)

# Sometimes OCR/text extraction may split lines strangely. We still ignore these.
IGNORE_PATTERNS = [
    re.compile(r"^\s*Meilen\s*[+-]?\d+", re.IGNORECASE),
    re.compile(r"^\s*Saldo\b", re.IGNORECASE),
    re.compile(r"^\s*Seite\b", re.IGNORECASE),
    re.compile(r"^\s*Lufthansa Senator Credit Card", re.IGNORECASE),
    re.compile(r"^\s*Umsatzabrechnung\b", re.IGNORECASE),
    re.compile(r"^\s*Betrag in\b", re.IGNORECASE),
    re.compile(r"^\s*Angabe des Unternehmens", re.IGNORECASE),
    re.compile(r"^\s*Datum\b", re.IGNORECASE),
    re.compile(r"^\s*Buchung\b", re.IGNORECASE),
    re.compile(r"^\s*Beleg", re.IGNORECASE),
    re.compile(r"^\s*Der aus", re.IGNORECASE),
    re.compile(r"^\s*Informationen zu Ihrem Miles", re.IGNORECASE),
    re.compile(r"^\s*Guthaben sind als Einlagen", re.IGNORECASE),
    re.compile(r"^\s*Sonderzahlungen", re.IGNORECASE),
    re.compile(r"^\s*Deutsche Bank AG", re.IGNORECASE),
    re.compile(r"^\s*Herrn\b", re.IGNORECASE),
]


@dataclass
class Transaction:
    transaction_date: str
    posting_date: str
    description: str
    amount_eur: Decimal


def parse_eur_number(value: str) -> Decimal:
    """
    Convert German-formatted number string to Decimal.
    Example: '-2.520,80' -> Decimal('-2520.80')
    """
    normalized = value.replace(".", "").replace(",", ".")
    try:
        return Decimal(normalized)
    except InvalidOperation as exc:
        raise ValueError(f"Could not parse amount: {value!r}") from exc


def clean_text(text: str) -> str:
    """
    Normalize PDF text extraction artifacts a bit.
    """
    text = text.replace("\xa0", " ")
    text = text.replace("￾", "")
    return text


def should_ignore_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    return any(p.search(stripped) for p in IGNORE_PATTERNS)


def extract_page_lines(pdf_path: Path) -> Iterable[str]:
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            text = clean_text(text)
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if line:
                    yield line


def parse_transactions(lines: Iterable[str]) -> List[Transaction]:
    transactions: List[Transaction] = []

    for line in lines:
        if should_ignore_line(line):
            continue

        match = TX_RE.match(line)
        if match:
            data = match.groupdict()
            description = re.sub(r"\s+", " ", data["description"]).strip()

            # Skip obvious non-transaction summary/footer lines if they ever match.
            if description.lower().startswith("saldo"):
                continue

            transactions.append(
                Transaction(
                    transaction_date=data["transaction_date"],
                    posting_date=data["posting_date"],
                    description=description,
                    amount_eur=parse_eur_number(data["amount"]),
                )
            )

    return transactions


def write_csv(transactions: List[Transaction], output_path: Path) -> None:
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "transaction_date",
                "posting_date",
                "description",
                "amount_eur",
            ],
        )
        writer.writeheader()
        for tx in transactions:
            row = asdict(tx)
            row["amount_eur"] = f"{tx.amount_eur:.2f}"
            writer.writerow(row)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract credit card transactions from a PDF into CSV."
    )
    parser.add_argument("pdf", type=Path, help="Path to the PDF statement")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("transactions.csv"),
        help="Output CSV path (default: transactions.csv)",
    )
    args = parser.parse_args()

    if not args.pdf.exists():
        raise SystemExit(f"PDF file not found: {args.pdf}")

    lines = list(extract_page_lines(args.pdf))
    transactions = parse_transactions(lines)

    if not transactions:
        raise SystemExit(
            "No transactions found. The PDF layout may differ and the regex may need adjustment."
        )

    write_csv(transactions, args.output)

    total = sum(tx.amount_eur for tx in transactions)
    print(f"Extracted {len(transactions)} transactions to {args.output}")
    print(f"Sum of extracted transactions: {total:.2f} EUR")


if __name__ == "__main__":
    main()