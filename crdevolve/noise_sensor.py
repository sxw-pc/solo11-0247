"""Facility sound samples at the neighborhood boundary."""


def sample(db, sample_id, site, db_a, at):
    db.execute(
        "CREATE TABLE IF NOT EXISTS noise_samples(sample_id TEXT PRIMARY KEY,site TEXT,db_a INTEGER,at INTEGER)"
    )
    db.execute(
        "INSERT INTO noise_samples VALUES(?,?,?,?)",
        (sample_id, site, db_a, at),
    )
