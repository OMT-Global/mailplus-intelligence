#!/usr/bin/env python3
"""Fail closed if the reviewed immutable callee or caller changes."""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXPECTED = "e65f78fe7995e8b15f7da46ed385e645efa49ea843741c71c8628f79f716fdf6"
PIN = "9e9bb40ca58f7401b91e69f080f95aa53d314f7e"

def validate(root):
    source = root / ".github/workflows/extended-trusted.yml"
    if hashlib.sha256(source.read_bytes()).hexdigest() != EXPECTED:
        raise ValueError("Immutable extended callee changed: renew source and policy review")
    caller = (root / ".github/workflows/extended-validation.yml").read_text()
    if caller.count("uses:") != 1 or f"extended-trusted.yml@{PIN}" not in caller:
        raise ValueError("Caller must use the exact reviewed immutable source")
    for forbidden in ("runs-on:", "secrets:", "with:"):
        if forbidden in caller:
            raise ValueError("Caller cannot select runners, secrets or inputs")

if __name__ == "__main__":
    validate(ROOT)
    print("Extended immutable contract verified")
