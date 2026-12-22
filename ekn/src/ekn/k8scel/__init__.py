"""Kubernetes' CEL, on celpy: the libraries, the typed values and the operators.

celpy follows the CEL specification. What Kubernetes adds or does differently
is here, down to its quirks, because the question is what an API server says.
`tools/celoracle` is that API server's CEL, and `tests/test_celoracle.py`
compares the two.
"""

from __future__ import annotations

from ekn.k8scel.library import NEWEST_MINOR as NEWEST_MINOR
from ekn.k8scel.program import Program as Program, compile_expression as compile_expression
from ekn.k8scel.values import (
    Opaque as Opaque,
    nanoseconds as nanoseconds,
    type_name as type_name,
    utc_nanoseconds as utc_nanoseconds,
)
