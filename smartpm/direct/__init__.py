"""smartpm's own installer engine for software without a package manager.

Used by the ``github`` and ``url`` backends: pick the right release asset,
download it with resume, verify SHA256, unpack it to
``<data_dir>/apps/<name>/<version>`` and expose its commands through shims in
``<data_dir>/bin``. Several versions can be installed side by side; one is
"current" and the shims point to it.
"""
