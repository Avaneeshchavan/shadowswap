# Widening 10 million PostgreSQL rows

[Project overview](../README.md) · [Reproduce the comparison](LOCAL.md#compare-alter-with-the-full-throttled-migration) · [Benchmark runner](../shadowswap/end_to_end.py)

Each comparison used three pairs on one local PostgreSQL 16.15 server in Docker.
In each pair the direct ALTER ran first, followed by the throttled ShadowSwap CLI.
Each trial started from a fresh 10-million-row copy with its own sequence and
`VACUUM ANALYZE`. Four workers shared 100 scheduled requests per second,
mixing reads, updates, inserts and deletes. Traffic ran for ten seconds before
and after the operation. The longer migrations therefore saw more requests.

## Reading the tables

- **Gap** measures the longest interval between consecutive responses across
  all four clients over the whole trial. It cannot tell us how long a lock was held.
- **p99** uses nearest rank for requests scheduled during the operation.
  It includes time queued for a worker, even if the response came after cutover.
- **Operation** times ALTER through commit or the entire migration CLI through
  swap and exit. Setup, post-traffic checks and cleanup are outside this timer.
- **Writes** counts client confirmations checked against committed receipts
  and the final table contents. **Retries** counts recovered cached-plan
  errors. Both paths used automatic statement preparation and permitted one
  retry after rollback for that specific standalone request error.

## Identity primary key

| Trial | Gap (ms) | p99 (ms) | Operation (s) | Requests | Writes | Retries |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| ALTER 1 | 7370.63 | 7295.46 | 7.42 | 2,743 | 2,055 | 4 |
| ShadowSwap 1 | 227.81 | 56.79 | 81.33 | 10,133 | 7,597 | 4 |
| ALTER 2 | 7586.31 | 7511.96 | 7.63 | 2,764 | 2,072 | 4 |
| ShadowSwap 2 | 586.86 | 637.83 | 80.24 | 10,025 | 7,517 | 4 |
| ALTER 3 | 7416.33 | 7341.65 | 7.46 | 2,747 | 2,059 | 4 |
| ShadowSwap 3 | 159.94 | 45.64 | 76.77 | 9,678 | 7,258 | 6 |

The direct ALTER widened `id` and set `NO MAXVALUE` on its identity sequence
in the same statement. A pilot showed that widening the column alone could
leave a copied sequence capped at 2,147,483,647. All six measured trials
generated IDs through 2,147,483,649 in a separate probe after traffic drained.

In ShadowSwap trial 2, the slowest request took 1,080.15 ms. It waited
649.82 ms for a worker and spent 430.33 ms in service. Other clients
could finish requests during that time. The spike preceded cutover by
almost a minute. Its cause remains unknown.

## Regular column

| Trial | Gap (ms) | p99 (ms) | Operation (s) | Requests | Writes | Retries |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| ALTER 1 | 7278.56 | 7203.66 | 7.32 | 2,733 | 2,049 | 4 |
| ShadowSwap 1 | 212.44 | 55.32 | 79.86 | 9,987 | 7,488 | 6 |
| ALTER 2 | 7841.87 | 7768.40 | 7.89 | 2,790 | 2,090 | 4 |
| ShadowSwap 2 | 205.82 | 51.15 | 89.45 | 10,947 | 8,208 | 5 |
| ALTER 3 | 7468.91 | 7390.65 | 7.52 | 2,753 | 2,064 | 4 |
| ShadowSwap 3 | 194.62 | 42.52 | 77.36 | 9,737 | 7,301 | 4 |

Autovacuum delayed `ANALYZE` on the shadow in trial 2. In ShadowSwap trial 3
the swap committed and verification succeeded, but autovacuum blocked the
benchmark's attempt to drop the disposable schema. After rechecking the
live table and all 7,301 receipts, manual cleanup brought the **full trial**
to 151.39 s. The migration itself took 77.36 s.

## Scope of the results

All 77,037 requests in the twelve completed trials succeeded, including
53 that needed a retry. All 57,758 confirmed writes matched. Of those,
45,369 were on the six ShadowSwap trials. These numbers exclude the separate
crash demo and three incomplete pilots. Two pilots exhausted lock retries
during ALTER or before ANALYZE. The other exposed the sequence limit above.

The runs were local and ordered, with only three observations per method
and column. They show the tradeoff on this workload. They do not predict
production latency, availability or disk requirements.
