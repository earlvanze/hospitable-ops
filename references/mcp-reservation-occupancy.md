# Occupancy lookups with Hospitable MCP

Use Hospitable's official MCP server through the configured `mcporter` client for
live reservation reads and guest messaging. Do not use the legacy internal
`/v1` session routes as an occupancy source: their browser/session credentials
can expire independently of the API key.

## Authoritative tools

- `hospitable.get-reservations` — reservation search
- `hospitable.get-properties` — property identity resolution
- `hospitable.send-reservation-message` — guest-facing write, only after the
  target reservation and message body have been verified

The wrapper at `scripts/hospitable_mcp_client.py` loads the secured environment
and uses `/home/umbrel/.npm-global/bin/mcporter` by default. An alternate
binary can be supplied with `MCPORTER_BIN`.

## Current occupancy algorithm

`get-reservations` has date filters for `checkin`, `checkout`, and `booked_at`.
Those filters are not an occupancy filter. A reservation returned by the
endpoint is not, by itself, proof that the guest is checked in.

For a local property date `D`, a reservation is currently active when:

```text
arrival_date <= D < departure_date
```

Procedure:

1. Resolve and explicitly list the target property UUIDs.
2. Query `get-reservations` with all target UUIDs, `status=["accepted"]`, and
   an appropriately wide check-in window that includes stays which began before
   `D`. Request `include=guest,properties` when guest and unit confirmation is
   needed.
3. Paginate until all returned pages have been processed.
4. Parse the property-local calendar date from `arrival_date` and
   `departure_date`, then apply the interval above locally.
5. Before any guest message, verify the unit, reservation UUID, active dates,
   intended recipient, and approved/canned message content. Send once per
   confirmed reservation and retain the reservation UUIDs as the delivery audit
   key.

Never infer vacancy from an empty default query, a future reservation, or a
query whose check-in window excludes an already-active stay.
