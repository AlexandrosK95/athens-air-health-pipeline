"""Shared concentration validation; no undocumented conversion from ppm."""
import math


def mass_ug(value, unit):
    unit = str(unit).lower().replace("μ", "u").replace("µ", "u").replace("³", "3").replace(" ", "")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("Non-finite or negative concentration")
    if unit == "ug/m3":
        return number
    if unit == "mg/m3":
        return number * 1000
    raise ValueError(f"Unsupported concentration unit: {unit}")
