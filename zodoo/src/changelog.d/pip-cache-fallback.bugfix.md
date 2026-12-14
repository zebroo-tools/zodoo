Builds no longer hang for hours when the pypi cache is down. pip retried the
unreachable cache 20 times per package; now the build checks once whether
`PIP_PROXY_IP` answers and otherwise installs from pypi.org only. Existing
projects pick this up with `odoo reload`.
