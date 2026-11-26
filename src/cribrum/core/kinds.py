"""Ortak olay türleri.

Şemada `kind` serbest bir kısa addır; adaptörler tutarlı olsun diye bu sabitleri kullanır.
"""

OUTAGE = "outage"
DEGRADATION = "degradation"
ERROR = "error"
WARNING = "warning"
MAINTENANCE = "maintenance"
COMPLAINT = "complaint"
INFO = "info"
UNKNOWN = "unknown"

ALL = (OUTAGE, DEGRADATION, ERROR, WARNING, MAINTENANCE, COMPLAINT, INFO, UNKNOWN)
