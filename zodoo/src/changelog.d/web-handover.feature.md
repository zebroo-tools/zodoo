New command `odoo handover` (also `odoo restart --zero-downtime`): swaps the
Odoo web process without downtime. A second web process starts in the running
container on offset ports, the proxy switches to it once it answers, the old
process finishes its open requests and stops. `odoo handover -m` updates the
Apps list first, so a new module can be installed under Apps right away.
Single steps: `standby`, `scan-modules`, `switch`, `retire`, `abort`, `status`.
