"""Provisional permission for high-speed cooling operation."""
from .noise_note import provisional_compliant


def provisional_run(db, site):
    return provisional_compliant(db, site, 75)
