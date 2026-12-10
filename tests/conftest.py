"""Shared test setup: no test reads the real TCS page (app/fuel_price.py)."""
import os

os.environ.setdefault("TCS_FETCH", "0")
