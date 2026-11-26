"""Arrival scans for imported control-plane hardware."""


def scan(db, scan_id, order, container, at):
    db.execute(
        "CREATE TABLE IF NOT EXISTS freight_scans(scan_id TEXT PRIMARY KEY,order_id TEXT,container TEXT,at INTEGER)"
    )
    db.execute(
        "INSERT INTO freight_scans VALUES(?,?,?,?)",
        (scan_id, order, container, at),
    )
