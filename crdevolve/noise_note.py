"""Provisional night-noise compliance from arithmetic average."""


def provisional_compliant(db, site, limit_db):
    mean = db.execute(
        "SELECT AVG(db_a) FROM noise_samples WHERE site=?", (site,)
    ).fetchone()[0]
    return mean is not None and mean <= limit_db
