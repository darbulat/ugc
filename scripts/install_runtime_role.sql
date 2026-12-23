-- One-time, operator-only installation after Alembic. Run with psql -X -v
-- ON_ERROR_STOP=1. Never adopt an existing cluster login or rotate its password.
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '3s';
CREATE ROLE ugc_runtime NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOINHERIT NOREPLICATION NOBYPASSRLS;
\ir grant_runtime_role.sql
COMMIT;
