# Phase H / Step 2 ? Cross-Asset Comparability

The new module validates quote currency, canonical unit, quoted quantity, timeframe, IANA timezone, calendar, session hours, and active weekdays. It normalizes close prices to target currency per canonical unit and requires explicit FX conversion for cross-currency inputs. Time-varying FX must cover every source timestamp exactly.

Return readiness and absolute price-level readiness are distinct. Different units permit return comparison, not price-level comparison. Calendar/session differences require human review. Exact UTC timestamp joins never forward-fill, interpolate, or fabricate bars; dropped observations and coarse gaps are reported.

Limits: metadata is caller-supplied; exchange holidays and DST rules are not embedded; scalar FX is a constant-rate scenario; exact timestamps do not prove simultaneous information availability. Outputs are advisory-only with no execution authority.
