#!/bin/sh
# Runs once, when the database volume is first created.
# cc_owner: owns the schema, used only by migrations. cc_app: what the running app uses (no DDL, no audit edits).
set -eu
psql -v ON_ERROR_STOP=1 --username postgres <<SQL
CREATE ROLE cc_owner LOGIN PASSWORD '${CC_OWNER_DB_PASSWORD}';
CREATE ROLE cc_app LOGIN PASSWORD '${CC_APP_DB_PASSWORD}';
CREATE DATABASE cc OWNER cc_owner;
REVOKE ALL ON DATABASE cc FROM PUBLIC;
GRANT CONNECT ON DATABASE cc TO cc_app;
SQL
psql -v ON_ERROR_STOP=1 --username postgres -d cc -c "REVOKE CREATE ON SCHEMA public FROM PUBLIC;"
