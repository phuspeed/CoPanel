# SQL and NoSQL injection

In-scope when injection can bypass authentication, change roles or tenancy, read admin/secrets data, or reach a database feature that executes commands or writes files. A correctly parameterized query with no string assembly is out of scope even if the endpoint is powerful.

## Sinks to grep

**Python:** `cursor.execute` / `executemany` with `%` or f-strings, `text(f"...")`, SQLAlchemy `text()` plus concatenate, `whereRaw`-style helpers, `order_by(user)`, `op('raw')`, Django `extra(`, `RawSQL`, `.raw(`.

**Node/TS:** `` query(`...${id}`) ``, `knex.raw`, Sequelize `literal`/`where` with string, Prisma `$queryRaw` (not `$queryRawUnsafe` only — check any tagged raw), `orderBy` from user input, Mongo `find(req.body)`, `$where`, `$function`, `aggregate` built from user objects.

**PHP:** `mysqli_query` / `PDO::query` with concatenated strings, `wpdb->query` or `->get_results` with unprepared interpolation, `unserialize` into query builders.

**Shell:** `mysql -e "$QUERY"`, `psql -c` with unquoted variables in backup/admin scripts.

Also: Redis `eval` / command builders from user input, Elasticsearch query_string, Cassandra CQL string build, GraphQL resolvers that splice filters.

## What makes it exploitable

- Attacker input reaches query *syntax* (quotes, operators, identifiers) rather than a bound value. This includes `ORDER BY` / `LIMIT` / table or column names, `LIKE` patterns built with quotes, and JSON/JSONB operators assembled as text.
- ORMs are not automatically safe: `whereRaw`, `orderByRaw`, `$queryRawUnsafe`, `extra()`, and passing a raw request object into Mongo (`{ "$gt": "" }` / `$or` / `$regex`) are classic failures.
- Mongo/Express type confusion: a JSON body can send an object where a string was expected (`password[$gt]=`).
- Redis: unsanitized input in `EVAL`, `SET` of protocol-injected values, or command arrays built from strings.
- Second-order: stored input later interpolated in a report or cron query.

## Safe localhost verification

- Prefer a boolean or error oracle over timing. Show two requests that differ only in the injected fragment and get clearly different, query-driven results (for example, login succeeds vs fails, or a row count changes).
- For auth bypass, use a lab account you created — do not dump unrelated user tables. Proving `1=1` style bypass or a role flag flip on that lab account is enough.
- If you only have source, a complete trace (user input → unparameterized execute) plus a dry-run of the constructed string can be filed with slightly lower confidence; still try a local request when the lab is up.
- Do not use destructive payloads (`DROP`, file writes, `xp_cmdshell`) unless a benign proof is impossible and the lab is disposable; prefer reading a marker you inserted.

## Fix pattern

- Bind parameters for every value. Allowlist identifiers (`ASC`/`DESC`, column names) against a fixed map; never concatenate them.
- For Mongo, pass explicit field filters, not the raw body. Disable `$where` / `$function`. Validate types (string vs object).
- For Redis, use the official client array API and a command allowlist.
- Re-run authorization after any query that returns or mutates objects by id.
