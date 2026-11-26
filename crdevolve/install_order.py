"""Provisional production install approval from import note."""
from .import_note import provisional_cleared


def provisional_install(db, order):
    return {"can_install": provisional_cleared(db, order)}
