# Incident 20261115-203548-d995: shopapi

**Status:** resolved  
**Impact:** Probes failing from 20:35:50 UTC until 20:36:28 UTC.  
**Agent steps:** 5, cost $0.0000

## Summary

Rolled back to the previous release after a restart did not help. The service is healthy again. The build fixer repaired the bad commit in run 20261115-203628-8c76.

## Root cause (the agent's diagnosis)

Release 'pricing: simplify coupon lookup (hotfix)' changed quote() to read COUPONS[coupon] unconditionally, so every quote and the health check raised KeyError.

## Timeline (UTC)

| Time | Event |
| --- | --- |
| 20:35:50 | Alert received: ShopApiDown |
| 20:35:50 | Guardian's probe confirms the outage: error rate 100% |
| 20:36:06 | Ran restart: ok |
| 20:36:17 | After restart: not recovered (still unhealthy after 12s (error rate 100%)) |
| 20:36:19 | Approval requested for rollback to 686b9d5: The running release (pricing: simplify coupon lookup) raises KeyError: None on every quote and on the health check. The previous release served traffic without errors. |
| 20:36:22 | Approved by dashboard: Rollback approved by on-call |
| 20:36:23 | Ran rollback: ok |
| 20:36:25 | After rollback: recovered (healthy for 3 consecutive probe rounds) |
| 20:36:28 | Recovery verified: healthy for 3 consecutive probe rounds |
| 20:36:38 | Build fixer run 20261115-203628-8c76: fixed |

## Follow-ups

- Review the verified fix in `/tmp/sv2/home/runs/20261115-203628-8c76/fix.patch` (run 20261115-203628-8c76), then redeploy.
- Release b40a4d3 (pricing: simplify coupon lookup (hotfix)) was rolled back. Do not redeploy it without the fix.
- Find out why this change reached production without its tests failing the deploy.

---
Written by Guardian from the hash-chained trace `runs/20261115-203548-d995/events.jsonl`. Facts in the timeline come from Guardian's own probes and command results; the root cause is the agent's diagnosis.
