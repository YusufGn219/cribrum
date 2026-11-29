"""Alım: girdi dosyalarını ham kayıtlara bölüp depoya yükler."""

from __future__ import annotations

from cribrum.ingest.load import FileReport, QuarantinedRecord, ingest_file
from cribrum.ingest.split import IngestError, SourceRecord, records_from_file, split_file

__all__ = [
    "FileReport",
    "IngestError",
    "QuarantinedRecord",
    "SourceRecord",
    "ingest_file",
    "records_from_file",
    "split_file",
]
