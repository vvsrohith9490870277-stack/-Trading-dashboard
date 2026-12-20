"""W54 backtest lab: local 18y NSE warehouse, TV-parity engine,
compact DB2 publisher and morning failover runner.

Local/research only.  Historical bars never come from Turso; only
compact summary rows are published to DB2 (see publisher.py).
"""
