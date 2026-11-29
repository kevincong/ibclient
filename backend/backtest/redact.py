"""Mask what must not leak into logs, pasted output or Discord notes.

``mask`` is applied to the output of the operations scripts (``scripts/preflight.py``,
``verify_backup.py``) and to the error text the S3 sync keeps in ``s3_sync.txt`` (an
AccessDenied message carries the full ARN of the IAM user, with the AWS account number).
Masked: IBKR account numbers, AWS account numbers and access key ids, e-mail addresses,
webhook URLs, long token-like strings, and the home folder of the user running it.
"""

import os
import re

_HOME = os.path.expanduser("~")
RULES = [
    (re.compile(r"https://discord(?:app)?\.com/api/webhooks/\S+"), "[webhook]"),
    (re.compile(r"\b(?:DU|DF|U)\d{6,}\b"), "[account]"),  # IBKR accounts
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[aws-key-id]"),
    (re.compile(r"(?<=::)\d{12}(?=:)"), "[aws-account]"),  # inside an ARN
    (re.compile(r"\b\d{12}\b"), "[aws-account]"),  # a bare AWS account number
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (
        re.compile(r"\b[A-Za-z0-9_+=-]{40,}\b"),
        "[token]",
    ),  # no "/": a long object key is a path, not a secret
    (
        re.compile(
            r"(?<![\w/+=.-])(?=[A-Za-z0-9/+=]*\d)(?=[A-Za-z0-9/+=]*[a-z])(?=[A-Za-z0-9/+=]*[A-Z])[A-Za-z0-9/+=]{40}(?![\w/+=.-])"
        ),
        "[secret]",
    ),  # an AWS secret access key
]


def mask(text: str) -> str:
    for rx, rep in RULES:
        text = rx.sub(rep, text)
    if _HOME and _HOME != "/":
        text = text.replace(_HOME, "~")
    return text
