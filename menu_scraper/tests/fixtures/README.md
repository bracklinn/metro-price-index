# Test fixtures: ALL SYNTHETIC

No file here is a real capture from any retailer's server. The development
sandbox could not reach www.mcdonalds.com (egress proxy refused the tunnel), so
every McDonald's-shaped file was written by hand to exercise the parsers. Shapes
follow the framework's own documented formats, or (for the store-locator JSON)
the public locator's GeoJSON-like structure *as recalled*, which is UNVERIFIED.
Store numbers, addresses, coordinates and prices are invented; the "prices" are
test values and must never be used as data.

Real captures, once someone legitimately obtains them (e.g. a human saves a
page from a normal browser session), should go in a separate `real/` folder
with a note of who captured them, when, and how.
