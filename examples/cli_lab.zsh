# Source from zsh at the project root. See docs/TRY_CLI.md.
# Only the randomly named local schema and the two disposable tables belong to this lab.
if [[ -v SHADOWSWAP_DSN ]]; then
    echo "Unset SHADOWSWAP_DSN before using the local Compose lab." >&2
    return 1
fi
lab="cli_lab_$(python3.13 -c 'import uuid; print(uuid.uuid4().hex[:12])')"
lab_logs=$(mktemp -d) || return 1
shadowswap_lab_sql() {
    docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d shadowswap -v lab="$lab"
}
shadowswap_lab_sql <<'SQL' || return 1
BEGIN;
CREATE SCHEMA :"lab";
SET LOCAL search_path TO :"lab";
CREATE TABLE orders (id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY, amount integer NOT NULL);
CREATE TABLE spare (LIKE orders INCLUDING ALL);
INSERT INTO orders (amount) SELECT i * 10 FROM generate_series(1, 200000) AS i;
INSERT INTO spare (amount) SELECT amount FROM orders ORDER BY id;
COMMIT;
SQL
echo "Disposable schema $lab"

shadowswap_interrupt_copy() {
    local table="$1" log="$lab_logs/$1.log" worker
    [[ "$table" == orders || "$table" == spare ]] || return 1
    [[ "$lab" =~ '^cli_lab_[0-9a-f]{12}$' ]] || return 1
    run_id=""
    : >"$log" || return 1
    python3.13 -m shadowswap run "$lab" "$table" amount --batch-size 100 --throttle >>"$log" &
    worker=$!
    while ! grep -q 'last_key=100000 ' "$log"; do
        kill -0 "$worker" 2>/dev/null || { tail "$log"; return 1; }
        sleep 0.1
    done
    python3.13 -m shadowswap status "$lab" "$table"
    kill -KILL "$worker" || return 1
    wait "$worker" 2>/dev/null || true
    run_id=$(sed -n 's/.*run_id=\([^ ]*\).*/\1/p' "$log" | head -n 1)
    python3.13 -m shadowswap status "$lab" "$table" "$run_id"
}
