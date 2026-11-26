"""Provisional import clearance from arrival scans."""


def provisional_cleared(db, order):
    return db.execute(
        "SELECT COUNT(*) FROM freight_scans WHERE order_id=?", (order,)
    ).fetchone()[0] > 0
