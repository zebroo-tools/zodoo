#!/usr/bin/env bash
# Regenerate the WAL fixture for test_lib_pgbackrest_timeline.py.
#
# Starts a throwaway postgres (wal_level=replica, like zodoo's pgbackrest
# setup), loads synthetic tables, runs the nine change steps S1-S9 - one
# transaction each - and stores:
#
#   waldump.txt          pg_waldump output of exactly that WAL range
#   catalog_before.tsv   catalog snapshot (CATALOG_SQL) before the steps
#   catalog_after.tsv    catalog snapshot after the steps
#   truth.tsv            step, xid, expected table and change
#
# pg_waldump on physical WAL prints block references only, never row values.
# The test asserts that anyway (the seed values must not occur in the dump).
#
# Usage: ./make_fixture.sh   (needs docker; image via PG_IMAGE, default postgres:17)
set -euo pipefail
cd "$(dirname "$0")"
IMAGE="${PG_IMAGE:-postgres:17}"
NAME="zodoo-timeline-fixture-$$"
# Read the query from the module without importing the package (no deps).
CATALOG_SQL="$(python3 - <<'PY'
import ast
src = open("../../../lib_pgbackrest_timeline.py").read()
for node in ast.parse(src).body:
    if isinstance(node, ast.Assign) and node.targets[0].id == "CATALOG_SQL":
        print(node.value.value)
PY
)"

docker run -d --rm --name "$NAME" -e POSTGRES_PASSWORD=fixture -e TZ=UTC \
  "$IMAGE" -c wal_level=replica >/dev/null
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
for _ in $(seq 60); do
  docker exec "$NAME" pg_isready -U postgres -q 2>/dev/null && break
  sleep 1
done
sleep 2

q() { docker exec -i "$NAME" psql -U postgres -qAtX -v ON_ERROR_STOP=1 "$@"; }

q <<'SQL'
CREATE TABLE partner (id serial PRIMARY KEY, name text NOT NULL, email text, city text);
CREATE TABLE product (id serial PRIMARY KEY, name text NOT NULL, price numeric(10, 2) NOT NULL);
CREATE TABLE sale_order (id serial PRIMARY KEY, partner_id integer NOT NULL,
                         amount numeric(10, 2) NOT NULL, state text NOT NULL DEFAULT 'draft', note text);
INSERT INTO partner (name, email, city)
  SELECT format('Testkunde %s', g), format('kunde%s@example.invalid', g), 'Musterstadt'
  FROM generate_series(1, 200) g;
INSERT INTO product (name, price) SELECT format('Artikel %s', g), 10 + g FROM generate_series(1, 100) g;
INSERT INTO sale_order (partner_id, amount) SELECT 1 + g % 200, g FROM generate_series(1, 300) g;
CHECKPOINT;
SQL

q -F $'\t' -c "$CATALOG_SQL" > catalog_before.tsv
START=$(q -c "select pg_current_wal_lsn()")
echo -e "step\txid\ttable\texpect" > truth.tsv

step() {
  local id="$1" table="$2" expect="$3" sql="$4" xid
  xid=$(printf 'BEGIN;\n%s\nSELECT pg_current_xact_id();\nCOMMIT;\n' "$sql" | q | tail -n 1)
  echo -e "${id}\t${xid}\t${table}\t${expect}" >> truth.tsv
}

step S1 public.partner "insert=50" \
  "INSERT INTO partner (name, email, city) SELECT format('Neukunde %s', g), format('neu%s@example.invalid', g), 'Testdorf' FROM generate_series(1, 50) g;"
step S2 public.sale_order "insert=200" \
  "INSERT INTO sale_order (partner_id, amount) SELECT 1 + g % 250, g FROM generate_series(1, 200) g;"
step S3 public.sale_order "update=30" \
  "UPDATE sale_order SET state = 'done' WHERE id <= 30;"
step S4 public.partner "delete=25" \
  "DELETE FROM partner WHERE id BETWEEN 101 AND 125;"
step S5 public.product "update=100" \
  "UPDATE product SET price = 0;"
step S6 public.sale_order "ddl=TRUNCATE" \
  "TRUNCATE sale_order;"
step S7 public.partner "ddl=ALTER TABLE" \
  "ALTER TABLE partner ADD COLUMN vat text;"
step S8 public.memo "ddl=CREATE TABLE,insert=10" \
  "CREATE TABLE memo (id serial PRIMARY KEY, body text); INSERT INTO memo (body) SELECT 'Notiz ' || g FROM generate_series(1, 10) g;"
step S9 public.product "ddl=DROP TABLE" \
  "DROP TABLE product;"

END=$(q -c "select pg_current_wal_lsn()")
q -F $'\t' -c "$CATALOG_SQL" > catalog_after.tsv
q -c "select pg_switch_wal()" >/dev/null
# -e is exclusive; the commit of S9 lies before END.
docker exec -e TZ=UTC "$NAME" sh -c \
  "pg_waldump -p \"\$PGDATA/pg_wal\" -s $START -e $END" > waldump.txt
echo "fixture: $(wc -l < waldump.txt) WAL records between $START and $END"
