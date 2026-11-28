"""W7-03 checkers for the C041 G2 trace archive (`pipeline_validator/cosim/c041_trace.py` output).

`runner.py` loads and verifies the archive and decodes every wire record; `c1_format.py`,
`c2_partial_order.py` and `c3_conservation.py` judge the decoded facts. Import them as
`checkers.<module>` (the directory is a package so the modules can share the runner's model).
"""

__all__ = ["c1_format", "c2_partial_order", "c3_conservation", "runner"]
