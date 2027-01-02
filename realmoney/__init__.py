"""Signal Atlas real-money read-only layer.

Offline, read-only tools implementing the VVS-approved 12-point
real-money rules (docs/real-money/). Nothing here places broker
orders, writes to any database, or changes the paper engine,
strategy, prefilter, entries or exits. Missing data is flagged
UNVERIFIED/UNKNOWN, never silently passed and never scraped live.
"""
