"""
ledger_loader.py  (Polars + Parquet cache)

Builds the full ledger: the base Ledger.csv export plus every CSV in the
append folder, standardized to one schema with CreatedAt as a datetime.

Each CSV is cached as its own Parquet file in CACHE_DIR. A CSV is converted
only when it is new or has changed, and it is streamed to disk in small
batches, so building the cache never needs the whole ledger in memory.
Dropping a new export into the append folder is all you need to do.

Filters (start, end, ledger_types, client_ids) are applied while reading,
so only the rows you ask for reach memory.

Requires polars >= 1.0 and pyarrow.

Usage:
    from ledger_loader import get_final_ledger
    led = get_final_ledger(as_pandas=True, start="2026-10-01", ledger_types=["BILL"])
"""

import warnings
from datetime import date, datetime
from pathlib import Path

import polars as pl

# ---- Configuration ---------------------------------------------------------
BASE_LEDGER_PATH = Path(r"C:\Users\Administrator\Videos\Office\led\Ledger.csv")
APPEND_FOLDER = Path(r"C:\Users\Administrator\Videos\Office\zynix_led_append")
CACHE_DIR = Path(r"C:\Users\Administrator\Videos\Office\led\ledger_cache")

BASE_DATE_FORMAT = "%d %b %Y %H:%M:%S"    # e.g. "05 Oct 2026 09:30:15"
APPEND_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"  # applied to the first 19 chars, see below

# Rows Polars samples to guess each column's type. If you ever get an error like
# "could not parse `ABC12` as dtype i64", raise this (None = scan the whole file).
INFER_ROWS = 10_000

# Raw append-file column -> standard ledger column
APPEND_COLUMN_MAP = {
    "id": "SLNo.",
    "date_time": "CreatedAt",
    "client_id": "ClientID",
    "member_id": "MemberID",
    "ledger_type": "LedgerType",
    "bill_id": "BillId",
    "narration": "Narration",
    "debit": "Debit",
    "credit": "Credit",
    "balance": "Balance",
    "prev_balance": "PreviousBalance",
}

# Columns kept in the cache. Narration is the bulkiest column; add it here only if
# a report needs it (cached files with other columns are rebuilt automatically).
CACHE_COLUMNS = ("SLNo.", "ClientID", "CreatedAt", "LedgerType", "Debit", "Credit", "Balance")
FINAL_COLUMNS = ("ClientID", "CreatedAt", "LedgerType", "Debit", "Credit", "Balance")   # returned by default
TEXT_COLUMNS = ("SLNo.", "ClientID", "LedgerType")   # SLNo. as text: same type in every file
NUMBER_COLUMNS = ("Debit", "Credit", "Balance")


# ---- Reading one raw CSV (lazy: nothing is read until written) -------------
def scan_base_csv(path: Path) -> pl.LazyFrame:
    """The base Ledger.csv, with CreatedAt parsed."""
    return pl.scan_csv(path, infer_schema_length=INFER_ROWS).with_columns(
        pl.col("CreatedAt")
        .cast(pl.String)
        .str.strip_chars()
        .str.to_datetime(BASE_DATE_FORMAT, time_unit="us", strict=False)
    )


def scan_append_csv(path: Path) -> pl.LazyFrame:
    """One append CSV, renamed to the standard schema, with CreatedAt parsed."""
    lf = pl.scan_csv(path, infer_schema_length=INFER_ROWS)
    missing = set(APPEND_COLUMN_MAP) - set(lf.collect_schema().names())
    if missing:
        raise KeyError(f"{path.name} is missing columns: {sorted(missing)}")

    # "2026-10-05T09:30:15.123+04:00" -> "2026-10-05 09:30:15" before parsing
    created = (
        pl.col("date_time")
        .cast(pl.String)
        .str.strip_chars()
        .str.replace("T", " ", literal=True)
        .str.slice(0, 19)
        .str.to_datetime(APPEND_DATE_FORMAT, time_unit="us", strict=False)
    )
    return lf.select(
        (created if src == "date_time" else pl.col(src)).alias(dst)
        for src, dst in APPEND_COLUMN_MAP.items()
    )


def _clean(lf: pl.LazyFrame) -> pl.LazyFrame:
    """The cache columns with one schema for every file: tidy text, numbers as floats."""
    return lf.select(
        pl.col(c).cast(pl.String).str.strip_chars().str.to_uppercase() if c in TEXT_COLUMNS
        else pl.col(c).cast(pl.Float64, strict=False) if c in NUMBER_COLUMNS
        else pl.col(c)
        for c in CACHE_COLUMNS
    )


# ---- Parquet cache: one Parquet file per CSV --------------------------------
def _sources(base_path, append_folder):
    """(csv path, reader, cache file name) for every source CSV."""
    base = Path(base_path)
    out = [(base, scan_base_csv, f"base__{base.stem}.parquet")]
    for f in sorted(Path(append_folder).glob("*.csv")):
        out.append((f, scan_append_csv, f"append__{f.stem}.parquet"))
    return out


def _is_fresh(parquet: Path, csv: Path) -> bool:
    return (parquet.exists()
            and parquet.stat().st_mtime > csv.stat().st_mtime
            and tuple(pl.read_parquet_schema(parquet)) == CACHE_COLUMNS)


def build_cache(cache_dir=CACHE_DIR, base_path=BASE_LEDGER_PATH,
                append_folder=APPEND_FOLDER, rebuild=False) -> list:
    """Convert each new or changed CSV to Parquet; return every cache file in use."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    in_use = []
    for csv, reader, name in _sources(base_path, append_folder):
        parquet = cache_dir / name
        in_use.append(parquet)
        if rebuild or not _is_fresh(parquet, csv):
            tmp = parquet.with_suffix(".tmp")
            _clean(reader(csv)).sink_parquet(tmp, compression="zstd")   # streamed in batches
            tmp.replace(parquet)                                        # only after a complete write
            print(f"  cached {csv.name}")
    for old in cache_dir.glob("*.parquet"):          # a CSV was removed -> drop its copy
        if old not in in_use:
            old.unlink()
    return in_use


# ---- Main entry point ------------------------------------------------------
def _clean_list(values) -> list:
    """One value or many -> a list of trimmed, upper-case text.
    A single string is one value, not a list of letters."""
    if isinstance(values, str):
        values = [values]
    return [str(v).strip().upper() for v in values if str(v).strip()]


def _as_datetime(value):
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return datetime.fromisoformat(str(value))


def get_final_ledger(
    start=None,
    end=None,
    ledger_types=None,
    client_ids=None,
    columns=FINAL_COLUMNS,
    as_pandas=False,
    rebuild=False,
    base_path=BASE_LEDGER_PATH,
    append_folder=APPEND_FOLDER,
    cache_dir=CACHE_DIR,
):
    """
    Return the combined ledger (base + appends), read from the Parquet cache.

    start, end   : keep rows with start <= CreatedAt < end ("2026-10-01" or a date).
    ledger_types : e.g. ["BILL"] or ["BILL", "DEPOSIT"] (any case).
    client_ids   : keep only these clients (any case, spaces ignored).
    columns      : columns to return (add "SLNo." when you need it).
    as_pandas    : return a pandas DataFrame with compact (Arrow-backed) text columns.
    rebuild      : convert every CSV again, even unchanged ones.

    IDs and ledger types come back upper case with spaces trimmed.
    """
    files = build_cache(cache_dir, base_path, append_folder, rebuild)

    lf = pl.scan_parquet(files)
    if start is not None:
        lf = lf.filter(pl.col("CreatedAt") >= _as_datetime(start))
    if end is not None:
        lf = lf.filter(pl.col("CreatedAt") < _as_datetime(end))
    if ledger_types is not None:
        lf = lf.filter(pl.col("LedgerType").is_in(_clean_list(ledger_types)))
    if client_ids is not None:
        lf = lf.filter(pl.col("ClientID").is_in(_clean_list(client_ids)))
    df = lf.select(list(columns)).collect(engine="streaming")

    if "CreatedAt" in df.columns and (n_bad := df["CreatedAt"].null_count()):
        warnings.warn(f"{n_bad} rows have an unparseable CreatedAt (stored as null)")

    return _to_pandas(df) if as_pandas else df


def _to_pandas(df: pl.DataFrame):
    """pandas copy with Arrow-backed text columns (no Python object per value)."""
    import pandas as pd
    import pyarrow as pa

    table = df.to_arrow(compat_level=pl.CompatLevel.oldest())   # text as large_string
    del df
    text = pd.StringDtype("pyarrow")
    return table.to_pandas(types_mapper={pa.string(): text, pa.large_string(): text}.get,
                           self_destruct=True)


if __name__ == "__main__":
    ledger = get_final_ledger()
    print("Latest CreatedAt:", ledger["CreatedAt"].max())
    print("Shape:", ledger.shape)
    print(ledger.head())